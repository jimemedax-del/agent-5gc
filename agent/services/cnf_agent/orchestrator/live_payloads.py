"""R3 实网四类功能实例的精确 v1 请求载荷构造、回执产物提取与实测转换胶水。

严格对齐 docs/接口约定.md §9 与四个已部署实例（identify/steer/video/assure）的 exact(...) 键校验，
绝不把协议组装细节混入 scheduler.py 核心调度逻辑。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .contracts import ChangeRecord, DispatchContext, MeasurementSample, make_ref
from .scheduler import ScheduledNode

# ---------------------------------------------------------------------------
# 1. 精确 v1 `/invoke` 请求载荷构造（支持跨波次上游引用自动注入）
# ---------------------------------------------------------------------------


def _require_fields(ctx_map: dict[str, Any], keys: tuple[str, ...], label: str) -> None:
    missing = [k for k in keys if k not in ctx_map]
    if missing:
        raise ValueError(f'{label} 缺少必需的实网运行上下文参数：{missing}')


def build_identify_request(
    node: ScheduledNode,
    ctx: DispatchContext,
    runtime_ctx: dict[str, Any],
) -> dict[str, Any]:
    """构造精确 10 键 r3-identify-request-v1 请求体。"""
    _require_fields(runtime_ctx, ('traffic_refs', 'profile_ref', 'profile'), 'traffic-identification')
    scope = runtime_ctx.get('scope') or {'mode': 'samples', 'flow_ids': []}
    body = {
        'version': 'r3-identify-request-v1',
        'task_id': node.task_id,
        'operation_id': ctx.operation_id,
        'service_id': node.service_id,
        'execution_context_ref': ctx.ref,
        'scope': scope,
        'traffic_refs': list(runtime_ctx['traffic_refs']),
        'profile_ref': runtime_ctx['profile_ref'],
        'profile': runtime_ctx['profile'],
    }
    body['ref'] = make_ref('r3-id-req', body)
    return body


def build_steer_request(
    node: ScheduledNode,
    ctx: DispatchContext,
    runtime_ctx: dict[str, Any],
) -> dict[str, Any]:
    """构造精确 17 键 r3-steer-request-v1 请求体，自动吸收上游识别的 flow_ids 与分类引用。"""
    _require_fields(
        runtime_ctx,
        ('binding_ref', 'selector_ref', 'selector', 'target_endpoint_ref', 'target_endpoint', 'profile_ref', 'profile'),
        'business-steering',
    )
    flow_ids = list(runtime_ctx.get('flow_ids') or ctx.upstream_artifacts.get('flow_ids') or [])
    cls_refs = list(runtime_ctx.get('classification_refs') or ctx.upstream_artifacts.get('classification_refs') or [])
    body = {
        'version': 'r3-steer-request-v1',
        'task_id': node.task_id,
        'operation_id': ctx.operation_id,
        'service_id': node.service_id,
        'execution_context_ref': ctx.ref,
        'binding_ref': runtime_ctx['binding_ref'],
        'flow_ids': flow_ids,
        'classification_refs': cls_refs,
        'selector_ref': runtime_ctx['selector_ref'],
        'selector': runtime_ctx['selector'],
        'target_endpoint_ref': runtime_ctx['target_endpoint_ref'],
        'target_endpoint': runtime_ctx['target_endpoint'],
        'profile_ref': runtime_ctx['profile_ref'],
        'profile': runtime_ctx['profile'],
        'route_base_state': runtime_ctx.get('route_base_state', 'absent'),
        'expected_route_ref': runtime_ctx.get('expected_route_ref'),
    }
    body['ref'] = make_ref('r3-steer-req', body)
    return body


def build_video_request(
    node: ScheduledNode,
    ctx: DispatchContext,
    runtime_ctx: dict[str, Any],
) -> dict[str, Any]:
    """构造精确 14 键 r3-video-process-request-v1 请求体，自动关联上游引导产出的 route_ref。"""
    _require_fields(
        runtime_ctx,
        ('input_media_ref', 'output_slot_ref', 'instance_id', 'profile_ref', 'profile', 'delivery_ref', 'delivery'),
        'edge-video-processing',
    )
    route_ref = runtime_ctx.get('route_ref') or ctx.upstream_artifacts.get('route_ref')
    body = {
        'version': 'r3-video-process-request-v1',
        'task_id': node.task_id,
        'operation_id': ctx.operation_id,
        'service_id': node.service_id,
        'execution_context_ref': ctx.ref,
        'input_media_ref': runtime_ctx['input_media_ref'],
        'output_slot_ref': runtime_ctx['output_slot_ref'],
        'instance_id': runtime_ctx['instance_id'],
        'route_ref': route_ref,
        'profile_ref': runtime_ctx['profile_ref'],
        'profile': runtime_ctx['profile'],
        'delivery_ref': runtime_ctx['delivery_ref'],
        'delivery': runtime_ctx['delivery'],
    }
    body['ref'] = make_ref('r3-video-req', body)
    return body


def build_assure_request(
    node: ScheduledNode,
    ctx: DispatchContext,
    runtime_ctx: dict[str, Any],
) -> dict[str, Any]:
    """构造精确 17 键 r3-assure-request-v1 请求体。"""
    _require_fields(
        runtime_ctx,
        ('binding_ref', 'scope', 'target_source', 'targets', 'backend_ref', 'backend', 'profile_ref', 'profile'),
        'native-assurance',
    )
    body = {
        'version': 'r3-assure-request-v1',
        'task_id': node.task_id,
        'operation_id': ctx.operation_id,
        'service_id': node.service_id,
        'execution_context_ref': ctx.ref,
        'mode': runtime_ctx.get('mode', 'apply'),
        'binding_ref': runtime_ctx['binding_ref'],
        'scope': runtime_ctx['scope'],
        'target_source': runtime_ctx['target_source'],
        'targets': list(runtime_ctx['targets']),
        'backend_ref': runtime_ctx['backend_ref'],
        'backend': runtime_ctx['backend'],
        'profile_ref': runtime_ctx['profile_ref'],
        'profile': runtime_ctx['profile'],
        'policy_base_state': runtime_ctx.get('policy_base_state', 'absent'),
        'expected_policy_refs': list(runtime_ctx.get('expected_policy_refs', [])),
    }
    body['ref'] = make_ref('r3-assure-req', body)
    return body


def build_live_invoke_payload(
    node: ScheduledNode,
    ctx: DispatchContext,
    runtime_contexts: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """按功能标识分发构造对应实网 v1 `/invoke` 载荷。"""
    fid = node.step.function_id
    # 支持按 (service_id, function_id) 拼接键或直接按 function_id 查找运行上下文
    per_svc = runtime_contexts.get(f'{node.service_id}:{fid}') or runtime_contexts.get(fid) or {}
    if fid == 'traffic-identification':
        return build_identify_request(node, ctx, per_svc)
    if fid == 'business-steering':
        return build_steer_request(node, ctx, per_svc)
    if fid == 'edge-video-processing':
        return build_video_request(node, ctx, per_svc)
    if fid == 'native-assurance':
        return build_assure_request(node, ctx, per_svc)
    raise ValueError(f'未知的 R3 功能标识：{fid}')


def build_assure_withdraw_payload(change: ChangeRecord, operation_id: str) -> dict[str, Any]:
    """构造精确 11 键 r3-native-assure-withdraw-request-v1 撤销请求体（对应 assure_function.py §154）。"""
    meta = change.rollback_metadata
    _require_fields(
        meta,
        ('binding_ref', 'policy_ref', 'backend_ref', 'generation_ref', 'owner_ref', 'window', 'rule_refs'),
        'native-assurance withdraw',
    )
    body = {
        'version': 'r3-native-assure-withdraw-request-v1',
        'task_id': f'withdraw:{operation_id}:{change.task_id}',
        'binding_ref': meta['binding_ref'],
        'policy_ref': meta['policy_ref'],
        'service_id': change.service_id,
        'backend_ref': meta['backend_ref'],
        'generation_ref': meta['generation_ref'],
        'owner_ref': meta['owner_ref'],
        'window': meta['window'],
        'rule_refs': meta['rule_refs'],
    }
    body['ref'] = make_ref('r3-assure-wd', body)
    return body


# ---------------------------------------------------------------------------
# 2. 从真实实例回执中提取跨步骤产物与撤场元数据
# ---------------------------------------------------------------------------


def extract_receipt_artifacts(
    function_id: str,
    response_data: dict[str, Any],
    request_payload: dict[str, Any],
    extra_rollback_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """从标准 r3-*-result-v1 回执中提取供下游波次和逆序撤场使用的引用。"""
    result = response_data.get('result') if isinstance(response_data.get('result'), dict) else {}
    artifacts: dict[str, Any] = {}
    rb_meta: dict[str, Any] = dict(extra_rollback_meta or {})

    if function_id == 'traffic-identification':
        flow_records = result.get('flow_records') or {}
        if isinstance(flow_records, dict):
            artifacts['flow_ids'] = sorted(flow_records.keys())
            cls_refs: list[str] = []
            for rec in flow_records.values():
                for c in (rec.get('classifications') or []):
                    if isinstance(c, dict) and c.get('ref'):
                        cls_refs.append(c['ref'])
            artifacts['classification_refs'] = cls_refs

    elif function_id == 'business-steering':
        route = result.get('route') if isinstance(result.get('route'), dict) else {}
        if route.get('ref'):
            artifacts['route_ref'] = route['ref']
        rb_meta.setdefault('binding_ref', request_payload.get('binding_ref'))
        rb_meta.setdefault('route_ref', route.get('ref'))
        artifacts['rollback_metadata'] = rb_meta

    elif function_id == 'edge-video-processing':
        if result.get('output_media_ref'):
            artifacts['output_media_ref'] = result['output_media_ref']
        rb_meta.setdefault('output_slot_ref', request_payload.get('output_slot_ref'))
        artifacts['rollback_metadata'] = rb_meta

    elif function_id == 'native-assurance':
        policies = result.get('policies') or []
        policy_refs = [p['ref'] for p in policies if isinstance(p, dict) and p.get('ref')]
        if policy_refs:
            artifacts['policy_refs'] = policy_refs
            rb_meta.setdefault('policy_ref', policy_refs[0])
        rb_meta.setdefault('binding_ref', request_payload.get('binding_ref'))
        rb_meta.setdefault('backend_ref', request_payload.get('backend_ref'))
        backend = request_payload.get('backend') if isinstance(request_payload.get('backend'), dict) else {}
        if backend.get('generation_ref'):
            rb_meta.setdefault('generation_ref', backend['generation_ref'])
        artifacts['rollback_metadata'] = rb_meta

    return artifacts


# ---------------------------------------------------------------------------
# 3. 实测结果 → MeasurementSample 转换胶水（对应 P1）
# ---------------------------------------------------------------------------


def measurement_sample_from_evidence(
    *,
    sample_id: str,
    service_id: str,
    bandwidth_measurement: dict[str, Any] | None = None,
    forwarding_result: dict[str, Any] | None = None,
    media_delivery_measurement: dict[str, Any] | None = None,
    observed_at: datetime | None = None,
) -> MeasurementSample:
    """将既有 R3 正式测量输出（带宽窗口、转发核验、media_delivery）归一化为 MeasurementSample。"""
    at = observed_at or datetime.now(timezone.utc)
    evidence_refs: list[str] = []
    errors: list[str] = []
    process_status = 'completed'

    # 1. 下行吞吐测量
    dl_mbps: float | None = None
    if bandwidth_measurement is not None:
        if bandwidth_measurement.get('ref'):
            evidence_refs.append(str(bandwidth_measurement['ref']))
        p_status = bandwidth_measurement.get('process_status', 'completed')
        if p_status != 'completed':
            process_status = 'failed' if p_status == 'failed' else 'unknown'
            err = bandwidth_measurement.get('error')
            errors.append(str((err or {}).get('message') if isinstance(err, dict) else err or '带宽测量未完成'))
        else:
            metrics = bandwidth_measurement.get('metrics') or {}
            for key in ('downlink_mbps', 'mean_mbps', 'received_mbps'):
                if isinstance(metrics.get(key), (int, float)):
                    dl_mbps = float(metrics[key])
                    break

    # 2. 业务引导转发核验
    forwarding_ok: bool | None = None
    if forwarding_result is not None:
        if forwarding_result.get('measurement_ref'):
            evidence_refs.append(str(forwarding_result['measurement_ref']))
        f_status = forwarding_result.get('status')
        if f_status == 'verified':
            forwarding_ok = True
        elif f_status == 'not_matched':
            forwarding_ok = False

    # 3. 边缘视频业务端交付核验
    media_delivered: bool | None = None
    if media_delivery_measurement is not None:
        if media_delivery_measurement.get('ref'):
            evidence_refs.append(str(media_delivery_measurement['ref']))
        conclusion = media_delivery_measurement.get('conclusion')
        d_status = media_delivery_measurement.get('status')
        if conclusion == 'met' or d_status == 'delivered':
            media_delivered = True
        elif conclusion == 'not_met' or d_status == 'not_delivered':
            media_delivered = False

    return MeasurementSample(
        sample_id=sample_id,
        service_id=service_id,
        observed_at=at,
        process_status=process_status,  # type: ignore[arg-type]
        dl_mbps=dl_mbps,
        forwarding_ok=forwarding_ok,
        media_delivered=media_delivered,
        evidence_refs=tuple(dict.fromkeys(evidence_refs)),
        error_message='; '.join(errors) if process_status != 'completed' else None,
    )
