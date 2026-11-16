"""contract tests for scripts/upstream_watch.py · intake × §7c 台账去重（2026-11-09）。

背景（真实事故，不是假想）：上游 `3ed40556cea1`（#113270）早在 `f9d6a8e561`
落地，§7c 记为 L-005 + L-016 续期且已在 main；但每日 intake 仍把它标
「移植/评估」，人月更时重复考古。

钉住四条约束：
1. 台账解析只认 TAKEALONG_LEDGER 标记块内的 `L-xxx` 行，块外引用不算；
2. 一格多个 hash / 10 位与 12 位写法 / 「续期」注释都要能匹配；
3. 「复查点」条目仍提示 churn 复查，不能被「免重复评估」吞掉；
4. 端到端：报告生成真用去重结果（删掉接线就会红）。
"""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "upstream_watch.py"


def _watch():
    spec = importlib.util.spec_from_file_location("upstream_watch_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_FAKE_LEDGER = """# fake manifest

正文引用（块外，不该被当成已判定）：`outside123456`

<!--TAKEALONG_LEDGER:START-->
| id | 来源 | 落点 | 类型 | 验收 | 人时 | 后续变更 | 状态 |
|---|---|---|---|---|---|---|---|
| L-005 | `3ed40556cea1` | `tools/env_passthrough.py` | 部分采纳/重写 | 8 passed | ~0.5h | 0 | ✅ 已合入 |
| L-016 | `3ed40556cea1` 续期（T10） | `vermes_cli/kanban_db.py` | 部分采纳/重写 | 5 passed | ~0.4h | 0 | ✅ 已合入 |
| L-040 | `a660630986` + `#26841` | `gateway/platforms/feishu.py` | 重写 | 200 passed | ~0.6h | 0 | ✅ 已合入 |
| L-041 | `48be2e0e4d` | `scripts/run_tests.sh` | 重写 | 2 ok | ~0.4h | 复查点（churn） | ✅ 已合入 |
<!--TAKEALONG_LEDGER:END-->
"""


def test_real_manifest_marks_known_hashes_adjudicated():
    """真台账证据：#113270 与 L-040/L-041 都必须被解析到。"""
    m = _watch().parse_adjudicated_hashes()
    assert m["3ed40556cea1"[:10]][0] == "L-005"
    assert m["a660630986"[:10]][0] == "L-040"
    assert m["48be2e0e4d"[:10]][1] is True  # churn 复查点
    assert "fresh00000" not in m


def test_parser_scopes_to_ledger_block_and_handles_multi_hash(tmp_path):
    """块外 hash 不算；一格多 hash、10/12 位混写、「续期」注释都能命中。"""
    p = tmp_path / "MANIFEST.md"
    p.write_text(_FAKE_LEDGER, encoding="utf-8")
    m = _watch().parse_adjudicated_hashes(str(p))
    assert "outside1234" not in m  # 块外引用不判
    assert m["3ed40556cea1"[:10]] == ("L-005", False)  # 12 位 hash + 续期行不覆盖首条
    assert m["a660630986"[:10]] == ("L-040", False)  # 10 位 hash + 一格多来源
    assert m["48be2e0e4d"[:10]] == ("L-041", True)  # 复查点标志


def test_suggestion_prefers_ledger_and_keeps_other_verdicts():
    mod = _watch()
    m = mod.parse_adjudicated_hashes()
    assert mod.intake_suggestion("有对应物", "3ed40556cea1", m) == "已判定（L-005）· 免重复评估"
    assert mod.intake_suggestion("有对应物", "48be2e0e4d", m) == "已判定（L-041）· churn 复查"
    # 未判定的候选不得被误伤：四条分流保持原样
    assert mod.intake_suggestion("有对应物", "f123456789ab", m) == "移植/评估"
    assert mod.intake_suggestion("无", "f123456789ab", m) == "人工判"
    assert mod.intake_suggestion("产品面", "f123456789ab", m) == "不判（产品面默认不取长）"
    assert mod.intake_suggestion("红线", "f123456789ab", m) == "红线只读"


def test_intake_report_uses_ledger_dedupe(tmp_path, monkeypatch):
    """端到端：报告里已判定 hash 标 L-id，新 hash 仍标「移植/评估」，摘要计数为真。"""
    mod = _watch()
    manifest = tmp_path / "MANIFEST.md"
    manifest.write_text(_FAKE_LEDGER, encoding="utf-8")
    reports = tmp_path / "reports"
    monkeypatch.setattr(mod, "MANIFEST_PATH", str(manifest))
    monkeypatch.setattr(mod, "REPORTS_DIR", str(reports))
    monkeypatch.setattr(mod, "git_at", lambda *a, **k: "cafebabe")
    monkeypatch.setattr(
        mod,
        "collect_commits_from",
        lambda *a, **k: [
            {
                "hash": "3ed40556cea1", "date": "2026-09-18",
                "subject": "fix(security): profiles gate isolation (#113270)",
                "paths": ["tools/environments/local.py"],
            },
            {
                "hash": "f123456789ab", "date": "2026-10-01",
                "subject": "fix(security): a brand new guard",
                "paths": ["tools/environments/local.py"],
            },
        ],
    )
    args = argparse.Namespace(upstream_repo=str(ROOT), since="v2026.9.14", max=500)
    assert mod.cmd_intake(args) == 0
    files = list(reports.glob("*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "| §7c 已判定（台账命中，不重复入队） | 1 |" in text
    assert "| `3ed40556cea1` |" in text and "已判定（L-005）· 免重复评估" in text
    assert "| `f123456789ab` |" in text and "移植/评估" in text
    assert "0. **台账去重**" in text
