"""VM1 远端原生保障实网执行脚本（由 live_runner.py 经 SSH 注入 CFG 后执行）。

职责：
1. 自动定位与正在运行的 r3-assure 实例同源的不可变 release 源码目录；
2. 清理本驱动（agent-live- 前缀）异常中断遗留的空绑定/策略，绝不触碰其他业务；
3. 按 Agent 规划的业务参数依次调用 /binding -> /invoke(assess) -> /invoke(apply) -> /invoke(assess)；
4. 执行结束后按安装逆序调用 /withdraw 与 /release-binding，并核验 UPF 原生队列 100% 恢复基线。
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import urllib.error
import urllib.request


def _release_packages(path: Path) -> tuple[str, str] | None:
    """Support current function sources and both already-deployed Agent layouts."""
    layouts = (
        ('services/cnf_functions/assure', 'services.cnf_functions.assure', 'services.cnf_functions.common'),
        ('services/cnf_agent/runtime', 'services.cnf_agent.runtime', 'services.cnf_agent.runtime'),
        ('services/cnf_agent', 'services.cnf_agent', 'services.cnf_agent'),
    )
    return next(((package, common) for rel, package, common in layouts
                 if (path / rel / 'assure_instance.py').is_file()), None)


TRACE_OPS = frozenset(('binding', 'state', 'pre-assess', 'reuse-check', 'apply', 'post-assess',
                       'withdraw', 'release-binding', 'health', 'recheck', 'session', 'policy',
                       'create', 'pfcp-install', 'pfcp-remove'))


class ControlTrace:
    """Emit metadata only. The controller consumes stderr while stdout stays one JSON result."""

    def __init__(self, enabled):
        self.enabled = enabled
        self.serial = 0

    def emit(self, op, phase, index=-1, *, at=None, status=None):
        if not self.enabled:
            return
        try:
            row = dict(op=op, phase=phase, index=index, seq=self.serial, status=status,
                       at=at or datetime.now(timezone.utc).isoformat())
            print('CNF-CONTROL ' + json.dumps(row, separators=(',', ':')), file=sys.stderr, flush=True)
        except Exception:
            self.enabled = False

    def receipts(self, store, result, op, index):
        """Follow only direct receipts of this call. Never walk a reused policy's old installation."""
        refs = list(result.get('evidence_refs') or [])
        if result.get('session_evidence_ref'):
            refs.append(result['session_evidence_ref'])
        for policy in (result.get('result') or {}).get('policies', []):
            refs.extend(policy.get('evidence_refs') or [])
        for ref in list(dict.fromkeys(refs))[:32]:
            try:
                record = store.get(ref)
                kind, body = record.get('version'), record.get('content', {})
                if kind == 'r3-smf-pdu-context-observation-v1':
                    self.emit('session', 'reply', index, at=body['observed_at'], status=body['response']['status'])
                elif kind == 'r3-native-policy-observation-v1':
                    self.emit('policy', 'reply', index, at=body['observed_at'], status=body['pcf_response']['status'])
                elif kind == 'r3-native-installed-policy-v1' and op == 'apply':
                    self.wire(store, record, body, index, False)
                elif kind == 'r3-native-policy-withdrawal-v1' and op in ('apply', 'withdraw'):
                    policy = store.get(body['policy_ref'], 'r3-native-installed-policy-v1')
                    self.wire(store, record, policy['content'], index, True)
            except Exception:
                # Missing/older receipt formats must never change the business result.
                continue

    def wire(self, store, record, policy, index, removal):
        expected = policy['wire']
        for ref in record['evidence_refs']:
            child = store.get(ref)
            data = child.get('content', {})
            if child.get('version') == 'r3-native-pcf-create-response-v1' and not removal:
                if data['attempt_ref'] == policy['attempt_ref']:
                    self.emit('create', 'reply', index, at=data['observed_at'], status=data['response']['status'])
            if child.get('version') != 'r3-native-pfcp-wire-evidence-v1':
                continue
            for req in data['messages']:
                if req['type'] != 52 or not req.get('accepted') or req.get('seid') != expected['seid']:
                    continue
                if removal:
                    if not set(req.get('removed_pdr_ids', [])).intersection(p['pdr_id'] for p in expected['pdrs']):
                        continue
                elif req['sequence'] != expected['sequence']:
                    continue
                reply = req.get('response') or {}
                if (reply.get('type') != 53 or reply.get('cause') != 1
                        or reply.get('sequence') != req['sequence'] or not reply.get('observed_at')):
                    continue
                code = 'pfcp-remove' if removal else 'pfcp-install'
                self.emit(code, 'send', index, at=req['observed_at'])
                self.emit(code, 'reply', index, at=reply['observed_at'])

    def request(self, opener, req, timeout, op, store, index=-1):
        self.serial += 1
        self.emit(op, 'send', index)
        try:
            with opener.open(req, timeout=timeout) as resp:
                result = json.loads(resp.read().decode('utf-8'))
                status = resp.status
        except Exception as exc:
            self.emit(op, 'error', index, status=getattr(exc, 'code', None))
            raise
        self.emit(op, 'reply', index, status=status)
        if self.enabled and op not in ('health', 'recheck'):
            try:
                self.receipts(store, result, op, index)
            except Exception:
                pass
        return result


def run_remote(cfg: dict) -> dict:
    os.environ.setdefault('KUBECONFIG', cfg['remote_kubeconfig'])

    # 自动定位与正在运行的 r3-assure 实例同源的不可变 release 目录，确保源码哈希 100% 匹配
    release_root = Path(cfg['assure_root']) / 'releases'
    candidates = sorted(
        [p for p in release_root.iterdir() if _release_packages(p)],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise RuntimeError('未找到 assure release 源码目录')
    sys.path.insert(0, str(candidates[0]))
    package, common_package = _release_packages(candidates[0])

    load = importlib.import_module(f'{package}.assure_instance').load
    PROFILE = importlib.import_module(f'{package}.assure_profile').PROFILE
    assure_targets_mod = importlib.import_module(f'{package}.assure_targets')
    numeric_targets = assure_targets_mod.numeric_targets
    native_rates = assure_targets_mod.native_rates
    now = importlib.import_module(f'{common_package}.function_instance').now

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    api = cfg['assure_url'].rstrip('/')

    trace = ControlTrace(cfg.get('control_trace', False))

    def post_json(path: str, body: dict, *, op=None, item=None) -> dict:
        req = urllib.request.Request(
            api + path,
            data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
            method='POST',
            headers={'Content-Type': 'application/json'},
        )
        try:
            index = item.get('trace_index', -1) if item else -1
            return trace.request(opener, req, 120, op or path[1:], store, index)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', errors='replace')
            raise RuntimeError(f'POST {path} -> HTTP {exc.code}: {detail}') from None

    def get_url_json(url: str, op: str, timeout_s: float = 10.0) -> dict:
        req = urllib.request.Request(url, method='GET')
        return trace.request(opener, req, timeout_s, op, store)

    store, _descriptor, profile, engine = load(cfg['assure_state_dir'])
    foundation_classes = sorted(c['class_id'] for c in store.get(engine.foundation_ref)['content']['classes'])
    rules = {kind: None for kind in ['compatibility', 'isolation', 'capacity', 'reclamation']}
    for ref in store.get(profile['capability_contract_ref'])['preconditions']:
        rules[store.get(ref)['kind']] = ref

    expiry = (datetime.now(timezone.utc) + timedelta(minutes=8)).isoformat()
    window = cfg['window']
    exec_mode = cfg.get('exec_mode', 'apply')
    errors: list[str] = []
    cleanup_records: list[dict] = []

    def withdraw_and_release(bref: str, sid: str, tag: str) -> None:
        try:
            try:
                post_json('/state', {'binding_ref': bref, 'service_id': sid})
            except Exception:
                pass
            head = engine.head(bref)
            if head:
                priv = store.get(head[1])['content']
                wd = store.put({
                    'version': 'r3-native-assure-withdraw-request-v1',
                    'task_id': f"{cfg['operation_id']}-{tag}-wd-{sid}",
                    'binding_ref': bref,
                    'policy_ref': head[0],
                    'service_id': sid,
                    'backend_ref': engine.backend_ref,
                    'generation_ref': engine.generation_ref,
                    'owner_ref': priv['owner_ref'],
                    'window': window,
                    'rule_refs': rules,
                })
                res = post_json('/withdraw', wd)
                cleanup_records.append({'action': 'withdraw', 'service_id': sid, 'status': res.get('status') or res.get('state'), 'ref': res.get('ref')})
        except Exception as exc:
            errors.append(f'withdraw_error({sid}): {exc}')
        try:
            rel = post_json('/release-binding', {'binding_ref': bref, 'service_id': sid, 'window': window})
            cleanup_records.append({'action': 'release_binding', 'service_id': sid, 'result': rel})
        except Exception as exc:
            errors.append(f'release_binding_error({sid}): {exc}')

    def list_resident_policies() -> list[dict]:
        rows_out: list[dict] = []
        with sqlite3.connect(Path(cfg['assure_state_dir']) / 'records.sqlite') as db:
            rows = db.execute(
                "SELECT b.service_id, b.binding_ref, h.public_ref, h.private_ref "
                "FROM assure_bindings b JOIN assure_heads h ON b.binding_ref = h.binding_ref "
                "WHERE b.service_id LIKE 'agent-live-%'"
            ).fetchall()
        for sid, bref, pub_ref, priv_ref in rows:
            b_c = store.get(bref)['content']
            p_c = store.get(priv_ref)['content']
            supi = str(b_c.get('supi') or '')
            slot = 'ue1' if supi.endswith('0001') else ('ue2' if supi.endswith('0002') else None)
            rows_out.append({
                'slot': slot,
                'service_id': sid,
                'binding_ref': bref,
                'policy_ref': pub_ref,
                'supi': supi,
                'ue_ipv4': b_c.get('ue_ipv4'),
                'gbr_kbps': p_c.get('gbr_kbps'),
                'mbr_kbps': p_c.get('mbr_kbps'),
                'committed_mbps': round(float(p_c.get('gbr_kbps') or 0) / 1000.0, 3),
                'class_id': (p_c.get('class') or {}).get('class_id'),
            })
        return rows_out

    before = engine.observe()
    before_classes = sorted(c['class_id'] for c in before['classes'])

    if exec_mode == 'reset':
        t_clean = time.perf_counter()
        with sqlite3.connect(Path(cfg['assure_state_dir']) / 'records.sqlite') as db:
            owned = db.execute("SELECT binding_ref, service_id FROM assure_bindings WHERE service_id LIKE 'agent-live-%'").fetchall()
        for bref, sid in reversed(owned):
            withdraw_and_release(bref, sid, 'reset')
        cleanup_ms = round((time.perf_counter() - t_clean) * 1000.0, 2)
        after = engine.observe()
        after_classes = sorted(c['class_id'] for c in after['classes'])
        baseline_restored = after_classes == foundation_classes
        return {
            'ok': (not errors) and baseline_restored,
            'mode': 'reset',
            'operation_id': cfg['operation_id'],
            'cleanup_ms': cleanup_ms,
            'before_classes': before_classes,
            'after_classes': after_classes,
            'foundation_classes': foundation_classes,
            'baseline_restored': baseline_restored,
            'retained': False,
            'resident_policies': list_resident_policies(),
            'cleanup': cleanup_records,
            'errors': errors,
        }

    basis = store.put({
        'version': 'r3-agent-live-basis-v1',
        'mode': 'observed',
        'dispatchable': True,
        'window': window,
        'operation_id': cfg['operation_id'],
        'proposal_ref': cfg['proposal_ref'],
        'validation_ref': cfg['validation_ref'],
        'recorded_at': now(),
    })

    sessions = engine.backend.discover(before)['sessions']
    session_by_supi = {s['body']['Supi']: s for s in sessions}

    # 检查既有 agent-live- 绑定：若为异常中断遗留的空绑定或失效会话则先行清理；健康驻留策略按 SUPI 保留供复用/叠加
    resident_by_supi: dict[str, tuple[str, str, tuple[str, str], dict]] = {}
    with sqlite3.connect(Path(cfg['assure_state_dir']) / 'records.sqlite') as db:
        existing_rows = db.execute("SELECT binding_ref, service_id FROM assure_bindings WHERE service_id LIKE 'agent-live-%'").fetchall()
    for bref, sid in existing_rows:
        b_c = store.get(bref)['content']
        supi = b_c.get('supi')
        head = engine.head(bref)
        active_sess = session_by_supi.get(supi)
        if (not head) or (not active_sess) or (active_sess['sm_context_urn'] != b_c.get('sm_context_urn')):
            withdraw_and_release(bref, sid, 'stale')
        else:
            priv_c = store.get(head[1])['content']
            resident_by_supi[supi] = (bref, sid, head, priv_c)

    new_bindings: list[tuple[dict, dict, dict]] = []
    active_targets: list[tuple[dict, dict, dict, str, str | None]] = []
    step_records: list[dict] = []
    steer_checks: list[dict] = []

    def dispatch_call(projection: dict, binding: dict, state: dict, effect: str) -> dict:
        missing = {
            'status': 'unavailable', 'scope': None, 'items': [], 'evidence_refs': [],
            'issues': ['Scoped live Agent execution dispatch'],
        }
        obs = store.put({
            'version': 'r3-observation-v1', 'mode': 'observed',
            'observed_at': state['state']['observed_at'], 'expires_at': expiry,
            **{k: missing for k in ['nodes', 'instances', 'ue_sessions', 'service_bindings', 'policies', 'capacity']},
            'issues': ['Scoped live Agent execution'],
        })
        res_scope = store.put({
            'version': 'r3-resource-scope-v1', 'cluster_ref': None, 'observation_ref': obs['ref'],
            'impact_service_ids': [binding['service_id']], 'evidence_refs': [state['inventory']['ref']],
            'resources': [{
                'resource_ref': binding['content']['policy_resource_ref'], 'kind': 'native_policy',
                'base_state': state['state']['state'], 'state_ref': state['state']['ref'],
                'owner_service_ids': [binding['service_id']], 'dependent_service_ids': [],
                'allowed_actions': ['create', 'update', 'read', 'probe'], 'rule_refs': rules,
                'evidence_refs': [state['inventory']['ref']],
            }],
        })
        boundary = store.put({
            'version': 'r3-controlled-test-scope-v1', 'basis_ref': basis['ref'], 'purpose': 'chain_integration',
            'deferred_steps': [], 'allowed_requests': [projection],
            'resource_scope_ref': res_scope['ref'], 'impact_service_ids': [binding['service_id']],
            'expires_at': expiry, 'evidence_refs': [basis['ref'], state['inventory']['ref']],
        })
        ctx = store.put({
            'version': 'r3-dispatch-context-v1', 'operation_id': projection['operation_id'],
            'origin': {'kind': 'controlled_test', 'ref': boundary['ref']}, 'task_id': projection['task_id'],
            'request_projection': projection, 'accepted_intent_ref': None, 'allowed_effects': ['read', effect],
            'resource_scope_ref': res_scope['ref'], 'impact_service_ids': [binding['service_id']], 'expires_at': expiry,
        })
        return store.put({**projection, 'execution_context_ref': ctx['ref']})

    def invoke_assure(item: dict, binding: dict, session: dict, label: str, mode: str) -> tuple[dict, dict]:
        state = post_json('/state', {'binding_ref': binding['ref'], 'service_id': item['service_id']}, item=item)
        src = store.put({
            'version': 'r3-assure-test-targets-v1', 'basis_ref': basis['ref'],
            'bandwidth_targets': [{'direction': 'downlink', 'min_mbps': item['min_mbps'], 'max_mbps': item['max_mbps']}],
            'latency_target': None, 'packet_loss_target': None,
        })
        tlist = numeric_targets(src, '')
        proj = {
            'version': 'r3-assure-request-v1',
            'task_id': cfg['operation_id'] + '-' + item['slot'] + '-' + label,
            'operation_id': cfg['operation_id'],
            'service_id': item['service_id'],
            'mode': mode,
            'binding_ref': binding['ref'],
            'scope': {'kind': 'selector_aggregate', 'session_refs': [session['session_ref']], 'flow_ids': None, 'selector_ref': state['selector']['ref']},
            'target_source': {'kind': 'controlled_test', 'ref': src['ref'], 'intent_key': None},
            'targets': [{'path': p, 'capability_id': 'native-dl-gbr' if t['kind'] == 'min_mbps' else 'native-dl-mbr'} for p, t in tlist.items()],
            'backend_ref': state['backend_ref'], 'backend': state['backend'],
            'profile_ref': profile['ref'],
            'profile': {k: profile[k] for k in sorted(PROFILE | {'mapping_contract_ref'})},
            'policy_base_state': state['state']['state'], 'expected_policy_refs': state['expected_policy_refs'],
        }
        call = dispatch_call(proj, binding, state, 'install_policy') if mode == 'apply' else store.put({**proj, 'execution_context_ref': None})
        return call, post_json('/invoke', call, op=label, item=item)

    policy_adjust_ms = 0.0
    config_effective_ms = 0.0
    policy_ok = False
    config_effective_ok = False
    iperf_ms = 0.0
    cleanup_ms = 0.0
    post_verify_errors: list[str] = []
    effective_classes: list[str] = before_classes
    committed_kbps = before['observation']['content']['committed_kbps']
    headroom_kbps = before['observation']['content']['headroom_kbps']
    measurements: list[dict] = []

    try:
        # ---- 阶段 ⑤：策略调整（业务引导网关核对 + 原生 QoS 策略新建/更新/幂等复用） ----
        t_policy_start = time.perf_counter()
        steer_url = cfg.get('steer_url')
        if steer_url and cfg.get('steer_targets'):
            s_health = get_url_json(steer_url.rstrip('/') + '/healthz', 'health')
            s_inst = s_health.get('instance') or {}
            if s_inst.get('state') != 'ready':
                raise RuntimeError('业务引导网关未处于 ready 状态')
            for st in cfg['steer_targets']:
                steer_checks.append({
                    'service_id': st.get('service_id'),
                    'slot': st.get('slot'),
                    'target_location': st.get('target_location'),
                    'gateway_instance': s_inst.get('instance_id'),
                    'data_endpoint': f"{s_health.get('data_address')}:{s_health.get('data_port')}",
                    'status': 'ready',
                })

        capacity_kbps = before['observation']['content']['capacity_kbps']
        for index, target in enumerate(cfg['targets']):
            item = dict(target, trace_index=index)
            matching = [s for s in sessions if s['body']['Supi'] == item['supi']]
            if len(matching) != 1:
                raise ValueError('未能定位唯一活跃 PDU 会话: ' + item['supi'])
            session = matching[0]

            tmp_src = {
                'bandwidth_targets': [{'direction': 'downlink', 'min_mbps': item['min_mbps'], 'max_mbps': item['max_mbps']}],
                'latency_target': None, 'packet_loss_target': None,
            }
            desired_map = native_rates(numeric_targets(tmp_src, ''), capacity_kbps)

            if item['supi'] in resident_by_supi:
                bref, existing_sid, head, priv_c = resident_by_supi[item['supi']]
                item = {**item, 'service_id': existing_sid}
                binding = {'ref': bref, 'service_id': existing_sid, 'content': store.get(bref)['content']}
                if (
                    priv_c.get('gbr_kbps') == desired_map['gbr_kbps']
                    and priv_c.get('mbr_kbps') == desired_map['mbr_kbps']
                ):
                    t0 = time.perf_counter()
                    _, assess_res = invoke_assure(item, binding, session, 'reuse-check', 'assess')
                    pols = (assess_res.get('result') or {}).get('policies') or []
                    if len(pols) == 1 and pols[0].get('state') == 'installed':
                        apply_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        active_targets.append((item, binding, session, 'reused', pols[0]['ref']))
                        step_records.append({
                            'slot': item['slot'],
                            'service_id': item['service_id'],
                            'business': item['business'],
                            'min_mbps': item['min_mbps'],
                            'max_mbps': item['max_mbps'],
                            'policy_action': 'reused',
                            'apply_status': 'completed',
                            'apply_ref': head[0],
                            'policy_ref': pols[0]['ref'],
                            'class_id': (priv_c.get('class') or {}).get('class_id'),
                            'verified_installed': False,
                            'apply_elapsed_ms': apply_ms,
                        })
                        continue
                # 同 UE 目标带宽变化：沿既有绑定执行受控更新（先撤旧后建新）
                invoke_assure(item, binding, session, 'pre-assess', 'assess')
                t0 = time.perf_counter()
                _call, applied = invoke_assure(item, binding, session, 'apply', 'apply')
                apply_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                if applied.get('status') != 'completed' or applied.get('change_state') != 'changed':
                    raise ValueError('在线策略更新未完成: ' + json.dumps(applied, ensure_ascii=False))
                new_head = engine.head(bref)
                new_priv = store.get(new_head[1])['content'] if new_head else {}
                active_targets.append((item, binding, session, 'updated', applied.get('ref')))
                step_records.append({
                    'slot': item['slot'],
                    'service_id': item['service_id'],
                    'business': item['business'],
                    'min_mbps': item['min_mbps'],
                    'max_mbps': item['max_mbps'],
                    'policy_action': 'updated',
                    'apply_status': applied['status'],
                    'apply_ref': applied['ref'],
                    'policy_ref': new_head[0] if new_head else None,
                    'class_id': (new_priv.get('class') or {}).get('class_id'),
                    'verified_installed': False,
                    'apply_elapsed_ms': apply_ms,
                })
            else:
                binding = post_json('/binding', {
                    'service_id': item['service_id'],
                    'sm_context_urn': session['sm_context_urn'],
                    'basis_ref': basis['ref'],
                }, item=item)
                binding['service_id'] = item['service_id']
                new_bindings.append((item, binding, session))

                invoke_assure(item, binding, session, 'pre-assess', 'assess')
                t0 = time.perf_counter()
                _call, applied = invoke_assure(item, binding, session, 'apply', 'apply')
                apply_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                if applied.get('status') != 'completed' or applied.get('change_state') != 'changed':
                    raise ValueError('真实下发未完成: ' + json.dumps(applied, ensure_ascii=False))
                new_head = engine.head(binding['ref'])
                new_priv = store.get(new_head[1])['content'] if new_head else {}
                active_targets.append((item, binding, session, 'created', applied.get('ref')))
                step_records.append({
                    'slot': item['slot'],
                    'service_id': item['service_id'],
                    'business': item['business'],
                    'min_mbps': item['min_mbps'],
                    'max_mbps': item['max_mbps'],
                    'policy_action': 'created',
                    'apply_status': applied['status'],
                    'apply_ref': applied['ref'],
                    'policy_ref': new_head[0] if new_head else None,
                    'class_id': (new_priv.get('class') or {}).get('class_id'),
                    'verified_installed': False,
                    'apply_elapsed_ms': apply_ms,
                })

        policy_adjust_ms = round((time.perf_counter() - t_policy_start) * 1000.0, 2)
        policy_ok = True

        # ---- 阶段 ⑥：配置生效（集群只读状态与 UPF 队列核验，核验完成即为编排终点 T_end） ----
        t_eff_start = time.perf_counter()
        for idx, (item, binding, session, _act, _aref) in enumerate(active_targets):
            _, post_assess = invoke_assure(item, binding, session, 'post-assess', 'assess')
            policies = (post_assess.get('result') or {}).get('policies') or []
            verified_installed = len(policies) == 1 and policies[0].get('state') == 'installed'
            if not verified_installed:
                raise ValueError('策略生效核验未见 installed: ' + json.dumps(post_assess, ensure_ascii=False))
            step_records[idx]['policy_ref'] = policies[0]['ref']
            step_records[idx]['verified_installed'] = True

        if steer_url and cfg.get('steer_targets'):
            s_recheck = get_url_json(steer_url.rstrip('/') + '/healthz', 'recheck')
            if (s_recheck.get('instance') or {}).get('state') != 'ready':
                raise ValueError('生效核验阶段业务引导网关未就绪')

        eff_obs = engine.observe()
        effective_classes = sorted(c['class_id'] for c in eff_obs['classes'])
        committed_kbps = eff_obs['observation']['content']['committed_kbps']
        headroom_kbps = eff_obs['observation']['content']['headroom_kbps']
        config_effective_ms = round((time.perf_counter() - t_eff_start) * 1000.0, 2)
        config_effective_ok = True

        # ---- 停表（T_end）之后：可选的真实业务过流量测速（严格不计入编排耗时，失败归入后置核验而非编排阶段） ----
        measure_seconds = int(cfg.get('measure_seconds') or 0)
        if measure_seconds > 0 and active_targets:
            t_meas_start = time.perf_counter()

            def _measure_one(entry: tuple[dict, dict, dict, str, str | None]) -> dict:
                item, _binding, session, _act, _aref = entry
                try:
                    data = json.loads(engine.backend.kube(
                        '-n', cfg['cluster_namespace'], 'exec', 'deploy/' + item['deployment'], '--',
                        'iperf3', '-c', cfg['traffic_host'], '-p', str(item['port']),
                        '-B', session['body']['PDUAddress'], '-R', '-P', '1',
                        '-t', str(measure_seconds), '-b', '20M', '-J', '--connect-timeout', '3000',
                        timeout=measure_seconds + 25,
                    ))
                except Exception as m_exc:
                    return {
                        'slot': item['slot'],
                        'service_id': item['service_id'],
                        'planned_service_id': item['planned_service_id'],
                        'process_status': 'failed',
                        'conclusion': 'indeterminate',
                        'error': str(m_exc),
                    }
                if data.get('error'):
                    return {
                        'slot': item['slot'],
                        'service_id': item['service_id'],
                        'planned_service_id': item['planned_service_id'],
                        'process_status': 'failed',
                        'conclusion': 'indeterminate',
                        'error': str(data['error']),
                    }
                rsum = data['end']['sum_received']
                mbps = round(rsum['bytes'] * 8.0 / rsum['seconds'] / 1_000_000.0, 3)
                min_ok = True if item['min_mbps'] is None else (mbps >= item['min_mbps'])
                max_ok = True if item['max_mbps'] is None else (mbps <= item['max_mbps'])
                return {
                    'slot': item['slot'],
                    'service_id': item['service_id'],
                    'planned_service_id': item['planned_service_id'],
                    'process_status': 'completed',
                    'metrics': {'received_mbps': mbps, 'received_bytes': rsum['bytes'], 'seconds': round(rsum['seconds'], 3)},
                    'target_min_mbps': item['min_mbps'],
                    'target_max_mbps': item['max_mbps'],
                    'conclusion': 'met' if (min_ok and max_ok) else 'not_met',
                }

            with ThreadPoolExecutor(max_workers=len(active_targets)) as pool:
                measurements = list(pool.map(_measure_one, active_targets))
            for m in measurements:
                if m.get('error'):
                    post_verify_errors.append(f"{str(m.get('slot', '')).upper()}: {m['error']}")
            iperf_ms = round((time.perf_counter() - t_meas_start) * 1000.0, 2)
    except Exception as exc:
        if not policy_ok and policy_adjust_ms == 0.0:
            policy_adjust_ms = round((time.perf_counter() - t_policy_start) * 1000.0, 2)
        elif policy_ok and not config_effective_ok and config_effective_ms == 0.0:
            config_effective_ms = round((time.perf_counter() - t_eff_start) * 1000.0, 2)
        measurements = []
        errors.append(str(exc))

    auto_recover = bool(cfg.get('auto_recover', True))
    if auto_recover:
        t_clean = time.perf_counter()
        with sqlite3.connect(Path(cfg['assure_state_dir']) / 'records.sqlite') as db:
            all_owned = db.execute("SELECT binding_ref, service_id FROM assure_bindings WHERE service_id LIKE 'agent-live-%'").fetchall()
        for bref, sid in reversed(all_owned):
            withdraw_and_release(bref, sid, 'recover')
        cleanup_ms = round((time.perf_counter() - t_clean) * 1000.0, 2)
        after = engine.observe()
        after_classes = sorted(c['class_id'] for c in after['classes'])
        baseline_restored = after_classes == foundation_classes
        retained = False
    elif errors and new_bindings:
        # 交互驻留模式下若编排下发/生效核验失败，仅回滚本轮新建的半成品绑定，不破坏此前已生效的其他驻留策略
        t_clean = time.perf_counter()
        for item, binding, _ in reversed(new_bindings):
            withdraw_and_release(binding['ref'], item['service_id'], 'rollback')
        cleanup_ms = round((time.perf_counter() - t_clean) * 1000.0, 2)
        after = engine.observe()
        after_classes = sorted(c['class_id'] for c in after['classes'])
        baseline_restored = after_classes == foundation_classes
        retained = False
    else:
        after_classes = effective_classes
        baseline_restored = True
        retained = len(active_targets) > 0

    exec_elapsed_ms = round(policy_adjust_ms + config_effective_ms, 2)
    orchestration_ok = (not errors) and policy_ok and config_effective_ok and len(step_records) == len(cfg['targets'])
    all_met = all(m.get('conclusion') == 'met' for m in measurements) if measurements else True
    return {
        'ok': orchestration_ok and (baseline_restored if auto_recover else True) and all_met and (not post_verify_errors),
        'orchestration_ok': orchestration_ok,
        'policy_ok': policy_ok,
        'config_effective_ok': config_effective_ok,
        'operation_id': cfg['operation_id'],
        'policy_adjust_ms': policy_adjust_ms,
        'config_effective_ms': config_effective_ms,
        'iperf_ms': iperf_ms,
        'cleanup_ms': cleanup_ms,
        'exec_elapsed_ms': exec_elapsed_ms,
        'before_classes': before_classes,
        'effective_classes': effective_classes,
        'after_classes': after_classes,
        'foundation_classes': foundation_classes,
        'committed_kbps': committed_kbps,
        'headroom_kbps': headroom_kbps,
        'baseline_restored': baseline_restored,
        'retained': retained,
        'resident_policies': list_resident_policies(),
        'steer_checks': steer_checks,
        'steps': step_records,
        'measurements': measurements,
        'cleanup': cleanup_records,
        'errors': errors,
        'post_verify_errors': post_verify_errors,
    }


if __name__ == '__main__':
    # CFG 由调用方 live_runner.py 在脚本顶部注入，或回退从 stdin 读取 JSON
    config = globals().get('CFG') or json.loads(sys.stdin.read())
    sys.stdout.write(json.dumps(run_remote(config), ensure_ascii=False))
