"""Turn-metrics event emission.

A2 (§7.5 stage 2): extract the inline telemetry埋点 from
``conversation_loop._record_turn_metrics`` into a single, independently
testable emitter. This is the "event化" boundary for turn metrics:

* The *producer* (conversation_loop) calls ``emit_turn_metrics_event``.
* The *consumers* (compression scheduler + metrics module) are fixed inside
  this emitter, so when ``conversation_loop`` is later split into a
  turn/step/stream Service the whole event contract travels with this file.

Behavior is best-effort: a failure in any subscriber must NEVER block turn
completion. This mirrors the original ``try/except: pass`` wrapper around
the inline calls.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from agent.compression_scheduler import TurnMetrics

if TYPE_CHECKING:  # pragma: no cover - typing only
    from agent.conversation_loop import VermesAgent
    from agent.compression_scheduler import CompressionScheduler


def emit_turn_metrics_event(
    agent: "VermesAgent",
    messages: list[dict],
    _scheduler: "CompressionScheduler | None",
    api_start_time: float | None,
    approx_tokens: int,
) -> None:
    """Emit end-of-turn metrics to all subscribers (best-effort).

    Subscribers (fixed here so the event contract is portable):
    1. ``CompressionScheduler.record_turn`` — feeds the compaction scheduler.
    2. ``agent.metrics.record_turn_completed`` / ``record_tool_call`` — Route D
       metrics counters exposed via ``/api/v1/metrics``.
    """
    try:
        _api_latency = (time.time() - api_start_time) * 1000 if api_start_time else 0
        _tool_names_this_turn = []
        for m in messages:
            if isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls"):
                for tc in (m.get("tool_calls") or []):
                    _name = tc.get("function", {}).get("name")
                    if _name:
                        _tool_names_this_turn.append(_name)
        _scheduler.record_turn(TurnMetrics(
            turn_number=agent._user_turn_count,
            api_latency_ms=_api_latency,
            approx_tokens=approx_tokens,
            tool_calls_this_turn=len(_tool_names_this_turn),
            tool_names_this_turn=_tool_names_this_turn,
            cache_read_tokens=getattr(agent, "_turn_cache_read_tokens", 0),
        ))
        # ── Step-0 harness observation (2026-11-18) ──
        # Must run BEFORE the turn counters are reset below, because it reads
        # the same _turn_* accumulators. Observation only: writes one row to
        # turn_observations, touches no decision path, never blocks the turn.
        try:
            from agent.turn_observation import record_turn_observation
            record_turn_observation(agent, messages, api_latency_ms=_api_latency)
        except Exception:
            pass
        # Consumed for this turn — reset so the next turn starts from zero.
        # Inlined (not via turn_observation) so this reset can NEVER be skipped
        # by an import failure: clearing per-turn counters is the pre-existing
        # behaviour and must not become conditional on the observation probe.
        for _attr in (
            "_turn_cache_read_tokens",
            "_turn_prompt_tokens",
            "_turn_completion_tokens",
            "_turn_cache_write_tokens",
            "_turn_api_calls",
        ):
            setattr(agent, _attr, 0)
        agent._current_turn_tool_names = _tool_names_this_turn
        agent._last_turn_tool_names = _tool_names_this_turn
        # ── Route D metrics ──
        from agent.metrics import record_turn_completed, record_tool_call
        record_turn_completed()
        for _tn in _tool_names_this_turn:
            record_tool_call(_tn, _api_latency / max(len(_tool_names_this_turn), 1))
    except Exception:
        pass  # scheduler metrics are best-effort - never block turn completion


def record_api_usage_metrics(
    duration_ms: float,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    *,
    error: bool = False,
) -> None:
    """把一次 LLM API 调用的真实 token / 耗时送进进程级 metrics（best-effort）。

    背景（2026-11-15 首期生态雷达）：``agent.metrics.record_llm_call`` 只有定义、
    生产零调用（仅 tests 里 5 处），导致 ``vermes_llm_tokens_*`` 计数器恒为 0，
    「执行质量效率比」没有分母。session 级累计虽有，但无法跨会话聚合、按工具归因。

    与 ``emit_turn_metrics_event`` 同一纪律：任何异常都吞掉，绝不阻塞 turn loop。
    当前只覆盖「响应带 usage」的调用；无 usage 的响应与 API 错误路径尚未计入，
    属后续 P1 面，不要在这里假装已经闭环。
    """
    try:
        from agent.metrics import record_llm_call

        record_llm_call(
            duration_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            error=error,
        )
    except Exception:
        pass
