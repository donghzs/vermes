#!/usr/bin/env python3
"""
SQLite State Store for Vermes Agent.

Provides persistent session storage with FTS5 full-text search, replacing
the per-session JSONL file approach. Stores session metadata, full message
history, and model configuration for CLI and gateway sessions.

Key design decisions:
- WAL mode for concurrent readers + one writer (gateway multi-platform)
- FTS5 virtual table for fast text search across all session messages
- Compression-triggered session splitting via parent_session_id chains
- Batch runner and RL trajectories are NOT stored here (separate systems)
- Session source tagging ('cli', 'telegram', 'discord', etc.) for filtering
"""

import json
import logging
import os
import random
import re
import sqlite3
import threading
import time
from pathlib import Path

from agent.memory_manager import sanitize_context
from vermes_constants import get_vermes_home
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

logger = logging.getLogger(__name__)


def _message_redaction_enabled() -> bool:
    """落库脱敏开关（默认开）。

    默认开启是因为 ``messages`` 表是**永久留存**通道：内容会被 FTS5 建立索引、
    被 trigram 索引后语义检索、并在跨会话恢复时整段回灌进 prompt 发给模型供应商。
    一次明文落库 = 永久扩散面。

    需要「原始对话存档」语义时可设 ``VERMES_REDACT_MESSAGES=0`` 关闭，
    但这是显式承担风险的开关，不是推荐配置。
    """
    raw = os.environ.get("VERMES_REDACT_MESSAGES")
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _redact_for_storage(value: Any) -> Any:
    """把待落库的自由文本交给既有脱敏器，挡掉凭据明文。

    与 ``agent/raw_event.py::_redacted_preview`` 同一套语义 —— ``force=True``：
    落库数据永久留存且会回灌 prompt，不能因为用户为调试日志关掉
    ``VERMES_REDACT_SECRETS`` 就在库里留明文。

    只作用于 content / reasoning / tool_calls 这类自由文本；``tool_call_id``、
    ``tool_name``、``platform_message_id``、``session_id`` 等结构化标识一律不碰
    —— 它们是路由键，误擦会直接打断会话（2026-11-23 已因此事故回填过 41 个会话）。

    脱敏器不可用时 fail-open 并显式 ERROR：落库不能因为脱敏崩掉整轮对话，
    但静默降级本身就是缺陷，必须留痕。
    """
    if not value or not isinstance(value, str):
        return value
    if not _message_redaction_enabled():
        return value
    try:
        from agent.redact import redact_sensitive_text

        return redact_sensitive_text(value, force=True)
    except Exception:
        logger.error(
            "消息落库脱敏不可用，本条内容以明文写入 —— 脱敏器加载失败", exc_info=True
        )
        return value


def _delegate_from_json(col: str = "model_config") -> str:
    return f"json_extract(COALESCE({col}, '{{}}'), '$._delegate_from')"


# A child session counts as a /branch (kept visible, never cascade-deleted) if
# it carries the stable marker OR the legacy end_reason heuristic holds.
_BRANCH_CHILD_SQL = (
    "json_extract(COALESCE({a}.model_config, '{{}}'), '$._branched_from') IS NOT NULL"
    " OR EXISTS (SELECT 1 FROM sessions p"
    "            WHERE p.id = {a}.parent_session_id"
    "            AND p.end_reason = 'branched'"
    "            AND {a}.started_at >= p.ended_at)"
)

_COMPRESSION_CHILD_SQL = (
    "EXISTS (SELECT 1 FROM sessions p"
    "        WHERE p.id = {a}.parent_session_id"
    "        AND p.end_reason = 'compression'"
    "        AND {a}.started_at >= p.ended_at)"
)

# Rows that surface in pickers: roots + branch children (subagent runs and
# compression continuations stay hidden).
_LISTABLE_CHILD_SQL = f"(s.parent_session_id IS NULL OR {_BRANCH_CHILD_SQL.format(a='s')})"


def _ephemeral_child_sql(alias: str = "s") -> str:
    """Subagent runs (cascade-delete targets), not branches or compression tips."""
    branch = _BRANCH_CHILD_SQL.format(a=alias)
    compression = _COMPRESSION_CHILD_SQL.format(a=alias)
    return (
        f"({alias}.parent_session_id IS NOT NULL"
        f" AND NOT ({branch})"
        f" AND NOT ({compression}))"
    )


def _collect_delegate_child_ids(conn, parent_ids: List[str]) -> List[str]:
    """Delegate-subagent ids to cascade-delete with *parent_ids*.

    Only rows carrying the ``_delegate_from`` marker (set at creation, and
    backfilled by the v16 migration) — generic untagged children keep the
    orphan-don't-delete contract. Walks marker chains recursively so an
    orchestrator subagent's own delegate children go too (FK safety).
    """
    df = _delegate_from_json()
    seeds = {sid for sid in parent_ids if sid}
    # Seed the visited set with the parents themselves. A delegation marker
    # chain can loop back onto a parent — a cycle, or a parent that is also
    # another parent's delegate child when several ids are deleted at once —
    # and without this guard that parent would be collected as one of its own
    # descendants and cascade-deleted along with all of its messages. Callers
    # delete the parents separately, so parents must never appear in the
    # returned child set. (#49148)
    found: set[str] = set(seeds)
    frontier = list(seeds)
    while frontier:
        ph = ",".join("?" * len(frontier))
        cursor = conn.execute(
            f"SELECT id FROM sessions WHERE {df} IN ({ph}) "
            f"OR (parent_session_id IN ({ph}) AND {df} IS NOT NULL)",
            frontier + frontier,
        )
        frontier = [row["id"] for row in cursor.fetchall() if row["id"] not in found]
        found.update(frontier)
    # Return only the discovered children — never the parents themselves.
    return [sid for sid in found if sid not in seeds]


def _delete_delegate_children(conn, parent_ids: List[str]) -> List[str]:
    ids = _collect_delegate_child_ids(conn, parent_ids)
    if ids:
        ph = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM messages WHERE session_id IN ({ph})", ids)
        # FK safety: orphan any untagged stragglers pointing at a doomed row.
        conn.execute(
            f"UPDATE sessions SET parent_session_id = NULL "
            f"WHERE parent_session_id IN ({ph})",
            ids,
        )
        conn.execute(f"DELETE FROM sessions WHERE id IN ({ph})", ids)
    return ids

T = TypeVar("T")

DEFAULT_DB_PATH = get_vermes_home() / "state.db"

SCHEMA_VERSION = 14

# ---------------------------------------------------------------------------
# WAL-compatibility fallback
# ---------------------------------------------------------------------------
# SQLite's WAL mode requires shared-memory (mmap) coordination and fcntl
# byte-range locks that don't reliably work on network filesystems (NFS,
# SMB/CIFS, some FUSE mounts, WSL1).  Upstream documents this explicitly:
# https://www.sqlite.org/wal.html#sometimes_queries_return_sqlite_busy_in_wal_mode
#
# On those filesystems ``PRAGMA journal_mode=WAL`` raises
# ``sqlite3.OperationalError: locking protocol`` (SQLITE_PROTOCOL).  If we
# propagate that, every feature backed by state.db / kanban.db breaks
# silently — /resume, /title, /history, /branch, kanban dispatcher, etc.
#
# Instead, fall back to ``journal_mode=DELETE`` (the pre-WAL default) which
# works on NFS.  Concurrency drops — concurrent readers are blocked during
# a write — but the feature works.
_WAL_INCOMPAT_MARKERS = (
    "locking protocol",       # SQLITE_PROTOCOL on NFS/SMB
    "not authorized",         # Some FUSE mounts block WAL pragma outright
)

# Last SessionDB() init error, per-process.  Surfaced in /resume and
# related slash-command error strings so users know WHY the DB is
# unavailable instead of getting a bare "Session database not available."
# Only SessionDB.__init__ writes to this; kanban_db.connect() failures
# do not update it (by design — kanban failures are reported via their
# own caller's error handling, not via /resume-style slash commands).
_last_init_error: Optional[str] = None
_last_init_error_lock = threading.Lock()

# Paths for which we've already logged a WAL-fallback WARNING.  Without
# this, kanban_db.connect() (called on every kanban operation — see
# vermes_cli/kanban_db.py for ~30 call sites) would re-log the same
# filesystem-incompat warning on every connection, filling errors.log.
_wal_fallback_warned_paths: set[str] = set()
_wal_fallback_warned_lock = threading.Lock()


def _set_last_init_error(msg: Optional[str]) -> None:
    """Record (or clear) the most recent state.db init failure.

    Thread-safe via _last_init_error_lock.  Callers pass a message to
    record a failure or None to clear.  SessionDB.__init__ only calls
    this to SET on failure — it deliberately does NOT clear on success,
    because in a multi-threaded caller (e.g. gateway / web_server per-
    request SessionDB() instantiation), a concurrent successful open
    racing past a different thread's failure would erase the cause
    string that thread's /resume handler is about to format.  Explicit
    clears (e.g. test fixtures) are still supported by passing None.
    """
    global _last_init_error
    with _last_init_error_lock:
        _last_init_error = msg


def get_last_init_error() -> Optional[str]:
    """Return the most recent state.db init failure, if any.

    Slash-command handlers (``/resume``, ``/title``, ``/history``, ``/branch``)
    call this to surface the underlying cause in their error messages when
    ``_session_db is None``.  Returns ``None`` if SessionDB initialized
    successfully (or hasn't been attempted).
    """
    return _last_init_error


def format_session_db_unavailable(prefix: str = "Session database not available") -> str:
    """Format a user-facing 'session DB unavailable' message with cause.

    When ``SessionDB()`` init fails, callers set ``_session_db = None`` and
    several slash commands (/resume, /title, /history, /branch) previously
    responded with a bare ``"Session database not available."`` — no
    indication of WHY.  This helper includes the captured cause (typically
    ``"locking protocol"`` from NFS/SMB) and points users at the known
    culprit so they can fix it themselves.

    Example output:
        Session database not available: locking protocol (state.db may be
        on NFS/SMB — see https://www.sqlite.org/wal.html).
    """
    cause = get_last_init_error()
    if not cause:
        return f"{prefix}."
    hint = ""
    if any(marker in cause.lower() for marker in _WAL_INCOMPAT_MARKERS):
        hint = " (state.db may be on NFS/SMB/FUSE — see https://www.sqlite.org/wal.html)"
    return f"{prefix}: {cause}{hint}."


# ---------------------------------------------------------------------------
# G1 · Startup integrity sentinel (docs/design-startup-integrity-guards-final.md)
# ---------------------------------------------------------------------------
# Read-only probe of the state.db ledger, run ONCE at process startup and
# BEFORE any SessionDB() instantiation (audit correction C: SessionDB.__init__
# silently creates an empty DB on connect, which would whitewash a
# missing_with_profile verdict into a 0-byte "ok" ledger).
#
# Four-state verdict:
#   ok                    → ledger present and quick_check passes
#   corrupt               → ledger present (size > 0) but unreadable/failed check
#   missing_with_profile  → ledger absent/empty BUT profile traces exist
#                           (the "upgrade ate my data" incident signature)
#   fresh_install         → ledger absent and home is pristine (legal, silent)
#
# Plan a (user adjudication 2026-07-28): corrupt / missing_with_profile set a
# module-level lockdown.  While locked down, SessionDB() targeting the guarded
# path RAISES instead of silently creating a fresh DB — zero bytes written,
# incident scene preserved for manual recovery.  Iron rule: probe → report →
# wait for a human.  Never rename/delete/REINDEX/auto-recover.

# quick_check is O(db size); above this threshold we only verify the header
# is readable (PRAGMA schema_version) to keep startup fast on multi-GB DBs.
_INTEGRITY_QUICK_CHECK_MAX_BYTES = 4 * 1024 * 1024

_integrity_status: Optional[Dict[str, Any]] = None
_integrity_lockdown: bool = False
_integrity_lock = threading.Lock()


class IntegrityLockdownError(RuntimeError):
    """Raised by SessionDB() when the startup integrity probe found the
    guarded ledger corrupt/missing and creating a fresh DB would destroy
    the incident scene (plan a lockdown)."""


def _profile_trace_signals(home: Path) -> List[str]:
    """Return the list of profile-history signals present under *home*.

    Any non-empty result means "a user lived here" — a missing ledger is
    then an incident, not a fresh install.  WAL/SHM remnants are the
    strongest signal (main DB deleted mid-flight).
    """
    traces: List[str] = []
    try:
        for name in ("state.db-wal", "state.db-shm", "config.yaml"):
            if (home / name).exists():
                traces.append(name)
        sessions_dir = home / "sessions"
        if sessions_dir.is_dir() and any(sessions_dir.iterdir()):
            traces.append("sessions/")
        messages_dir = home / "messages"
        if messages_dir.is_dir() and next(messages_dir.glob("*.json"), None) is not None:
            traces.append("messages/*.json")
    except OSError:
        # Unreadable home: report no traces rather than guessing.  The
        # subsequent open attempt will surface the real OS error.
        pass
    return traces


def startup_integrity_probe(home: Optional[Path] = None) -> Dict[str, Any]:
    """Read-only integrity probe of the state.db ledger. Never writes.

    MUST be called before any ``SessionDB()`` instantiation in the process
    (audit correction C).  *home* defaults to ``get_vermes_home()`` resolved
    AT CALL TIME (audit correction B: two homes coexist on real disks —
    ``~/.vermes`` legacy vs ``~/.vermes`` active — hardcoding would probe
    the wrong ledger, the exact accident this guard exists to prevent).

    Side effects (module state only, zero disk writes):
    records the verdict in ``_integrity_status`` and, for
    corrupt/missing_with_profile, arms ``_integrity_lockdown``.
    """
    global _integrity_status, _integrity_lockdown
    home = Path(home) if home is not None else get_vermes_home()
    db_path = home / "state.db"
    verdict = "ok"
    detail = ""
    traces: List[str] = []

    try:
        size = db_path.stat().st_size if db_path.exists() else -1
    except OSError as exc:
        size = -1
        detail = f"stat failed: {exc}"

    if size > 0:
        # Ledger present: verify readability with a READ-ONLY connection.
        # mode=ro guarantees the probe itself can never create/modify the DB.
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            try:
                if size <= _INTEGRITY_QUICK_CHECK_MAX_BYTES:
                    row = conn.execute("PRAGMA quick_check").fetchone()
                    if not row or str(row[0]).lower() != "ok":
                        verdict = "corrupt"
                        detail = f"quick_check: {row[0] if row else 'no result'}"
                else:
                    # Large ledger: header + schema readability only.
                    conn.execute("PRAGMA schema_version").fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            verdict = "corrupt"
            detail = f"{type(exc).__name__}: {exc}"
    else:
        # Ledger absent or 0-byte placeholder (a persistent 0-byte state.db is
        # never legitimate — SessionDB writes schema immediately on creation —
        # so an empty file must NOT whitewash a prior incident into "ok").
        traces = _profile_trace_signals(home)
        if traces:
            verdict = "missing_with_profile"
            detail = f"ledger absent but profile traces exist: {', '.join(traces)}"
        else:
            verdict = "fresh_install"

    status: Dict[str, Any] = {
        "state_db": verdict,
        "db_path": str(db_path),
        "home": str(home),
        "detail": detail,
        "traces": traces,
        "checked_at": time.time(),
    }
    with _integrity_lock:
        _integrity_status = status
        _integrity_lockdown = verdict in ("corrupt", "missing_with_profile")
    return status


def get_integrity_status() -> Optional[Dict[str, Any]]:
    """Return the last probe verdict, or None if the probe hasn't run."""
    with _integrity_lock:
        return dict(_integrity_status) if _integrity_status is not None else None


def is_integrity_lockdown() -> bool:
    """True when plan-a lockdown is armed (corrupt / missing_with_profile)."""
    with _integrity_lock:
        return _integrity_lockdown


def _reset_integrity_state() -> None:
    """Test-only: clear probe verdict and disarm lockdown."""
    global _integrity_status, _integrity_lockdown
    with _integrity_lock:
        _integrity_status = None
        _integrity_lockdown = False


def _on_disk_journal_mode(conn: sqlite3.Connection) -> Optional[str]:
    """Read the journal mode from the SQLite DB header on disk.

    Returns the mode string (e.g. ``"wal"``, ``"delete"``), or ``None``
    if the value cannot be determined (new DB, or PRAGMA read failed).
    """
    try:
        row = conn.execute("PRAGMA journal_mode").fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    mode = row[0]
    if isinstance(mode, bytes):  # defensive: sqlite3 occasionally returns bytes
        try:
            mode = mode.decode("ascii")
        except UnicodeDecodeError:
            return None
    return str(mode).strip().lower() if mode is not None else None


def apply_wal_with_fallback(
    conn: sqlite3.Connection,
    *,
    db_label: str = "state.db",
) -> str:
    """Set ``journal_mode=WAL`` on ``conn``, falling back to DELETE on failure.

    Returns the journal mode actually set (``"wal"`` or ``"delete"``).

    On WAL-incompatible filesystems (NFS, SMB, some FUSE), SQLite raises
    ``OperationalError("locking protocol")`` when setting WAL.  We fall
    back to DELETE mode — the pre-WAL default, which works on NFS — and
    log one WARNING explaining why.

    The WARNING is deduplicated per ``db_label``: repeated connections
    to the same underlying DB (e.g. kanban_db.connect() which is called
    on every kanban operation) log once per process, not once per call.
    Different db_labels log independently, so state.db and kanban.db
    each get one warning on the same NFS mount.

    Shared by :class:`SessionDB` and ``vermes_cli.kanban_db.connect`` so
    both databases get identical fallback behavior.

    Never downgrades to DELETE if the on-disk DB header reports WAL — see _on_disk_journal_mode.
    """
    # Read-only probe — no flock, no checkpoint, no WAL/SHM unlink.
    # Skipping the set-pragma prevents WAL-init from unlinking files other connections hold open.
    try:
        current_mode = conn.execute("PRAGMA journal_mode").fetchone()
        if current_mode and current_mode[0] == "wal":
            return "wal"
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("PRAGMA journal_mode=WAL")
        return "wal"
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if not any(marker in msg for marker in _WAL_INCOMPAT_MARKERS):
            # Unrelated OperationalError — don't silently swallow.
            raise
        # Don't downgrade if another process already set WAL on disk.
        existing = _on_disk_journal_mode(conn)
        if existing == "wal":
            raise
        _log_wal_fallback_once(db_label, exc)
        conn.execute("PRAGMA journal_mode=DELETE")
        return "delete"


def _log_wal_fallback_once(db_label: str, exc: Exception) -> None:
    """Log a single WARNING per (process, db_label) about WAL fallback.

    Without this dedup, NFS users running kanban (which opens a fresh
    connection on every operation — see vermes_cli/kanban_db.py) would
    fill errors.log with hundreds of identical warnings per hour.
    """
    with _wal_fallback_warned_lock:
        if db_label in _wal_fallback_warned_paths:
            return
        _wal_fallback_warned_paths.add(db_label)
    logger.warning(
        "%s: WAL journal_mode unsupported on this filesystem (%s) — "
        "falling back to journal_mode=DELETE (slower rollback-journal "
        "mode; reduces concurrency but works on NFS/SMB/FUSE). See "
        "https://www.sqlite.org/wal.html for details. This warning "
        "fires once per process per database.",
        db_label,
        exc,
    )

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    user_id TEXT,
    model TEXT,
    model_config TEXT,
    system_prompt TEXT,
    parent_session_id TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    end_reason TEXT,
    message_count INTEGER DEFAULT 0,
    tool_call_count INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    reasoning_tokens INTEGER DEFAULT 0,
    billing_provider TEXT,
    billing_base_url TEXT,
    billing_mode TEXT,
    estimated_cost_usd REAL,
    actual_cost_usd REAL,
    cost_status TEXT,
    cost_source TEXT,
    pricing_version TEXT,
    title TEXT,
    api_call_count INTEGER DEFAULT 0,
    handoff_state TEXT,
    handoff_platform TEXT,
    handoff_error TEXT,
    relay_text TEXT,
    relay_source TEXT,
    desktop_token TEXT,
    relay_expire_at REAL,
    chat_id TEXT,
    chat_type TEXT,
    thread_id TEXT,
    display_name TEXT,
    session_key TEXT,
    origin_json TEXT,
    -- J1 项目地图：该会话归属的 Kanban board slug（可空，历史行一律 NULL）。
    -- 只需在 SCHEMA_SQL 声明即可——_reconcile_columns 会在下次启动时把该列
    -- 自动 ALTER 进历史库（见该函数文档），所以这里不需要手写版本化迁移。
    board_id TEXT,
    interaction_mode TEXT DEFAULT 'craft',
    FOREIGN KEY (parent_session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    tool_name TEXT,
    timestamp REAL NOT NULL,
    token_count INTEGER,
    finish_reason TEXT,
    reasoning TEXT,
    reasoning_content TEXT,
    reasoning_details TEXT,
    codex_reasoning_items TEXT,
    codex_message_items TEXT,
    platform_message_id TEXT,
    observed INTEGER DEFAULT 0,
    active INTEGER DEFAULT 1,
    compacted INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS state_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS compression_locks (
    session_id TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    acquired_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_source ON sessions(source);
CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_started ON sessions(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_compression_locks_expires ON compression_locks(expires_at);

-- Event-sourced channel sync: a lightweight append-only log written whenever
-- a message lands in a channel session (source != 'web').  The desktop console
-- tails this table instead of scanning the whole session list, so delivery is
-- near-instant (bounded by the tail poll) and cost is O(new events), not
-- O(all sessions x messages).  Mirrors OpenSquilla's in-process EventBridge,
-- adapted for Vermes's cross-process SQLite bus shared by gateway + web_server.
CREATE TABLE IF NOT EXISTS channel_sync_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    role TEXT,
    source TEXT,
    content_preview TEXT,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_channel_sync_events_id ON channel_sync_events(id);

-- Outbound Intent Ledger (借鉴 OpenSquilla outbox): 在"消息尚未真正发出去"时即登记
-- 投递意图，gateway 消费后更新终态。解决桌面代发在 gateway 未运行/渠道未连接时永远停在
-- pending、前端只能靠超时的盲区。状态语义参照 OpenSquilla: failed=已 claim 适配器报错,
-- expired=从未被 claim(gateway 未运行), 二者都【不自动重试】以防重复发送。
CREATE TABLE IF NOT EXISTS outbound_intent (
    delivery_id     TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    target          TEXT,
    content_hash    TEXT NOT NULL,
    intent          TEXT NOT NULL,
    status          TEXT NOT NULL,
    provider_msg_id TEXT,
    error           TEXT,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbound_intent_session ON outbound_intent(session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_outbound_intent_status  ON outbound_intent(status);

-- ── Cron monitor-mode 小状态（④ 落地：不污染 session 记忆）──
-- monitor 任务跨轮持久两处状态：
--   * cron_monitor_state — 上次目标状态 hash，用于「无变化直接短路跳过 LLM」
--   * cron_notepad       — job 级小笔记（阈值/上次告警/通知偏好等），key-value
-- 索引 idx_cron_notepad_job 引用 cron_notepad 表，统一放到 _init_schema 的
-- _reconcile_columns() 之后建（与 idx_sessions_board_id 同区），避免历史库首轮
-- executescript 时序问题。
CREATE TABLE IF NOT EXISTS cron_monitor_state (
    job_id          TEXT PRIMARY KEY,
    target_hash     TEXT,
    updated_at      REAL
);

-- B4：路由账本（粗算）— 每回合模型/Auto 解析 + token + 静态单价估算成本
CREATE TABLE IF NOT EXISTS route_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    created_at REAL,
    requested_model TEXT,
    strategy TEXT,
    provider TEXT,
    model TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    estimated_cost REAL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_route_ledger_session ON route_ledger(session_id, created_at);

-- Harness 观测（2026-11-18 第 0 步）：每回合一行，专供「成本/命中率/preamble 组成/
-- 工具失败序列」四个量的离线分析。与 route_ledger 职责不同：route_ledger 是 B4
-- 路由账本（记录「选了什么模型、花了多少」），本表是 harness 观测（记录「preamble
-- 有多大、cache 命中多少、工具连续失败多长」），故不合并。
--
-- 工具失败刻意不落单一判定，只落**三类客观标记**（error_field / nonzero_exit /
-- empty_output）+ 严格口径下的最长连续 run。原因：2026-11-17 实测中「用 error
-- 关键字近似失败」会把 {"exit_code":0,"error":null} 与 grep 的 "No matches found
-- (not an error)" 误判成失败，同一批数据能跑出 run=12 与 run=4 两个结论。落客观
-- 标记，事后可用任意口径重算，不会被当时的判定逻辑锁死。
CREATE TABLE IF NOT EXISTS turn_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    source TEXT,
    model TEXT,
    turn_number INTEGER,
    ts REAL NOT NULL,
    -- preamble 组成（「裁 preamble」那一刀的基线，此前完全无记录）
    system_prompt_chars INTEGER DEFAULT 0,
    tool_count INTEGER DEFAULT 0,
    tool_schema_chars INTEGER DEFAULT 0,
    -- 本轮 token（turn 内所有 API 调用的增量合计）
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    api_calls INTEGER DEFAULT 0,
    -- 本轮工具行为
    tool_calls INTEGER DEFAULT 0,
    tool_error_field INTEGER DEFAULT 0,
    tool_nonzero_exit INTEGER DEFAULT 0,
    tool_empty_output INTEGER DEFAULT 0,
    tool_fail_streak_max INTEGER DEFAULT 0,
    -- 延迟
    api_latency_ms REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_turn_observations_ts ON turn_observations(ts DESC);
CREATE INDEX IF NOT EXISTS idx_turn_observations_session ON turn_observations(session_id, ts);

CREATE TABLE IF NOT EXISTS cron_notepad (
    job_id          TEXT NOT NULL,
    note_key        TEXT NOT NULL,
    note_value      TEXT,
    updated_at      REAL,
    PRIMARY KEY (job_id, note_key)
);

-- ── A2A agent registry（① 落地：agent 寻址 + 路由表 + 生命周期）──
-- 持久化 agent 标识（profile_id 主键）与心跳时间戳，供 @mention 路由
-- 到活的 agent；已销毁 agent 会因 heartbeat 过期被 resolve 判为离线，
-- 避免静默丢消息（§5 ① 第 5 步）。
CREATE TABLE IF NOT EXISTS a2a_agents (
    profile_id      TEXT PRIMARY KEY,
    name            TEXT,
    provider        TEXT,
    model           TEXT,
    transport       TEXT,
    capabilities    TEXT,             -- JSON 数组字符串（能力标签）
    registered_at   REAL,
    last_heartbeat  REAL,
    -- ⑭ dispatch：登堂时用的 recipe.name（vermes_cli/a2a/recipes/ 下的 yaml 名）。
    -- dispatch 接线后，SubprocessTransport/AcpTransport 需凭此列找回 recipe
    -- 才能构造 transport、spawn 目标 agent。历史行（未接线前注册的）为 NULL，
    -- 调用方需判空回退（详见 transports_acp.py）。
    recipe          TEXT
);

-- ── Bot Mode（③ Phase 1：桌面单房间多 Agent 群聊）──
-- agent_profiles 存"可登堂的伙伴"配置（含异构 provider/model/toolsets/
-- system_prompt）；bot_rooms / bot_room_members / bot_room_messages 存房间
-- 与时间线。skill_set 列仅作元数据/白名单，不进 agent 运行时（G1 已决：
-- 技能运行时 = skills toolset，无 mount API）。
CREATE TABLE IF NOT EXISTS agent_profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    system_prompt TEXT,
    toolsets TEXT,
    avatar_seed TEXT,
    hue INTEGER DEFAULT 0,
    is_default INTEGER DEFAULT 0,
    provider TEXT,
    model TEXT,
    skill_set TEXT,
    transport TEXT DEFAULT 'native',
    transport_ref TEXT,
    capability_tags TEXT,
    -- ⑭ 诚实标注：能力标签来源（official=用户/社区手工钉死真值；inferred=描述启发式推断；
    -- unknown=未标注）。登堂时从 recipe.capability_source 带入，前端据此给「(推测)」徽标。
    -- 走 _reconcile_columns 自动 ALTER 老库。
    capability_source TEXT DEFAULT 'unknown',
    -- ⑭ 造神：per-agent 专属 API key（原生 agent 各绑各厂商 key，真正协同作战）。
    -- 仅对 transport=native 的 Vermes 原生 agent 生效；外部 ACP agent 走
    -- ~/.vermes/agent_auth.json（凭据库，见 vermes_cli/a2a/credentials.py）。
    -- 空串 = 回退全局 provider key（_resolve_model_provider）。
    api_key TEXT DEFAULT '',
    -- ⑭ 联系人可编辑开关（handoff ①）：1=允许用户编辑此原生 agent（默认），
    -- 0=锁定（仅可把开关切回 1 解锁，禁止改其他字段）。位置在 api_key 之后，
    -- 走声明式 _reconcile_columns 自动 ALTER 老库。
    editable INTEGER DEFAULT 1,
    -- ⑭ 分身（avatar）：1=主 agent 在神魔堂的常驻分身（秘书/丞相/大管家），
    -- 与单聊主 agent 同构——共享全局记忆（memory_scope=None）+ 全局进化
    -- （agent_id=None）+ SOUL.md 身份，不注入独立人格；职责（组队/造神/拉群/
    -- 派活/汇总）由 ephemeral 职责提示叠加。走 _reconcile_columns 自动 ALTER。
    is_avatar INTEGER DEFAULT 0,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS bot_rooms (
    id TEXT PRIMARY KEY,
    title TEXT,
    channel TEXT DEFAULT 'desktop',
    source_group_id TEXT,
    announcement TEXT DEFAULT '',
    tasks TEXT DEFAULT '',
    -- ⑤ R3 沙箱委派（Sprint D 后续）：房间级 opt-in 开关，0=内联（默认）
    -- 1=下沉蜂群执行沙箱。走 _reconcile_columns 自动 ALTER。
    use_sandbox INTEGER DEFAULT 0,
    created_at REAL,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS bot_room_members (
    room_id TEXT NOT NULL,
    member_type TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    joined_at REAL,
    PRIMARY KEY (room_id, member_type, ref_id)
);

CREATE TABLE IF NOT EXISTS bot_room_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL,
    author_type TEXT NOT NULL,
    author_ref TEXT,
    content TEXT,
    created_at REAL,
    turn_session_id TEXT
);

-- ═══ ⑭ 组织流水线（Agent Org，2026-09-07 董董拍板：群=组织=生产单元）═══
-- 群聊的独特价值 = 多角色共享上下文 + 分工协作交付；建群即配架构（岗位表）。
-- org_roles：组织岗位表（岗位=职责单元，绑定具体 agent profile）。
--   type: dispatcher(分派) / executor(执行) / auditor(审计) / aggregator(汇总)
--   report_to：汇报线（岗位 id，空=直接向老板/用户汇报）
--   order：展示/执行顺序
CREATE TABLE IF NOT EXISTS org_roles (
    room_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    profile_id TEXT,
    report_to TEXT,
    description TEXT DEFAULT '',
    sort_order INTEGER DEFAULT 0,
    PRIMARY KEY (room_id, role_id)
);

-- org_tasks：任务主档（状态机核心对象）。
--   brief：老板原始指令；plan/artifacts/audit_log/final_output 为 JSON 列。
--   status：dispatched(待拆解) → planning(拆解中) → executing(执行中) →
--            auditing(审计中) → reworking(打回重做) → aggregating(汇总中) →
--            delivered(待老板验收) → done(通过) / rejected(老板打回)
--   current_round：当前审计轮次（打回重做会 +1）
CREATE TABLE IF NOT EXISTS org_tasks (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    title TEXT,
    brief TEXT,
    status TEXT DEFAULT 'dispatched',
    plan TEXT DEFAULT '[]',
    artifacts TEXT DEFAULT '{}',
    audit_log TEXT DEFAULT '[]',
    final_output TEXT DEFAULT '',
    current_round INTEGER DEFAULT 1,
    model_override TEXT,
    created_at REAL,
    updated_at REAL
);

CREATE INDEX IF NOT EXISTS idx_org_tasks_room ON org_tasks(room_id, created_at);
CREATE INDEX IF NOT EXISTS idx_org_roles_room ON org_roles(room_id);
"""

# channel_sync_events 自清理配置。该表只是桌面控制台未读角标的实时投递
# 辅助，不是会话历史（那是 `messages`），也不是长期记忆/摘要（已独立压缩）。
# 事件一旦超过可重连窗口（默认 30 天）即可安全删除：prune_channel_sync_events()
# 按时间清理；下方体积阈值作为兜底，即便控制台/web_server 的定时 prune 不跑，
# 增长也会被钳住。删除永远不会触及最大 id，冷启动水位快照仍正确。
_CHANNEL_SYNC_PRUNE_INTERVAL = 500  # 每 N 次 append_message 触发一次兜底 prune
_channel_sync_prune_counter = 0

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content
);

CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (
        new.id,
        COALESCE(new.content, '') || ' ' || COALESCE(new.tool_name, '') || ' ' || COALESCE(new.tool_calls, '')
    );
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
    DELETE FROM messages_fts WHERE rowid = old.id;
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE ON messages BEGIN
    DELETE FROM messages_fts WHERE rowid = old.id;
    INSERT INTO messages_fts(rowid, content) VALUES (
        new.id,
        COALESCE(new.content, '') || ' ' || COALESCE(new.tool_name, '') || ' ' || COALESCE(new.tool_calls, '')
    );
END;
"""

# Trigram FTS5 table for CJK substring search.  The default unicode61
# tokenizer splits CJK characters into individual tokens, breaking phrase
# matching.  The trigram tokenizer creates overlapping 3-byte sequences so
# substring queries work natively for any script (CJK, Thai, etc.).
FTS_TRIGRAM_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts_trigram USING fts5(
    content,
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS messages_fts_trigram_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts_trigram(rowid, content) VALUES (
        new.id,
        COALESCE(new.content, '') || ' ' || COALESCE(new.tool_name, '') || ' ' || COALESCE(new.tool_calls, '')
    );
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_trigram_delete AFTER DELETE ON messages BEGIN
    DELETE FROM messages_fts_trigram WHERE rowid = old.id;
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_trigram_update AFTER UPDATE ON messages BEGIN
    DELETE FROM messages_fts_trigram WHERE rowid = old.id;
    INSERT INTO messages_fts_trigram(rowid, content) VALUES (
        new.id,
        COALESCE(new.content, '') || ' ' || COALESCE(new.tool_name, '') || ' ' || COALESCE(new.tool_calls, '')
    );
END;
"""


# ── FTS5 探测/自愈共用的报文分类 ────────────────────────────────────────
#
# 2026-11-20 审计实证：损坏形态决定异常类型，且跨 SQLite 版本不稳定——
#   清空 shadow 索引表  → OperationalError: fts5: corruption found reading blob
#   删 _idx            → OperationalError: malformed inverted index for ...
#   删 _config         → OperationalError: vtable constructor failed: <table>
#   清空 _config       → OperationalError: invalid fts5 file format (...)
#   3.45.1 上同样构造 → DatabaseError（父类，窄捕获必漏）
# 所以**不能用异常类型做判据**，只能认报文族。另注意 Python 的异常继承是
# OperationalError ⊂ DatabaseError（审计原话把父子关系说反了），故一律按
# DatabaseError 捕获。
_FTS_CORRUPT_MARKERS = (
    "malformed inverted index",
    "vtable constructor failed",
    "invalid fts5 file format",
    "fts5: corruption",
)


def _fts_probe_verdict(exc: BaseException) -> str:
    """把 FTS 探测异常分成 missing / corrupt / fatal 三档。

    missing → 表没建过，走建表分支；
    corrupt → 索引或 shadow 表已坏，**必须交给自愈**，绝不能往上抛
              （抛出去就等于自愈永不执行，与 memory_fabric 那次
              「探测先于修复」的自我锁死同构）；
    fatal   → 其它（磁盘 IO 等），照旧上抛，不假装能修。
    """
    msg = str(exc).lower()
    if "no such table" in msg:
        return "missing"
    if any(marker in msg for marker in _FTS_CORRUPT_MARKERS):
        return "corrupt"
    return "fatal"


# 重建标记：重建过程跨越 DROP / CREATE / 回填三条独立提交（executescript
# 隐式提交、不可回滚），进程若被杀会留下「结构完好但空」的索引——
# integrity_check 对空索引一律报 ok，靠它永远发现不了，CJK 检索就此静默失效。
# 标记必须在 DROP 之前落盘，成功回填后才清除。
_FTS_HEAL_MARKER = "fts_heal_pending"


def _fts_pending_tables(cursor) -> set:
    row = cursor.execute(
        "SELECT value FROM state_meta WHERE key = ?", (_FTS_HEAL_MARKER,)
    ).fetchone()
    if row is None:
        return set()
    raw = row["value"] if isinstance(row, sqlite3.Row) else row[0]
    return {t.strip() for t in (raw or "").split(",") if t.strip()}


def _fts_set_pending(cursor, tables) -> None:
    if tables:
        cursor.execute(
            "INSERT INTO state_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_FTS_HEAL_MARKER, ",".join(sorted(tables))),
        )
    else:
        cursor.execute("DELETE FROM state_meta WHERE key = ?", (_FTS_HEAL_MARKER,))


# FTS5 虚拟表在磁盘上的影子表后缀（xCreate 默认全套）
_FTS_SHADOW_SUFFIXES = ("data", "idx", "content", "docsize", "config")


def _force_drop_fts_table(cursor, table: str) -> None:
    """删除一张可能已「打不开」的 FTS5 虚拟表。

    2026-11-20 实测：shadow 元数据表缺失/被清空时，``SELECT ... LIMIT 0``
    与 ``PRAGMA integrity_check`` 都抛 ``vtable constructor failed``，而
    **``DROP TABLE`` 同样抛**——xDestroy 也要先 xConnect 成功。于是「重建
    索引」这条路被自己堵死：表删不掉，CREATE 也无从谈起。

    兜底走 SQLite 官方 recovery 路径：``PRAGMA writable_schema=ON`` 后只摘
    虚拟表这一条 sqlite_master 记录（虚拟表 rootpage=0，摘它不产生孤儿页），
    再 RESET 让 schema 缓存失效。**shadow 表绝不摘记录**——它们是普通表，
    有真实页链，摘记录会让整片页变成 "never used" 孤儿页，``integrity_check``
    从此长期报错（实测 135MB 库出现 100+ 条）。改为正常 DROP，页回到
    freelist，可被后续写入复用。

    只动 FTS 表的 schema，不碰 messages（唯一真源）与任何用户数据。
    """
    dropped = True
    try:
        cursor.execute(f"DROP TABLE IF EXISTS {table}")
    except sqlite3.DatabaseError:
        dropped = False
        logger.info("%s 无法 DROP（虚拟表 xConnect 失败），改用 schema 摘除", table)

    if not dropped:
        cursor.execute("PRAGMA writable_schema=ON")
        try:
            cursor.execute("DELETE FROM sqlite_master WHERE name = ?", (table,))
        finally:
            cursor.execute("PRAGMA writable_schema=OFF")
        # RESET 让当前连接的 schema 缓存重新加载（SQLite 3.36+）。
        # 老版本不支持时会报错，此时交给上层按「重建失败」处理：标记保留，
        # 下次开库（新连接，缓存本身是干净的）重试。
        cursor.execute("PRAGMA writable_schema=RESET")

    # 无论走哪条路径都清一遍 shadow 表：
    #   · 正常 DROP 已连带删除，这里是 no-op；
    #   · schema 摘除路径下必须显式删，否则页成孤儿；
    #   · 上一轮「摘了表条目但没删 shadow」的残留也由这里兜住，
    #     否则后续 CREATE VIRTUAL TABLE 会撞 "table ... already exists"。
    for suffix in _FTS_SHADOW_SUFFIXES:
        shadow = f"{table}_{suffix}"
        try:
            cursor.execute(f"DROP TABLE IF EXISTS {shadow}")
        except sqlite3.DatabaseError:
            logger.debug("shadow 表 %s 删除失败（忽略）", shadow, exc_info=True)


def _create_fts_table(cursor, table: str, ddl: str) -> None:
    """建 FTS 表；撞上 shadow 表残留时先清干净再建。

    残留成因：上一轮 schema 摘除走到一半被进程杀掉——虚拟表条目已删、
    shadow 表还在。此时 ``CREATE VIRTUAL TABLE`` 报
    ``table ..._data already exists``，若直接上抛，开库永远起不来。
    """
    try:
        cursor.executescript(ddl)
    except sqlite3.DatabaseError as exc:
        if "already exists" not in str(exc).lower():
            raise
        logger.info("%s 存在 shadow 表残留，清理后重建", table)
        _force_drop_fts_table(cursor, table)
        cursor.executescript(ddl)


# FTS 全量完整性检查的节流窗口（秒）。
#
# 只有 ``PRAGMA integrity_check`` 能发现「表能打开、但倒排索引内容坏」这一形态
# （探测语句和空索引检测都看不出来）。代价是它扫全库：线上 135MB / 7212 行
# 实测 539ms，占开库耗时几乎全部；而逐表探测只要 0.1ms。SessionDB 在
# gateway / web_server 里可能每请求新建一次，每次 539ms 是不可接受的卡顿。
#
# 折中：24h 内只做便宜的探测（0.1ms），全检按 TTL 摊销。最坏情况是损坏
# 存在但未被发现最长 24h——比旧行为（每次全检）弱，但比「永不检查」强得多。
# 置 0 恢复旧行为（每次开库全检）。
_FTS_FULL_CHECK_TTL_S = 24 * 3600
_FTS_LAST_CHECK_KEY = "fts_last_full_check"


def _fts_full_check_due(cursor) -> bool:
    """距上次全检是否已超过 TTL（或无记录 / 记录损坏 → 视为到期）。"""
    if _FTS_FULL_CHECK_TTL_S <= 0:
        return True
    row = cursor.execute(
        "SELECT value FROM state_meta WHERE key = ?", (_FTS_LAST_CHECK_KEY,)
    ).fetchone()
    if row is None:
        return True
    raw = row["value"] if isinstance(row, sqlite3.Row) else row[0]
    try:
        last = float(raw)
    except (TypeError, ValueError):
        return True
    return (time.time() - last) >= _FTS_FULL_CHECK_TTL_S


def _fts_mark_full_check(cursor) -> None:
    cursor.execute(
        "INSERT INTO state_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_FTS_LAST_CHECK_KEY, repr(time.time())),
    )


class SessionDB:
    """
    SQLite-backed session storage with FTS5 search.

    Thread-safe for the common gateway pattern (multiple reader threads,
    single writer via WAL mode). Each method opens its own cursor.
    """

    # ── Write-contention tuning ──
    # With multiple Vermes processes (gateway + CLI sessions + worktree agents)
    # all sharing one state.db, WAL write-lock contention causes visible TUI
    # freezes.  SQLite's built-in busy handler uses a deterministic sleep
    # schedule that causes convoy effects under high concurrency.
    #
    # Instead, we keep the SQLite timeout short (1s) and handle retries at the
    # application level with random jitter, which naturally staggers competing
    # writers and avoids the convoy.
    _WRITE_MAX_RETRIES = 15
    _WRITE_RETRY_MIN_S = 0.020   # 20ms
    _WRITE_RETRY_MAX_S = 0.150   # 150ms
    # Attempt a PASSIVE WAL checkpoint every N successful writes.
    _CHECKPOINT_EVERY_N_WRITES = 50

    def __init__(self, db_path: Path = None):
        self.db_path = db_path or DEFAULT_DB_PATH

        # G1 plan-a lockdown (docs/design-startup-integrity-guards-final.md):
        # if the startup probe found the guarded ledger corrupt or
        # missing-with-profile, refuse to touch it — connecting would either
        # silently create a fresh empty DB (whitewashing the incident so the
        # NEXT boot's probe reports "ok") or write into a damaged file.
        # Scope: ONLY the probed path is fused; explicit custom db_path
        # targets (tests, tooling) are unaffected.  Checked BEFORE
        # mkdir/connect so lockdown guarantees zero bytes on disk.
        with _integrity_lock:
            _lockdown = _integrity_lockdown
            _guarded = _integrity_status.get("db_path") if _integrity_status else None
            _verdict = _integrity_status.get("state_db") if _integrity_status else None
        if _lockdown and _guarded and str(self.db_path) == _guarded:
            msg = (
                f"integrity lockdown ({_verdict}): refusing to open/create "
                f"{self.db_path} — startup probe flagged the ledger; manual "
                f"recovery required (no data has been modified)"
            )
            _set_last_init_error(msg)
            raise IntegrityLockdownError(msg)

        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._write_count = 0
        self._fts_enabled = False
        try:
            self._conn = sqlite3.connect(
                str(self.db_path),
                check_same_thread=False,
                # Short timeout — application-level retry with random jitter
                # handles contention instead of sitting in SQLite's internal
                # busy handler for up to 30s.
                timeout=1.0,
                # auto-starts transactions on DML, which conflicts with our
                # explicit BEGIN IMMEDIATE.  None = we manage transactions
                # ourselves.
                isolation_level=None,
            )
            self._conn.row_factory = sqlite3.Row
            apply_wal_with_fallback(self._conn, db_label="state.db")
            self._conn.execute("PRAGMA foreign_keys=ON")

            self._init_schema()
        except Exception as exc:
            # Capture the cause so /resume and friends can surface WHY the
            # session DB is unavailable instead of a bare "Session database
            # not available."  Callers that catch this exception keep their
            # existing ``self._session_db = None`` degradation path.
            #
            # Note: we deliberately do NOT clear _last_init_error on the
            # success path (no else branch).  In multi-threaded callers
            # (gateway, web_server per-request SessionDB()), a concurrent
            # successful open racing past this failure would erase the
            # cause that another thread's /resume is about to format.
            # Tests that need to reset the state can call
            # ``vermes_state._set_last_init_error(None)`` explicitly.
            _set_last_init_error(f"{type(exc).__name__}: {exc}")
            raise

    # ── Core write helper ──

    def _execute_write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Execute a write transaction with BEGIN IMMEDIATE and jitter retry.

        *fn* receives the connection and should perform INSERT/UPDATE/DELETE
        statements.  The caller must NOT call ``commit()`` — that's handled
        here after *fn* returns.

        BEGIN IMMEDIATE acquires the WAL write lock at transaction start
        (not at commit time), so lock contention surfaces immediately.
        On ``database is locked``, we release the Python lock, sleep a
        random 20-150ms, and retry — breaking the convoy pattern that
        SQLite's built-in deterministic backoff creates.

        Returns whatever *fn* returns.
        """
        last_err: Optional[Exception] = None
        for attempt in range(self._WRITE_MAX_RETRIES):
            try:
                with self._lock:
                    self._conn.execute("BEGIN IMMEDIATE")
                    try:
                        result = fn(self._conn)
                        self._conn.commit()
                    except BaseException:
                        try:
                            self._conn.rollback()
                        except Exception:
                            pass
                        raise
                # Success — periodic best-effort checkpoint.
                self._write_count += 1
                if self._write_count % self._CHECKPOINT_EVERY_N_WRITES == 0:
                    self._try_wal_checkpoint()
                return result
            except sqlite3.OperationalError as exc:
                err_msg = str(exc).lower()
                if "locked" in err_msg or "busy" in err_msg:
                    last_err = exc
                    if attempt < self._WRITE_MAX_RETRIES - 1:
                        jitter = random.uniform(
                            self._WRITE_RETRY_MIN_S,
                            self._WRITE_RETRY_MAX_S,
                        )
                        time.sleep(jitter)
                        continue
                # Non-lock error or retries exhausted — propagate.
                raise
        # Retries exhausted (shouldn't normally reach here).
        raise last_err or sqlite3.OperationalError(
            "database is locked after max retries"
        )

    def _try_wal_checkpoint(self) -> None:
        """Best-effort PASSIVE WAL checkpoint.  Never blocks, never raises.

        Flushes committed WAL frames back into the main DB file for any
        frames that no other connection currently needs.  Keeps the WAL
        from growing unbounded when many processes hold persistent
        connections.
        """
        try:
            with self._lock:
                result = self._conn.execute(
                    "PRAGMA wal_checkpoint(PASSIVE)"
                ).fetchone()
                if result and result[1] > 0:
                    logger.debug(
                        "WAL checkpoint: %d/%d pages checkpointed",
                        result[2], result[1],
                    )
        except Exception:
            pass  # Best effort — never fatal.

    def close(self):
        """Close the database connection.

        Attempts a PASSIVE WAL checkpoint first so that exiting processes
        help keep the WAL file from growing unbounded.
        """
        with self._lock:
            if self._conn:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except Exception:
                    pass
                self._conn.close()
                self._conn = None

    @staticmethod
    def _parse_schema_columns(schema_sql: str) -> Dict[str, Dict[str, str]]:
        """Extract expected columns per table from SCHEMA_SQL.

        Uses an in-memory SQLite database to parse the SQL — SQLite itself
        handles all syntax (DEFAULT expressions with commas, inline
        REFERENCES, CHECK constraints, etc.) so there are zero regex
        edge cases.  The in-memory DB is opened, the schema DDL is
        executed, and PRAGMA table_info extracts the column metadata.

        Adding a column to SCHEMA_SQL is all that's needed; the
        reconciliation loop picks it up automatically.
        """
        ref = sqlite3.connect(":memory:")
        try:
            ref.executescript(schema_sql)
            table_columns: Dict[str, Dict[str, str]] = {}
            for (tbl,) in ref.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall():
                cols: Dict[str, str] = {}
                for row in ref.execute(
                    f'PRAGMA table_info("{tbl}")'
                ).fetchall():
                    # row: (cid, name, type, notnull, dflt_value, pk)
                    col_name = row[1]
                    col_type = row[2] or ""
                    notnull = row[3]
                    default = row[4]
                    pk = row[5]
                    # Reconstruct the type expression for ALTER TABLE ADD COLUMN
                    parts = [col_type] if col_type else []
                    if notnull and not pk:
                        parts.append("NOT NULL")
                    if default is not None:
                        parts.append(f"DEFAULT {default}")
                    cols[col_name] = " ".join(parts)
                table_columns[tbl] = cols
            return table_columns
        finally:
            ref.close()

    # §3.5 channel/relay columns. EXEMPT from the blanket schema reconcile
    # (see _reconcile_columns): they are created lazily only when a channel or
    # desktop-relay session is actually written, so opening a legacy DB never
    # mutates it eagerly (rollback-safety invariant).
    _RECONCILE_EXEMPT_COLUMNS = frozenset({
        "chat_id", "chat_type", "thread_id", "session_key", "display_name",
        "origin_json", "relay_text", "relay_source", "desktop_token",
        "relay_expire_at",
    })
    # (column name, SQL type) pairs for the lazy ALTER in
    # _ensure_session_origin_columns.
    _SESSION_ORIGIN_COLUMNS = (
        ("chat_id", "TEXT"), ("chat_type", "TEXT"), ("thread_id", "TEXT"),
        ("session_key", "TEXT"), ("display_name", "TEXT"), ("origin_json", "TEXT"),
        ("relay_text", "TEXT"), ("relay_source", "TEXT"),
        ("desktop_token", "TEXT"), ("relay_expire_at", "REAL"),
        ("relay_delivery_id", "TEXT"),
    )

    def _ensure_session_origin_columns(self, conn) -> None:
        """Lazily ALTER the §3.5 channel/relay columns into the sessions table.

        Called only from the write paths that actually use these columns
        (channel-session creation, origin backfill, desktop relay), so a legacy
        DB is never mutated merely by being opened. Idempotent: columns already
        present are skipped. Safe to call on every relevant write.
        """
        try:
            cur = conn.execute('PRAGMA table_info("sessions")')
            live = {r[1] for r in cur.fetchall()}
        except sqlite3.OperationalError:
            return
        for name, ctype in self._SESSION_ORIGIN_COLUMNS:
            if name in live:
                continue
            safe = name.replace('"', '""')
            try:
                conn.execute(f'ALTER TABLE "sessions" ADD COLUMN "{safe}" {ctype}')
            except sqlite3.OperationalError:
                # duplicate column (race) or other — non-fatal
                pass

    def _reconcile_columns(self, cursor: sqlite3.Cursor) -> None:
        """Ensure live tables have every column declared in SCHEMA_SQL.

        Follows the Beets/sqlite-utils pattern: the CREATE TABLE definition
        in SCHEMA_SQL is the single source of truth for the desired schema.
        On every startup this method diffs the live columns (via PRAGMA
        table_info) against the declared columns, and ADDs any that are
        missing.

        This makes column additions a declarative operation — just add
        the column to SCHEMA_SQL and it appears on the next startup.
        Version-gated migration blocks are no longer needed for ADD COLUMN.
        """
        expected = self._parse_schema_columns(SCHEMA_SQL)
        for table_name, declared_cols in expected.items():
            # Get current columns from the live table
            try:
                rows = cursor.execute(
                    f'PRAGMA table_info("{table_name}")'
                ).fetchall()
            except sqlite3.OperationalError:
                continue  # Table doesn't exist yet (shouldn't happen after executescript)
            live_cols = set()
            for row in rows:
                # PRAGMA table_info returns (cid, name, type, notnull, dflt_value, pk)
                name = row[1] if isinstance(row, (tuple, list)) else row["name"]
                live_cols.add(name)

            for col_name, col_type in declared_cols.items():
                if col_name not in live_cols:
                    # §3.5 channel/relay columns are intentionally exempt from
                    # eager reconcile: adding them to every legacy DB on open
                    # would violate rollback-safety (test_topic_mode_schema_*
                    # — upgrading must not mutate an old bot's state.db until
                    # the feature is actually used). They are created lazily by
                    # _ensure_session_origin_columns() on the write paths that
                    # need them.
                    if table_name == "sessions" and col_name in self._RECONCILE_EXEMPT_COLUMNS:
                        continue
                    safe_name = col_name.replace('"', '""')
                    try:
                        cursor.execute(
                            f'ALTER TABLE "{table_name}" ADD COLUMN "{safe_name}" {col_type}'
                        )
                    except sqlite3.OperationalError as exc:
                        # Expected: "duplicate column name" from a race or
                        # re-run.  Unexpected: "Cannot add a NOT NULL column
                        # with default value NULL" from a schema mistake.
                        # Log at DEBUG so it's visible in agent.log.
                        logger.debug(
                            "reconcile %s.%s: %s", table_name, col_name, exc,
                        )

    def _init_schema(self):
        """Create tables and FTS if they don't exist, reconcile columns.

        Schema management follows the declarative reconciliation pattern
        (Beets, sqlite-utils): SCHEMA_SQL is the single source of truth.
        On existing databases, _reconcile_columns() diffs live columns
        against SCHEMA_SQL and ADDs any missing ones.  This eliminates
        the version-gated migration chain for column additions, making
        it impossible for reordered or inserted migrations to skip columns.

        The schema_version table is retained for future data migrations
        (transforming existing rows) which cannot be handled declaratively.
        """
        cursor = self._conn.cursor()

        cursor.executescript(SCHEMA_SQL)

        # ── Declarative column reconciliation ──────────────────────────
        # Diff live tables against SCHEMA_SQL and ADD any missing columns.
        # This is idempotent and self-healing: even if a version-gated
        # migration was skipped (e.g. due to version renumbering), the
        # column gets created here.
        self._reconcile_columns(cursor)

        # Indexes that reference reconciler-added columns must be created
        # AFTER _reconcile_columns runs — declaring them in SCHEMA_SQL
        # makes the initial executescript fail on legacy DBs (the index's
        # WHERE clause references a column that doesn't exist yet).
        try:
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_platform_msg_id "
                "ON messages(session_id, platform_message_id) "
                "WHERE platform_message_id IS NOT NULL"
            )
        except sqlite3.OperationalError as exc:
            logger.debug("idx_messages_platform_msg_id create skipped: %s", exc)

        # J1 项目地图：board_id 由 _reconcile_columns 补进历史库，因此这个索引
        # 必须建在这里（reconcile 之后），写进 SCHEMA_SQL 会让历史库的首轮
        # executescript 因列不存在而失败。用部分索引：历史行 board_id 全为
        # NULL，且永远不会被按 board 查询，无需进索引。
        try:
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_board_id "
                "ON sessions(board_id, started_at DESC) "
                "WHERE board_id IS NOT NULL"
            )
        except sqlite3.OperationalError as exc:
            logger.debug("idx_sessions_board_id create skipped: %s", exc)

        # Cron monitor-mode notepad 索引（④）。cron_notepad 表本身在 SCHEMA_SQL
        # 声明（CREATE TABLE IF NOT EXISTS），但索引按本项目规矩统一建在
        # _reconcile_columns() 之后，避免历史库首轮 executescript 时序问题。
        try:
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_cron_notepad_job "
                "ON cron_notepad(job_id)"
            )
        except sqlite3.OperationalError as exc:
            logger.debug("idx_cron_notepad_job create skipped: %s", exc)

        # A2A agent registry 索引（①）。a2a_agents 表在 SCHEMA_SQL 声明，
        # 索引同样按项目规矩统一建在 _reconcile_columns() 之后。
        try:
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_a2a_agents_name "
                "ON a2a_agents(name)"
            )
        except sqlite3.OperationalError as exc:
            logger.debug("idx_a2a_agents_name create skipped: %s", exc)

        # Bot Mode 索引（③ Phase 1）。4 张表在 SCHEMA_SQL 声明，索引按项目
        # 规矩统一建在 _reconcile_columns() 之后，避免历史库首轮 executescript
        # 时序问题（与 idx_a2a_agents_name 同区）。
        try:
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_bot_room_msg_room "
                "ON bot_room_messages(room_id, created_at)"
            )
        except sqlite3.OperationalError as exc:
            logger.debug("idx_bot_room_msg_room create skipped: %s", exc)
        try:
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_bot_rooms_channel "
                "ON bot_rooms(channel, source_group_id)"
            )
        except sqlite3.OperationalError as exc:
            logger.debug("idx_bot_rooms_channel create skipped: %s", exc)

        # ── Schema version bookkeeping ─────────────────────────────────
        # Bump to current so future data migrations (if any) can gate on
        # version.  No version-gated column additions remain.
        cursor.execute("SELECT version FROM schema_version LIMIT 1")
        row = cursor.fetchone()
        if row is None:
            cursor.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (SCHEMA_VERSION,),
            )
        else:
            current_version = row["version"] if isinstance(row, sqlite3.Row) else row[0]
            # Data migrations that can't be expressed declaratively (row
            # backfills, index changes tied to a specific version step) stay
            # in a version-gated chain. Column additions are handled by
            # _reconcile_columns() above and no longer need entries here.
            if current_version < 10:
                # v10: trigram FTS5 table for CJK/substring search. The
                # virtual table + triggers are created unconditionally via
                # FTS_TRIGRAM_SQL below, but existing rows need a one-time
                # backfill into the FTS index.
                try:
                    cursor.execute("SELECT * FROM messages_fts_trigram LIMIT 0")
                    _fts_trigram_exists = True
                except sqlite3.OperationalError:
                    _fts_trigram_exists = False
                if not _fts_trigram_exists:
                    cursor.executescript(FTS_TRIGRAM_SQL)
                    cursor.execute(
                        "INSERT INTO messages_fts_trigram(rowid, content) "
                        "SELECT id, content FROM messages WHERE content IS NOT NULL"
                    )
            if current_version < 11:
                # v11: re-index FTS5 tables to cover tool_name + tool_calls and
                # switch from external-content to inline mode. Existing DBs have
                # old-schema FTS tables and triggers that IF NOT EXISTS won't
                # overwrite, so we drop them explicitly and let the post-migration
                # existence checks (below) recreate them from FTS_SQL /
                # FTS_TRIGRAM_SQL, then backfill every message row. Fixes #16751.
                for _trig in (
                    "messages_fts_insert",
                    "messages_fts_delete",
                    "messages_fts_update",
                    "messages_fts_trigram_insert",
                    "messages_fts_trigram_delete",
                    "messages_fts_trigram_update",
                ):
                    try:
                        cursor.execute(f"DROP TRIGGER IF EXISTS {_trig}")
                    except sqlite3.OperationalError:
                        pass
                for _tbl in ("messages_fts", "messages_fts_trigram"):
                    try:
                        cursor.execute(f"DROP TABLE IF EXISTS {_tbl}")
                    except sqlite3.OperationalError:
                        pass
                # Recreate virtual tables + triggers with the new inline-mode
                # schema that indexes content || tool_name || tool_calls.
                cursor.executescript(FTS_SQL)
                cursor.executescript(FTS_TRIGRAM_SQL)
                # Backfill both indexes from every existing messages row.
                cursor.execute(
                    "INSERT INTO messages_fts(rowid, content) "
                    "SELECT id, "
                    "COALESCE(content, '') || ' ' || "
                    "COALESCE(tool_name, '') || ' ' || "
                    "COALESCE(tool_calls, '') "
                    "FROM messages"
                )
                cursor.execute(
                    "INSERT INTO messages_fts_trigram(rowid, content) "
                    "SELECT id, "
                    "COALESCE(content, '') || ' ' || "
                    "COALESCE(tool_name, '') || ' ' || "
                    "COALESCE(tool_calls, '') "
                    "FROM messages"
                )
            if current_version < SCHEMA_VERSION:
                cursor.execute(
                    "UPDATE schema_version SET version = ?",
                    (SCHEMA_VERSION,),
                )

        # Unique title index — always ensure it exists
        try:
            cursor.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_title_unique "
                "ON sessions(title) WHERE title IS NOT NULL"
            )
        except sqlite3.OperationalError:
            pass  # Index already exists

        # FTS5 setup (separate because CREATE VIRTUAL TABLE can't be in executescript with IF NOT EXISTS reliably)
        probed_corrupt: List[str] = []
        try:
            cursor.execute("SELECT * FROM messages_fts LIMIT 0")
            self._fts_enabled = True
        except sqlite3.DatabaseError as exc:
            verdict = _fts_probe_verdict(exc)
            if verdict == "corrupt":
                # 表打不开 ≠ 没建过。这里绝不能 raise：_heal_corrupt_fts 在下面
                # 才执行，抛出去等于自愈永不执行。
                logger.warning(
                    "messages_fts 开库探测失败（%s），交由自愈重建索引", exc
                )
                probed_corrupt.append("messages_fts")
                self._fts_enabled = True
            elif verdict == "missing":
                try:
                    _create_fts_table(cursor, "messages_fts", FTS_SQL)
                    self._fts_enabled = True
                except sqlite3.DatabaseError as fts_exc:
                    err = str(fts_exc).lower()
                    if "fts5" not in err and "no such module" not in err:
                        raise
                    self._fts_enabled = False
                    logger.warning(
                        "SQLite FTS5 unavailable for %s; full-text session search "
                        "disabled. This usually means Vermes is running on an "
                        "unsupported install (e.g. a pip-installed or pip-managed "
                        "Python whose bundled SQLite lacks FTS5) rather than a "
                        "mainline install. Some features may be missing or behave "
                        "differently. Install the supported way: "
                        "https://donghzs.github.io/vermes (underlying error: %s)",
                        self.db_path,
                        fts_exc,
                    )
            else:
                raise

        # Trigram FTS5 for CJK/substring search
        # Only create if base FTS5 is available; some SQLite builds have FTS5
        # but lack the optional trigram tokenizer — degrade gracefully.
        if self._fts_enabled:
            try:
                cursor.execute("SELECT * FROM messages_fts_trigram LIMIT 0")
            except sqlite3.DatabaseError as exc:
                verdict = _fts_probe_verdict(exc)
                if verdict == "corrupt":
                    logger.warning(
                        "messages_fts_trigram 开库探测失败（%s），交由自愈重建索引", exc
                    )
                    probed_corrupt.append("messages_fts_trigram")
                elif verdict == "missing":
                    try:
                        _create_fts_table(cursor, "messages_fts_trigram", FTS_TRIGRAM_SQL)
                    except sqlite3.DatabaseError as fts_exc:
                        err = str(fts_exc).lower()
                        # trigram tokenizer missing → base FTS5 still works, just no CJK
                        if "no such tokenizer" in err:
                            logger.info(
                                "Trigram tokenizer unavailable for %s; "
                                "CJK substring search falls back to LIKE.",
                                self.db_path,
                            )
                        elif "fts5" in err or "no such module" in err:
                            # Same FTS5-unavailable cause already warned about above
                            pass
                        else:
                            raise
                else:
                    raise

        # FTS 索引自愈（见 _heal_corrupt_fts 说明）
        if self._fts_enabled:
            self._heal_corrupt_fts(cursor, probed_corrupt=probed_corrupt)

        self._conn.commit()

    def _heal_corrupt_fts(self, cursor, probed_corrupt=()) -> None:
        """检测并修复被中途打断的 FTS 重建留下的坏索引。

        2026-11-19 事故：v11 迁移用 ``executescript`` 重建索引，而
        executescript 每条语句独立提交、**不可回滚**。进程若在回填中途被杀，
        就会留下 ``malformed inverted index for FTS5 table
        main.messages_fts_trigram`` 这种半成品索引：写入照常成功，查询静默
        少行（CJK 检索直接废掉），没有任何报错。

        2026-11-20 审计补充三条（均在本函数内落修）：

        ① **探测不能挡住修复**。开库时 ``SELECT ... LIMIT 0`` 对「shadow 表
           缺失 / 文件格式坏」的库会抛异常，若在那里 re-raise，本函数永远
           执行不到——与 memory_fabric 那次「探测先于修复」的自我锁死同构。
           现由调用方把异常分类后传入 ``probed_corrupt``。
        ② **integrity_check 自己也可能炸**（同一类损坏），不能只认它的报文。
        ③ **重建三步非原子**：DROP → executescript（隐式提交）→ 回填，中途
           被杀会留下「结构完好但空」的索引，而空索引 integrity_check 报 ok，
           下次开库判定健康、永不重建，CJK 静默失效比原事故更隐蔽。现用
           ``state_meta`` 标记：DROP 前写、回填校验通过后清；开库时标记仍在
           即无条件重建。

        只针对 FTS 索引损坏，其它 corruption 一律不碰——盲修会把数据修没。
        """
        fts_tables = (
            ("messages_fts", FTS_SQL),
            ("messages_fts_trigram", FTS_TRIGRAM_SQL),
        )
        damaged: Dict[str, str] = {}

        # ① 上次重建被中途打断（进程被杀）：标记仍在 → 无条件重建。
        for table in _fts_pending_tables(cursor):
            if any(table == t for t, _ in fts_tables):
                damaged.setdefault(table, "上次重建未完成（state_meta 残留标记）")

        # ② 开库探测阶段已确诊的（表打不开）
        for table in probed_corrupt:
            damaged.setdefault(table, "开库探测失败")

        # ③ 逐表探测：最直接的「表打不开」判据，不依赖报文带不带表名。
        #    （形态 vtable constructor failed / invalid fts5 file format）
        for table, _ddl in fts_tables:
            if table in damaged:
                continue
            try:
                cursor.execute(f"SELECT rowid FROM {table} LIMIT 1")
            except sqlite3.DatabaseError as exc:
                verdict = _fts_probe_verdict(exc)
                if verdict == "corrupt":
                    damaged[table] = str(exc)
                elif verdict == "missing":
                    damaged[table] = "表不存在"
                # fatal（磁盘 IO 等）不属于 FTS 能修的范围，不碰

        # ④ 空索引检测：结构完好、integrity_check 报 ok，但里面一行都没有，
        #    而 messages 有数据——这就是「建了表却没回填」的现场（上一轮被杀、
        #    shadow 残留清理后重建等）。空索引不会报任何错，只会静默漏召回。
        has_src = False
        try:
            has_src = cursor.execute("SELECT 1 FROM messages LIMIT 1").fetchone() is not None
        except sqlite3.DatabaseError:
            logger.debug("messages 可读性检查失败", exc_info=True)
        if has_src:
            for table, _ddl in fts_tables:
                if table in damaged:
                    continue
                try:
                    has_any = cursor.execute(
                        f"SELECT 1 FROM {table} LIMIT 1"
                    ).fetchone() is not None
                except sqlite3.DatabaseError as exc:
                    if _fts_probe_verdict(exc) == "corrupt":
                        damaged[table] = str(exc)
                    continue
                if not has_any:
                    damaged[table] = "索引为空但 messages 有数据（未回填）"

        # ⑤ integrity_check 报文族：抓「表能打开但倒排索引坏」。
        #    实测两种形态：
        #      · malformed inverted index for FTS5 table main.messages_fts_trigram
        #      · fts5: corruption found reading blob 10 from table "messages_fts_trigram"
        #    全检昂贵（539ms / 135MB 库），按 TTL 摊销；TTL 内只靠上面 0.1ms
        #    的逐表探测 + 空索引检测兜底（见 _FTS_FULL_CHECK_TTL_S 说明）。
        if len(damaged) < len(fts_tables) and _fts_full_check_due(cursor):
            logger.debug("FTS 全量完整性检查开始（距上次超过 %ss）", _FTS_FULL_CHECK_TTL_S)
            try:
                rows = cursor.execute("PRAGMA integrity_check").fetchall()
            except sqlite3.DatabaseError as exc:
                # integrity_check 自己炸 = 某张 FTS 表 xConnect 失败。
                # 报文常带表名；不带时已被上面的逐表探测覆盖。
                text = str(exc)
                for table, _ddl in fts_tables:
                    if re.search(rf"(?<![\w]){re.escape(table)}(?![\w])", text, re.IGNORECASE):
                        damaged.setdefault(table, text)
                logger.debug("integrity_check 抛错：%s", exc, exc_info=True)
            else:
                for row in rows:
                    text = row[0] if row else ""
                    if not isinstance(text, str):
                        continue
                    lowered = text.lower()
                    if "fts5" not in lowered and "malformed inverted index" not in lowered:
                        continue
                    # 必须整词匹配：messages_fts 是 messages_fts_trigram 的前缀，
                    # 用子串匹配会把 trigram 的损坏误判成两张表都坏了，白重建一遍
                    # messages_fts（实测踩到过）。`(?![\w])` 挡住前缀误命中。
                    for table, _ddl in fts_tables:
                        pattern = re.compile(
                            rf"(?<![\w]){re.escape(table)}(?![\w])", re.IGNORECASE
                        )
                        if pattern.search(text):
                            damaged.setdefault(table, text)
                # 全检成功跑完才记时间戳；抛错说明表 xConnect 失败，
                # 下次开库仍需全检（不写时间戳即不节流）。
                _fts_mark_full_check(cursor)

        if not damaged:
            return

        for table, ddl in fts_tables:
            detail = damaged.get(table)
            if detail is None:
                continue
            logger.warning(
                "检测到 %s 索引损坏（%s），正在从 messages 重建…", table, detail
            )
            pending = _fts_pending_tables(cursor)
            pending.add(table)
            # autocommit 模式下立即落盘：必须早于 DROP，否则被杀就无迹可寻
            _fts_set_pending(cursor, pending)
            try:
                _force_drop_fts_table(cursor, table)
                cursor.executescript(ddl)
                cursor.execute(
                    f"INSERT INTO {table}(rowid, content) SELECT id, "
                    "COALESCE(content, '') || ' ' || COALESCE(tool_name, '') || ' ' || "
                    "COALESCE(tool_calls, '') FROM messages"
                )
                expected = cursor.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                rebuilt = cursor.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                if rebuilt != expected:
                    raise sqlite3.IntegrityError(
                        f"回填行数 {rebuilt} != messages {expected}，索引不完整"
                    )
                pending.discard(table)
                _fts_set_pending(cursor, pending)
                logger.warning(
                    "%s 索引重建完成（%d 行），全文/CJK 检索恢复", table, rebuilt
                )
            except sqlite3.Error:
                # 标记刻意保留：下次开库据此重试，避免「空索引自称健康 →
                # 永不重建 → CJK 静默失效」
                logger.error(
                    "重建 %s 失败，已保留待修复标记（下次开库重试）", table, exc_info=True
                )

    # =========================================================================
    # Session lifecycle
    # =========================================================================

    def _insert_session_row(
        self,
        session_id: str,
        source: str,
        model: str = None,
        model_config: Dict[str, Any] = None,
        system_prompt: str = None,
        user_id: str = None,
        parent_session_id: str = None,
        chat_id: str = None,
        chat_type: str = None,
        thread_id: str = None,
        display_name: str = None,
        session_key: str = None,
        origin_json: str = None,
        board_id: str = None,
    ) -> None:
        """Shared INSERT OR IGNORE for session rows.

        chat_id/chat_type/thread_id/display_name/session_key/origin_json 为
        自研最小移植（对齐上游 #58899 origin_json 格式）：gateway 创建渠道会话
        时补传，使 state.db 成为渠道还原的权威真相源（desktop relay 兜底 +
        解决 SessionStore 90 天 prune 边界）。origin_json 必须是
        ``json.dumps(SessionSource.to_dict())``，勿手拼。
        """
        def _do(conn):
            self._ensure_session_origin_columns(conn)
            conn.execute(
                """INSERT OR IGNORE INTO sessions (id, source, user_id, model, model_config,
                   system_prompt, parent_session_id, started_at,
                   chat_id, chat_type, thread_id, display_name, session_key, origin_json,
                   board_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    source,
                    user_id,
                    model,
                    json.dumps(model_config) if model_config else None,
                    system_prompt,
                    parent_session_id,
                    time.time(),
                    chat_id,
                    chat_type,
                    thread_id,
                    display_name,
                    session_key,
                    origin_json,
                    board_id,
                ),
            )
        self._execute_write(_do)

    def backfill_session_origin(
        self,
        session_id: str,
        session_key: str = None,
        chat_id: str = None,
        chat_type: str = None,
        thread_id: str = None,
        display_name: str = None,
        origin_json: str = None,
    ) -> None:
        """存量回填渠道还原元数据（幂等，COALESCE 只补 NULL，不覆盖既有值）。"""
        def _do(conn):
            self._ensure_session_origin_columns(conn)
            conn.execute(
                """UPDATE sessions SET
                   session_key  = COALESCE(session_key, ?),
                   chat_id      = COALESCE(chat_id, ?),
                   chat_type    = COALESCE(chat_type, ?),
                   thread_id    = COALESCE(thread_id, ?),
                   display_name = COALESCE(display_name, ?),
                   origin_json  = COALESCE(origin_json, ?)
                   WHERE id = ?""",
                (session_key, chat_id, chat_type, thread_id,
                 display_name, origin_json, session_id),
            )
        self._execute_write(_do)

    def create_session(self, session_id: str, source: str, **kwargs) -> str:
        """Create a new session record. Returns the session_id."""
        self._insert_session_row(session_id, source, **kwargs)
        return session_id
    def end_session(self, session_id: str, end_reason: str) -> None:
        """Mark a session as ended.

        No-ops when the session is already ended. The first end_reason wins:
        compression-split sessions must keep their ``end_reason = 'compression'``
        record even if a later stale ``end_session()`` call (e.g. from a
        desynced CLI session_id after ``/resume`` or ``/branch``) targets them
        with a different reason. Use ``reopen_session()`` first if you
        intentionally need to re-end a closed session with a new reason.
        """
        def _do(conn):
            conn.execute(
                "UPDATE sessions SET ended_at = ?, end_reason = ? "
                "WHERE id = ? AND ended_at IS NULL",
                (time.time(), end_reason, session_id),
            )
        self._execute_write(_do)

    def reopen_session(self, session_id: str) -> None:
        """Clear ended_at/end_reason so a session can be resumed."""
        def _do(conn):
            conn.execute(
                "UPDATE sessions SET ended_at = NULL, end_reason = NULL WHERE id = ?",
                (session_id,),
            )
        self._execute_write(_do)

    # ──────────────────────────────────────────────────────────────────────
    # Compression locks
    # ──────────────────────────────────────────────────────────────────────
    # Atomic per-session locks that prevent two compression paths from
    # racing on the same session_id and producing orphan child sessions.
    #
    # The race: ``conversation_compression.py`` rotates ``agent.session_id``
    # as a side effect of a successful compression (end old session, create
    # new). That mutation is local to the AIAgent instance — but ``state.db``
    # is shared across all instances. Two AIAgents that share the same
    # ``session_id`` at the moment they both decide to compress (most
    # commonly the parent turn's agent + a background-review fork started
    # right after the turn ended) each end the parent and create their own
    # NEW session, parented to the same old id. The gateway SessionEntry
    # only catches one rotation; the other child silently accumulates
    # writes — Damien's "parent → two orphan children" repro shape.
    #
    # The lock is keyed by ``session_id`` and is held for the duration of
    # the compress() call plus the rotation. ``holder`` identifies the
    # current owner (pid:tid:nonce) for diagnostics; the lock is recovered
    # via ``expires_at`` if the holder process crashed without releasing.
    def try_acquire_compression_lock(
        self,
        session_id: str,
        holder: str,
        ttl_seconds: float = 300.0,
    ) -> bool:
        """Try to atomically acquire the compression lock for ``session_id``.

        Returns ``True`` on success (caller now owns the lock and must
        release via :meth:`release_compression_lock`).  Returns ``False``
        if another holder already owns a non-expired lock — the caller
        MUST NOT proceed with compression in that case (its rotation would
        race against the holder's, splitting the session lineage).

        Expired locks (``expires_at < now``) are reclaimed transparently:
        the stale row is deleted and the new holder acquires it. This
        prevents a crashed compressor from permanently blocking the
        session.

        Implementation: single-transaction DELETE-expired + INSERT-or-IGNORE,
        followed by a SELECT to confirm we got the row. SQLite serialises
        writes, so the whole sequence is atomic against other writers.
        """
        if not session_id:
            return False
        now = time.time()
        expires_at = now + ttl_seconds

        def _do(conn):
            # First: reclaim any expired lock for this session_id.
            conn.execute(
                "DELETE FROM compression_locks "
                "WHERE session_id = ? AND expires_at < ?",
                (session_id, now),
            )
            # Then: try to insert. INSERT OR IGNORE returns no rowcount
            # difference — verify ownership via SELECT.
            conn.execute(
                "INSERT OR IGNORE INTO compression_locks "
                "(session_id, holder, acquired_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (session_id, holder, now, expires_at),
            )
            row = conn.execute(
                "SELECT holder FROM compression_locks WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return row is not None and (
                row["holder"] if isinstance(row, sqlite3.Row) else row[0]
            ) == holder

        try:
            return bool(self._execute_write(_do))
        except sqlite3.Error as exc:
            logger.warning(
                "try_acquire_compression_lock(%s) failed: %s",
                session_id, exc,
            )
            # Fail open: returning False makes the caller skip compression,
            # which is the safe behaviour when the lock subsystem is broken.
            return False

    def release_compression_lock(self, session_id: str, holder: str) -> None:
        """Release the compression lock for ``session_id`` iff we own it.

        Idempotent: no-op when the lock has already expired and been
        reclaimed by a different holder, or when no lock exists. The
        ``holder`` check prevents a late-returning compressor from
        clobbering a fresh lock held by someone else.
        """
        if not session_id:
            return

        def _do(conn):
            conn.execute(
                "DELETE FROM compression_locks "
                "WHERE session_id = ? AND holder = ?",
                (session_id, holder),
            )

        try:
            self._execute_write(_do)
        except sqlite3.Error as exc:
            logger.warning(
                "release_compression_lock(%s) failed: %s",
                session_id, exc,
            )

    def get_compression_lock_holder(self, session_id: str) -> Optional[str]:
        """Return the current (non-expired) holder for ``session_id``, or None.

        Diagnostic helper — not used by the locking protocol itself.
        """
        if not session_id:
            return None
        now = time.time()
        row = self._conn.execute(
            "SELECT holder FROM compression_locks "
            "WHERE session_id = ? AND expires_at >= ?",
            (session_id, now),
        ).fetchone()
        if row is None:
            return None
        return row["holder"] if isinstance(row, sqlite3.Row) else row[0]


    def update_system_prompt(self, session_id: str, system_prompt: str) -> None:
        """Store the full assembled system prompt snapshot."""
        def _do(conn):
            conn.execute(
                "UPDATE sessions SET system_prompt = ? WHERE id = ?",
                (system_prompt, session_id),
            )
        self._execute_write(_do)

    def update_session_model(self, session_id: str, model: str) -> None:
        """Update the model for a session after a mid-session switch.

        Unlike ``update_token_counts`` which uses ``COALESCE(model, ?)``
        (only filling in NULL), this unconditionally sets the model column
        so that the dashboard reflects the user's latest /model choice.
        """
        def _do(conn):
            conn.execute(
                "UPDATE sessions SET model = ? WHERE id = ?",
                (model, session_id),
            )
        self._execute_write(_do)

    def update_session_interaction_mode(self, session_id: str, mode: str) -> bool:
        """Set per-session interaction mode (craft/plan/ask).

        Returns True if a row was updated, False if session not found.
        """
        if mode not in ("craft", "plan", "ask"):
            raise ValueError(f"invalid interaction_mode: {mode}")
        def _do(conn):
            cur = conn.execute(
                "UPDATE sessions SET interaction_mode = ? WHERE id = ?",
                (mode, session_id),
            )
            return cur.rowcount
        rc = self._execute_write(_do)
        return (rc or 0) > 0

    def get_session_interaction_mode(self, session_id: str) -> str:
        """Get per-session interaction mode, defaulting to 'craft'."""
        with self._lock:
            row = self._conn.execute(
                "SELECT interaction_mode FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        return row[0] if row and row[0] else "craft"

    def update_token_counts(
        self,
        session_id: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        model: str = None,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        reasoning_tokens: int = 0,
        estimated_cost_usd: Optional[float] = None,
        actual_cost_usd: Optional[float] = None,
        cost_status: Optional[str] = None,
        cost_source: Optional[str] = None,
        pricing_version: Optional[str] = None,
        billing_provider: Optional[str] = None,
        billing_base_url: Optional[str] = None,
        billing_mode: Optional[str] = None,
        api_call_count: int = 0,
        absolute: bool = False,
    ) -> None:
        """Update token counters and backfill model if not already set.

        When *absolute* is False (default), values are **incremented** — use
        this for per-API-call deltas (CLI path).

        When *absolute* is True, values are **set directly** — use this when
        the caller already holds cumulative totals (gateway path, where the
        cached agent accumulates across messages).
        """
        # Ensure the session row exists so the UPDATE doesn't silently affect
        # 0 rows.  Under concurrent load (cron + kanban + delegate_task) the
        # initial create_session() may have failed due to SQLite locking.
        # INSERT OR IGNORE is cheap and idempotent.
        self._insert_session_row(session_id, "unknown", model=model)
        if absolute:
            sql = """UPDATE sessions SET
                   input_tokens = ?,
                   output_tokens = ?,
                   cache_read_tokens = ?,
                   cache_write_tokens = ?,
                   reasoning_tokens = ?,
                   estimated_cost_usd = COALESCE(?, 0),
                   actual_cost_usd = CASE
                       WHEN ? IS NULL THEN actual_cost_usd
                       ELSE ?
                   END,
                   cost_status = COALESCE(?, cost_status),
                   cost_source = COALESCE(?, cost_source),
                   pricing_version = COALESCE(?, pricing_version),
                   billing_provider = COALESCE(billing_provider, ?),
                   billing_base_url = COALESCE(billing_base_url, ?),
                   billing_mode = COALESCE(billing_mode, ?),
                   model = COALESCE(model, ?),
                   api_call_count = ?
                   WHERE id = ?"""
        else:
            sql = """UPDATE sessions SET
                   input_tokens = input_tokens + ?,
                   output_tokens = output_tokens + ?,
                   cache_read_tokens = cache_read_tokens + ?,
                   cache_write_tokens = cache_write_tokens + ?,
                   reasoning_tokens = reasoning_tokens + ?,
                   estimated_cost_usd = COALESCE(estimated_cost_usd, 0) + COALESCE(?, 0),
                   actual_cost_usd = CASE
                       WHEN ? IS NULL THEN actual_cost_usd
                       ELSE COALESCE(actual_cost_usd, 0) + ?
                   END,
                   cost_status = COALESCE(?, cost_status),
                   cost_source = COALESCE(?, cost_source),
                   pricing_version = COALESCE(?, pricing_version),
                   billing_provider = COALESCE(billing_provider, ?),
                   billing_base_url = COALESCE(billing_base_url, ?),
                   billing_mode = COALESCE(billing_mode, ?),
                   model = COALESCE(model, ?),
                   api_call_count = COALESCE(api_call_count, 0) + ?
                   WHERE id = ?"""
        params = (
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            reasoning_tokens,
            estimated_cost_usd,
            actual_cost_usd,
            actual_cost_usd,
            cost_status,
            cost_source,
            pricing_version,
            billing_provider,
            billing_base_url,
            billing_mode,
            model,
            api_call_count,
            session_id,
        )
        def _do(conn):
            conn.execute(sql, params)
        self._execute_write(_do)

    def ensure_session(
        self,
        session_id: str,
        source: str = "unknown",
        model: str = None,
        **kwargs,
    ) -> str:
        """Ensure a session row exists (INSERT OR IGNORE). Accepts optional kwargs."""
        self._insert_session_row(session_id, source, model=model, **kwargs)
        return session_id

    def prune_empty_ghost_sessions(self, sessions_dir: "Optional[Path]" = None) -> int:
        """Remove empty TUI ghost sessions (no messages, no title, >24hr old)."""
        cutoff = time.time() - 86400  # Only sessions older than 24 hours

        def _do(conn):
            rows = conn.execute("""
                SELECT id FROM sessions
                WHERE source = 'tui'
                  AND title IS NULL
                  AND ended_at IS NOT NULL
                  AND started_at < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM messages WHERE messages.session_id = sessions.id
                  )
            """, (cutoff,)).fetchall()
            ids = [r[0] if isinstance(r, (tuple, list)) else r["id"] for r in rows]
            if ids:
                placeholders = ",".join("?" * len(ids))
                conn.execute(
                    f"DELETE FROM sessions WHERE id IN ({placeholders})", ids
                )
            return ids

        removed_ids = self._execute_write(_do) or []
        # Clean up any on-disk session files (belt-and-suspenders)
        if sessions_dir and removed_ids:
            for sid in removed_ids:
                self._remove_session_files(sessions_dir, sid)
        return len(removed_ids)

    def finalize_orphaned_compression_sessions(self) -> int:
        """Mark orphaned compression continuation sessions as ended.

        Targets child sessions that were never finalized: parent is ended
        with reason='compression', child has messages but no end_reason/ended_at
        and api_call_count=0.  Non-destructive: preserves all messages and sets
        end_reason='orphaned_compression'.  Fix for #20001.
        """
        cutoff = time.time() - 604800  # 7 days

        def _do(conn):
            now = time.time()
            result = conn.execute(
                """
                UPDATE sessions
                SET ended_at = ?,
                    end_reason = 'orphaned_compression'
                WHERE api_call_count = 0
                  AND end_reason IS NULL
                  AND ended_at IS NULL
                  AND started_at < ?
                  AND parent_session_id IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM sessions p
                      WHERE p.id = sessions.parent_session_id
                        AND p.end_reason = 'compression'
                        AND p.ended_at IS NOT NULL
                  )
                  AND EXISTS (
                      SELECT 1 FROM messages m
                      WHERE m.session_id = sessions.id
                  )
                """,
                (now, cutoff),
            )
            return result.rowcount

        return self._execute_write(_do) or 0

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Get a session by ID."""
        with self._lock:
            cursor = self._conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    # ── J1 项目地图：session ↔ board 双向链接 ───────────────────────────
    #
    # board（Kanban 项目板）是"项目"的单位；把 session 挂到 board 上，就能
    # 按项目聚合历史会话 —— 这是"项目地图"的地基层。
    #
    # 设计取舍（纯增量 / fail-open）：
    #   * sessions.board_id 可空。历史行一律 NULL，未绑定时所有既有查询
    #     行为与改动前逐字节一致。
    #   * 不做"按 cwd/git_remote 自动猜测归属"的隐式推断 —— 隐式绑定会在
    #     用户无感知时改写数据，且一旦猜错很难回溯。绑定一律显式发生
    #     （建会话时传 board_id，或事后 set_session_board）。
    #   *  board 被删时不做级联清理：board_id 只是个软引用，读侧拿不到
    #      board 就当"无归属"处理，不抛错。

    def set_session_board(self, session_id: str, board_id: Optional[str]) -> bool:
        """Bind a session to a Kanban board (or unbind with ``None``).

        Returns True when a row was actually updated.
        """
        def _do(conn):
            cur = conn.execute(
                "UPDATE sessions SET board_id = ? WHERE id = ?",
                (board_id, session_id),
            )
            return cur.rowcount > 0
        try:
            return bool(self._execute_write(_do))
        except sqlite3.OperationalError as exc:
            # Legacy DB where board_id hasn't been reconciled yet — non-fatal.
            logger.debug("set_session_board skipped: %s", exc)
            return False

    def get_session_board(self, session_id: str) -> Optional[str]:
        """Return the board slug a session belongs to, or None."""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT board_id FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
        except sqlite3.OperationalError as exc:
            logger.debug("get_session_board skipped: %s", exc)
            return None
        if not row:
            return None
        return row["board_id"] if isinstance(row, sqlite3.Row) else row[0]

    # ── Cron monitor-mode 小状态（④）─────────────────────────────
    # monitor 任务的 job 级持久小状态：hash 短路 + 跨轮笔记。
    # 与 ⑮ 文档记忆层划清边界（见 cron-monitor-mode-spec.md §7）：这里只存
    # job 级瞬时小状态（快/小/结构化），agent/项目级阶段结论走 project_handoff。

    def record_route_ledger(
        self,
        *,
        session_id: str,
        requested_model: str = "",
        strategy: str = "none",
        provider: str = "",
        model: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        estimated_cost=None,
        note: str = "",
    ) -> int:
        """B4：写入一行路由账本（粗算成本）。"""
        import time
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO route_ledger
                   (session_id, created_at, requested_model, strategy, provider, model,
                    prompt_tokens, completion_tokens, total_tokens, estimated_cost, note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    session_id,
                    time.time(),
                    requested_model or "",
                    strategy or "none",
                    provider or "",
                    model or "",
                    int(prompt_tokens or 0),
                    int(completion_tokens or 0),
                    int(total_tokens or 0),
                    float(estimated_cost) if estimated_cost is not None else None,
                    note or "",
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def list_route_ledger(self, session_id: str = None, limit: int = 50) -> list:
        """B8：查询路由账本（新→旧）。session_id 为空则全局最近 N 行。"""
        lim = max(1, min(int(limit or 50), 200))
        with self._lock:
            if session_id:
                rows = self._conn.execute(
                    "SELECT * FROM route_ledger WHERE session_id=? ORDER BY id DESC LIMIT ?",
                    (session_id, lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM route_ledger ORDER BY id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        out = []
        for r in rows or []:
            if hasattr(r, "keys"):
                out.append({k: r[k] for k in r.keys()})
            else:
                out.append(dict(r) if isinstance(r, dict) else r)
        return out

    # ── Harness 观测（第 0 步埋点）────────────────────────────────────

    def record_turn_observation(
        self,
        *,
        session_id: str = "",
        source: str = "",
        model: str = "",
        turn_number: int = 0,
        system_prompt_chars: int = 0,
        tool_count: int = 0,
        tool_schema_chars: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        api_calls: int = 0,
        tool_calls: int = 0,
        tool_error_field: int = 0,
        tool_nonzero_exit: int = 0,
        tool_empty_output: int = 0,
        tool_fail_streak_max: int = 0,
        api_latency_ms: float = 0,
    ) -> int:
        """写入一行 turn 级 harness 观测（第 0 步：只观测、零行为变更）。

        调用方必须把本函数当 best-effort：写观测失败绝不允许影响 turn 完成。
        """
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO turn_observations
                   (session_id, source, model, turn_number, ts,
                    system_prompt_chars, tool_count, tool_schema_chars,
                    prompt_tokens, completion_tokens, cache_read_tokens,
                    cache_write_tokens, api_calls, tool_calls,
                    tool_error_field, tool_nonzero_exit, tool_empty_output,
                    tool_fail_streak_max, api_latency_ms)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    session_id or "",
                    source or "",
                    model or "",
                    int(turn_number or 0),
                    now,
                    int(system_prompt_chars or 0),
                    int(tool_count or 0),
                    int(tool_schema_chars or 0),
                    int(prompt_tokens or 0),
                    int(completion_tokens or 0),
                    int(cache_read_tokens or 0),
                    int(cache_write_tokens or 0),
                    int(api_calls or 0),
                    int(tool_calls or 0),
                    int(tool_error_field or 0),
                    int(tool_nonzero_exit or 0),
                    int(tool_empty_output or 0),
                    int(tool_fail_streak_max or 0),
                    float(api_latency_ms or 0),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def list_turn_observations(
        self, session_id: str = None, limit: int = 200, since_ts: float = None
    ) -> list:
        """查询 turn 观测（新→旧）。session_id 为空则全局最近 N 行。"""
        lim = max(1, min(int(limit or 200), 5000))
        clauses, params = [], []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if since_ts:
            clauses.append("ts >= ?")
            params.append(float(since_ts))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(lim)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM turn_observations{where} ORDER BY id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        out = []
        for r in rows or []:
            if hasattr(r, "keys"):
                out.append({k: r[k] for k in r.keys()})
            else:
                out.append(dict(r) if isinstance(r, dict) else r)
        return out

    def get_cron_monitor_hash(self, job_id: str) -> Optional[str]:
        """Return the last stored monitor-target hash for a cron job, or None."""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT target_hash FROM cron_monitor_state WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
            if row is None:
                return None
            return row["target_hash"] if isinstance(row, sqlite3.Row) else row[0]
        except sqlite3.OperationalError as exc:
            # Legacy DB where cron_monitor_state hasn't been created yet.
            logger.debug("get_cron_monitor_hash skipped: %s", exc)
            return None

    def set_cron_monitor_hash(self, job_id: str, h: str) -> None:
        """Persist the monitor-target hash for a cron job (upsert)."""
        def _do(conn):
            conn.execute(
                "INSERT INTO cron_monitor_state (job_id, target_hash, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(job_id) DO UPDATE SET "
                "target_hash = excluded.target_hash, updated_at = excluded.updated_at",
                (job_id, h, time.time()),
            )
        self._execute_write(_do)

    def get_notepad(self, job_id: str, key: str) -> Optional[str]:
        """Read a job-level note value from cron_notepad."""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT note_value FROM cron_notepad WHERE job_id = ? AND note_key = ?",
                    (job_id, key),
                ).fetchone()
            if row is None:
                return None
            return row["note_value"] if isinstance(row, sqlite3.Row) else row[0]
        except sqlite3.OperationalError as exc:
            logger.debug("get_notepad skipped: %s", exc)
            return None

    def set_notepad(self, job_id: str, key: str, value: str) -> None:
        """Write a job-level note value into cron_notepad (upsert)."""
        def _do(conn):
            conn.execute(
                "INSERT INTO cron_notepad (job_id, note_key, note_value, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(job_id, note_key) DO UPDATE SET "
                "note_value = excluded.note_value, updated_at = excluded.updated_at",
                (job_id, key, value, time.time()),
            )
        self._execute_write(_do)

    # ── A2A agent registry（①）─────────────────────────────
    # 持久化 agent 标识（profile_id 主键）+ 心跳，供 @mention 路由到活 agent。
    # 与 ⑮ docmemory 划清边界：这里只存 agent 寻址/路由元数据，不存对话内容。

    def upsert_a2a_agent(self, handle: dict) -> None:
        """注册/更新一个 A2A agent（upsert by profile_id）。"""
        import json as _json
        def _do(conn):
            conn.execute(
                "INSERT INTO a2a_agents "
                "(profile_id, name, provider, model, transport, capabilities, "
                " registered_at, last_heartbeat, recipe) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(profile_id) DO UPDATE SET "
                "name = excluded.name, provider = excluded.provider, "
                "model = excluded.model, transport = excluded.transport, "
                "capabilities = excluded.capabilities, "
                "last_heartbeat = excluded.last_heartbeat, "
                "recipe = excluded.recipe",
                (
                    handle.get("profile_id", ""),
                    handle.get("name", ""),
                    handle.get("provider", ""),
                    handle.get("model", ""),
                    handle.get("transport", "local"),
                    _json.dumps(list(handle.get("capabilities", ())), ensure_ascii=False),
                    handle.get("registered_at", time.time()),
                    handle.get("last_heartbeat", time.time()),
                    handle.get("recipe"),
                ),
            )
        self._execute_write(_do)

    def remove_a2a_agent(self, profile_id: str) -> None:
        """下线一个 A2A agent。"""
        def _do(conn):
            conn.execute("DELETE FROM a2a_agents WHERE profile_id = ?", (profile_id,))
        self._execute_write(_do)

    def get_a2a_agent(self, profile_id: str) -> Optional[dict]:
        """按 profile_id 查一个 A2A agent，无则 None。"""
        import json as _json
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT profile_id, name, provider, model, transport, "
                    "capabilities, registered_at, last_heartbeat, recipe "
                    "FROM a2a_agents WHERE profile_id = ?", (profile_id,)
                ).fetchone()
        except sqlite3.OperationalError as exc:
            logger.debug("get_a2a_agent skipped: %s", exc)
            return None
        if row is None:
            return None
        caps = row["capabilities"] if isinstance(row, sqlite3.Row) else row[5]
        try:
            cap_list = _json.loads(caps or "[]")
        except Exception:
            cap_list = []
        return {
            "profile_id": row["profile_id"] if isinstance(row, sqlite3.Row) else row[0],
            "name": row["name"] if isinstance(row, sqlite3.Row) else row[1],
            "provider": row["provider"] if isinstance(row, sqlite3.Row) else row[2],
            "model": row["model"] if isinstance(row, sqlite3.Row) else row[3],
            "transport": row["transport"] if isinstance(row, sqlite3.Row) else row[4],
            "capabilities": cap_list,
            "registered_at": row["registered_at"] if isinstance(row, sqlite3.Row) else row[6],
            "last_heartbeat": row["last_heartbeat"] if isinstance(row, sqlite3.Row) else row[7],
            # ⑭ dispatch：recipe 列（历史行可能为 None，调用方需判空）
            "recipe": row["recipe"] if isinstance(row, sqlite3.Row) else (row[8] if len(row) > 8 else None),
        }

    def get_a2a_agent_by_name(self, name: str) -> Optional[dict]:
        """按 name 查一个 A2A agent（@name 路由用），无则 None。"""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT profile_id FROM a2a_agents WHERE name = ? ORDER BY last_heartbeat DESC LIMIT 1",
                    (name,),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            logger.debug("get_a2a_agent_by_name skipped: %s", exc)
            return None
        if row is None:
            return None
        pid = row["profile_id"] if isinstance(row, sqlite3.Row) else row[0]
        return self.get_a2a_agent(pid)

    def list_a2a_agents(self) -> List[dict]:
        """列出全部 A2A agent（按 last_heartbeat 降序）。"""
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT profile_id FROM a2a_agents ORDER BY last_heartbeat DESC"
                ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.debug("list_a2a_agents skipped: %s", exc)
            return []
        result = []
        for r in rows:
            pid = r["profile_id"] if isinstance(r, sqlite3.Row) else r[0]
            agent = self.get_a2a_agent(pid)
            if agent:
                result.append(agent)
        return result

    def heartbeat_a2a_agent(self, profile_id: str) -> None:
        """刷新一个 A2A agent 的心跳时间戳（探活用）。"""
        def _do(conn):
            conn.execute(
                "UPDATE a2a_agents SET last_heartbeat = ? WHERE profile_id = ?",
                (time.time(), profile_id),
            )
        self._execute_write(_do)

    # ── Bot Mode 数据访问（③ Phase 1：桌面单房间多 Agent 群聊）──
    # agent_profiles 存"可登堂的伙伴"配置（含异构 provider/model/toolsets/
    # system_prompt）；bot_rooms / bot_room_members / bot_room_messages 存
    # 房间与会话时间线。skill_set 列仅作元数据/白名单，不进 agent 运行时
    # （G1 已决：技能运行时 = skills toolset，无 mount API）。

    def upsert_agent_profile(self, profile: dict) -> None:
        """注册/更新一个 Bot Mode agent profile（upsert by id）。"""
        import json as _json

        def _norm_list(v):
            if v is None:
                return []
            if isinstance(v, str):
                try:
                    return _json.loads(v)
                except Exception:
                    return [v] if v else []
            if isinstance(v, (list, tuple)):
                return list(v)
            return []

        def _do(conn):
            # editable 语义：显式传入即用传入值（含 0=锁定）；未传则保留既有值
            # （新行默认 1=可编辑）。禁止因「键缺失」回退默认 1 而覆盖已有 0。
            _existing = conn.execute(
                "SELECT editable FROM agent_profiles WHERE id = ?",
                (profile.get("id", ""),),
            ).fetchone()
            _existing_editable = int(_existing[0]) if _existing and _existing[0] is not None else 1
            if "editable" in profile and profile["editable"] is not None:
                _editable = int(profile["editable"])
            else:
                _editable = _existing_editable
            # ⑭ 分身（is_avatar）幂等语义同 editable：显式传入即用；未传则保留既有值
            # （新行默认 0）。禁止普通 upsert（未提 is_avatar）把分身标记清零。
            _existing_avatar = conn.execute(
                "SELECT is_avatar FROM agent_profiles WHERE id = ?",
                (profile.get("id", ""),),
            ).fetchone()
            _existing_avatar = int(_existing_avatar[0]) if _existing_avatar and _existing_avatar[0] is not None else 0
            if "is_avatar" in profile and profile["is_avatar"] is not None:
                _is_avatar = int(profile["is_avatar"])
            else:
                _is_avatar = _existing_avatar
            # ⑭ 诚实标注（capability_source）幂等语义同 editable/is_avatar：
            # 显式传入即用；未传则保留既有值（新行默认 unknown）。
            _existing_csrc = conn.execute(
                "SELECT capability_source FROM agent_profiles WHERE id = ?",
                (profile.get("id", ""),),
            ).fetchone()
            _existing_csrc = _existing_csrc[0] if _existing_csrc and _existing_csrc[0] else "unknown"
            if "capability_source" in profile and profile["capability_source"]:
                _capability_source = str(profile["capability_source"])
            else:
                _capability_source = _existing_csrc
            conn.execute(
                "INSERT INTO agent_profiles "
                "(id, name, description, system_prompt, toolsets, avatar_seed, "
                " hue, is_default, provider, model, skill_set, transport, "
                " transport_ref, capability_tags, capability_source, api_key, editable, is_avatar, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "name = excluded.name, description = excluded.description, "
                "system_prompt = excluded.system_prompt, "
                "toolsets = excluded.toolsets, avatar_seed = excluded.avatar_seed, "
                "hue = excluded.hue, is_default = excluded.is_default, "
                "provider = excluded.provider, model = excluded.model, "
                "skill_set = excluded.skill_set, transport = excluded.transport, "
                "transport_ref = excluded.transport_ref, "
                "capability_tags = excluded.capability_tags, "
                "capability_source = excluded.capability_source, "
                "api_key = excluded.api_key, editable = excluded.editable, "
                "is_avatar = excluded.is_avatar, "
                "created_at = excluded.created_at",
                (
                    profile.get("id", ""),
                    profile.get("name", ""),
                    profile.get("description", ""),
                    profile.get("system_prompt", ""),
                    _json.dumps(_norm_list(profile.get("toolsets")), ensure_ascii=False),
                    profile.get("avatar_seed", profile.get("id", "")),
                    int(profile.get("hue", 0) or 0),
                    int(profile.get("is_default", 0) or 0),
                    profile.get("provider", "") or "",
                    profile.get("model", "") or "",
                    profile.get("skill_set", "") or "",
                    profile.get("transport", "native") or "native",
                    profile.get("transport_ref", "") or "",
                    _json.dumps(_norm_list(profile.get("capability_tags")), ensure_ascii=False),
                    _capability_source,
                    profile.get("api_key", "") or "",
                    _editable,
                    _is_avatar,
                    profile.get("created_at", time.time()),
                ),
            )
        self._execute_write(_do)

    def get_agent_profile(self, profile_id: str) -> Optional[dict]:
        """按 id 查一个 Bot Mode agent profile，无则 None。"""
        import json as _json
        try:
            with self._lock:
                row = self._conn.execute(
                "SELECT id, name, description, system_prompt, toolsets, "
                "avatar_seed, hue, is_default, provider, model, skill_set, "
                "transport, transport_ref, capability_tags, capability_source, api_key, editable, is_avatar, created_at "
                "FROM agent_profiles WHERE id = ?", (profile_id,)
                ).fetchone()
        except sqlite3.OperationalError as exc:
            logger.debug("get_agent_profile skipped: %s", exc)
            return None
        if row is None:
            return None
        R = lambda i: row[i]
        def _load(v, default):
            try:
                return _json.loads(v or default)
            except Exception:
                return []
        return {
            "id": R(0), "name": R(1), "description": R(2),
            "system_prompt": R(3),
            "toolsets": _load(R(4), "[]"),
            "avatar_seed": R(5), "hue": R(6), "is_default": R(7),
            "provider": R(8), "model": R(9), "skill_set": R(10),
            "transport": R(11), "transport_ref": R(12),
            "capability_tags": _load(R(13), "[]"),
            "capability_source": R(14) or "unknown",
            "api_key": R(15),
            "editable": int(R(16)) if R(16) is not None else 1,
            "is_avatar": int(R(17)) if R(17) is not None else 0,
            "created_at": R(18),
        }

    def list_agent_profiles(self) -> List[dict]:
        """列出全部 Bot Mode agent profile（默认 profile 在前）。"""
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT id FROM agent_profiles "
                    "ORDER BY is_default DESC, created_at ASC"
                ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.debug("list_agent_profiles skipped: %s", exc)
            return []
        result = []
        for r in rows:
            pid = r[0]
            prof = self.get_agent_profile(pid)
            if prof:
                result.append(prof)
        return result

    def seed_default_profiles(self) -> None:
        """幂等植入默认 agent profile（2026-09-07 收敛为「秘书 + 通用助手」2 个）。

        不再预置一堆行业专家——专家由「秘书」按需现造（用户直接提需求，
        秘书发现候选池没人就自动造神），避免预置角色让用户困惑（WorkBuddy
        专家过载的反面教材）。仅在新库首次植入，多次调用安全；已存在
        （含用户自造同名）不覆盖。
        """
        try:
            with self._lock:
                existing_ids = {
                    r[0] for r in self._conn.execute(
                        "SELECT id FROM agent_profiles"
                    ).fetchall()
                }
        except sqlite3.OperationalError:
            existing_ids = set()
        defaults = [
            # ── 秘书（默认）：一句话调度——组队/造神/拉群/派活/汇总 ──
            # ⑭ 分身（avatar）：主 agent 在神魔堂的常驻分身，共享全局记忆+进化+
            # SOUL.md 身份；职责由 ephemeral 提示叠加（不写死独立人格）。
            {
                "id": "secretary", "name": "秘书",
                "description": "老板的秘书：按需组队、自动造神、拉群派活、汇总交付",
                "capability_tags": ["orchestrate", "planning"],
                "is_default": 1, "hue": 160, "avatar_seed": "secretary",
                "provider": "", "model": "", "toolsets": [],
                "system_prompt": "",
                "transport": "native", "transport_ref": "", "skill_set": "",
                "is_avatar": 1,
            },
            # ── 通用助手（默认）：单聊兜底 ──
            {
                "id": "researcher", "name": "通用助手",
                "description": "通用研究/检索/写作助手",
                "capability_tags": ["search", "writing"],
                "is_default": 1, "hue": 210, "avatar_seed": "researcher",
                "provider": "", "model": "", "toolsets": [],
                "system_prompt": "", "transport": "native",
                "transport_ref": "", "skill_set": "",
            },
        ]
        for d in defaults:
            if d["id"] in existing_ids:
                continue  # 已存在（含用户自造同名）→ 不覆盖用户自定义
            self.upsert_agent_profile(d)

        # ⑭ 存量迁移：老库的 secretary 若 is_avatar 未设（0），补成分身标记。
        # 分身语义（共享全局记忆 + 进化 + SOUL 身份）需对存量用户生效；
        # 幂等（已 1 不再改），只改「保留 id + 仍是原生秘书」这一条，不碰用户
        # 自定义 profile 的其它字段。
        def _upgrade_avatar(conn):
            conn.execute(
                "UPDATE agent_profiles SET is_avatar = 1 "
                "WHERE id = 'secretary' AND is_avatar = 0"
            )
        self._execute_write(_upgrade_avatar)

    def create_bot_room(self, room_id: str, title: str,
                        channel: str = "desktop",
                        source_group_id: Optional[str] = None,
                        announcement: str = "",
                        tasks: str = "",
                        use_sandbox: bool = False) -> None:
        """创建一个房间（幂等：已存在则忽略）。

        ⚙️ 微信式建群（2026-09-05）：不再自动把全员拉进房——成员由
        调用方在创建后按需 add_bot_room_member() 手动拉入（用户想拉谁拉谁）。
        群公告/群任务为可编辑文本字段，建群时可一并给定。
        ⚙️ ⑤ R3 沙箱委派：use_sandbox 房间级开关（默认 False=内联）。
        """
        def _do(conn):
            conn.execute(
                "INSERT OR IGNORE INTO bot_rooms "
                "(id, title, channel, source_group_id, announcement, tasks, "
                " use_sandbox, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (room_id, title, channel, source_group_id, announcement, tasks,
                 int(bool(use_sandbox)), time.time(), time.time()),
            )
        self._execute_write(_do)

    def update_bot_room(self, room_id: str, *, title: Optional[str] = None,
                        announcement: Optional[str] = None,
                        tasks: Optional[str] = None,
                        use_sandbox: Optional[bool] = None) -> None:
        """更新房间元信息（标题/群公告/群任务/沙箱开关）。None 表示不改动该字段。"""
        def _do(conn):
            sets, params = [], []
            if title is not None:
                sets.append("title = ?")
                params.append(title)
            if announcement is not None:
                sets.append("announcement = ?")
                params.append(announcement)
            if tasks is not None:
                sets.append("tasks = ?")
                params.append(tasks)
            if use_sandbox is not None:
                sets.append("use_sandbox = ?")
                params.append(int(bool(use_sandbox)))
            if not sets:
                return
            sets.append("updated_at = ?")
            params.append(time.time())
            params.append(room_id)
            conn.execute(
                f"UPDATE bot_rooms SET {', '.join(sets)} WHERE id = ?", params,
            )
        self._execute_write(_do)

    def delete_bot_room(self, room_id: str) -> bool:
        """删除房间及其全部关联数据（成员/消息/组织岗位/组织任务）。

        ⚙️ 2026-09-07：神魔堂群聊「解散群」。级联清理 4 张关联表，
        返回是否真删（不存在返回 False）。
        """
        existed = [False]

        def _do(conn):
            cur = conn.execute("SELECT 1 FROM bot_rooms WHERE id = ?", (room_id,))
            if cur.fetchone() is None:
                return
            existed[0] = True
            conn.execute("DELETE FROM bot_room_members WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM bot_room_messages WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM org_roles WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM org_tasks WHERE room_id = ?", (room_id,))
            conn.execute("DELETE FROM bot_rooms WHERE id = ?", (room_id,))

        self._execute_write(_do)
        return existed[0]

    def list_bot_rooms(self) -> List[Dict[str, Any]]:
        """列出全部房间（按创建时间倒序）。"""
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT id, title, channel, source_group_id, "
                    "announcement, tasks, use_sandbox, created_at, updated_at FROM bot_rooms "
                    "ORDER BY created_at DESC"
                ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.debug("list_bot_rooms skipped: %s", exc)
            return []
        out = []
        for r in rows:
            out.append({
                "id": r[0], "title": r[1], "channel": r[2],
                "source_group_id": r[3], "announcement": r[4] or "",
                "tasks": r[5] or "", "use_sandbox": bool(r[6]),
                "created_at": r[7], "updated_at": r[8],
            })
        return out

    def get_bot_room(self, room_id: str) -> Optional[Dict[str, Any]]:
        """查单个房间，无则 None。"""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT id, title, channel, source_group_id, "
                    "announcement, tasks, use_sandbox, created_at, updated_at FROM bot_rooms "
                    "WHERE id = ?", (room_id,),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            logger.debug("get_bot_room skipped: %s", exc)
            return None
        if row is None:
            return None
        return {
            "id": row[0], "title": row[1], "channel": row[2],
            "source_group_id": row[3], "announcement": row[4] or "",
            "tasks": row[5] or "", "use_sandbox": bool(row[6]),
            "created_at": row[7], "updated_at": row[8],
        }

    def add_bot_room_member(self, room_id: str, member_type: str,
                           ref_id: str) -> None:
        """向房间添加一个成员（human / agent，幂等）。"""
        def _do(conn):
            conn.execute(
                "INSERT OR IGNORE INTO bot_room_members "
                "(room_id, member_type, ref_id, joined_at) VALUES (?, ?, ?, ?)",
                (room_id, member_type, ref_id, time.time()),
            )
            conn.execute(
                "UPDATE bot_rooms SET updated_at = ? WHERE id = ?",
                (time.time(), room_id),
            )
        self._execute_write(_do)

    def remove_bot_room_member(self, room_id: str, member_type: str,
                               ref_id: str) -> None:
        """把成员移出房间（踢人，幂等：不存在也不报错）。"""
        def _do(conn):
            conn.execute(
                "DELETE FROM bot_room_members "
                "WHERE room_id = ? AND member_type = ? AND ref_id = ?",
                (room_id, member_type, ref_id),
            )
            conn.execute(
                "UPDATE bot_rooms SET updated_at = ? WHERE id = ?",
                (time.time(), room_id),
            )
        self._execute_write(_do)

    def list_bot_room_members(self, room_id: str) -> List[Dict[str, Any]]:
        """列出房间成员（LEFT JOIN agent_profiles 补齐 UI 展示字段）。

        Phase 2 完整 @ 补全的**候选来源**：前端下拉需要 name / hue / avatar_seed
        渲染头像与首字（T1 数据模型已为 UI 预留这三列，此处只读取、不新增列）。

        无匹配 profile 的成员（如外部 human 成员）以 ``ref_id`` 兜底，
        条目不丢失（LEFT JOIN 而非 INNER JOIN）。
        """
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT m.member_type, m.ref_id, m.joined_at, "
                    " p.name, p.hue, p.avatar_seed, p.description, "
                    " p.provider, p.model, p.is_default, "
                    " r.role_id, r.name AS role_name, r.type AS role_type "
                    "FROM bot_room_members m "
                    "LEFT JOIN agent_profiles p ON p.id = m.ref_id "
                    "LEFT JOIN org_roles r ON r.room_id = m.room_id AND r.profile_id = m.ref_id "
                    "WHERE m.room_id = ? "
                    "ORDER BY m.member_type DESC, m.joined_at ASC",
                    (room_id,),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.debug("list_bot_room_members skipped: %s", exc)
            return []
        out = []
        for r in rows:
            ref = r[1]
            out.append({
                "member_type": r[0], "ref_id": ref, "joined_at": r[2],
                # 无 profile 兜底：name 退化为 ref_id，hue=0（前端再按 id 哈希兜底）
                "name": r[3] or ref,
                "hue": int(r[4] or 0),
                "avatar_seed": r[5] or ref,
                "description": r[6] or "",
                "provider": r[7] or "",
                "model": r[8] or "",
                "is_default": int(r[9] or 0),
                # 组织岗位（⑭）：该成员在本房间 org_roles 里的岗位（可能无）
                "role_id": r[10],
                "role_name": r[11],
                "role_type": r[12],
            })
        return out

    def append_bot_room_message(self, room_id: str, author_type: str,
                                author_ref: Optional[str], content: str,
                                turn_session_id: Optional[str] = None) -> int:
        """追加一条房间消息，返回其 row id。"""
        def _do(conn):
            cur = conn.execute(
                "INSERT INTO bot_room_messages "
                "(room_id, author_type, author_ref, content, created_at, "
                " turn_session_id) VALUES (?, ?, ?, ?, ?, ?)",
                (room_id, author_type, author_ref, content,
                 time.time(), turn_session_id),
            )
            conn.execute(
                "UPDATE bot_rooms SET updated_at = ? WHERE id = ?",
                (time.time(), room_id),
            )
            return cur.lastrowid
        return self._execute_write(_do) or 0

    def get_bot_room_timeline(self, room_id: str,
                             limit: int = 200) -> List[Dict[str, Any]]:
        """取房间时间线（按 id 升序，即时间顺序）。"""
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT id, author_type, author_ref, content, "
                    "created_at, turn_session_id FROM bot_room_messages "
                    "WHERE room_id = ? ORDER BY id ASC LIMIT ?",
                    (room_id, limit),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.debug("get_bot_room_timeline skipped: %s", exc)
            return []
        out = []
        for r in rows:
            out.append({
                "id": r[0], "author_type": r[1], "author_ref": r[2],
                "content": r[3], "created_at": r[4], "turn_session_id": r[5],
            })
        return out


    # ════════════════════════════════════════════════════════════════════
    # ⑭ 组织流水线（Agent Org）— org_roles / org_tasks CRUD
    # 群=组织=生产单元（2026-09-07 定调）：岗位表 + 任务状态机。
    # ════════════════════════════════════════════════════════════════════

    def set_org_roles(self, room_id: str, roles: List[Dict]) -> None:
        """整表覆盖设置房间岗位表（组织架构）。

        roles: [{role_id, name, type, profile_id?, report_to?, description?,
                 sort_order?}]。原子替换：先删该房全部岗位再插入。
        """
        def _do(conn):
            conn.execute("DELETE FROM org_roles WHERE room_id = ?", (room_id,))
            for i, r in enumerate(roles or []):
                conn.execute(
                    "INSERT OR REPLACE INTO org_roles "
                    "(room_id, role_id, name, type, profile_id, report_to, "
                    " description, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (room_id, r.get("role_id") or f"r{i}",
                     r.get("name") or f"岗位{i+1}",
                     r.get("type") or "executor",
                     r.get("profile_id"), r.get("report_to"),
                     r.get("description") or "", r.get("sort_order") or i),
                )
        self._execute_write(_do)

    def get_org_roles(self, room_id: str) -> List[Dict[str, Any]]:
        """取房间岗位表（按 sort_order 升序）。"""
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT role_id, name, type, profile_id, report_to, "
                    "description, sort_order FROM org_roles "
                    "WHERE room_id = ? ORDER BY sort_order ASC",
                    (room_id,),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.debug("get_org_roles skipped: %s", exc)
            return []
        return [{
            "role_id": r[0], "name": r[1], "type": r[2],
            "profile_id": r[3], "report_to": r[4],
            "description": r[5] or "", "sort_order": r[6],
        } for r in rows]

    def create_org_task(self, room_id: str, title: str, brief: str,
                        task_id: Optional[str] = None,
                        model_override: Optional[str] = None) -> str:
        """创建任务（状态 dispatched，待拆解）。返回任务 id。

        model_override：任务级 LLM 覆盖（P0-2，仅 native/CLI 通路生效；
        ACP agent 模型由自身管控，覆盖被忽略——见 org_engine.run_org_task）。
        """
        import uuid as _uuid
        tid = task_id or f"t_{int(time.time())}_{_uuid.uuid4().hex[:6]}"
        def _do(conn):
            now = time.time()
            conn.execute(
                "INSERT INTO org_tasks "
                "(id, room_id, title, brief, status, plan, artifacts, "
                " audit_log, final_output, current_round, model_override, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'dispatched', '[]', '{}', '[]', '', 1, ?, ?, ?)",
                (tid, room_id, title, brief, model_override, now, now),
            )
        self._execute_write(_do)
        return tid

    def update_org_task(self, task_id: str, **fields) -> None:
        """更新任务字段（status/plan/artifacts/audit_log/final_output/
        current_round/title/brief）。None 值跳过。"""
        allowed = {"status", "plan", "artifacts", "audit_log",
                   "final_output", "current_round", "title", "brief"}
        sets, params = [], []
        for k, v in fields.items():
            if k in allowed and v is not None:
                if isinstance(v, (dict, list)):
                    import json as _json
                    v = _json.dumps(v, ensure_ascii=False)
                sets.append(f"{k} = ?")
                params.append(v)
        if not sets:
            return
        sets.append("updated_at = ?")
        params.append(time.time())
        params.append(task_id)
        def _do(conn):
            conn.execute(
                f"UPDATE org_tasks SET {', '.join(sets)} WHERE id = ?", params,
            )
        self._execute_write(_do)

    def set_org_task_model_override(self, task_id: str, value: Optional[str]) -> None:
        """设置/清除任务级 LLM 覆盖（P0-2/D2）。

        value=None 或空串 = 清除覆盖（回到执行者默认模型）；
        否则覆盖为指定 model id（仅 native/CLI 通路生效，ACP 自持）。
        """
        val = (value or "").strip() if value is not None else ""
        params = [val or None, time.time(), task_id]
        def _do(conn):
            conn.execute(
                "UPDATE org_tasks SET model_override = ?, updated_at = ? WHERE id = ?",
                params,
            )
        self._execute_write(_do)

    def get_org_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """取任务详情（JSON 列解析回 dict/list）。"""
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT id, room_id, title, brief, status, plan, artifacts, "
                    "audit_log, final_output, current_round, model_override, "
                    "created_at, updated_at "
                    "FROM org_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            logger.debug("get_org_task skipped: %s", exc)
            return None
        if row is None:
            return None
        import json as _json
        def _loads(x, fb):
            try:
                return _json.loads(x) if x else fb
            except Exception:
                return fb
        return {
            "id": row[0], "room_id": row[1], "title": row[2] or "",
            "brief": row[3] or "", "status": row[4],
            "plan": _loads(row[5], []), "artifacts": _loads(row[6], {}),
            "audit_log": _loads(row[7], []), "final_output": row[8] or "",
            "current_round": row[9] or 1,
            "model_override": row[10],
            "created_at": row[11], "updated_at": row[12],
        }

    def list_org_tasks(self, room_id: str) -> List[Dict[str, Any]]:
        """列房间任务（按创建倒序，不含 JSON 大字段的轻量视图）。"""
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT id, room_id, title, brief, status, current_round, "
                    "created_at, updated_at FROM org_tasks "
                    "WHERE room_id = ? ORDER BY created_at DESC",
                    (room_id,),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.debug("list_org_tasks skipped: %s", exc)
            return []
        return [{
            "id": r[0], "room_id": r[1], "title": r[2] or "",
            "brief": r[3] or "", "status": r[4],
            "current_round": r[5] or 1,
            "created_at": r[6], "updated_at": r[7],
        } for r in rows]

    def delete_org_task(self, task_id: str) -> None:
        """删除任务。"""
        def _do(conn):
            conn.execute("DELETE FROM org_tasks WHERE id = ?", (task_id,))
        self._execute_write(_do)

    def list_sessions_by_board(
        self, board_id: str, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """List sessions bound to ``board_id``, most recent first.

        Returns an empty list for unknown boards or when the column is
        unavailable (legacy DB) — never raises.
        """
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT id, source, title, model, started_at, ended_at, "
                    "end_reason, message_count, tool_call_count, board_id "
                    "FROM sessions WHERE board_id = ? "
                    "ORDER BY started_at DESC LIMIT ?",
                    (board_id, max(1, int(limit))),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            logger.debug("list_sessions_by_board skipped: %s", exc)
            return []
        return [dict(r) for r in rows]

    def resolve_session_id(self, session_id_or_prefix: str) -> Optional[str]:
        """Resolve an exact or uniquely prefixed session ID to the full ID.

        Returns the exact ID when it exists. Otherwise treats the input as a
        prefix and returns the single matching session ID if the prefix is
        unambiguous. Returns None for no matches or ambiguous prefixes.
        """
        exact = self.get_session(session_id_or_prefix)
        if exact:
            return exact["id"]

        escaped = (
            session_id_or_prefix
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        with self._lock:
            cursor = self._conn.execute(
                "SELECT id FROM sessions WHERE id LIKE ? ESCAPE '\\' ORDER BY started_at DESC LIMIT 2",
                (f"{escaped}%",),
            )
            matches = [row["id"] for row in cursor.fetchall()]
        if len(matches) == 1:
            return matches[0]
        return None

    # Maximum length for session titles
    MAX_TITLE_LENGTH = 100

    @staticmethod
    def sanitize_title(title: Optional[str]) -> Optional[str]:
        """Validate and sanitize a session title.

        - Strips leading/trailing whitespace
        - Removes ASCII control characters (0x00-0x1F, 0x7F) and problematic
          Unicode control chars (zero-width, RTL/LTR overrides, etc.)
        - Collapses internal whitespace runs to single spaces
        - Normalizes empty/whitespace-only strings to None
        - Enforces MAX_TITLE_LENGTH

        Returns the cleaned title string or None.
        Raises ValueError if the title exceeds MAX_TITLE_LENGTH after cleaning.
        """
        if not title:
            return None

        # Remove ASCII control characters (0x00-0x1F, 0x7F) but keep
        # whitespace chars (\t=0x09, \n=0x0A, \r=0x0D) so they can be
        # normalized to spaces by the whitespace collapsing step below
        cleaned = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', title)

        # Remove problematic Unicode control characters:
        # - Zero-width chars (U+200B-U+200F, U+FEFF)
        # - Directional overrides (U+202A-U+202E, U+2066-U+2069)
        # - Object replacement (U+FFFC), interlinear annotation (U+FFF9-U+FFFB)
        cleaned = re.sub(
            r'[\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\ufffc\ufff9-\ufffb]',
            '', cleaned,
        )

        # Collapse internal whitespace runs and strip
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()

        if not cleaned:
            return None

        if len(cleaned) > SessionDB.MAX_TITLE_LENGTH:
            raise ValueError(
                f"Title too long ({len(cleaned)} chars, max {SessionDB.MAX_TITLE_LENGTH})"
            )

        return cleaned

    def set_session_title(self, session_id: str, title: str) -> bool:
        """Set or update a session's title.

        Returns True if session was found and title was set.
        Raises ValueError if title is already in use by another session,
        or if the title fails validation (too long, invalid characters).
        Empty/whitespace-only strings are normalized to None (clearing the title).
        """
        title = self.sanitize_title(title)
        def _do(conn):
            if title:
                # Check uniqueness (allow the same session to keep its own title)
                cursor = conn.execute(
                    "SELECT id FROM sessions WHERE title = ? AND id != ?",
                    (title, session_id),
                )
                conflict = cursor.fetchone()
                if conflict:
                    raise ValueError(
                        f"Title '{title}' is already in use by session {conflict['id']}"
                    )
            cursor = conn.execute(
                "UPDATE sessions SET title = ? WHERE id = ?",
                (title, session_id),
            )
            return cursor.rowcount
        rowcount = self._execute_write(_do)
        return rowcount > 0

    def get_session_title(self, session_id: str) -> Optional[str]:
        """Get the title for a session, or None."""
        with self._lock:
            cursor = self._conn.execute(
                "SELECT title FROM sessions WHERE id = ?", (session_id,)
            )
            row = cursor.fetchone()
        return row["title"] if row else None

    def get_session_by_title(self, title: str) -> Optional[Dict[str, Any]]:
        """Look up a session by exact title. Returns session dict or None."""
        with self._lock:
            cursor = self._conn.execute(
                "SELECT * FROM sessions WHERE title = ?", (title,)
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    def resolve_session_by_title(self, title: str) -> Optional[str]:
        """Resolve a title to a session ID, preferring the latest in a lineage.

        If the exact title exists, returns that session's ID.
        If not, searches for "title #N" variants and returns the latest one.
        If the exact title exists AND numbered variants exist, returns the
        latest numbered variant (the most recent continuation).
        """
        # First try exact match
        exact = self.get_session_by_title(title)

        # Also search for numbered variants: "title #2", "title #3", etc.
        # Escape SQL LIKE wildcards (%, _) in the title to prevent false matches
        escaped = title.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._lock:
            cursor = self._conn.execute(
                "SELECT id, title, started_at FROM sessions "
                "WHERE title LIKE ? ESCAPE '\\' ORDER BY started_at DESC",
                (f"{escaped} #%",),
            )
            numbered = cursor.fetchall()

        if numbered:
            # Return the most recent numbered variant
            return numbered[0]["id"]
        elif exact:
            return exact["id"]
        return None

    def get_next_title_in_lineage(self, base_title: str) -> str:
        """Generate the next title in a lineage (e.g., "my session" → "my session #2").

        Strips any existing " #N" suffix to find the base name, then finds
        the highest existing number and increments.
        """
        # Strip existing #N suffix to find the true base
        match = re.match(r'^(.*?) #(\d+)$', base_title)
        if match:
            base = match.group(1)
        else:
            base = base_title

        # Find all existing numbered variants
        # Escape SQL LIKE wildcards (%, _) in the base to prevent false matches
        escaped = base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._lock:
            cursor = self._conn.execute(
                "SELECT title FROM sessions WHERE title = ? OR title LIKE ? ESCAPE '\\'",
                (base, f"{escaped} #%"),
            )
            existing = [row["title"] for row in cursor.fetchall()]

        if not existing:
            return base  # No conflict, use the base name as-is

        # Find the highest number
        max_num = 1  # The unnumbered original counts as #1
        for t in existing:
            m = re.match(r'^.* #(\d+)$', t)
            if m:
                max_num = max(max_num, int(m.group(1)))

        return f"{base} #{max_num + 1}"

    def get_compression_tip(self, session_id: str) -> Optional[str]:
        """Walk the compression-continuation chain forward and return the tip.

        A compression continuation is a child session where:
        1. The parent's ``end_reason = 'compression'``
        2. The child was created AFTER the parent was ended (started_at >= ended_at)

        The second condition distinguishes compression continuations from
        delegate subagents or branch children, which can also have a
        ``parent_session_id`` but were created while the parent was still live.

        Returns the session_id of the latest continuation in the chain, or the
        input ``session_id`` if it isn't part of a compression chain (or if the
        input itself doesn't exist).
        """
        current = session_id
        # Bound the walk defensively — compression chains this deep are
        # pathological and shouldn't happen in practice. 100 = plenty.
        for _ in range(100):
            with self._lock:
                cursor = self._conn.execute(
                    "SELECT id FROM sessions "
                    "WHERE parent_session_id = ? "
                    "  AND started_at >= ("
                    "      SELECT ended_at FROM sessions "
                    "      WHERE id = ? AND end_reason = 'compression'"
                    "  ) "
                    "ORDER BY started_at DESC LIMIT 1",
                    (current, current),
                )
                row = cursor.fetchone()
            if row is None:
                return current
            current = row["id"]
        return current

    def list_sessions_rich(
        self,
        source: str = None,
        exclude_sources: List[str] = None,
        limit: int = 20,
        offset: int = 0,
        include_children: bool = False,
        project_compression_tips: bool = True,
        order_by_last_active: bool = False,
        include_empty: bool = False,
    ) -> List[Dict[str, Any]]:
        """List sessions with preview (first user message) and last active timestamp.

        Returns dicts with keys: id, source, model, title, started_at, ended_at,
        message_count, preview (first 60 chars of first user message),
        last_active (timestamp of last message).

        Uses a single query with correlated subqueries instead of N+2 queries.

        By default, child sessions (subagent runs, compression continuations)
        are excluded.  Pass ``include_children=True`` to include them.

        With ``project_compression_tips=True`` (default), sessions that are
        roots of compression chains are projected forward to their latest
        continuation — one logical conversation = one list entry, showing the
        live continuation's id/message_count/title/last_active. This prevents
        compressed continuations from being invisible to users while keeping
        delegate subagents and branches hidden. Pass ``False`` to return the
        raw root rows (useful for admin/debug UIs).

        Pass ``order_by_last_active=True`` to sort by most-recent activity
        instead of original conversation start time. For compression chains,
        the "most-recent activity" is taken from the live tip (not the root),
        so an old conversation that was compressed and continued recently
        surfaces in the correct slot. Ordering is computed at SQL level via
        a recursive CTE that walks compression-continuation edges, so LIMIT
        and OFFSET still apply efficiently.
        """
        where_clauses = []
        params = []

        if not include_children:
            # Show root sessions and branch sessions (whose parent ended with
            # end_reason='branched' before the child was created), while still
            # hiding sub-agent runs and compression continuations (which also
            # carry a parent_session_id but were spawned while the parent was
            # still live — i.e., started_at < parent.ended_at).
            where_clauses.append(
                "(s.parent_session_id IS NULL"
                " OR EXISTS (SELECT 1 FROM sessions p"
                "            WHERE p.id = s.parent_session_id"
                "            AND p.end_reason = 'branched'"
                "            AND s.started_at >= p.ended_at))"
            )

        if source:
            where_clauses.append("s.source = ?")
            params.append(source)
        if exclude_sources:
            placeholders = ",".join("?" for _ in exclude_sources)
            where_clauses.append(f"s.source NOT IN ({placeholders})")
            params.extend(exclude_sources)

        if not include_empty:
            # 默认排除空壳会话（message_count=0，典型为渠道/webhook 批量预创建的
            # 会话壳）。这些会话没有任何消息，却会污染「我的对话」列表、造成
            # 「最近聊天记录消失」的视觉错觉。需保留时显式传 include_empty=True。
            where_clauses.append("(s.message_count IS NULL OR s.message_count > 0)")

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        if order_by_last_active:
            # Compute effective_last_active by walking each surfaced session's
            # compression-continuation chain forward in SQL and taking the MAX
            # timestamp across the chain. This lets us ORDER BY + LIMIT at SQL
            # level instead of fetching every row and sorting in Python, while
            # still surfacing old compression roots whose live tip is fresh.
            #
            # The CTE seeds from rows the outer WHERE admits (roots + branch
            # children), then recursively joins forward through
            # compression-continuation edges using the same criteria as
            # get_compression_tip (parent.end_reason='compression' AND
            # child.started_at >= parent.ended_at).
            query = f"""
                WITH RECURSIVE chain(root_id, cur_id) AS (
                    SELECT s.id, s.id FROM sessions s {where_sql}
                    UNION ALL
                    SELECT c.root_id, child.id
                    FROM chain c
                    JOIN sessions parent ON parent.id = c.cur_id
                    JOIN sessions child ON child.parent_session_id = c.cur_id
                    WHERE parent.end_reason = 'compression'
                      AND child.started_at >= parent.ended_at
                ),
                chain_max AS (
                    SELECT
                        root_id,
                        MAX(COALESCE(
                            (SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = cur_id),
                            (SELECT started_at FROM sessions ss WHERE ss.id = cur_id)
                        )) AS effective_last_active
                    FROM chain
                    GROUP BY root_id
                )
                SELECT s.*,
                    COALESCE(
                        (SELECT SUBSTR(REPLACE(REPLACE(m.content, X'0A', ' '), X'0D', ' '), 1, 63)
                         FROM messages m
                         WHERE m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
                         ORDER BY m.timestamp, m.id LIMIT 1),
                        ''
                    ) AS _preview_raw,
                    COALESCE(
                        (SELECT MAX(m2.timestamp) FROM messages m2 WHERE m2.session_id = s.id),
                        s.started_at
                    ) AS last_active,
                    COALESCE(cm.effective_last_active, s.started_at) AS _effective_last_active
                FROM sessions s
                LEFT JOIN chain_max cm ON cm.root_id = s.id
                {where_sql}
                ORDER BY _effective_last_active DESC, s.started_at DESC, s.id DESC
                LIMIT ? OFFSET ?
            """
            # WHERE params apply twice (CTE seed + outer select).
            params = params + params + [limit, offset]
        else:
            query = f"""
                SELECT s.*,
                    COALESCE(
                        (SELECT SUBSTR(REPLACE(REPLACE(m.content, X'0A', ' '), X'0D', ' '), 1, 63)
                         FROM messages m
                         WHERE m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
                         ORDER BY m.timestamp, m.id LIMIT 1),
                        ''
                    ) AS _preview_raw,
                    COALESCE(
                        (SELECT MAX(m2.timestamp) FROM messages m2 WHERE m2.session_id = s.id),
                        s.started_at
                    ) AS last_active
                FROM sessions s
                {where_sql}
                ORDER BY s.started_at DESC
                LIMIT ? OFFSET ?
            """
            params.extend([limit, offset])
        with self._lock:
            cursor = self._conn.execute(query, params)
            rows = cursor.fetchall()
        sessions = []
        for row in rows:
            s = dict(row)
            # Build the preview from the raw substring
            raw = s.pop("_preview_raw", "").strip()
            if raw:
                text = raw[:60]
                s["preview"] = text + ("..." if len(raw) > 60 else "")
            else:
                s["preview"] = ""
            # Drop the internal ordering column so callers see a clean dict.
            s.pop("_effective_last_active", None)
            sessions.append(s)

        # Project compression roots forward to their tips. Each row whose
        # end_reason is 'compression' has a continuation child; replace the
        # surfaced fields (id, message_count, title, last_active, ended_at,
        # end_reason, preview) with the tip's values so the list entry acts
        # as the live conversation. Keep the root's started_at to preserve
        # chronological ordering by original conversation start.
        if project_compression_tips and not include_children:
            projected = []
            for s in sessions:
                if s.get("end_reason") != "compression":
                    projected.append(s)
                    continue
                tip_id = self.get_compression_tip(s["id"])
                if tip_id == s["id"]:
                    projected.append(s)
                    continue
                tip_row = self._get_session_rich_row(tip_id)
                if not tip_row:
                    projected.append(s)
                    continue
                # Preserve the root's started_at for stable sort order, but
                # surface the tip's identity and activity data.
                merged = dict(s)
                for key in (
                    "id", "ended_at", "end_reason", "message_count",
                    "tool_call_count", "title", "last_active", "preview",
                    "model", "system_prompt",
                ):
                    if key in tip_row:
                        merged[key] = tip_row[key]
                merged["_lineage_root_id"] = s["id"]
                projected.append(merged)
            sessions = projected

        return sessions

    def _get_session_rich_row(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single session with the same enriched columns as
        ``list_sessions_rich`` (preview + last_active). Returns None if the
        session doesn't exist.
        """
        query = """
            SELECT s.*,
                COALESCE(
                    (SELECT SUBSTR(REPLACE(REPLACE(m.content, X'0A', ' '), X'0D', ' '), 1, 63)
                     FROM messages m
                     WHERE m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
                     ORDER BY m.timestamp, m.id LIMIT 1),
                    ''
                ) AS _preview_raw,
                COALESCE(
                    (SELECT MAX(m2.timestamp) FROM messages m2 WHERE m2.session_id = s.id),
                    s.started_at
                ) AS last_active
            FROM sessions s
            WHERE s.id = ?
        """
        with self._lock:
            cursor = self._conn.execute(query, (session_id,))
            row = cursor.fetchone()
        if not row:
            return None
        s = dict(row)
        raw = s.pop("_preview_raw", "").strip()
        if raw:
            text = raw[:60]
            s["preview"] = text + ("..." if len(raw) > 60 else "")
        else:
            s["preview"] = ""
        return s

    # =========================================================================
    # Message storage
    # =========================================================================

    # Sentinel prefix used to distinguish JSON-encoded structured content
    # (multimodal messages: lists of parts like text + image_url) from plain
    # string content. The NUL byte is not legal in normal text, so this
    # cannot collide with real user content.
    _CONTENT_JSON_PREFIX = "\x00json:"

    @classmethod
    def _encode_content(cls, content: Any) -> Any:
        """Serialize structured (list/dict) message content for sqlite.

        sqlite3 can only bind ``str``, ``bytes``, ``int``, ``float``, and ``None``
        to query parameters. Multimodal messages have ``content`` as a list of
        parts (``[{"type": "text", ...}, {"type": "image_url", ...}]``), which
        raises ``ProgrammingError: Error binding parameter N: type 'list' is
        not supported`` when bound directly.

        Returns the value unchanged when it's already a safe scalar, or a
        sentinel-prefixed JSON string for lists/dicts. Paired with
        :meth:`_decode_content` on read.
        """
        if content is None or isinstance(content, (str, bytes, int, float)):
            return content
        try:
            return cls._CONTENT_JSON_PREFIX + json.dumps(content)
        except (TypeError, ValueError):
            # Last-resort fallback: stringify so persistence never fails.
            return str(content)

    @classmethod
    def _decode_content(cls, content: Any) -> Any:
        """Reverse :meth:`_encode_content`; returns scalars unchanged."""
        if isinstance(content, str) and content.startswith(cls._CONTENT_JSON_PREFIX):
            try:
                return json.loads(content[len(cls._CONTENT_JSON_PREFIX):])
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "Failed to decode JSON-encoded message content; "
                    "returning raw string"
                )
                return content
        return content

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str = None,
        tool_name: str = None,
        tool_calls: Any = None,
        tool_call_id: str = None,
        token_count: int = None,
        finish_reason: str = None,
        reasoning: str = None,
        reasoning_content: str = None,
        reasoning_details: Any = None,
        codex_reasoning_items: Any = None,
        codex_message_items: Any = None,
        platform_message_id: str = None,
        observed: bool = False,
    ) -> int:
        """
        Append a message to a session. Returns the message row ID.

        Also increments the session's message_count (and tool_call_count
        if role is 'tool' or tool_calls is present).

        ``platform_message_id`` is the external messaging platform's own
        message ID (e.g. Telegram update_id, Yuanbao msg_id).  It is
        independent of the SQLite autoincrement primary key and is used by
        platform-specific flows like yuanbao's recall guard to redact a
        message by its platform-side identifier.
        """
        # Serialize structured fields to JSON before entering the write txn
        reasoning_details_json = (
            json.dumps(reasoning_details)
            if reasoning_details else None
        )
        codex_items_json = (
            json.dumps(codex_reasoning_items)
            if codex_reasoning_items else None
        )
        codex_message_items_json = (
            json.dumps(codex_message_items)
            if codex_message_items else None
        )
        tool_calls_json = json.dumps(tool_calls) if tool_calls else None
        # Multimodal content (list of parts) must be JSON-encoded: sqlite3
        # cannot bind list/dict parameters directly.
        stored_content = self._encode_content(content)

        # Single choke point for redaction: every free-text field that lands in
        # ``messages`` goes through here. Doing it on the serialized forms keeps
        # the JSON valid (only matched token text is replaced) and makes the
        # ordering unambiguous: encode -> redact -> bind.
        stored_content = _redact_for_storage(stored_content)
        tool_calls_json = _redact_for_storage(tool_calls_json)
        reasoning = _redact_for_storage(reasoning)
        reasoning_content = _redact_for_storage(reasoning_content)
        reasoning_details_json = _redact_for_storage(reasoning_details_json)
        codex_items_json = _redact_for_storage(codex_items_json)
        codex_message_items_json = _redact_for_storage(codex_message_items_json)

        # Pre-compute tool call count
        num_tool_calls = 0
        if tool_calls is not None:
            num_tool_calls = len(tool_calls) if isinstance(tool_calls, list) else 1

        def _do(conn):
            cursor = conn.execute(
                """INSERT INTO messages (session_id, role, content, tool_call_id,
                   tool_calls, tool_name, timestamp, token_count, finish_reason,
                   reasoning, reasoning_content, reasoning_details, codex_reasoning_items,
                   codex_message_items, platform_message_id, observed)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    role,
                    stored_content,
                    tool_call_id,
                    tool_calls_json,
                    tool_name,
                    time.time(),
                    token_count,
                    finish_reason,
                    reasoning,
                    reasoning_content,
                    reasoning_details_json,
                    codex_items_json,
                    codex_message_items_json,
                    platform_message_id,
                    1 if observed else 0,
                ),
            )
            msg_id = cursor.lastrowid

            # Update counters
            if num_tool_calls > 0:
                conn.execute(
                    """UPDATE sessions SET message_count = message_count + 1,
                       tool_call_count = tool_call_count + ? WHERE id = ?""",
                    (num_tool_calls, session_id),
                )
            else:
                conn.execute(
                    "UPDATE sessions SET message_count = message_count + 1 WHERE id = ?",
                    (session_id,),
                )

            # Event-sourced channel sync: emit a lightweight event row so the
            # desktop console can push updates without polling the whole
            # session list.  Skip the local consoles (source == 'web' local web
            # console, source == 'desktop' desktop local chat) and any session
            # whose source can't be resolved — only external channel sessions
            # (telegram/slack/feishu/...) should produce unread badges,
            # otherwise the user's own desktop chat would get a red dot (P1-A).
            # Runs inside the same write transaction as the message insert.
            try:
                _src_row = conn.execute(
                    "SELECT source FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
                _src = _src_row["source"] if _src_row else None
                if _src and _src not in ("web", "desktop"):
                    if isinstance(content, str):
                        _preview = content[:160]
                    elif isinstance(content, list):
                        _preview = ""
                        for _p in content:
                            if isinstance(_p, dict) and _p.get("type") == "text":
                                _preview = str(_p.get("text", ""))[:160]
                                break
                    else:
                        _preview = ""
                    conn.execute(
                        "INSERT INTO channel_sync_events "
                        "(session_id, message_id, role, source, content_preview, ts) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (session_id, msg_id, role, _src, _preview, time.time()),
                    )
            except Exception:
                pass
            return msg_id

        msg_id = self._execute_write(_do)

        # 体积兜底 prune：与上面的事件写入解耦（独立事务，不嵌套在 _do 内）。
        # 即便控制台/web_server 的定时 prune 不跑，增长也会被钳住。已过期
        # 行删除安全——不影响最高 id，冷启动水位快照仍正确。
        global _channel_sync_prune_counter
        _channel_sync_prune_counter += 1
        if _channel_sync_prune_counter >= _CHANNEL_SYNC_PRUNE_INTERVAL:
            _channel_sync_prune_counter = 0
            try:
                self.prune_channel_sync_events()
            except Exception:
                pass

        return msg_id

    def get_max_channel_sync_event_id(self) -> int:
        """Highest channel_sync_events.id present (used to seed the watermark)."""
        try:
            row = self._conn.execute(
                "SELECT MAX(id) FROM channel_sync_events"
            ).fetchone()
        except sqlite3.OperationalError:
            return 0
        return int(row[0]) if row and row[0] is not None else 0

    def get_channel_sync_events_since(self, last_id: int, limit: int = 200):
        """Return channel_sync_events rows with id > last_id, oldest first."""
        try:
            cur = self._conn.execute(
                "SELECT id, session_id, role, source, content_preview, ts "
                "FROM channel_sync_events WHERE id > ? ORDER BY id ASC LIMIT ?",
                (last_id, limit),
            )
            return cur.fetchall()
        except sqlite3.OperationalError:
            return []

    def prune_channel_sync_events(self, older_than_days: int | None = None) -> int:
        """Delete channel_sync_events older than the retention window.

        The events table is purely a real-time delivery aid for the desktop
        console's unread badges; it is NOT session history (``messages``) nor
        long-term memory/summaries (compressed independently).  Rows older than
        the window are therefore safe to drop.  Retention is configurable via
        ``VERMES_CHANNEL_SYNC_RETENTION_DAYS`` (default 30 days); pass
        *older_than_days* to override for a one-off prune.

        Pruning never removes the highest id, so a cold-starting console still
        seeds its watermark correctly via ``get_max_channel_sync_event_id()``.
        """
        days = older_than_days
        if days is None:
            try:
                days = int(os.environ.get("VERMES_CHANNEL_SYNC_RETENTION_DAYS", "30"))
            except (TypeError, ValueError):
                days = 30
        if days <= 0:
            return 0
        cutoff = time.time() - days * 86400

        def _do(conn):
            cur = conn.execute(
                "DELETE FROM channel_sync_events WHERE ts < ?", (cutoff,)
            )
            return cur.rowcount or 0

        try:
            return int(self._execute_write(_do))
        except Exception:
            return 0

    def _insert_message_rows(
        self, conn, session_id: str, messages: List[Dict[str, Any]]
    ) -> tuple[int, int]:
        """Insert *messages* as fresh active rows for *session_id*.

        Shared by :meth:`replace_messages` (delete-then-insert) and
        :meth:`archive_and_compact` (soft-archive-then-insert). Runs inside the
        caller's write transaction (takes the live ``conn``). Returns
        ``(inserted_count, tool_call_count)``.
        """
        now_ts = time.time()
        inserted = 0
        tool_calls_total = 0
        for msg in messages:
            role = msg.get("role", "unknown")
            tool_calls = msg.get("tool_calls")
            message_timestamp = now_ts
            if msg.get("timestamp") is not None:
                try:
                    ts_value = msg.get("timestamp")
                    if hasattr(ts_value, "timestamp"):
                        message_timestamp = float(ts_value.timestamp())
                    else:
                        message_timestamp = float(ts_value)
                except (TypeError, ValueError):
                    logger.debug("Ignoring invalid explicit message timestamp: %r", msg.get("timestamp"))
            reasoning_details = msg.get("reasoning_details") if role == "assistant" else None
            codex_reasoning_items = (
                msg.get("codex_reasoning_items") if role == "assistant" else None
            )
            codex_message_items = (
                msg.get("codex_message_items") if role == "assistant" else None
            )

            reasoning_details_json = (
                json.dumps(reasoning_details) if reasoning_details else None
            )
            codex_items_json = (
                json.dumps(codex_reasoning_items) if codex_reasoning_items else None
            )
            codex_message_items_json = (
                json.dumps(codex_message_items) if codex_message_items else None
            )
            tool_calls_json = json.dumps(tool_calls) if tool_calls else None
            platform_msg_id = (
                msg.get("platform_message_id") or msg.get("message_id")
            )

            conn.execute(
                """INSERT INTO messages (session_id, role, content, tool_call_id,
                   tool_calls, tool_name, timestamp, token_count, finish_reason,
                   reasoning, reasoning_content, reasoning_details, codex_reasoning_items,
                   codex_message_items, platform_message_id, observed)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    role,
                    self._encode_content(msg.get("content")),
                    msg.get("tool_call_id"),
                    tool_calls_json,
                    msg.get("tool_name"),
                    message_timestamp,
                    msg.get("token_count"),
                    msg.get("finish_reason"),
                    msg.get("reasoning") if role == "assistant" else None,
                    msg.get("reasoning_content") if role == "assistant" else None,
                    reasoning_details_json,
                    codex_items_json,
                    codex_message_items_json,
                    platform_msg_id,
                    1 if msg.get("observed") else 0,
                ),
            )
            inserted += 1
            if tool_calls is not None:
                tool_calls_total += (
                    len(tool_calls) if isinstance(tool_calls, list) else 1
                )
            now_ts = max(now_ts + 1e-6, message_timestamp + 1e-6)
        return inserted, tool_calls_total

    def replace_messages(self, session_id: str, messages: List[Dict[str, Any]]) -> None:
        """Atomically replace every message for a session.

        Used by transcript-rewrite flows such as /retry, /undo, and /compress.
        The delete + reinsert sequence must commit as one transaction so a
        mid-rewrite failure does not leave SQLite with a partial transcript.

        DESTRUCTIVE: the prior rows are DELETEd (and drop out of the FTS index).
        For compaction that must preserve the pre-compaction transcript under
        the same id, use :meth:`archive_and_compact` instead.
        """

        def _do(conn):
            conn.execute(
                "DELETE FROM messages WHERE session_id = ?", (session_id,)
            )
            conn.execute(
                "UPDATE sessions SET message_count = 0, tool_call_count = 0 WHERE id = ?",
                (session_id,),
            )
            total_messages, total_tool_calls = self._insert_message_rows(
                conn, session_id, messages
            )
            conn.execute(
                "UPDATE sessions SET message_count = ?, tool_call_count = ? WHERE id = ?",
                (total_messages, total_tool_calls, session_id),
            )

        self._execute_write(_do)

    def archive_and_compact(
        self, session_id: str, compacted_messages: List[Dict[str, Any]]
    ) -> int:
        """Non-destructive in-place compaction for a single durable session id.

        Soft-archives every currently-active message (``active = 0``) and
        inserts *compacted_messages* as fresh active rows — atomically, in one
        write transaction. The conversation keeps ONE session id for life
        WITHOUT destroying history:

        - The live-context load filters ``active = 1`` by default, so the model
          reloads ONLY the compacted set.
        - The archived pre-compaction turns stay on disk (active=0) and stay
          DISCOVERABLE: they are marked compacted=1, and search_messages()
          includes compacted=1 rows by default — so session_search still finds
          them, unlike rewind/undo rows (active=0, compacted=0) which stay
          hidden. They remain in the FTS index and are recoverable via
          get_messages(..., include_inactive=True).

        Returns the new active count.
        """

        def _do(conn):
            # Soft-archive the live turns: active=0 hides them from the live
            # context load, compacted=1 marks them as "summarized away" (vs
            # rewind/undo's active=0+compacted=0, which means "user took it
            # back"). search_messages includes compacted=1 rows by default so
            # the pre-compaction transcript stays discoverable; live-context
            # loads (active=1 only) still exclude them.
            conn.execute(
                "UPDATE messages SET active = 0, compacted = 1 "
                "WHERE session_id = ? AND active = 1",
                (session_id,),
            )
            inserted, tool_calls_total = self._insert_message_rows(
                conn, session_id, compacted_messages
            )
            conn.execute(
                "UPDATE sessions SET message_count = ?, tool_call_count = ? WHERE id = ?",
                (inserted, tool_calls_total, session_id),
            )
            return inserted

        return self._execute_write(_do)

    def get_messages(
        self, session_id: str, include_inactive: bool = False
    ) -> List[Dict[str, Any]]:
        """Load messages for a session in insertion order.

        By default only active messages are returned. Pass
        ``include_inactive=True`` to load soft-archived rows (e.g. for
        audit / debug views of compacted history).
        """
        active_clause = "" if include_inactive else " AND active = 1"
        with self._lock:
            cursor = self._conn.execute(
                f"SELECT * FROM messages WHERE session_id = ?{active_clause} ORDER BY id",
                (session_id,),
            )
            rows = cursor.fetchall()
        result = []
        for row in rows:
            msg = dict(row)
            if "content" in msg:
                msg["content"] = self._decode_content(msg["content"])
            if msg.get("tool_calls"):
                try:
                    msg["tool_calls"] = json.loads(msg["tool_calls"])
                except (json.JSONDecodeError, TypeError):
                    logger.warning("Failed to deserialize tool_calls in get_messages, falling back to []")
                    msg["tool_calls"] = []
            result.append(msg)
        return result

    def get_messages_around(
        self,
        session_id: str,
        around_message_id: int,
        window: int = 5,
    ) -> Dict[str, Any]:
        """Load a window of messages anchored on a specific message id.

        Returns a dict with:
          - ``window``: up to ``window`` messages before the anchor, the anchor
            itself, and up to ``window`` messages after, ordered by id ascending.
          - ``messages_before``: count of messages strictly before the anchor
            still in the session (== window unless we hit the start).
          - ``messages_after``: count of messages strictly after the anchor
            still in the session (== window unless we hit the end).

        Used by ``session_search`` for both the discovery shape (anchored on the
        FTS5 match) and the scroll shape (anchored on any message id). The
        ``messages_before`` / ``messages_after`` counts let the caller detect
        session boundaries: when either is less than ``window``, the agent has
        reached one end of the session.

        Returns an empty window when ``around_message_id`` is not a real id in
        ``session_id`` — callers decide how to surface that.
        """
        if window < 0:
            window = 0
        with self._lock:
            # Confirm the anchor exists in this session.
            anchor_exists = self._conn.execute(
                "SELECT 1 FROM messages WHERE id = ? AND session_id = ? LIMIT 1",
                (around_message_id, session_id),
            ).fetchone()
            if not anchor_exists:
                return {"window": [], "messages_before": 0, "messages_after": 0}

            # Two queries: anchor + before (DESC, take window+1), and after
            # (ASC, take window). Final order is id ASC.
            before_rows = self._conn.execute(
                "SELECT * FROM messages "
                "WHERE session_id = ? AND id <= ? "
                "ORDER BY id DESC LIMIT ?",
                (session_id, around_message_id, window + 1),
            ).fetchall()
            after_rows = self._conn.execute(
                "SELECT * FROM messages "
                "WHERE session_id = ? AND id > ? "
                "ORDER BY id ASC LIMIT ?",
                (session_id, around_message_id, window),
            ).fetchall()

        # before_rows is DESC; reverse so it's ASC, then concatenate after_rows.
        rows = list(reversed(before_rows)) + list(after_rows)
        result = []
        for row in rows:
            msg = dict(row)
            if "content" in msg:
                msg["content"] = self._decode_content(msg["content"])
            if msg.get("tool_calls"):
                try:
                    msg["tool_calls"] = json.loads(msg["tool_calls"])
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        "Failed to deserialize tool_calls in get_messages_around, falling back to []"
                    )
                    msg["tool_calls"] = []
            result.append(msg)

        # before_rows includes the anchor itself; subtract 1 for the count of
        # messages strictly before the anchor in the returned slice.
        messages_before = max(0, len(before_rows) - 1)
        messages_after = len(after_rows)
        return {
            "window": result,
            "messages_before": messages_before,
            "messages_after": messages_after,
        }

    def get_anchored_view(
        self,
        session_id: str,
        around_message_id: int,
        window: int = 5,
        bookend: int = 3,
        keep_roles: Optional[Tuple[str, ...]] = ("user", "assistant"),
    ) -> Dict[str, Any]:
        """Return an anchored window plus session bookends.

        Built on top of ``get_messages_around``. Three slices:

          - ``window``: messages immediately surrounding the anchor. Filtered
            to ``keep_roles`` (tool-response noise dropped by default), EXCEPT
            the anchor itself is always preserved regardless of role.
          - ``bookend_start``: first ``bookend`` user/assistant messages of the
            session — but only those whose id is strictly before the window's
            first message id. Empty when the window already overlaps the
            session head. Empty-content messages (tool-call-only assistant
            turns) are skipped so they don't crowd out actual prose openings.
          - ``bookend_end``: last ``bookend`` user/assistant messages of the
            session, same non-overlap rule at the tail.

        Bookends let an FTS5 hit anywhere in a long session yield the goal
        (opening) and the resolution (closing) on a single call — without
        loading the whole transcript.

        Returns ``{"window": [], "messages_before": 0, "messages_after": 0,
        "bookend_start": [], "bookend_end": []}`` when the anchor isn't in
        the session.

        ``keep_roles=None`` disables role filtering (raw window + raw
        bookends).
        """
        if bookend < 0:
            bookend = 0

        # Reuse the primitive — handles anchor-existence, content decoding,
        # tool_calls deserialisation, and boundary counts.
        primitive = self.get_messages_around(
            session_id, around_message_id, window=window
        )
        window_rows = primitive["window"]
        if not window_rows:
            return {
                "window": [],
                "messages_before": 0,
                "messages_after": 0,
                "bookend_start": [],
                "bookend_end": [],
            }

        # Apply role filter to the window, but never drop the anchor itself.
        if keep_roles is not None:
            keep_set = set(keep_roles)
            filtered_window = [
                m for m in window_rows
                if m.get("id") == around_message_id or m.get("role") in keep_set
            ]
        else:
            filtered_window = window_rows

        window_min_id = window_rows[0]["id"]
        window_max_id = window_rows[-1]["id"]

        # Fetch bookends only when there's room outside the window. SQL filters
        # by id range, role, and non-empty content — tool-call-only assistant
        # turns (content='' with tool_calls populated) are excluded so they
        # don't crowd out actual prose openings/closings.
        bookend_start_rows: List[Any] = []
        bookend_end_rows: List[Any] = []
        if bookend > 0:
            with self._lock:
                role_clause = ""
                role_params: list = []
                if keep_roles is not None:
                    role_placeholders = ",".join("?" for _ in keep_roles)
                    role_clause = f" AND role IN ({role_placeholders})"
                    role_params = list(keep_roles)

                bookend_start_rows = self._conn.execute(
                    f"SELECT * FROM messages "
                    f"WHERE session_id = ? AND id < ?{role_clause} "
                    f"AND length(content) > 0 "
                    f"ORDER BY id ASC LIMIT ?",
                    (session_id, window_min_id, *role_params, bookend),
                ).fetchall()

                bookend_end_rows = self._conn.execute(
                    f"SELECT * FROM messages "
                    f"WHERE session_id = ? AND id > ?{role_clause} "
                    f"AND length(content) > 0 "
                    f"ORDER BY id DESC LIMIT ?",
                    (session_id, window_max_id, *role_params, bookend),
                ).fetchall()
                # End rows came back DESC for the LIMIT cap; flip to ASC.
                bookend_end_rows = list(reversed(bookend_end_rows))

        def _hydrate(row) -> Dict[str, Any]:
            msg = dict(row)
            if "content" in msg:
                msg["content"] = self._decode_content(msg["content"])
            if msg.get("tool_calls"):
                try:
                    msg["tool_calls"] = json.loads(msg["tool_calls"])
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        "Failed to deserialize tool_calls in get_anchored_view, falling back to []"
                    )
                    msg["tool_calls"] = []
            return msg

        return {
            "window": filtered_window,
            "messages_before": primitive["messages_before"],
            "messages_after": primitive["messages_after"],
            "bookend_start": [_hydrate(r) for r in bookend_start_rows],
            "bookend_end": [_hydrate(r) for r in bookend_end_rows],
        }

    def resolve_resume_session_id(self, session_id: str) -> str:
        """Redirect a resume target to the descendant session that holds the messages.

        Context compression ends the current session and forks a new child session
        (linked via ``parent_session_id``). The flush cursor is reset, so the
        child is where new messages actually land — the parent ends up with
        ``message_count = 0`` rows unless messages had already been flushed to
        it before compression. See #15000.

        This helper walks ``parent_session_id`` forward from ``session_id`` and
        returns the first descendant in the chain that has at least one message
        row. If the original session already has messages, or no descendant
        has any, the original ``session_id`` is returned unchanged.

        The chain is always walked via the child whose ``started_at`` is
        latest; that matches the single-chain shape that compression creates.
        A depth cap (32) guards against accidental loops in malformed data.
        """
        if not session_id:
            return session_id

        with self._lock:
            # If this session already has messages, nothing to redirect.
            try:
                row = self._conn.execute(
                    "SELECT 1 FROM messages WHERE session_id = ? LIMIT 1",
                    (session_id,),
                ).fetchone()
            except Exception:
                return session_id
            if row is not None:
                return session_id

            # Walk descendants: at each step, pick the most-recently-started
                # child session; stop once we find one with messages.
            current = session_id
            seen = {current}
            for _ in range(32):
                try:
                    child_row = self._conn.execute(
                        "SELECT id FROM sessions "
                        "WHERE parent_session_id = ? "
                        "ORDER BY started_at DESC, id DESC LIMIT 1",
                        (current,),
                    ).fetchone()
                except Exception:
                    return session_id
                if child_row is None:
                    return session_id
                child_id = child_row["id"] if hasattr(child_row, "keys") else child_row[0]
                if not child_id or child_id in seen:
                    return session_id
                seen.add(child_id)
                try:
                    msg_row = self._conn.execute(
                        "SELECT 1 FROM messages WHERE session_id = ? LIMIT 1",
                        (child_id,),
                    ).fetchone()
                except Exception:
                    return session_id
                if msg_row is not None:
                    return child_id
                current = child_id
        return session_id

    def get_messages_as_conversation(
        self, session_id: str, include_ancestors: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Load messages in the OpenAI conversation format (role + content dicts).
        Used by the gateway to restore conversation history.
        """
        session_ids = [session_id]
        if include_ancestors:
            session_ids = self._session_lineage_root_to_tip(session_id)

        with self._lock:
            placeholders = ",".join("?" for _ in session_ids)
            rows = self._conn.execute(
                "SELECT role, content, tool_call_id, tool_calls, tool_name, "
                "finish_reason, reasoning, reasoning_content, reasoning_details, "
                "codex_reasoning_items, codex_message_items, platform_message_id, observed "
                f"FROM messages WHERE session_id IN ({placeholders}) AND active = 1 ORDER BY id",
                tuple(session_ids),
            ).fetchall()

        messages = []
        for row in rows:
            content = self._decode_content(row["content"])
            if row["role"] in {"user", "assistant"} and isinstance(content, str):
                content = sanitize_context(content).strip()
            msg = {"role": row["role"], "content": content}
            if row["tool_call_id"]:
                msg["tool_call_id"] = row["tool_call_id"]
            if row["tool_name"]:
                msg["tool_name"] = row["tool_name"]
            if row["tool_calls"]:
                try:
                    msg["tool_calls"] = json.loads(row["tool_calls"])
                except (json.JSONDecodeError, TypeError):
                    logger.warning("Failed to deserialize tool_calls in conversation replay, falling back to []")
                    msg["tool_calls"] = []
            # Surface the platform-side message id (e.g. yuanbao msg_id,
            # telegram update_id) so platform-specific flows like recall
            # can match by external identifier instead of having to fall
            # back to content-match heuristics.  Exposed as ``message_id``
            # for backward compatibility with the JSONL transcript shape.
            if row["platform_message_id"]:
                msg["message_id"] = row["platform_message_id"]
            if row["observed"]:
                msg["observed"] = True
            # Restore reasoning fields on assistant messages so providers
            # that replay reasoning (OpenRouter, OpenAI, Nous) receive
            # coherent multi-turn reasoning context.
            if row["role"] == "assistant":
                if row["finish_reason"]:
                    msg["finish_reason"] = row["finish_reason"]
                if row["reasoning"]:
                    msg["reasoning"] = row["reasoning"]
                if row["reasoning_content"] is not None:
                    msg["reasoning_content"] = row["reasoning_content"]
                if row["reasoning_details"]:
                    try:
                        msg["reasoning_details"] = json.loads(row["reasoning_details"])
                    except (json.JSONDecodeError, TypeError):
                        logger.warning("Failed to deserialize reasoning_details, falling back to None")
                        msg["reasoning_details"] = None
                if row["codex_reasoning_items"]:
                    try:
                        msg["codex_reasoning_items"] = json.loads(row["codex_reasoning_items"])
                    except (json.JSONDecodeError, TypeError):
                        logger.warning("Failed to deserialize codex_reasoning_items, falling back to None")
                        msg["codex_reasoning_items"] = None
                if row["codex_message_items"]:
                    try:
                        msg["codex_message_items"] = json.loads(row["codex_message_items"])
                    except (json.JSONDecodeError, TypeError):
                        logger.warning("Failed to deserialize codex_message_items, falling back to None")
                        msg["codex_message_items"] = None
            if include_ancestors and self._is_duplicate_replayed_user_message(messages, msg):
                continue
            messages.append(msg)
        return messages

    def _session_lineage_root_to_tip(self, session_id: str) -> List[str]:
        if not session_id:
            return [session_id]

        chain = []
        current = session_id
        seen = set()
        with self._lock:
            for _ in range(100):
                if not current or current in seen:
                    break
                seen.add(current)
                chain.append(current)
                row = self._conn.execute(
                    "SELECT parent_session_id FROM sessions WHERE id = ?",
                    (current,),
                ).fetchone()
                if row is None:
                    break
                current = row["parent_session_id"] if hasattr(row, "keys") else row[0]
        return list(reversed(chain)) or [session_id]

    @staticmethod
    def _is_duplicate_replayed_user_message(messages: List[Dict[str, Any]], msg: Dict[str, Any]) -> bool:
        if msg.get("role") != "user":
            return False
        content = msg.get("content")
        if not isinstance(content, str) or not content:
            return False
        for prev in reversed(messages):
            if prev.get("role") == "user" and prev.get("content") == content:
                return True
            if prev.get("role") == "assistant" and (prev.get("content") or prev.get("tool_calls")):
                return False
        return False

    # =========================================================================
    # Search
    # =========================================================================

    @staticmethod
    def _sanitize_fts5_query(query: str) -> str:
        """Sanitize user input for safe use in FTS5 MATCH queries.

        FTS5 has its own query syntax where characters like ``"``, ``(``, ``)``,
        ``+``, ``*``, ``{``, ``}`` and bare boolean operators (``AND``, ``OR``,
        ``NOT``) have special meaning.  Passing raw user input directly to
        MATCH can cause ``sqlite3.OperationalError``.

        Strategy:
        - Preserve properly paired quoted phrases (``"exact phrase"``)
        - Strip unmatched FTS5-special characters that would cause errors
        - Wrap unquoted hyphenated and dotted terms in quotes so FTS5
          matches them as exact phrases instead of splitting on the
          hyphen/dot (e.g. ``chat-send``, ``P2.2``, ``my-app.config.ts``)
        """
        # Step 1: Extract balanced double-quoted phrases and protect them
        # from further processing via numbered placeholders.
        _quoted_parts: list = []

        def _preserve_quoted(m: re.Match) -> str:
            _quoted_parts.append(m.group(0))
            return f"\x00Q{len(_quoted_parts) - 1}\x00"

        sanitized = re.sub(r'"[^"]*"', _preserve_quoted, query)

        # Step 2: Strip remaining (unmatched) FTS5-special characters
        sanitized = re.sub(r'[+{}()\"^]', " ", sanitized)

        # Step 3: Collapse repeated * (e.g. "***") into a single one,
        # and remove leading * (prefix-only needs at least one char before *)
        sanitized = re.sub(r"\*+", "*", sanitized)
        sanitized = re.sub(r"(^|\s)\*", r"\1", sanitized)

        # Step 4: Remove dangling boolean operators at start/end that would
        # cause syntax errors (e.g. "hello AND" or "OR world")
        sanitized = re.sub(r"(?i)^(AND|OR|NOT)\b\s*", "", sanitized.strip())
        sanitized = re.sub(r"(?i)\s+(AND|OR|NOT)\s*$", "", sanitized.strip())

        # Step 5: Wrap unquoted dotted and/or hyphenated terms in double
        # quotes.  FTS5's tokenizer splits on dots and hyphens, turning
        # ``chat-send`` into ``chat AND send`` and ``P2.2`` into ``p2 AND 2``.
        # Quoting preserves phrase semantics.  A single pass avoids the
        # double-quoting bug that would occur if dotted, hyphenated and underscored
        # patterns were applied sequentially (e.g. ``my-app.config``).
        sanitized = re.sub(r"\b(\w+(?:[._-]\w+)+)\b", r'"\1"', sanitized)

        # Step 6: Restore preserved quoted phrases
        for i, quoted in enumerate(_quoted_parts):
            sanitized = sanitized.replace(f"\x00Q{i}\x00", quoted)

        return sanitized.strip()


    @staticmethod
    def _is_cjk_codepoint(cp: int) -> bool:
        return (0x4E00 <= cp <= 0x9FFF or    # CJK Unified Ideographs
                0x3400 <= cp <= 0x4DBF or    # CJK Extension A
                0x20000 <= cp <= 0x2A6DF or  # CJK Extension B
                0x3000 <= cp <= 0x303F or    # CJK Symbols
                0x3040 <= cp <= 0x309F or    # Hiragana
                0x30A0 <= cp <= 0x30FF or    # Katakana
                0xAC00 <= cp <= 0xD7AF)      # Hangul Syllables

    @staticmethod
    def _contains_cjk(text: str) -> bool:
        """Check if text contains CJK (Chinese, Japanese, Korean) characters."""
        for ch in text:
            cp = ord(ch)
            if (0x4E00 <= cp <= 0x9FFF or    # CJK Unified Ideographs
                0x3400 <= cp <= 0x4DBF or    # CJK Extension A
                0x20000 <= cp <= 0x2A6DF or  # CJK Extension B
                0x3000 <= cp <= 0x303F or    # CJK Symbols
                0x3040 <= cp <= 0x309F or    # Hiragana
                0x30A0 <= cp <= 0x30FF or    # Katakana
                0xAC00 <= cp <= 0xD7AF):     # Hangul Syllables
                return True
        return False

    @classmethod
    def _count_cjk(cls, text: str) -> int:
        """Count CJK characters in text."""
        return sum(1 for ch in text if cls._is_cjk_codepoint(ord(ch)))

    def search_messages(
        self,
        query: str,
        source_filter: List[str] = None,
        exclude_sources: List[str] = None,
        role_filter: List[str] = None,
        limit: int = 20,
        offset: int = 0,
        sort: str = None,
        include_inactive: bool = False,
        include_content: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Full-text search across session messages using FTS5.

        Supports FTS5 query syntax:
          - Simple keywords: "docker deployment"
          - Phrases: '"exact phrase"'
          - Boolean: "docker OR kubernetes", "python NOT java"
          - Prefix: "deploy*"

        Returns matching messages with session metadata, content snippet,
        and surrounding context (1 message before and after the match).

        ``sort`` controls temporal ordering:
          - ``None`` (default): FTS5 BM25 relevance only. Time-neutral.
          - ``"newest"``: order by message timestamp DESC, then by rank.
          - ``"oldest"``: order by message timestamp ASC, then by rank.

        The short-CJK LIKE fallback already orders by timestamp DESC and
        ignores ``sort``. The trigram CJK path honours ``sort`` like the main
        FTS5 path.

        Rewound (``active=0``, ``compacted=0``) rows are excluded by default —
        the user took those back. Compaction-archived rows (``active=0``,
        ``compacted=1``) ARE included by default: they were summarized away from
        the live context but remain part of the conversation's record, so the
        pre-compaction transcript stays discoverable after in-place compaction
        (#38763). Pass ``include_inactive=True`` to search every row regardless.
        """
        if not self._fts_enabled:
            return []

        if not query or not query.strip():
            return []

        query = self._sanitize_fts5_query(query)
        if not query:
            return []

        # Normalise sort. Anything not in the allowed set falls back to None
        # (FTS5 rank-only) so callers can pass through user input without
        # validation.
        if isinstance(sort, str):
            sort_norm = sort.strip().lower()
            if sort_norm not in ("newest", "oldest"):
                sort_norm = None
        else:
            sort_norm = None

        # ORDER BY shared across the main FTS5 path and trigram CJK path.
        # With sort set, timestamp is primary and rank is the tiebreaker.
        if sort_norm == "newest":
            order_by_sql = "ORDER BY m.timestamp DESC, rank"
        elif sort_norm == "oldest":
            order_by_sql = "ORDER BY m.timestamp ASC, rank"
        else:
            order_by_sql = "ORDER BY rank"

        # Build WHERE clauses dynamically
        where_clauses = ["messages_fts MATCH ?"]
        params: list = [query]
        if not include_inactive:
            # Live rows (active=1) AND compaction-archived rows (compacted=1)
            # are discoverable; only rewind/undo rows (active=0, compacted=0)
            # are hidden. See archive_and_compact() / #38763.
            where_clauses.append("(m.active = 1 OR m.compacted = 1)")

        if source_filter is not None:
            source_placeholders = ",".join("?" for _ in source_filter)
            where_clauses.append(f"s.source IN ({source_placeholders})")
            params.extend(source_filter)

        if exclude_sources is not None:
            exclude_placeholders = ",".join("?" for _ in exclude_sources)
            where_clauses.append(f"s.source NOT IN ({exclude_placeholders})")
            params.extend(exclude_sources)

        if role_filter:
            role_placeholders = ",".join("?" for _ in role_filter)
            where_clauses.append(f"m.role IN ({role_placeholders})")
            params.extend(role_filter)

        where_sql = " AND ".join(where_clauses)
        params.extend([limit, offset])

        sql = f"""
            SELECT
                m.id,
                m.session_id,
                m.role,
                snippet(messages_fts, 0, '>>>', '<<<', '...', 40) AS snippet,
                m.content,
                m.timestamp,
                m.tool_name,
                s.source,
                s.model,
                s.started_at AS session_started
            FROM messages_fts
            JOIN messages m ON m.id = messages_fts.rowid
            JOIN sessions s ON s.id = m.session_id
            WHERE {where_sql}
            {order_by_sql}
            LIMIT ? OFFSET ?
        """

        # CJK queries bypass the unicode61 FTS5 table.  The default tokenizer
        # splits CJK characters into individual tokens, so "大别山项目" becomes
        # "大 AND 别 AND 山 AND 项 AND 目" — producing false positives and
        # missing exact phrase matches.
        #
        # For queries with 3+ CJK characters, we use the trigram FTS5 table
        # (indexed substring matching with ranking and snippets).  For shorter
        # CJK queries (1-2 chars), trigram can't match (it needs ≥9 UTF-8
        # bytes = 3 CJK chars), so we fall back to LIKE.
        is_cjk = self._contains_cjk(query)
        if is_cjk:
            raw_query = query.strip('"').strip()
            cjk_count = self._count_cjk(raw_query)

            # Per-token CJK length check (#20494): trigram needs >=3 CJK chars
            # per token. A query like "广西 OR 桂林 OR 漓江" has cjk_count=6
            # (>=3) but each individual token is only 2 chars — trigram returns 0.
            # Route to LIKE when any non-operator CJK token is <3 CJK chars.
            _tokens_for_check = [
                t for t in raw_query.split()
                if t.upper() not in {"AND", "OR", "NOT"} and self._contains_cjk(t)
            ]
            _any_short_cjk = any(
                self._count_cjk(t) < 3 for t in _tokens_for_check
            )

            if cjk_count >= 3 and not _any_short_cjk:
                # Trigram FTS5 path — quote each non-operator token to handle
                # FTS5 special chars (%, *, etc.) while preserving boolean
                # operators (AND, OR, NOT) for multi-term queries.
                tokens = raw_query.split()
                parts = []
                for tok in tokens:
                    if tok.upper() in {"AND", "OR", "NOT"}:
                        parts.append(tok)
                    else:
                        parts.append('"' + tok.replace('"', '""') + '"')
                trigram_query = " ".join(parts)
                tri_where = ["messages_fts_trigram MATCH ?"]
                tri_params: list = [trigram_query]
                if not include_inactive:
                    tri_where.append("(m.active = 1 OR m.compacted = 1)")
                if source_filter is not None:
                    tri_where.append(f"s.source IN ({','.join('?' for _ in source_filter)})")
                    tri_params.extend(source_filter)
                if exclude_sources is not None:
                    tri_where.append(f"s.source NOT IN ({','.join('?' for _ in exclude_sources)})")
                    tri_params.extend(exclude_sources)
                if role_filter:
                    tri_where.append(f"m.role IN ({','.join('?' for _ in role_filter)})")
                    tri_params.extend(role_filter)
                tri_sql = f"""
                    SELECT
                        m.id,
                        m.session_id,
                        m.role,
                        snippet(messages_fts_trigram, 0, '>>>', '<<<', '...', 40) AS snippet,
                        m.content,
                        m.timestamp,
                        m.tool_name,
                        s.source,
                        s.model,
                        s.started_at AS session_started
                    FROM messages_fts_trigram
                    JOIN messages m ON m.id = messages_fts_trigram.rowid
                    JOIN sessions s ON s.id = m.session_id
                    WHERE {' AND '.join(tri_where)}
                    {order_by_sql}
                    LIMIT ? OFFSET ?
                """
                tri_params.extend([limit, offset])
                with self._lock:
                    try:
                        tri_cursor = self._conn.execute(tri_sql, tri_params)
                    except sqlite3.OperationalError:
                        matches = []
                    else:
                        matches = [dict(row) for row in tri_cursor.fetchall()]
            else:
                # Short / mixed CJK query: trigram cannot match tokens with
                # <3 CJK chars. Fall back to LIKE substring search.
                # For multi-token OR queries (e.g. "广西 OR 桂林 OR 漓江"),
                # build one LIKE condition per non-operator token so each term
                # is matched independently (#20494).
                non_op_tokens = [
                    t for t in raw_query.split()
                    if t.upper() not in {"AND", "OR", "NOT"}
                ] or [raw_query]
                token_clauses = []
                like_params: list = []
                for tok in non_op_tokens:
                    esc = tok.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    token_clauses.append(
                        "(m.content LIKE ? ESCAPE '\\' OR m.tool_name LIKE ? ESCAPE '\\' OR m.tool_calls LIKE ? ESCAPE '\\')"
                    )
                    like_params += [f"%{esc}%", f"%{esc}%", f"%{esc}%"]
                like_where = [f"({' OR '.join(token_clauses)})"]
                if source_filter is not None:
                    like_where.append(f"s.source IN ({','.join('?' for _ in source_filter)})")
                    like_params.extend(source_filter)
                if exclude_sources is not None:
                    like_where.append(f"s.source NOT IN ({','.join('?' for _ in exclude_sources)})")
                    like_params.extend(exclude_sources)
                if role_filter:
                    like_where.append(f"m.role IN ({','.join('?' for _ in role_filter)})")
                    like_params.extend(role_filter)
                like_sql = f"""
                    SELECT m.id, m.session_id, m.role,
                           substr(m.content,
                                  max(1, instr(m.content, ?) - 40),
                                  120) AS snippet,
                           m.content, m.timestamp, m.tool_name,
                           s.source, s.model, s.started_at AS session_started
                    FROM messages m
                    JOIN sessions s ON s.id = m.session_id
                    WHERE {' AND '.join(like_where)}
                    ORDER BY m.timestamp DESC
                    LIMIT ? OFFSET ?
                """
                like_params.extend([limit, offset])
                # instr() for snippet uses first search token
                like_params = [non_op_tokens[0]] + like_params
                with self._lock:
                    like_cursor = self._conn.execute(like_sql, like_params)
                    matches = [dict(row) for row in like_cursor.fetchall()]
        else:
            with self._lock:
                try:
                    cursor = self._conn.execute(sql, params)
                except sqlite3.OperationalError:
                    # FTS5 query syntax error despite sanitization — return empty
                    return []
                else:
                    matches = [dict(row) for row in cursor.fetchall()]

        # Add surrounding context (1 message before + after each match).
        # Done outside the lock so we don't hold it across N sequential queries.
        for match in matches:
            try:
                with self._lock:
                    ctx_cursor = self._conn.execute(
                        """WITH target AS (
                               SELECT session_id, timestamp, id
                               FROM messages
                               WHERE id = ?
                           )
                           SELECT role, content
                           FROM (
                               SELECT m.id, m.timestamp, m.role, m.content
                               FROM messages m
                               JOIN target t ON t.session_id = m.session_id
                               WHERE (m.timestamp < t.timestamp)
                                  OR (m.timestamp = t.timestamp AND m.id < t.id)
                               ORDER BY m.timestamp DESC, m.id DESC
                               LIMIT 1
                           )
                           UNION ALL
                           SELECT role, content
                           FROM messages
                           WHERE id = ?
                           UNION ALL
                           SELECT role, content
                           FROM (
                               SELECT m.id, m.timestamp, m.role, m.content
                               FROM messages m
                               JOIN target t ON t.session_id = m.session_id
                               WHERE (m.timestamp > t.timestamp)
                                  OR (m.timestamp = t.timestamp AND m.id > t.id)
                               ORDER BY m.timestamp ASC, m.id ASC
                               LIMIT 1
                           )""",
                        (match["id"], match["id"]),
                    )
                    context_msgs = []
                    for r in ctx_cursor.fetchall():
                        raw = r["content"]
                        decoded = self._decode_content(raw)
                        # Multimodal context: render a compact text-only
                        # summary for search previews.
                        if isinstance(decoded, list):
                            text_parts = [
                                p.get("text", "") for p in decoded
                                if isinstance(p, dict) and p.get("type") == "text"
                            ]
                            text = " ".join(t for t in text_parts if t).strip()
                            preview = text or "[multimodal content]"
                        elif isinstance(decoded, str):
                            preview = decoded
                        else:
                            preview = ""
                        context_msgs.append(
                            {"role": r["role"], "content": preview[:200]}
                        )
                match["context"] = context_msgs
            except Exception:
                match["context"] = []

        # Remove full content from result unless explicitly requested.
        # Default: snippet only (saves tokens, backward compatible).
        # include_content=True: keep full content (for eval / memory adapters
        # that need complete text, not 40-token FTS5 snippets).
        if not include_content:
            for match in matches:
                match.pop("content", None)

        return matches

    def search_sessions(
        self,
        source: str = None,
        limit: int = 20,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """List sessions, optionally filtered by source.

        Returns rows enriched with a computed ``last_active`` column (latest
        message timestamp for the session, falling back to ``started_at``),
        ordered by most-recently-used first.
        """
        select_with_last_active = (
            "SELECT s.*, COALESCE(m.last_active, s.started_at) AS last_active "
            "FROM sessions s "
            "LEFT JOIN ("
            "SELECT session_id, MAX(timestamp) AS last_active "
            "FROM messages GROUP BY session_id"
            ") m ON m.session_id = s.id "
        )
        with self._lock:
            if source:
                cursor = self._conn.execute(
                    f"{select_with_last_active}"
                    "WHERE s.source = ? "
                    "ORDER BY last_active DESC, s.started_at DESC, s.id DESC LIMIT ? OFFSET ?",
                    (source, limit, offset),
                )
            else:
                cursor = self._conn.execute(
                    f"{select_with_last_active}"
                    "ORDER BY last_active DESC, s.started_at DESC, s.id DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                )
            return [dict(row) for row in cursor.fetchall()]

    # =========================================================================
    # Utility
    # =========================================================================

    def session_count(self, source: str = None) -> int:
        """Count sessions, optionally filtered by source."""
        with self._lock:
            if source:
                cursor = self._conn.execute(
                    "SELECT COUNT(*) FROM sessions WHERE source = ?", (source,)
                )
            else:
                cursor = self._conn.execute("SELECT COUNT(*) FROM sessions")
            return cursor.fetchone()[0]

    def message_count(self, session_id: str = None) -> int:
        """Count messages, optionally for a specific session."""
        with self._lock:
            if session_id:
                cursor = self._conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE session_id = ? AND active = 1", (session_id,)
                )
            else:
                cursor = self._conn.execute("SELECT COUNT(*) FROM messages WHERE active = 1")
            return cursor.fetchone()[0]

    # =========================================================================
    # Export and cleanup
    # =========================================================================

    def export_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Export a single session with all its messages as a dict."""
        session = self.get_session(session_id)
        if not session:
            return None
        messages = self.get_messages(session_id)
        return {**session, "messages": messages}

    def export_all(self, source: str = None) -> List[Dict[str, Any]]:
        """
        Export all sessions (with messages) as a list of dicts.
        Suitable for writing to a JSONL file for backup/analysis.
        """
        sessions = self.search_sessions(source=source, limit=100000)
        results = []
        for session in sessions:
            messages = self.get_messages(session["id"])
            results.append({**session, "messages": messages})
        return results

    def clear_messages(self, session_id: str) -> None:
        """Delete all messages for a session and reset its counters."""
        def _do(conn):
            conn.execute(
                "DELETE FROM messages WHERE session_id = ?", (session_id,)
            )
            conn.execute(
                "UPDATE sessions SET message_count = 0, tool_call_count = 0 WHERE id = ?",
                (session_id,),
            )
        self._execute_write(_do)

    @staticmethod
    def _remove_session_files(sessions_dir: Optional[Path], session_id: str) -> None:
        """Remove on-disk transcript files for a session.

        Cleans up ``{session_id}.json``, ``{session_id}.jsonl``, and any
        ``request_dump_{session_id}_*.json`` files left by the gateway.
        Silently skips files that don't exist and swallows OSError so a
        filesystem hiccup never blocks a DB operation.
        """
        if sessions_dir is None:
            return
        for suffix in (".json", ".jsonl"):
            p = sessions_dir / f"{session_id}{suffix}"
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        # request_dump files use session_id as a prefix component
        try:
            for p in sessions_dir.glob(f"request_dump_{session_id}_*.json"):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def delete_session(
        self,
        session_id: str,
        sessions_dir: Optional[Path] = None,
    ) -> bool:
        """Delete a session and all its messages.

        Child sessions are orphaned (parent_session_id set to NULL) rather
        than cascade-deleted, so they remain accessible independently.
        When *sessions_dir* is provided, also removes on-disk transcript
        files (``.json`` / ``.jsonl`` / ``request_dump_*``) for the deleted
        session. Returns True if the session was found and deleted.
        """
        def _do(conn):
            cursor = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE id = ?", (session_id,)
            )
            if cursor.fetchone()[0] == 0:
                return False
            # Orphan child sessions so FK constraint is satisfied
            conn.execute(
                "UPDATE sessions SET parent_session_id = NULL "
                "WHERE parent_session_id = ?",
                (session_id,),
            )
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            return True

        deleted = self._execute_write(_do)
        if deleted:
            self._remove_session_files(sessions_dir, session_id)
        return deleted

    def bulk_delete_sessions(self, ids: List[str]) -> int:
        """Batch-delete sessions and cascade their messages/gui_messages.

        Child sessions are orphaned (parent_session_id set to NULL) rather
        than cascade-deleted, mirroring :meth:`delete_session`.  Returns the
        number of session rows actually deleted.  Safe to call with an empty
        list (returns 0, no-op).
        """
        if not ids:
            return 0
        ids = [str(i) for i in ids]
        placeholders = ",".join("?" for _ in ids)

        def _do(conn):
            # Orphan child sessions so the FK / NOT-IN self-reference stays valid
            conn.execute(
                f"UPDATE sessions SET parent_session_id = NULL "
                f"WHERE parent_session_id IN ({placeholders})",
                ids,
            )
            conn.execute(f"DELETE FROM messages WHERE session_id IN ({placeholders})", ids)
            # gui_messages 表由 web_server 侧创建，可能不存在于纯 CLI 运行时；
            # 用 try/except 兜底，避免批量删除因缺表而失败。
            try:
                conn.execute(
                    f"DELETE FROM gui_messages WHERE session_id IN ({placeholders})", ids
                )
            except Exception:
                pass
            cursor = conn.execute(
                f"DELETE FROM sessions WHERE id IN ({placeholders})", ids
            )
            return cursor.rowcount

        return self._execute_write(_do) or 0

    def prune_sessions(
        self,
        older_than_days: int = 90,
        source: str = None,
        sessions_dir: Optional[Path] = None,
    ) -> int:
        """Delete sessions older than N days. Returns count of deleted sessions.

        Only prunes ended sessions (not active ones).  Child sessions outside
        the prune window are orphaned (parent_session_id set to NULL) rather
        than cascade-deleted.  When *sessions_dir* is provided, also removes
        on-disk transcript files (``.json`` / ``.jsonl`` /
        ``request_dump_*``) for every pruned session, outside the DB
        transaction.
        """
        cutoff = time.time() - (older_than_days * 86400)
        removed_ids: list[str] = []

        def _do(conn):
            if source:
                cursor = conn.execute(
                    """SELECT id FROM sessions
                       WHERE started_at < ? AND ended_at IS NOT NULL AND source = ?""",
                    (cutoff, source),
                )
            else:
                cursor = conn.execute(
                    "SELECT id FROM sessions WHERE started_at < ? AND ended_at IS NOT NULL",
                    (cutoff,),
                )
            session_ids = {row["id"] for row in cursor.fetchall()}

            if not session_ids:
                return 0

            # Orphan any sessions whose parent is about to be deleted
            placeholders = ",".join("?" * len(session_ids))
            conn.execute(
                f"UPDATE sessions SET parent_session_id = NULL "
                f"WHERE parent_session_id IN ({placeholders})",
                list(session_ids),
            )

            for sid in session_ids:
                conn.execute("DELETE FROM messages WHERE session_id = ?", (sid,))
                conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
                removed_ids.append(sid)
            return len(session_ids)

        count = self._execute_write(_do)
        # Clean up on-disk files outside the DB transaction
        for sid in removed_ids:
            self._remove_session_files(sessions_dir, sid)
        return count

    # ── Meta key/value (for scheduler bookkeeping) ──

    def get_meta(self, key: str) -> Optional[str]:
        """Read a value from the state_meta key/value store."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM state_meta WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return None
        return row["value"] if isinstance(row, sqlite3.Row) else row[0]

    def set_meta(self, key: str, value: str) -> None:
        """Write a value to the state_meta key/value store."""
        def _do(conn):
            conn.execute(
                "INSERT INTO state_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        self._execute_write(_do)

    def apply_telegram_topic_migration(self) -> None:
        """Create Telegram DM topic-mode tables on explicit /topic opt-in.

        This migration is deliberately not part of automatic SessionDB startup
        reconciliation. Operators must be able to upgrade Vermes, keep the old
        Telegram bot behavior running, and only mutate topic-mode state when the
        user executes /topic to opt into the feature.

        Schema versions:
          v1 — initial shape (no ON DELETE CASCADE on session_id FK)
          v2 — session_id FK gets ON DELETE CASCADE so session pruning
               automatically clears bindings.
        """
        def _do(conn):
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS telegram_dm_topic_mode (
                    chat_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    activated_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    has_topics_enabled INTEGER,
                    allows_users_to_create_topics INTEGER,
                    capability_checked_at REAL,
                    intro_message_id TEXT,
                    pinned_message_id TEXT
                );

                CREATE TABLE IF NOT EXISTS telegram_dm_topic_bindings (
                    chat_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    managed_mode TEXT NOT NULL DEFAULT 'auto',
                    linked_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (chat_id, thread_id)
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_telegram_dm_topic_bindings_session
                ON telegram_dm_topic_bindings(session_id);

                CREATE INDEX IF NOT EXISTS idx_telegram_dm_topic_bindings_user
                ON telegram_dm_topic_bindings(user_id, chat_id);
                """
            )

            # v1 → v2: rebuild telegram_dm_topic_bindings if its session_id FK
            # lacks ON DELETE CASCADE. SQLite can't ALTER a foreign key, so we
            # rebuild the table. Only runs once per DB (version gate).
            current = conn.execute(
                "SELECT value FROM state_meta WHERE key = ?",
                ("telegram_dm_topic_schema_version",),
            ).fetchone()
            current_version = int(current[0]) if current and str(current[0]).isdigit() else 0
            if current_version < 2:
                fk_rows = conn.execute(
                    "PRAGMA foreign_key_list('telegram_dm_topic_bindings')"
                ).fetchall()
                needs_rebuild = any(
                    row[2] == "sessions" and (row[6] or "") != "CASCADE"
                    for row in fk_rows
                )
                if needs_rebuild:
                    conn.executescript(
                        """
                        CREATE TABLE telegram_dm_topic_bindings_new (
                            chat_id TEXT NOT NULL,
                            thread_id TEXT NOT NULL,
                            user_id TEXT NOT NULL,
                            session_key TEXT NOT NULL,
                            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                            managed_mode TEXT NOT NULL DEFAULT 'auto',
                            linked_at REAL NOT NULL,
                            updated_at REAL NOT NULL,
                            PRIMARY KEY (chat_id, thread_id)
                        );
                        INSERT INTO telegram_dm_topic_bindings_new
                            SELECT chat_id, thread_id, user_id, session_key,
                                   session_id, managed_mode, linked_at, updated_at
                            FROM telegram_dm_topic_bindings;
                        DROP TABLE telegram_dm_topic_bindings;
                        ALTER TABLE telegram_dm_topic_bindings_new
                            RENAME TO telegram_dm_topic_bindings;
                        CREATE UNIQUE INDEX idx_telegram_dm_topic_bindings_session
                            ON telegram_dm_topic_bindings(session_id);
                        CREATE INDEX idx_telegram_dm_topic_bindings_user
                            ON telegram_dm_topic_bindings(user_id, chat_id);
                        """
                    )

            conn.execute(
                "INSERT INTO state_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("telegram_dm_topic_schema_version", "2"),
            )
        self._execute_write(_do)

    def enable_telegram_topic_mode(
        self,
        *,
        chat_id: str,
        user_id: str,
        has_topics_enabled: Optional[bool] = None,
        allows_users_to_create_topics: Optional[bool] = None,
    ) -> None:
        """Enable Telegram DM topic mode for one private chat/user.

        This method intentionally owns the explicit topic migration. Ordinary
        SessionDB startup must not create these side tables.
        """
        self.apply_telegram_topic_migration()
        now = time.time()

        def _to_int(value: Optional[bool]) -> Optional[int]:
            if value is None:
                return None
            return 1 if value else 0

        def _do(conn):
            conn.execute(
                """
                INSERT INTO telegram_dm_topic_mode (
                    chat_id, user_id, enabled, activated_at, updated_at,
                    has_topics_enabled, allows_users_to_create_topics,
                    capability_checked_at
                ) VALUES (?, ?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    user_id = excluded.user_id,
                    enabled = 1,
                    updated_at = excluded.updated_at,
                    has_topics_enabled = excluded.has_topics_enabled,
                    allows_users_to_create_topics = excluded.allows_users_to_create_topics,
                    capability_checked_at = excluded.capability_checked_at
                """,
                (
                    str(chat_id),
                    str(user_id),
                    now,
                    now,
                    _to_int(has_topics_enabled),
                    _to_int(allows_users_to_create_topics),
                    now,
                ),
            )
        self._execute_write(_do)

    def disable_telegram_topic_mode(
        self,
        *,
        chat_id: str,
        clear_bindings: bool = True,
    ) -> None:
        """Disable Telegram DM topic mode for one private chat.

        When ``clear_bindings`` is True (default) the (chat_id, thread_id)
        bindings for this chat are also cleared so re-enabling later
        starts from a clean slate. Set to False if the operator wants to
        preserve bindings for a later re-enable.

        Never creates the topic-mode tables from scratch; if they don't
        exist there is nothing to disable and the call is a no-op.
        """
        def _do(conn):
            try:
                conn.execute(
                    "UPDATE telegram_dm_topic_mode SET enabled = 0, updated_at = ? "
                    "WHERE chat_id = ?",
                    (time.time(), str(chat_id)),
                )
                if clear_bindings:
                    conn.execute(
                        "DELETE FROM telegram_dm_topic_bindings WHERE chat_id = ?",
                        (str(chat_id),),
                    )
            except sqlite3.OperationalError:
                # Tables don't exist yet — nothing to disable.
                return
        self._execute_write(_do)

    def is_telegram_topic_mode_enabled(self, *, chat_id: str, user_id: str) -> bool:
        """Return whether Telegram DM topic mode is enabled for this chat/user."""
        with self._lock:
            try:
                row = self._conn.execute(
                    """
                    SELECT enabled FROM telegram_dm_topic_mode
                    WHERE chat_id = ? AND user_id = ?
                    """,
                    (str(chat_id), str(user_id)),
                ).fetchone()
            except sqlite3.OperationalError:
                return False
        if row is None:
            return False
        enabled = row["enabled"] if isinstance(row, sqlite3.Row) else row[0]
        return bool(enabled)

    def get_telegram_topic_binding(
        self,
        *,
        chat_id: str,
        thread_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Return the session binding for a Telegram DM topic, if present."""
        with self._lock:
            try:
                row = self._conn.execute(
                    """
                    SELECT * FROM telegram_dm_topic_bindings
                    WHERE chat_id = ? AND thread_id = ?
                    """,
                    (str(chat_id), str(thread_id)),
                ).fetchone()
            except sqlite3.OperationalError:
                return None
        return dict(row) if row else None

    def list_telegram_topic_bindings_for_chat(
        self,
        *,
        chat_id: str,
    ) -> List[Dict[str, Any]]:
        """All Telegram DM topic bindings for one chat, newest first.

        Read-only; returns [] if the bindings table doesn't exist yet
        (does not trigger the topic-mode migration).
        """
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT * FROM telegram_dm_topic_bindings "
                    "WHERE chat_id = ? ORDER BY updated_at DESC",
                    (str(chat_id),),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        return [dict(row) for row in rows]

    def get_telegram_topic_binding_by_session(
        self,
        *,
        session_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Return the Telegram DM topic binding for a given session_id, if present.

        Uses the UNIQUE INDEX on telegram_dm_topic_bindings(session_id) for an
        efficient reverse lookup. Returns None when the session has no binding or
        the table does not exist yet.
        """
        with self._lock:
            try:
                row = self._conn.execute(
                    """
                    SELECT * FROM telegram_dm_topic_bindings
                    WHERE session_id = ?
                    """,
                    (str(session_id),),
                ).fetchone()
            except sqlite3.OperationalError:
                return None
        return dict(row) if row else None

    def bind_telegram_topic(
        self,
        *,
        chat_id: str,
        thread_id: str,
        user_id: str,
        session_key: str,
        session_id: str,
        managed_mode: str = "auto",
    ) -> None:
        """Bind one Telegram DM topic thread to one Vermes session.

        A Vermes session may only be linked to one Telegram topic in MVP.
        Rebinding the same topic to the same session is idempotent; trying to
        link the same session to a different topic raises ValueError.
        """
        self.apply_telegram_topic_migration()
        now = time.time()
        chat_id = str(chat_id)
        thread_id = str(thread_id)
        user_id = str(user_id)
        session_key = str(session_key)
        session_id = str(session_id)

        def _do(conn):
            existing_session = conn.execute(
                """
                SELECT chat_id, thread_id FROM telegram_dm_topic_bindings
                WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            if existing_session is not None:
                linked_chat = existing_session["chat_id"] if isinstance(existing_session, sqlite3.Row) else existing_session[0]
                linked_thread = existing_session["thread_id"] if isinstance(existing_session, sqlite3.Row) else existing_session[1]
                if str(linked_chat) != chat_id or str(linked_thread) != thread_id:
                    raise ValueError("session is already linked to another Telegram topic")

            conn.execute(
                """
                INSERT INTO telegram_dm_topic_bindings (
                    chat_id, thread_id, user_id, session_key, session_id,
                    managed_mode, linked_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, thread_id) DO UPDATE SET
                    user_id = excluded.user_id,
                    session_key = excluded.session_key,
                    session_id = excluded.session_id,
                    managed_mode = excluded.managed_mode,
                    updated_at = excluded.updated_at
                """,
                (
                    chat_id,
                    thread_id,
                    user_id,
                    session_key,
                    session_id,
                    managed_mode,
                    now,
                    now,
                ),
            )
        self._execute_write(_do)

    def is_telegram_session_linked_to_topic(self, *, session_id: str) -> bool:
        """Return True if a Vermes session is already bound to any Telegram DM topic.

        Read-only: does NOT trigger the telegram-topic migration. If the
        topic-mode tables have not been created yet (i.e. nobody has run
        ``/topic`` in this profile), the session is by definition unbound
        and we return False.
        """
        with self._lock:
            try:
                row = self._conn.execute(
                    """
                    SELECT 1 FROM telegram_dm_topic_bindings
                    WHERE session_id = ?
                    LIMIT 1
                    """,
                    (str(session_id),),
                ).fetchone()
            except sqlite3.OperationalError:
                return False
        return row is not None

    def list_unlinked_telegram_sessions_for_user(
        self,
        *,
        chat_id: str,
        user_id: str,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """List previous Telegram sessions for this user that are not bound to a topic.

        Read-only: does NOT trigger the telegram-topic migration. If the
        topic-mode tables are absent, fall back to a simpler query that
        just returns this user's Telegram sessions — there can't be any
        bindings yet.
        """
        with self._lock:
            try:
                rows = self._conn.execute(
                    """
                    SELECT s.*,
                        COALESCE(
                            (SELECT SUBSTR(REPLACE(REPLACE(m.content, X'0A', ' '), X'0D', ' '), 1, 63)
                             FROM messages m
                             WHERE m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
                             ORDER BY m.timestamp, m.id LIMIT 1),
                            ''
                        ) AS _preview_raw,
                        COALESCE(
                            (SELECT MAX(m2.timestamp) FROM messages m2 WHERE m2.session_id = s.id),
                            s.started_at
                        ) AS last_active
                    FROM sessions s
                    WHERE s.source = 'telegram'
                      AND s.user_id = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM telegram_dm_topic_bindings b
                          WHERE b.session_id = s.id
                      )
                    ORDER BY last_active DESC, s.started_at DESC
                    LIMIT ?
                    """,
                    (str(user_id), int(limit)),
                ).fetchall()
            except sqlite3.OperationalError:
                # telegram_dm_topic_bindings doesn't exist yet — no bindings
                # means every telegram session for this user is "unlinked".
                rows = self._conn.execute(
                    """
                    SELECT s.*,
                        COALESCE(
                            (SELECT SUBSTR(REPLACE(REPLACE(m.content, X'0A', ' '), X'0D', ' '), 1, 63)
                             FROM messages m
                             WHERE m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
                             ORDER BY m.timestamp, m.id LIMIT 1),
                            ''
                        ) AS _preview_raw,
                        COALESCE(
                            (SELECT MAX(m2.timestamp) FROM messages m2 WHERE m2.session_id = s.id),
                            s.started_at
                        ) AS last_active
                    FROM sessions s
                    WHERE s.source = 'telegram'
                      AND s.user_id = ?
                    ORDER BY last_active DESC, s.started_at DESC
                    LIMIT ?
                    """,
                    (str(user_id), int(limit)),
                ).fetchall()

        sessions: List[Dict[str, Any]] = []
        for row in rows:
            session = dict(row)
            raw = str(session.pop("_preview_raw", "") or "").strip()
            session["preview"] = raw[:60] + ("..." if len(raw) > 60 else "") if raw else ""
            sessions.append(session)
        return sessions

    # ── Space reclamation ──

    # FTS5 virtual tables whose b-tree segments we merge on optimize. The
    # trigram table is created lazily / may be disabled, so we probe before
    # touching it (see optimize_fts).
    _FTS_TABLES = ("messages_fts", "messages_fts_trigram")

    def _fts_table_exists(self, name: str) -> bool:
        """True if an FTS5 virtual table is queryable in this DB."""
        try:
            self._conn.execute(f"SELECT 1 FROM {name} LIMIT 0")
            return True
        except sqlite3.OperationalError:
            return False

    def optimize_fts(self) -> int:
        """Merge fragmented FTS5 b-tree segments into one per index.

        FTS5 indexes grow as a series of incremental segments — one per
        ``INSERT`` batch driven by the message triggers. Over tens of
        thousands of messages these segments accumulate, which both bloats
        the ``*_data`` shadow tables and slows ``MATCH`` queries that must
        scan every segment. The special ``'optimize'`` command rewrites each
        index as a single merged segment.

        This is purely a maintenance operation — it changes neither search
        results nor ``snippet()`` output, only on-disk layout and query
        speed. It is complementary to VACUUM: ``optimize`` compacts the FTS
        index internally, then VACUUM returns the freed pages to the OS.

        Skips any FTS table that does not exist (e.g. the trigram index when
        disabled via ``VERMES_DISABLE_FTS_TRIGRAM`` or not yet created), so
        it is safe to call unconditionally.

        Returns the number of FTS indexes that were optimized.
        """
        optimized = 0
        with self._lock:
            for tbl in self._FTS_TABLES:
                if not self._fts_table_exists(tbl):
                    continue
                try:
                    # The column name in the INSERT must match the table name
                    # for FTS5 special commands.
                    self._conn.execute(
                        f"INSERT INTO {tbl}({tbl}) VALUES('optimize')"
                    )
                    optimized += 1
                except sqlite3.OperationalError as exc:
                    logger.warning(
                        "FTS optimize failed for %s: %s", tbl, exc
                    )
        return optimized

    def vacuum(self) -> int:
        """Run VACUUM to reclaim disk space after large deletes.

        SQLite does not shrink the database file when rows are deleted —
        freed pages just get reused on the next insert. After a prune that
        removed hundreds of sessions, the file stays bloated unless we
        explicitly VACUUM.

        VACUUM rewrites the entire DB, so it's expensive (seconds per
        100MB) and cannot run inside a transaction. It also acquires an
        exclusive lock, so callers must ensure no other writers are
        active. Safe to call at startup before the gateway/CLI starts
        serving traffic.

        FTS5 segments are merged first via :meth:`optimize_fts` so the
        subsequent VACUUM reclaims the pages freed by the merge. This is a
        layout-only optimization — search results are unchanged.

        Returns the number of FTS indexes that were optimized (0 if the
        merge step failed or no FTS tables exist).
        """
        # Merge FTS5 segments before VACUUM so the freed pages are returned
        # to the OS in the same pass. optimize_fts() manages its own lock.
        optimized = 0
        try:
            optimized = self.optimize_fts()
        except Exception as exc:
            logger.warning("FTS optimize before VACUUM failed: %s", exc)
        # VACUUM cannot be executed inside a transaction.
        with self._lock:
            # Best-effort WAL checkpoint first, then VACUUM.
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            self._conn.execute("VACUUM")
        return optimized

    def maybe_auto_prune_and_vacuum(
        self,
        retention_days: int = 90,
        min_interval_hours: int = 24,
        vacuum: bool = True,
        sessions_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Idempotent auto-maintenance: prune old sessions + optional VACUUM.

        Records the last run timestamp in state_meta so subsequent calls
        within ``min_interval_hours`` no-op. Designed to be called once at
        startup from long-lived entrypoints (CLI, gateway, cron scheduler).

        When *sessions_dir* is provided, on-disk transcript files
        (``.json`` / ``.jsonl`` / ``request_dump_*``) for pruned sessions
        are removed as part of the same sweep (issue #3015).

        Never raises. On any failure, logs a warning and returns a dict
        with ``"error"`` set.

        Returns a dict with keys:
          - ``"skipped"`` (bool) — true if within min_interval_hours of last run
          - ``"pruned"`` (int)   — number of sessions deleted
          - ``"vacuumed"`` (bool) — true if VACUUM ran
          - ``"error"`` (str, optional) — present only on failure
        """
        result: Dict[str, Any] = {"skipped": False, "pruned": 0, "vacuumed": False}
        try:
            # Skip if another process/call did maintenance recently.
            last_raw = self.get_meta("last_auto_prune")
            now = time.time()
            if last_raw:
                try:
                    last_ts = float(last_raw)
                    if now - last_ts < min_interval_hours * 3600:
                        result["skipped"] = True
                        return result
                except (TypeError, ValueError):
                    pass  # corrupt meta; treat as no prior run

            pruned = self.prune_sessions(
                older_than_days=retention_days,
                sessions_dir=sessions_dir,
            )
            result["pruned"] = pruned

            # Only VACUUM if we actually freed rows — VACUUM on a tight DB
            # is wasted I/O. Threshold keeps small DBs from paying the cost.
            if vacuum and pruned > 0:
                try:
                    self.vacuum()
                    result["vacuumed"] = True
                except Exception as exc:
                    logger.warning("state.db VACUUM failed: %s", exc)

            # Record the attempt even if pruned == 0, so we don't retry
            # every startup within the min_interval_hours window.
            self.set_meta("last_auto_prune", str(now))

            if pruned > 0:
                logger.info(
                    "state.db auto-maintenance: pruned %d session(s) older than %d days%s",
                    pruned,
                    retention_days,
                    " + VACUUM" if result["vacuumed"] else "",
                )
        except Exception as exc:
            # Maintenance must never block startup. Log and return error marker.
            logger.warning("state.db auto-maintenance failed: %s", exc)
            result["error"] = str(exc)

        return result

    # ── Handoff (cross-platform session transfer) ──────────────────────────
    #
    # State machine:
    #   None       — no handoff in flight
    #   "pending"  — CLI requested handoff, gateway hasn't picked it up yet
    #   "running"  — gateway is processing (session switch + synthetic turn)
    #   "completed"— gateway successfully delivered the synthetic turn
    #   "failed"   — gateway hit an error; reason in handoff_error
    #
    # The CLI writes "pending" then poll-waits for terminal state. The gateway
    # watcher transitions pending→running→{completed,failed}.

    def request_handoff(self, session_id: str, platform: str) -> bool:
        """Mark a session as pending handoff to the given platform.

        Returns True if the row was found and not already in flight; False if
        the session is already in a non-terminal handoff state.
        """
        def _do(conn):
            cur = conn.execute(
                "UPDATE sessions "
                "SET handoff_state = 'pending', "
                "    handoff_platform = ?, "
                "    handoff_error = NULL "
                "WHERE id = ? AND (handoff_state IS NULL "
                "                  OR handoff_state IN ('completed', 'failed'))",
                (platform, session_id),
            )
            return cur.rowcount > 0
        return self._execute_write(_do)

    def get_handoff_state(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Read the current handoff state for a session.

        Returns ``{"state", "platform", "error"}`` or None if the session has
        no handoff record.
        """
        try:
            cur = self._conn.execute(
                "SELECT handoff_state, handoff_platform, handoff_error "
                "FROM sessions WHERE id = ?",
                (session_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "state": row["handoff_state"],
                "platform": row["handoff_platform"],
                "error": row["handoff_error"],
            }
        except Exception:
            return None

    def list_pending_handoffs(self) -> List[Dict[str, Any]]:
        """Return sessions needing handoff/relay processing, oldest first.

        Includes:
        - ``pending`` rows (normal queue)
        - ``running`` rows whose relay_expire_at has passed (stale — gateway
          crashed/restarted mid-relay). The watcher will fail them and clear
          the relay payload so subsequent desktop relay requests aren't 409'd.
        """
        try:
            now = time.time()
            cur = self._conn.execute(
                "SELECT * FROM sessions "
                "WHERE handoff_state = 'pending' "
                "   OR (handoff_state = 'running' AND relay_source = 'desktop' "
                "       AND relay_expire_at IS NOT NULL AND relay_expire_at < ?) "
                "ORDER BY started_at ASC",
                (now,),
            )
            return [dict(r) for r in cur.fetchall()]
        except Exception:
            return []

    def claim_handoff(self, session_id: str) -> bool:
        """Atomically transition pending → running. Returns True if claimed."""
        def _do(conn):
            cur = conn.execute(
                "UPDATE sessions SET handoff_state = 'running' "
                "WHERE id = ? AND handoff_state = 'pending'",
                (session_id,),
            )
            return cur.rowcount > 0
        return self._execute_write(_do)

    def complete_handoff(self, session_id: str) -> None:
        """Mark a handoff as completed."""
        def _do(conn):
            conn.execute(
                "UPDATE sessions SET handoff_state = 'completed', "
                "handoff_error = NULL WHERE id = ?",
                (session_id,),
            )
        self._execute_write(_do)

    def fail_handoff(self, session_id: str, error: str) -> None:
        """Mark a handoff as failed and record the reason."""
        def _do(conn):
            conn.execute(
                "UPDATE sessions SET handoff_state = 'failed', "
                "handoff_error = ? WHERE id = ?",
                (error[:500], session_id),
            )
        self._execute_write(_do)

    # ------------------------------------------------------------------
    # Desktop relay（send-from-desktop 桥）
    #
    # 复用 handoff_state 信号列（pending/running/completed/failed）+ 扩展
    # relay_* 列携带真实文本。一条 relay_source='desktop' 的 pending 记录 =
    # "桌面请求 gateway 代发一条真实用户消息到该渠道会话"。
    # 消费方：gateway/watcher_mixin._handoff_watcher（按 relay_source 分流）。
    # ------------------------------------------------------------------

    def request_desktop_relay(
        self, session_id: str, text: str, token: str, ttl: float = 300.0,
        delivery_id: Optional[str] = None,
    ) -> bool:
        """Request the gateway to relay a real user message to a channel session.

        Returns False if the session is already in a non-terminal handoff/relay
        state (one in-flight relay per session at a time). ``delivery_id`` (if
        given) is persisted on the session so the gateway watcher can advance the
        matching outbound_intent ledger row.

        Stale ``running`` rows (relay_expire_at < now) are force-overridden —
        this handles the case where the gateway crashed/restarted mid-relay
        and the row is stuck in ``running`` forever (would otherwise 409 all
        subsequent relay requests for that session).
        """
        now = time.time()
        expire_at = now + ttl
        def _do(conn):
            self._ensure_session_origin_columns(conn)
            cur = conn.execute(
                "UPDATE sessions "
                "SET handoff_state = 'pending', "
                "    handoff_platform = NULL, "
                "    handoff_error = NULL, "
                "    relay_text = ?, "
                "    relay_source = 'desktop', "
                "    desktop_token = ?, "
                "    relay_expire_at = ?, "
                "    relay_delivery_id = ? "
                "WHERE id = ? AND ("
                "  handoff_state IS NULL "
                "  OR handoff_state IN ('completed', 'failed') "
                "  OR (handoff_state = 'running' AND (relay_expire_at IS NULL OR relay_expire_at < ?))"
                ")",
                (text, token, expire_at, delivery_id, session_id, now),
            )
            return cur.rowcount > 0
        return self._execute_write(_do)

    def get_desktop_relay_state(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Read relay progress for frontend polling (state/error/expire)."""
        cur = self._conn.execute(
            "SELECT handoff_state, handoff_error, relay_source, relay_expire_at "
            "FROM sessions WHERE id = ?",
            (session_id,),
        )
        row = cur.fetchone()
        if row is None or row["relay_source"] != "desktop":
            return None
        return {
            "state": row["handoff_state"],
            "error": row["handoff_error"],
            "expire_at": row["relay_expire_at"],
        }

    def clear_desktop_relay(self, session_id: str) -> None:
        """Clear relay payload columns after terminal state (keep handoff_state)."""
        def _do(conn):
            self._ensure_session_origin_columns(conn)
            conn.execute(
                "UPDATE sessions SET relay_text = NULL, desktop_token = NULL "
                "WHERE id = ?",
                (session_id,),
            )
        self._execute_write(_do)

    def record_outbound_intent(
        self,
        delivery_id: str,
        session_id: str,
        target: Optional[str],
        content_hash: str,
        intent: str,
        status: str = "pending",
        provider_msg_id: Optional[str] = None,
        error: Optional[str] = None,
    ) -> bool:
        """登记一条出站投递意图（Outbound Intent Ledger）。

        在「消息尚未真正发出去」时即落库，gateway 消费后由 update_outbound_intent
        推进终态。解决桌面代发在 gateway 未运行/渠道未连接时永远停在 pending、前端
        只能靠超时的盲区。返回 True 表示写入成功。
        """
        now = time.time()
        def _do(conn):
            # P3: INSERT OR IGNORE（非 REPLACE）—— 并发同 delivery_id 的第二次写入
            # 直接被 PK 忽略，绝不会覆盖已成 terminal 状态的行（exactly-once 兜底）。
            conn.execute(
                "INSERT OR IGNORE INTO outbound_intent "
                "(delivery_id, session_id, target, content_hash, intent, status, "
                " provider_msg_id, error, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (delivery_id, session_id, target, content_hash, intent, status,
                 provider_msg_id, error, now, now),
            )
            return True
        return bool(self._execute_write(_do))

    def get_outbound_intent(self, delivery_id: str) -> Optional[Dict[str, Any]]:
        """按 delivery_id 读取单条出站意图（P3 幂等查重用）。

        命中返回整行 dict（含 status/target/content_hash/provider_msg_id/error）；
        未命中返回 None。调用方据此判断「同一次代发是否已被登记」，从而
        exactly-once（既有的行直接返回 ack，绝不二次 relay）。
        """
        cur = self._conn.execute(
            "SELECT delivery_id, session_id, target, content_hash, intent, status, "
            "provider_msg_id, error, created_at, updated_at "
            "FROM outbound_intent WHERE delivery_id = ?",
            (delivery_id,),
        )
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def update_outbound_intent(
        self,
        delivery_id: str,
        *,
        status: Optional[str] = None,
        provider_msg_id: Optional[str] = None,
        error: Optional[str] = None,
    ) -> bool:
        """更新出站意图状态（claimed/sent/failed/expired）。

        返回 True 表示更新到了已有行；delivery_id 不存在则返回 False。
        注意：failed=已 claim 适配器报错, expired=从未被 claim（gateway 未运行），
        二者都【不自动重试】以防重复发送（参照 OpenSquilla outbox 的 unknown 语义）。
        """
        def _do(conn):
            cur = conn.execute(
                "SELECT status, provider_msg_id, error FROM outbound_intent "
                "WHERE delivery_id = ?",
                (delivery_id,),
            )
            row = cur.fetchone()
            if row is None:
                return False
            new_status = status if status is not None else row["status"]
            new_pid = provider_msg_id if provider_msg_id is not None else row["provider_msg_id"]
            new_err = error if error is not None else row["error"]
            conn.execute(
                "UPDATE outbound_intent SET status = ?, provider_msg_id = ?, "
                "error = ?, updated_at = ? WHERE delivery_id = ?",
                (new_status, new_pid, new_err, time.time(), delivery_id),
            )
            return True
        return bool(self._execute_write(_do))

    def list_outbound_intents(self, session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """列出某会话的近期出站意图（前端/诊断查看投递轨迹）。"""
        cur = self._conn.execute(
            "SELECT delivery_id, session_id, target, content_hash, intent, status, "
            "provider_msg_id, error, created_at, updated_at "
            "FROM outbound_intent WHERE session_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (session_id, limit),
        )
        return [dict(r) for r in cur.fetchall()]

