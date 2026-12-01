"""R3.S4 基于依赖图（DAG）的受控调度执行与逆序恢复引擎（对应本子 2.3.1 / 2.3.2）。

核心职责：
1. 入口门禁：仅放行通过确定性校验且未过期的方案（或显式授权的 controlled_test 阶段验证）。
2. DAG 拓扑分层：依据功能目录中的 requires 依赖关系自动划分并行执行波次（waves），压缩配置总耗时。
3. 故障隔离：任一前置任务失败或状态未知（unknown）时，立即暂停所有依赖它的后续步骤，保留真实变更记录。
4. 逆序受控恢复：仅撤销本次操作已确认变更的资源，将“恢复动作”与“核对结论”严格分离。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import subprocess
import sys
import time
from typing import Any, Callable, Protocol
from uuid import uuid4

from .catalog import R3_INSTANCE_ENDPOINTS
from .contracts import (
    ChainStepDraft,
    ChangeRecord,
    DispatchContext,
    FunctionCatalog,
    NormalizedProposal,
    OperationSnapshot,
    RecoveryReport,
    RollbackRecord,
    StepReceipt,
    TaskExecutionRecord,
    ValidationResult,
    make_ref,
)

# 远端单次受控 POST 模板：通过 stdin 传给远端 python3 -，避免 shell 引号转义问题
_REMOTE_POST_TEMPLATE = """import json, sys, urllib.request
cfg = json.loads({cfg_literal})
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
data = json.dumps(cfg["body"], ensure_ascii=False).encode("utf-8")
req = urllib.request.Request(
    cfg["url"],
    data=data,
    method="POST",
    headers={{"Content-Type": "application/json"}},
)
try:
    with opener.open(req, timeout=float(cfg["timeout"])) as resp:
        sys.stdout.write(json.dumps({{"ok": True, "status": resp.status, "data": json.loads(resp.read().decode("utf-8"))}}, ensure_ascii=False))
except Exception as exc:
    sys.stdout.write(json.dumps({{"ok": False, "error": str(exc)}}, ensure_ascii=False))
"""

# 远端引导实例受控撤场脚本（对齐 scripts/verify-steer-instance.py §335–340）
_REMOTE_STEER_CLEANUP_TEMPLATE = """import json, sqlite3, sys
from contextlib import closing
from pathlib import Path
cfg = json.loads({cfg_literal})
db_path = Path(cfg["state_dir"]).expanduser() / "records.sqlite"
if not db_path.is_file():
    sys.stdout.write(json.dumps({{"ok": False, "error": f"状态库不存在: {{db_path}}"}}, ensure_ascii=False))
    raise SystemExit(0)
with closing(sqlite3.connect(db_path)) as db:
    cur1 = db.execute("DELETE FROM steering_routes WHERE binding_ref=?", (cfg["binding_ref"],))
    cur2 = db.execute("DELETE FROM steering_bindings WHERE binding_ref=? AND service_id=?", (cfg["binding_ref"], cfg["service_id"]))
    db.commit()
    rem = db.execute("SELECT COUNT(*) FROM steering_routes WHERE binding_ref=?", (cfg["binding_ref"],)).fetchone()[0]
sys.stdout.write(json.dumps({{"ok": True, "routes_deleted": cur1.rowcount, "bindings_deleted": cur2.rowcount, "route_absent": rem == 0}}, ensure_ascii=False))
"""

# 远端视频实例受控撤场脚本（对齐 scripts/verify-video-instance.py §332–341，仅撤销临时访问凭证，保留历史产物）
_REMOTE_VIDEO_CLEANUP_TEMPLATE = """import json, sqlite3, sys
from contextlib import closing
from pathlib import Path
cfg = json.loads({cfg_literal})
db_path = Path(cfg["state_dir"]).expanduser() / "records.sqlite"
if not db_path.is_file():
    sys.stdout.write(json.dumps({{"ok": False, "error": f"状态库不存在: {{db_path}}"}}, ensure_ascii=False))
    raise SystemExit(0)
with closing(sqlite3.connect(db_path)) as db:
    cur = db.execute("DELETE FROM video_access WHERE service_id=?", (cfg["service_id"],))
    db.commit()
    rem = db.execute("SELECT COUNT(*) FROM video_access WHERE service_id=?", (cfg["service_id"],)).fetchone()[0]
sys.stdout.write(json.dumps({{"ok": True, "access_revoked": cur.rowcount, "access_absent": rem == 0}}, ensure_ascii=False))
"""


@dataclass(frozen=True)
class ScheduledNode:
    """DAG 中的单个待调度任务节点。"""

    task_id: str
    intent_key: str
    service_id: str
    step: ChainStepDraft
    depends_on: tuple[str, ...]
    wave_index: int


class FunctionAdapter(Protocol):
    """功能实例受控调用与撤销适配器协议（屏蔽离线仿真与真实 SSH 实例差异）。"""

    def invoke(self, node: ScheduledNode, context: DispatchContext) -> StepReceipt: ...

    def rollback(self, change: ChangeRecord, operation_id: str) -> RollbackRecord: ...


# ---------------------------------------------------------------------------
# 1. DAG 依赖图构造与拓扑分层（本子 2.3.2）
# ---------------------------------------------------------------------------


def build_execution_dag(
    proposal: NormalizedProposal,
    catalog: FunctionCatalog,
    operation_id: str,
    *,
    allowed_intent_keys: set[str] | None = None,
) -> list[list[ScheduledNode]]:
    """将规范化方案中的 planned 步骤展开为按波次分层的 DAG。

    规则：
    - 同一业务链内，按 catalog 中每个功能的 requires 字段确定前置依赖（例如 video_process/assure 均依赖 steer，
      两者在同一条视频链中无互相依赖时可同波次并行，不同 UE 的独立业务链同层步骤也可并行）。
    - 仅调度 activation == 'planned' 的步骤；deferred 步骤保留未执行，不进入调度图。
    """
    kind_by_fid = {f.id: f.kind for f in catalog.functions}
    requires_by_fid = {f.id: f.requires for f in catalog.functions}

    # 第一步：为所有待执行步骤生成唯一 task_id，并解析每条链内的前置依赖
    raw_nodes: dict[str, tuple[str, str, ChainStepDraft, tuple[str, ...]]] = {}
    for chain in proposal.model_output.chains:
        if allowed_intent_keys is not None and chain.intent_key not in allowed_intent_keys:
            continue
        service_id = proposal.service_id_map.get(chain.intent_key)
        if not service_id:
            continue

        task_by_kind: dict[str, str] = {}
        for step in chain.steps:
            if step.activation != 'planned':
                continue
            kind = kind_by_fid.get(step.function_id)
            if kind is None:
                raise ValueError(f'目录中不存在功能标识：{step.function_id}')
            task_id = f'{operation_id}:{chain.intent_key}:{step.key}'
            deps = tuple(
                task_by_kind[req_kind]
                for req_kind in requires_by_fid[step.function_id]
                if req_kind in task_by_kind
            )
            raw_nodes[task_id] = (chain.intent_key, service_id, step, deps)
            task_by_kind[kind] = task_id

    # 第二步：Kahn 拓扑分层，同层节点无相互依赖，可安全并行
    waves: list[list[ScheduledNode]] = []
    placed: set[str] = set()
    remaining = set(raw_nodes)

    while remaining:
        ready_ids = sorted(tid for tid in remaining if all(dep in placed for dep in raw_nodes[tid][3]))
        if not ready_ids:
            raise ValueError('执行依赖图存在环路，拒绝调度')
        wave_idx = len(waves)
        wave: list[ScheduledNode] = []
        for tid in ready_ids:
            intent_key, service_id, step, deps = raw_nodes[tid]
            wave.append(
                ScheduledNode(
                    task_id=tid,
                    intent_key=intent_key,
                    service_id=service_id,
                    step=step,
                    depends_on=deps,
                    wave_index=wave_idx,
                )
            )
        waves.append(wave)
        placed.update(ready_ids)
        remaining.difference_update(ready_ids)

    return waves


# ---------------------------------------------------------------------------
# 2. 编排执行引擎与受控逆序恢复（接口约定 §10, §13）
# ---------------------------------------------------------------------------


def execute_proposal(
    proposal: NormalizedProposal,
    validation: ValidationResult,
    catalog: FunctionCatalog,
    adapter: FunctionAdapter,
    *,
    origin_kind: str = 'validated_proposal',
    operation_id: str | None = None,
    max_workers: int = 4,
    window_lock: AbstractContextManager[Any] | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> OperationSnapshot:
    """按 DAG 依赖图受控执行已校验方案，并记录全程耗时与前后态变更。

    门禁规则：
    - 当 origin_kind == 'validated_proposal' 时，必须同时满足：
      1) validation.status == 'passed' 且未过期；
      2) validation.preparation_intent_keys 非空（确保来自真实 observed 快照而非离线 fixture）。
    - 当 origin_kind == 'controlled_test' 时，允许针对已通过校验的阶段测试范围执行，但快照仍明确标记来源。
    """
    clock = now_fn or (lambda: datetime.now(timezone.utc))
    started_at = clock()
    t0 = time.perf_counter()
    op_id = operation_id or f'op-{uuid4().hex[:12]}'

    # 校验执行入口门禁，未获授权直接返回 not_executed，不触碰任何实例
    if validation.proposal_ref != proposal.ref:
        raise ValueError('校验结果与待执行方案的 proposal_ref 不匹配')

    if origin_kind == 'validated_proposal':
        if validation.status != 'passed' or started_at >= validation.expires_at or not validation.preparation_intent_keys:
            return OperationSnapshot(
                ref=make_ref('r3-op', {'operation_id': op_id, 'status': 'not_executed'}),
                operation_id=op_id,
                proposal_ref=proposal.ref,
                validation_ref=validation.ref,
                origin_kind='validated_proposal',
                status='not_executed',
                tasks=(),
                changes=(),
                total_elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                started_at=started_at,
                recorded_at=clock(),
                evidence_refs=(validation.ref,),
            )
        allowed_intents = set(validation.preparation_intent_keys)
    else:
        if validation.status != 'passed':
            raise ValueError('controlled_test 也要求方案本身通过确定性校验')
        allowed_intents = set(proposal.service_id_map)

    waves = build_execution_dag(proposal, catalog, op_id, allowed_intent_keys=allowed_intents)
    task_records: list[TaskExecutionRecord] = []
    change_records: list[ChangeRecord] = []
    evidence_refs: list[str] = [validation.ref]
    status_by_task: dict[str, str] = {}
    # 按业务维护上游波次产出的关键引用（如 flow_ids、route_ref），透传给下游步骤
    upstream_by_service: dict[str, dict[str, Any]] = {}

    lock_cm = window_lock if window_lock is not None else nullcontext()
    with lock_cm:
        # 按拓扑波次推进；同波次内无依赖任务并发执行，波次间严格同步
        for wave in waves:
            runnable: list[tuple[ScheduledNode, DispatchContext]] = []
            for node in wave:
                # 检查所有前置依赖是否均已完成；任一前置失败或未知则级联暂停当前步骤
                blocked_deps = [d for d in node.depends_on if status_by_task.get(d) != 'completed']
                if blocked_deps:
                    status_by_task[node.task_id] = 'not_executed'
                    task_records.append(
                        TaskExecutionRecord(
                            task_id=node.task_id,
                            intent_key=node.intent_key,
                            service_id=node.service_id,
                            step_key=node.step.key,
                            function_id=node.step.function_id,
                            node=node.step.node,
                            wave_index=node.wave_index,
                            depends_on=node.depends_on,
                            status='not_executed',
                            change_state='none',
                            elapsed_ms=0.0,
                            reason=f'前置依赖未完成，已暂停执行：{blocked_deps}',
                        )
                    )
                    continue

                ctx = DispatchContext(
                    ref=make_ref('r3-dispatch', {'op': op_id, 'task': node.task_id}),
                    operation_id=op_id,
                    origin_kind=origin_kind,  # type: ignore[arg-type]
                    origin_ref=validation.ref,
                    service_id=node.service_id,
                    intent_key=node.intent_key,
                    allowed_effects=('read', 'install_route', 'create_output', 'install_policy'),
                    upstream_artifacts=dict(upstream_by_service.get(node.service_id, {})),
                    expires_at=validation.expires_at,
                )
                runnable.append((node, ctx))

            if not runnable:
                continue

            def _run_one(item: tuple[ScheduledNode, DispatchContext]) -> tuple[ScheduledNode, StepReceipt, float]:
                node, ctx = item
                step_t0 = time.perf_counter()
                try:
                    receipt = adapter.invoke(node, ctx)
                except Exception as exc:
                    # 捕获未预期通信/运行异常，转为 unknown 而非静默吞错
                    receipt = StepReceipt(
                        task_id=node.task_id,
                        function_id=node.step.function_id,
                        status='unknown',
                        change_state='unknown',
                        error_code='adapter_exception',
                        error_message=str(exc),
                        recorded_at=clock(),
                    )
                return node, receipt, round((time.perf_counter() - step_t0) * 1000.0, 3)

            # 单任务直接同步执行，多任务使用线程池并行调度
            if len(runnable) == 1:
                wave_results = [_run_one(runnable[0])]
            else:
                with ThreadPoolExecutor(max_workers=min(max_workers, len(runnable))) as pool:
                    wave_results = list(pool.map(_run_one, runnable))

            for node, receipt, elapsed_ms in wave_results:
                status_by_task[node.task_id] = receipt.status
                evidence_refs.extend(receipt.evidence_refs)
                change_ref: str | None = None

                # 将已完成步骤产出的关键引用写入跨步骤数据管道
                if receipt.status == 'completed' and receipt.artifacts:
                    svc_artifacts = upstream_by_service.setdefault(node.service_id, {})
                    for k, v in receipt.artifacts.items():
                        if k != 'rollback_metadata':
                            svc_artifacts[k] = v

                # 凡产生明确变更的资源均登记 ChangeRecord（含撤场元数据），供后续受控恢复使用
                if receipt.change_state == 'changed' and receipt.resource_ref:
                    rb_meta = receipt.artifacts.get('rollback_metadata')
                    change = ChangeRecord(
                        ref=make_ref('r3-change', {'op': op_id, 'task': node.task_id, 'res': receipt.resource_ref}),
                        operation_id=op_id,
                        task_id=node.task_id,
                        function_id=node.step.function_id,
                        service_id=node.service_id,
                        resource_ref=receipt.resource_ref,
                        after_state_ref=receipt.result_ref,
                        rollback_metadata=rb_meta if isinstance(rb_meta, dict) else {},
                        evidence_refs=receipt.evidence_refs,
                    )
                    change_records.append(change)
                    change_ref = change.ref

                task_records.append(
                    TaskExecutionRecord(
                        task_id=node.task_id,
                        intent_key=node.intent_key,
                        service_id=node.service_id,
                        step_key=node.step.key,
                        function_id=node.step.function_id,
                        node=node.step.node,
                        wave_index=node.wave_index,
                        depends_on=node.depends_on,
                        status=receipt.status,
                        change_state=receipt.change_state,
                        result_ref=receipt.result_ref,
                        change_ref=change_ref,
                        elapsed_ms=elapsed_ms,
                        reason=receipt.error_message,
                    )
                )

    # 汇总操作终态：存在 unknown 标 unknown；存在 failed 标 failed；全部 completed 标 completed
    statuses = {t.status for t in task_records}
    if not task_records:
        overall = 'not_executed'
    elif 'unknown' in statuses:
        overall = 'unknown'
    elif 'failed' in statuses:
        overall = 'failed'
    elif statuses == {'completed'}:
        overall = 'completed'
    else:
        overall = 'failed'

    total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    recorded_at = clock()
    return OperationSnapshot(
        ref=make_ref('r3-op', {'operation_id': op_id, 'status': overall, 'tasks': [t.task_id for t in task_records]}),
        operation_id=op_id,
        proposal_ref=proposal.ref,
        validation_ref=validation.ref,
        origin_kind=origin_kind,  # type: ignore[arg-type]
        status=overall,
        tasks=tuple(task_records),
        changes=tuple(change_records),
        total_elapsed_ms=total_ms,
        started_at=started_at,
        recorded_at=recorded_at,
        evidence_refs=tuple(dict.fromkeys(evidence_refs)),
    )


def recover_operation(
    snapshot: OperationSnapshot,
    adapter: FunctionAdapter,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> RecoveryReport:
    """按变更逆序执行受控恢复，严格区分恢复动作与核实状态（接口约定 §13）。"""
    clock = now_fn or (lambda: datetime.now(timezone.utc))
    if not snapshot.changes:
        return RecoveryReport(
            ref=make_ref('r3-recovery', {'op': snapshot.operation_id, 'status': 'not_needed'}),
            operation_id=snapshot.operation_id,
            status='not_needed',
            items=(),
            recorded_at=clock(),
        )

    records: list[RollbackRecord] = []
    # 按变更记录逆序撤销（后装先撤：如先撤原生 QoS 策略，再撤视频输出/业务引导）
    for change in reversed(snapshot.changes):
        try:
            rec = adapter.rollback(change, snapshot.operation_id)
        except Exception as exc:
            rec = RollbackRecord(
                change_ref=change.ref,
                function_id=change.function_id,
                resource_ref=change.resource_ref,
                action_status='failed',
                verify_status='unknown',
                reason=f'恢复调用异常：{exc}',
            )
        records.append(rec)

    verify_set = {r.verify_status for r in records}
    if verify_set == {'verified_restored'}:
        overall = 'recovered'
    elif 'conflict' in verify_set:
        overall = 'conflict'
    elif 'unknown' in verify_set:
        overall = 'unknown'
    else:
        overall = 'partial'

    return RecoveryReport(
        ref=make_ref('r3-recovery', {'op': snapshot.operation_id, 'status': overall, 'count': len(records)}),
        operation_id=snapshot.operation_id,
        status=overall,
        items=tuple(records),
        recorded_at=clock(),
    )


# ---------------------------------------------------------------------------
# 3. 内置适配器：离线仿真桩（DryRun）与真实三节点 SSH 适配器
# ---------------------------------------------------------------------------


class DryRunFunctionAdapter:
    """离线受控仿真适配器：用于单元测试与无集群时的闭环演练，支持故障与冲突注入。"""

    def __init__(
        self,
        *,
        fail_functions: set[str] | None = None,
        unknown_functions: set[str] | None = None,
        conflict_rollbacks: set[str] | None = None,
    ):
        self.fail_functions = fail_functions or set()
        self.unknown_functions = unknown_functions or set()
        self.conflict_rollbacks = conflict_rollbacks or set()
        self.invoked_order: list[str] = []
        self.rolled_back_order: list[str] = []
        self.seen_upstream: dict[str, dict[str, Any]] = {}

    def invoke(self, node: ScheduledNode, context: DispatchContext) -> StepReceipt:
        fid = node.step.function_id
        self.invoked_order.append(node.task_id)
        self.seen_upstream[node.task_id] = dict(context.upstream_artifacts)
        now = datetime.now(timezone.utc)

        if fid in self.unknown_functions:
            return StepReceipt(
                task_id=node.task_id,
                function_id=fid,
                status='unknown',
                change_state='unknown',
                error_code='timeout_unknown',
                error_message=f'{fid} 请求超时，远端变更状态未确认',
                evidence_refs=(f'dryrun-unknown:{node.task_id}',),
                recorded_at=now,
            )

        if fid in self.fail_functions:
            return StepReceipt(
                task_id=node.task_id,
                function_id=fid,
                status='failed',
                change_state='none',
                error_code='injected_failure',
                error_message=f'{fid} 执行失败（注入故障）',
                evidence_refs=(f'dryrun-fail:{node.task_id}',),
                recorded_at=now,
            )

        # identify 属于只读分析不产生持久化变更，其余三类产生可追踪资源变更与下游透传引用
        changed = fid != 'traffic-identification'
        res_ref = f'res:{fid}:{node.service_id}' if changed else None
        artifacts: dict[str, Any] = {}
        if fid == 'traffic-identification':
            artifacts['flow_ids'] = [f'flow-{node.service_id}-1']
        elif fid == 'business-steering':
            artifacts['route_ref'] = f'route:{node.service_id}'
            artifacts['rollback_metadata'] = {'binding_ref': f'bind:{node.service_id}', 'route_ref': f'route:{node.service_id}'}
        elif fid == 'edge-video-processing':
            artifacts['output_media_ref'] = f'media:{node.service_id}'
            artifacts['rollback_metadata'] = {'output_slot_ref': f'slot:{node.service_id}'}
        elif fid == 'native-assurance':
            artifacts['policy_ref'] = f'qos:{node.service_id}'
            artifacts['rollback_metadata'] = {'binding_ref': f'bind:{node.service_id}', 'policy_ref': f'qos:{node.service_id}'}

        return StepReceipt(
            task_id=node.task_id,
            function_id=fid,
            status='completed',
            change_state='changed' if changed else 'none',
            result_ref=make_ref('dryrun-res', {'task': node.task_id, 'ctx': context.ref}),
            resource_ref=res_ref,
            artifacts=artifacts,
            evidence_refs=(f'dryrun-ok:{node.task_id}',),
            recorded_at=now,
        )

    def rollback(self, change: ChangeRecord, operation_id: str) -> RollbackRecord:
        self.rolled_back_order.append(change.function_id)
        if change.function_id in self.conflict_rollbacks:
            return RollbackRecord(
                change_ref=change.ref,
                function_id=change.function_id,
                resource_ref=change.resource_ref,
                action_status='skipped',
                verify_status='conflict',
                reason=f'{change.resource_ref} 检测到外部新状态冲突，已暂停覆盖',
                evidence_refs=(f'dryrun-conflict:{change.ref}',),
            )
        return RollbackRecord(
            change_ref=change.ref,
            function_id=change.function_id,
            resource_ref=change.resource_ref,
            action_status='executed',
            verify_status='verified_restored',
            evidence_refs=(f'dryrun-restored:{change.ref}',),
        )


class SshFunctionAdapter:
    """面向真实三节点四类 host_worker 实例的受控 HTTP-over-SSH 调用与全自动撤场适配器。"""

    def __init__(
        self,
        *,
        endpoints: dict[str, dict[str, Any]] | None = None,
        runtime_contexts: dict[str, dict[str, Any]] | None = None,
        payload_builder: Callable[[ScheduledNode, DispatchContext], dict[str, Any]] | None = None,
        ssh_runner: Callable[[str, str], dict[str, Any]] | None = None,
        steer_state_dir: str | None = None,
        video_state_dir: str | None = None,
        timeout_seconds: float = 20.0,
    ):
        self.endpoints = endpoints or R3_INSTANCE_ENDPOINTS
        self.runtime_contexts = runtime_contexts or {}
        self.payload_builder = payload_builder
        self.ssh_runner = ssh_runner
        from ..runtime.configuration import runtime_configuration
        video = runtime_configuration().section('video')
        self.steer_state_dir = steer_state_dir or video['gateway_deployment']['state']
        self.video_state_dir = video_state_dir or video['deployment']['state']
        self.timeout_seconds = timeout_seconds

    def _run_remote_script(self, ssh_alias: str, script: str) -> dict[str, Any]:
        """通过既有稳定 SSH 通道向远端 python3 - 喂入受控脚本并解析 JSON 返回。"""
        if self.ssh_runner is not None:
            return self.ssh_runner(ssh_alias, script)
        kwargs = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
        completed = subprocess.run(
            [
                'ssh', '-T', '-o', 'BatchMode=yes',
                '-o', 'ConnectTimeout=25', '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3',
                ssh_alias, 'python3', '-',
            ],
            input=script,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=self.timeout_seconds + 35.0,
            **kwargs,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or 'ssh error').strip()
            raise RuntimeError(f'SSH {ssh_alias} 执行失败：{detail}')
        return json.loads(completed.stdout)

    def _post_loopback(self, ssh_alias: str, url: str, body: dict[str, Any]) -> dict[str, Any]:
        """经 SSH 向远端 loopback 管理口发送 JSON POST。"""
        cfg_json = json.dumps({'url': url, 'body': body, 'timeout': self.timeout_seconds}, ensure_ascii=False)
        return self._run_remote_script(ssh_alias, _REMOTE_POST_TEMPLATE.format(cfg_literal=json.dumps(cfg_json)))

    def invoke(self, node: ScheduledNode, context: DispatchContext) -> StepReceipt:
        from .live_payloads import build_live_invoke_payload, extract_receipt_artifacts

        meta = self.endpoints[node.step.function_id]
        url = meta['control_url'].rstrip('/') + '/invoke'
        body = (
            self.payload_builder(node, context)
            if self.payload_builder is not None
            else build_live_invoke_payload(node, context, self.runtime_contexts)
        )
        resp = self._post_loopback(meta['ssh_alias'], url, body)
        now = datetime.now(timezone.utc)
        if not resp.get('ok'):
            return StepReceipt(
                task_id=node.task_id,
                function_id=node.step.function_id,
                status='failed',
                change_state='unknown',
                error_code='remote_http_error',
                error_message=str(resp.get('error') or '远端调用失败'),
                recorded_at=now,
            )
        data = resp['data']
        extra_rb = (
            self.runtime_contexts.get(f'{node.service_id}:{node.step.function_id}')
            or self.runtime_contexts.get(node.step.function_id)
            or {}
        ).get('rollback_metadata')
        artifacts = extract_receipt_artifacts(node.step.function_id, data, body, extra_rb)
        return StepReceipt(
            task_id=node.task_id,
            function_id=node.step.function_id,
            status=data.get('status', 'unknown'),
            change_state=data.get('change_state', 'unknown'),
            result_ref=data.get('ref'),
            resource_ref=f'{node.step.function_id}:{node.service_id}',
            artifacts=artifacts,
            error_code=(data.get('error') or {}).get('code') if isinstance(data.get('error'), dict) else None,
            error_message=(data.get('error') or {}).get('message') if isinstance(data.get('error'), dict) else None,
            evidence_refs=tuple(data.get('evidence_refs') or ()),
            recorded_at=now,
        )

    def rollback(self, change: ChangeRecord, operation_id: str) -> RollbackRecord:
        """按实例类型执行实网受控撤场（原生保障 /withdraw、引导路由解绑、视频临时凭证撤销）。"""
        from .live_payloads import build_assure_withdraw_payload

        if change.function_id == 'native-assurance':
            meta = self.endpoints['native-assurance']
            wd_payload = build_assure_withdraw_payload(change, operation_id)
            resp = self._post_loopback(meta['ssh_alias'], meta['control_url'].rstrip('/') + '/withdraw', wd_payload)
            if resp.get('ok'):
                return RollbackRecord(
                    change_ref=change.ref,
                    function_id=change.function_id,
                    resource_ref=change.resource_ref,
                    action_status='executed',
                    verify_status='verified_restored',
                    evidence_refs=(make_ref('ssh-withdraw', resp['data']),),
                )
            return RollbackRecord(
                change_ref=change.ref,
                function_id=change.function_id,
                resource_ref=change.resource_ref,
                action_status='failed',
                verify_status='unknown',
                reason=str(resp.get('error')),
            )

        if change.function_id == 'business-steering':
            binding_ref = change.rollback_metadata.get('binding_ref')
            if not binding_ref:
                return RollbackRecord(
                    change_ref=change.ref,
                    function_id=change.function_id,
                    resource_ref=change.resource_ref,
                    action_status='skipped',
                    verify_status='not_restored',
                    reason='缺少撤场所需 binding_ref，暂停自动解绑',
                )
            meta = self.endpoints['business-steering']
            cfg_json = json.dumps({
                'state_dir': self.steer_state_dir,
                'binding_ref': binding_ref,
                'service_id': change.service_id,
            }, ensure_ascii=False)
            resp = self._run_remote_script(
                meta['ssh_alias'], _REMOTE_STEER_CLEANUP_TEMPLATE.format(cfg_literal=json.dumps(cfg_json))
            )
            if resp.get('ok') and resp.get('route_absent'):
                return RollbackRecord(
                    change_ref=change.ref,
                    function_id=change.function_id,
                    resource_ref=change.resource_ref,
                    action_status='executed',
                    verify_status='verified_restored',
                    evidence_refs=(make_ref('ssh-steer-cleanup', resp),),
                )
            return RollbackRecord(
                change_ref=change.ref,
                function_id=change.function_id,
                resource_ref=change.resource_ref,
                action_status='failed',
                verify_status='not_restored',
                reason=str(resp.get('error') or '引导路由撤销后仍未确认清空'),
            )

        if change.function_id == 'edge-video-processing':
            meta = self.endpoints['edge-video-processing']
            cfg_json = json.dumps({
                'state_dir': self.video_state_dir,
                'service_id': change.service_id,
            }, ensure_ascii=False)
            resp = self._run_remote_script(
                meta['ssh_alias'], _REMOTE_VIDEO_CLEANUP_TEMPLATE.format(cfg_literal=json.dumps(cfg_json))
            )
            if resp.get('ok') and resp.get('access_absent'):
                return RollbackRecord(
                    change_ref=change.ref,
                    function_id=change.function_id,
                    resource_ref=change.resource_ref,
                    action_status='executed',
                    verify_status='verified_restored',
                    evidence_refs=(make_ref('ssh-video-cleanup', resp),),
                )
            return RollbackRecord(
                change_ref=change.ref,
                function_id=change.function_id,
                resource_ref=change.resource_ref,
                action_status='failed',
                verify_status='not_restored',
                reason=str(resp.get('error') or '视频输出访问凭证撤销后仍未确认清空'),
            )

        return RollbackRecord(
            change_ref=change.ref,
            function_id=change.function_id,
            resource_ref=change.resource_ref,
            action_status='skipped',
            verify_status='not_restored',
            reason=f'未定义 {change.function_id} 的自动撤场处理器',
        )
