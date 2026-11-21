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
    """清空 trigram 的 shadow 表 → 必然产生损坏。

    损坏形态与 SQLite 版本相关（2026-11-20 审计实测）：
      3.53.x → integrity_check 返回 ``fts5: corruption found reading blob``
      3.45.x → integrity_check 直接抛 DatabaseError
    两者都算前置成功，否则测试在旧版本上会以「构造失败」为名假红。

    同时清掉全检节流时间戳：真实事故形态是「升级后首次开库」（那时还没有
    时间戳记录），而本测试刚建过库、时间戳是新的，不清就会落在 TTL 窗口内
    被有意跳过——那是节流的设计取舍，不是自愈失效。
    """
    con = sqlite3.connect(str(path))
    try:
        con.execute("DELETE FROM messages_fts_trigram_idx")
        con.execute("DELETE FROM messages_fts_trigram_data WHERE id > 1")
        con.execute("DELETE FROM state_meta WHERE key='fts_last_full_check'")
        con.commit()
        try:
            rows = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
        except sqlite3.DatabaseError as exc:
            rows = [f"raised: {exc}"]
    finally:
        con.close()
    assert any(
        ("malformed inverted index" in r.lower())
        or ("fts5" in r.lower())
        or r.lower().startswith("raised:")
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

        def fetchone(self):
            return self[0] if self else None

    class _FakeCursor:
        def __init__(self):
            self.executed = []

        def execute(self, sql, *args):
            self.executed.append(sql)
            if "integrity_check" in sql:
                return _Rows([("row 3 missing from index sqlite_autoindex_messages_1",)])
            if "state_meta" in sql:
                return _Rows([])
            if sql.strip().upper().startswith(("SELECT ROWID FROM MESSAGES_FTS",
                                               "SELECT 1 FROM MESSAGES")):
                return _Rows([])
            raise AssertionError(f"非 FTS 损坏不应触发任何写入，实际执行: {sql}")

    db = SessionDB.__new__(SessionDB)
    db.db_path = tmp_path / "state.db"
    cur = _FakeCursor()

    db._heal_corrupt_fts(cur)

    # state_meta 的全检时间戳属于节流记账，不是修数据；除此之外不许有任何
    # DDL/DML——非 FTS 损坏盲修会把数据修没。
    writes = [
        s for s in cur.executed
        if s.strip().upper().startswith(("DROP", "CREATE", "INSERT", "DELETE", "UPDATE"))
        and "state_meta" not in s
    ]
    assert writes == [], f"非 FTS 损坏不应有任何 DDL/DML，实际 {writes}"


# ── 2026-11-20 审计 P0：探测语句本身崩掉时，自愈必须仍然可达 ────────────
#
# 损坏形态「shadow 元数据表缺失/被清空」会让 `SELECT * FROM <fts> LIMIT 0`
# 直接抛错（vtable constructor failed / invalid fts5 file format）。旧实现在
# 该处 re-raise，开库当场崩、_heal_corrupt_fts 永不执行——与 memory_fabric
# 那次「探测先于修复」的自我锁死同构。

def _drop_shadow(path: Path, virtual_table: str, shadow_suffix: str) -> None:
    con = sqlite3.connect(str(path))
    try:
        con.execute(f"DROP TABLE {virtual_table}_{shadow_suffix}")
        con.commit()
    finally:
        con.close()


def test_unopenable_trigram_shadow_is_healed_on_init(tmp_path):
    from vermes_state import SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    _seed(db)
    db.close()

    _drop_shadow(path, "messages_fts_trigram", "config")

    # 前置条件：此刻探测语句必须抛错（否则本测试测不到 P0 路径）
    con = sqlite3.connect(str(path))
    try:
        with pytest.raises(sqlite3.DatabaseError):
            con.execute("SELECT * FROM messages_fts_trigram LIMIT 0")
    finally:
        con.close()

    db2 = SessionDB(db_path=path)  # 不得抛
    db2.close()

    con = sqlite3.connect(str(path))
    try:
        integrity = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
        n_msg = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        n_tri = con.execute("SELECT COUNT(*) FROM messages_fts_trigram").fetchone()[0]
        cjk = con.execute(
            "SELECT COUNT(*) FROM messages_fts_trigram "
            "WHERE messages_fts_trigram MATCH '记忆系统'"
        ).fetchone()[0]
    finally:
        con.close()

    # shadow 表的 sqlite_master 记录只能通过正常 DROP 清理：直接摘记录会让
    # 页链变孤儿，integrity_check 长期报 "Page N: never used"。
    assert integrity == ["ok"], f"自愈后不应留下孤儿页，实际 {integrity[:3]}"
    assert n_tri == n_msg, f"trigram 应整表回填 {n_msg} 行，实际 {n_tri}"
    assert cjk >= 1, "重建后中文检索应能命中"


def test_unopenable_base_fts_shadow_is_healed_on_init(tmp_path):
    from vermes_state import SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    _seed(db)
    db.close()

    _drop_shadow(path, "messages_fts", "config")

    db2 = SessionDB(db_path=path)  # 不得抛
    db2.close()

    con = sqlite3.connect(str(path))
    try:
        n_msg = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        n_fts = con.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]
        en = con.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'world'"
        ).fetchone()[0]
    finally:
        con.close()

    assert n_fts == n_msg, f"messages_fts 应整表回填 {n_msg} 行，实际 {n_fts}"
    assert en >= 1, "重建后英文检索应能命中"


# ── 2026-11-20 审计 P1：重建中途被杀后，下次开库必须续修 ─────────────────
#
# DROP → executescript（隐式提交）→ 回填 三步非原子。被杀后留下「结构完好
# 但空」的索引，integrity_check 报 ok，旧实现据此判定健康、永不重建，
# CJK 检索静默失效——比原事故更隐蔽。

def test_pending_marker_forces_rebuild_of_empty_index(tmp_path):
    from vermes_state import FTS_TRIGRAM_SQL, SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    _seed(db)
    db.close()

    # 模拟「回填阶段被杀」的残留：索引已重建但为空 + 待修复标记仍在
    con = sqlite3.connect(str(path))
    try:
        con.execute("DROP TABLE messages_fts_trigram")
        con.executescript(FTS_TRIGRAM_SQL)
        con.execute(
            "INSERT OR REPLACE INTO state_meta(key, value) "
            "VALUES('fts_heal_pending', 'messages_fts_trigram')"
        )
        con.commit()
        # 前置条件：空索引在 integrity_check 眼里是「健康」的
        health = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
        assert health == ["ok"], f"前置条件失败：空索引应报 ok，实际 {health}"
        n_tri = con.execute("SELECT COUNT(*) FROM messages_fts_trigram").fetchone()[0]
        assert n_tri == 0, f"前置条件失败：索引应为空，实际 {n_tri}"
    finally:
        con.close()

    db2 = SessionDB(db_path=path)  # 开库 → 依标记续修
    db2.close()

    con = sqlite3.connect(str(path))
    try:
        n_msg = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        n_tri = con.execute("SELECT COUNT(*) FROM messages_fts_trigram").fetchone()[0]
        pending = con.execute(
            "SELECT value FROM state_meta WHERE key='fts_heal_pending'"
        ).fetchone()
    finally:
        con.close()

    assert n_tri == n_msg, f"应续修并回填 {n_msg} 行，实际 {n_tri}"
    assert pending is None, f"修复完成后标记必须清除，实际 {pending}"


def test_successful_heal_leaves_no_pending_marker(tmp_path):
    from vermes_state import SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    _seed(db)
    db.close()

    _corrupt_trigram(path)

    db2 = SessionDB(db_path=path)
    db2.close()

    con = sqlite3.connect(str(path))
    try:
        pending = con.execute(
            "SELECT value FROM state_meta WHERE key='fts_heal_pending'"
        ).fetchone()
    finally:
        con.close()

    assert pending is None, f"正常自愈后不应留标记，实际 {pending}"


# ── 重建失败路径：标记必须留下、行数不符必须算失败 ──────────────────────
#
# 这条同时是两处实现细节的齿：
#   · 若 DROP 前没写标记 → 断言不到 pending，红；
#   · 若去掉「回填行数 == messages 行数」校验 → 部分回填被当成功、标记被清，红。

class _Rows(list):
    def fetchall(self):
        return list(self)

    def fetchone(self):
        return self[0] if self else None


class _PartialBackfillCursor:
    """模拟「回填只插进去一部分」的现场（不动真实库）。"""

    def __init__(self, messages_count=5, rebuilt_count=3):
        self.executed = []
        self.meta = {}
        self.messages_count = messages_count
        self.rebuilt_count = rebuilt_count

    def execute(self, sql, params=()):
        self.executed.append(sql)
        low = " ".join(sql.split()).lower()
        params = params or ()
        if low.startswith("select value from state_meta"):
            val = self.meta.get(params[0])
            return _Rows([(val,)] if val is not None else [])
        if low.startswith("insert into state_meta"):
            self.meta[params[0]] = params[1]
            return _Rows([])
        if low.startswith("delete from state_meta"):
            self.meta.pop(params[0], None)
            return _Rows([])
        if "count(*) from messages_fts" in low:
            return _Rows([(self.rebuilt_count,)])
        if "count(*) from messages" in low:
            return _Rows([(self.messages_count,)])
        return _Rows([])

    def executescript(self, script):
        self.executed.append(script)


def test_partial_backfill_keeps_pending_marker(tmp_path):
    from vermes_state import SessionDB

    db = SessionDB.__new__(SessionDB)
    db.db_path = tmp_path / "state.db"
    cur = _PartialBackfillCursor(messages_count=5, rebuilt_count=3)

    db._heal_corrupt_fts(cur, probed_corrupt=["messages_fts_trigram"])

    pending = cur.meta.get("fts_heal_pending", "")
    assert "messages_fts_trigram" in pending, (
        f"回填不完整时必须保留待修复标记（下次开库重试），实际 {cur.meta}"
    )


# ── 全检节流（2026-11-22）：539ms → 24h 一次 ───────────────────────────────
#
# 只有 PRAGMA integrity_check 能发现「表能打开、倒排索引内容坏」这一形态，
# 但它扫全库（线上 135MB / 7212 行实测 539ms）。SessionDB 在 gateway /
# web_server 里可能每请求新建一次，故按 TTL 摊销；TTL 内仍做 0.1ms 的
# 逐表探测 + 空索引检测 + marker 续修。

def test_full_check_skipped_within_ttl(tmp_path, caplog):
    from vermes_state import SessionDB

    path = _db(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="vermes_state"):
        db = SessionDB(db_path=path)
        db.close()
    assert any("FTS 全量完整性检查开始" in r.getMessage() for r in caplog.records), (
        "首次开库（无时间戳记录）必须做全检"
    )

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="vermes_state"):
        db2 = SessionDB(db_path=path)
        db2.close()
    assert not any("FTS 全量完整性检查开始" in r.getMessage() for r in caplog.records), (
        "TTL 内不应重复全检"
    )


def test_full_check_runs_after_ttl_expires(tmp_path, caplog):
    import time as _time

    from vermes_state import SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    db.close()

    # 把时间戳改到 TTL 之外
    con = sqlite3.connect(str(path))
    try:
        con.execute(
            "UPDATE state_meta SET value = ? WHERE key='fts_last_full_check'",
            (repr(_time.time() - 25 * 3600),),
        )
        con.commit()
    finally:
        con.close()

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="vermes_state"):
        db2 = SessionDB(db_path=path)
        db2.close()
    assert any("FTS 全量完整性检查开始" in r.getMessage() for r in caplog.records), (
        "TTL 过期后必须重新全检"
    )


def test_pending_marker_bypasses_ttl_throttle(tmp_path, caplog):
    """有残留标记时，即使 TTL 内也必须重建（标记就是「上次没修完」的证据）。"""
    from vermes_state import SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    _seed(db)
    db.close()  # 此时 fts_last_full_check 是新的（TTL 内）

    con = sqlite3.connect(str(path))
    try:
        con.execute("DELETE FROM messages_fts_trigram")
        from vermes_state import FTS_TRIGRAM_SQL
        con.executescript(FTS_TRIGRAM_SQL)
        con.execute(
            "INSERT OR REPLACE INTO state_meta(key, value) "
            "VALUES('fts_heal_pending', 'messages_fts_trigram')"
        )
        con.commit()
    finally:
        con.close()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="vermes_state"):
        db2 = SessionDB(db_path=path)
        db2.close()

    con = sqlite3.connect(str(path))
    try:
        n_msg = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        n_tri = con.execute("SELECT COUNT(*) FROM messages_fts_trigram").fetchone()[0]
    finally:
        con.close()

    assert n_tri == n_msg, f"标记存在时必须续修，实际 {n_tri}/{n_msg}"
    assert any("索引重建完成" in r.getMessage() for r in caplog.records)


# ── shadow 表残留：不能把开库卡死在 "already exists" ────────────────────
#
# 成因：上一轮 schema 摘除走到一半被杀——虚拟表条目已删、shadow 表还在。
# 开库探测报 "no such table" → 建表 → 撞 "table ..._data already exists"。

def test_shadow_remnant_does_not_block_open(tmp_path):
    from vermes_state import SessionDB

    path = _db(tmp_path)
    db = SessionDB(db_path=path)
    _seed(db)
    db.close()

    con = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA writable_schema=ON")
        con.execute("DELETE FROM sqlite_master WHERE name='messages_fts_trigram'")
        con.commit()
        con.execute("PRAGMA writable_schema=OFF")
        con.commit()
        shadows = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'messages_fts_trigram_%'"
            ).fetchall()
        ]
        assert shadows, f"前置条件：shadow 表应残留，实际 {shadows}"
    finally:
        con.close()

    db2 = SessionDB(db_path=path)  # 不得抛
    db2.close()

    con = sqlite3.connect(str(path))
    try:
        integrity = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
        n_msg = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        n_tri = con.execute("SELECT COUNT(*) FROM messages_fts_trigram").fetchone()[0]
    finally:
        con.close()

    assert integrity == ["ok"], f"不应留下孤儿页，实际 {integrity[:3]}"
    assert n_tri == n_msg, f"trigram 应回填 {n_msg} 行，实际 {n_tri}"
