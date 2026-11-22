"""Tests for agent/raw_event.py — zero-classification event recording."""
from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from unittest import mock

import pytest

from agent.raw_event import (
    RawEvent,
    cleanup_raw_events,
    ensure_raw_events_table,
    get_raw_event_stats,
    get_recent_raw_events,
    get_unclustered_count,
    record_raw_event,
)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _insert_raw_row(conn, timestamp, tool_name, session_id, success=1, protected=0, cluster_id=None):
    conn.execute(
        """INSERT INTO raw_events
           (timestamp, tool_name, args_preview, result_preview, success, duration, session_id, cluster_id, protected)
           VALUES (?, ?, 'args', 'result', ?, 0.1, ?, ?, ?)""",
        (timestamp, tool_name, success, session_id, cluster_id, protected),
    )


def _mock_db(return_path):
    """Patch agent.evolution_manager.get_self_model_db to return return_path."""
    return mock.patch(
        "agent.evolution_manager.get_self_model_db",
        return_value=Path(return_path),
    )


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def temp_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    yield path
    try:
        os.unlink(path)
    except OSError:
        pass


@pytest.fixture
def conn(temp_db):
    c = sqlite3.connect(temp_db)
    c.execute("PRAGMA journal_mode=WAL")
    ensure_raw_events_table(c)
    return c


# ── RawEvent Dataclass ────────────────────────────────────────────────────────

class TestRawEvent:
    def test_basic_creation(self):
        event = RawEvent(
            timestamp="2026-07-13T19:00:00.123",
            tool_name="terminal",
            args_preview='{"command": "ls -la"}',
            result_preview="drwxr-xr-x  3 user staff ...",
            success=True,
            duration=0.5,
            session_id="sess-001",
            turn_number=3,
        )
        assert event.tool_name == "terminal"
        assert event.success is True
        assert event.cluster_id is None
        assert event.protected is False

    def test_defaults(self):
        event = RawEvent(
            timestamp="2026-07-13T19:00:00",
            tool_name="web_search",
            args_preview="",
            result_preview="",
            success=True,
            duration=0.0,
            session_id="sess-002",
        )
        assert event.turn_number == 0
        assert event.cluster_id is None
        assert event.embedding_id is None
        assert event.protected is False

    def test_to_db_row(self):
        event = RawEvent(
            timestamp="2026-07-13T19:00:00",
            tool_name="read_file",
            args_preview='{"path": "/tmp/test.py"}',
            result_preview="print('hello')",
            success=True,
            duration=0.1,
            session_id="sess-003",
            turn_number=1,
            cluster_id=5,
            protected=True,
        )
        row = event.to_db_row()
        assert row[0] == "2026-07-13T19:00:00"
        assert row[1] == "read_file"
        assert row[6] == "sess-003"
        assert row[7] == 1
        assert row[8] == 5
        assert row[10] == 1

    def test_from_db_row(self, conn):
        conn.execute(
            """INSERT INTO raw_events
               (timestamp, tool_name, args_preview, result_preview, success,
                duration, session_id, turn_number, cluster_id, embedding_id, protected)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("2026-07-13T19:00:00", "write_file", "{path}", "ok", 1, 0.2, "sess-004", 10, None, None, 0),
        )
        conn.commit()
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM raw_events LIMIT 1").fetchone()
        event = RawEvent.from_db_row(row)
        assert event.tool_name == "write_file"
        assert event.session_id == "sess-004"
        assert event.turn_number == 10
        assert event.success is True


# ── Table Management ──────────────────────────────────────────────────────────

class TestRawEventsTable:
    def test_ensure_table_creates(self, temp_db):
        c = sqlite3.connect(temp_db)
        ensure_raw_events_table(c)
        tables = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='raw_events'"
        ).fetchall()
        assert len(tables) == 1

    def test_ensure_table_idempotent(self, temp_db):
        c = sqlite3.connect(temp_db)
        ensure_raw_events_table(c)
        ensure_raw_events_table(c)
        tables = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='raw_events'"
        ).fetchall()
        assert len(tables) == 1

    def test_table_has_required_columns(self, conn):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(raw_events)")}
        required = {
            "id", "timestamp", "tool_name", "args_preview", "result_preview",
            "success", "duration", "session_id", "turn_number",
            "cluster_id", "embedding_id", "protected",
        }
        assert required.issubset(columns)


# ── Write: record_raw_event ──────────────────────────────────────────────────

class TestRecordRawEvent:
    def test_record_basic_event(self, temp_db):
        with _mock_db(temp_db):
            rowid = record_raw_event(
                tool_name="terminal",
                tool_args={"command": "git status"},
                result="On branch main\nnothing to commit",
                is_error=False,
                duration=1.5,
                session_id="sess-001",
                turn_number=5,
            )
        assert rowid is not None and rowid > 0

        c = sqlite3.connect(temp_db)
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM raw_events WHERE id = ?", (rowid,)).fetchone()
        assert row["tool_name"] == "terminal"
        assert row["success"] == 1
        assert row["duration"] == 1.5
        assert row["session_id"] == "sess-001"
        assert row["turn_number"] == 5
        assert row["args_preview"]
        assert row["result_preview"]
        assert row["cluster_id"] is None
        c.close()

    def test_record_error_event(self, temp_db):
        with _mock_db(temp_db):
            rowid = record_raw_event(
                tool_name="write_file",
                tool_args={"path": "/root/secret.txt", "content": "x"},
                result="Permission denied",
                is_error=True,
                duration=0.1,
                session_id="sess-002",
                turn_number=1,
            )
        assert rowid is not None

        c = sqlite3.connect(temp_db)
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM raw_events WHERE id = ?", (rowid,)).fetchone()
        assert row["success"] == 0
        assert "Permission denied" in row["result_preview"]
        c.close()

    def test_record_truncates_long_previews(self, temp_db):
        long_result = "x" * 1000
        with _mock_db(temp_db):
            rowid = record_raw_event(
                tool_name="terminal",
                tool_args={"command": "cat large.txt"},
                result=long_result,
                is_error=False,
                duration=0.5,
                session_id="sess-003",
            )
        c = sqlite3.connect(temp_db)
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT * FROM raw_events WHERE id = ?", (rowid,)).fetchone()
        assert len(row["result_preview"]) <= 500
        c.close()

    def test_multiple_events_different_sessions(self, temp_db):
        with _mock_db(temp_db):
            for i in range(5):
                record_raw_event(
                    tool_name="web_search",
                    tool_args={"query": f"test_{i}"},
                    result=f"Result {i}",
                    is_error=False,
                    duration=0.5,
                    session_id=f"sess-{i}",
                    turn_number=i,
                )
        c = sqlite3.connect(temp_db)
        count = c.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        assert count == 5
        c.close()

    def test_empty_result_handled(self, temp_db):
        with _mock_db(temp_db):
            rowid = record_raw_event(
                tool_name="web_search",
                tool_args={},
                result="",
                is_error=False,
                duration=0.1,
                session_id="sess-001",
            )
        assert rowid is not None


# ── Query: get_recent_raw_events ─────────────────────────────────────────────

class TestGetRecentRawEvents:
    def test_all_recent(self, conn):
        ts = datetime.now().isoformat()
        for i in range(5):
            _insert_raw_row(conn, ts, "web_search", "sess-001")
        conn.commit()
        events = get_recent_raw_events(str(conn.execute("PRAGMA database_list").fetchone()[2]), limit=3)
        assert len(events) == 3
        assert all(isinstance(e, RawEvent) for e in events)

    def test_filter_by_session(self, conn):
        ts = datetime.now().isoformat()
        for i in range(3):
            _insert_raw_row(conn, ts, "terminal", "sess-A")
        _insert_raw_row(conn, ts, "terminal", "sess-B")
        conn.commit()
        events = get_recent_raw_events(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
            session_id="sess-A",
        )
        assert len(events) == 3
        assert all(e.session_id == "sess-A" for e in events)

    def test_filter_by_tool(self, conn):
        ts = datetime.now().isoformat()
        _insert_raw_row(conn, ts, "terminal", "sess-001")
        _insert_raw_row(conn, ts, "web_search", "sess-001")
        conn.commit()
        events = get_recent_raw_events(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
            tool_name="web_search",
        )
        assert len(events) == 1
        assert events[0].tool_name == "web_search"

    def test_empty_when_no_events(self, conn):
        events = get_recent_raw_events(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
        )
        assert events == []


# ── Query: get_unclustered_count ─────────────────────────────────────────────

class TestGetUnclusteredCount:
    def test_all_unclustered_initially(self, conn):
        ts = datetime.now().isoformat()
        for i in range(5):
            _insert_raw_row(conn, ts, "terminal", "sess-001")
        conn.commit()
        count = get_unclustered_count(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
        )
        assert count == 5

    def test_some_clustered(self, conn):
        ts = datetime.now().isoformat()
        for i in range(5):
            _insert_raw_row(conn, ts, "terminal", "sess-001")
        conn.commit()
        conn.execute("UPDATE raw_events SET cluster_id = 1 WHERE rowid IN (1, 2)")
        conn.commit()
        count = get_unclustered_count(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
        )
        assert count == 3


# ── Query: get_raw_event_stats ───────────────────────────────────────────────

class TestGetRawEventStats:
    def test_basic_stats(self, conn):
        ts = datetime.now().isoformat()
        for i in range(4):
            _insert_raw_row(conn, ts, "terminal", "sess-001", success=1)
        _insert_raw_row(conn, ts, "write_file", "sess-001", success=0)
        conn.commit()
        stats = get_raw_event_stats(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
        )
        assert stats["total"] == 5
        assert stats["success_count"] == 4
        assert stats["error_count"] == 1
        assert stats["success_rate"] == 80.0
        assert stats["sessions"] == 1
        assert len(stats["top_tools"]) == 2

    def test_empty_db(self, conn):
        stats = get_raw_event_stats(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
        )
        assert stats["total"] == 0
        assert stats["success_count"] == 0


# ── Retention ─────────────────────────────────────────────────────────────────

class TestCleanupRawEvents:
    def test_cleanup_old_events(self, conn):
        _insert_raw_row(conn, "2020-01-01T00:00:00", "terminal", "old-sess")
        _insert_raw_row(conn, datetime.now().isoformat(), "terminal", "recent-sess")
        conn.commit()
        deleted = cleanup_raw_events(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
            retention_days=30,
        )
        assert deleted == 1
        count = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        assert count == 1

    def test_protected_events_not_deleted(self, conn):
        _insert_raw_row(conn, "2020-01-01T00:00:00", "terminal", "protected-sess", protected=1)
        conn.commit()
        deleted = cleanup_raw_events(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
            retention_days=30,
        )
        assert deleted == 0
        count = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
        assert count == 1

    def test_empty_db_no_error(self, conn):
        deleted = cleanup_raw_events(
            str(conn.execute("PRAGMA database_list").fetchone()[2]),
        )
        assert deleted == 0


# ───────────────────────── Phase 4.1: 会话重放（事件溯源读取闭环） ─────────────────────────
class TestReplaySession:
    def _insert(self, conn, ts, tool, session, turn, success=1):
        conn.execute(
            """INSERT INTO raw_events
               (timestamp, tool_name, args_preview, result_preview, success, duration, session_id, turn_number)
               VALUES (?, ?, 'a', 'r', ?, 0.1, ?, ?)""",
            (ts, tool, success, session, turn),
        )

    def test_replay_reconstructs_call_sequence_and_stats(self, conn):
        """重放可重建调用序列 + 成功/失败统计 + 工具计数。

        这是 Phase 4.1 的核心不变量：从 append-only 事件无损重建会话状态。
        """
        self._insert(conn, "2026-01-01T00:00:00", "terminal", "S1", 1, 1)
        self._insert(conn, "2026-01-01T00:00:01", "read_file", "S1", 2, 1)
        self._insert(conn, "2026-01-01T00:00:02", "web_search", "S1", 3, 0)  # 失败
        conn.commit()
        from agent.raw_event import replay_session

        st = replay_session(str(conn.execute("PRAGMA database_list").fetchone()[2]), "S1")
        assert st.total_events == 3
        assert st.turns == 3
        assert st.success_count == 2
        assert st.error_count == 1
        assert st.success_rate == pytest.approx(66.7, abs=0.1)
        assert st.tools_used == {"terminal": 1, "read_file": 1, "web_search": 1}
        # timeline 按 turn 升序
        assert [t["turn"] for t in st.timeline] == [1, 2, 3]
        assert st.timeline[2]["success"] is False

    def test_replay_is_turn_ordered_not_timestamp_desc(self, conn):
        """replay_session 按 turn_number 升序（而非 get_recent_raw_events 的降序）。

        反向不变量：若误用降序查询，timeline 顺序会反转 → 本用例失败。
        """
        # 故意让 timestamp 与 turn 反序写入
        self._insert(conn, "2026-01-01T00:00:30", "a", "S2", 1, 1)
        self._insert(conn, "2026-01-01T00:00:20", "b", "S2", 2, 1)
        self._insert(conn, "2026-01-01T00:00:10", "c", "S2", 3, 1)
        conn.commit()
        from agent.raw_event import replay_session

        st = replay_session(str(conn.execute("PRAGMA database_list").fetchone()[2]), "S2")
        assert [t["tool"] for t in st.timeline] == ["a", "b", "c"]

    def test_replay_isolates_session(self, conn):
        """replay_session 只重建指定 session，不串台。"""
        self._insert(conn, "2026-01-01T00:00:00", "terminal", "SA", 1, 1)
        self._insert(conn, "2026-01-01T00:00:00", "terminal", "SB", 1, 1)
        conn.commit()
        from agent.raw_event import replay_session

        st = replay_session(str(conn.execute("PRAGMA database_list").fetchone()[2]), "SA")
        assert st.total_events == 1
        assert st.session_id == "SA"

    def test_replay_empty_session(self, conn):
        """未知 session 重放返回零状态，不报错。"""
        from agent.raw_event import replay_session

        st = replay_session(str(conn.execute("PRAGMA database_list").fetchone()[2]), "NOPE")
        assert st.total_events == 0
        assert st.success_rate == 0.0
        assert st.timeline == []


# ── 落库脱敏（2026-11-23 审计）────────────────────────────────────────────────

class TestRecordRawEventRedaction:
    """工具 I/O 落库前必须脱敏。

    线上 self-model.db 实测 45 行明文凭据：outcomes.action 存了
    ``echo 'AGNES_API_KEY=cpk-...' >> ~/.vermes/.env`` 这样的命令原文，
    outcomes/details + raw_events.result_preview 存了命令回显与
    ``cat ~/.vermes/config.yaml`` 的 provider api_key。
    ``outcomes`` 是 ``raw_events`` 的视图，所以收口点就在 record_raw_event。
    """

    def test_telegram_token_not_persisted(self, temp_db):
        tok = "8786082491:" + "A" * 35
        with _mock_db(temp_db):
            rowid = record_raw_event(
                tool_name="terminal",
                tool_args={"command": "cat /tmp/bot.txt"},
                result=f"https://api.telegram.org/bot{tok}/getMe",
                is_error=False,
                duration=0.1,
                session_id="redact-1",
                skip_embedding=True,
            )
        c = sqlite3.connect(temp_db)
        row = c.execute("SELECT result_preview FROM raw_events WHERE id=?", (rowid,)).fetchone()
        c.close()
        assert tok not in row[0], "telegram bot token 不应明文落库"
        assert "***" in row[0], "应保留脱敏占位符，便于看出这里有凭据"

    def test_env_assignment_in_args_not_persisted(self, temp_db):
        key = "cpk-" + "Z" * 40
        with _mock_db(temp_db):
            rowid = record_raw_event(
                tool_name="terminal",
                tool_args={"command": f"echo 'AGNES_API_KEY={key}' >> ~/.vermes/.env"},
                result="ok",
                is_error=False,
                duration=0.1,
                session_id="redact-2",
                skip_embedding=True,
            )
        c = sqlite3.connect(temp_db)
        row = c.execute("SELECT args_preview FROM raw_events WHERE id=?", (rowid,)).fetchone()
        c.close()
        assert key not in row[0], "API key 不应明文落库"
        assert "AGNES_API_KEY" in row[0], "变量名可保留，值必须脱敏"

    def test_secret_straddling_truncation_boundary_not_leaked(self, temp_db):
        """先截断后脱敏会漏：把裸凭据放在 500 字符边界上验证顺序正确。

        必须用裸 token（不带 ``API_KEY=`` 前缀）：赋值式即使被截断也能整段掩掉，
        测不出顺序错误。裸 token 靠前缀正则（要求 ``sk-`` 后 ≥10 字符），截断后
        只剩 6 个字符 → 匹配不上 → 会漏出连续字符且完全没有掩码痕迹。
        用 ``result``（纯字符串、limit=500）而非 ``tool_args``：后者经 ``str(dict)``
        会被多包一层 ``{'command': ...}``，把偏移推过边界，测不到。
        """
        key = "sk-" + "Q" * 30
        result = "x" * 490 + f" {key}"
        with _mock_db(temp_db):
            rowid = record_raw_event(
                tool_name="terminal",
                tool_args={"command": "cat out.txt"},
                result=result,
                is_error=False,
                duration=0.1,
                session_id="redact-3",
                skip_embedding=True,
            )
        c = sqlite3.connect(temp_db)
        row = c.execute("SELECT result_preview FROM raw_events WHERE id=?", (rowid,)).fetchone()
        c.close()
        assert "QQQQQQ" not in row[0], f"截断边界上的凭据泄漏: {row[0][480:]}"
        assert "..." in row[0], "凭据应被脱敏成 sk-QQQ...QQQQ 形态（有掩码痕迹）"

    def test_embedding_content_redacted(self, temp_db, monkeypatch):
        """embedding 原文也会入库（embeddings.content[:500]），必须同样脱敏。"""
        captured = {}

        def _fake_store(content, target="memory"):
            captured["content"] = content

        import agent.hybrid_retriever as hr
        monkeypatch.setattr(hr, "store_embedding", _fake_store)

        key = "cpk-" + "Y" * 40
        with _mock_db(temp_db):
            record_raw_event(
                tool_name="terminal",
                tool_args={"command": f"export API_KEY={key}"},
                result=f"echoed {key}",
                is_error=False,
                duration=0.1,
                session_id="redact-4",
            )
        assert captured.get("content"), "embedding 未被调用"
        assert key not in captured["content"], "embedding 原文不应含明文凭据"
