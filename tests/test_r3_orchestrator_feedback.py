"""R3.S4 两级状态反馈离线单元测试（对应本子 2.3.3 与接口约定 §11–12）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from services.cnf_agent.orchestrator import (
    BandwidthTarget,
    BusinessIntent,
    MeasurementSample,
    evaluate_feedback,
)

BASE_TIME = datetime(2026, 11, 26, 8, 30, 0, tzinfo=timezone.utc)


def _video_intent() -> BusinessIntent:
    return BusinessIntent(
        service_id='svc-ue1-video-1',
        user_slot='ue1',
        business='video',
        bandwidth_targets=(BandwidthTarget(direction='downlink', min_mbps=6.0),),
    )


def _sample(idx: int, *, dl_mbps: float | None = 6.2, forwarding_ok: bool = True, media_delivered: bool = True, process_status: str = 'completed', err: str | None = None) -> MeasurementSample:
    return MeasurementSample(
        sample_id=f'smp-{idx}',
        service_id='svc-ue1-video-1',
        observed_at=BASE_TIME + timedelta(seconds=idx * 5),
        process_status=process_status,  # type: ignore[arg-type]
        dl_mbps=dl_mbps,
        forwarding_ok=forwarding_ok,
        media_delivered=media_delivered,
        error_message=err,
    )


class TestOrchestratorFeedback(unittest.TestCase):
    def test_healthy_samples_require_no_action(self):
        decision = evaluate_feedback(
            'svc-ue1-video-1', _video_intent(),
            [_sample(1, dl_mbps=6.1), _sample(2, dl_mbps=6.3)],
            now_fn=lambda: BASE_TIME + timedelta(seconds=20),
        )
        self.assertEqual(decision.classification, 'healthy')
        self.assertEqual(decision.action, 'none')
        self.assertIsNone(decision.suggested_patch)

    def test_measurement_failure_separated_from_business_degradation(self):
        decision = evaluate_feedback(
            'svc-ue1-video-1', _video_intent(),
            [_sample(1, dl_mbps=None, process_status='failed', err='iperf3 采集进程超时')],
            now_fn=lambda: BASE_TIME + timedelta(seconds=20),
        )
        self.assertEqual(decision.classification, 'measurement_failed')
        self.assertEqual(decision.action, 'observe_only')

    def test_single_dip_is_classified_as_transient_jitter(self):
        samples = [
            _sample(1, dl_mbps=6.2),
            _sample(2, dl_mbps=6.1),
            _sample(3, dl_mbps=4.5),  # 仅偶发 1 次偏低
        ]
        decision = evaluate_feedback(
            'svc-ue1-video-1', _video_intent(), samples, sustain_window=3,
            now_fn=lambda: BASE_TIME + timedelta(seconds=20),
        )
        self.assertEqual(decision.classification, 'transient_jitter')
        self.assertEqual(decision.action, 'observe_only')

    def test_sustained_bandwidth_drop_triggers_local_reconfigure_first(self):
        samples = [_sample(1, dl_mbps=4.5), _sample(2, dl_mbps=4.6), _sample(3, dl_mbps=4.4)]
        decision = evaluate_feedback(
            'svc-ue1-video-1', _video_intent(), samples,
            sustain_window=3, local_reconfig_attempts=0, available_dl_headroom_mbps=2.5,
            now_fn=lambda: BASE_TIME + timedelta(seconds=20),
        )
        self.assertEqual(decision.classification, 'sustained_degradation')
        self.assertEqual(decision.action, 'local_reconfigure')
        self.assertEqual(decision.suggested_patch['function_id'], 'native-assurance')
        self.assertEqual(decision.suggested_patch['operation'], 'delete_then_create')

    def test_exhausted_local_reconfigs_or_low_headroom_escalates_to_replan(self):
        samples = [_sample(1, dl_mbps=4.5), _sample(2, dl_mbps=4.6), _sample(3, dl_mbps=4.4)]
        # 情况 1：局部重配次数耗尽
        d1 = evaluate_feedback(
            'svc-ue1-video-1', _video_intent(), samples,
            sustain_window=3, local_reconfig_attempts=2, max_local_reconfigs=2,
            now_fn=lambda: BASE_TIME + timedelta(seconds=20),
        )
        self.assertEqual(d1.action, 'trigger_replan')

        # 情况 2：共享根余量不足以局部加额
        d2 = evaluate_feedback(
            'svc-ue1-video-1', _video_intent(), samples,
            sustain_window=3, local_reconfig_attempts=0, available_dl_headroom_mbps=0.2,
            now_fn=lambda: BASE_TIME + timedelta(seconds=20),
        )
        self.assertEqual(d2.action, 'trigger_replan')

    def test_sustained_media_delivery_failure_escalates_directly_to_replan(self):
        samples = [
            _sample(1, dl_mbps=6.3, media_delivered=False),
            _sample(2, dl_mbps=6.2, media_delivered=False),
            _sample(3, dl_mbps=6.4, media_delivered=False),
        ]
        decision = evaluate_feedback(
            'svc-ue1-video-1', _video_intent(), samples, sustain_window=3,
            now_fn=lambda: BASE_TIME + timedelta(seconds=20),
        )
        self.assertEqual(decision.classification, 'sustained_degradation')
        self.assertEqual(decision.action, 'trigger_replan')


if __name__ == '__main__':
    unittest.main()
