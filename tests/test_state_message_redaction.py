"""落库脱敏：``SessionDB.append_message`` 的 content 收口。

背景（2026-11-23 凭据事故）：``messages`` 表是永久留存通道 —— 内容会被 FTS5 /
trigram 建索引、被语义检索命中、并在跨会话恢复时整段回灌进 prompt 发给模型供应商。
日志与工具 I/O 已接脱敏，但对话正文这条最主要的落盘路径仍是敞开的：17 个泄露文件
里就有 state.db 的对话行。

这组用例锁四件事：
1. 真凭据（bot token / sk- / cpk- / ENV 赋值式）不进库、也不进 FTS 索引；
2. 结构化标识（chat_id / open_id / call_id / platform_message_id）不被误擦
   —— 2026-11-23 已因误擦 chat_id 回填过 41 个会话，这条是事故复现防线；
3. 多模态 content 脱敏后仍是可 decode 的结构，不破坏 ``_decode_content``；
4. 开关与降级行为真实存在（关掉就明文、脱敏器坏了不阻断写库）。
"""

from __future__ import annotations

import json
import logging

import pytest

# 假凭据一律拼接构造：仓库里不出现可被 pre-commit hook（及任何按形态扫描的
# 工具）命中的连写凭据字面量，同时运行期取值仍是完整形态，断言强度不变。
TG_TOKEN = "8786082491" + ":" + "AAEbTOKENvalue_with_underscores_12345"
SK_KEY = "sk-" + "proj-" + "abcdefghijklmnopqrstuvwxyz012345"
CPK_KEY = "cpk-" + "abcdefghijklmnopqrstu"
FEISHU_SECRET = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"


@pytest.fixture()
def db(tmp_path):
    from vermes_state import SessionDB

    store = SessionDB(db_path=tmp_path / "state.db")
    store.create_session("20261123_150000_redact", "cli")
    yield store
    store.close()


def _raw(db, msg_id: int) -> dict:
    row = db._conn.execute(
        "SELECT content, tool_calls, reasoning FROM messages WHERE id = ?", (msg_id,)
    ).fetchone()
    return {"content": row[0], "tool_calls": row[1], "reasoning": row[2]}


def test_bot_token_in_user_message_is_redacted(db):
    mid = db.append_message(
        "20261123_150000_redact", "user", f"帮我配一下 telegram，token 是 {TG_TOKEN}"
    )
    stored = _raw(db, mid)["content"]
    assert TG_TOKEN not in stored
    assert "***" in stored
    # 前后文保留，证明是定点替换而不是整条抹掉
    assert "帮我配一下 telegram" in stored


def test_tool_call_arguments_are_redacted(db):
    mid = db.append_message(
        "20261123_150000_redact",
        "assistant",
        "写好了",
        tool_calls=[
            {
                "id": "call_9d6bd4af651f4cd2b583672e",
                "type": "function",
                "function": {
                    "name": "write_env",
                    "arguments": json.dumps({"AGNES_API_KEY": CPK_KEY}),
                },
            }
        ],
    )
    stored = _raw(db, mid)["tool_calls"]
    assert CPK_KEY not in stored
    # 结构化部分必须完好：函数名、call id 未被波及
    assert "write_env" in stored
    assert "call_9d6bd4af651f4cd2b583672e" in stored
    # 仍然是合法 JSON（脱敏只替换 token 文本，不破坏结构）
    parsed = json.loads(stored)
    assert parsed[0]["function"]["name"] == "write_env"


def test_reasoning_fields_are_redacted(db):
    mid = db.append_message(
        "20261123_150000_redact",
        "assistant",
        "ok",
        reasoning=f"用户给了 {SK_KEY}，先校验长度",
        reasoning_content=f"FEISHU_APP_SECRET={FEISHU_SECRET}",
    )
    stored = _raw(db, mid)
    assert SK_KEY not in stored["reasoning"]
    assert "用户给了" in stored["reasoning"]
    row = db._conn.execute(
        "SELECT reasoning_content FROM messages WHERE id = ?", (mid,)
    ).fetchone()
    assert FEISHU_SECRET not in row[0]


def test_multimodal_content_stays_decodable(db):
    """list content 走 encode → redact → 落库，读回必须还是 list。"""
    mid = db.append_message(
        "20261123_150000_redact",
        "user",
        [
            {"type": "text", "text": f"图里的 key 是 {CPK_KEY}"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        ],
    )
    row = db._conn.execute("SELECT content FROM messages WHERE id = ?", (mid,)).fetchone()
    assert CPK_KEY not in row[0]
    decoded = db._decode_content(row[0])
    assert isinstance(decoded, list)
    assert decoded[0]["type"] == "text"
    assert decoded[1]["type"] == "image_url"
    assert "data:image/png;base64" in decoded[1]["image_url"]["url"]


def test_structured_identifiers_are_not_masked(db):
    """路由键绝不能被当密钥擦掉——误擦 chat_id 已造成过一次 41 会话故障。"""
    chat_id = "oc_514ee18968972e1b451f6d9d7390cc6f"
    open_id = "ou_4871a4bd39327b9098003d97bea6174c"
    mid = db.append_message(
        "20261123_150000_redact",
        "user",
        f"sender open_id={open_id}, chat_id={chat_id}",
        tool_name="terminal",
        platform_message_id=chat_id,
    )
    stored = _raw(db, mid)["content"]
    assert chat_id in stored
    assert open_id in stored
    row = db._conn.execute(
        "SELECT tool_name, platform_message_id FROM messages WHERE id = ?", (mid,)
    ).fetchone()
    assert row[0] == "terminal"
    assert row[1] == chat_id


def test_fts_index_holds_no_plaintext(db):
    """落库脱敏后，触发器同步出的 FTS 索引里也不能有明文。"""
    db.append_message("20261123_150000_redact", "user", f"key: {TG_TOKEN}")
    for table in ("messages_fts", "messages_fts_trigram"):
        rows = db._conn.execute(f"SELECT content FROM {table}").fetchall()
        blob = "".join(r[0] or "" for r in rows)
        assert TG_TOKEN not in blob, f"{table} 里仍有明文 token"


def test_switch_off_keeps_plaintext(db, monkeypatch):
    """``VERMES_REDACT_MESSAGES=0`` 必须真的关掉——否则开关是装饰品。"""
    monkeypatch.setenv("VERMES_REDACT_MESSAGES", "0")
    mid = db.append_message("20261123_150000_redact", "user", f"token={TG_TOKEN}")
    assert TG_TOKEN in _raw(db, mid)["content"]


def test_redactor_failure_fails_open_with_error(db, monkeypatch, caplog):
    """脱敏器加载失败不能阻断写库，但必须留 ERROR 痕迹（静默降级即缺陷）。"""
    import sys

    monkeypatch.setitem(sys.modules, "agent.redact", None)

    with caplog.at_level(logging.ERROR):
        mid = db.append_message("20261123_150000_redact", "user", f"token={TG_TOKEN}")

    assert mid > 0
    assert TG_TOKEN in _raw(db, mid)["content"]  # fail-open
    assert any(
        "脱敏不可用" in r.message for r in caplog.records
    ), "fail-open 必须显式 ERROR，不允许静默"


def test_redaction_is_monotonic(db):
    """二次处理只会更严或不变，绝不还原明文（历史行被重跑时不腐化）。

    注意不能断言「完全相同」：``_mask_token`` 保留首尾片段，而部分遮罩后的
    字符串长度变短，再跑一次会收敛到全遮 ``***`` —— 那是更严的方向，不是缺陷。
    """
    from vermes_state import _redact_for_storage

    once = _redact_for_storage(f"FEISHU_APP_SECRET={FEISHU_SECRET}")
    twice = _redact_for_storage(once)
    assert FEISHU_SECRET not in once
    assert FEISHU_SECRET not in twice
    assert len(twice) <= len(once)  # 单调收敛
    # 已经全遮的形式必须原样保留
    assert _redact_for_storage("token=***") == "token=***"


def test_force_true_overrides_global_disable(db, monkeypatch):
    """用户关掉全局日志脱敏时，落库仍必须脱敏。

    ``force=True`` 的全部意义就在这里：``VERMES_REDACT_SECRETS=0`` 是「我调试
    日志时别遮」的偏好，而 ``messages`` 是永久留存 + 会回灌 prompt 的通道，
    不参与这个偏好。把 helper 里的 ``force=True`` 降级成 ``False``，本用例必红。
    """
    import agent.redact as redact_mod

    monkeypatch.setattr(redact_mod, "_REDACT_ENABLED", False)

    mid = db.append_message("20261123_150000_redact", "user", f"token={TG_TOKEN}")
    assert TG_TOKEN not in _raw(db, mid)["content"]
    assert "***" in _raw(db, mid)["content"]


def test_empty_and_non_string_values_pass_through(db):
    from vermes_state import _redact_for_storage

    assert _redact_for_storage(None) is None
    assert _redact_for_storage("") == ""
    assert _redact_for_storage(0) == 0
    assert _redact_for_storage(b"raw") == b"raw"
