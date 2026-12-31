"""Comprehensive unit and component tests for Memory vNext pipeline upgrades.

Covers:
1. Core stripped-token budget, persistent ``core-pins.json`` (0o600), core
   staleness exemption, and KV-cache-pure ``MEMORY.md`` map fitting + stats.
2. Dual-layer Project vs. Personal write routing (single-scope 0 extra calls,
   mixed routing, partial-failure retry recovery, dual-root watcher stops).
3. Calibrated hybrid retrieval thresholds, English-only CJK hard bypass,
   ``inspect.search(..., explain=True)``, per-layer ``relevant()`` before
   interleaving, and zero-LLM contextual query enrichment.
4. Write pipeline cost/friction upgrades (``writer_extract_model``,
   ``memory.core.max_tokens``, fast-tier extraction, transcript-trimmed
   Phase 2, ``ApplyRecords`` tool CRUD + atomic rollback, bounded sanitized
   tool-outcome digests) and DAG/compaction hardening (compaction summary
   exclusion, ``carry_branch`` guard, non-stranding ``unwritten_turns``,
   ``0o600`` permissions, and cold ``pending_turn_count(..., wait_s=...)``).
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


def _write_files(root: Path, files: dict[str, str]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# 1. Core Budget, Pinning, Decay Safety & Prompt-Cache Purity
# ---------------------------------------------------------------------------


def test_core_pins_persistence_and_permissions(tmp_path: Path):
    from openprogram.state.memory.runtime import core_pins
    from openprogram.state.memory.workspace_layout import runtime_dir

    root = tmp_path / "memory"
    root.mkdir()
    assert core_pins.load_pinned(root) == []

    # Corrupt file degrades gracefully to empty list.
    rt = runtime_dir(root)
    rt.mkdir(parents=True, exist_ok=True)
    (rt / core_pins.PINS_FILE).write_text("{not-json", encoding="utf-8")
    assert core_pins.load_pinned(root) == []

    # Pinning normalizes leading '^', deduplicates, persists atomically at 0o600.
    assert core_pins.set_pinned(root, "^rule001", True) == ["rule001"]
    assert core_pins.set_pinned(root, "rule002", True) == ["rule001", "rule002"]
    assert core_pins.set_pinned(root, "rule001", True) == ["rule001", "rule002"]
    assert core_pins.load_pinned(root) == ["rule001", "rule002"]

    pins_file = rt / core_pins.PINS_FILE
    if os.name != "nt":
        assert stat.S_IMODE(pins_file.stat().st_mode) == 0o600

    assert core_pins.set_pinned(root, "^rule001", False) == ["rule002"]
    assert core_pins.load_pinned(root) == ["rule002"]

    with pytest.raises(ValueError, match="block_id"):
        core_pins.set_pinned(root, "  ", True)


def test_core_stripped_token_budget_excludes_evidence_footnotes(tmp_path: Path):
    from openprogram.state.memory.runtime import derived_views, memory_guide

    root = tmp_path / "memory"
    # Heavy evidence footnotes (each ~40 tokens raw, ~10 tokens stripped).
    blocks = []
    for i in range(6):
        long_link = f"/s/session-very-long-identifier-000{i}#message-very-long-identifier-000{i}"
        blocks.append(
            f"Rule {i}: keep responses concise.[^e-11111111{i:02d}] ^core{i:04d}\n\n"
            f"[^e-11111111{i:02d}]: Time: `2026-12-01`; Sources: "
            f"[chat turn {i} with long label]({long_link}), "
            f"[followup {i}]({long_link}-b)\n"
        )
    _write_files(root, {"topics/core.md": "# Core\n\n" + "\n".join(blocks)})

    # With budget=120 tokens, raw text with footnotes would easily exceed 250 tokens,
    # whereas stripped prompt text is ~65 tokens so ZERO blocks should be dropped.
    result = derived_views.render_core_block(root, budget_tokens=120)
    assert result.dropped == ()
    assert 0 < result.tokens <= 120
    assert result.master_tokens == result.tokens
    rendered = memory_guide.split((root / "MEMORY.md").read_text(encoding="utf-8"))[1]
    for i in range(6):
        assert f"^core{i:04d}" in rendered


def test_core_overflow_pins_prioritized_in_file_order_and_ignores_usage_scores(tmp_path: Path):
    from openprogram.state.memory.runtime import core_pins, derived_views, memory_guide

    root = tmp_path / "memory"
    blocks = [
        f"Standing preference entry number {i} for everyday workflow. ^blk{i:03d}\n"
        for i in range(10)
    ]
    _write_files(
        root,
        {"topics/core.md": "# Core\n\n## Style\n\n" + "\n".join(blocks[:5])
         + "\n## Tools\n\n" + "\n".join(blocks[5:])},
    )
    core_pins.set_pinned(root, "blk008", True)
    core_pins.set_pinned(root, "blk003", True)

    # Passing volatile usage_scores must NOT change deterministic pinned-first output.
    res_plain = derived_views.render_core_block(root, budget_tokens=55)
    rendered_plain = memory_guide.split((root / "MEMORY.md").read_text(encoding="utf-8"))[1]

    res_with_usage = derived_views.render_core_block(
        root, budget_tokens=55, usage_scores={"blk009": 999.0, "blk000": 500.0},
    )
    rendered_with_usage = memory_guide.split((root / "MEMORY.md").read_text(encoding="utf-8"))[1]

    assert rendered_plain == rendered_with_usage
    assert res_plain == res_with_usage
    assert res_plain.tokens <= 55
    assert res_plain.master_tokens > 55
    assert set(res_plain.pinned) == {"blk003", "blk008"}
    assert "^blk003" in rendered_plain and "^blk008" in rendered_plain
    assert "## Style" in rendered_plain and "## Tools" in rendered_plain
    # Original file order preserved among kept blocks.
    assert rendered_plain.index("^blk003") < rendered_plain.index("^blk008")
    assert "blk003" not in res_plain.dropped and "blk008" not in res_plain.dropped


def test_core_staleness_exemption_and_organize_scope_triggers(tmp_path: Path, monkeypatch):
    from openprogram.state.memory import organizing
    from openprogram.state.memory.runtime import recall_usage

    root = _write_files(tmp_path / "mem", {
        "topics/core.md": (
            "# Core\n\n"
            "Always write Python type annotations.[^e-1111111111] ^core0001\n\n"
            "[^e-1111111111]: Time: `2026-01-01`; Sources: [rule](/s/s1#m1)\n"
        ),
        "topics/other.md": (
            "# Other\n\n"
            "Old note nobody recalled.[^e-2222222222] ^other001\n\n"
            "[^e-2222222222]: Time: `2026-01-01`; Sources: [note](/s/s1#m2)\n"
        ),
    })
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(organizing, "changed_topics", lambda *_a, **_k: {"topics/other.md"})

    # The counting is younger than the blocks: no recall says nothing yet.
    recall_usage.record_recalls(root, [("gone0001", "topics/gone.md")], now=now)
    assert recall_usage.classify_usage(root, ["topics/other.md"], now=now)["stale_blocks"] == []
    recall_usage._path(root).unlink()
    recall_usage.record_recalls(root, [("gone0001", "topics/gone.md")], now=now - timedelta(days=40))

    # topics/core.md is strictly exempt from stale_blocks even when >300 days old with 0 recalls.
    classified = recall_usage.classify_usage(
        root, ["topics/core.md", "topics/other.md"], now=now,
    )
    assert [b["memory_id"] for b in classified["stale_blocks"]] == ["other001"]

    # Untouched, under-budget core.md with no hot promotion candidate is NOT auto-pulled.
    scope = organizing.organize_scope(root, "base-sha", now=now)
    assert scope == ["topics/other.md"]

    # Over-budget core.md IS pulled into organize_scope.
    from openprogram.state.memory.management.config import MemoryConfig

    monkeypatch.setattr(
        organizing, "load_memory_config",
        lambda: MemoryConfig(core_max_tokens=3),
    )
    scope_over = organizing.organize_scope(root, "base-sha", now=now)
    assert "topics/core.md" in scope_over

    # organize_changed does not invoke facts consolidation or emit facts_consolidated,
    # and passes layer_context to organize_topics.
    monkeypatch.setattr(organizing, "head", lambda *_a, **_k: "head-sha")
    monkeypatch.setattr(organizing, "git_commit_state", lambda *_a, **_k: None)
    seen_kwargs: dict = {}

    def fake_organize(*_a, **kw):
        seen_kwargs.update(kw)
        return [{"tool": "commit", "status": "ok", "topic_paths": sorted(kw["touched"])}]

    monkeypatch.setattr(organizing, "organize_topics", fake_organize)
    report = organizing.organize_changed(root, agent=object(), force=True, now=now)
    assert "facts_consolidated" not in report
    assert "layer_context" in seen_kwargs and "PERSONAL" in seen_kwargs["layer_context"]


def test_memory_guide_fit_map_cache_pure_and_map_stats(tmp_path: Path):
    from openprogram.state.memory.runtime import memory_guide, recall_usage

    root = tmp_path / "mem"
    root.mkdir()
    filler = "a" * 900
    guide = (
        "# Memory map\n\nIntro.\n\n"
        f"## Alpha\n\n- `topics/alpha.md` {filler}\n\n"
        f"## Beta\n\n- `topics/beta.md` {filler}\n\n"
        f"## Gamma\n\n- `topics/gamma.md` {filler}\n"
    )
    (root / "MEMORY.md").write_text(guide, encoding="utf-8")

    # Mutating live recall_usage does not change fit_map() output (KV-cache purity).
    before = memory_guide.fit_map(guide, 1_500, root)
    for _ in range(10):
        recall_usage.record_recalls(root, [("g1", "topics/gamma.md")])
    after = memory_guide.fit_map(guide, 1_500, root)
    assert before == after

    stats_over = memory_guide.map_stats(root, limit=1_500)
    assert stats_over["budget_bytes"] == 1_500
    assert stats_over["truncated"] is True
    assert stats_over["map_bytes"] > 1_500
    assert set(stats_over["dropped_sections"]) == {"Beta", "Gamma"}

    stats_fit = memory_guide.map_stats(root, limit=10_000)
    assert stats_fit["truncated"] is False
    assert stats_fit["dropped_sections"] == []


# ---------------------------------------------------------------------------
# 2. Project vs. Personal Dual-Layer Write Routing
# ---------------------------------------------------------------------------


def test_extract_facts_scoped_parsing_and_default(tmp_path: Path, monkeypatch):
    from openprogram.state.memory.management import api

    captured: dict = {}

    from openprogram.state.memory.writer_agent import AgentResult

    class FakeAgent:
        def run(self, *, prompt, system_prompt, cwd, tools=None, max_turns=1, max_budget_usd=None):
            captured["prompt"] = prompt
            captured["system_prompt"] = system_prompt
            payload = json.dumps({
                "facts": [
                    {"text": "Project Apollo uses PostgreSQL 16.", "refs": ["/s/s1#m1"], "scope": "project"},
                    {"text": "Owner prefers dark mode everywhere.", "refs": ["/s/s1#m2"], "scope": "personal"},
                    {"text": "API port is 8080.", "refs": ["/s/s1#m3"]},
                    {"text": "Invalid scope falls back.", "refs": ["/s/s1#m4"], "scope": "weird"},
                ],
            })
            return AgentResult(
                text=payload,
                structured_output=None,
                num_turns=1,
                input_tokens=10,
                output_tokens=10,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
                anthropic_equivalent_cost_usd=0.0,
                duration_ms=5,
                duration_api_ms=5,
                stop_reason="end_turn",
                session_id="",
            )

    facts = api.extract_facts(
        tmp_path,
        agent=FakeAgent(),
        sessions=[{"observation_date": "2026-12-29", "turns": [], "refs": []}],
        project_name="Apollo",
    )
    assert "Apollo" in captured["prompt"]
    assert '"scope": "project" | "personal"' in captured["prompt"]
    assert [f["scope"] for f in facts] == ["project", "personal", "project", "project"]


def test_dual_layer_routing_single_scope_and_mixed_partial_recovery(
    tmp_path: Path, monkeypatch,
):
    import openprogram.state.memory as memory_pkg
    from openprogram.state.memory import project_layer, store, writing
    from openprogram.state.memory.runtime.state import RuntimeStateStore
    from openprogram.state.memory.waiting_turns import (
        WRITTEN_NODE_MARKER,
        WRITTEN_WORKSPACES_MARKER,
    )
    from openprogram.state.store.session.session_store import SessionStore
    import openprogram.state.store.current as current_store_mod

    personal_root = tmp_path / "personal_memory"
    project_root = tmp_path / "project_memory"
    for r in (personal_root, project_root):
        (r / "topics").mkdir(parents=True)
    db = SessionStore(tmp_path / "sessions")

    monkeypatch.setattr(memory_pkg, "is_enabled", lambda: True)
    monkeypatch.setattr(store, "root", lambda: project_layer.active_root() or personal_root)
    monkeypatch.setattr(project_layer, "write_root", lambda _sid: project_root)
    monkeypatch.setattr(project_layer, "project_name", lambda _sid: "Apollo")
    monkeypatch.setattr(current_store_mod, "current_store", lambda: db)
    monkeypatch.setattr(writing, "git_commit_state", lambda *_a, **_k: None)
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_k: object())

    def _seed(sid: str) -> None:
        db.append_message(sid, {
            "id": "u1", "role": "user",
            "content": "In Apollo we deploy with uv. Also I always prefer concise answers.",
            "timestamp": 1_700_000_001.0,
        })
        db.append_message(sid, {
            "id": "a1", "role": "assistant", "predecessor": "u1",
            "content": "Noted both your Apollo deployment tool and your style preference.",
            "timestamp": 1_700_000_002.0,
        })

    # (A) Single-scope project batch -> exactly 1 Phase-2 call (0 extra calls).
    _seed("sess-single")
    monkeypatch.setattr(
        writing, "extract_facts",
        lambda *_a, **_k: [
            {"text": "Apollo deploys with uv.", "refs": ["/s/sess-single#u1"], "scope": "project"},
        ],
    )
    phase2_calls: list[tuple[Path, str, list[dict]]] = []

    def fake_phase2(mem_dir, *, agent, sessions, facts, config, batch_commit, layer_context=""):
        phase2_calls.append((Path(mem_dir), layer_context, list(facts or [])))
        batch_commit.accept()
        batch_commit.finish()
        return ["topics/deploy.md"]

    monkeypatch.setattr(writing, "_run_write_phase_two", fake_phase2)
    with project_layer.use(project_root, write=True):
        assert writing.write_session(
            "sess-single", db.get_branch("sess-single"), token_threshold=500, force=True,
        ) is True
    assert len(phase2_calls) == 1
    assert phase2_calls[0][0] == project_root
    assert "PROJECT" in phase2_calls[0][1] and "Apollo" in phase2_calls[0][1]

    # (B) Mixed dual-layer batch with transient personal-leg failure -> retry skips project!
    _seed("sess-mixed")
    monkeypatch.setattr(
        writing, "extract_facts",
        lambda *_a, **_k: [
            {"text": "Apollo deploys with uv.", "refs": ["/s/sess-mixed#u1"], "scope": "project"},
            {"text": "Owner prefers concise answers.", "refs": ["/s/sess-mixed#u1"], "scope": "personal"},
        ],
    )
    mixed_calls: list[tuple[Path, str, list[dict]]] = []
    fail_personal = {"value": True}

    def fake_mixed_phase2(mem_dir, *, agent, sessions, facts, config, batch_commit, layer_context=""):
        mixed_calls.append((Path(mem_dir), layer_context, list(facts or [])))
        if Path(mem_dir) == personal_root and fail_personal["value"]:
            return None  # Transient personal failure after project leg committed.
        batch_commit.accept()
        batch_commit.finish()
        return ["topics/prefs.md"] if Path(mem_dir) == personal_root else ["topics/deploy.md"]

    monkeypatch.setattr(writing, "_run_write_phase_two", fake_mixed_phase2)

    # Attempt 1: project commits + partial mark recorded; personal fails -> returns False.
    with project_layer.use(project_root, write=True):
        assert writing.write_session(
            "sess-mixed", db.get_branch("sess-mixed"), token_threshold=500, force=True,
        ) is False
    assert [c[0] for c in mixed_calls] == [project_root, personal_root]
    rows_after_1 = db.get_branch("sess-mixed")
    assert all(not r.get(WRITTEN_NODE_MARKER) for r in rows_after_1)
    assert all(r.get(WRITTEN_WORKSPACES_MARKER) for r in rows_after_1)

    # Attempt 2: personal recovers; project leg is SKIPPED (not called again)!
    fail_personal["value"] = False
    mixed_calls.clear()
    with project_layer.use(project_root, write=True):
        assert writing.write_session(
            "sess-mixed", db.get_branch("sess-mixed"), token_threshold=500, force=True,
        ) is True
    assert [c[0] for c in mixed_calls] == [personal_root]
    assert "PERSONAL" in mixed_calls[0][1]
    rows_after_2 = db.get_branch("sess-mixed")
    assert all(r.get(WRITTEN_NODE_MARKER) for r in rows_after_2)
    assert all(len(r.get(WRITTEN_WORKSPACES_MARKER) or []) == 2 for r in rows_after_2)
    # Personal workspace RuntimeState counters also incremented.
    assert RuntimeStateStore(personal_root).load().local_batches >= 1
    db.close()


def test_session_watcher_target_roots_covers_project_and_personal(tmp_path: Path, monkeypatch):
    from openprogram.state.memory import project_layer, session_watcher, store

    personal_root = tmp_path / "personal"
    project_root = tmp_path / "project"
    personal_root.mkdir()
    project_root.mkdir()

    monkeypatch.setattr(store, "root", lambda: personal_root)
    monkeypatch.setattr(project_layer, "write_root", lambda sid: project_root if sid == "proj-s" else None)

    assert session_watcher._target_roots("proj-s") == (project_root, personal_root)
    assert session_watcher._target_roots("pers-s") == (personal_root,)


# ---------------------------------------------------------------------------
# 3. Calibrated Hybrid Retrieval, Explainability & Contextual Query Enrichment
# ---------------------------------------------------------------------------


def test_embedding_model_spec_calibrated_thresholds():
    from openprogram.state.memory.retrieval import embedding_model

    specs = {
        "all-minilm": (0.45, 0.10, False),
        "multilingual-e5-small": (0.88, 0.03, True),
        "custom-org/custom-e5-base": (0.88, 0.03, True),
        "bge-small-zh": (0.55, 0.08, True),
        "paraphrase-multilingual-minilm": (0.48, 0.10, True),
        "custom-org/unknown-embedder": (0.45, 0.10, False),
        "custom-org/my-multilingual-embedder": (0.45, 0.10, True),
    }
    for name, (exp_min, exp_margin, exp_multi) in specs.items():
        spec = embedding_model.resolve_model_spec(name)
        assert spec.min_similarity == pytest.approx(exp_min), name
        assert spec.score_margin == pytest.approx(exp_margin), name
        assert spec.multilingual is exp_multi, name


def test_hybrid_cjk_hard_bypass_and_explain_contract(tmp_path: Path, monkeypatch):
    from openprogram.state.memory.retrieval import embedding_model, inspect

    root = _write_files(tmp_path / "mem", {
        "topics/infra.md": (
            "# Infra\n\n"
            "PostgreSQL 生产集群运行在上海机房主库。 ^pg000001\n\n"
            "咖啡机每天早上八点自动清洗。 ^coffee01\n"
        ),
    })
    inspect._clear_search_index_cache_for_tests()
    en_only = embedding_model.resolve_model_spec("all-minilm")
    monkeypatch.setattr(embedding_model, "resolve_model_spec", lambda _m=None: en_only)
    monkeypatch.setattr(inspect, "embedding_is_available", lambda: True)

    emb_called = []
    monkeypatch.setattr(
        inspect, "_embedding_search",
        lambda *_a, **_k: emb_called.append(True) or [],
    )

    explained = inspect.search(
        root, "上海机房主库", method="hybrid", top_k=5, explain=True,
    )
    assert emb_called == [], "English-only embedding must be bypassed on CJK query"
    assert explained["method"] == "hybrid"
    assert explained["resolved_method"] == "bm25"
    assert explained["embedding_model"] == en_only.model_id
    assert explained["multilingual"] is False
    assert explained["cjk_bypassed"] is True
    assert [hit["event_id"] for hit in explained["results"]] == ["pg000001"]
    assert explained["results"][0]["passed_recall"] is True
    assert explained["results"][0]["filter_reason"] is None
    assert isinstance(explained["filtered_out"], list)


def test_partition_relevant_per_channel_gates_bypass_rrf_compression():
    from openprogram.state.memory.local_backend import partition_relevant

    # Compressed RRF final_scores sit in 0.015..0.016 (ratio > 0.94 even for noise!).
    # Per-channel evaluation must keep valid BM25 or valid calibrated embedding hits
    # and reject weak lexical + weak semantic noise with explicit filter_reason.
    hits = [
        {
            "event_id": "good_lex", "path": "topics/a.md", "content": "Postgres port 5432",
            "matched_by": ["bm25", "embedding"],
            "final_score": 0.0164, "lexical_score": 1.0, "coverage": 0.80, "similarity": 0.58,
        },
        {
            "event_id": "good_emb", "path": "topics/b.md", "content": "Relational DB listening on 5432",
            "matched_by": ["embedding"],
            "final_score": 0.0158, "similarity": 0.52,
        },
        {
            "event_id": "noisy_emb", "path": "topics/c.md", "content": "Unrelated coffee machine",
            "matched_by": ["embedding"],
            "final_score": 0.0155, "similarity": 0.31,
        },
        {
            "event_id": "noisy_lex", "path": "topics/d.md", "content": "Random weak word overlap",
            "matched_by": ["bm25"],
            "final_score": 0.0154, "lexical_score": 0.25, "coverage": 0.20,
        },
    ]
    kept, dropped = partition_relevant(hits, min_similarity=0.45, score_margin=0.10)
    assert [h["event_id"] for h in kept] == ["good_lex", "good_emb"]
    reasons = {h["event_id"]: h["filter_reason"] for h in dropped}
    assert reasons["noisy_emb"] == "low_similarity"
    assert reasons["noisy_lex"] == "low_coverage"


def test_layered_memory_filters_relevant_per_layer_before_interleaving(tmp_path: Path, monkeypatch):
    from openprogram.state.memory.retrieval import inspect
    from openprogram.state.memory.retrieval.layers import Layer, LayeredMemory

    proj = tmp_path / "proj"
    pers = tmp_path / "pers"
    proj.mkdir()
    pers.mkdir()

    def fake_search(root, query, **kwargs):
        if Path(root) == proj:
            # 3 noisy project hits with low coverage (<0.35) that would steal top_k slots.
            return {
                "method": "bm25",
                "results": [
                    {"event_id": f"noise{i}", "path": f"topics/n{i}.md",
                     "content": f"noisy {i}", "score": 0.9 - i * 0.05, "coverage": 0.15}
                    for i in range(3)
                ],
            }
        # 2 strong personal hits.
        return {
            "method": "bm25",
            "results": [
                {"event_id": "p1", "path": "topics/prefs.md", "content": "Strong personal 1",
                 "score": 1.0, "coverage": 0.9},
                {"event_id": "p2", "path": "topics/prefs.md", "content": "Strong personal 2",
                 "score": 0.85, "coverage": 0.8},
            ],
        }

    monkeypatch.setattr(inspect, "search", fake_search)
    layered = LayeredMemory([Layer("project", proj), Layer("personal", pers)])
    res = layered.search("query", top_k=2, filter_relevant=True)
    assert [h["event_id"] for h in res["results"]] == ["p1", "p2"]
    assert all(h["layer"] == "personal" for h in res["results"])


def test_contextual_query_enrichment_anaphoric_vs_pure_acks(tmp_path: Path):
    from openprogram.runtime.conversation.turn_runtime.preparation import (
        _enrich_recall_context_terms,
    )
    from openprogram.state.memory.retrieval import inspect

    history = [
        {"role": "user", "content": "帮我看看 Redis Sentinel 主从切换配置", "source": "chat"},
        {"role": "assistant", "content": "Sentinel 监控 mymaster 节点，quorum 设置为 2。", "source": "chat"},
        {"role": "assistant", "content": "compaction summary noise", "source": "compaction"},
    ]

    # Pure acks stay strictly silent (0 context terms).
    for ack in ("ok 继续", "thanks", "ok, got it", "that's fine", "收到！", "好的，继续"):
        assert _enrich_recall_context_terms(ack, history) == [], ack

    # Long self-contained non-anaphoric query does not enrich.
    assert _enrich_recall_context_terms(
        "Configure Kubernetes horizontal pod autoscaler metrics threshold", history,
    ) == []

    # Anaphoric follow-up enriches from last 1-2 turns (capped at 6 terms, skipping compaction).
    terms = _enrich_recall_context_terms("按上次那个方案改一下", history)
    assert 1 <= len(terms) <= 6
    assert "redis" in terms or "sentinel" in terms
    assert "compaction" not in terms

    # End-to-end BM25 recall with context_terms finds the block for an anaphoric query.
    root = _write_files(tmp_path / "mem", {
        "topics/redis.md": (
            "# Redis\n\n"
            "Redis Sentinel uses quorum 2 with mymaster failover timeout 5000ms. ^red00001\n\n"
            "Kitchen espresso grinder setting is 4. ^coff0001\n"
        ),
    })
    inspect._clear_search_index_cache_for_tests()
    res = inspect.search(root, "按上次那个方案改一下", method="bm25", context_terms=terms)
    assert res["results"] and res["results"][0]["event_id"] == "red00001"


# ---------------------------------------------------------------------------
# 4. Lower-Cost, Lower-Friction Write Pipeline & DAG/Compaction Hardening
# ---------------------------------------------------------------------------


def test_config_extract_model_and_core_max_tokens_aliases():
    from openprogram.state.memory.management.config import load_memory_config

    cfg_nested = load_memory_config({
        "memory": {
            "core": {"max_tokens": 2500},
            "core_max_tokens": 1800,
            "writer": {"extract_model": "openai/gpt-4o-mini"},
        },
    })
    assert cfg_nested.core_max_tokens == 2500
    assert cfg_nested.writer_extract_model == "openai/gpt-4o-mini"

    cfg_legacy = load_memory_config({"memory": {"core_max_tokens": 1800}})
    assert cfg_legacy.core_max_tokens == 1800


def test_fast_tier_model_selection_and_fallback(monkeypatch):
    from openprogram.models.providers.types import Model
    from openprogram.runtime.conversation import memory_agent

    fast_model = Model(
        id="gpt-4o-mini", name="gpt-4o-mini", api="openai-completions",
        provider="openai", base_url="https://api.openai.com/v1",
    )
    chat_model = Model(
        id="claude-sonnet", name="claude-sonnet", api="anthropic-messages",
        provider="anthropic", base_url="https://api.anthropic.com",
    )
    monkeypatch.setattr(
        "openprogram.runtime.agent_registry.manager.get_default",
        lambda: SimpleNamespace(id="main"),
    )
    monkeypatch.setattr(
        "openprogram.runtime.conversation.model_tools.load_agent_profile",
        lambda _aid: SimpleNamespace(model="anthropic/claude-sonnet"),
    )
    monkeypatch.setattr(
        "openprogram.runtime.conversation.model_tools.resolve_model",
        lambda _p, ov=None: fast_model if ov == "openai/gpt-4o-mini" else chat_model,
    )

    # Fast tier ready -> selects fast model with used_fast_tier=True.
    monkeypatch.setattr(memory_agent, "_select_fast_model", lambda _p: fast_model)
    agent_fast = memory_agent.OpenProgramAgent(f"{memory_agent.FAST_MODEL_PREFIX}|anthropic/claude-sonnet")
    assert agent_fast.model.id == "gpt-4o-mini"
    assert agent_fast.used_fast_tier is True

    # Fast tier unavailable -> gracefully falls back with used_fast_tier=False.
    monkeypatch.setattr(memory_agent, "_select_fast_model", lambda _p: None)
    agent_fb = memory_agent.OpenProgramAgent(f"{memory_agent.FAST_MODEL_PREFIX}|anthropic/claude-sonnet")
    assert agent_fb.model.id == "claude-sonnet"
    assert agent_fb.used_fast_tier is False


def test_trim_sessions_to_facts_keeps_cited_turns_plus_one_neighbor():
    from openprogram.state.memory import chat_references
    from openprogram.state.memory.management.api import trim_sessions_to_facts

    turns = [
        {"role": "user", "content": f"Turn {i}"}
        for i in range(10)
    ]
    refs = [chat_references.ref("s1", f"m{i}") for i in range(10)]
    sessions = [{"observation_date": "2026-12-29", "turns": turns, "refs": refs}]
    facts = [{"text": "Fact from m5", "refs": ["/s/s1#m5"]}]

    trimmed = trim_sessions_to_facts(sessions, facts)
    assert trimmed[0]["refs"] == [
        chat_references.ref("s1", "m4"),
        chat_references.ref("s1", "m5"),
        chat_references.ref("s1", "m6"),
    ]
    assert [t["content"] for t in trimmed[0]["turns"]] == ["Turn 4", "Turn 5", "Turn 6"]


def test_apply_records_tool_crud_and_atomic_rollback(tmp_path: Path, chats):
    from openprogram.state.memory.management.tools import management_tools
    from openprogram.state.memory.management.workspace import MemoryWorkspace

    chats.say("s1", "m1", "We use Postgres 16 in production.")
    chats.say("s1", "m2", "We upgraded to Postgres 17 in production.")
    workspace = MemoryWorkspace(tmp_path / "memory")
    audit: list[dict] = []
    try:
        handlers = {d.name: d.handler for d in management_tools(workspace, audit)}
        apply_records = handlers["ApplyRecords"]

        # Create a record without hand-writing ^block-id or [^eN].
        created = asyncio.run(apply_records({
            "memory_changes": [{
                "op": "create_record",
                "destination": {
                    "topic_path": "topics/infra.md",
                    "headings": ["Infra", "Database"],
                    "position": "end",
                },
                "content": "Production runs PostgreSQL 16.",
                "time": "2026-12-29",
                "sources": [{"label": "db setup", "source": "/s/s1#m1"}],
            }],
        }))
        assert not created["is_error"], created
        text = (workspace.stage_dir / "topics" / "infra.md").read_text(encoding="utf-8")
        assert "Production runs PostgreSQL 16." in text
        assert "[^e-" in text and "^" in text
        assert workspace.check_edits(None) is None

        # Parse assigned block_id and update it.
        payload = json.loads(created["content"][0]["text"].splitlines()[0])
        block_id = next(iter(payload["block_ids"].values()))
        updated = asyncio.run(apply_records({
            "memory_changes": [{
                "op": "update_record",
                "memory_id": block_id,
                "content": "Production runs PostgreSQL 17.",
                "time": "2026-12-30",
                "sources": [{"label": "db upgrade", "source": "/s/s1#m2"}],
            }],
        }))
        assert not updated["is_error"], updated
        text_after = (workspace.stage_dir / "topics" / "infra.md").read_text(encoding="utf-8")
        assert "PostgreSQL 17" in text_after and "PostgreSQL 16" not in text_after

        # Failed batch rolls back staged topics/ atomically (leaving PostgreSQL 17 untouched).
        failed = asyncio.run(apply_records({
            "memory_changes": [
                {
                    "op": "delete_record",
                    "memory_id": block_id,
                },
                {
                    "op": "update_record",
                    "memory_id": "nonexistent999",
                    "content": "Should fail and roll back the delete above.",
                },
            ],
        }))
        assert failed["is_error"]
        assert "PostgreSQL 17" in (workspace.stage_dir / "topics" / "infra.md").read_text(encoding="utf-8")
    finally:
        workspace.close()


def test_bounded_sanitized_tool_outcome_digests():
    from openprogram.state.memory import writing

    long_err = "migration failed " + ("x" * 1000)
    secret_output = "API_KEY=sk-proj-1234567890abcdefghijklmnopqrstuvwxyz12345678"
    messages = [
        {
            "id": "a1", "role": "assistant", "content": "Done editing.",
            "timestamp": 1_700_000_001.0,
            "turn_files": {"files": [{"path": "/repo/app.py", "op": "modify"}]},
            "extra": {
                "blocks": [
                    {
                        "type": "tool",
                        "tool": "edit_file",
                        "tool_call_id": "tc1",
                        "input": {"file_path": "/repo/app.py"},
                        "result": "ok",
                        "is_error": False,
                    },
                    {
                        "type": "tool",
                        "tool": "bash",
                        "tool_call_id": "tc2",
                        "input": {"command": "pytest"},
                        "result": long_err,
                        "is_error": True,
                    },
                    {
                        "type": "tool",
                        "tool": "bash",
                        "tool_call_id": "tc3",
                        "input": {"command": f"echo {secret_output}"},
                        "result": secret_output,
                        "is_error": True,
                    },
                ],
            },
        },
    ]
    records = writing._records("s1", messages)
    assert len(records) == 1
    body = records[0].content
    assert "Done editing." in body
    assert "[Tool outcomes:" in body and "edit_file" in body and "/repo/app.py" in body
    assert "sk-proj-" not in body
    # Digest portion bounded to <= 400 chars (+ bracket/header overhead).
    digest_part = body.split("[Tool outcomes:", 1)[1]
    assert len(digest_part) <= 420


def test_compaction_summary_excluded_from_memory_and_carry_branch(tmp_path: Path):
    from openprogram.state.memory.chat_references import is_runtime_turn
    from openprogram.state.memory.runtime.online import unwritten_turns
    from openprogram.state.memory.runtime.state import ChatTurn
    from openprogram.state.store.session.session_store import SessionStore

    for summary_row in (
        {"id": "c1", "role": "assistant", "content": "Summary", "source": "compaction"},
        {"id": "c2", "role": "assistant", "content": "Summary", "type": "compactionSummary"},
        {"id": "c3", "role": "assistant", "content": "Summary", "compaction": {"mode": "auto"}},
        {"id": "c4", "role": "assistant", "content": "Summary", "covers_ids": ["u1", "a1"]},
        {"id": "c5", "role": "assistant", "content": "Summary", "token_model": "context/summary"},
    ):
        assert is_runtime_turn(summary_row) is True, summary_row

    # Summary node with covers_ids must never trigger carry_branch on SessionStore.
    store = SessionStore(tmp_path / "sessions")
    try:
        store.append_message("s1", {"id": "u1", "role": "user", "content": "hello", "timestamp": 1.0})
        store.append_message(
            "s1", {"id": "a1", "role": "assistant", "content": "world", "predecessor": "u1", "timestamp": 2.0},
        )
        store.append_message(
            "s1",
            {
                "id": "sum1", "role": "assistant", "content": "compacted",
                "predecessor": "a1", "source": "compaction", "covers_ids": ["u1", "a1"],
                "timestamp": 3.0,
            },
        )
        # Active branch head should NOT lose/carry branch onto summary weirdly.
        branch_ids = [r["id"] for r in store.get_branch("s1")]
        assert "u1" in branch_ids and "a1" in branch_ids
    finally:
        store.close()

    # unwritten_turns never strands earlier unmarked turns behind a newer marked turn.
    turns = [
        ChatTurn("s1", "m1", "user", "first", "2026-12-29T00:00:00Z"),
        ChatTurn("s1", "m2", "assistant", "second", "2026-12-29T00:00:01Z"),
        ChatTurn("s1", "m3", "user", "third", "2026-12-29T00:00:02Z"),
    ]
    assert [t.message_id for t in unwritten_turns(turns, {"m3"})] == ["m1", "m2"]


def test_ingest_state_and_writer_status_permissions_and_cold_pending_count(
    tmp_path: Path, monkeypatch,
):
    from openprogram.state.memory import ingest_state
    from openprogram.state.memory.runtime import writer_status
    from openprogram.state.store.session.session_store import SessionStore

    # ingest_state writes 0o600.
    state_file = tmp_path / "ingest-state.json"
    ingest_state.save_state(ingest_state.empty_state(), state_file)
    if os.name != "nt":
        assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    # writer_status writes 0o600 and supports cold wait_s count.
    from openprogram.state.memory.workspace_layout import runtime_dir

    mem_root = tmp_path / "memory"
    (mem_root / "topics").mkdir(parents=True)
    writer_status.record_success(mem_root)
    status_file = runtime_dir(mem_root) / writer_status.STATUS_FILE
    if os.name != "nt":
        assert stat.S_IMODE(status_file.stat().st_mode) == 0o600

    db = SessionStore(tmp_path / "sessions")
    try:
        db.append_message("cold-1", {"id": "u1", "role": "user", "content": "remember this", "timestamp": 1.0})
        db.append_message(
            "cold-1",
            {"id": "a1", "role": "assistant", "predecessor": "u1", "content": "will do", "timestamp": 2.0},
        )
        # Cold call with wait_s computes an accurate non-None pending count.
        count, unknown = writer_status.pending_turn_count(mem_root, db, wait_s=3.0)
        assert count == 2
        assert unknown == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 5. Review Regression Tests (ApplyRecords, Dual-Layer Retry Safety, Explain, Facts)
# ---------------------------------------------------------------------------


def test_declined_treats_apply_records_and_move_errors_as_failed_not_declined():
    from openprogram.state.memory import writing

    assert writing._declined([
        {"tool": "ApplyRecords", "status": "error"},
        {"tool": "agent", "status": "ok"},
    ]) is False
    assert writing._declined([
        {"tool": "Move", "status": "error"},
        {"tool": "agent", "status": "ok"},
    ]) is False
    assert writing._declined([
        {"tool": "Read", "status": "ok"},
        {"tool": "agent", "status": "ok"},
    ]) is True


def test_apply_records_preserves_minted_ids_across_calls_links_and_commit(
    tmp_path: Path, chats,
):
    from openprogram.state.memory.management.agent import _baseline
    from openprogram.state.memory.management.tools import management_tools
    from openprogram.state.memory.management.workspace import MemoryWorkspace

    chats.say("s1", "m1", "Alpha service uses port 8001.")
    chats.say("s1", "m2", "Beta service uses port 8002.")
    chats.say("s1", "m3", "Gateway routes traffic to Alpha.")
    chats.say("s1", "m4", "Beta upgraded to port 8022.")

    workspace = MemoryWorkspace(tmp_path / "memory")
    audit: list[dict] = []
    try:
        baseline = _baseline(workspace)
        assert baseline is not None
        workspace.turn_baseline = baseline
        handlers = {d.name: d.handler for d in management_tools(workspace, audit)}
        apply_records = handlers["ApplyRecords"]

        # Call 1: create two records A and B.
        res1 = asyncio.run(apply_records({
            "memory_changes": [
                {
                    "op": "create_record",
                    "destination": {
                        "topic_path": "topics/a.md",
                        "headings": ["Alpha"],
                        "position": "end",
                    },
                    "content": "Alpha service runs on port 8001.",
                    "time": "2026-12-29",
                    "sources": [{"label": "alpha", "source": "/s/s1#m1"}],
                },
                {
                    "op": "create_record",
                    "destination": {
                        "topic_path": "topics/b.md",
                        "headings": ["Beta"],
                        "position": "end",
                    },
                    "content": "Beta service runs on port 8002.",
                    "time": "2026-12-29",
                    "sources": [{"label": "beta", "source": "/s/s1#m2"}],
                },
            ],
        }))
        assert not res1["is_error"], res1
        ids1 = json.loads(res1["content"][0]["text"].splitlines()[0])["block_ids"]
        a_text = (workspace.stage_dir / "topics" / "a.md").read_text(encoding="utf-8")
        b_text = (workspace.stage_dir / "topics" / "b.md").read_text(encoding="utf-8")
        id_a = next(bid for bid in ids1.values() if f"^{bid}" in a_text)
        id_b = next(bid for bid in ids1.values() if f"^{bid}" in b_text)

        # Call 2: create record C linking to A's minted block ID; must NOT rewrite id_a or id_b.
        res2 = asyncio.run(apply_records({
            "memory_changes": [{
                "op": "create_record",
                "destination": {
                    "topic_path": "topics/c.md",
                    "headings": ["Gateway"],
                    "position": "end",
                },
                "content": f"Gateway forwards requests to [Alpha](a.md#^{id_a}).",
                "time": "2026-12-29",
                "sources": [{"label": "gateway", "source": "/s/s1#m3"}],
            }],
        }))
        assert not res2["is_error"], res2
        assert f"^{id_a}" in (workspace.stage_dir / "topics" / "a.md").read_text(encoding="utf-8")
        assert f"^{id_b}" in (workspace.stage_dir / "topics" / "b.md").read_text(encoding="utf-8")

        # Call 3: update record B using id_b returned from Call 1 (must not hit MEMORY_NOT_FOUND).
        res3 = asyncio.run(apply_records({
            "memory_changes": [{
                "op": "update_record",
                "memory_id": id_b,
                "content": "Beta service upgraded to port 8022.",
                "time": "2026-12-30",
                "sources": [{"label": "beta upgrade", "source": "/s/s1#m4"}],
            }],
        }))
        assert not res3["is_error"], res3

        # check_edits and commit_edits both succeed and keep minted IDs & cross-file link intact.
        assert workspace.check_edits(baseline) is None
        workspace.commit_edits(*baseline)
        assert f"^{id_a}" in (workspace.memory_dir / "topics" / "a.md").read_text(encoding="utf-8")
        assert f"^{id_b}" in (workspace.memory_dir / "topics" / "b.md").read_text(encoding="utf-8")
        assert f"[Alpha](a.md#^{id_a})" in (workspace.memory_dir / "topics" / "c.md").read_text(encoding="utf-8")
    finally:
        workspace.close()


def test_dual_layer_retry_dedup_validation_and_counter_isolation(
    tmp_path: Path, monkeypatch,
):
    import openprogram.state.memory as memory_pkg
    from openprogram.state.memory import project_layer, store, writing
    from openprogram.state.memory.management.transaction import TransactionError
    from openprogram.state.memory.runtime import batch_sources, writer_status
    from openprogram.state.memory.runtime.state import RuntimeStateStore
    from openprogram.state.memory.waiting_turns import (
        WRITTEN_NODE_MARKER,
        WRITTEN_WORKSPACES_MARKER,
    )
    import openprogram.state.store.current as current_store_mod
    from openprogram.state.store.session.session_store import SessionStore

    personal_root = tmp_path / "personal_memory"
    project_root = tmp_path / "project_memory"
    for r in (personal_root, project_root):
        (r / "topics").mkdir(parents=True)
    db = SessionStore(tmp_path / "sessions")

    monkeypatch.setattr(memory_pkg, "is_enabled", lambda: True)
    monkeypatch.setattr(store, "root", lambda: project_layer.active_root() or personal_root)
    monkeypatch.setattr(project_layer, "write_root", lambda _sid: project_root)
    monkeypatch.setattr(project_layer, "project_name", lambda _sid: "Apollo")
    monkeypatch.setattr(current_store_mod, "current_store", lambda: db)
    monkeypatch.setattr(writing, "git_commit_state", lambda *_a, **_k: None)
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_k: object())

    def _seed(sid: str) -> list[dict]:
        db.append_message(sid, {
            "id": "u1", "role": "user",
            "content": "In Apollo we deploy with uv. Also I always prefer concise answers.",
            "timestamp": 1_700_000_001.0,
        })
        db.append_message(sid, {
            "id": "a1", "role": "assistant", "predecessor": "u1",
            "content": "Understood.",
            "timestamp": 1_700_000_002.0,
        })
        return db.get_branch(sid)

    try:
        # --- 3a: Retry with STALE messages snapshot + project-only Phase 1 skips duplicate project write ---
        stale_snapshot = _seed("sess-3a")
        calls_3a: list[Path] = []
        attempt = {"n": 0}

        def extract_3a(*_a, **_k):
            attempt["n"] += 1
            if attempt["n"] == 1:
                return [
                    {"text": "Apollo uses uv.", "refs": ["/s/sess-3a#u1"], "scope": "project"},
                    {"text": "Owner prefers concise replies.", "refs": ["/s/sess-3a#u1"], "scope": "personal"},
                ]
            # Retry emits only project facts.
            return [{"text": "Apollo uses uv.", "refs": ["/s/sess-3a#u1"], "scope": "project"}]

        def phase2_3a(mem_dir, *, agent, sessions, facts, config, batch_commit, layer_context=""):
            calls_3a.append(Path(mem_dir))
            if Path(mem_dir) == personal_root:
                return None  # Fail personal leg on attempt 1.
            batch_commit.accept()
            batch_commit.finish()
            return ["topics/deploy.md"]

        monkeypatch.setattr(writing, "extract_facts", extract_3a)
        monkeypatch.setattr(writing, "_run_write_phase_two", phase2_3a)
        with project_layer.use(project_root, write=True):
            assert writing.write_session("sess-3a", stale_snapshot, token_threshold=500, force=True) is False
        proj_batches_after_1 = RuntimeStateStore(project_root).load().local_batches
        assert calls_3a == [project_root, personal_root]

        # Attempt 2 passes the STALE snapshot (no partial mark in memory) -> must read live DB & skip project!
        calls_3a.clear()
        with project_layer.use(project_root, write=True):
            assert writing.write_session("sess-3a", stale_snapshot, token_threshold=500, force=True) is True
        assert calls_3a == []
        assert RuntimeStateStore(project_root).load().local_batches == proj_batches_after_1
        assert all(r.get(WRITTEN_NODE_MARKER) for r in db.get_branch("sess-3a"))

        # --- 3b-i: Secondary leg validates source changes & rejects CONCURRENT_UPDATE before install ---
        msgs_3b1 = _seed("sess-3b1")
        monkeypatch.setattr(
            writing, "extract_facts",
            lambda *_a, **_k: [
                {"text": "Owner prefers concise replies.", "refs": ["/s/sess-3b1#u1"], "scope": "personal"},
            ],
        )

        def phase2_mutate_source(mem_dir, *, agent, sessions, facts, config, batch_commit, layer_context=""):
            # Simulate concurrent user edit before personal install.
            db.update_node("sess-3b1", "u1", output="Edited concurrently!")
            batch_commit.validate()  # Must raise CONCURRENT_UPDATE!
            return ["topics/prefs.md"]

        monkeypatch.setattr(writing, "_run_write_phase_two", phase2_mutate_source)
        with project_layer.use(project_root, write=True):
            with pytest.raises(TransactionError) as exc_info:
                writing.write_session("sess-3b1", msgs_3b1, token_threshold=500, force=True)
        assert exc_info.value.code == "CONCURRENT_UPDATE"

        # --- 3b-ii: Personal-only batch marks personal_ws_id inside accept(), survives final mark failure
        #            without duplicating personal writes, records personal writer_status, and leaves project counters untouched ---
        msgs_3b2 = _seed("sess-3b2")
        monkeypatch.setattr(
            writing, "extract_facts",
            lambda *_a, **_k: [
                {"text": "Owner prefers concise replies.", "refs": ["/s/sess-3b2#u1"], "scope": "personal"},
            ],
        )
        proj_batches_before = RuntimeStateStore(project_root).load().local_batches
        pers_calls: list[Path] = []

        def phase2_personal(mem_dir, *, agent, sessions, facts, config, batch_commit, layer_context=""):
            pers_calls.append(Path(mem_dir))
            batch_commit.accept()
            batch_commit.finish()
            return ["topics/prefs.md"]

        orig_mark = batch_sources.BatchSources.mark
        fail_final_mark = {"value": True}

        def flaky_mark(self, batch, *, completed_workspaces=None):
            if fail_final_mark["value"]:
                fail_final_mark["value"] = False
                raise TransactionError("CONCURRENT_UPDATE", "transient lock", retryable=True)
            return orig_mark(self, batch, completed_workspaces=completed_workspaces)

        monkeypatch.setattr(writing, "_run_write_phase_two", phase2_personal)
        monkeypatch.setattr(batch_sources.BatchSources, "mark", flaky_mark)

        with project_layer.use(project_root, write=True):
            with pytest.raises(TransactionError):
                writing.write_session("sess-3b2", msgs_3b2, token_threshold=500, force=True)
        assert pers_calls == [personal_root]
        # Personal workspace ID is already persisted in WRITTEN_WORKSPACES_MARKER!
        assert all(r.get(WRITTEN_WORKSPACES_MARKER) for r in db.get_branch("sess-3b2"))

        # Retry finalizes without duplicating personal write!
        with project_layer.use(project_root, write=True):
            assert writing.write_session("sess-3b2", db.get_branch("sess-3b2"), token_threshold=500, force=True) is True
        assert pers_calls == [personal_root], "personal leg must not run a second time after partial mark"
        assert RuntimeStateStore(project_root).load().local_batches == proj_batches_before
        assert writer_status.status(personal_root)["last_success_at"] is not None
    finally:
        db.close()


def test_explain_non_hybrid_defaults_matched_by_and_facts_broken_alt_branch(tmp_path: Path):
    from openprogram.state.memory.retrieval import inspect
    from openprogram.state.store.session.session_store import SessionStore, facts

    # 1. Non-hybrid explain=True populates matched_by=["bm25"] for UI badges.
    mem_root = _write_files(tmp_path / "mem", {
        "topics/infra.md": (
            "# Infra\n\n"
            "PostgreSQL runs on port 5432 with WAL archiving. ^pg000001\n\n"
            "Espresso grinder set to 4 for dark roast. ^coff0001\n"
        ),
    })
    inspect._clear_search_index_cache_for_tests()
    explained = inspect.search(mem_root, "PostgreSQL port 5432", method="bm25", explain=True)
    assert explained["results"]
    assert explained["results"][0]["matched_by"] == ["bm25"]
    for item in explained["filtered_out"]:
        assert item["matched_by"] == ["bm25"]

    # 2. When head_id is a scheduled branch and an alternate live branch has a broken chain,
    #    compute_facts reports memory=None (unknown) instead of [] (0 pending turns).
    db = SessionStore(tmp_path / "sessions")
    try:
        db.append_message("sched-broken", {"id": "u0", "role": "user", "content": "hi", "timestamp": 1.0})
        db.append_message("sched-broken", {"id": "sched1", "role": "user", "content": "cron", "predecessor": "u0", "source": "scheduler", "timestamp": 2.0})
        db.append_message("sched-broken", {"id": "alt1", "role": "assistant", "content": "orphan reply", "predecessor": "u0", "timestamp": 3.0})
        db.set_head("sched-broken", "sched1")
        # Break the alternate branch's predecessor chain (assistant reply without predecessor).
        db.update_node("sched-broken", "alt1", predecessor=None)
        _log, idx = db._open("sched-broken")
        computed = facts.compute_facts(idx, "sched-broken")
        assert computed["memory"] is None
    finally:
        db.close()
