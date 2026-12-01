"""R3 Agent 会话记忆（SQLite 持久化）与多轮交互／两级反馈外层主循环。

将感知（perception）、规划校验（planner）、DAG 调度恢复（scheduler）与两级反馈（feedback）
串联为具备“模型 + 工具 + 记忆 + 完整闭环 + 并发护栏”的受控 Agent：
1. 并发与幂等护栏：SQLite 乐观锁（WHERE revision = ?）防止并发覆盖；operations 主键表防止重复下发；
   步数预算（max_steps）防止失控循环。
2. 只追加（append-only）事件审计日志，满足论文实验复现与受控审计要求。
3. 接通外层大闭环：多轮澄清续接、受控执行与一键撤场、以及“持续退化 → 一级局部重配执行 → 二级升级重编排”。
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable
from uuid import uuid4

from ..runtime.contracts import Contract
from .contracts import (
    BusinessIntent,
    ChainStepDraft,
    ChangeRecord,
    DispatchContext,
    FeedbackDecision,
    FunctionCatalog,
    IntentInput,
    MeasurementSample,
    ModelInput,
    NormalizedProposal,
    ObservationSnapshot,
    OperationSnapshot,
    RecoveryReport,
    TaskExecutionRecord,
    UserMessageRecord,
    ValidationResult,
    make_ref,
)
from .feedback import evaluate_feedback
from .planner import PlannerProvider, PlanningOutcome, plan_with_repair
from .scheduler import FunctionAdapter, ScheduledNode, execute_proposal, recover_operation

DEFAULT_DB_PATH = Path('.work/r3-orchestrator/sessions.db')


class ConcurrencyError(RuntimeError):
    """乐观锁版本冲突或重复 operation_id 认领时抛出，禁止静默覆盖。"""


class BudgetExceededError(RuntimeError):
    """会话调用步数超出预算上限时熔断抛出。"""


class SessionState(Contract):
    """单个 Agent 会话的持久化状态快照。"""

    session_id: str
    revision: int = 0
    steps_used: int = 0
    messages: tuple[UserMessageRecord, ...] = ()
    last_proposal: NormalizedProposal | None = None
    last_validation: ValidationResult | None = None
    active_operation: OperationSnapshot | None = None
    local_reconfig_counts: dict[str, int] = {}


class TurnResult(Contract):
    """单轮交互或反馈处理的汇总结果。"""

    session_id: str
    revision: int
    planning: PlanningOutcome | None = None
    operation: OperationSnapshot | None = None
    feedback: FeedbackDecision | None = None
    recovery: RecoveryReport | None = None


class SessionStore:
    """基于标准库 sqlite3 的轻量会话记忆（带乐观锁、幂等操作表与只追加审计日志）。"""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH):
        self.db_path = Path(db_path) if str(db_path) != ':memory:' else None
        if self.db_path is not None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._mem_conn = sqlite3.connect(':memory:') if self.db_path is None else None
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self._mem_conn is not None:
            return self._mem_conn
        assert self.db_path is not None
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operations (
                    operation_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
        finally:
            if self._mem_conn is None:
                conn.close()

    def load(self, session_id: str) -> SessionState | None:
        conn = self._connect()
        try:
            row = conn.execute('SELECT state_json FROM sessions WHERE session_id = ?', (session_id,)).fetchone()
            return SessionState.model_validate_json(row[0]) if row else None
        finally:
            if self._mem_conn is None:
                conn.close()

    def save(
        self,
        state: SessionState,
        *,
        expected_revision: int,
        event_kind: str,
        event_payload: dict[str, Any],
    ) -> None:
        """按乐观锁条件持久化会话并追加事件日志；若并发导致版本号不一致则抛 ConcurrencyError。"""
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        try:
            if expected_revision == 0:
                try:
                    conn.execute(
                        'INSERT INTO sessions (session_id, revision, state_json, updated_at) VALUES (?, ?, ?, ?)',
                        (state.session_id, state.revision, state.model_dump_json(), now_iso),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ConcurrencyError(f'会话 {state.session_id} 已被其他进程创建') from exc
            else:
                cur = conn.execute(
                    'UPDATE sessions SET revision = ?, state_json = ?, updated_at = ? '
                    'WHERE session_id = ? AND revision = ?',
                    (state.revision, state.model_dump_json(), now_iso, state.session_id, expected_revision),
                )
                if cur.rowcount != 1:
                    raise ConcurrencyError(
                        f'会话 {state.session_id} 乐观锁冲突：期望 revision={expected_revision}，已被并发更新'
                    )

            conn.execute(
                'INSERT INTO events (session_id, kind, payload_json, recorded_at) VALUES (?, ?, ?, ?)',
                (state.session_id, event_kind, json.dumps(event_payload, ensure_ascii=False), now_iso),
            )
            conn.commit()
        finally:
            if self._mem_conn is None:
                conn.close()

    def claim_operation(self, operation_id: str, session_id: str) -> None:
        """写操作前按唯一主键占坑，防止超时重放导致重复下发配置。"""
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        try:
            try:
                conn.execute(
                    'INSERT INTO operations (operation_id, session_id, status, recorded_at) VALUES (?, ?, ?, ?)',
                    (operation_id, session_id, 'claimed', now_iso),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ConcurrencyError(f'操作标识 {operation_id} 已被认领，拒绝重复执行') from exc
        finally:
            if self._mem_conn is None:
                conn.close()

    def finish_operation(self, operation_id: str, status: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        try:
            conn.execute(
                'UPDATE operations SET status = ?, recorded_at = ? WHERE operation_id = ?',
                (status, now_iso, operation_id),
            )
            conn.commit()
        finally:
            if self._mem_conn is None:
                conn.close()

    def list_events(self, session_id: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                'SELECT kind, payload_json, recorded_at FROM events WHERE session_id = ? ORDER BY id ASC',
                (session_id,),
            ).fetchall()
            return [{'kind': k, 'payload': json.loads(p), 'recorded_at': t} for k, p, t in rows]
        finally:
            if self._mem_conn is None:
                conn.close()


class AgentSession:
    """R3 完整受控 Agent 会话：集成感知、规划校验、DAG 执行恢复、两级反馈与并发安全护栏。"""

    def __init__(
        self,
        *,
        store: SessionStore,
        perceptor: Any,
        provider: PlannerProvider,
        adapter: FunctionAdapter,
        session_id: str | None = None,
        max_steps: int = 20,
        window_lock: AbstractContextManager[Any] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ):
        self.store = store
        self.perceptor = perceptor
        self.provider = provider
        self.adapter = adapter
        self.max_steps = max_steps
        self.window_lock = window_lock
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.session_id = session_id or f'sess-{uuid4().hex[:10]}'

        existing = self.store.load(self.session_id)
        self.state = existing or SessionState(session_id=self.session_id)

    def _consume_step(self) -> int:
        """核对并递增会话调用步数预算，超限直接熔断。"""
        next_steps = self.state.steps_used + 1
        if next_steps > self.max_steps:
            raise BudgetExceededError(f'会话 {self.session_id} 已达步数预算上限（{self.max_steps}），已熔断')
        return next_steps

    def _build_model_input(self, state: SessionState) -> tuple[ModelInput, ObservationSnapshot, FunctionCatalog]:
        snapshot, catalog = self.perceptor.observe()
        intent_in = IntentInput(
            input_ref=make_ref('r3-intent-in', {'sid': state.session_id, 'rev': state.revision}),
            session_id=state.session_id,
            revision=state.revision,
            messages=state.messages,
            request_message_ids=tuple(m.id for m in state.messages),
        )
        model_in = ModelInput(
            input_ref=make_ref('r3-model-in', {'intent': intent_in.input_ref, 'cat': catalog.ref, 'obs': snapshot.ref}),
            session_id=state.session_id,
            intent_input=intent_in,
            catalog=catalog,
            observation=snapshot,
        )
        return model_in, snapshot, catalog

    def submit_message(
        self,
        text: str,
        *,
        auto_execute: bool = False,
        origin_kind: str = 'validated_proposal',
    ) -> TurnResult:
        """接收一轮用户原话：预算核对 -> 记录记忆 -> 感知规划校验 -> 可选自动执行。"""
        next_steps = self._consume_step()
        prev_rev = self.state.revision
        next_rev = prev_rev + 1

        # 若上一轮处于 clarify，把用户补充拼接到原需求上下文，实现多轮澄清续接
        if self.state.last_validation and self.state.last_validation.status == 'clarify' and self.state.messages:
            merged_text = self.state.messages[-1].text + '；补充：' + text
            messages = self.state.messages[:-1] + (UserMessageRecord(id=f'm{next_rev}', text=merged_text),)
        else:
            messages = self.state.messages + (UserMessageRecord(id=f'm{next_rev}', text=text),)

        next_state = self.state.model_copy(update={'revision': next_rev, 'steps_used': next_steps, 'messages': messages})
        model_in, _, catalog = self._build_model_input(next_state)
        outcome = plan_with_repair(model_in, self.provider, now=self.now_fn())

        next_state = next_state.model_copy(
            update={'last_proposal': outcome.proposal, 'last_validation': outcome.validation}
        )
        self.store.save(
            next_state,
            expected_revision=prev_rev,
            event_kind='planned',
            event_payload={'revision': next_rev, 'status': outcome.validation.status, 'proposal_ref': outcome.proposal.ref},
        )
        self.state = next_state

        op: OperationSnapshot | None = None
        if auto_execute and outcome.validation.status == 'passed':
            op = self.execute_current(origin_kind=origin_kind, catalog=catalog)

        return TurnResult(session_id=self.session_id, revision=self.state.revision, planning=outcome, operation=op)

    def execute_current(
        self,
        *,
        origin_kind: str = 'validated_proposal',
        operation_id: str | None = None,
        catalog: FunctionCatalog | None = None,
    ) -> OperationSnapshot:
        """按受控门禁与幂等占坑执行最新方案，并持久化活跃操作快照。"""
        if self.state.last_proposal is None or self.state.last_validation is None:
            raise ValueError('当前会话尚无可执行的已校验方案')
        next_steps = self._consume_step()
        op_id = operation_id or f'op-{uuid4().hex[:12]}'
        self.store.claim_operation(op_id, self.session_id)

        if catalog is None:
            _, catalog = self.perceptor.observe()

        op = execute_proposal(
            self.state.last_proposal,
            self.state.last_validation,
            catalog,
            self.adapter,
            origin_kind=origin_kind,
            operation_id=op_id,
            window_lock=self.window_lock,
            now_fn=self.now_fn,
        )
        self.store.finish_operation(op_id, op.status)

        prev_rev = self.state.revision
        next_state = self.state.model_copy(
            update={'revision': prev_rev + 1, 'steps_used': next_steps, 'active_operation': op}
        )
        self.store.save(
            next_state,
            expected_revision=prev_rev,
            event_kind='executed',
            event_payload={'operation_id': op.operation_id, 'status': op.status, 'elapsed_ms': op.total_elapsed_ms},
        )
        self.state = next_state
        return op

    def _apply_local_patch(self, service_id: str, patch: dict[str, Any]) -> OperationSnapshot:
        """执行一级局部重配置（单步快调：先撤旧策略/路由再重新下发，影响面最小）。"""
        op_id = f'local-{uuid4().hex[:10]}'
        self.store.claim_operation(op_id, self.session_id)
        now = self.now_fn()
        fid = str(patch['function_id'])

        lock_cm = self.window_lock if self.window_lock is not None else nullcontext()
        with lock_cm:
            # 原生保障遵循“先删后建”：若存在该业务的旧策略变更则先受控撤销
            if patch.get('operation') == 'delete_then_create' and self.state.active_operation:
                for old_change in self.state.active_operation.changes:
                    if old_change.service_id == service_id and old_change.function_id == fid:
                        self.adapter.rollback(old_change, op_id)

            step = ChainStepDraft(key=f'local-{fid}', function_id=fid, activation='planned', configuration=patch)
            node = ScheduledNode(
                task_id=f'{op_id}:{service_id}:{fid}',
                intent_key='local-reconfig',
                service_id=service_id,
                step=step,
                depends_on=(),
                wave_index=0,
            )
            ctx = DispatchContext(
                ref=make_ref('r3-dispatch-local', {'op': op_id, 'sid': service_id, 'fid': fid}),
                operation_id=op_id,
                origin_kind='controlled_test',
                origin_ref=self.state.last_validation.ref if self.state.last_validation else op_id,
                service_id=service_id,
                intent_key='local-reconfig',
                allowed_effects=('install_route', 'install_policy'),
                upstream_artifacts={'local_patch': patch},
                expires_at=now + timedelta(seconds=60),
            )
            receipt = self.adapter.invoke(node, ctx)

        changes: list[ChangeRecord] = []
        change_ref: str | None = None
        if receipt.change_state == 'changed' and receipt.resource_ref:
            rb_meta = receipt.artifacts.get('rollback_metadata')
            ch = ChangeRecord(
                ref=make_ref('r3-change', {'op': op_id, 'res': receipt.resource_ref}),
                operation_id=op_id,
                task_id=node.task_id,
                function_id=fid,
                service_id=service_id,
                resource_ref=receipt.resource_ref,
                after_state_ref=receipt.result_ref,
                rollback_metadata=rb_meta if isinstance(rb_meta, dict) else {},
                evidence_refs=receipt.evidence_refs,
            )
            changes.append(ch)
            change_ref = ch.ref

        task_rec = TaskExecutionRecord(
            task_id=node.task_id,
            intent_key='local-reconfig',
            service_id=service_id,
            step_key=step.key,
            function_id=fid,
            wave_index=0,
            status=receipt.status,
            change_state=receipt.change_state,
            result_ref=receipt.result_ref,
            change_ref=change_ref,
            elapsed_ms=0.0,
            reason=receipt.error_message,
        )
        op_snap = OperationSnapshot(
            ref=make_ref('r3-op-local', {'op': op_id, 'status': receipt.status}),
            operation_id=op_id,
            proposal_ref=self.state.last_proposal.ref if self.state.last_proposal else op_id,
            validation_ref=self.state.last_validation.ref if self.state.last_validation else op_id,
            origin_kind='controlled_test',
            status=receipt.status,
            tasks=(task_rec,),
            changes=tuple(changes),
            total_elapsed_ms=0.0,
            started_at=now,
            recorded_at=self.now_fn(),
            evidence_refs=receipt.evidence_refs,
        )
        self.store.finish_operation(op_id, op_snap.status)
        return op_snap

    def process_feedback(
        self,
        service_id: str,
        samples: list[MeasurementSample] | tuple[MeasurementSample, ...],
        *,
        sustain_window: int = 3,
        max_local_reconfigs: int = 2,
        available_dl_headroom_mbps: float | None = None,
        apply_local: bool = False,
    ) -> TurnResult:
        """处理实测采样窗口：默认仅输出受控建议；apply_local=True 时真正执行一级局部重配，耗尽则升级重编排。"""
        if self.state.last_proposal is None:
            raise ValueError('当前会话无已登记业务方案，无法对照实测反馈')
        next_steps = self._consume_step()

        intent = self._find_intent(service_id)
        attempts = self.state.local_reconfig_counts.get(service_id, 0)
        decision = evaluate_feedback(
            service_id,
            intent,
            samples,
            sustain_window=sustain_window,
            local_reconfig_attempts=attempts,
            max_local_reconfigs=max_local_reconfigs,
            available_dl_headroom_mbps=available_dl_headroom_mbps,
            now_fn=self.now_fn,
        )

        counts = dict(self.state.local_reconfig_counts)
        local_op: OperationSnapshot | None = None
        if decision.action == 'local_reconfigure':
            counts[service_id] = attempts + 1
            if apply_local and decision.suggested_patch and 'function_id' in decision.suggested_patch:
                local_op = self._apply_local_patch(service_id, decision.suggested_patch)

        prev_rev = self.state.revision
        next_state = self.state.model_copy(
            update={
                'revision': prev_rev + 1,
                'steps_used': next_steps,
                'local_reconfig_counts': counts,
                'active_operation': local_op if local_op is not None else self.state.active_operation,
            }
        )
        replan_outcome: PlanningOutcome | None = None

        # 二级响应：局部调整失效或结构性退化时，自动回退触发 R3.S2 在线重编排
        if decision.action == 'trigger_replan':
            model_in, _, _ = self._build_model_input(next_state)
            replan_outcome = plan_with_repair(model_in, self.provider, now=self.now_fn())
            next_state = next_state.model_copy(
                update={'last_proposal': replan_outcome.proposal, 'last_validation': replan_outcome.validation}
            )

        self.store.save(
            next_state,
            expected_revision=prev_rev,
            event_kind='feedback',
            event_payload={
                'service_id': service_id,
                'classification': decision.classification,
                'action': decision.action,
                'local_applied': local_op is not None,
                'local_reconfig_count': counts.get(service_id, 0),
                'replanned': replan_outcome is not None,
            },
        )
        self.state = next_state
        return TurnResult(
            session_id=self.session_id,
            revision=self.state.revision,
            planning=replan_outcome,
            operation=local_op,
            feedback=decision,
        )

    def recover_active(self) -> RecoveryReport:
        """从记忆中读取当前活跃操作并执行逆序受控恢复，完成后清空活跃句柄。"""
        if self.state.active_operation is None:
            raise ValueError('当前会话没有需要恢复的活跃操作')
        next_steps = self._consume_step()
        report = recover_operation(self.state.active_operation, self.adapter, now_fn=self.now_fn)

        prev_rev = self.state.revision
        next_state = self.state.model_copy(
            update={
                'revision': prev_rev + 1,
                'steps_used': next_steps,
                'active_operation': None if report.status in ('recovered', 'not_needed') else self.state.active_operation,
            }
        )
        self.store.save(
            next_state,
            expected_revision=prev_rev,
            event_kind='recovered',
            event_payload={'operation_id': report.operation_id, 'status': report.status},
        )
        self.state = next_state
        return report

    def _find_intent(self, service_id: str) -> BusinessIntent:
        assert self.state.last_proposal is not None
        key_by_sid = {sid: k for k, sid in self.state.last_proposal.service_id_map.items()}
        intent_key = key_by_sid.get(service_id)
        for draft in self.state.last_proposal.model_output.intents:
            if draft.key == intent_key:
                return draft.intent.model_copy(update={'service_id': service_id})
        raise KeyError(f'会话中未找到业务标识：{service_id}')
