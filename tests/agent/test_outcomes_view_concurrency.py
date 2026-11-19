"""v_outcomes 视图幂等/并发契约测试（2026-11-19）。

背景：ensure_raw_events_table 原先无条件 `DROP VIEW IF EXISTS v_outcomes`
+ `CREATE VIEW`。它挂在每条 raw_event 写入路径上，多线程/多进程并发时
A 的 CREATE 会撞上 B 的 DROP/CREATE 交错，抛
`view v_outcomes already exists`——而 _write_raw_event_to_db 把它吞成 DEBUG，
等于进化数据静默丢失（线上日志 11-03 / 11-17 / 11-18 / 11-19 持续出现）。

契约：
1. 存量库的旧视图定义（无 __verified__ 过滤）必须被升级。
2. 并发调用不得抛异常。
3. 已正确的视图不重复重建（热路径只查不写）。
"""
import sqlite3
import threading

from agent.raw_event import ensure_raw_events_table


def _view_sql(db) -> str:
    con = sqlite3.connect(db)
    try:
        row = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='view' AND name='v_outcomes'"
        ).fetchone()
        return row[0] if row else ""
    finally:
        con.close()


def test_stale_view_definition_is_upgraded(tmp_path):
    db = str(tmp_path / "evo.db")
    con = sqlite3.connect(db)
    ensure_raw_events_table(con)
    # 退化成本次修复前的旧定义（无过滤子句）
    con.execute("DROP VIEW v_outcomes")
    con.execute("CREATE VIEW v_outcomes AS SELECT * FROM raw_events")
    con.commit()
    assert "__verified__" not in _view_sql(db)
    con.close()

    con = sqlite3.connect(db)
    ensure_raw_events_table(con)
    con.close()

    sql = _view_sql(db)
    assert "__verified__" in sql and "__self_validation__" in sql, (
        f"旧视图定义应被升级，实际: {sql}"
    )


def test_view_is_not_recreated_when_definition_matches(tmp_path):
    """定义一致时不应再执行 DROP/CREATE（热路径只读 sqlite_master）。"""
    db = str(tmp_path / "evo.db")
    con = sqlite3.connect(db)
    ensure_raw_events_table(con)

    class _SpyConn:
        """只转发 execute/executescript/commit 并记录 SQL 的探针连接。"""

        def __init__(self, real):
            self._real = real
            self.statements = []

        def execute(self, sql, *args, **kwargs):
            self.statements.append(sql)
            return self._real.execute(sql, *args, **kwargs)

        def executescript(self, sql):
            self.statements.append(sql)
            return self._real.executescript(sql)

        def commit(self):
            return self._real.commit()

    spy = _SpyConn(con)
    ensure_raw_events_table(spy)
    con.close()

    assert not any("DROP VIEW" in s.upper() for s in spy.statements), (
        f"定义已一致却仍 DROP VIEW: {spy.statements}"
    )
    assert not any(s.upper().lstrip().startswith("CREATE VIEW") for s in spy.statements), (
        f"定义已一致却仍 CREATE VIEW: {spy.statements}"
    )


def test_concurrent_ensure_does_not_raise(tmp_path):
    """8 线程并发调用（各自连接）不得出现 already exists / 数据丢失。"""
    db = str(tmp_path / "evo.db")
    seed = sqlite3.connect(db)
    ensure_raw_events_table(seed)
    seed.close()

    errors = []

    def worker():
        try:
            con = sqlite3.connect(db, timeout=15)
            try:
                for _ in range(30):
                    ensure_raw_events_table(con)
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001 — 收集任何异常做断言
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"并发 ensure 抛异常: {errors}"
    assert "__verified__" in _view_sql(db)


def test_view_excludes_internal_tool_names(tmp_path):
    """视图必须过滤 __verified__ / __self_validation__（不只是文本存在）。"""
    db = str(tmp_path / "evo.db")
    con = sqlite3.connect(db)
    ensure_raw_events_table(con)
    con.execute(
        "INSERT INTO raw_events(timestamp, tool_name, args_preview, result_preview, "
        "success, duration, session_id, turn_number) VALUES "
        "('2026-11-19T12:00:00','read_file','','ok',1,0.1,'s1',0),"
        "('2026-11-19T12:00:01','__verified__','','ok',1,0.1,'s1',0)"
    )
    con.commit()
    tools = [r[0] for r in con.execute("SELECT tool FROM v_outcomes").fetchall()]
    con.close()

    assert "read_file" in tools
    assert "__verified__" not in tools, f"内部工具应被过滤，实际 {tools}"
