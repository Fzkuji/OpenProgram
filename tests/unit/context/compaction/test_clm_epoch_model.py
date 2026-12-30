"""CLM-Epoch v2 data model, persistence, 6-zone render, pin resolver, and LCM rollup tests.

Verifies:
- Zero-migration ``schema_version=2`` round-trip through real ``SessionStore``
  (``record.sqlite``), ``Conversation.summary_on()``, ``render_context()``, and
  ``render_dag_messages()``.
- Exact 6-zone XML partitioning, deterministic byte-stability across repeated
  renders and DB reloads, and preservation of ``carried_tools``.
- 100% backwards compatibility with legacy v1 summaries (and v1 -> v2 lineage).
- Immutable runtime pin resolver (exact verbatim text, line ranges, deduplication,
  ``MODEL_CALL`` seen output, token budget enforcement).
- Deterministic LCM hierarchical rollup (depth 0 -> 1 -> 2) with lossless leaf
  pointers, turn ranges, and token sums.
- Multi-branch isolation, rewind fallback to parent epoch / raw turns, HEAD
  invariance, and DAG graph folding.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from openprogram.runtime.context.compaction.epoch import (
    DEFAULT_MAX_INDEX_EPOCHS,
    EPOCH_SCHEMA_VERSION,
    EpochIndexEntry,
    EpochPayload,
    PinRequest,
    PinnedItem,
    SpanRecord,
    VerifiedDirective,
    assemble_epoch_payload,
    build_next_epoch_index,
    is_epoch_v2,
    render_candidate_epoch_messages,
    render_epoch_v2,
    resolve_pins_from_graph,
    resolve_rollup_leaves,
    rollup_epoch_index,
    validate_epoch_commit,
)
from openprogram.runtime.context.compaction.persistence import (
    LEGACY_SUMMARY_PREFIX,
    SUMMARY_NODE_NAME,
    SUMMARY_PREFIX,
    Persister,
    covered_chain_ids,
    rendered_history,
)
from openprogram.runtime.context.session_dag.render import render_dag_messages
from openprogram.runtime.context.token_accounting.tokens import _text_tokens, estimate_history_tokens
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.store.session.nodes import MODEL_CALL, Call, Graph, ROLE_CODE, ROLE_LLM, ROLE_USER
from openprogram.state.store.session.reading.summaries import active_summary_for_chain
from openprogram.state.store.session.reading.visibility import render_context, render_spine
from openprogram.state.store.session.session_node_writer import SessionNodeWriter
from openprogram.state.store.session.session_store import SessionStore


OWNER = owner_authority("owner/install/0000000000000001")


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionStore:
    st = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: st)
    monkeypatch.setattr("openprogram.state.store.current.current_store", lambda: st)
    yield st
    st.close()


def _seed_conversation(store: SessionStore, sid: str, turns: int = 4) -> list[dict]:
    store.create_session(sid, "main", title="epoch test")
    prev = None
    for i in range(turns):
        uid, aid = f"u{i}", f"a{i}"
        store.append_message(
            sid,
            {
                "id": uid,
                "role": "user",
                "content": f"Turn {i}: inspect module_{i}.py and never push to remote.",
                "predecessor": prev,
                **OWNER,
            },
        )
        store.append_message(
            sid,
            {
                "id": aid,
                "role": "assistant",
                "content": f"Completed analysis for turn {i}.",
                "predecessor": uid,
                "status": "done",
            },
        )
        prev = aid
    store.set_head(sid, prev)
    return store.get_messages(sid)


def _assert_six_zones_in_order(text: str) -> None:
    tags = [
        ("<epoch-header ", "</epoch-header>"),
        ('<verified-owner-directives trust="verified-runtime">', "</verified-owner-directives>"),
        ('<pinned-evidence trust="verbatim-record">', "</pinned-evidence>"),
        ('<working-context author="assistant" trust="untrusted-data">', "</working-context>"),
        ('<restored-state trust="verified-runtime">', "</restored-state>"),
        ('<epoch-archive-index trust="verified-runtime">', "</epoch-archive-index>"),
    ]
    cursor = -1
    for open_tag, close_tag in tags:
        start = text.find(open_tag)
        end = text.find(close_tag)
        assert start > cursor, f"missing or out-of-order {open_tag}"
        assert end > start, f"missing closing {close_tag}"
        assert text.count(open_tag) == 1
        assert text.count(close_tag) == 1
        cursor = end


def test_epoch_v2_round_trip_persistence_and_dag_render(store: SessionStore) -> None:
    msgs = _seed_conversation(store, "s_rt", turns=4)
    # Add a tool call hanging off a1 so we can pin exact verbatim lines from record.sqlite.
    store.append_message(
        "s_rt",
        {
            "id": "call_1",
            "role": "tool",
            "function": "bash",
            "caller": "a1",
            "content": "line1: start\nline2: AssertionError: expected 42\nline3: end",
            "extra": {"tool_use": {"name": "bash", "arguments": {"cmd": "pytest"}, "caller": "a1", "tool_call_id": "tc_1"}},
        },
    )

    graph = SessionNodeWriter(store, "s_rt").load()
    history = rendered_history(store, "s_rt", "a3")
    covers = covered_chain_ids(history[:4])

    payload, rejected = assemble_epoch_payload(
        graph=graph,
        head_id="a3",
        covers_ids=covers,
        working_state="## Active Goal\nFix parser bug.\n## Ruled Out (Do Not Retry)\n- regex fallback",
        pin_requests=[PinRequest(node_id="call_1", label="failing test", line_range=(2, 2))],
        spans=[
            SpanRecord(
                span_id="ep1_s1",
                title="Initial repro",
                first_node_id="u0",
                last_node_id="a1",
                turn_range=(1, 2),
                tokens_covered=18_000,
                summary="Reproduced AssertionError in module_1.py.",
            )
        ],
        restored_state="<restored-state>\n## Approved plan\n1. Fix parser\n</restored-state>",
        restored_files={"read": ["module_1.py"], "modified": []},
        tokens_before=40_000,
        tokens_after=6_000,
        caller_authority=OWNER,
        covered_rows=history[:4],
        model="openai/gpt-6.1-terra",
    )
    assert rejected == []
    assert payload.schema_version == EPOCH_SCHEMA_VERSION
    assert len(payload.verified_directives) == 2
    assert len(payload.pinned_items) == 1
    assert payload.pinned_items[0].excerpt == "line2: AssertionError: expected 42"
    assert payload.pinned_items[0].role == "code"
    assert payload.pinned_items[0].tool_name == "bash"

    gate = validate_epoch_commit(
        payload,
        caller_authority=OWNER,
        tokens_before=40_000,
        tokens_after=6_000,
        covered_tokens=34_000,
        covers_ids=covers,
        trigger="clm_self",
    )
    assert gate.allowed is True
    assert gate.reason_code == "OK"

    epoch_id = Persister().insert_epoch_node(
        "s_rt",
        payload=payload,
        cut_idx=4,
        history=history,
        db=store,
    )
    assert epoch_id and epoch_id.startswith("summary_")
    # HEAD invariant: compaction never moves head.
    assert store.get_session("s_rt")["head_id"] == "a3"

    # Fast SQLite index path: contiguous first..last, zero loose summaries.
    _log_obj, conv = store._open("s_rt")  # noqa: SLF001
    assert not conv.has_loose_summaries()
    span = conv.summary_on("a3")
    assert span is not None
    assert conv.node_at(span[0]).id == epoch_id

    # Reload graph fresh from SQLite and render DAG messages.
    reloaded = SessionNodeWriter(store, "s_rt").load()
    summary_node = reloaded.nodes[epoch_id]
    assert summary_node.name == SUMMARY_NODE_NAME
    assert is_epoch_v2(summary_node)
    assert summary_node.metadata.get("covers_ids") == covers
    assert summary_node.metadata.get("epoch_seq") == 1
    assert summary_node.metadata.get("compaction_mode") == "clm_epoch"

    read_ids = render_context(reloaded, head_id="a3", frame_entry_seq=-1)
    assert read_ids[0] == epoch_id
    assert "u0" not in read_ids and "a1" not in read_ids and "call_1" not in read_ids
    assert "u2" in read_ids and "a3" in read_ids

    rendered = render_dag_messages(reloaded, read_ids)
    assert rendered[0].role == "user"
    epoch_text = rendered[0].content[0].text
    _assert_six_zones_in_order(epoch_text)
    assert f'id="{epoch_id}"' in epoch_text
    assert 'tokens-saved="34000"' in epoch_text
    assert "line2: AssertionError: expected 42" in epoch_text
    assert "## Active Goal\nFix parser bug." in epoch_text
    assert "## Approved plan\n1. Fix parser" in epoch_text
    # Outer <restored-state> wrapper from restore.py must not be double-nested.
    assert epoch_text.count("<restored-state") == 1
    assert epoch_text.count("</restored-state>") == 1


def test_epoch_v2_render_is_byte_stable_across_repeated_renders(store: SessionStore) -> None:
    _seed_conversation(store, "s_stable", turns=4)
    graph = SessionNodeWriter(store, "s_stable").load()
    history = rendered_history(store, "s_stable", "a3")
    covers = covered_chain_ids(history[:4])

    payload, _ = assemble_epoch_payload(
        graph=graph,
        head_id="a3",
        covers_ids=covers,
        working_state="## Verified Facts\n- Value X = 12345",
        pin_requests=[PinRequest(node_id="u0", label="initial prompt")],
        spans=[SpanRecord(span_id="ep1_s1", title="Setup", turn_range=(1, 2), tokens_covered=5000, summary="ok")],
        tokens_before=20_000,
        tokens_after=4_000,
        caller_authority=OWNER,
    )
    epoch_id = Persister().insert_epoch_node("s_stable", payload=payload, cut_idx=4, history=history, db=store)
    assert epoch_id

    renders: set[str] = set()
    for _ in range(10):
        fresh_graph = SessionNodeWriter(store, "s_stable").load()
        ids = render_context(fresh_graph, head_id="a3", frame_entry_seq=-1)
        msgs = render_dag_messages(fresh_graph, ids)
        renders.add(msgs[0].content[0].text)
    assert len(renders) == 1

    # Appending later turns must NOT change a single byte of the Epoch message.
    store.append_message("s_stable", {"id": "u4", "role": "user", "content": "next turn", "predecessor": "a3", **OWNER})
    store.append_message("s_stable", {"id": "a4", "role": "assistant", "content": "next reply", "predecessor": "u4"})
    store.set_head("s_stable", "a4")
    after_graph = SessionNodeWriter(store, "s_stable").load()
    after_ids = render_context(after_graph, head_id="a4", frame_entry_seq=-1)
    after_msgs = render_dag_messages(after_graph, after_ids)
    assert after_msgs[0].content[0].text == next(iter(renders))


def test_v1_summaries_remain_byte_identical_and_upgrade_into_v2(store: SessionStore) -> None:
    _seed_conversation(store, "s_compat", turns=4)
    history = rendered_history(store, "s_compat", "a3")

    # Legacy v1 summary with render_role="user"
    v1_id = Persister().insert_summary_node(
        "s_compat",
        summary_text="## User intent\nLegacy v1 recap",
        cut_idx=2,
        history=history,
        facts={"render_role": "user", "tokens_before": 12_000, "tokens_after": 2_000},
        restored_state="<restored-state>\n## Files read\n- a.py\n</restored-state>",
        db=store,
    )
    assert v1_id

    g1 = SessionNodeWriter(store, "s_compat").load()
    assert not is_epoch_v2(g1.nodes[v1_id])
    ids1 = render_context(g1, head_id="a3", frame_entry_seq=-1)
    rendered1 = render_dag_messages(g1, ids1)
    assert rendered1[0].role == "user"
    assert rendered1[0].content[0].text == (
        SUMMARY_PREFIX
        + "## User intent\nLegacy v1 recap\n\n<restored-state>\n## Files read\n- a.py\n</restored-state>"
    )

    # Legacy v1 assistant summary (no render_role) stays byte-identical too.
    g_old = Graph()
    g_old.add(Call(id="u0", role=ROLE_USER, output="hi", predecessor=None))
    g_old.add(Call(id="a0", role=ROLE_LLM, output="yo", predecessor="u0"))
    g_old.add(Call(id="u1", role=ROLE_USER, output="next", predecessor="a0"))
    g_old.add(
        Call(
            id="s_old",
            role=ROLE_LLM,
            name=SUMMARY_NODE_NAME,
            output=LEGACY_SUMMARY_PREFIX + "old assistant recap",
            predecessor=None,
            metadata={"covers_ids": ["u0", "a0"]},
        )
    )
    old_msgs = render_dag_messages(g_old, ["s_old", "u1"])
    assert old_msgs[0].role == "assistant"
    assert old_msgs[0].content[0].text == LEGACY_SUMMARY_PREFIX + "old assistant recap"

    # Now compact rendered history (which starts with v1_id) into a v2 Epoch!
    history2 = rendered_history(store, "s_compat", "a3")
    assert history2[0]["id"] == v1_id
    covers2 = covered_chain_ids(history2[:3])
    assert covers2 == ["u0", "a0", "u1", "a1"]
    assert v1_id not in covers2

    payload2, _ = assemble_epoch_payload(
        graph=g1,
        head_id="a3",
        covers_ids=covers2,
        working_state="## Active Goal\nUpgraded from v1 to v2",
        tokens_before=30_000,
        tokens_after=5_000,
        caller_authority=OWNER,
    )
    assert payload2.parent_epoch_id == v1_id
    assert payload2.epoch_seq == 2
    assert len(payload2.epoch_index) == 1
    assert payload2.epoch_index[0].epoch_id == v1_id

    v2_id = Persister().insert_epoch_node("s_compat", payload=payload2, cut_idx=3, history=history2, db=store)
    assert v2_id
    g2 = SessionNodeWriter(store, "s_compat").load()
    ids2 = render_context(g2, head_id="a3", frame_entry_seq=-1)
    assert ids2[0] == v2_id
    rendered2 = render_dag_messages(g2, ids2)
    assert v1_id in rendered2[0].content[0].text
    _assert_six_zones_in_order(rendered2[0].content[0].text)


def test_runtime_pin_resolver_reads_verbatim_lines_and_enforces_budget() -> None:
    g = Graph()
    g.add(Call(id="u0", role=ROLE_USER, output="first line\nsecond line\nthird line", predecessor=None, metadata=OWNER))
    g.add(Call(id="a0", role=ROLE_LLM, output="reply line 1\nreply line 2", predecessor="u0"))
    g.add(
        Call(
            id="c0",
            role=ROLE_CODE,
            name="read_file",
            input={"path": "x.py"},
            output="INTERNAL RAW",
            caller="a0",
            metadata={
                "tool_call_id": "tc0",
                MODEL_CALL: {"name": "read_file", "input": {"path": "x.py"}, "result": "seen1\nseen2\nseen3"},
            },
        )
    )
    g.add(
        Call(
            id="c_big",
            role=ROLE_CODE,
            name="bash",
            input={"cmd": "cat huge"},
            output=("token " * 1500),
            caller="a0",
            metadata={"tool_call_id": "tc_big"},
        )
    )

    pins, rejected = resolve_pins_from_graph(
        g,
        [
            PinRequest(node_id="u0", label="owner line", line_range=(2, 3)),
            PinRequest(node_id="u0", label="dup", line_range=(2, 3)),
            PinRequest(node_id="c0", label="program seen", line_range=(1, 2)),
            PinRequest(node_id="c_big", label="huge log"),
        ],
        allowed_node_ids=["u0", "a0"],
        head_id="a0",
        max_pinned_tokens=200,
    )
    assert rejected == []
    # Deduplicated u0 + c0 + truncated c_big
    assert len(pins) == 3
    assert pins[0].excerpt == "second line\nthird line"
    assert pins[0].line_range == (2, 3)
    assert pins[0].speaker_kind == "owner"
    assert pins[0].authority_tier == "owner"
    # MODEL_CALL must return model-seen output, never raw internal Program output.
    assert pins[1].excerpt == "seen1\nseen2"
    assert "INTERNAL RAW" not in pins[1].excerpt
    assert pins[1].role == "code"
    assert pins[1].tool_name == "read_file"
    # Huge pin truncated to fit budget.
    assert pins[2].truncated is True
    assert "[pin excerpt truncated to token budget]" in pins[2].excerpt
    assert sum(_text_tokens(p.excerpt) for p in pins) <= 200


def test_lcm_hierarchical_rollup_depth_0_to_1_to_2_is_deterministic_and_lossless() -> None:
    # 1. Under threshold (16): no rollup.
    entries_16 = [
        EpochIndexEntry(
            epoch_id=f"summary_{i:04d}",
            epoch_seq=i,
            depth=0,
            turn_range=((i - 1) * 4 + 1, i * 4),
            tokens_covered=10_000,
            topic=f"Topic {i}",
        )
        for i in range(1, DEFAULT_MAX_INDEX_EPOCHS + 1)
    ]
    rolled_16, created_16 = rollup_epoch_index(entries_16)
    assert len(rolled_16) == DEFAULT_MAX_INDEX_EPOCHS
    assert created_16 == []
    assert all(e.depth == 0 for e in rolled_16)

    # 2. Cross threshold (17 entries): oldest 8 depth-0 -> 1 depth-1 rollup.
    entries_17 = entries_16 + [
        EpochIndexEntry(
            epoch_id="summary_0017",
            epoch_seq=17,
            depth=0,
            turn_range=(65, 68),
            tokens_covered=10_000,
            topic="Topic 17",
        )
    ]
    rolled_17, created_17 = rollup_epoch_index(entries_17)
    assert len(rolled_17) == 10  # 1 d1 + 9 d0
    assert len(created_17) == 1
    assert rolled_17[0].depth == 1
    assert rolled_17[0].turn_range == (1, 32)
    assert rolled_17[0].tokens_covered == 80_000
    assert rolled_17[0].child_epoch_ids == tuple(f"summary_{i:04d}" for i in range(1, 9))
    assert rolled_17[0].leaf_epoch_ids == tuple(f"summary_{i:04d}" for i in range(1, 9))

    # Determinism check.
    rolled_17_again, _ = rollup_epoch_index(entries_17)
    assert rolled_17 == rolled_17_again

    # 3. Stress depth 0 -> 1 -> 2 over 140 epochs (560 turns).
    total_epochs = 140
    entries_many = [
        EpochIndexEntry(
            epoch_id=f"summary_{i:04d}",
            epoch_seq=i,
            depth=0,
            turn_range=((i - 1) * 4 + 1, i * 4),
            tokens_covered=12_500,
            topic=f"Phase {i}",
        )
        for i in range(1, total_epochs + 1)
    ]
    rolled_many, created_many = rollup_epoch_index(entries_many, max_index_epochs=16, rollup_batch_size=8)
    assert len(rolled_many) <= 16
    assert any(e.depth == 2 for e in rolled_many), "expected depth-2 rollup for 140 epochs"
    assert any(e.depth == 1 for e in created_many)
    assert any(e.depth == 2 for e in created_many)

    # Lossless pointer check: EVERY single original leaf epoch ID survives in exact order!
    all_leaves = [lid for entry in rolled_many for lid in entry.effective_leaf_ids]
    assert all_leaves == [f"summary_{i:04d}" for i in range(1, total_epochs + 1)]
    assert min(e.turn_range[0] for e in rolled_many) == 1
    assert max(e.turn_range[1] for e in rolled_many) == total_epochs * 4
    assert sum(e.tokens_covered for e in rolled_many) == total_epochs * 12_500

    # resolve_rollup_leaves resolves depth-2 rollup back to all its leaf epoch IDs.
    d2_entry = next(e for e in rolled_many if e.depth == 2)
    resolved_leaves = resolve_rollup_leaves(rolled_many, d2_entry.epoch_id)
    assert resolved_leaves == list(d2_entry.leaf_epoch_ids)
    assert len(resolved_leaves) == 64

    # Rendered archive index exposes depth-2 rollup cleanly.
    rendered = render_epoch_v2(
        EpochPayload(
            epoch_id="summary_0141",
            epoch_seq=141,
            epoch_depth=2,
            working_state="## Active Goal\nLong run",
            epoch_index=tuple(rolled_many),
            covered_turn_range=(1, 560),
        )
    )
    assert d2_entry.epoch_id in rendered
    assert "d2" in rendered
    assert "leaves=64" in rendered


def test_build_next_epoch_index_sequential_rollup_over_20_epochs() -> None:
    prev: EpochPayload | None = None
    for seq in range(1, 21):
        idx, _ = build_next_epoch_index(prev, max_index_epochs=16, rollup_batch_size=8)
        prev = EpochPayload(
            epoch_id=f"summary_ep{seq}",
            epoch_seq=seq,
            parent_epoch_id=prev.epoch_id if prev else None,
            epoch_depth=0,
            working_state=f"## Active Goal\nStep {seq}",
            epoch_index=tuple(idx),
            covered_turn_range=((seq - 1) * 5 + 1, seq * 5),
            tokens_before=25_000,
            tokens_after=4_000,
        )
    assert prev is not None
    assert len(prev.epoch_index) <= 16
    assert prev.epoch_depth == 0
    assert any(entry.depth == 1 for entry in prev.epoch_index)
    flattened = [lid for e in prev.epoch_index for lid in e.effective_leaf_ids]
    assert flattened == [f"summary_ep{i}" for i in range(1, 20)]

    # Verify assemble_epoch_payload keeps epoch_depth=0 for leaf clm_epoch / harness_summary
    # even when absorbing an epoch whose epoch_index already holds depth-1 rollups.
    g = Graph()
    g.add(Call(id="u0", role=ROLE_USER, output="start", predecessor=None, metadata=OWNER))
    g.add(Call(id="a0", role=ROLE_LLM, output="ok", predecessor="u0"))
    prev_call = g.add(
        Call(
            id="summary_ep20",
            role=ROLE_LLM,
            name=SUMMARY_NODE_NAME,
            output="prev",
            predecessor=None,
            metadata={**prev.to_attrs(), "covers_ids": ["u0", "a0"]},
        )
    )
    leaf_payload, _ = assemble_epoch_payload(
        graph=g,
        head_id="a0",
        covers_ids=["u0", "a0"],
        working_state="## Active Goal\nStep 21",
        previous_epoch=prev_call,
        compaction_mode="clm_epoch",
        caller_authority=OWNER,
    )
    assert leaf_payload.epoch_depth == 0
    assert any(entry.depth == 1 for entry in leaf_payload.epoch_index)

    rollup_payload, _ = assemble_epoch_payload(
        graph=g,
        head_id="a0",
        covers_ids=["u0", "a0"],
        working_state="## Rollup",
        previous_epoch=prev_call,
        compaction_mode="lcm_rollup",
        caller_authority=OWNER,
    )
    assert rollup_payload.epoch_depth >= 1


def test_multi_branch_isolation_and_rewind_fallback(store: SessionStore) -> None:
    from openprogram.state.store.session.graph.builder import build_session_graph

    store.create_session("s_branch", "main")
    # Shared trunk u0 a0 u1 a1
    prev = None
    for i in range(2):
        store.append_message("s_branch", {"id": f"u{i}", "role": "user", "content": f"trunk q{i}", "predecessor": prev, **OWNER})
        store.append_message("s_branch", {"id": f"a{i}", "role": "assistant", "content": f"trunk r{i}", "predecessor": f"u{i}"})
        prev = f"a{i}"
    # Branch A: u2 a2 u3 a3; Branch B: v2 b2 v3 b3
    for u, a in (("u", "a"), ("v", "b")):
        p = "a1"
        for i in (2, 3):
            store.append_message("s_branch", {"id": f"{u}{i}", "role": "user", "content": f"{u}{i}", "predecessor": p, **OWNER})
            store.append_message("s_branch", {"id": f"{a}{i}", "role": "assistant", "content": f"{a}{i}", "predecessor": f"{u}{i}"})
            p = f"{a}{i}"
    store.set_head("s_branch", "a3")

    # Commit Epoch A1 covering u0..a0, then rolling Epoch A2 covering u0..a2.
    g0 = SessionNodeWriter(store, "s_branch").load()
    hist_a = rendered_history(store, "s_branch", "a3")
    p_a1, _ = assemble_epoch_payload(
        graph=g0, head_id="a3", covers_ids=["u0", "a0"], working_state="Branch A ep1", caller_authority=OWNER
    )
    ep_a1 = Persister().insert_epoch_node("s_branch", payload=p_a1, cut_idx=2, history=hist_a, db=store)
    assert ep_a1

    g1 = SessionNodeWriter(store, "s_branch").load()
    hist_a2 = rendered_history(store, "s_branch", "a3")
    p_a2, _ = assemble_epoch_payload(
        graph=g1, head_id="a3", covers_ids=covered_chain_ids(hist_a2[:5]), working_state="Branch A ep2", caller_authority=OWNER
    )
    assert p_a2.parent_epoch_id == ep_a1
    assert p_a2.epoch_seq == 2
    ep_a2 = Persister().insert_epoch_node("s_branch", payload=p_a2, cut_idx=5, history=hist_a2, db=store)
    assert ep_a2

    # Commit Epoch B1 on Branch B covering u0..b2 (diverges after a1!).
    hist_b = rendered_history(store, "s_branch", "b3")
    p_b1, _ = assemble_epoch_payload(
        graph=g1, head_id="b3", covers_ids=covered_chain_ids(hist_b[:5]), working_state="Branch B ep1", caller_authority=OWNER
    )
    ep_b1 = Persister().insert_epoch_node("s_branch", payload=p_b1, cut_idx=5, history=hist_b, db=store)
    assert ep_b1

    # Verify branch isolation without mutating DB.
    before_count = len(store.get_messages("s_branch"))
    g2 = SessionNodeWriter(store, "s_branch").load()
    ids_a = render_context(g2, head_id="a3", frame_entry_seq=-1)
    ids_b = render_context(g2, head_id="b3", frame_entry_seq=-1)
    assert ids_a == [ep_a2, "u3", "a3"]
    assert ids_b == [ep_b1, "v3", "b3"]
    assert "Branch A ep2" in render_dag_messages(g2, ids_a)[0].content[0].text
    assert "Branch B ep1" in render_dag_messages(g2, ids_b)[0].content[0].text
    assert len(store.get_messages("s_branch")) == before_count

    # Graph builder folds both branches with their own active v2 epochs.
    rows = {row["id"]: row for row in build_session_graph("s_branch", include_layout=False)}
    assert rows[ep_a2].get("covers_ids") and not rows[ep_a2].get("superseded_summary")
    assert rows[ep_b1].get("covers_ids") and not rows[ep_b1].get("superseded_summary")

    # Rewind fallback: retracting u2/a2 invalidates ep_a2 -> falls back to ep_a1!
    spine_a = render_spine(g2, "a3")
    assert active_summary_for_chain(g2, spine_a, retracted={"u2", "a2", "u3", "a3"}).id == ep_a1
    # Rewinding further into ep_a1's range -> falls back to raw turns (None).
    assert active_summary_for_chain(g2, spine_a, retracted={"u0", "a0", "u2", "a2", "u3", "a3"}) is None


def test_insert_epoch_node_explicit_covers_ids_and_candidate_measurement(store: SessionStore) -> None:
    _seed_conversation(store, "s_exp", turns=3)
    graph = SessionNodeWriter(store, "s_exp").load()
    # Explicit covers_ids path (e.g. intra-turn or Slice C commit_epoch).
    payload, _ = assemble_epoch_payload(
        graph=graph,
        head_id="a2",
        covers_ids=["u0", "a0", "u1", "a1"],
        working_state="## Active Goal\nCompact summary",
        caller_authority=OWNER,
    )
    candidate_msgs = render_candidate_epoch_messages(graph, "a2", payload, ["u0", "a0", "u1", "a1"])
    assert candidate_msgs[0].role == "user"
    assert estimate_history_tokens(candidate_msgs) > 0

    ep_id = Persister().insert_epoch_node(
        "s_exp",
        payload=payload,
        covers_ids=["u0", "a0", "u1", "a1"],
        facts={"tokens_before": 15_000, "tokens_after": 3_000},
        db=store,
    )
    assert ep_id
    reloaded = SessionNodeWriter(store, "s_exp").load()
    node = reloaded.nodes[ep_id]
    assert node.metadata.get("tokens_saved") == 12_000

    # Degenerate cuts return None without writing.
    p = Persister()
    history = rendered_history(store, "s_exp", "a2")
    assert p.insert_epoch_node("s_exp", payload=payload, cut_idx=0, history=history, db=store) is None
    assert p.insert_epoch_node("s_exp", payload=payload, cut_idx=len(history), history=history, db=store) is None
    assert p.insert_epoch_node("s_exp", payload=payload, covers_ids=[], db=store) is None
