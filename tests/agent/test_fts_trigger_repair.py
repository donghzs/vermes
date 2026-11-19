"""memory_fabric FTS 触发器漂移修复契约测试（2026-11-19 线上事故）。

事故形态：手工改库时把 `memories_au`/`memories_ad` 的 delete 行写残
（少了 old.id），而源码用 `CREATE TRIGGER IF NOT EXISTS`——定义一旦写错就
永久留在库里，升级源码修不回来。任何 UPDATE/DELETE 都抛
`2 values for 3 columns`，导致 lifecycle_tag 降权与 L1 记忆写入全瘫约 50 天。

契约：
1. 全新库建出的触发器必须含 old.id / new.id（行数与列数对齐）。
2. 库里已有错定义时，_init_db 必须修好（不能等用户手工改库）。
3. 修好后索引必须重建（触发器错时 FTS 必然失同步）。
4. 触发器修复必须早于数据迁移——否则迁移先炸、修复永远轮不到。
5. 数据迁移失败只降级，不得阻断开库。
"""
import sqlite3

import pytest

BROKEN_AU = (
    "CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN "
    "INSERT INTO memories_fts(memories_fts, rowid, fts_content) "
    "VALUES('delete', old.fts_content); END"
)
BROKEN_AD = (
    "CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN "
    "INSERT INTO memories_fts(memories_fts, rowid, fts_content) "
    "VALUES('delete', old.fts_content); END"
)


def _trigger_sql(con, name: str) -> str:
    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
    ).fetchone()
    return row[0] if row else ""


def _break_trigger(con, name: str, sql: str) -> None:
    con.execute(f"DROP TRIGGER {name}")
    con.execute(sql)
    con.commit()


def _insert(con, pointer: str, content: str, event_time="2026-01-01T00:00:00"):
    con.execute(
        "INSERT INTO memories(source, layer, type, pointer, fts_content, updated_at, "
        "lifecycle_tag, event_time) VALUES('l1_auto','note','t',?,?,'2026-01-01','reference',?)",
        (pointer, content, event_time),
    )
    con.commit()


# ── 1. 新建库触发器即正确 ─────────────────────────────────────────────────

def test_fresh_db_triggers_have_rowid(tmp_path):
    from agent import memory_fabric as mf

    db = tmp_path / "memory_index.db"
    mf._init_db(db)

    con = sqlite3.connect(db)
    try:
        for name, marker in (
            ("memories_ai", "new.id"),
            ("memories_ad", "old.id"),
            ("memories_au", "old.id"),
            ("memories_au", "new.id"),
        ):
            sql = _trigger_sql(con, name)
            assert sql, f"{name} 未创建"
            assert marker in sql, f"{name} 缺 {marker}：{sql}"
        missing, mismatched = mf._fts_trigger_state(con.cursor())
        assert (missing, mismatched) == ([], [])
    finally:
        con.close()


# ── 2. 手工改坏的触发器必须被自动修好 ─────────────────────────────────────

def test_init_repairs_hand_edited_trigger(tmp_path):
    from agent import memory_fabric as mf

    db = tmp_path / "memory_index.db"
    mf._init_db(db)

    con = sqlite3.connect(db)
    try:
        _break_trigger(con, "memories_au", BROKEN_AU)
        _break_trigger(con, "memories_ad", BROKEN_AD)
        _insert(con, "p1", "alpha")
        # 前置条件：坏触发器下 UPDATE 必然抛 2 values for 3 columns
        with pytest.raises(sqlite3.OperationalError):
            con.execute("UPDATE memories SET access_count=1 WHERE pointer='p1'")
        con.rollback()
    finally:
        con.close()

    mf._init_db(db)  # 自愈

    con = sqlite3.connect(db)
    try:
        assert "old.id" in _trigger_sql(con, "memories_au")
        assert "old.id" in _trigger_sql(con, "memories_ad")
        con.execute("UPDATE memories SET access_count=7 WHERE pointer='p1'")
        con.execute("DELETE FROM memories WHERE pointer='p1'")
        con.commit()
        assert con.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0] == 0
    finally:
        con.close()


# ── 3. 修复后索引必须重建（错触发器期间的写入没进索引）────────────────────

def test_repair_rebuilds_fts_index(tmp_path):
    from agent import memory_fabric as mf

    db = tmp_path / "memory_index.db"
    mf._init_db(db)

    con = sqlite3.connect(db)
    try:
        _insert(con, "p2", "before-content")
        # 模拟"手工改库"：先摘掉触发器再改内容（索引因此失同步），
        # 然后装回写残的旧触发器
        con.execute("DROP TRIGGER memories_au")
        con.execute("UPDATE memories SET fts_content='zzzaftercontent' WHERE pointer='p2'")
        con.commit()
        con.execute(BROKEN_AU)
        con.commit()
        stale = con.execute(
            "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'zzzaftercontent'"
        ).fetchone()[0]
        assert stale == 0, "前置条件：此刻索引里不该有修复后的内容"
    finally:
        con.close()

    mf._init_db(db)  # 自愈 + 重建索引

    con = sqlite3.connect(db)
    try:
        hits = con.execute(
            "SELECT rowid FROM memories_fts WHERE memories_fts MATCH 'zzzaftercontent'"
        ).fetchall()
        assert hits, "重建后应能命中修复后的内容"
    finally:
        con.close()


# ── 4. 触发器修复必须早于数据迁移（顺序是硬约束）──────────────────────────

def test_trigger_repair_runs_before_data_migrations(tmp_path):
    """坏触发器 + 存在 event_time IS NULL 的行时，_init_db 不得抛错。

    旧实现里 event_time 回填 UPDATE 在触发器修复之前，且与建表共用一个 try：
    坏触发器让 UPDATE 抛错 → 整个开库中断 → 触发器永远修不好（自我锁死）。
    """
    from agent import memory_fabric as mf

    db = tmp_path / "memory_index.db"
    mf._init_db(db)

    con = sqlite3.connect(db)
    try:
        _break_trigger(con, "memories_au", BROKEN_AU)
        con.execute(
            "INSERT INTO memories(source, layer, type, pointer, fts_content, updated_at, "
            "lifecycle_tag, event_time) VALUES('l1_auto','note','t','p3','gamma','2026-02-02','reference',NULL)"
        )
        con.commit()
    finally:
        con.close()

    mf._init_db(db)  # 不应抛

    con = sqlite3.connect(db)
    try:
        et = con.execute("SELECT event_time FROM memories WHERE pointer='p3'").fetchone()[0]
        assert et == "2026-02-02", f"event_time 应被回填，实际 {et}"
        assert "old.id" in _trigger_sql(con, "memories_au")
    finally:
        con.close()


# ── 5. 数据迁移失败只降级，不得阻断开库 ───────────────────────────────────

def test_migration_failure_does_not_block_open(tmp_path):
    """用一个 BEFORE UPDATE 触发器让回填必然失败，开库仍须完成。"""
    from agent import memory_fabric as mf

    db = tmp_path / "memory_index.db"
    mf._init_db(db)

    con = sqlite3.connect(db)
    try:
        con.execute(
            "CREATE TRIGGER boom BEFORE UPDATE ON memories BEGIN "
            "SELECT RAISE(ABORT, 'boom'); END"
        )
        con.execute(
            "INSERT INTO memories(source, layer, type, pointer, fts_content, updated_at, "
            "lifecycle_tag, event_time) VALUES('l1_auto','note','t','p4','delta','2026-03-03','reference',NULL)"
        )
        con.commit()
    finally:
        con.close()

    mf._init_db(db)  # 不得抛

    con = sqlite3.connect(db)
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM memories WHERE pointer='p4'"
        ).fetchone()[0] == 1
        # 建库副作用仍然完成：memory_flags 表存在（ensure_reflection_schema 跑到）
        assert con.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='memory_flags'"
        ).fetchone()[0] == 1
    finally:
        con.close()


# ── 6. memories_au 缺 new.id 的残缺触发器也必须判漂移 ────────────────────

AU_MISSING_INSERT = (
    "CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN "
    "INSERT INTO memories_fts(memories_fts, rowid, fts_content) "
    "VALUES('delete', old.id, old.fts_content); END"
)


def test_au_missing_new_id_is_detected_as_drift(tmp_path):
    """2026-11-20 审计 P2：只查 old.id 看不出「delete 段在、insert 段没了」。

    这种残缺触发器更新时删掉旧行却不插新行 → 该行永久退出索引、静默漏召回，
    比整条触发器缺失更难发现。
    """
    from agent import memory_fabric as mf

    db = tmp_path / "memory_index.db"
    mf._init_db(db)

    con = sqlite3.connect(db)
    try:
        _break_trigger(con, "memories_au", AU_MISSING_INSERT)
        _insert(con, "p6", "driftprobe")
        _missing, mismatched = mf._fts_trigger_state(con.cursor())
        assert "memories_au" in mismatched, "缺 new.id 应判为漂移"
    finally:
        con.close()

    mf._init_db(db)  # 自愈

    con = sqlite3.connect(db)
    try:
        sql = _trigger_sql(con, "memories_au")
        assert "old.id" in sql and "new.id" in sql, sql
        # 修好后更新必须仍然可召回（旧行删掉、新行插入）
        con.execute("UPDATE memories SET fts_content='rotatedvalue' WHERE pointer='p6'")
        con.commit()
        hits = con.execute(
            "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'rotatedvalue'"
        ).fetchone()[0]
        assert hits == 1, "更新后的内容必须进索引"
    finally:
        con.close()


# ── 7. reflection schema 建失败不得阻断开库 ──────────────────────────────

def test_reflection_schema_failure_does_not_block_open(tmp_path, monkeypatch):
    """审计 P2：ensure_reflection_schema 无兜底时，开库仍可被它拖崩。"""
    from agent import memory_fabric as mf
    import agent.memory_reflection as mr

    def _boom(*_a, **_kw):
        raise sqlite3.OperationalError("simulated reflection schema failure")

    monkeypatch.setattr(mr, "ensure_reflection_schema", _boom)

    db = tmp_path / "memory_index.db"
    mf._init_db(db)  # 不得抛

    con = sqlite3.connect(db)
    try:
        assert con.execute(
            "SELECT COUNT(*) FROM memories"
        ).fetchone()[0] == 0
    finally:
        con.close()
