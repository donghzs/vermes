"""CacheObserver 响应硬证据契约（takealong: Hermes 4a89bc6c02 prompt-cache clock）。

旧行为：只用延迟比猜测 cache 是否命中 —— 网络抖动/负载变化即误判，
窗口被错误伸缩，压缩时机偏离真实 prefix cache 有效期。

新行为：provider 明确报告 cache_read_tokens > 0 即权威命中信号，直接走
fast streak；0/未报告无法区分「真没命中」与「provider 不报该字段」，
回退延迟推断，绝不把 0 当作确认的 MISS（否则健康会话每轮都被误缩窗口）。

同时覆盖端到端接线：TurnMetrics → CacheObserver → Guard 4 决策。
"""

from __future__ import annotations

import pytest

from agent.compression_scheduler import (
    CacheObserver,
    CompressionScheduler,
    TurnMetrics,
    ABSOLUTE_MIN_TOKENS,
)


def _record(observer: CacheObserver, latency_ms: float, cache_read: int | None = None) -> None:
    """Record a non-turn-1 observation (turn 1 only establishes baseline)."""
    observer.record_turn(latency_ms)
    observer.record_turn(latency_ms, cache_read)


class TestPositiveEvidenceAuthoritative:
    def test_positive_cache_read_beats_slow_latency(self):
        """Hard evidence (hit) must override a latency that looks like a miss."""
        obs = CacheObserver(initial_window=3)
        obs.record_turn(1000)  # turn 1: baseline

        # Latency 1500ms = 1.5x baseline → legacy MISS. But provider reports
        # 4096 cache-read tokens → real hit. Evidence wins.
        obs.record_turn(1500, cache_read_tokens=4096)

        assert obs._consecutive_fast_turns == 1
        assert obs._consecutive_slow_turns == 0

    def test_two_positive_turns_extend_window(self):
        """Two authoritative hits extend the window like two fast turns did."""
        obs = CacheObserver(initial_window=3)
        obs.record_turn(1000)
        obs.record_turn(1200, cache_read_tokens=1024)
        obs.record_turn(1100, cache_read_tokens=2048)

        assert obs._observed_window is not None
        assert obs._observed_window > 3

    def test_positive_evidence_resets_slow_streak(self):
        """A reported hit must clear an accumulating miss streak (cache healed)."""
        obs = CacheObserver(initial_window=4)
        obs.record_turn(1000)
        obs.record_turn(1500)  # slow → miss streak 1
        obs.record_turn(1500)  # slow → miss streak 2
        assert obs.is_cache_broken()

        obs.record_turn(1000, cache_read_tokens=512)  # evidence: real hit
        assert not obs.is_cache_broken()
        assert obs._consecutive_slow_turns == 0


class TestZeroIsNotConfirmedMiss:
    def test_zero_falls_back_to_latency_inference(self):
        """cache_read=0 must NOT be read as a confirmed miss.

        Most providers leave the field at 0 when they don't surface cache
        tokens; treating that as a miss would shrink the window every turn.
        """
        obs = CacheObserver(initial_window=3)
        obs.record_turn(1000)
        # Latency 600ms = 0.6x baseline → HIT by inference. Zero evidence must
        # not override that with a fabricated miss.
        obs.record_turn(600, cache_read_tokens=0)

        assert obs._consecutive_fast_turns == 1
        assert obs._consecutive_slow_turns == 0

    def test_none_and_zero_behave_identically(self):
        """Unreported (None) and zero must take the same inference path."""
        a = CacheObserver(initial_window=3)
        b = CacheObserver(initial_window=3)
        for obs in (a, b):
            obs.record_turn(1000)
        a.record_turn(1300, cache_read_tokens=None)
        b.record_turn(1300, cache_read_tokens=0)

        assert a.effective_window == b.effective_window
        assert a._consecutive_slow_turns == b._consecutive_slow_turns


class TestEndToEndWiring:
    def test_scheduler_passes_evidence_to_observer(self):
        """TurnMetrics.cache_read_tokens must reach the observer — a forwarder
        that drops the field would silently restore the old guess-only path."""
        s = CompressionScheduler(
            provider="anthropic",
            hard_threshold_pct=90.0,
            absolute_min_tokens=ABSOLUTE_MIN_TOKENS,
        )
        s.record_turn(TurnMetrics(
            turn_number=1, api_latency_ms=1000, approx_tokens=0,
            tool_calls_this_turn=0, tool_names_this_turn=[],
        ))
        s.record_turn(TurnMetrics(
            turn_number=2, api_latency_ms=1500, approx_tokens=0,
            tool_calls_this_turn=0, tool_names_this_turn=[],
            cache_read_tokens=8192,
        ))
        assert s.cache_observer._consecutive_fast_turns == 1
        assert s.cache_observer._consecutive_slow_turns == 0

    def test_metrics_event_reads_and_resets_turn_evidence(self):
        """emit_turn_metrics_event must consume the per-turn field and reset it,
        otherwise a stale positive count leaks into the next turn."""
        from agent import metrics_events

        class _FakeAgent:
            _user_turn_count = 2
            _turn_cache_read_tokens = 4096

        class _FakeScheduler:
            def __init__(self):
                self.received = []

            def record_turn(self, metrics):
                self.received.append(metrics)

        fake_agent = _FakeAgent()
        scheduler = _FakeScheduler()
        metrics_events.emit_turn_metrics_event(
            fake_agent, [], scheduler, api_start_time=None, approx_tokens=0,
        )

        assert scheduler.received[0].cache_read_tokens == 4096
        assert fake_agent._turn_cache_read_tokens == 0
