"""Turn-level harness observation (第 0 步埋点 · 只观测不改行为).

背景
----
2026-11-18 决定打「更省 + 更能办事」两个靶子后，第一件事是**上秤**：先观测两周，
拿到自己的成本 / cache 命中 / preamble 组成 / 工具失败序列，再决定要不要动
preamble 与 dead-tool stop gate。理由见 ``reports/ecosystem-harness-20261117.md``：
没有基线时，任何「变好了」都只是感觉。

家底审计（2026-11-18 实测 ``~/.vermes/state.db``）
-------------------------------------------------
* ``sessions.input_tokens`` / ``cache_read_tokens`` / ``estimated_cost_usd`` 列
  早已存在，历史数据也真有值（feishu 8.28M input / 96.35M cache_read），但
  **近 14 天真实会话全为 0** —— 落库依赖调用方传 ``session_db``，不可靠。
* ``route_ledger`` 已经是「每回合 model + token + 粗算成本」的表，但只有 web
  路径落账（feishu 完全不落），且 ``estimated_cost`` 恒 0（价目表不覆盖
  ``agnes-3.0-flash``，``estimate_usage_cost`` 返回 ``amount=None``）。
* **preamble 组成（system prompt / tool schema / tool count）完全无记录** ——
  这正是「裁 preamble」那一刀唯一缺的基线。
* 工具失败**没有语义信号**，只有 ``exit_code`` / ``error`` 字段。

因此本模块只补三处真缺口：preamble 组成、全渠道 turn 级 token、工具客观失败标记。
不再新建第二套 token 落库（``route_ledger`` / ``sessions`` 已有的不复刻）。

设计纪律
--------
1. **零行为变更**：只读 ``agent`` 上的既有状态 + 只写 ``turn_observations`` 表。
   不参与任何决策、不改任何返回结果。
2. **失败绝不阻断**：与 ``metrics_events`` 同纪律，任何异常吞掉只记 debug。
3. **工具失败只落客观标记，不落判定结论**：记录 ``error_field`` /
   ``nonzero_exit`` / ``empty_output`` 三个布尔计数，外加严格口径下最长连续
   run。原因是一次真实翻车：2026-11-17 用「content 含 error」近似失败，把
   ``{"exit_code":0,"error":null}`` 与 grep 的 ``No matches found (not an
   error)`` 都判成失败，同一批数据跑出 run=12，而正确口径是 run=4。落客观
   标记，事后可以用任意口径重算，不会被埋点当时的判定逻辑锁死。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

# 开关：默认开（这就是「上秤」的目的），可用 VERMES_TURN_OBS=0 关掉。
_ENV_FLAG = "VERMES_TURN_OBS"

_db_singleton: Optional[tuple[str, Any]] = None


def _obs_enabled() -> bool:
    import os

    return os.environ.get(_ENV_FLAG, "1").strip().lower() not in ("0", "false", "off", "no")


def _get_db(agent: Any) -> Optional[Any]:
    """优先复用 agent 已有的 SessionDB，否则按**当前** VERMES_HOME 懒加载一个。

    注意：``vermes_state.DEFAULT_DB_PATH`` 是模块导入时就求值的常量，测试里
    monkeypatch ``VERMES_HOME`` 改不动它。因此这里每次都用 ``get_vermes_home()``
    重新求路径，并按路径缓存连接 —— 否则观测埋点会把测试数据写进真实的
    ``~/.vermes/state.db``（2026-11-18 实际发生过：跑一次契约测试就往真实库写了
    20 行空 session 记录，已清理）。路径变化（如切 profile / 换测试 tmpdir）时
    重建连接，绝不复用指向旧路径的句柄。
    """
    db = getattr(agent, "_session_db", None)
    if db is not None:
        return db
    global _db_singleton
    try:
        from vermes_constants import get_vermes_home
        from vermes_state import SessionDB

        db_path = str(get_vermes_home() / "state.db")
        if _db_singleton is not None and _db_singleton[0] == db_path:
            return _db_singleton[1]
        fresh = SessionDB(db_path=Path(db_path))
        _db_singleton = (db_path, fresh)
        return fresh
    except Exception as exc:  # noqa: BLE001 - 观测失败绝不阻断
        logger.debug("turn_observation: SessionDB unavailable: %s", exc)
        return None


def _json_len(obj: Any) -> int:
    """安全的 JSON 序列化长度（序列化失败返回 0，不抛）。"""
    try:
        return len(json.dumps(obj, ensure_ascii=False))
    except Exception:
        return 0


def measure_preamble(agent: Any) -> tuple[int, int, int]:
    """测量一次请求的 preamble 组成。

    返回 ``(system_prompt_chars, tool_count, tool_schema_chars)``。

    取的是 agent 上**当前真正会被注入**的那份：``_cached_system_prompt`` 与
    ``agent.tools``。不是重新构建，避免与真实请求产生偏差，也避免额外开销。
    """
    sp = getattr(agent, "_cached_system_prompt", None) or ""
    sp_chars = len(sp) if isinstance(sp, str) else 0
    tools = getattr(agent, "tools", None) or []
    try:
        tool_list = list(tools)
    except TypeError:
        tool_list = []
    schema_chars = sum(_json_len(t) for t in tool_list)
    return sp_chars, len(tool_list), schema_chars


def classify_tool_result(content: Any) -> tuple[bool, bool, bool]:
    """把一条工具结果分类成三类**客观**标记。

    返回 ``(has_error_field, nonzero_exit, empty_output)``。

    刻意不返回「是否失败」这种判定结论 —— 口径会随时间改变（见模块 docstring
    里那次 run=12 vs run=4 的翻车），落客观标记才能事后重算。

    规则：
    * 非 JSON 文本：只把 ``Error:`` / ``❌`` 前缀算 ``has_error_field``。
    * JSON dict：``error`` 字段非空 → ``has_error_field``；
      ``exit_code`` 非 0 且 ``exit_code_meaning`` 不含 ``not an error`` →
      ``nonzero_exit``（grep 无匹配属正常结果，不算失败，但**照实记非零退出**，
      由分析侧决定怎么用）；
      ``output`` 为空字符串且有 ``exit_code`` → ``empty_output``。
    """
    if content is None:
        return (False, False, True)
    text = content if isinstance(content, str) else str(content)
    stripped = text.strip()
    if not stripped:
        return (False, False, True)
    try:
        parsed = json.loads(stripped)
    except Exception:
        flag = stripped.startswith("Error:") or stripped.startswith("❌")
        return (flag, False, False)
    if not isinstance(parsed, dict):
        return (False, False, False)

    has_error = parsed.get("error") not in (None, "", False, [], {})

    nonzero_exit = False
    if "exit_code" in parsed:
        ec = parsed.get("exit_code")
        try:
            nonzero_exit = int(ec) != 0
        except (TypeError, ValueError):
            nonzero_exit = ec not in (0, None)

    empty_output = False
    out = parsed.get("output")
    if isinstance(out, str) and not out.strip() and "exit_code" in parsed:
        empty_output = True

    return (has_error, nonzero_exit, empty_output)


def _this_turn_tool_messages(messages: Iterable[Any]) -> list[Any]:
    """从会话消息尾部向前取本轮的工具结果（遇到 role=user 即止）。

    ``run_conversation`` 收到的 ``messages`` 是整段会话，不含「本轮起点」标记。
    但本轮一定以一条 user 消息开头，所以从尾部倒扫、遇 user 停，拿到的就是
    本轮全部工具结果。纯只读，不依赖任何执行路径埋点。
    """
    picked: list[Any] = []
    try:
        for m in reversed(list(messages or [])):
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role == "user":
                break
            if role == "tool":
                picked.append(m)
    except Exception:  # noqa: BLE001
        return picked
    picked.reverse()
    return picked


def summarize_tool_results(messages: Iterable[Any]) -> dict:
    """汇总本轮工具结果的客观标记 + 严格口径下的最长连续失败 run。

    「严格失败」= ``has_error_field`` 或（``nonzero_exit`` 且非 grep 式
    「not an error」）。这里用 ``nonzero_exit`` 保守起见**不计入**严格失败以外的
    判断：因为 exit_code 非零可能只是「无匹配」，不能当失败。故严格失败只取
    ``has_error_field``，``nonzero_exit`` 单独记数供分析侧自行组合。
    """
    tool_msgs = _this_turn_tool_messages(messages)
    err = nz = empty = 0
    streak = best = 0
    for m in tool_msgs:
        has_err, nonzero, emp = classify_tool_result(m.get("content"))
        err += int(has_err)
        nz += int(nonzero)
        empty += int(emp)
        # 严格失败口径：显式 error 字段，或错误前缀文本
        if has_err:
            streak += 1
            best = max(best, streak)
        else:
            streak = 0
    return {
        "tool_calls": len(tool_msgs),
        "tool_error_field": err,
        "tool_nonzero_exit": nz,
        "tool_empty_output": empty,
        "tool_fail_streak_max": best,
    }


def record_turn_observation(
    agent: Any,
    messages: Iterable[Any],
    api_latency_ms: float = 0.0,
) -> Optional[int]:
    """写一行 turn 观测。返回 rowid；任何失败返回 None（绝不抛）。"""
    if not _obs_enabled():
        return None
    try:
        db = _get_db(agent)
        if db is None:
            return None
        sp_chars, tool_count, schema_chars = measure_preamble(agent)
        tool_stats = summarize_tool_results(messages)
        return db.record_turn_observation(
            session_id=getattr(agent, "session_id", "") or "",
            source=getattr(agent, "platform", "") or "",
            model=getattr(agent, "model", "") or "",
            turn_number=int(getattr(agent, "_user_turn_count", 0) or 0),
            system_prompt_chars=sp_chars,
            tool_count=tool_count,
            tool_schema_chars=schema_chars,
            prompt_tokens=int(getattr(agent, "_turn_prompt_tokens", 0) or 0),
            completion_tokens=int(getattr(agent, "_turn_completion_tokens", 0) or 0),
            cache_read_tokens=int(getattr(agent, "_turn_cache_read_tokens", 0) or 0),
            cache_write_tokens=int(getattr(agent, "_turn_cache_write_tokens", 0) or 0),
            api_calls=int(getattr(agent, "_turn_api_calls", 0) or 0),
            api_latency_ms=float(api_latency_ms or 0),
            **tool_stats,
        )
    except Exception as exc:  # noqa: BLE001 - 观测失败绝不阻断 turn
        logger.debug("record_turn_observation skipped: %s", exc)
        return None


def reset_turn_counters(agent: Any) -> None:
    """清空 turn 级 token 累计，供下一轮从零开始。"""
    for attr in (
        "_turn_prompt_tokens",
        "_turn_completion_tokens",
        "_turn_cache_read_tokens",
        "_turn_cache_write_tokens",
        "_turn_api_calls",
    ):
        try:
            setattr(agent, attr, 0)
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "measure_preamble",
    "classify_tool_result",
    "summarize_tool_results",
    "record_turn_observation",
    "reset_turn_counters",
]
