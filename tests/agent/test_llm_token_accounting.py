"""contract tests for LLM token accounting（2026-11-15）。

真实事故（首期生态雷达判定）：`agent/metrics.py:145` `record_llm_call` 只有定义、
生产零调用（仅 `tests/agent/test_metrics.py` 5 处），`vermes_llm_tokens_*` 恒为 0；
session 级累计虽然有，但无法跨会话聚合、按工具归因，「执行质量效率比」没有分母。

钉住三条约束：
1. 上报函数把 duration / prompt / completion / error 原样转发到 metrics；
2. 下游抛异常时 fail-open，绝不阻塞 turn loop；
3. 真实计费点（`conversation_loop.py` 中 `normalize_usage` 所在函数）必须调用上报
   函数 —— 专门防「定义了不接线」这类事故复发。
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _counter(text: str, name: str) -> int:
    for line in text.splitlines():
        if line.startswith(name + " "):
            return int(line.split()[1])
    raise AssertionError(f"counter 缺失: {name}")


def test_emitter_forwards_real_tokens_to_metrics(monkeypatch):
    import agent.metrics as metrics
    from agent import metrics_events

    calls: list = []
    monkeypatch.setattr(
        metrics, "record_llm_call", lambda *a, **kw: calls.append((a, kw))
    )

    metrics_events.record_api_usage_metrics(1234.5, 100, 50)
    assert calls == [
        ((1234.5,), {"prompt_tokens": 100, "completion_tokens": 50, "error": False})
    ]

    metrics_events.record_api_usage_metrics(0, 0, 0, error=True)
    assert calls[-1][1]["error"] is True


def test_emitter_is_fail_open_when_metrics_break(monkeypatch):
    import agent.metrics as metrics
    from agent import metrics_events

    def _boom(*_a, **_kw):
        raise RuntimeError("metrics subsystem down")

    monkeypatch.setattr(metrics, "record_llm_call", _boom)
    metrics_events.record_api_usage_metrics(10.0, 1, 1)  # 不抛 = 不阻塞 turn loop


def test_real_prometheus_counters_advance():
    import agent.metrics as metrics

    before_p = _counter(metrics.render_prometheus(), "vermes_llm_tokens_prompt_total")
    before_c = _counter(metrics.render_prometheus(), "vermes_llm_tokens_completion_total")
    metrics.record_llm_call(10.0, prompt_tokens=7, completion_tokens=3)
    assert _counter(metrics.render_prometheus(), "vermes_llm_tokens_prompt_total") - before_p == 7
    assert _counter(metrics.render_prometheus(), "vermes_llm_tokens_completion_total") - before_c == 3


def test_real_billing_site_wires_the_emitter():
    """AST 级接线检查：normalize_usage 所在函数体内必须有上报调用。"""
    src = (ROOT / "agent" / "conversation_loop.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    billing_sites = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        called = {
            getattr(c.func, "id", None) or getattr(c.func, "attr", None)
            for c in ast.walk(node)
            if isinstance(c, ast.Call)
        }
        if "normalize_usage" in called:
            billing_sites.append((node.name, called))

    assert billing_sites, "conversation_loop.py 里找不到 normalize_usage 真实计费点"
    assert any(
        "record_api_usage_metrics" in called for _name, called in billing_sites
    ), "真实计费点没把 token 送进 metrics（本次事故的复发：定义了却没接线）"
