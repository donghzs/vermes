"""contract tests for scripts/upstream_watch.py · 上游 ref 新鲜度（2026-11-15）。

真实事故（不是假想）：上游镜像 `~/.hermes/hermes-agent` 的本地 `main` 停在
2026-09-19，而同一个仓库里 `origin/main` 已经到 2026-11-08。每日 intake 扫
`v2026.9.14..HEAD`，于是七周里每天重复输出同一批 9 月老提交，上游 v0.23.0
（11-05）及其安全/正确性修复完全没进候选清单。

钉住三条约束：
1. intake 从候选 ref 中按 committer 时间取最新，不盲信本地 HEAD；
2. watch 跑在 Vermes 仓，候选里绝不能含 `origin/main`（那是自己的主分支）；
3. 端到端：报告真用新 ref 取提交（把接线退回 HEAD 就会漏掉 11 月修复）。
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "upstream_watch.py"


def _watch():
    spec = importlib.util.spec_from_file_location("upstream_watch_ref_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(repo: Path, subject: str, day: str) -> str:
    env = os.environ.copy()
    stamp = f"{day}T10:00:00 +0800"
    env["GIT_AUTHOR_DATE"] = stamp
    env["GIT_COMMITTER_DATE"] = stamp
    (repo / "tracked.txt").write_text(subject, encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", subject],
        check=True, capture_output=True, text=True, env=env,
    )
    return _git(repo, "rev-parse", "HEAD")


def _stale_mirror(tmp_path: Path) -> tuple[Path, str, str]:
    """造一个 main 停在 9 月、origin/main 在 11 月的上游镜像。"""
    repo = tmp_path / "upstream-mirror"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "contract@example.com")
    _git(repo, "config", "user.name", "contract")

    base = _commit(repo, "base", "2026-09-14")
    _git(repo, "tag", "v0-base")
    stale = _commit(repo, "fix(security): stale september fix", "2026-09-19")

    # 从 base 分出 11 月的新线，并让它成为 origin/main；HEAD 回到僵死 main
    _git(repo, "checkout", "-b", "november", base)
    fresh = _commit(repo, "fix(security): fresh november security fix", "2026-11-08")
    _git(repo, "update-ref", "refs/remotes/origin/main", fresh)
    _git(repo, "update-ref", "refs/remotes/upstream/main", stale)
    _git(repo, "checkout", "main")
    return repo, stale, fresh


def test_intake_picks_freshest_ref_not_stale_head(tmp_path):
    repo, stale, fresh = _stale_mirror(tmp_path)
    m = _watch()
    ref, head, date = m.resolve_upstream_ref(str(repo), m.INTAKE_REF_CANDIDATES)
    assert ref == "origin/main"
    assert head == fresh[:12]
    assert date == "2026-11-08"
    assert head != stale[:12]
    assert _git(repo, "rev-parse", "HEAD")[:12] != head  # HEAD 仍指僵死 main


def test_watch_candidates_never_include_own_origin_main(tmp_path):
    """Vermes 仓里 origin/main 是自己的主分支，watch 不能把它当上游。"""
    repo, _stale, _fresh = _stale_mirror(tmp_path)
    m = _watch()
    assert "origin/main" not in m.WATCH_REF_CANDIDATES
    ref, head, _date = m.resolve_upstream_ref(str(repo), m.WATCH_REF_CANDIDATES)
    assert ref == "upstream/main"
    assert head == _stale[:12]


def test_intake_report_uses_fresh_ref_end_to_end(tmp_path, monkeypatch):
    """端到端：报告取到 11 月修复，且不含僵死 main 上的 9 月提交。"""
    repo, _stale, fresh = _stale_mirror(tmp_path)
    m = _watch()
    out_dir = tmp_path / "reports"
    monkeypatch.setattr(m, "REPORTS_DIR", str(out_dir))
    monkeypatch.setattr(m, "MANIFEST_PATH", str(tmp_path / "no-ledger.md"))

    args = argparse.Namespace(
        since="v0-base", max=50, upstream_repo=str(repo),
        upstream_ref=None, fetch=False,
    )
    assert m.cmd_intake(args) == 0
    reports = list(out_dir.glob("upstream-intent-*.md"))
    assert len(reports) == 1
    text = reports[0].read_text(encoding="utf-8")

    assert "`origin/main`" in text
    assert "--upstream-ref origin/main" in text
    assert "fresh november security fix" in text
    assert "stale september fix" not in text
    assert fresh[:12] in text
