"""Slice 2: hierarchical recall pipeline (agent.memory_fabric.recall_hierarchical).

Verifies layer-ordered unification, de-duplication, and fail-closed federation
hooks. No heavy subsystems are imported — the L4 federation hook is injected as
a plain callable.
"""
import os

import pytest


@pytest.fixture
def VERMES_home(tmp_path, monkeypatch):
    h = tmp_path / "Vermes"
    h.mkdir()
    monkeypatch.setenv("VERMES_HOME", str(h))
    import agent.memory_fabric as mf

    db = mf._get_index_db()
    if db.exists():
        os.remove(db)
    # hooks are module globals — reset so tests are isolated
    mf.set_l4_federation_hook(None)
    mf.set_l3_live_hook(None)
    yield h
    mf.set_l4_federation_hook(None)
    mf.set_l3_live_hook(None)


def _seed_all_layers():
    """Index one matching entry in each of L1-L4 under the token MIG_HIER_XYZ."""
    from agent.memory_fabric import (
        L2_PROCEDURAL,
        L3_EPISODIC,
        L4_REFERENCE,
        index_note,
        record,
    )

    index_note("memory", "MIG_HIER_XYZ curated note about apples")
    # 技能描述不再经 index_skills 写入 memories（改由注册表注入），本测试
    # 验的是「层级排序」，所以直接写一条 L2 行，避免依赖已废弃的写入路径。
    record(
        {
            "source": "recall",
            "layer": L2_PROCEDURAL,
            "type": "skill_text",
            "pointer": "skill#apple",
            "fts_content": "MIG_HIER_XYZ does apple things",
        }
    )
    record(
        {
            "source": "recall",
            "layer": L3_EPISODIC,
            "type": "raw_event",
            "pointer": "recall#1",
            "fts_content": "MIG_HIER_XYZ episodic recall about apples",
        }
    )
    record(
        {
            "source": "rag",
            "layer": L4_REFERENCE,
            "type": "document",
            "pointer": "rag#1",
            "fts_content": "MIG_HIER_XYZ reference document about apples",
        }
    )


def test_recall_hierarchical_orders_layers_l1_to_l4(VERMES_home):
    from agent.memory_fabric import recall_hierarchical

    _seed_all_layers()
    hits = recall_hierarchical("MIG_HIER_XYZ", limit=10)
    layers = [h["layer"] for h in hits]
    assert layers == ["note", "procedural", "episodic", "reference"], layers


def test_recall_hierarchical_dedupes_by_pointer(VERMES_home):
    from agent.memory_fabric import index_note, recall_hierarchical

    index_note("memory", "MIG_DUP_XYZ first version")
    # same pointer (note:memory) → should replace, not duplicate
    index_note("memory", "MIG_DUP_XYZ first version updated")
    hits = recall_hierarchical("MIG_DUP_XYZ", limit=10)
    assert len(hits) == 1, hits
    assert "updated" in hits[0]["content"]


def test_recall_hierarchical_l4_federation_hook(VERMES_home):
    from agent.memory_fabric import recall_hierarchical, set_l4_federation_hook

    set_l4_federation_hook(
        lambda q, limit: [
            {
                "content": "MIG_HOOK_XYZ external kb passage",
                "pointer": "ext:kb#1",
                "source": "honcho",
                "score": 0.9,
            }
        ]
    )
    hits = recall_hierarchical("MIG_HOOK_XYZ", limit=10)
    assert len(hits) == 1
    assert hits[0]["layer"] == "reference"
    assert hits[0]["source"] == "honcho"
    assert hits[0]["content"] == "MIG_HOOK_XYZ external kb passage"


def test_recall_hierarchical_dedupes_seeded_vs_live_rag_pointer(VERMES_home):
    # A2 regression: a RAG document seeded into the fabric index (migration
    # pointer ``rag#{doc_id}#{chunk_index}``) and the SAME document returned by
    # the live L4 federation hook must de-duplicate to a single hit — they used
    # to carry different formats (``rag:documents.db#5`` vs ``rag:file#0``) and
    # silently doubled.
    from agent.memory_fabric import record, recall_hierarchical, set_l4_federation_hook

    record(
        {
            "source": "rag",
            "layer": "reference",
            "type": "document",
            "pointer": "rag#5#0",
            "fts_content": "DEDUP_XYZ seeded rag passage",
        }
    )
    set_l4_federation_hook(
        lambda q, limit: [
            {
                "content": "DEDUP_XYZ seeded rag passage",
                "pointer": "rag#5#0",
                "source": "rag",
                "score": 0.9,
            }
        ]
    )
    hits = recall_hierarchical("DEDUP_XYZ", limit=10)
    rag_hits = [h for h in hits if h["pointer"] == "rag#5#0"]
    assert len(rag_hits) == 1, rag_hits


def test_recall_hierarchical_l1_surfaces_before_l4_hook(VERMES_home):
    from agent.memory_fabric import (
        index_note,
        recall_hierarchical,
        set_l4_federation_hook,
    )

    index_note("memory", "MIG_MIX_XYZ curated note")
    set_l4_federation_hook(
        lambda q, limit: [
            {"content": "MIG_MIX_XYZ external kb", "pointer": "ext:1", "source": "honcho"}
        ]
    )
    hits = recall_hierarchical("MIG_MIX_XYZ", limit=10)
    assert len(hits) == 2
    assert hits[0]["layer"] == "note"  # curated wins over reference
    assert hits[1]["layer"] == "reference"


def test_recall_hierarchical_hook_failure_is_non_fatal(VERMES_home):
    from agent.memory_fabric import recall_hierarchical, set_l4_federation_hook

    def _boom(q, limit):
        raise RuntimeError("KB down")

    set_l4_federation_hook(_boom)
    # must not raise; returns empty (no index hits)
    assert recall_hierarchical("MIG_ANYTHING_XYZ", limit=5) == []


def test_recall_hierarchical_empty_query_returns_empty(VERMES_home):
    from agent.memory_fabric import recall_hierarchical

    assert recall_hierarchical("   ", limit=5) == []


def test_recall_hierarchical_l3_live_hook(VERMES_home):
    from agent.memory_fabric import (
        index_note,
        recall_hierarchical,
        set_l3_live_hook,
    )

    # seed an L1 note so we can verify L1 still outranks L3
    index_note("memory", "MIG_L3_XYZ curated note")
    set_l3_live_hook(
        lambda q, limit: [
            {
                "content": "MIG_L3_XYZ episodic memory",
                "pointer": "recall#1",
                "source": "recall:outcomes",
            }
        ]
    )
    hits = recall_hierarchical("MIG_L3_XYZ", limit=10)
    layers = [h["layer"] for h in hits]
    assert "episodic" in layers
    # L1 note must precede L3 episodic (layer priority)
    assert layers.index("note") < layers.index("episodic")
    epi = [h for h in hits if h["layer"] == "episodic"][0]
    assert epi["content"] == "MIG_L3_XYZ episodic memory"


def test_recall_hierarchical_l3_hook_failure_is_non_fatal(VERMES_home):
    from agent.memory_fabric import recall_hierarchical, set_l3_live_hook

    def _boom(q, limit):
        raise RuntimeError("recall down")

    set_l3_live_hook(_boom)
    # must not raise; returns empty (no index hits seeded)
    assert recall_hierarchical("MIG_L3B_XYZ", limit=5) == []
