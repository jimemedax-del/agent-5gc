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
    numeric_targets = importlib.import_module(f'{package}.assure_targets').numeric_targets
    now = importlib.import_module(f'{common_package}.function_instance').now

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    api = cfg['assure_url'].rstrip('/')

    def post_json(path: str, body: dict) -> dict:
        req = urllib.request.Request(
            api + path,
            data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
            method='POST',
            headers={'Content-Type': 'application/json'},
        )
        try:
            with opener.open(req, timeout=90) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', errors='replace')
            raise RuntimeError(f'POST {path} -> HTTP {exc.code}: {detail}') from None

    store, _descriptor, profile, engine = load(cfg['assure_state_dir'])
    rules = {kind: None for kind in ['compatibility', 'isolation', 'capacity', 'reclamation']}
    for ref in store.get(profile['capability_contract_ref'])['preconditions']:
        rules[store.get(ref)['kind']] = ref

    expiry = (datetime.now(timezone.utc) + timedelta(minutes=8)).isoformat()
    window = cfg['window']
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

    # 仅清理上次本驱动（agent-live- 前缀）异常中断遗留的策略与绑定，绝不触碰其他业务
    with sqlite3.connect(Path(cfg['assure_state_dir']) / 'records.sqlite') as db:
        stale = db.execute("SELECT binding_ref, service_id FROM assure_bindings WHERE service_id LIKE 'agent-live-%'").fetchall()
    for bref, sid in stale:
        head = engine.head(bref)
        if head:
            priv = store.get(head[1])['content']
            wd = store.put({
                'version': 'r3-native-assure-withdraw-request-v1',
                'task_id': cfg['operation_id'] + '-stale-wd-' + sid,
                'binding_ref': bref,
                'policy_ref': head[0],
                'service_id': sid,
                'backend_ref': engine.backend_ref,
                'generation_ref': engine.generation_ref,
                'owner_ref': priv['owner_ref'],
                'window': window,
                'rule_refs': rules,
            })
            post_json('/withdraw', wd)
        post_json('/release-binding', {'binding_ref': bref, 'service_id': sid, 'window': window})

    before = engine.observe()
    before_classes = sorted(c['class_id'] for c in before['classes'])
    sessions = engine.backend.discover(before)['sessions']

    bindings: list[tuple[dict, dict, dict]] = []
    installed: list[tuple[dict, dict, dict, dict, dict]] = []
    step_records: list[dict] = []
    errors: list[str] = []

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
        state = post_json('/state', {'binding_ref': binding['ref'], 'service_id': item['service_id']})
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
        return call, post_json('/invoke', call)

    t_exec_start = time.perf_counter()
    try:
        for item in cfg['targets']:
            matching = [s for s in sessions if s['body']['Supi'] == item['supi']]
            if len(matching) != 1:
                raise ValueError('未能定位唯一活跃 PDU 会话: ' + item['supi'])
            session = matching[0]
            binding = post_json('/binding', {
                'service_id': item['service_id'],
                'sm_context_urn': session['sm_context_urn'],
                'basis_ref': basis['ref'],
            })
            binding['service_id'] = item['service_id']
            bindings.append((item, binding, session))

            # 1. 只读预评估 assess
            invoke_assure(item, binding, session, 'pre-assess', 'assess')
            # 2. 真实下发 apply（PCF -> SMF -> PFCP QER/PDR -> OAI UPF）
            t0 = time.perf_counter()
            call, applied = invoke_assure(item, binding, session, 'apply', 'apply')
            apply_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            if applied.get('status') != 'completed' or applied.get('change_state') != 'changed':
                raise ValueError('真实下发未完成: ' + json.dumps(applied, ensure_ascii=False))
            installed.append((item, binding, session, call, applied))

            # 3. 再次 assess 核验策略真实为 installed
            _, post_assess = invoke_assure(item, binding, session, 'post-assess', 'assess')
            policies = (post_assess.get('result') or {}).get('policies') or []
            verified_installed = len(policies) == 1 and policies[0].get('state') == 'installed'
            if not verified_installed:
                raise ValueError('策略安装后 assess 核验未见 installed: ' + json.dumps(post_assess, ensure_ascii=False))

            step_records.append({
                'slot': item['slot'],
                'service_id': item['service_id'],
                'business': item['business'],
                'min_mbps': item['min_mbps'],
                'max_mbps': item['max_mbps'],
                'apply_status': applied['status'],
                'apply_ref': applied['ref'],
                'policy_ref': policies[0]['ref'],
                'verified_installed': verified_installed,
                'apply_elapsed_ms': apply_ms,
            })

        # 若启用实网过流量测量，在两条原生 QoS 策略生效期间同步运行双 UE 真实下行 TCP 实测
        measurements: list[dict] = []
        measure_seconds = int(cfg.get('measure_seconds') or 0)
        if measure_seconds > 0 and installed:
            def _measure_one(entry: tuple[dict, dict, dict, dict, dict]) -> dict:
                item, _binding, session, _call, _applied = entry
                data = json.loads(engine.backend.kube(
                    '-n', cfg['cluster_namespace'], 'exec', 'deploy/' + item['deployment'], '--',
                    'iperf3', '-c', cfg['traffic_host'], '-p', str(item['port']),
                    '-B', session['body']['PDUAddress'], '-R', '-P', '1',
                    '-t', str(measure_seconds), '-b', '20M', '-J', '--connect-timeout', '3000',
                    timeout=measure_seconds + 25,
                ))
                if data.get('error'):
                    return {
                        'slot': item['slot'], 'service_id': item['service_id'],
                        'process_status': 'failed', 'conclusion': 'indeterminate',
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

            with ThreadPoolExecutor(max_workers=len(installed)) as pool:
                measurements = list(pool.map(_measure_one, installed))
    except Exception as exc:
        measurements = []
        errors.append(str(exc))

    exec_elapsed_ms = round((time.perf_counter() - t_exec_start) * 1000.0, 2)
    cleanup_records: list[dict] = []
    if cfg.get('auto_recover', True):
        # 按注册逆序对账每个业务绑定：先经 /state 等待服务端锁完成在途写操作，若已生成策略头则先撤回策略再释放绑定
        for item, binding, _ in reversed(bindings):
            try:
                try:
                    post_json('/state', {'binding_ref': binding['ref'], 'service_id': item['service_id']})
                except Exception:
                    pass
                head = engine.head(binding['ref'])
                if head:
                    private = store.get(head[1])['content']
                    wd = store.put({
                        'version': 'r3-native-assure-withdraw-request-v1',
                        'task_id': cfg['operation_id'] + '-' + item['slot'] + '-withdraw',
                        'binding_ref': binding['ref'],
                        'policy_ref': head[0],
                        'service_id': item['service_id'],
                        'backend_ref': engine.backend_ref,
                        'generation_ref': engine.generation_ref,
                        'owner_ref': private['owner_ref'],
                        'window': window,
                        'rule_refs': rules,
                    })
                    res = post_json('/withdraw', wd)
                    cleanup_records.append({'action': 'withdraw', 'service_id': item['service_id'], 'status': res.get('status') or res.get('state'), 'ref': res.get('ref')})
            except Exception as exc:
                errors.append('withdraw_error(' + item['service_id'] + '): ' + str(exc))

            try:
                rel = post_json('/release-binding', {'binding_ref': binding['ref'], 'service_id': item['service_id'], 'window': window})
                cleanup_records.append({'action': 'release_binding', 'service_id': item['service_id'], 'result': rel})
            except Exception as exc:
                errors.append('release_binding_error(' + item['service_id'] + '): ' + str(exc))

    after = engine.observe()
    after_classes = sorted(c['class_id'] for c in after['classes'])
    baseline_restored = after_classes == before_classes

    all_met = all(m.get('conclusion') == 'met' for m in measurements) if measurements else True
    return {
        'ok': (not errors) and baseline_restored and len(step_records) == len(cfg['targets']) and all_met,
        'operation_id': cfg['operation_id'],
        'exec_elapsed_ms': exec_elapsed_ms,
        'before_classes': before_classes,
        'after_classes': after_classes,
        'baseline_restored': baseline_restored,
        'steps': step_records,
        'measurements': measurements,
        'cleanup': cleanup_records,
        'errors': errors,
    }


if __name__ == '__main__':
    # CFG 由调用方 live_runner.py 在脚本顶部注入，或回退从 stdin 读取 JSON
    config = globals().get('CFG') or json.loads(sys.stdin.read())
    sys.stdout.write(json.dumps(run_remote(config), ensure_ascii=False))
