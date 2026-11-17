"""Contract tests for the step-0 harness observation probe (2026-11-18).

Covers ``agent/turn_observation.py`` + the ``turn_observations`` table.

Why these assertions exist (the mistakes they lock in)
------------------------------------------------------
1. ``{"output":"done","exit_code":0,"error":null}`` is a **success**. A naive
   "content contains 'error'" classifier marks it failed. On 2026-11-17 that
   exact mistake turned a real max-streak of 4 into a fake 12 and nearly
   produced a wrong decision on the dead-tool-stop-gate threshold.
2. grep with no matches returns ``exit_code: 1`` plus
   ``exit_code_meaning: "No matches found (not an error)"``. It must be
   recorded as ``nonzero_exit`` (objective fact) but must NOT count as an
   error, or every ``grep``-heavy session looks broken.
3. The probe must never raise. It is pure observation — a broken DB, a weird
   message shape, or a disabled flag all must degrade to "no row written".
"""

import json
import types

import pytest

from agent import turn_observation as obs
from vermes_state import SessionDB


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _db(tmp_path):
    return SessionDB(db_path=tmp_path / "obs.db")


def _agent(db=None, **extra):
    """Minimal agent stand-in carrying only what the probe reads."""
    a = types.SimpleNamespace(
        session_id="sess-1",
        platform="web",
        model="agnes-3.0-flash",
        _user_turn_count=3,
        _cached_system_prompt="S" * 100,
        tools=[{"type": "function", "function": {"name": "t1", "description": "d1"}}],
        _turn_prompt_tokens=5000,
        _turn_completion_tokens=400,
        _turn_cache_read_tokens=9000,
        _turn_cache_write_tokens=0,
        _turn_api_calls=2,
    )
    if db is not None:
        a._session_db = db
    for k, v in extra.items():
        setattr(a, k, v)
    return a


# ---------------------------------------------------------------------------
# classify_tool_result — the objective markers
# ---------------------------------------------------------------------------


def test_success_payload_is_not_an_error():
    """{"output":"done","exit_code":0,"error":null} → no marker at all."""
    payload = json.dumps({"output": "done", "exit_code": 0, "error": None})
    assert obs.classify_tool_result(payload) == (False, False, False)


def test_grep_no_match_records_nonzero_exit_but_no_error():
    """grep "no matches" is exit 1 but explicitly 'not an error'."""
    payload = json.dumps({
        "output": "",
        "exit_code": 1,
        "exit_code_meaning": "No matches found (not an error)",
    })
    has_err, nonzero, empty = obs.classify_tool_result(payload)
    assert has_err is False, "grep no-match must not be recorded as an error"
    assert nonzero is True, "exit_code 1 is a fact; analysis side decides meaning"
    assert empty is True, "empty output is recorded separately"


def test_real_error_field_is_flagged():
    payload = json.dumps({"output": "", "exit_code": 1, "error": "boom"})
    assert obs.classify_tool_result(payload)[0] is True


def test_plain_text_error_prefix_is_flagged():
    assert obs.classify_tool_result("Error: file not found")[0] is True
    assert obs.classify_tool_result("❌ failed")[0] is True
    assert obs.classify_tool_result("all good")[0] is False


def test_none_and_empty_are_empty_output():
    assert obs.classify_tool_result(None) == (False, False, True)
    assert obs.classify_tool_result("   ") == (False, False, True)


# ---------------------------------------------------------------------------
# summarize_tool_results — turn boundary + streak
# ---------------------------------------------------------------------------


def test_summary_only_counts_this_turn():
    """Tool results before the last user message belong to a previous turn."""
    messages = [
        {"role": "tool", "content": json.dumps({"error": "old"})},
        {"role": "user", "content": "new question"},
        {"role": "tool", "content": json.dumps({"output": "ok", "exit_code": 0})},
        {"role": "tool", "content": json.dumps({"error": "new"})},
    ]
    stats = obs.summarize_tool_results(messages)
    assert stats["tool_calls"] == 2, "only the two tool results after the last user msg"
    assert stats["tool_error_field"] == 1


def test_streak_ignores_grep_no_match():
    """Streak must not trip on grep no-match — the exact 12-vs-4 bug."""
    messages = [
        {"role": "user", "content": "q"},
        {"role": "tool", "content": json.dumps({"output": "", "exit_code": 1,
                                                "exit_code_meaning": "No matches found (not an error)"})},
        {"role": "tool", "content": json.dumps({"output": "", "exit_code": 1,
                                                "exit_code_meaning": "No matches found (not an error)"})},
        {"role": "tool", "content": json.dumps({"output": "", "exit_code": 1,
                                                "exit_code_meaning": "No matches found (not an error)"})},
        {"role": "tool", "content": json.dumps({"output": "", "exit_code": 1,
                                                "exit_code_meaning": "No matches found (not an error)"})},
    ]
    stats = obs.summarize_tool_results(messages)
    assert stats["tool_nonzero_exit"] == 4
    assert stats["tool_fail_streak_max"] == 0, "no-match runs must not look like a failure streak"


def test_streak_counts_consecutive_real_errors():
    messages = [
        {"role": "user", "content": "q"},
        {"role": "tool", "content": json.dumps({"error": "e1"})},
        {"role": "tool", "content": json.dumps({"error": "e2"})},
        {"role": "tool", "content": json.dumps({"output": "ok", "exit_code": 0})},
        {"role": "tool", "content": json.dumps({"error": "e3"})},
        {"role": "tool", "content": json.dumps({"error": "e4"})},
        {"role": "tool", "content": json.dumps({"error": "e5"})},
    ]
    assert obs.summarize_tool_results(messages)["tool_fail_streak_max"] == 3


# ---------------------------------------------------------------------------
# measure_preamble
# ---------------------------------------------------------------------------


def test_measure_preamble_reads_cached_prompt_and_tools():
    a = _agent()
    sp_chars, tool_count, schema_chars = obs.measure_preamble(a)
    assert sp_chars == 100
    assert tool_count == 1
    assert schema_chars == len(json.dumps({"type": "function", "function": {"name": "t1", "description": "d1"}},
                                          ensure_ascii=False))


def test_measure_preamble_tolerates_missing_attrs():
    assert obs.measure_preamble(types.SimpleNamespace()) == (0, 0, 0)


# ---------------------------------------------------------------------------
# record_turn_observation — end to end
# ---------------------------------------------------------------------------


def test_record_writes_one_row_with_all_fields(tmp_path):
    db = _db(tmp_path)
    a = _agent(db=db)
    messages = [
        {"role": "user", "content": "q"},
        {"role": "tool", "content": json.dumps({"error": "e1"})},
        {"role": "tool", "content": json.dumps({"output": "ok", "exit_code": 0})},
        {"role": "tool", "content": json.dumps({"error": "e2"})},
    ]
    rowid = obs.record_turn_observation(a, messages, api_latency_ms=1234.5)
    assert rowid

    rows = db.list_turn_observations(session_id="sess-1")
    assert len(rows) == 1
    r = rows[0]
    assert r["session_id"] == "sess-1"
    assert r["source"] == "web"
    assert r["model"] == "agnes-3.0-flash"
    assert r["turn_number"] == 3
    assert r["system_prompt_chars"] == 100
    assert r["tool_count"] == 1
    assert r["tool_schema_chars"] > 0
    assert r["prompt_tokens"] == 5000
    assert r["completion_tokens"] == 400
    assert r["cache_read_tokens"] == 9000
    assert r["api_calls"] == 2
    assert r["tool_calls"] == 3
    assert r["tool_error_field"] == 2
    assert r["tool_fail_streak_max"] == 1
    assert r["api_latency_ms"] == pytest.approx(1234.5)


def test_record_is_fail_open_when_db_is_broken():
    """A DB that raises must yield None, never propagate."""
    class Boom:
        def record_turn_observation(self, **kwargs):
            raise RuntimeError("db gone")

    a = _agent(db=Boom())
    assert obs.record_turn_observation(a, []) is None


def test_record_is_fail_open_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("VERMES_TURN_OBS", "0")
    db = _db(tmp_path)
    a = _agent(db=db)
    assert obs.record_turn_observation(a, []) is None
    assert db.list_turn_observations() == []


def test_reset_turn_counters_zeroes_all(tmp_path):
    a = _agent(db=_db(tmp_path))
    obs.reset_turn_counters(a)
    for attr in (
        "_turn_prompt_tokens",
        "_turn_completion_tokens",
        "_turn_cache_read_tokens",
        "_turn_cache_write_tokens",
        "_turn_api_calls",
    ):
        assert getattr(a, attr) == 0


def test_observations_are_append_only_across_turns(tmp_path):
    """Two turns → two rows (per-turn grain, not overwrite)."""
    db = _db(tmp_path)
    a = _agent(db=db)
    obs.record_turn_observation(a, [{"role": "user", "content": "t1"}])
    a._user_turn_count = 4
    obs.record_turn_observation(a, [{"role": "user", "content": "t2"}])
    rows = db.list_turn_observations(session_id="sess-1")
    assert len(rows) == 2
    assert {r["turn_number"] for r in rows} == {3, 4}


# ---------------------------------------------------------------------------
# Wiring: emit_turn_metrics_event must observe BEFORE resetting counters
# ---------------------------------------------------------------------------


def test_emit_turn_metrics_event_records_then_resets(tmp_path):
    """The probe reads _turn_* accumulators, so it must run before the reset.

    This is the one ordering bug that would silently record all-zero token
    rows forever while every unit test on the probe itself still passed.
    """
    from unittest.mock import MagicMock

    from agent.metrics_events import emit_turn_metrics_event

    db = _db(tmp_path)
    a = _agent(db=db)
    a._current_turn_tool_names = None
    a._last_turn_tool_names = None
    messages = [{"role": "user", "content": "q"}]

    emit_turn_metrics_event(a, messages, MagicMock(), api_start_time=None, approx_tokens=0)

    rows = db.list_turn_observations(session_id="sess-1")
    assert len(rows) == 1, "exactly one observation row per turn"
    assert rows[0]["prompt_tokens"] == 5000, "must read the accumulators BEFORE reset"
    assert rows[0]["cache_read_tokens"] == 9000
    assert rows[0]["api_calls"] == 2
    # …and the counters are cleared for the next turn.
    for attr in (
        "_turn_prompt_tokens",
        "_turn_completion_tokens",
        "_turn_cache_read_tokens",
        "_turn_cache_write_tokens",
        "_turn_api_calls",
    ):
        assert getattr(a, attr) == 0


def test_get_db_follows_current_vermes_home(tmp_path, monkeypatch):
    """观测必须落到**当前** VERMES_HOME，不能落到模块导入时固化的真实路径。

    回归背景：``vermes_state.DEFAULT_DB_PATH`` 是 import 时求值的常量，
    ``SessionDB()`` 无参调用永远指向 ``~/.vermes/state.db``。第一版 ``_get_db``
    正是这样写的，跑一次契约测试就往真实库写了 20 行空 session 记录。
    """
    monkeypatch.setattr(obs, "_db_singleton", None, raising=False)
    try:
        monkeypatch.setenv("VERMES_HOME", str(tmp_path / "home1"))
        db1 = obs._get_db(types.SimpleNamespace())
        assert db1 is not None
        assert "home1" in str(db1.db_path), "must not fall back to the real ~/.vermes"

        # Switching VERMES_HOME must rebuild, never reuse a stale handle.
        monkeypatch.setenv("VERMES_HOME", str(tmp_path / "home2"))
        db2 = obs._get_db(types.SimpleNamespace())
        assert db2 is not db1
        assert "home2" in str(db2.db_path)
    finally:
        obs._db_singleton = None


def test_emit_survives_broken_observation_db(tmp_path):
    """Observation failure must not block Route D counters nor raise."""
    from unittest.mock import MagicMock

    from agent.metrics import get_state
    from agent.metrics_events import emit_turn_metrics_event

    class Boom:
        def record_turn_observation(self, **kwargs):
            raise RuntimeError("db gone")

    a = _agent(db=Boom())
    a._current_turn_tool_names = None
    a._last_turn_tool_names = None
    get_state().reset()
    try:
        emit_turn_metrics_event(a, [{"role": "user", "content": "q"}], MagicMock(),
                                api_start_time=None, approx_tokens=0)
        assert get_state().turns_total == 1, "Route D counters still incremented"
        assert getattr(a, "_turn_prompt_tokens") == 0, "counters still reset"
    finally:
        get_state().reset()
