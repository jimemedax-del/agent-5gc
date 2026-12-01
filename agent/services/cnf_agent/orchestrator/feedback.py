"""R3.S4 两级状态反馈重配置决策模块（对应本子 2.3.3 与接口约定 §11–12）。

核心原则：
1. 测量故障与业务不达标严格分离：采样失败只报 measurement_failed，绝不误触发调参或重编排。
2. 短时波动防抖：偶发单次不达标判为 transient_jitter（继续观察），避免频繁抖动重配。
3. 两级分级响应（持续退化时）：
   - 一级（local_reconfigure）：优先采用响应更快、影响面更小的局部重配置（如微调原生 QoS 带宽或修复路由绑定）；
   - 二级（trigger_replan）：局部调整次数用尽、共享预算不足或出现结构性退化（如边缘视频交付持续失败）时，
     回退触发 R3.S2 在线重编排。
4. 建议与执行分离：本模块仅输出受控 FeedbackDecision，本身绝不直接修改集群状态。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

from .contracts import (
    BusinessIntent,
    FeedbackDecision,
    MeasurementSample,
    make_ref,
)


def _sample_issue(sample: MeasurementSample, intent: BusinessIntent) -> str | None:
    """检查单条有效样本是否偏离业务目标；若完全达标返回 None，否则返回具体缺陷类别。"""
    # 1. 视频业务检查边缘交付结果（结构性问题，局部调 QoS 无法修复）
    if intent.business == 'video' and sample.media_delivered is False:
        return 'media_delivery_failed'

    # 2. 检查实际转发路径是否命中目标端点
    if sample.forwarding_ok is False:
        return 'forwarding_mismatch'

    # 3. 检查下行带宽目标（按整业务目标核对）
    if sample.dl_mbps is not None:
        for bw in intent.bandwidth_targets:
            if bw.direction != 'downlink':
                continue
            if bw.min_mbps is not None and sample.dl_mbps < bw.min_mbps * 0.95:
                return 'dl_below_min'
            if bw.max_mbps is not None and sample.dl_mbps > bw.max_mbps * 1.05:
                return 'dl_above_max'

    return None


def evaluate_feedback(
    service_id: str,
    intent: BusinessIntent,
    samples: tuple[MeasurementSample, ...] | list[MeasurementSample],
    *,
    sustain_window: int = 3,
    local_reconfig_attempts: int = 0,
    max_local_reconfigs: int = 2,
    available_dl_headroom_mbps: float | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> FeedbackDecision:
    """根据近期实测采样窗口输出两级状态反馈决策。

    参数说明：
    - sustain_window：判定“持续退化”所需的连续不达标有效样本数（默认 3 次）。
    - local_reconfig_attempts / max_local_reconfigs：已执行与允许的最大局部重配置次数。
    - available_dl_headroom_mbps：当前原生 QoS 共享根剩余可用下行余量（Mbps），用于判断是否具备局部加额条件。
    """
    clock = now_fn or (lambda: datetime.now(timezone.utc))
    recorded_at = clock()
    if sustain_window < 1:
        raise ValueError('sustain_window 必须 >= 1')

    # 按采样时间升序整理当前业务的样本
    ordered = sorted((s for s in samples if s.service_id == service_id), key=lambda s: s.observed_at)
    sample_ids = tuple(s.sample_id for s in ordered)

    if not ordered:
        return FeedbackDecision(
            ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'measurement_failed', 'n': 0}),
            service_id=service_id,
            classification='measurement_failed',
            action='observe_only',
            reason='尚无该业务的实测采样数据，无法判定达标状态。',
            sample_ids=(),
            recorded_at=recorded_at,
        )

    valid = [s for s in ordered if s.process_status == 'completed']
    if not valid:
        return FeedbackDecision(
            ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'measurement_failed', 'ids': sample_ids}),
            service_id=service_id,
            classification='measurement_failed',
            action='observe_only',
            reason='近期测量过程全部失败或未知，请先排查测量工具，不作为业务不达标处理。',
            sample_ids=sample_ids,
            recorded_at=recorded_at,
        )

    # 仅看最近 sustain_window 条有效样本，判断最新状态与连续退化次数
    recent = valid[-sustain_window:]
    recent_issues = [_sample_issue(s, intent) for s in recent]
    latest_issue = recent_issues[-1]

    # 情况 A：最新样本已达标
    if latest_issue is None:
        return FeedbackDecision(
            ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'healthy', 'ids': sample_ids}),
            service_id=service_id,
            classification='healthy',
            action='none',
            reason='最新实测指标满足业务目标，无需调整。',
            sample_ids=sample_ids,
            recorded_at=recorded_at,
        )

    # 统计窗口尾部连续不达标长度
    consecutive = 0
    for issue in reversed(recent_issues):
        if issue is None:
            break
        consecutive += 1

    # 情况 B：未达到持续退化阈值 -> 判为短时波动，防抖不改配置
    if consecutive < sustain_window:
        return FeedbackDecision(
            ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'transient_jitter', 'ids': sample_ids}),
            service_id=service_id,
            classification='transient_jitter',
            action='observe_only',
            reason=f'仅连续 {consecutive}/{sustain_window} 次偏离目标（{latest_issue}），判定为短时波动，继续观察暂不重配。',
            sample_ids=sample_ids,
            recorded_at=recorded_at,
        )

    # 情况 C：持续退化 -> 决策一级局部重配置还是二级回退重编排
    # C1. 结构性退化（边缘视频交付持续失败）：局部调带宽无法解决，直接触发重编排
    if latest_issue == 'media_delivery_failed':
        return FeedbackDecision(
            ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'sustained_degradation', 'act': 'replan', 'ids': sample_ids}),
            service_id=service_id,
            classification='sustained_degradation',
            action='trigger_replan',
            reason='边缘视频交付连续失败，属于结构性链路／实例退化，建议回退触发在线重编排。',
            suggested_patch={'replan_reason': 'media_delivery_failed'},
            sample_ids=sample_ids,
            recorded_at=recorded_at,
        )

    # C2. 局部重配置次数已耗尽 -> 升级为二级重编排
    if local_reconfig_attempts >= max_local_reconfigs:
        return FeedbackDecision(
            ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'sustained_degradation', 'act': 'replan_exhausted', 'ids': sample_ids}),
            service_id=service_id,
            classification='sustained_degradation',
            action='trigger_replan',
            reason=f'已完成 {local_reconfig_attempts} 次局部重配置仍持续退化（{latest_issue}），升级触发在线重编排。',
            suggested_patch={'replan_reason': f'local_reconfig_exhausted:{latest_issue}'},
            sample_ids=sample_ids,
            recorded_at=recorded_at,
        )

    # C3. 转发路径持续偏离 -> 一级局部重装引导路由
    if latest_issue == 'forwarding_mismatch':
        return FeedbackDecision(
            ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'sustained_degradation', 'act': 'local_steer', 'ids': sample_ids}),
            service_id=service_id,
            classification='sustained_degradation',
            action='local_reconfigure',
            reason='实际转发路径连续偏离预期端点，建议先局部重配业务引导（business-steering）。',
            suggested_patch={'function_id': 'business-steering', 'operation': 'reinstall_route'},
            sample_ids=sample_ids,
            recorded_at=recorded_at,
        )

    # C4. 带宽持续不足或超限 -> 核对余量后决定局部微调原生 QoS，或因余量不足升级重编排
    dl_targets = [bw for bw in intent.bandwidth_targets if bw.direction == 'downlink']
    if latest_issue == 'dl_below_min' and dl_targets:
        target_min = dl_targets[0].min_mbps or 0.0
        bump_mbps = round(min(1.0, max(0.5, target_min * 0.15)), 2)
        if available_dl_headroom_mbps is not None and available_dl_headroom_mbps < bump_mbps:
            return FeedbackDecision(
                ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'sustained_degradation', 'act': 'replan_budget', 'ids': sample_ids}),
                service_id=service_id,
                classification='sustained_degradation',
                action='trigger_replan',
                reason=f'下行速率持续低于目标且剩余共享余量不足（剩余 {available_dl_headroom_mbps:.2f} Mbps < 需增配 {bump_mbps:.2f} Mbps），升级触发在线重编排。',
                suggested_patch={'replan_reason': 'insufficient_local_headroom'},
                sample_ids=sample_ids,
                recorded_at=recorded_at,
            )
        return FeedbackDecision(
            ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'sustained_degradation', 'act': 'local_qos', 'ids': sample_ids}),
            service_id=service_id,
            classification='sustained_degradation',
            action='local_reconfigure',
            reason=f'下行速率连续 {consecutive} 次低于下限，优先局部上调原生 QoS 预留 +{bump_mbps:.2f} Mbps（先删后建）。',
            suggested_patch={
                'function_id': 'native-assurance',
                'operation': 'delete_then_create',
                'delta_min_mbps': bump_mbps,
                'suggested_min_mbps': round(target_min + bump_mbps, 2),
            },
            sample_ids=sample_ids,
            recorded_at=recorded_at,
        )

    # 下行持续超出上限 -> 一级局部收紧原生 QoS 上限
    target_max = dl_targets[0].max_mbps if dl_targets else None
    return FeedbackDecision(
        ref=make_ref('r3-fb', {'sid': service_id, 'cls': 'sustained_degradation', 'act': 'local_cap', 'ids': sample_ids}),
        service_id=service_id,
        classification='sustained_degradation',
        action='local_reconfigure',
        reason=f'下行速率连续 {consecutive} 次超出上限，优先局部重下发原生 QoS 上限约束（先删后建）。',
        suggested_patch={
            'function_id': 'native-assurance',
            'operation': 'delete_then_create',
            'suggested_max_mbps': target_max,
        },
        sample_ids=sample_ids,
        recorded_at=recorded_at,
    )
