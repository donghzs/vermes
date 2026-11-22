"""vermes_log 落盘脱敏契约（2026-11-23 审计）。

背景：root logger 设成 DEBUG 后，`telegram.ext.ExtBot` 会把
`https://api.telegram.org/bot<id>:<token>/...` 整条写进日志；而
`vermes_cli/vermes_log.py` 原本用裸 `logging.Formatter`，项目自带的
`agent.redact.RedactingFormatter` 从未接上 —— 线上实测 telegram bot token
明文落盘 184 次 / 8 个文件，且与 config.yaml 在用的是同一枚。

这里锁三条契约：
  1. logging handler 的 Formatter 必须脱敏
  2. print() 的落盘路径（_TeeStream）必须脱敏
  3. 终端输出保持原样（脱敏只针对持久化，不改变用户可见行为）
"""

import io
import logging

import pytest


@pytest.fixture(autouse=True)
def _redaction_on(monkeypatch):
    monkeypatch.delenv("VERMES_REDACT_SECRETS", raising=False)
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)


BOT_ID = "8786082491"
BOT_TOKEN = BOT_ID + ":" + "A" * 35
LEAK_LINE = f"Set Bot API URL: https://api.telegram.org/bot{BOT_TOKEN}/getMe"


def test_formatter_redacts_telegram_token():
    from vermes_cli.vermes_log import _make_formatter

    fmt = _make_formatter("%(levelname)s %(name)s: %(message)s")
    record = logging.LogRecord(
        name="telegram.ext.ExtBot", level=logging.DEBUG, pathname="", lineno=63,
        msg=LEAK_LINE, args=(), exc_info=None,
    )
    out = fmt.format(record)
    assert BOT_TOKEN not in out, f"token 未被脱敏: {out}"
    assert BOT_ID in out, "bot id 可保留（用于定位是哪个 bot）"
    assert "api.telegram.org" in out, "不应把整行吞掉，保留可诊断性"


def test_formatter_redacts_env_assignment():
    from vermes_cli.vermes_log import _make_formatter

    fmt = _make_formatter("%(message)s")
    key = "cpk-" + "Z" * 40
    record = logging.LogRecord(
        name="agent", level=logging.INFO, pathname="", lineno=1,
        msg=f"running AGNES_API_KEY={key}", args=(), exc_info=None,
    )
    out = fmt.format(record)
    assert key not in out
    assert "AGNES_API_KEY" in out, "变量名保留"


def test_tee_stream_redacts_file_but_not_terminal(tmp_path):
    from vermes_cli.vermes_log import _TeeStream

    log_path = tmp_path / "vermes.log"
    terminal = io.StringIO()
    tee = _TeeStream(terminal, log_path, max_mb=5, backup_count=1)
    try:
        tee.write(LEAK_LINE + "\n")
        tee.flush()
    finally:
        try:
            tee._f.close()
        except Exception:
            pass

    on_disk = log_path.read_text()
    assert BOT_TOKEN not in on_disk, f"落盘仍是明文: {on_disk}"
    # 终端保持不变 —— 脱敏只针对持久化
    assert BOT_TOKEN in terminal.getvalue(), "终端输出不应被改写"
