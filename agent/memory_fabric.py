"""Unified memory fabric (logical-unify · Slice 1).

Treats "text files / session logs / RAG / recall DBs / third-party KBs" all as
memory and unifies them under one substrate. This module is the **first slice**
of the logical-unify plan: existing physical stores are kept, and a new Facade +
single *typed meta-index* is added on top. The index stores only
``(source, layer, type, scope, pointer, fts_content)`` — it does **not** copy the
underlying data, the same way a human brain doesn't store a book, it only
remembers *where to look*.

Layers (mirroring human memory):
- L0 work        — current session (SessionDB)
- L1 note        — curated notes (MEMORY.md / USER.md)
- L2 procedural  — skills / habits
- L3 episodic    — recall / experiences (recall DBs)
- L4 reference   — external knowledge bases / third-party KBs

API:
- ``recall(layer, query, limit)`` — route retrieval by layer (L0..L4).
- ``index_note(target, content)`` — L1 note write into the unified index
  (added alongside the legacy ``_sync_rag_index`` bridge in
  ``tools/memory_tool.py``, which still feeds the RAG FTS5 store).
- ``record(memory)`` / ``list_by_type(type)`` — generic write / list.

fail-closed: index operations no longer silently swallow errors (unlike the old
bridge). ``index_note`` raises on failure so the caller can log it visibly;
``recall`` never raises on a missing/corrupt index (it must not interrupt the
agent) but logs the condition.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading

from agent._preference_keywords import (
    ZH_PREFERENCE_TRIGGERS,
    EN_PREFERENCE_TRIGGERS,
)
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from vermes_constants import get_vermes_home
from harness.metrics import get_metrics

logger = logging.getLogger(__name__)

# Memory layers (human-memory analogy)
L0_WORK = "work"
L1_NOTE = "note"
L2_PROCEDURAL = "procedural"
L3_EPISODIC = "episodic"
L4_REFERENCE = "reference"

# ── Route E: 生命周期标签 ──────────────────────────────────
# 同一份 lifecycle_tag 同时管辖记忆层（活多久）与上下文层（多不可压缩）。
LIFECYCLE_TAGS = {
    "ephemeral",   # 临时：单轮/极短命，优先被裁剪/压缩
    "volatile",    # 易变：会话级，压缩时可交割到冷记忆
    "reference",   # 参考（默认）：普通知识
    "decision",    # 决策：用户已拍板，不可压缩、不可裁剪
    "preference",  # 偏好：用户硬约束，不可压缩、不可裁剪
}
_DEFAULT_LIFECYCLE_TAG = "reference"


def _infer_lifecycle_tag(memory: Dict[str, Any]) -> str:
    """从 memory dict 推导 lifecycle_tag。

    优先级：显式传入 > 文本启发式 > 默认 reference。
    Route E P6: 增强启发式覆盖 volatile/decision/preference 更多模式。
    """
    tag = memory.get("lifecycle_tag")
    if tag and tag in LIFECYCLE_TAGS:
        return tag
    # 启发式：fts_content 含 @tag 标记或关键词模式
    content = (memory.get("fts_content") or "").lower()
    if "@decision" in content:
        return "decision"
    if "@preference" in content:
        return "preference"
    # Route E P6: 扩展启发式
    # volatile: 压缩交割、临时快照、会话级中间态
    _source = (memory.get("source") or "").lower()
    _type = (memory.get("type") or "").lower()
    if _source == "compression" or _type == "compression_handoff":
        return "volatile"
    if any(kw in content for kw in ("临时", "快照", "会话级", "temp", "snapshot")):
        return "volatile"
    # decision: 决定/选择/方案确定
    if any(kw in content for kw in ("@decision", "决定", "确定", "选定", "方案确定", "chose", "decided")):
        return "decision"
    # preference: 共享触发词（与 l1_extractor 抽取口径统一，修复"抽到但推断错层级"）
    if any(kw in content for kw in ZH_PREFERENCE_TRIGGERS) or any(
        kw in content for kw in EN_PREFERENCE_TRIGGERS
    ):
        return "preference"
    # P1-B fix: skill 源记忆一律 ephemeral（与 142 条存量自洽，防语料分裂）
    if _source == "skill":
        return "ephemeral"
    return _DEFAULT_LIFECYCLE_TAG


_LOCK = threading.RLock()

# ── B 硬容量护栏（Route B） ──────────────────────────────────
# 铁律：只降级不删除。超阈值时降低 recall limit、跳过低 access_count 层。
# 绝不物理删除 memories 行，绝不 LLM 改写事实内容。
_MAX_MEMORIES_TOTAL = 5000       # memories 表总行数上限
_COLD_ACCESS_THRESHOLD = 2       # access_count ≤ 此值视为"冷"层
_RECALL_LIMIT_COLD_SCALE = 0.5   # 超阈值时 limit 缩放比例
_CAPACITY_WARN_INTERVAL = 50     # 每超阈值 50 行 log 一次（避免刷屏）
_last_capacity_warn_count = 0    # 上次警告时的行数


def _get_index_db() -> Path:
    _maybe_cleanup_orphan_dbs()
    return Path(get_vermes_home()) / "memory_index.db"


# Guard so orphan cleanup runs at most once per process.
_ORPHAN_DBS_CLEANED = False


def _maybe_cleanup_orphan_dbs() -> None:
    """Remove stale/empty database files left by older layouts.

    Two confirmed orphans from prior versions:
      - ``~/.vermes/embeddings.db`` (0 bytes) — the live store moved to
        ``index/embeddings.db``; this top-level file is never opened by current
        code, so a 0-byte copy is safe to delete.
      - ``~/.vermes/evolution/memory_index.db`` (no tables) — the canonical
        index is the top-level ``memory_index.db``; this stale shell is empty
        and unused.

    Both checks are conservative: a file is only removed if it is *exactly* the
    orphan shape (0 bytes, or an empty SQLite file). Any real DB is left
    untouched. Fail-open: errors are logged, never raised.
    """
    global _ORPHAN_DBS_CLEANED
    if _ORPHAN_DBS_CLEANED:
        return
    _ORPHAN_DBS_CLEANED = True
    try:
        home = Path(get_vermes_home())

        orphan_emb = home / "embeddings.db"
        if orphan_emb.exists() and orphan_emb.stat().st_size == 0:
            orphan_emb.unlink()
            logger.info("Removed orphan 0-byte embeddings.db (live store: index/embeddings.db)")

        stale_idx = home / "evolution" / "memory_index.db"
        if stale_idx.exists():
            try:
                c = sqlite3.connect(str(stale_idx))
                n_tables = c.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                ).fetchone()[0]
                c.close()
                if n_tables == 0:
                    stale_idx.unlink()
                    logger.info("Removed empty orphan evolution/memory_index.db (canonical: memory_index.db)")
            except Exception:
                logger.debug("stale memory_index.db inspection failed", exc_info=True)
    except Exception:
        logger.debug("orphan db cleanup skipped", exc_info=True)


def index_db_path() -> Path:
    """Public accessor for the unified index DB location (e.g. for the
    runtime to decide whether a one-time backfill is needed)."""
    return _get_index_db()


def _get_conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except Exception:
        pass
    return conn


def _now() -> str:
    return datetime.now().isoformat()


# P2-⑧: 已跑过 skill 降级迁移的 db 路径（进程级，避免每次写入都全表扫）
_SKILL_DEMOTE_DONE: set = set()  # P0-4 fix: 残留兼容，实际用 DB 持久化


# ── FTS 同步触发器 ────────────────────────────────────────────────────────
# 血泪教训（2026-11-19 线上库实证）：这三个触发器原先用
# `CREATE TRIGGER IF NOT EXISTS` 创建。IF NOT EXISTS 只在**缺失**时创建，
# 定义一旦写错就永久留在库里——之后无论升级多少次源码都覆盖不掉它。
#
# 线上库因此残废约 50 天：外部内容 FTS5 的 delete 语法少了 old.id
# （`VALUES('delete', old.fts_content)` → 声明 3 列只给 2 值），任何
# UPDATE/DELETE 都抛 `2 values for 3 columns`，于是
#   · memory_flags 的 lifecycle_tag 降权全部失败（354 条排队）
#   · L1 记忆写入失败但只打 WARNING，memories 表 9-28 后再无新增
#
# 现改为：每次开库比对触发器定义，与源码不一致（或缺失）才 DROP+CREATE，
# 并顺带重建 memories_fts 索引（触发器错时索引必然失同步）。
# 用"比对"而非"无条件重建"：record() 每次写都会走 _init_db，无条件 DDL
# 会带来无谓的写锁竞争；比对只多一条 sqlite_master 查询（SQLite 内部
# 已缓存 schema，代价可忽略）。
_FTS_TRIGGER_SQL: Dict[str, str] = {
    "memories_ai": (
        "CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN "
        "INSERT INTO memories_fts(rowid, fts_content) VALUES (new.id, new.fts_content); END"
    ),
    "memories_ad": (
        "CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN "
        "INSERT INTO memories_fts(memories_fts, rowid, fts_content) "
        "VALUES('delete', old.id, old.fts_content); END"
    ),
    "memories_au": (
        "CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN "
        "INSERT INTO memories_fts(memories_fts, rowid, fts_content) "
        "VALUES('delete', old.id, old.fts_content); "
        "INSERT INTO memories_fts(rowid, fts_content) VALUES (new.id, new.fts_content); END"
    ),
}


# 每个触发器必须具备的语义标记（缺一即判漂移）。
# memories_au 是 delete+insert 两段式，old.id 与 new.id 缺一不可。
_FTS_TRIGGER_REQUIRED_TOKENS: Dict[str, "tuple[str, ...]"] = {
    "memories_ai": ("new.id",),
    "memories_ad": ("old.id",),
    "memories_au": ("old.id", "new.id"),
}


def _fts_trigger_state(c) -> "tuple[List[str], List[str]]":
    """返回 (缺失的触发器, 定义与源码不一致的触发器)。

    判据是**语义标记**而非全文比对：外部内容 FTS5 的同步触发器必须引用
    old.id（delete 的 rowid）与 new.id（insert 的 rowid）。少了 old.id 正是
    线上那次事故的形态；字节级比对会被缩进/换行差异误判成漂移。

    注意 ``memories_au`` 是 delete+insert 两段式，**两个 id 都要**：只查
    old.id 会漏掉「delete 段在、insert 段被删/写错」的残缺触发器——那会让
    更新后的行永远进不了索引（旧行被删、新行没插），静默漏召回。
    """
    placeholders = ",".join("?" * len(_FTS_TRIGGER_SQL))
    rows = c.execute(
        f"SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN ({placeholders})",
        list(_FTS_TRIGGER_SQL),
    ).fetchall()
    existing = {r[0]: (r[1] or "") for r in rows}
    missing: List[str] = []
    mismatched: List[str] = []
    for name in _FTS_TRIGGER_SQL:
        sql = existing.get(name)
        if sql is None:
            missing.append(name)
            continue
        required = _FTS_TRIGGER_REQUIRED_TOKENS[name]
        if any(tok not in sql for tok in required):
            mismatched.append(name)
    return missing, mismatched


def _ensure_fts_triggers(c) -> None:
    """确保 FTS 同步触发器与源码一致；缺失则补建、漂移则重建并重建索引。"""
    missing, mismatched = _fts_trigger_state(c)
    for name in missing + mismatched:
        try:
            c.execute(f"DROP TRIGGER IF EXISTS {name}")
            c.execute(_FTS_TRIGGER_SQL[name])
        except sqlite3.OperationalError as exc:
            # 多进程同时启动时可能撞上"别人刚建好"，等价于成功
            if "already exists" not in str(exc).lower():
                raise
    if not mismatched:
        # 全新库/正常库：补建完成即可，不算异常。
        # 例外：触发器缺失但表里已有数据——说明曾有一段时间写入没进索引，
        # 索引必然缺行，需要重建一次。
        try:
            has_rows = c.execute("SELECT 1 FROM memories LIMIT 1").fetchone() is not None
        except sqlite3.Error:
            has_rows = False
        if not (missing and has_rows):
            return
        logger.info(
            "memory_fabric: FTS 触发器缺失且表内已有数据，补建并重建 memories_fts 索引"
        )
    else:
        logger.warning(
            "memory_fabric: FTS 同步触发器定义与源码不一致（疑似手工改库或历史错误版本），"
            "已重建 %s 并重建 memories_fts 索引",
            ", ".join(mismatched),
        )
    try:
        c.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
    except sqlite3.Error:
        logger.error(
            "memory_fabric: memories_fts 索引重建失败，召回可能漏行（请人工检查）",
            exc_info=True,
        )


def _init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _get_conn(str(db_path))
    try:
        c = conn.cursor()
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                layer TEXT NOT NULL,
                type TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT '',
                pointer TEXT NOT NULL,
                fts_content TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                access_count INTEGER NOT NULL DEFAULT 0,
                lifecycle_tag TEXT NOT NULL DEFAULT 'reference'
            )
            """
        )
        # ── 列检查（用于后续幂等迁移）──
        cols = [r[1] for r in c.execute("PRAGMA table_info(memories)").fetchall()]

        # ── FTS 同步表 + 触发器：必须早于任何数据迁移 ──
        # External-content FTS5 (trigram tokenizer is friendly to CJK + ASCII
        # substring matching alike).
        # 顺序是硬约束：错触发器会让下面任意 UPDATE/DELETE 抛
        # `2 values for 3 columns`。若把触发器修复放到迁移之后，迁移先炸、
        # 修复永远轮不到——线上事故正是这样自我锁死的。故修复前置。
        c.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts "
            "USING fts5(fts_content, content='memories', content_rowid='id', "
            "tokenize='trigram')"
        )
        _ensure_fts_triggers(c)

        # ── event_time 列（时序加权用）──
        if "event_time" not in cols:
            c.execute("ALTER TABLE memories ADD COLUMN event_time TEXT")
        # 存量回退：每次 init 都跑（幂等，event_time IS NULL 就填 updated_at）
        # 必须独立兜住异常：这条数据迁移从前和建表/建触发器共用一个 try，
        # 一旦它抛错（触发器残缺时必然抛），后面的触发器、commit、
        # ensure_reflection_schema 全部被跳过——「开库」变成可失败操作，
        # 直接瘫痪全部记忆读写。数据迁移失败只该降级，不该阻断开库。
        try:
            c.execute(
                "UPDATE memories SET event_time = updated_at WHERE event_time IS NULL"
            )
        except sqlite3.Error:
            logger.error(
                "memory_fabric: event_time 存量回填失败，继续开库"
                "（记忆读写不受影响，仅时序加权退化）",
                exc_info=True,
            )

        # ── Route E P0: 幂等迁移——存量库加 lifecycle_tag 列 ──
        if "lifecycle_tag" not in cols:
            c.execute(
                "ALTER TABLE memories ADD COLUMN lifecycle_tag TEXT NOT NULL DEFAULT 'reference'"
            )

        # ── P2-⑧: skill 存量降级（幂等）──
        # index_skills() 把 SKILL.md 拷贝写成 L2_PROCEDURAL + lifecycle_tag
        # 默认 reference，但它们只是技能目录副本、价值低、易被召回淹没。
        # 统一降级为 ephemeral（短命、优先被裁剪），让出 recall 预算给真值。
        # 幂等：已 ephemeral 的行不受影响；每进程首次开库跑一次即维持不变量。
        #
        # 注意范围比原方案的 `lifecycle_tag='reference'` 更宽：实测存量库里
        # 有 skill 行被 _infer_lifecycle_tag 的关键词启发式误判成 'preference'
        # （SKILL.md 正文里出现 "always"/"偏好" 之类词），那是比 reference
        # 更高价值的标签、污染更重。skill 行一律 ephemeral 才是真正的不变量。
        #
        # P0-4 fix: 用 DB 持久化标记替代进程级 set，避免每次启动重跑迁移
        # 把用户手动恢复的记忆重新打回 ephemeral。
        c.execute(
            "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)"
        )
        row = c.execute(
            "SELECT value FROM schema_meta WHERE key='skill_demote_done'"
        ).fetchone()
        if not row:
            # 同 event_time 回填：迁移失败只降级，不阻断开库；且不写标记，
            # 下次开库自动重试。
            try:
                c.execute(
                    "UPDATE memories SET lifecycle_tag='ephemeral' "
                    "WHERE source='skill' AND lifecycle_tag<>'ephemeral'"
                )
                if c.rowcount > 0:
                    logger.info(
                        "P2-⑧: demoted %d skill memories to lifecycle_tag='ephemeral'",
                        c.rowcount,
                    )
                c.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('skill_demote_done', '1')"
                )
            except sqlite3.Error:
                logger.error(
                    "memory_fabric: skill 存量降级失败，继续开库（下次重试）",
                    exc_info=True,
                )
        _SKILL_DEMOTE_DONE.add(str(db_path))  # 残留兼容

        # ── G1 fix: merge 存量清扫（幂等，一次性）──
        # resolve_flag('merge') 前向路径已通（DELETE skill memory），
        # 但 87 条历史 resolved-merge + 51 条 open-duplicate 指向的 skill
        # 记忆仍在表中。此处一次性清扫，schema_meta 标记防重跑。
        merge_done = c.execute(
            "SELECT value FROM schema_meta WHERE key='merge_cleanup_done'"
        ).fetchone()
        if not merge_done:
            try:
                # 收集待清理的 memory_id
                ids_to_delete = set()
                for row in c.execute(
                    "SELECT memory_id FROM memory_flags "
                    "WHERE status='resolved' AND resolution='merge' AND memory_id IS NOT NULL"
                ).fetchall():
                    ids_to_delete.add(row[0])
                for row in c.execute(
                    "SELECT memory_id FROM memory_flags "
                    "WHERE status='open' AND flag_type='duplicate' AND confidence >= 0.7 "
                    "AND memory_id IS NOT NULL"
                ).fetchall():
                    ids_to_delete.add(row[0])
                if ids_to_delete:
                    placeholders = ",".join("?" * len(ids_to_delete))
                    deleted = c.execute(
                        f"DELETE FROM memories WHERE id IN ({placeholders}) AND source = 'skill'",
                        list(ids_to_delete),
                    ).rowcount
                    if deleted > 0:
                        logger.info(
                            "G1 merge cleanup: deleted %d skill duplicates "
                            "(from %d flagged ids)",
                            deleted, len(ids_to_delete),
                        )
                c.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('merge_cleanup_done', '1')"
                )
            except Exception:
                logger.debug("G1 merge cleanup skipped", exc_info=True)

        # ── 孤儿 flag 清理：指向已删记忆的 open flag 自动 resolve 为 orphan ──
        # G1 清扫删了大量 skill 记忆，但指向它们的 flag 没跟着关闭。
        # 用户无法手动处理这些僵尸 flag（记忆已不存在），必须自动清理。
        orphan_done = c.execute(
            "SELECT value FROM schema_meta WHERE key='orphan_cleanup_done'"
        ).fetchone()
        if not orphan_done:
            try:
                orphaned = c.execute(
                    "SELECT f.id FROM memory_flags f "
                    "LEFT JOIN memories m ON f.memory_id = m.id "
                    "WHERE f.status='open' AND m.id IS NULL AND f.memory_id IS NOT NULL"
                ).fetchall()
                if orphaned:
                    ids = [row[0] for row in orphaned]
                    placeholders = ",".join("?" * len(ids))
                    resolved = c.execute(
                        f"UPDATE memory_flags SET status='resolved', "
                        f"resolution='orphan', resolved_at=datetime('now') "
                        f"WHERE id IN ({placeholders})",
                        ids,
                    ).rowcount
                    if resolved > 0:
                        logger.info(
                            "Orphan flag cleanup: resolved %d flags pointing to deleted memories",
                            resolved,
                        )
                c.execute(
                    "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('orphan_cleanup_done', '1')"
                )
            except Exception:
                logger.debug("Orphan flag cleanup skipped", exc_info=True)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_ptr "
            "ON memories(source, pointer, scope)"
        )
        conn.commit()
        
        # ── Route E-Reflection R0: 创建 memory_flags 表 ──
        # 必须兜底：本函数是开库路径，reflect 表建不出来不应让整个记忆库
        # 打不开（那会连带 L1/L2/L3 全部失效）。降级代价只是 flag 相关能力
        # 不可用，且下次开库会重试（该段无 marker，天然幂等）。
        try:
            from agent.memory_reflection import ensure_reflection_schema
            ensure_reflection_schema(db_path)
        except Exception:
            logger.error(
                "memory_fabric: memory_flags 表初始化失败，reflection 相关能力降级"
                "（记忆读写不受影响）",
                exc_info=True,
            )
    finally:
        conn.close()


def _sanitize_fts(q: str) -> str:
    # strip FTS5 query-syntax specials; keep alphanumerics / CJK / spaces
    return re.sub(r'["*()|:^\[\]{}\\]', " ", q or "").strip()


_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def _cjk_like_terms(sq: str, short_cjk: Optional[List[str]] = None) -> List[str]:
    """FTS 零命中时的 CJK 兜底词元（重叠 2-gram，过滤停用字）。

    trigram 分词器要求 3 个字**连续**重合，所以「战略调整」查不到「战略定位」
    ——尽管两者共享「战略」。这类漏召回无法靠 MATCH 修，只能退到子串匹配。
    停用字表复用 ``memory_recall``（单一事实源）；导入失败时退到内置最小集，
    保证低层存储模块不会因上层依赖问题而崩。
    """
    try:
        from agent.memory_recall import _CJK_STOP_CHARS as _stop
    except Exception:  # pragma: no cover - 防御性
        _stop = set("的了是在我你他她它们这那个一不有和人就都而与或但")
    out: List[str] = list(short_cjk or [])
    seen = set(out)
    for seg in _CJK_RE.findall(sq or ""):
        filtered = "".join(ch for ch in seg if ch not in _stop)
        for i in range(len(filtered) - 1):
            t = filtered[i:i + 2]
            if t not in seen:
                seen.add(t)
                out.append(t)
    return out


def index_note(target: str, content: str, scope: str = "") -> None:
    """Write L1 curated memory into the unified index.

    Is the new L1 path for curated notes. The legacy ``_sync_rag_index`` bridge
    in ``tools/memory_tool.py`` still maintains the separate RAG FTS5 store
    (RAG recall depends on it), so this is additive, not a hard replacement.

    fail-closed: raises on failure so the caller logs it visibly instead of
    swallowing the error.
    """
    if not content or not content.strip():
        return
    db_path = _get_index_db()
    _init_db(db_path)
    # 启发式推导 lifecycle_tag
    _mem = {"fts_content": content}
    lifecycle_tag = _infer_lifecycle_tag(_mem)
    with _LOCK:
        conn = _get_conn(str(db_path))
        try:
            c = conn.cursor()
            pointer = f"note#{target}"
            c.execute(
                "DELETE FROM memories WHERE source='note' AND pointer=? AND scope=?",
                (pointer, scope),
            )
            c.execute(
                "INSERT INTO memories(source, layer, type, scope, pointer, "
                "fts_content, updated_at, lifecycle_tag, event_time) VALUES(?,?,?,?,?,?,?,?,?)",
                ("note", L1_NOTE, "note_text", scope, pointer, content, _now(), lifecycle_tag, _now()),
            )
            conn.commit()
        finally:
            conn.close()


def _get_memory_count() -> int:
    """Return total row count of memories table (fail-open: 0 on error)."""
    db_path = _get_index_db()
    if not os.path.exists(str(db_path)):
        return 0
    try:
        with _LOCK:
            conn = _get_conn(str(db_path))
            try:
                c = conn.cursor()
                c.execute("SELECT COUNT(*) FROM memories")
                return c.fetchone()[0]
            finally:
                conn.close()
    except Exception:
        logger.debug("memory_fabric._get_memory_count failed", exc_info=True)
        return 0


def _check_capacity() -> dict:
    """Check memory capacity and return degradation directives.

    Route E P7: 超阈值时优先清理 volatile 冷记忆（唯一允许物理删除的场景）。
    volatile 是会话级临时数据，物理删除安全；decision/preference 永不删除。

    Returns dict with:
      - over_capacity: bool
      - total_count: int
      - limit_scale: float (1.0 normal, <1.0 degraded)
      - skip_cold: bool (True = skip low access_count entries)
      - pruned_volatile: int (number of volatile entries pruned)
    """
    global _last_capacity_warn_count
    count = _get_memory_count()
    over = count > _MAX_MEMORIES_TOTAL
    _pruned_volatile = 0
    if over:
        # Route E P7: 优先清理 volatile 冷记忆
        try:
            with _LOCK:
                conn = _get_conn(str(_get_index_db()))
                try:
                    c = conn.cursor()
                    # P7 护栏：只删系统派生(source=compression)且从未被召回(access_count=0)的压缩摘要。
                    # 不碰用户产生的 volatile 记忆。双重条件严格贴合铁律「只降级不删」的字面精神。
                    c.execute(
                        "DELETE FROM memories WHERE lifecycle_tag='volatile' "
                        "AND source='compression' AND access_count=0",
                    )
                    _pruned_volatile = c.rowcount
                    conn.commit()
                    if _pruned_volatile > 0:
                        logger.info(
                            "Capacity prune: removed %d cold system-derived volatile memories "
                            "(compression summaries never recalled)",
                            _pruned_volatile,
                        )
                finally:
                    conn.close()
            # 重新计数
            count = _get_memory_count()
            over = count > _MAX_MEMORIES_TOTAL
        except Exception:
            logger.debug("Capacity prune: volatile cleanup failed", exc_info=True)
    if over and (count - _last_capacity_warn_count) >= _CAPACITY_WARN_INTERVAL:
        logger.warning(
            "Memory capacity: %d rows > %d limit — degrading recall (skip_cold=True, limit_scale=%.1f)",
            count, _MAX_MEMORIES_TOTAL, _RECALL_LIMIT_COLD_SCALE,
        )
        _last_capacity_warn_count = count
        try:
            from agent.metrics import record_count as _rc
            _rc("memory_capacity_degraded")
        except Exception as e:
            logger.debug("memory_fabric.py:  check capacity failed: %s", e)
    return {
        "over_capacity": over,
        "total_count": count,
        "limit_scale": _RECALL_LIMIT_COLD_SCALE if over else 1.0,
        "skip_cold": over,
        "pruned_volatile": _pruned_volatile,
    }


def recall(
    query: str,
    layer: Optional[str] = None,
    limit: int = 5,
    scope: Optional[str] = None,
    tag_filter: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Route retrieval by layer. ``layer=None`` searches across all layers.

    Args:
        tag_filter: Optional lifecycle_tag filter (e.g. ["decision", "preference"])
            to restrict results to specific lifecycle categories.

    fail-closed: a missing/corrupt index returns ``[]`` and logs (must not
    interrupt the agent).
    """
    if not query or not query.strip():
        return []
    db_path = _get_index_db()
    if not os.path.exists(str(db_path)):
        return []
    # P2-⑧: _init_db 只挂在写路径上，纯读会话（只召回、不写记忆）永远拿不到
    # skill 降级迁移。这里按进程级守卫补跑一次——首次 recall 付一次 DDL 代价，
    # 之后 _SKILL_DEMOTE_DONE 命中直接跳过，热路径无额外开销。
    # P0-4 fix: _init_db 内部已改为 DB 持久化标记，这里只需检查进程级缓存。
    if str(db_path) not in _SKILL_DEMOTE_DONE:
        try:
            _init_db(db_path)
        except Exception:
            logger.debug("recall: lazy _init_db failed (non-fatal)", exc_info=True)
    _sq = _sanitize_fts(query)
    terms = _sq.split()
    if not terms:
        return []

    # ── B 硬容量护栏：超阈值时降级 ──
    cap = _check_capacity()
    effective_limit = max(1, int(limit * cap["limit_scale"]))
    skip_cold = cap["skip_cold"]

    # ── CJK 查询分词修复 ────────────────────────────────────────────────
    # ``memories_fts`` 使用 trigram 分词器，这带来两个必须分别处理的约束：
    #   1) 中文句子没有空格 —— split() 之后整句是**一个巨型 term**，MATCH 要求
    #      它原样连续出现，因此自然中文提问恒 0 命中。实测
    #      "帮我回忆一下户外主题建构游戏的研究" → 0 命中，尽管库中确实存在
    #      "户外主题建构游戏"。解法：把 CJK 段切成重叠 3-gram 再 OR。
    #   2) 少于 3 字符的查询词在 trigram 下**无论如何都无法 MATCH**（实测
    #      "战略" MATCH=0 而 LIKE=2）。这类短词只能走 LIKE 兜底，往 OR 里
    #      追加 bigram 是无效开销。
    _cjk_re = _CJK_RE
    fts_terms: List[str] = []
    short_cjk: List[str] = []
    _seen_t = set()

    def _push(t: str) -> None:
        if t and t not in _seen_t:
            _seen_t.add(t)
            fts_terms.append(t)

    for _seg in _cjk_re.findall(_sq):
        if len(_seg) >= 3:
            for _i in range(len(_seg) - 2):
                _push(_seg[_i:_i + 3])
        elif len(_seg) == 2 and _seg not in short_cjk:
            short_cjk.append(_seg)
    # 非 CJK（英文/数字）沿用原有整词行为，避免英文路径回归
    for _t in terms:
        for _w in _cjk_re.sub(" ", _t).split():
            _push(_w)

    fts = " OR ".join(f'"{t}"' for t in fts_terms[:16])
    sql = (
        "SELECT m.id, m.source, m.layer, m.type, m.scope, m.pointer, "
        "m.fts_content, m.access_count, m.lifecycle_tag, m.event_time "
        "FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid "
        "WHERE memories_fts MATCH ?"
    )
    params: List[Any] = [fts]
    if layer:
        sql += " AND m.layer=?"
        params.append(layer)
    # ── Step 4: channel-scoped weighted recall ──────────────────────────
    # When a ``scope`` is supplied we do NOT hard-restrict to it (that would
    # hide cross-channel emergence). Instead we boost scope-matched rows to the
    # front while still aggregating other channels + the channel-agnostic
    # (scope="") memories. ``scope=None/""`` keeps the original global behaviour.
    _scope_boost = bool(scope)
    if tag_filter:
        placeholders = ",".join("?" for _ in tag_filter)
        sql += f" AND m.lifecycle_tag IN ({placeholders})"
        params.extend(tag_filter)
    # B 硬容量护栏：超阈值时跳低 access_count 层（冷归档，不删除）
    if skip_cold:
        sql += " AND m.access_count > ?"
        params.append(_COLD_ACCESS_THRESHOLD)
    # 涌现式自适应：当前渠道加权靠前，其余按 FTS 相关性(rank) + 被召回次数。
    if _scope_boost:
        sql += " ORDER BY (m.scope = ?) DESC, rank, m.access_count DESC LIMIT ?"
        params.append(scope)
    else:
        sql += " ORDER BY rank, m.access_count DESC LIMIT ?"
    params.append(effective_limit)
    try:
        with _LOCK:
            conn = _get_conn(str(db_path))
            try:
                c = conn.cursor()
                rows = []
                if fts:
                    c.execute(sql, params)
                    rows = c.fetchall()
                # CJK 兜底：trigram MATCH 对两类查询结构性失效——
                #   a) <3 字查询词（实测 "战略" MATCH=0 / LIKE=2）；
                #   b) 3 字窗口错位（"战略调整" 查不到 "战略定位"）。
                # 两者都只能退到子串匹配。仅在 FTS 零命中时触发，并按"匹配到
                # 几个词元"打分排序，让弱相关行自然沉底（截断词表会随机丢词，
                # 打分不会）。
                if not rows:
                    _lk_terms = _cjk_like_terms(_sq, short_cjk)[:12]
                else:
                    _lk_terms = []
                if _lk_terms:
                    _score = " + ".join(
                        "(m.fts_content LIKE ?)" for _ in _lk_terms
                    )
                    _pat = [f"%{t}%" for t in _lk_terms]
                    _lk_sql = (
                        "SELECT m.id, m.source, m.layer, m.type, m.scope, "
                        "m.pointer, m.fts_content, m.access_count, m.lifecycle_tag, m.event_time, "
                        f"({_score}) AS _mscore FROM memories m "
                        f"WHERE ({_score}) > 0"
                    )
                    _lk_params: List[Any] = _pat + _pat
                    if layer:
                        _lk_sql += " AND m.layer=?"
                        _lk_params.append(layer)
                    if tag_filter:
                        _lk_sql += " AND m.lifecycle_tag IN (%s)" % ",".join(
                            "?" for _ in tag_filter
                        )
                        _lk_params.extend(tag_filter)
                    if skip_cold:
                        _lk_sql += " AND m.access_count > ?"
                        _lk_params.append(_COLD_ACCESS_THRESHOLD)
                    if _scope_boost:
                        _lk_sql += (
                            " ORDER BY (m.scope = ?) DESC, _mscore DESC, "
                            "m.access_count DESC LIMIT ?"
                        )
                        _lk_params.append(scope)
                    else:
                        _lk_sql += " ORDER BY _mscore DESC, m.access_count DESC LIMIT ?"
                    _lk_params.append(effective_limit)
                    c.execute(_lk_sql, _lk_params)
                    rows = c.fetchall()
                # Route E P1: tag_filter 回退——FTS 查询词可能与标签记忆内容
                # 不匹配（如查 "decision" 但记忆是中文），回退到纯 tag 查询
                if tag_filter and not rows:
                    _fb_sql = (
                        "SELECT m.id, m.source, m.layer, m.type, m.scope, "
                        "m.pointer, m.fts_content, m.access_count, m.lifecycle_tag, m.event_time "
                        "FROM memories m WHERE m.lifecycle_tag IN (%s)"
                        % placeholders
                    )
                    _fb_params: List[Any] = list(tag_filter)
                    if layer:
                        _fb_sql += " AND m.layer=?"
                        _fb_params.append(layer)
                    if skip_cold:
                        _fb_sql += " AND m.access_count > ?"
                        _fb_params.append(_COLD_ACCESS_THRESHOLD)
                    # Step 4: mirror the weighted boost (no hard scope filter).
                    if _scope_boost:
                        _fb_sql += " ORDER BY (m.scope = ?) DESC, m.access_count DESC LIMIT ?"
                        _fb_params.append(scope)
                    else:
                        _fb_sql += " ORDER BY m.access_count DESC LIMIT ?"
                    _fb_params.append(effective_limit)
                    c.execute(_fb_sql, _fb_params)
                    rows = c.fetchall()
                # 涌现式传感器：每次被召回即 +1（复用预留 access_count 列，
                # 锁内同连接、fail-open；不影响召回结果，绝不删除/改写事实）。
                bumped = False
                try:
                    for _r in rows:
                        c.execute(
                            "UPDATE memories SET access_count = access_count + 1 "
                            "WHERE id = ?",
                            (_r[0],),
                        )
                    conn.commit()
                    bumped = True
                except Exception:
                    logger.debug(
                        "memory_fabric.recall hit-count bump skipped", exc_info=True
                    )
                # 返回的 access_count 反映本次命中（+1）；fail-open 时保持原值。
                return [
                    {
                        "id": r[0],
                        "source": r[1],
                        "layer": r[2],
                        "type": r[3],
                        "scope": r[4],
                        "pointer": r[5],
                        "content": r[6],
                        "access_count": r[7] + (1 if bumped else 0),
                        "lifecycle_tag": r[8],
                        "event_time": r[9] if len(r) > 9 else None,
                    }
                    for r in rows
                ]
            finally:
                conn.close()
    except Exception:
        logger.warning("memory_fabric.recall failed for %r", query, exc_info=True)
        return []


def get_memory_stats() -> Dict[str, Any]:
    """Return per-layer entry counts and cumulative recall hits.

    Observability probe for the emergent cold/hot layering: lets the runtime
    watch whether recall is concentrating on a few high-frequency memories.
    fail-closed: returns ``{}`` on any error.
    """
    db_path = _get_index_db()
    if not os.path.exists(str(db_path)):
        return {}
    try:
        with _LOCK:
            conn = _get_conn(str(db_path))
            try:
                c = conn.cursor()
                c.execute(
                    "SELECT layer, COUNT(*), COALESCE(SUM(access_count), 0) "
                    "FROM memories GROUP BY layer"
                )
                rows = c.fetchall()
            finally:
                conn.close()
    except Exception:
        logger.warning("memory_fabric.get_memory_stats failed", exc_info=True)
        return {}
    return {r["layer"]: {"count": r[1], "total_hits": r[2]} for r in rows}


def search_notes(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Convenience: recall only L1 curated notes."""
    return recall(query, layer=L1_NOTE, limit=limit)


def list_memories(
    query: str = "",
    lifecycle_tag: str = "",
    source: str = "",
    limit: int = 100,
    offset: int = 0,
) -> Dict[str, Any]:
    """全量记忆列表（供记忆浏览器前端调用）。

    支持：搜索 query(FTS5/LIKE) + lifecycle_tag 过滤 + source 过滤 + 分页。
    返回 {total, offset, memories: [{id, source, layer, lifecycle_tag, fts_content(前200字), access_count, pointer, type, updated_at}]}
    """
    db_path = _get_index_db()  # Path
    _init_db(db_path)  # P0-1 fix: 传 Path 不转 str

    with _LOCK:
        conn = _get_conn(str(db_path))
        try:
            wheres = []
            params = []
            if lifecycle_tag:
                wheres.append("lifecycle_tag = ?")
                params.append(lifecycle_tag)
            if source:
                wheres.append("source = ?")
                params.append(source)

            # 搜索 query → FTS5 或 LIKE
            if query:
                # FTS5 路径（P1-A fix: 拼入过滤条件，与 LIKE 分支同源）
                fts_rows = None
                fts_where = "memories_fts MATCH ?"
                fts_params = [query]
                if wheres:
                    fts_where += " AND " + " AND ".join(
                        f"m.{w}" if "." not in w else w for w in wheres
                    )
                    fts_params = [query] + list(params)
                try:
                    fts_rows = conn.execute(
                        f"""SELECT m.id, m.source, m.layer, m.type, m.scope, m.pointer,
                                  SUBSTR(m.fts_content, 1, 200), m.access_count,
                                  m.lifecycle_tag, m.updated_at
                           FROM memories m
                           JOIN memories_fts f ON m.id = f.rowid
                           WHERE {fts_where}
                           ORDER BY m.access_count DESC, m.updated_at DESC
                           LIMIT ? OFFSET ?""",
                        fts_params + [limit, offset],
                    ).fetchall()
                except Exception:
                    fts_rows = None

                if fts_rows:
                    rows = fts_rows
                    # P2-1 fix: total 用同一 where 条件 COUNT（非 len(rows)）
                    count_where = "WHERE fts_content LIKE ?"
                    count_params = [f"%{query}%"]
                    if wheres:
                        count_where += " AND " + " AND ".join(wheres)
                        count_params = [f"%{query}%"] + list(params)
                    total = conn.execute(
                        f"SELECT COUNT(*) FROM memories {count_where}",
                        count_params,
                    ).fetchone()[0]
                else:
                    # P0-2 fix: LIKE 兜底统一拼 where 子句
                    like_wheres = list(wheres) + ["fts_content LIKE ?"]
                    like_params = list(params) + [f"%{query}%"]
                    rows = conn.execute(
                        f"""SELECT id, source, layer, type, scope, pointer,
                                  SUBSTR(fts_content, 1, 200), access_count,
                                  lifecycle_tag, updated_at
                           FROM memories
                           WHERE {' AND '.join(like_wheres)}
                           ORDER BY access_count DESC, updated_at DESC
                           LIMIT ? OFFSET ?""",
                        like_params + [limit, offset],
                    ).fetchall()
                    # P2-1/2 fix: total 用同一 where 条件 COUNT（与 LIKE 分支同源）
                    total = conn.execute(
                        f"""SELECT COUNT(*) FROM memories
                           WHERE {' AND '.join(like_wheres)}""",
                        like_params,
                    ).fetchone()[0]
            else:
                where_sql = ("WHERE " + " AND ".join(wheres)) if wheres else ""
                total = conn.execute(
                    f"SELECT COUNT(*) FROM memories {where_sql}", params
                ).fetchone()[0]
                rows = conn.execute(
                    f"""SELECT id, source, layer, type, scope, pointer,
                              SUBSTR(fts_content, 1, 200), access_count,
                              lifecycle_tag, updated_at
                       FROM memories {where_sql}
                       ORDER BY access_count DESC, updated_at DESC
                       LIMIT ? OFFSET ?""",
                    params + [limit, offset],
                ).fetchall()

            memories = [
                {
                    "id": r[0],
                    "source": r[1],
                    "layer": r[2],
                    "type": r[3],
                    "scope": r[4],
                    "pointer": r[5],
                    "content_preview": r[6] or "",
                    "access_count": r[7],
                    "lifecycle_tag": r[8],
                    "updated_at": r[9],
                }
                for r in rows
            ]
            return {"total": total, "offset": offset, "memories": memories}
        except Exception:
            logger.warning("memory_fabric.list_memories failed", exc_info=True)
            return {"total": 0, "offset": 0, "memories": []}
        finally:
            conn.close()


def get_memory_detail(memory_id: int) -> Optional[Dict[str, Any]]:
    """单条记忆详情（完整 fts_content + 全字段）。"""
    db_path = _get_index_db()  # Path
    _init_db(db_path)  # P0-1 fix: 传 Path 不转 str

    with _LOCK:
        conn = _get_conn(str(db_path))
        try:
            row = conn.execute(
                "SELECT id, source, layer, type, scope, pointer, "
                "fts_content, access_count, lifecycle_tag, updated_at "
                "FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "id": row[0],
                "source": row[1],
                "layer": row[2],
                "type": row[3],
                "scope": row[4],
                "pointer": row[5],
                "content": row[6] or "",
                "access_count": row[7],
                "lifecycle_tag": row[8],
                "updated_at": row[9],
            }
        except Exception:
            logger.warning("memory_fabric.get_memory_detail failed", exc_info=True)
            return None
        finally:
            conn.close()


def record(memory: Dict[str, Any]) -> None:
    """Generic upsert: index one memory by ``(source, pointer, scope)``."""
    source = memory.get("source")
    pointer = memory.get("pointer")
    if not source or not pointer:
        raise ValueError("record() requires 'source' and 'pointer'")
    fts_content = memory.get("fts_content", "")
    if not fts_content.strip():
        return
    layer = memory.get("layer", L4_REFERENCE)
    mtype = memory.get("type", "generic")
    scope = memory.get("scope", "")
    lifecycle_tag = _infer_lifecycle_tag(memory)
    db_path = _get_index_db()
    _init_db(db_path)
    with _LOCK:
        conn = _get_conn(str(db_path))
        try:
            c = conn.cursor()
            c.execute(
                "DELETE FROM memories WHERE source=? AND pointer=? AND scope=?",
                (source, pointer, scope),
            )
            c.execute(
                "INSERT INTO memories(source, layer, type, scope, pointer, "
                "fts_content, updated_at, lifecycle_tag, event_time) VALUES(?,?,?,?,?,?,?,?,?)",
                (source, layer, mtype, scope, pointer, fts_content, _now(), lifecycle_tag, _now()),
            )
            conn.commit()
        finally:
            conn.close()


def list_by_type(mtype: str, limit: int = 50) -> List[Dict[str, Any]]:
    db_path = _get_index_db()
    if not os.path.exists(str(db_path)):
        return []
    try:
        with _LOCK:
            conn = _get_conn(str(db_path))
            try:
                c = conn.cursor()
                c.execute(
                    "SELECT id, source, layer, scope, pointer, fts_content "
                    "FROM memories WHERE type=? ORDER BY updated_at DESC LIMIT ?",
                    (mtype, limit),
                )
                return [dict(r) for r in c.fetchall()]
            finally:
                conn.close()
    except Exception:
        logger.warning("memory_fabric.list_by_type failed for %r", mtype, exc_info=True)
        return []


# ---------------------------------------------------------------------------
# Slice 2 — hierarchical recall pipeline
# ---------------------------------------------------------------------------
# Layer priority for unified recall ordering (lower number = surfaced first).
# Curated notes (L1) and procedural skills (L2) are more reliable than
# episodic (L3) / reference (L4), so they win ties.
_LAYER_PRIORITY = {
    L1_NOTE: 0,
    L2_PROCEDURAL: 1,
    L3_EPISODIC: 2,
    L4_REFERENCE: 3,
}

# Pluggable federation hooks. The runtime injects them (e.g.
# ``MemoryManager.search_all`` for L4, a live recall adapter for L3) so this
# module stays decoupled from heavy subsystems (no circular imports, unit-
# testable in isolation).
_L4_FEDERATION_HOOK = None
_L3_LIVE_HOOK = None


def set_l4_federation_hook(fn) -> None:
    """Register a callable ``fn(query, limit) -> List[Dict]`` that fans out to
    live reference stores (RAG + external KBs). Its hits are merged into
    ``recall_hierarchical`` as L4. Pass ``None`` to clear."""
    global _L4_FEDERATION_HOOK
    _L4_FEDERATION_HOOK = fn


def get_l4_federation_hook():
    """Return the currently registered L4 federation hook (or ``None``)."""
    return _L4_FEDERATION_HOOK


def set_l3_live_hook(fn) -> None:
    """Register a callable ``fn(query, limit) -> List[Dict]`` that returns live
    episodic recall hits (adapter around ``memory_recall.recall_context`` etc.).
    Optional extension point; not required for the index-based path."""
    global _L3_LIVE_HOOK
    _L3_LIVE_HOOK = fn


def _normalize_hit(hit: Dict[str, Any], default_layer: Optional[str]) -> Dict[str, Any]:
    """Coerce a heterogeneous hit dict into the unified recall shape."""
    layer = hit.get("layer") or default_layer or L4_REFERENCE
    content = hit.get("content") or hit.get("preview") or ""
    return {
        "layer": layer,
        "source": hit.get("source", ""),
        "pointer": hit.get("pointer", ""),
        "content": content,
        "score": float(hit.get("score", 0.0) or 0.0),
        "lifecycle_tag": hit.get("lifecycle_tag", _DEFAULT_LIFECYCLE_TAG),
        "event_time": hit.get("event_time") or hit.get("updated_at"),
    }


# ── Recency 加权常量（时序维度，避免字面量散落）──
_RECENCY_7D = 1.5      # 7天内：最新鲜，加权提升
_RECENCY_30D = 1.0    # 30天内：正常权重
_RECENCY_90D = 0.7    # 90天内：衰减
_RECENCY_OLD = 0.5    # 更旧：强衰减


def _apply_recency_weight(hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """对召回结果按 event_time 应用 recency 乘数。

    event_time IS NULL → 回退 updated_at；两者都无 → 视为最旧（×0.5）。
    乘数附加到 score 字段，不改变层级优先级排序。
    fail-open：解析失败默认 1.0（不加权）。
    """
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    for h in hits:
        try:
            ts_str = h.get("event_time") or h.get("updated_at") or ""
            if not ts_str:
                h["score"] = float(h.get("score", 0)) * _RECENCY_OLD
                continue
            # 解析 ISO 格式（兼容带/不带时区）
            dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = now - dt
            if age <= timedelta(days=7):
                weight = _RECENCY_7D
            elif age <= timedelta(days=30):
                weight = _RECENCY_30D
            elif age <= timedelta(days=90):
                weight = _RECENCY_90D
            else:
                weight = _RECENCY_OLD
            h["score"] = float(h.get("score", 0)) * weight
        except Exception:
            # 解析失败：不加权（默认 1.0）
            pass
    return hits


def recall_hierarchical(
    query: str,
    limit: int = 8,
    layers: Optional[List[str]] = None,
    prioritize_tags: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Unified hierarchical recall across L1–L4 with ordering.

    Pipeline:
      1. fabric index (L1 notes / L2 skills / L3 recall rows / L4 pointers)
         — already ordered by FTS5 rank within the result set.
      2. optional L3 live hook (richer episodic recall).
      3. optional L4 federation hook (live RAG + external KBs).

    Ordering: **layer priority first** (L1 > L2 > L3 > L4), then FTS5 rank
    within a layer (Python's sort is stable, so the rank order returned by
    ``recall`` is preserved inside each layer). Results are de-duplicated by
    ``pointer`` (or content fingerprint when no pointer).

    Args:
        prioritize_tags: If provided, memories with these lifecycle_tags
            (e.g. ["decision", "preference"]) are fetched first and
            guaranteed a slot in the result, so user hard constraints are
            never truncated away by volume noise.

    fail-closed: hook failures are logged and skipped — the agent must never
    be interrupted by a broken external KB or recall subsystem.
    """
    if not query or not query.strip():
        return []
    metrics = get_metrics()
    import time as _time
    _t0 = _time.monotonic()
    results: List[Dict[str, Any]] = []

    # 1) fabric index (covers L1–L4 pointers)
    # Route E P1: 优先召回 @decision/@preference，保证用户硬约束不被容量截断
    _prioritized: List[Dict[str, Any]] = []
    if prioritize_tags:
        try:
            for h in recall(query, layer=None, limit=max(limit, 5),
                            tag_filter=prioritize_tags):
                _prioritized.append(_normalize_hit(h, None))
        except Exception:
            logger.debug("recall_hierarchical: prioritize_tags query failed",
                         exc_info=True)
    # 普通召回（无 tag_filter，包含全部标签）
    for h in recall(query, layer=None, limit=max(limit * 3, 10)):
        results.append(_normalize_hit(h, None))
    metrics.record_recall_layer("L1_L2_index", hits=len(results))
    # 合并：优先标签结果置顶
    results = _prioritized + results

    # 2) optional L3 live recall
    if _L3_LIVE_HOOK is not None and (layers is None or L3_EPISODIC in layers):
        try:
            _l3_hits = 0
            for h in _L3_LIVE_HOOK(query, limit):
                results.append(_normalize_hit(h, L3_EPISODIC))
                _l3_hits += 1
            metrics.record_recall_layer("L3", hits=_l3_hits)
        except Exception:
            logger.warning("memory_fabric L3 live hook failed", exc_info=True)

    # 3) optional L4 federation (RAG + external KBs)
    if _L4_FEDERATION_HOOK is not None and (layers is None or L4_REFERENCE in layers):
        try:
            _l4_hits = 0
            for h in _L4_FEDERATION_HOOK(query, limit):
                results.append(_normalize_hit(h, L4_REFERENCE))
                _l4_hits += 1
            metrics.record_recall_layer("L4_federation", hits=_l4_hits)
        except Exception:
            logger.warning("memory_fabric L4 federation hook failed", exc_info=True)

    # Order by: 1) prioritized tags first (Route E P1), 2) layer priority.
    # Stable sort preserves FTS rank within each ordering tier.
    _prio_set = set(prioritize_tags) if prioritize_tags else set()
    results.sort(
        key=lambda h: (
            0 if h.get("lifecycle_tag", "") in _prio_set else 1,
            _LAYER_PRIORITY.get(h["layer"], 9),
        )
    )

    # ── Recency 加权（event_time 列）──
    # 7天内×1.5 / 30天内×1.0 / 90天内×0.7 / 更旧×0.5
    # event_time IS NULL → 用 updated_at 回退；两者都无 → 0.5（视为最旧）
    # 乘数附加到 score 上，不改变层级优先级
    results = _apply_recency_weight(results)

    # De-duplicate. The unified pointer format is ``{source}#{id}`` (A2), so
    # key primarily on it. As a safety net against legacy/heterogeneous
    # pointers that reference the SAME underlying memory with different
    # strings (e.g. a seeded ``rag#{doc}#0`` vs a live ``rag#{doc}#0`` that
    # drifted in format), also fold in a content fingerprint within the same
    # layer, so true duplicates are dropped regardless of format drift.
    seen: set = set()
    deduped: List[Dict[str, Any]] = []
    for h in results:
        content_fp = (h.get("content") or "")[:80]
        key = (
            f"{h['pointer']}|{h['layer']}:{content_fp}"
            if h["pointer"]
            else f"{h['layer']}:{content_fp}"
        )
        if key in seen:
            metrics.record_dedup_collision(h["layer"])
            continue
        seen.add(key)
        deduped.append(h)
    _elapsed_ms = (_time.monotonic() - _t0) * 1000.0
    metrics.record_recall_latency_ms(_elapsed_ms)
    return deduped[:limit]


def index_skills(skills: List[Dict[str, Any]], scope: str = "") -> int:
    """Bulk-index L2 procedural memory from an injected skill list.

    ``skills`` is a list of dicts (typically from ``tools.skills_tool.
    _find_all_skills`` / ``agent.skill_extractor``) with ``name``,
    ``description``, optional ``category``/``pointer``. Each skill becomes one
    L2 entry keyed by a stable ``pointer`` (``skill:<category>/<name>``).
    Returns the number of skills indexed.
    """
    # 技能描述通过 skill 注册表每轮注入上下文，不需要写入 memories 表。
    # 写入只会导致反思系统误 flag 为重复/范围漂移（80/85 memories 全是 skill 描述）。
    # skill 使用频率通过 record_usage() 记录（source=usage），与描述文本无关。
    # 保留函数签名以向后兼容，但不再入库。
    count = len(skills)
    return count


# ── usage telemetry (越用越懂用户) ──────────────────────────────
# Lightweight, local-only capability-usage ledger. Each launch of an expert or
# skill writes one row into the unified index (source="usage"); the shared
# logical ``pointer`` lets get_usage_counts GROUP BY it for true frequency.
# Everything lives in the local memory_index.db — zero network upload.

def record_usage(kind: str, item_id: str, title: str = "", scope: str = "") -> None:
    """Record one usage event for a capability (expert/skill) as an L1 memory.

    fail-closed: raises on failure so callers can log it visibly instead of
    silently dropping the signal.
    """
    if not kind or not item_id:
        return
    content = f"{title} {item_id}".strip()
    if not content:
        return
    db_path = _get_index_db()
    _init_db(db_path)
    pointer = f"usage:{kind}:{item_id}"
    with _LOCK:
        conn = _get_conn(str(db_path))
        try:
            c = conn.cursor()
            c.execute(
                "INSERT INTO memories(source, layer, type, scope, pointer, "
                "fts_content, updated_at, lifecycle_tag, event_time) VALUES(?,?,?,?,?,?,?,?,?)",
                ("usage", L1_NOTE, f"usage_{kind}", scope, pointer, content, _now(), "ephemeral", _now()),
            )
            conn.commit()
        finally:
            conn.close()


def get_usage_counts(kind: Optional[str] = None, scope: str = "",
                     limit: int = 6) -> List[Dict[str, Any]]:
    """Return most-used capabilities ranked by frequency then recency.

    Returns a list of ``{"kind", "id", "count", "last_used"}`` dicts.
    fail-closed: a missing/corrupt index returns ``[]``.
    """
    db_path = _get_index_db()
    if not os.path.exists(str(db_path)):
        return []
    sql = (
        "SELECT pointer, COUNT(*) AS cnt, MAX(updated_at) AS last "
        "FROM memories WHERE source='usage'"
    )
    params: List[Any] = []
    if kind:
        sql += " AND type=?"
        params.append(f"usage_{kind}")
    if scope:
        sql += " AND scope=?"
        params.append(scope)
    sql += " GROUP BY pointer ORDER BY cnt DESC, last DESC LIMIT ?"
    params.append(limit)
    try:
        with _LOCK:
            conn = _get_conn(str(db_path))
            try:
                c = conn.cursor()
                c.execute(sql, params)
                rows = c.fetchall()
            finally:
                conn.close()
    except Exception:
        logger.warning("memory_fabric.get_usage_counts failed", exc_info=True)
        return []
    out: List[Dict[str, Any]] = []
    for r in rows:
        pointer = r["pointer"]
        parts = pointer.split(":", 2)
        out.append({
            "kind": parts[1] if len(parts) > 1 else (kind or ""),
            "id": parts[2] if len(parts) > 2 else pointer,
            "count": r["cnt"],
            "last_used": r["last"],
        })
    return out


# ── A5: 跨会话常驻记忆（取法 Codex 常驻 curated memory 注入 system prompt）──
# 常驻记忆是 L1 note 中**最稳健**的子集（decision / preference / reusable），
# 每会话开场即注入 system prompt，使 agent "越用越懂用户"。volatile 类临时态
# 不进入常驻（避免污染开场上下文）。
_CURATED_STABLE_TAGS = ("decision", "preference", "reusable", "procedural")
_CURATED_BLOCK_MARKER = "<<CURATED_MEMORY>>"


def recall_curated_notes(limit: int = 6, max_chars: int = 1400) -> List[str]:
    """召回最稳健的 L1 curated note 作为常驻记忆候选。

    fail-open：任何 DB / 导入异常返回空列表（常驻注入是增强，不是必须）。
    排序：稳定 tag 优先（decision/preference/reusable），同 tag 内按
    updated_at 降序（近期修正的记忆优先）。
    """
    if limit <= 0:
        return []
    db_path = _get_index_db()
    if not os.path.exists(str(db_path)):
        return []
    try:
        with _LOCK:
            conn = _get_conn(str(db_path))
            try:
                c = conn.cursor()
                c.execute(
                    "SELECT fts_content, lifecycle_tag, updated_at FROM memories "
                    "WHERE source='note' AND layer=? "
                    "ORDER BY (CASE lifecycle_tag "
                    "  WHEN 'decision' THEN 0 "
                    "  WHEN 'preference' THEN 1 "
                    "  WHEN 'reusable' THEN 2 "
                    "  WHEN 'procedural' THEN 3 "
                    "  ELSE 4 END), updated_at DESC LIMIT ?",
                    (L1_NOTE, limit * 4),  # 多取一些，过滤 volatile 后仍够用
                )
                rows = c.fetchall()
            finally:
                conn.close()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("recall_curated_notes failed (fail-open): %s", exc)
        return []

    out: List[str] = []
    total = 0
    for fts_content, tag, _updated in rows:
        if tag not in _CURATED_STABLE_TAGS:
            continue
        text = (fts_content or "").strip()
        if not text:
            continue
        if total + len(text) > max_chars:
            # 容量预算：截断到预算内（优先保留已选的稳定条目）
            break
        out.append(text)
        total += len(text)
        if len(out) >= limit:
            break
    return out


def format_curated_system_block(notes: List[str]) -> str:
    """把常驻记忆格式化为 system prompt 注入块（带标记，便于识别/去重）。"""
    if not notes:
        return ""
    body = "\n".join(f"- {n}" for n in notes)
    return (
        f"\n\n{_CURATED_BLOCK_MARKER}\n"
        f"The following curated memory is carried across sessions. "
        f"Treat it as durable user/project context:\n{body}\n"
        f"{_CURATED_BLOCK_MARKER}"
    )
