"""Unit tests for CLM-Epoch telemetry, KV-cache hit rate stats, and Epoch v2 compaction rows."""
from __future__ import annotations

import openprogram.interfaces.server.server as _srv  # noqa: F401
from openprogram.interfaces.server.server_runtime.context_stats import _cache_telemetry_fields
from openprogram.interfaces.server.websocket_actions.session import splice_compaction_event_rows
from openprogram.runtime.context.compaction.epoch import (
    EPOCH_SCHEMA_VERSION,
    EpochIndexEntry,
    EpochPayload,
    PinnedItem,
    VerifiedDirective,
)
from openprogram.runtime.context.compaction.persistence import Persister
from openprogram.runtime.context.compaction.staging import stage_note, stage_pin, stage_prune
from openprogram.runtime.context.token_accounting import session_stats as cs
from openprogram.state.store.session.session_store import SessionStore


def test_cache_telemetry_fields_computes_last_turn_and_falls_back_cleanly():
    fields = _cache_telemetry_fields(
        {"input_tokens": 5_000, "cache_read": 40_000, "cache_create": 5_000},
        {"cache_hit_rate": 0.72, "cache_read_total": 120_000},
    )
    assert fields["cache_read"] == 40_000
    assert fields["cache_create"] == 5_000
    assert fields["last_turn_hit_rate"] == 0.8
    assert fields["cache_hit_rate"] == 0.72
    assert fields["cache_read_total"] == 120_000

    # Without breakdown/prev stats, cache_hit_rate falls back to last_turn_hit_rate.
    solo = _cache_telemetry_fields({"input_tokens": 10_000, "cache_read": 30_000, "cache_create": 0})
    assert solo["last_turn_hit_rate"] == 0.75
    assert solo["cache_hit_rate"] == 0.75
    assert solo["cache_read_total"] == 30_000


def test_cache_stats_from_branch_computes_in_memory_without_db():
    branch = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "input_tokens": 2_000, "cache_read_tokens": 8_000, "cache_write_tokens": 0},
        {"role": "assistant", "input_tokens": 1_000, "cache_read_tokens": 9_000, "cache_write_tokens": 0},
    ]
    assert cs._cache_stats_from_branch(branch) == {
        "cache_read_total": 17_000,
        "cache_hit_rate": 0.85,
    }
    assert cs._cache_stats_from_branch([]) == {}


def test_clm_telemetry_reads_active_epoch_v2_and_staged_counts(tmp_path):
    store = SessionStore(tmp_path)
    try:
        sid = "sess_clm_tel"
        store.create_session(sid, "main", title="CLM telemetry")
        store.append_message(sid, {
            "id": "u1", "role": "user", "content": "Never touch stable 18100",
            "predecessor": None, "speaker_kind": "owner", "authority_tier": "owner",
        })
        store.append_message(sid, {
            "id": "a1", "role": "assistant", "content": "Understood.",
            "predecessor": "u1", "status": "done",
        })
        store.append_message(sid, {
            "id": "u2", "role": "user", "content": "Inspect context stats",
            "predecessor": "a1", "speaker_kind": "owner", "authority_tier": "owner",
        })
        store.set_head(sid, "u2")

        payload = EpochPayload(
            schema_version=EPOCH_SCHEMA_VERSION,
            compaction_mode="clm_epoch",
            epoch_seq=2,
            working_state="### Plan\nKeep KV cache warm.",
            pinned_items=(
                PinnedItem(
                    node_id="u1",
                    label="Owner rule",
                    role="user",
                    speaker_kind="owner",
                    authority_tier="owner",
                    excerpt="Never touch stable 18100",
                ),
            ),
            epoch_index=(
                EpochIndexEntry(
                    epoch_id="ep_001",
                    epoch_seq=1,
                    depth=0,
                    turn_range=(1, 1),
                    tokens_covered=1_500,
                    topic="Initial setup",
                ),
            ),
            verified_directives=(VerifiedDirective(id="u1", text="Never touch stable 18100"),),
            covered_turn_range=(1, 1),
            tokens_before=12_000,
            tokens_after=2_000,
            tokens_saved=10_000,
            summarised_count=2,
        )
        sum_id = Persister().insert_epoch_node(
            sid,
            payload=payload,
            covers_ids=["u1", "a1"],
            db=store,
        )
        assert sum_id

        stage_pin(sid, "u2", label="Follow-up", db=store)
        stage_note(sid, "Remember 65/85 ticks", section="ui", db=store)
        stage_prune(sid, "u2", reason="superseded", db=store)

        tel = cs.clm_telemetry(sid, head_id="u2", db=store)
        assert tel is not None
        assert tel["mode"] in ("clm_epoch", "classic")
        assert tel["epoch_seq"] == 2
        assert tel["archived_epochs"] == 1
        assert tel["working_state_tokens"] > 0
        assert tel["working_state_cap"] > 0
        assert tel["pinned_tokens"] > 0
        assert tel["pinned_cap"] > 0
        assert tel["pinned_count"] == 1
        assert tel["directives_count"] == 1
        assert tel["staged_pins"] == 1
        assert tel["staged_notes"] == 1
        assert tel["staged_prunes"] == 1
        assert 0 < tel["soft_warn_pct"] < tel["soft_commit_pct"] < 100
    finally:
        store.close()


def test_finalize_breakdown_preserves_clm_and_cache_fields():
    local = {
        "system_prompt": 100,
        "tools_schema": 50,
        "tools_deferred_catalog": 0,
        "mcp_tools": 0,
        "mcp_tools_deferred": 0,
        "memory": 0,
        "skills": 0,
        "messages": 200,
        "unclassified": 0,
        "clm": {"mode": "clm_epoch", "epoch_seq": 3, "staged_pins": 1},
    }
    occ = {
        "total_used": 350,
        "window": 100_000,
        "basis": "measured",
        "cache_read": 280,
        "last_turn_hit_rate": 0.8,
        "cache_hit_rate": 0.78,
    }
    final = cs.finalize_breakdown(local, occ)
    assert final["clm"] == {"mode": "clm_epoch", "epoch_seq": 3, "staged_pins": 1}
    assert final["cache_read"] == 280
    assert final["last_turn_hit_rate"] == 0.8
    assert final["cache_hit_rate"] == 0.78


def test_splice_compaction_event_rows_carries_tokens_and_renders_epoch_v2_fallback():
    shown = [
        {"id": "u0", "role": "user", "timestamp": 1},
        {"id": "a0", "role": "assistant", "timestamp": 2},
        {"id": "u1", "role": "user", "timestamp": 3},
    ]
    payload = EpochPayload(
        schema_version=EPOCH_SCHEMA_VERSION,
        epoch_seq=4,
        working_state="### Working\n- Shipped **fix**",
        tokens_before=30_000,
        tokens_after=4_000,
        tokens_saved=26_000,
        summarised_count=2,
    )
    graph = [{
        "id": "sum_ep4",
        "covers_ids": ["u0", "a0"],
        "compacted_at": 10.0,
        "tokens_before": 30_000,
        "tokens_after": 4_000,
        "summarised_count": 2,
    }]
    all_msgs = [{
        "id": "sum_ep4",
        "covers_ids": ["u0", "a0"],
        "content": "",
        "compacted_at": 10.0,
        **payload.to_attrs(),
    }]
    out = splice_compaction_event_rows(shown, graph, all_msgs)
    card = out[2]
    assert card["id"] == "sum_ep4_card"
    assert card["tokens_before"] == 30_000
    assert card["tokens_after"] == 4_000
    assert '<epoch-header id="sum_ep4" epoch="4"' in card["content"]
    assert "<working-context" in card["content"]


def test_clm_telemetry_reuses_preloaded_graph_without_reloading(tmp_path, monkeypatch):
    from openprogram.state.store.session.session_node_writer import SessionNodeWriter

    store = SessionStore(tmp_path)
    try:
        sid = "sess_clm_reuse"
        store.create_session(sid, "main", title="Reuse graph")
        store.append_message(sid, {
            "id": "u1", "role": "user", "content": "Rule",
            "predecessor": None, "speaker_kind": "owner", "authority_tier": "owner",
        })
        store.append_message(sid, {
            "id": "u2", "role": "user", "content": "Next",
            "predecessor": "u1", "speaker_kind": "owner", "authority_tier": "owner",
        })
        store.set_head(sid, "u2")
        payload = EpochPayload(
            schema_version=EPOCH_SCHEMA_VERSION,
            epoch_seq=5,
            working_state="Reuse check",
            summarised_count=1,
        )
        assert Persister().insert_epoch_node(sid, payload=payload, covers_ids=["u1"], db=store)
        preloaded = SessionNodeWriter(store, sid).load(frozen=False)

        def _forbid_load(*_a, **_kw):
            raise AssertionError("SessionNodeWriter.load must not be called when graph is passed")

        monkeypatch.setattr(SessionNodeWriter, "load", _forbid_load)
        tel = cs.clm_telemetry(sid, head_id="u2", db=store, graph=preloaded)
        assert tel is not None
        assert tel["epoch_seq"] == 5
    finally:
        store.close()
