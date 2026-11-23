"""存储层脱敏：embedding 落库与外发、轨迹 JSONL 落盘。

2026-11-23 凭据事故的收尾批。``append_message`` 已收口（对话正文），本文件锁另两条
同样「永久留存」的旁路：

* ``store_embedding`` —— content 既落 ``embeddings`` 表，又被 POST 给 provider 的
  ``/embeddings``。外发这条尤其隐蔽：即使库里擦干净了，明文早已发给供应商。
* ``save_trajectory`` —— 完整对话写进 JSONL，长期留在磁盘、还可能进训练样本。

两者都要求：脱敏发生在「取向量 / 写文件」之前；`content_hash` 仍按原文算，
否则 ``delete_embedding`` 传原文会删不到行，把失效向量永久留在索引里。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

TG_TOKEN = "8786082491" + ":" + "AAEbTOKENvalue_with_underscores_12345"
CPK_KEY = "cpk-" + "abcdefghijklmnopqrstu"


class _SyncThread:
    """把 daemon 线程变成同步执行，让断言拿到确定结果。"""

    def __init__(self, target=None, daemon=None, name=None, **_kw):
        self._target = target

    def start(self):
        self._target()


@pytest.fixture()
def embed_db(monkeypatch):
    """内存库 + 同步线程 + 记录 provider 实际收到的文本。"""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE embeddings (content_hash TEXT UNIQUE, content TEXT, "
        "target TEXT, vector BLOB, created_at TEXT)"
    )
    seen: list[str] = []

    import agent.hybrid_retriever as hr

    monkeypatch.setattr(hr, "_get_conn", lambda: conn)
    monkeypatch.setattr(hr, "_get_embedding", lambda text: (seen.append(text), [0.1, 0.2])[1])
    monkeypatch.setattr(hr.threading, "Thread", _SyncThread)
    yield conn, seen
    conn.close()


def test_embedding_does_not_leak_to_provider(embed_db):
    """外发链路：provider 收到的文本里不能有明文——库里擦了也来不及。"""
    conn, seen = embed_db
    import agent.hybrid_retriever as hr

    hr.store_embedding(f"用户的 key 是 {TG_TOKEN}")

    assert len(seen) == 1
    assert TG_TOKEN not in seen[0]
    assert "***" in seen[0]


def test_embedding_row_is_redacted(embed_db):
    conn, _ = embed_db
    import agent.hybrid_retriever as hr

    hr.store_embedding(f"配置 {CPK_KEY}", target="outcome:mfg")
    row = conn.execute("SELECT content, target FROM embeddings").fetchone()
    assert CPK_KEY not in row[0]
    assert row[1] == "outcome:mfg"


def test_embedding_hash_still_derived_from_plaintext(embed_db):
    """hash 必须按原文算，否则 delete_embedding 删不到（失效向量永久留索引）。"""
    import hashlib

    conn, _ = embed_db
    import agent.hybrid_retriever as hr

    text = f"配置 {CPK_KEY}"
    hr.store_embedding(text)

    expected = hashlib.sha256(text.encode()).hexdigest()
    got = conn.execute("SELECT content_hash FROM embeddings").fetchone()[0]
    assert got == expected

    hr.delete_embedding(text)
    assert conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0


def test_embedding_failure_fails_open(monkeypatch, embed_db, caplog):
    """脱敏器坏掉不能阻断 embedding，但必须留 ERROR。"""
    import logging
    import sys

    conn, seen = embed_db
    import agent.hybrid_retriever as hr

    monkeypatch.setitem(sys.modules, "agent.redact", None)
    with caplog.at_level(logging.ERROR):
        hr.store_embedding(f"key {CPK_KEY}")

    assert len(seen) == 1  # fail-open：仍然取向量
    assert any("embedding 落库脱敏不可用" in r.message for r in caplog.records)


def test_trajectory_file_holds_no_plaintext(tmp_path):
    from agent.trajectory import save_trajectory

    out = tmp_path / "traj.jsonl"
    save_trajectory(
        [
            {"from": "human", "value": f"这是我的 token {TG_TOKEN}"},
            {"from": "gpt", "value": "收到"},
        ],
        model="test-model",
        completed=True,
        filename=str(out),
    )

    text = out.read_text(encoding="utf-8")
    assert TG_TOKEN not in text
    assert "收到" in text  # 正文保留，证明是定点替换
    entry = json.loads(text.strip())
    assert entry["model"] == "test-model"
    assert entry["completed"] is True


def test_trajectory_tool_arguments_redacted(tmp_path):
    from agent.trajectory import save_trajectory

    out = tmp_path / "traj2.jsonl"
    save_trajectory(
        [{"from": "gpt", "value": json.dumps({"AGNES_API_KEY": CPK_KEY})}],
        model="m",
        completed=False,
        filename=str(out),
    )
    text = out.read_text(encoding="utf-8")
    assert CPK_KEY not in text
    json.loads(text.strip())  # 结构仍合法
