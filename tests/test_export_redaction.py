"""导出路径的脱敏契约。

背景：``append_message`` 只在**写库**时脱敏，内存态 ``conversation_history``
保留用户输入原文。任何把内存列表序列化到磁盘的路径（/save 快照、TUI
``session.save``、GUI 消息持久化）如果不自己脱敏，就会写出明文轮次。

这组测试锁定两件事：
1. ``redact_nested`` 只抹字符串**值**，不动结构键；
2. 真实导出函数（``save_conversation`` / ``save_gui_messages``）落盘内容不含明文。
"""

import asyncio
import json
import types
from datetime import datetime

import pytest

from agent.redact import redact_nested

# 构造的假凭据：形态与真实 telegram bot token 一致，但值是我们造的。
TG_TOKEN = "8786082491:" + "A" * 35
CPK_KEY = "cpk-" + "b" * 20


class TestRedactNested:
    def test_string_value_redacted(self):
        out = redact_nested({"content": f"key is {TG_TOKEN}"})
        assert TG_TOKEN not in out["content"]
        assert "8786082491:***" in out["content"]

    def test_dict_keys_survive(self):
        out = redact_nested(
            {"role": "user", "tool_call_id": "call_abc", "name": "write_file"}
        )
        assert set(out) == {"role", "tool_call_id", "name"}
        assert out["role"] == "user"

    def test_nested_list_of_messages(self):
        msgs = [
            {"role": "user", "content": f"我的 key 是 {TG_TOKEN}"},
            {"role": "assistant", "content": "好的"},
        ]
        out = redact_nested(msgs)
        assert TG_TOKEN not in json.dumps(out, ensure_ascii=False)
        assert out[1]["content"] == "好的"

    def test_multimodal_content_parts(self):
        msgs = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"token={CPK_KEY}"},
                    {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
                ],
            }
        ]
        out = redact_nested(msgs)
        assert CPK_KEY not in json.dumps(out, ensure_ascii=False)
        # 非密钥的 URL 与结构保留
        assert out[0]["content"][1]["image_url"]["url"] == "https://x/y.png"

    def test_tool_calls_arguments_redacted(self):
        msg = {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_1",
                    "function": {
                        "name": "write_env",
                        "arguments": json.dumps({"AGNES_API_KEY": CPK_KEY}),
                    },
                }
            ],
        }
        out = redact_nested(msg)
        assert CPK_KEY not in json.dumps(out, ensure_ascii=False)
        assert out["tool_calls"][0]["id"] == "call_1"  # 结构标识不动

    def test_fullwidth_colon_also_redacted(self):
        out = redact_nested({"content": "token 是 " + TG_TOKEN.replace(":", "：")})
        assert "A" * 35 not in out["content"]

    def test_non_string_values_pass_through(self):
        payload = {"n": 42, "flag": True, "none": None, "f": 1.5}
        assert redact_nested(payload) == payload

    def test_force_overrides_opt_out(self, monkeypatch):
        """落盘是永久留存 —— 运行态 opt-out 不能关掉导出脱敏。

        注意 ``_REDACT_ENABLED`` 是模块加载时求值的常量，改环境变量不会生效，
        必须直接改模块属性，否则这条测试是假绿（曾经踩过）。
        """
        monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)
        out = redact_nested({"content": f"key {CPK_KEY}"})
        assert CPK_KEY not in out["content"]

    def test_probe_opt_out_really_disables(self, monkeypatch):
        """双探针：先证明 opt-out 确实能关掉非 force 路径，上一条才有意义。"""
        monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)
        from agent.redact import redact_sensitive_text

        assert redact_sensitive_text(f"key {CPK_KEY}") == f"key {CPK_KEY}"


class TestSaveConversationRedaction:
    """真实调用 VermesCLI.save_conversation，检查落盘 JSON。"""

    def _fake_self(self):
        return types.SimpleNamespace(
            conversation_history=[
                {"role": "user", "content": f"帮我写进配置：{TG_TOKEN}"},
                {"role": "assistant", "content": "已写入"},
            ],
            model="test-model",
            session_id="sess-export-test",
            session_start=datetime(2026, 11, 30, 6, 0, 0),
        )

    def test_snapshot_has_no_plaintext(self, tmp_path, monkeypatch):
        import cli

        monkeypatch.setattr(cli, "get_vermes_home", lambda: tmp_path)
        cli.VermesCLI.save_conversation(self._fake_self())

        files = list((tmp_path / "sessions" / "saved").glob("VERMES_conversation_*.json"))
        assert len(files) == 1, "快照未生成"
        raw = files[0].read_text(encoding="utf-8")
        assert TG_TOKEN not in raw, "明文凭据进入了 /save 快照"
        assert "8786082491:***" in raw
        # 结构完好：仍是合法 JSON 且消息条数不变
        data = json.loads(raw)
        assert len(data["messages"]) == 2
        assert data["session_id"] == "sess-export-test"

    def test_snapshot_keeps_structure_keys(self, tmp_path, monkeypatch):
        import cli

        monkeypatch.setattr(cli, "get_vermes_home", lambda: tmp_path)
        fake = self._fake_self()
        cli.VermesCLI.save_conversation(fake)

        path = next((tmp_path / "sessions" / "saved").glob("*.json"))
        data = json.loads(path.read_text(encoding="utf-8"))
        assert [m["role"] for m in data["messages"]] == ["user", "assistant"]


class TestSaveSessionLogRedaction:
    """可选 JSON 快照（sessions.write_json_snapshots）默认关，开启后必须全字段脱敏。

    这条路径原先只脱敏 ``content``，``tool_calls`` 的 function.arguments 和
    ``reasoning`` 原样落盘 —— 同一轮对话里粘的 key 会从这两个字段漏出去。
    """

    def _fake_agent(self, logs_dir):
        return types.SimpleNamespace(
            _session_json_enabled=True,
            logs_dir=logs_dir,
            session_id="sess-log-1",
            model="test-model",
            base_url="http://127.0.0.1:9/v1",
            platform="cli",
            session_start=datetime(2026, 11, 30, 6, 0, 0),
            _cached_system_prompt="system prompt",
            tools=[],
            _clean_session_content=lambda x: x,
        )

    def test_tool_calls_and_reasoning_redacted(self, tmp_path):
        import run_agent

        messages = [
            {"role": "user", "content": f"我的 key {TG_TOKEN}"},
            {
                "role": "assistant",
                "content": "写入中",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "function": {
                            "name": "write_env",
                            "arguments": json.dumps({"AGNES_API_KEY": CPK_KEY}),
                        },
                    }
                ],
                "reasoning": f"用户给了 {CPK_KEY}，我需要写进 .env",
            },
        ]
        run_agent.AIAgent._save_session_log(self._fake_agent(tmp_path), messages)

        path = tmp_path / "session_sess-log-1.json"
        assert path.exists(), "快照未生成"
        raw = path.read_text(encoding="utf-8")
        assert TG_TOKEN not in raw, "content 明文漏出"
        assert CPK_KEY not in raw, "tool_calls / reasoning 明文漏出"
        data = json.loads(raw)
        assert data["message_count"] == 2
        assert data["messages"][1]["tool_calls"][0]["id"] == "call_1"  # 结构保留


class TestSaveGuiMessagesRedaction:
    """GUI 消息持久化：POST 上来的是内存态，落盘前必须脱敏。"""

    class _Req:
        def __init__(self, payload):
            self._payload = payload

        async def json(self):
            return self._payload

    def test_gui_messages_written_redacted(self, tmp_path, monkeypatch):
        from vermes_cli.blueprints import session as sess_mod

        monkeypatch.setattr(sess_mod, "_MSG_DIR", tmp_path)

        payload = {
            "messages": [
                {"role": "user", "content": f"这是我的 key {CPK_KEY}"},
                {"role": "assistant", "content": "收到"},
            ]
        }
        result = asyncio.run(
            sess_mod.save_gui_messages("sess-gui-1", self._Req(payload))
        )
        assert result["ok"] is True
        assert result["count"] == 2

        raw = (tmp_path / "sess-gui-1.json").read_text(encoding="utf-8")
        assert CPK_KEY not in raw, "明文凭据进入了 GUI 消息文件"
        saved = json.loads(raw)
        assert len(saved) == 2
        assert saved[1]["content"] == "收到"
