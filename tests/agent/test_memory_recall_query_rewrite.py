"""记忆召回查询改写 + 相似度阈值（取长 Alma 长期记忆设计）。

两条改动都是 opt-in、默认零行为变更、fail-open：

- ``rewrite_recall_query``：把自然语言提问改写成检索短查询，失败回退原 message。
  开关 ``VERMES_RECALL_QUERY_REWRITE=1``（默认关，因为召回每 turn 都跑，
  per-turn 辅助 LLM 调用会给所有用户加延迟/成本）。
- ``hybrid_retriever`` 相似度阈值：``embed_sim`` 低于下限的候选在 top_k 截断前丢弃。
  开关 ``VERMES_RECALL_MIN_SIM``（默认 None = 零行为变更），仅在有 embedding 时生效。

中文断言必须做语义校验（保留核心实体），禁止恒真断言。
"""
import hashlib

import pytest


# ── rewrite_recall_query ─────────────────────────────────────────────

class _FakeMsg:
    def __init__(self, content):
        self.content = content


class _FakeChoice:
    def __init__(self, content):
        self.message = _FakeMsg(content)


class _FakeResp:
    def __init__(self, content):
        self.choices = [_FakeChoice(content)]


def test_rewrite_recall_query_returns_rewritten_query(monkeypatch):
    from agent import memory_recall as mr

    captured = {}

    def _fake_call_llm(**kwargs):
        captured.update(kwargs)
        return _FakeResp("户外主题建构游戏 研究现状")

    monkeypatch.setattr("agent.auxiliary_client.call_llm", _fake_call_llm)

    out = mr.rewrite_recall_query("帮我回忆一下户外主题建构游戏的研究进展吧")

    assert out == "户外主题建构游戏 研究现状"
    assert captured["task"] == "query_rewrite"
    # 语义校验：改写后仍保留核心实体「户外主题建构游戏」，不是随便截断
    assert "户外主题建构游戏" in out


def test_rewrite_recall_query_fail_open_returns_original(monkeypatch):
    from agent import memory_recall as mr

    def _boom(**kwargs):
        raise RuntimeError("no provider configured")

    monkeypatch.setattr("agent.auxiliary_client.call_llm", _boom)
    msg = "帮我回忆一下户外主题建构游戏的研究进展吧"
    assert mr.rewrite_recall_query(msg) == msg


def test_rewrite_recall_query_empty_result_returns_original(monkeypatch):
    from agent import memory_recall as mr

    monkeypatch.setattr("agent.auxiliary_client.call_llm", lambda **k: _FakeResp(""))
    msg = "帮我回忆一下户外主题建构游戏的研究进展吧"
    assert mr.rewrite_recall_query(msg) == msg


def test_rewrite_recall_query_strips_prefix(monkeypatch):
    from agent import memory_recall as mr

    monkeypatch.setattr(
        "agent.auxiliary_client.call_llm", lambda **k: _FakeResp("查询: 户外主题建构游戏")
    )
    assert mr.rewrite_recall_query("随便问一句") == "户外主题建构游戏"


def test_rewrite_recall_query_empty_input_shortcircuits(monkeypatch):
    from agent import memory_recall as mr

    called = []

    def _fake(**kwargs):
        called.append(1)
        return _FakeResp("x")

    monkeypatch.setattr("agent.auxiliary_client.call_llm", _fake)
    assert mr.rewrite_recall_query("   ") == "   "
    assert called == [], "空白输入不应触发辅助模型调用"


# ── _collect_recall_sections 接线 ────────────────────────────────────

def test_collect_uses_rewritten_query_when_enabled(monkeypatch, tmp_path):
    from agent import memory_recall as mr
    import agent.hybrid_retriever as hr

    monkeypatch.setenv("VERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mr, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(
        "agent.auxiliary_client.call_llm",
        lambda **k: _FakeResp("户外主题建构游戏 研究"),
    )

    seen = []
    monkeypatch.setattr(hr, "rich_search", lambda query, top_k=3, **kw: seen.append(query) or [])

    mr._collect_recall_sections("帮我回忆一下户外主题建构游戏的研究进展")

    assert seen == ["户外主题建构游戏 研究"], "开关开启时应用改写后的查询检索"


def test_collect_uses_raw_message_when_disabled(monkeypatch, tmp_path):
    from agent import memory_recall as mr
    import agent.hybrid_retriever as hr

    monkeypatch.setenv("VERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mr, "_QUERY_REWRITE_ENABLED", False)

    called = []
    monkeypatch.setattr(
        "agent.auxiliary_client.call_llm",
        lambda **k: called.append(1) or _FakeResp("x"),
    )
    seen = []
    monkeypatch.setattr(hr, "rich_search", lambda query, top_k=3, **kw: seen.append(query) or [])

    msg = "帮我回忆一下户外主题建构游戏的研究进展"
    mr._collect_recall_sections(msg)

    assert called == [], "开关关闭时不应触发查询改写"
    assert seen == [msg], "开关关闭时应用原始 message 检索"


# ── hybrid_retriever 相似度阈值 ──────────────────────────────────────

def _seed_embeddings(db_path, rows):
    from agent.hybrid_retriever import _get_conn, _vector_to_blob

    conn = _get_conn(db_path)
    for content, vec, target in rows:
        h = hashlib.sha1(content.encode()).hexdigest()
        conn.execute(
            "INSERT INTO embeddings (content_hash, content, target, vector, created_at) "
            "VALUES (?,?,?,?,?)",
            (h, content, target, _vector_to_blob(vec), "2026-11-17T00:00:00"),
        )
    conn.commit()
    conn.close()


def test_composite_search_filters_below_floor(monkeypatch, tmp_path):
    from agent import hybrid_retriever as hr

    db_path = tmp_path / "embeddings.db"
    _seed_embeddings(db_path, [
        ("户外主题建构游戏研究", [1.0, 0.0], "memory"),   # cosine ≈ 1.0
        ("股票代码查询", [0.0, 1.0], "memory"),           # cosine = 0.0
        ("户外建构游戏教学", [0.7, 0.7], "memory"),       # cosine ≈ 0.707
    ])
    monkeypatch.setattr(hr, "_get_db_path", lambda: db_path)
    monkeypatch.setattr(hr, "_get_embedding", lambda q: [1.0, 0.0])

    results = hr._composite_search("户外主题建构游戏", top_k=5, min_embed_sim=0.5)

    contents = {r["content"] for r in results}
    assert "户外主题建构游戏研究" in contents
    assert "户外建构游戏教学" in contents
    assert "股票代码查询" not in contents, "embed_sim=0.0 < 0.5，应在截断前被滤掉"


def test_composite_search_no_floor_keeps_all(monkeypatch, tmp_path):
    from agent import hybrid_retriever as hr

    db_path = tmp_path / "embeddings.db"
    _seed_embeddings(db_path, [
        ("户外主题建构游戏研究", [1.0, 0.0], "memory"),
        ("股票代码查询", [0.0, 1.0], "memory"),
    ])
    monkeypatch.setattr(hr, "_get_db_path", lambda: db_path)
    monkeypatch.setattr(hr, "_get_embedding", lambda q: [1.0, 0.0])

    results = hr._composite_search("户外主题建构游戏", top_k=5, min_embed_sim=None)

    contents = {r["content"] for r in results}
    assert "股票代码查询" in contents, "min_embed_sim=None 应保持零行为变更（不过滤）"


def test_composite_search_floor_ignored_without_embedding(monkeypatch, tmp_path):
    """无 embedding（_get_embedding 返回 None）时，阈值必须被忽略，否则误杀全表。"""
    from agent import hybrid_retriever as hr

    db_path = tmp_path / "embeddings.db"
    _seed_embeddings(db_path, [
        ("户外主题建构游戏研究", [1.0, 0.0], "memory"),
    ])
    monkeypatch.setattr(hr, "_get_db_path", lambda: db_path)
    monkeypatch.setattr(hr, "_get_embedding", lambda q: None)  # 降级到 Jaccard

    results = hr._composite_search("户外主题建构游戏", top_k=5, min_embed_sim=0.5)

    assert len(results) >= 1, "无 embedding 时阈值不生效，仍应走 Jaccard 召回"
