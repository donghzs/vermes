"""FTS5 索引自愈契约测试（2026-11-19 事故）。

背景：v11 迁移用 executescript 重建索引，executescript 逐条提交、不可回滚。
进程若在回填中途被杀，会留下 `malformed inverted index for FTS5 table
main.messages_fts_trigram`：写入照常、查询静默少行、零报错。线上库实测已
处于该状态且无人发现。

契约：开库时 integrity_check 发现"FTS 倒排索引损坏"→ 从 messages 整表重建；
其它问题不碰；健康库不重建；messages_fts 不得因前缀匹配被误重建。
"""
import logging
import sqlite3
from pathlib import Path

import pytest


def _db(tmp_path) -> Path:
    return tmp_path / "state.db"


def _seed(db) -> None:
    """写入 3 条消息（触发器会同步进两张 FTS 表）。"""
    sid = "20261119_120000_selftest"
    db.create_session(sid, "cli")
    db.append_message(sid, "user", "记忆系统触发器修复验证")
    db.append_message(sid, "assistant", "hello world memory")
    db.append_message(sid, "user", "第三条消息测试")


def _corrupt_trigram(path: Path) -> None:
    """清空 trigram 的 shadow 表 → 必然产生 malformed inverted index。"""
    con = sqlite3.connect(str(path))
    try:
        con.execute("DELETE FROM messages_fts_trigram_idx")
        con.execute("DELETE FROM messages_fts_trigram_data WHERE id > 1")
        con.commit()
        rows = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
    finally:
        con.close()
    assert any(
        ("malformed inverted index" in r.lower()) or ("fts5" in r.lower())
        for r in rows
    ), f"前置条件失败：本该损坏，实际 integrity_check={rows}"


def test_corrupt_trigram_index_is_rebuilt_on_init(tmp_path):
    from vermes_state import SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    _seed(db)
    db.close()

    _corrupt_trigram(path)

    # 重开库 → 自愈
    db2 = SessionDB(db_path=path)
    db2.close()

    con = sqlite3.connect(str(path))
    try:
        integrity = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
        n_msg = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        n_tri = con.execute("SELECT COUNT(*) FROM messages_fts_trigram").fetchone()[0]
        # CJK 3 字查询（trigram 最少需要 3 字符）
        cjk = con.execute(
            "SELECT COUNT(*) FROM messages_fts_trigram WHERE messages_fts_trigram MATCH '记忆系统'"
        ).fetchone()[0]
    finally:
        con.close()

    assert integrity == ["ok"], f"自愈后 integrity_check 应通过，实际 {integrity}"
    assert n_tri == n_msg, f"trigram 行数应回到 {n_msg}，实际 {n_tri}"
    assert cjk >= 1, "重建后中文检索应能命中"


def test_healthy_index_is_not_rebuilt(tmp_path, caplog):
    from vermes_state import SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    _seed(db)
    db.close()

    with caplog.at_level(logging.WARNING, logger="vermes_state"):
        db2 = SessionDB(db_path=path)
        db2.close()

    assert "索引重建完成" not in caplog.text, "健康索引不应被重建"


def test_trigram_corruption_does_not_rebuild_base_fts(tmp_path, caplog):
    """messages_fts 是 messages_fts_trigram 的前缀，不得误判为两张表都坏。"""
    from vermes_state import SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    _seed(db)
    db.close()

    _corrupt_trigram(path)

    with caplog.at_level(logging.WARNING, logger="vermes_state"):
        db2 = SessionDB(db_path=path)
        db2.close()

    rebuilt = [r.getMessage() for r in caplog.records if "索引重建完成" in r.getMessage()]
    assert len(rebuilt) == 1, f"应只重建 trigram，实际重建 {len(rebuilt)} 次: {rebuilt}"
    assert "messages_fts_trigram" in rebuilt[0]


def test_non_fts_corruption_is_left_alone(tmp_path):
    """integrity_check 报的若不是 FTS 倒排索引问题，一律不碰（盲修会修没数据）。"""
    from vermes_state import SessionDB

    class _Rows(list):
        def fetchall(self):
            return list(self)

    class _FakeCursor:
        def __init__(self):
            self.executed = []

        def execute(self, sql, *args):
            self.executed.append(sql)
            if "integrity_check" in sql:
                return _Rows([("row 3 missing from index sqlite_autoindex_messages_1",)])
            raise AssertionError(f"非 FTS 损坏不应触发任何 DDL，实际执行: {sql}")

    db = SessionDB.__new__(SessionDB)
    db.db_path = tmp_path / "state.db"
    cur = _FakeCursor()

    db._heal_corrupt_fts(cur)

    assert cur.executed == ["PRAGMA integrity_check"], (
        f"除 integrity_check 外不应执行任何语句，实际 {cur.executed}"
    )
