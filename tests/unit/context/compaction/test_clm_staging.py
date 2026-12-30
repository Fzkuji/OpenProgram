"""Unit tests for CLM staged scratchpad, pending commit signals, and lossless LCM archive helpers."""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.runtime.context.compaction.epoch import (
    EpochPayload,
    SpanRecord,
    assemble_epoch_payload,
)
from openprogram.runtime.context.compaction.persistence import Persister, covered_chain_ids, rendered_history
from openprogram.runtime.context.compaction.staging import (
    CLM_STAGE_SPACE,
    MAX_NOTE_CHARS,
    MAX_STAGED_NOTES,
    MAX_STAGED_PINS,
    MAX_STAGED_PRUNES,
    PendingEpochCommit,
    StageError,
    clear_pending_epoch_commit,
    clear_stage,
    consume_pending_epoch_commit,
    expand_archive,
    get_stage,
    peek_pending_epoch_commit,
    record_pending_epoch_commit,
    search_archive,
    stage_note,
    stage_pin,
    stage_prune,
    unstage_pin,
)
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.authority import REFUSED_BY_HOOK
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


def _seed_turns(store: SessionStore, sid: str, turns: int = 4) -> str:
    store.create_session(sid, "main", title="staging test")
    prev = None
    for i in range(turns):
        uid, aid = f"u{i}", f"a{i}"
        store.append_message(
            sid,
            {
                "id": uid,
                "role": "user",
                "content": f"Turn {i} prompt: inspect file_{i}.py and check token_{i}.",
                "predecessor": prev,
                **OWNER,
            },
        )
        store.append_message(
            sid,
            {
                "id": aid,
                "role": "assistant",
                "content": f"Turn {i} reply: analyzed file_{i}.py with marker_{i}.",
                "predecessor": uid,
                "status": "done",
            },
        )
        prev = aid
    store.set_head(sid, prev)
    return str(prev)


def _add_tool_call(
    store: SessionStore,
    sid: str,
    *,
    call_id: str,
    caller: str,
    tool_name: str = "bash",
    content: str = "line1\nline2\nline3",
    extra: dict | None = None,
) -> None:
    store.append_message(
        sid,
        {
            "id": call_id,
            "role": "tool",
            "function": tool_name,
            "caller": caller,
            "content": content,
            "extra": {
                "tool_use": {
                    "name": tool_name,
                    "arguments": {"cmd": "test"},
                    "caller": caller,
                    "tool_call_id": f"tc_{call_id}",
                },
                **(extra or {}),
            },
        },
    )


def test_stage_pin_unpin_note_prune_persist_across_store_reload(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    st1 = SessionStore(root)
    try:
        _seed_turns(st1, "s_persist", turns=3)
        _add_tool_call(
            st1,
            "s_persist",
            call_id="call_1",
            caller="a1",
            content="alpha\nbeta needle\ngamma\ndelta",
        )

        m = stage_pin("s_persist", "call_1", label="needle output", line_range=(2, 3), db=st1)
        assert len(m.pins) == 1
        assert m.pins[0].node_id == "call_1"
        assert m.pins[0].line_range == (2, 3)
        assert m.pins[0].label == "needle output"

        # Deduplicating same (node_id, line_range) updates label in place.
        m = stage_pin("s_persist", "call_1", label="updated label", line_range=(2, 3), db=st1)
        assert len(m.pins) == 1
        assert m.pins[0].label == "updated label"

        # Distinct line range on same node is allowed as a second pin.
        m = stage_pin("s_persist", "call_1", label="first line", line_range=(1, 1), db=st1)
        assert len(m.pins) == 2

        m = stage_note("s_persist", "Regex parser breaks on nested tags", section="ruled_out", db=st1)
        m = stage_note("s_persist", "Use linear scanner", section="decisions", db=st1)
        assert len(m.notes) == 2
        md = m.render_notes_markdown()
        assert "## Ruled Out (Do Not Retry)" in md
        assert "## Decisions" in md

        m = stage_prune("s_persist", "u0", reason="superseded", db=st1)
        assert len(m.prunes) == 1
        assert m.prunes[0].reason == "superseded"
    finally:
        st1.close()

    # Re-open a fresh SessionStore instance to verify SQLite durability in item(space='clm_stage').
    st2 = SessionStore(root)
    try:
        items = st2.read_index("s_persist", lambda conv: conv.items(CLM_STAGE_SPACE))
        assert items and any(k.startswith("branch:") for k in items)

        loaded = get_stage("s_persist", db=st2)
        assert len(loaded.pins) == 2
        assert len(loaded.notes) == 2
        assert len(loaded.prunes) == 1
        assert loaded.stale_dropped == 0

        # Unpin a specific line range only.
        after_one, removed = unstage_pin("s_persist", "call_1", line_range=(1, 1), db=st2)
        assert removed == 1
        assert len(after_one.pins) == 1
        assert after_one.pins[0].line_range == (2, 3)

        # Unpin all remaining pins on call_1.
        after_all, removed = unstage_pin("s_persist", "call_1", db=st2)
        assert removed == 1
        assert after_all.pins == ()

        # Atomic clear removes the item cleanly.
        assert clear_stage("s_persist", db=st2) is True
        assert clear_stage("s_persist", db=st2) is False
        assert get_stage("s_persist", db=st2).is_empty
    finally:
        st2.close()


def test_stage_branch_isolation_and_rewind_stale_filtering(store: SessionStore) -> None:
    _seed_turns(store, "s_branch", turns=3)
    # Fork sibling branch off u0.
    store.append_message(
        "s_branch",
        {"id": "u1_sib", "role": "user", "content": "Sibling branch message", "predecessor": "u0", **OWNER},
    )
    store.append_message(
        "s_branch",
        {"id": "a1_sib", "role": "assistant", "content": "Sibling branch reply", "predecessor": "u1_sib", "status": "done"},
    )

    # Cannot stage an off-branch node on main branch.
    with pytest.raises(StageError, match="not on the active branch"):
        stage_pin("s_branch", "u1_sib", branch_id="main", head_id="a2", db=store)

    # Stage pins on main (u2) and on sibling (u1_sib).
    stage_pin("s_branch", "u2", label="main tip", branch_id="main", head_id="a2", db=store)
    stage_prune("s_branch", "a2", reason="verbose", branch_id="main", head_id="a2", db=store)
    stage_pin("s_branch", "u1_sib", label="sib node", branch_id="sibling", head_id="a1_sib", db=store)

    main_stage = get_stage("s_branch", branch_id="main", head_id="a2", db=store)
    sib_stage = get_stage("s_branch", branch_id="sibling", head_id="a1_sib", db=store)
    assert [p.node_id for p in main_stage.pins] == ["u2"]
    assert [p.node_id for p in sib_stage.pins] == ["u1_sib"]

    # Rewind main head back to a1: u2 and a2 are now off-chain and must be ignored as stale!
    rewound = get_stage("s_branch", branch_id="main", head_id="a1", db=store)
    assert rewound.pins == ()
    assert rewound.prunes == ()
    assert rewound.stale_dropped == 2

    # Retracting u1_sib drops it from sibling stage too.
    store.delete_nodes("s_branch", ["u1_sib"])
    sib_after = get_stage("s_branch", branch_id="sibling", head_id="a1_sib", db=store)
    assert sib_after.pins == ()
    assert sib_after.stale_dropped == 1


def test_stage_enforces_size_caps_and_security_guards(store: SessionStore) -> None:
    _seed_turns(store, "s_caps", turns=2)
    store.append_message(
        "s_caps",
        {
            "id": "u_refused",
            "role": "user",
            "content": "secret refused content",
            "predecessor": "a1",
            "extra": {REFUSED_BY_HOOK: "blocked by policy"},
            **OWNER,
        },
    )
    store.append_message(
        "s_caps",
        {
            "id": "u_hidden",
            "role": "user",
            "content": "hidden content",
            "predecessor": "u_refused",
            "extra": {"expose": "hidden"},
            **OWNER,
        },
    )
    store.append_message(
        "s_caps",
        {"id": "a_end", "role": "assistant", "content": "ok", "predecessor": "u_hidden", "status": "done"},
    )
    store.set_head("s_caps", "a_end")
    _add_tool_call(
        store,
        "s_caps",
        call_id="mem_call",
        caller="a1",
        tool_name="memory_search",
        content="recalled private memory",
    )

    with pytest.raises(StageError, match="ROOT"):
        stage_pin("s_caps", "ROOT", db=store)
    with pytest.raises(StageError, match="refused"):
        stage_pin("s_caps", "u_refused", db=store)
    with pytest.raises(StageError, match="Hidden"):
        stage_pin("s_caps", "u_hidden", db=store)
    with pytest.raises(StageError, match="memory is off"):
        stage_pin("s_caps", "mem_call", memory_readable=False, db=store)
    with pytest.raises(StageError, match="out of bounds"):
        stage_pin("s_caps", "u0", line_range=(99, 100), db=store)
    with pytest.raises(StageError, match="exceeds"):
        stage_note("s_caps", "x" * (MAX_NOTE_CHARS + 1), db=store)

    # Note stripping when memory_readable=False.
    m = stage_note(
        "s_caps",
        "<memory-context>secret</memory-context> keep only this",
        section="verified_facts",
        memory_readable=False,
        db=store,
    )
    assert "secret" not in m.notes[0].text
    assert "keep only this" in m.notes[0].text

    # Verify MAX_STAGED_PINS cap.
    _add_tool_call(
        store,
        "s_caps",
        call_id="multiline_call",
        caller="a1",
        content="\n".join(f"line {i}" for i in range(1, MAX_STAGED_PINS + 5)),
    )
    for i in range(1, MAX_STAGED_PINS + 1):
        stage_pin("s_caps", "multiline_call", line_range=(i, i), db=store)
    with pytest.raises(StageError, match="pin cap"):
        stage_pin("s_caps", "multiline_call", line_range=(MAX_STAGED_PINS + 1, MAX_STAGED_PINS + 1), db=store)

    # Verify MAX_STAGED_NOTES cap (1 note already staged above).
    for i in range(MAX_STAGED_NOTES - 1):
        stage_note("s_caps", f"fact number {i}", section="verified_facts", db=store)
    with pytest.raises(StageError, match="note cap"):
        stage_note("s_caps", "overflow note", section="verified_facts", db=store)

    # Verify MAX_STAGED_PRUNES cap using fresh session.
    _seed_turns(store, "s_prunes", turns=MAX_STAGED_PRUNES // 2 + 2)
    for i in range(MAX_STAGED_PRUNES // 2):
        stage_prune("s_prunes", f"u{i}", db=store)
        stage_prune("s_prunes", f"a{i}", db=store)
    with pytest.raises(StageError, match="prune cap"):
        stage_prune("s_prunes", f"u{MAX_STAGED_PRUNES // 2}", db=store)


def test_pending_epoch_commit_signal_lifecycle() -> None:
    clear_pending_epoch_commit("s_sig")
    assert peek_pending_epoch_commit("s_sig", "main") is None

    sig = PendingEpochCommit(
        session_id="s_sig",
        epoch_id="summary_abc1234567",
        branch_id="main",
        head_id="a5",
        covers_ids=("u0", "a0", "u1", "a1"),
        epoch_seq=2,
        tokens_before=50_000,
        tokens_after=8_000,
        tokens_saved=42_000,
        committed_at=1234.5,
    )
    record_pending_epoch_commit(sig)
    assert peek_pending_epoch_commit("s_sig", "main") == sig
    assert peek_pending_epoch_commit("s_sig", "other") is None

    consumed = consume_pending_epoch_commit("s_sig", "main")
    assert consumed == sig
    assert consume_pending_epoch_commit("s_sig", "main") is None


def test_search_and_expand_across_multi_epoch_and_depth1_depth2_rollups(store: SessionStore) -> None:
    """Create enough epochs to trigger depth-1 AND depth-2 rollups, then search & expand all levels."""
    sid = "s_lcm_rollup"
    store.create_session(sid, "main", title="LCM rollup archive")
    persister = Persister()

    # Use compact rollup params (max_index_epochs=4, rollup_batch_size=2) so 10 epochs
    # trigger BOTH depth-1 rollups AND a depth-2 rollup while running in <0.5s!
    prev: str | None = None
    epoch_ids: list[str] = []
    for ep_idx in range(1, 12):
        uid = f"u_{ep_idx}"
        aid = f"a_{ep_idx}"
        store.append_message(
            sid,
            {
                "id": uid,
                "role": "user",
                "content": f"Epoch {ep_idx} prompt with unique_needle_{ep_idx}",
                "predecessor": prev,
                **OWNER,
            },
        )
        store.append_message(
            sid,
            {
                "id": aid,
                "role": "assistant",
                "content": f"Epoch {ep_idx} answer confirming fact_{ep_idx}",
                "predecessor": uid,
                "status": "done",
            },
        )
        _add_tool_call(
            store,
            sid,
            call_id=f"tool_{ep_idx}",
            caller=aid,
            tool_name="bash",
            content=f"tool_output_epoch_{ep_idx}: status=OK code={ep_idx * 100}",
        )
        prev = aid
        store.set_head(sid, prev)

        # Add a live tail turn after ep_idx >= 2 so cut_idx < len(history).
        if ep_idx == 1:
            continue
        graph = SessionNodeWriter(store, sid).load()
        history = rendered_history(store, sid, prev)
        # Compact everything except the latest 2 rows (current turn).
        cut_idx = len(history) - 2
        covers = covered_chain_ids(history[:cut_idx])
        payload, _rej = assemble_epoch_payload(
            graph=graph,
            head_id=prev,
            covers_ids=covers,
            working_state=f"Working state at step {ep_idx}",
            spans=[
                SpanRecord(
                    span_id=f"span_ep_{ep_idx}",
                    title=f"Span {ep_idx}",
                    first_node_id=f"u_{ep_idx - 1}",
                    last_node_id=f"a_{ep_idx - 1}",
                    turn_range=(ep_idx - 1, ep_idx - 1),
                    tokens_covered=1000,
                    summary=f"Covered turn {ep_idx - 1}",
                )
            ],
            tokens_before=20_000,
            tokens_after=2_000,
            caller_authority=OWNER,
            covered_rows=history[:cut_idx],
            max_index_epochs=4,
            rollup_batch_size=2,
        )
        eid = persister.insert_epoch_node(
            sid, payload=payload, cut_idx=cut_idx, history=history, db=store,
        )
        assert eid is not None
        epoch_ids.append(eid)

    # Verify the newest epoch actually produced depth-2 AND/OR depth-1 rollups!
    graph = SessionNodeWriter(store, sid).load()
    newest_ep = graph.nodes[epoch_ids[-1]]
    newest_payload = EpochPayload.from_node(newest_ep)
    depths = {entry.depth for entry in newest_payload.epoch_index}
    assert 2 in depths, f"Expected depth-2 rollup in {newest_payload.epoch_index}"
    d2_entry = next(e for e in newest_payload.epoch_index if e.depth == 2)
    assert len(d2_entry.effective_leaf_ids) >= 4
    d1_child_id = d2_entry.child_epoch_ids[0]

    # 1. Expand depth-2 rollup -> resolves ALL underlying leaf epochs & their raw turns + tool calls!
    exp_d2 = expand_archive(sid, target=d2_entry.epoch_id, db=store)
    assert not exp_d2.error
    assert exp_d2.target_kind == "rollup"
    assert exp_d2.resolved_epoch_ids == d2_entry.effective_leaf_ids
    d2_node_ids = {item.node_id for item in exp_d2.items}
    assert "u_1" in d2_node_ids
    assert "tool_1" in d2_node_ids
    assert "u_4" in d2_node_ids
    assert "u_11" not in d2_node_ids  # active tail is NOT in depth-2 rollup

    # 2. Expand intermediate depth-1 child rollup (even though it was rolled up into depth-2!).
    exp_d1 = expand_archive(sid, target=d1_child_id, db=store)
    assert not exp_d1.error
    assert exp_d1.target_kind == "rollup"
    assert len(exp_d1.resolved_epoch_ids) == 2
    assert "u_1" in {item.node_id for item in exp_d1.items}

    # 3. Expand a single mid-chain leaf epoch (epoch_ids[2]) -> returns ONLY its delta turns, not ep1!
    exp_leaf = expand_archive(sid, target=epoch_ids[2], db=store)
    assert not exp_leaf.error
    assert exp_leaf.target_kind == "epoch"
    leaf_ids = {item.node_id for item in exp_leaf.items}
    assert "u_3" in leaf_ids
    assert "tool_3" in leaf_ids
    assert "u_1" not in leaf_ids

    # 4. Search scoped to depth-2 rollup finds early needle and excludes later epochs.
    hit_in = search_archive(sid, "unique_needle_1", epoch_id=d2_entry.epoch_id, db=store)
    assert not hit_in.error
    assert len(hit_in.hits) == 1
    assert hit_in.hits[0].node_id == "u_1"
    assert hit_in.hits[0].epoch_id == epoch_ids[0]

    hit_out = search_archive(sid, "unique_needle_10", epoch_id=d2_entry.epoch_id, db=store)
    assert hit_out.hits == ()

    # 5. Expand by span_id and by turns:1-2 and by direct node_id with line_range.
    exp_span = expand_archive(sid, target="span_ep_3", db=store)
    assert not exp_span.error
    assert exp_span.target_kind == "span"
    assert "u_2" in {item.node_id for item in exp_span.items}

    exp_turns = expand_archive(sid, target="turns:1-2", db=store)
    assert not exp_turns.error
    assert exp_turns.target_kind == "turns"
    assert "u_1" in {item.node_id for item in exp_turns.items}

    exp_node = expand_archive(sid, target="tool_1", line_range=(1, 1), db=store)
    assert not exp_node.error
    assert exp_node.target_kind == "node"
    assert len(exp_node.items) == 1
    assert "tool_output_epoch_1" in exp_node.items[0].content


def test_archive_security_isolation_branch_retracted_refused_memory_off_and_bounds(
    store: SessionStore,
) -> None:
    sid = "s_sec_archive"
    _seed_turns(store, sid, turns=2)
    # Add sibling branch off u0 with secret text.
    store.append_message(
        sid,
        {"id": "u_sib", "role": "user", "content": "SIBLING_SECRET_ALPHA", "predecessor": "u0", **OWNER},
    )
    # Add refused, hidden, memory tool, and memory-context-bearing nodes on main branch.
    store.append_message(
        sid,
        {
            "id": "u_refused",
            "role": "user",
            "content": "REFUSED_SECRET_BETA",
            "predecessor": "a1",
            "extra": {REFUSED_BY_HOOK: "policy denied"},
            **OWNER,
        },
    )
    store.append_message(
        sid,
        {
            "id": "u_hidden",
            "role": "user",
            "content": "HIDDEN_SECRET_GAMMA",
            "predecessor": "u_refused",
            "extra": {"expose": "hidden"},
            **OWNER,
        },
    )
    store.append_message(
        sid,
        {
            "id": "u_retract",
            "role": "user",
            "content": "RETRACTED_SECRET_DELTA",
            "predecessor": "u_hidden",
            **OWNER,
        },
    )
    store.append_message(
        sid,
        {
            "id": "a_tail",
            "role": "assistant",
            "content": "Visible answer <memory-context>MEM_SECRET_EPSILON</memory-context> plus LONG_DATA " + ("Z" * 5000),
            "predecessor": "u_retract",
            "status": "done",
        },
    )
    _add_tool_call(
        store,
        sid,
        call_id="mem_tool_1",
        caller="a_tail",
        tool_name="memory_search",
        content="MEM_TOOL_SECRET_ZETA",
    )
    store.set_head(sid, "a_tail")
    store.delete_nodes(sid, ["u_retract"])

    # Sibling, refused, hidden, and retracted secrets are NEVER returned by search or expand.
    for secret, bad_id in (
        ("SIBLING_SECRET_ALPHA", "u_sib"),
        ("REFUSED_SECRET_BETA", "u_refused"),
        ("HIDDEN_SECRET_GAMMA", "u_hidden"),
        ("RETRACTED_SECRET_DELTA", "u_retract"),
    ):
        s_res = search_archive(sid, secret, head_id="a_tail", memory_readable=True, db=store)
        assert s_res.hits == (), f"Leaked {secret} in search"
        e_res = expand_archive(sid, target=bad_id, head_id="a_tail", memory_readable=True, db=store)
        assert e_res.error and not e_res.items, f"Leaked {bad_id} in expand"

    # When memory_readable=False, memory tools AND <memory-context> blocks are blocked/stripped.
    assert search_archive(sid, "MEM_TOOL_SECRET_ZETA", head_id="a_tail", memory_readable=False, db=store).hits == ()
    assert search_archive(sid, "MEM_SECRET_EPSILON", head_id="a_tail", memory_readable=False, db=store).hits == ()
    mem_exp = expand_archive(sid, target="mem_tool_1", head_id="a_tail", memory_readable=False, db=store)
    assert mem_exp.error and not mem_exp.items

    tail_exp = expand_archive(sid, target="a_tail", head_id="a_tail", memory_readable=False, max_chars=400, db=store)
    assert not tail_exp.error
    assert len(tail_exp.items) == 1
    assert "MEM_SECRET_EPSILON" not in tail_exp.items[0].content
    assert "Visible answer" in tail_exp.items[0].content
    assert tail_exp.truncated is True
    assert len(tail_exp.items[0].content) <= 500


def test_archive_reads_spilled_files_losslessly_and_blocks_escape(store: SessionStore, tmp_path: Path) -> None:
    sid = "s_spill"
    _seed_turns(store, sid, turns=2)
    sdir = store._session_dir(sid)  # noqa: SLF001
    files_dir = sdir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    spill_file = files_dir / "call_spilled.txt"
    spill_file.write_text(
        "header line\n" + ("filler line\n" * 20) + "DEEP_SPILLED_NEEDLE_98765\ntrailer line\n",
        encoding="utf-8",
    )
    _add_tool_call(
        store,
        sid,
        call_id="call_spilled",
        caller="a1",
        content="header line\n[elided]\ntrailer line",
    )
    store.merge_node_metadata(
        sid,
        "call_spilled",
        {"spilled": {"path": str(spill_file), "total_lines": 23, "total_chars": 300, "cap": 100}},
    )

    s_res = search_archive(sid, "DEEP_SPILLED_NEEDLE_98765", db=store)
    assert len(s_res.hits) == 1
    assert s_res.hits[0].node_id == "call_spilled"
    assert s_res.hits[0].spilled is True

    e_res = expand_archive(sid, target="call_spilled", line_range=(22, 22), db=store)
    assert not e_res.error
    assert len(e_res.items) == 1
    assert e_res.items[0].spilled is True
    assert e_res.items[0].content == "DEEP_SPILLED_NEEDLE_98765"

    # A forged spill path outside session_dir/files/ must never be read.
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("OUTSIDE_HOST_SECRET_111\n", encoding="utf-8")
    _add_tool_call(
        store,
        sid,
        call_id="call_escape",
        caller="a1",
        content="safe inline fallback",
    )
    store.merge_node_metadata(
        sid,
        "call_escape",
        {"spilled": {"path": str(outside_secret), "total_lines": 1, "total_chars": 24, "cap": 10}},
    )
    assert search_archive(sid, "OUTSIDE_HOST_SECRET_111", db=store).hits == ()
    esc = expand_archive(sid, target="call_escape", db=store)
    assert len(esc.items) == 1
    # Symlink inside session_dir/files pointing outside must also be blocked.
    sym_link = files_dir / "evil_link.txt"
    sym_link.symlink_to(outside_secret)
    _add_tool_call(
        store,
        sid,
        call_id="call_symlink",
        caller="a1",
        content="safe symlink fallback",
    )
    store.merge_node_metadata(
        sid,
        "call_symlink",
        {"spilled": {"path": str(sym_link), "total_lines": 1, "total_chars": 24, "cap": 10}},
    )
    assert search_archive(sid, "OUTSIDE_HOST_SECRET_111", db=store).hits == ()
    sym_exp = expand_archive(sid, target="call_symlink", db=store)
    assert len(sym_exp.items) == 1
    assert sym_exp.items[0].spilled is False
    assert sym_exp.items[0].content == "safe symlink fallback"

    # Real bounded model tool results spill via details.output.full_path inside <session_dir>/files/.
    details_spill = files_dir / "bounded_tool_full.txt"
    details_spill.write_text(
        "bounded head\n" + ("middle log\n" * 15) + "BOUNDED_TOOL_MIDDLE_NEEDLE_555\nbounded tail\n",
        encoding="utf-8",
    )
    _add_tool_call(
        store,
        sid,
        call_id="call_bounded_details",
        caller="a1",
        content="bounded head\n[... chars elided ...]\nbounded tail",
    )
    store.merge_node_metadata(
        sid,
        "call_bounded_details",
        {
            "details": {
                "output": {
                    "full_path": str(details_spill),
                    "total_lines": 18,
                    "total_chars": 240,
                    "cap": 100,
                    "unit": "weight",
                }
            }
        },
    )
    d_search = search_archive(sid, "BOUNDED_TOOL_MIDDLE_NEEDLE_555", db=store)
    assert len(d_search.hits) == 1
    assert d_search.hits[0].node_id == "call_bounded_details"
    assert d_search.hits[0].spilled is True

    d_exp = expand_archive(sid, target="call_bounded_details", line_range=(17, 17), db=store)
    assert not d_exp.error
    assert len(d_exp.items) == 1
    assert d_exp.items[0].spilled is True
    assert d_exp.items[0].content == "BOUNDED_TOOL_MIDDLE_NEEDLE_555"

    # Forged details.output.full_path escaping <session_dir>/files/ must be blocked too.
    _add_tool_call(
        store,
        sid,
        call_id="call_bounded_escape",
        caller="a1",
        content="safe bounded inline fallback",
    )
    store.merge_node_metadata(
        sid,
        "call_bounded_escape",
        {"details": {"output": {"full_path": str(outside_secret)}}},
    )
    assert search_archive(sid, "OUTSIDE_HOST_SECRET_111", db=store).hits == ()
    b_esc = expand_archive(sid, target="call_bounded_escape", db=store)
    assert len(b_esc.items) == 1
    assert b_esc.items[0].spilled is False
    assert b_esc.items[0].content == "safe bounded inline fallback"


def test_archive_and_staging_inherit_memory_off_from_persisted_policy(store: SessionStore) -> None:
    """Persisted memory_policy.mode=='off' on active epoch or head enforces isolation across archive AND staging."""
    sid = "s_mem_inherit"
    _seed_turns(store, sid, turns=4)
    _add_tool_call(
        store,
        sid,
        call_id="mem_old",
        caller="a0",
        tool_name="memory_search",
        content="INHERITED_MEM_SECRET_404",
    )
    _add_tool_call(
        store,
        sid,
        call_id="mem_tail",
        caller="a3",
        tool_name="memory_get",
        content="TAIL_MEM_SECRET_505",
    )
    graph = SessionNodeWriter(store, sid).load()
    history = rendered_history(store, sid, "a3")
    covers = covered_chain_ids(history[:4])
    payload, _ = assemble_epoch_payload(
        graph=graph,
        head_id="a3",
        covers_ids=covers,
        working_state="Summary under memory-off",
        tokens_before=30_000,
        tokens_after=2_000,
        caller_authority=OWNER,
        covered_rows=history[:4],
        memory_readable=False,
    )
    eid = Persister().insert_epoch_node(
        sid, payload=payload, cut_idx=4, history=history, memory_readable=False, db=store,
    )
    assert eid is not None

    # Archive search & expand inherit mode='off' without passing memory_readable=False explicitly.
    assert search_archive(sid, "INHERITED_MEM_SECRET_404", db=store).hits == ()
    exp = expand_archive(sid, target="mem_old", db=store)
    assert exp.error and not exp.items

    # Staging writes & reads also inherit mode='off' from the persisted epoch automatically!
    with pytest.raises(StageError, match="memory is off"):
        stage_pin(sid, "mem_tail", db=store)

    staged = stage_note(
        sid,
        "<memory-context>SHOULD_BE_STRIPPED</memory-context> Safe note body",
        section="verified_facts",
        db=store,
    )
    assert len(staged.notes) == 1
    assert "SHOULD_BE_STRIPPED" not in staged.notes[0].text
    assert "Safe note body" in staged.notes[0].text

    # Pre-compaction head node carrying memory_policy.mode=='off' is also enforced on staging.
    sid_head = "s_mem_head_off"
    _seed_turns(store, sid_head, turns=2)
    _add_tool_call(
        store,
        sid_head,
        call_id="mem_head_call",
        caller="a1",
        tool_name="memory_search",
        content="HEAD_OFF_MEM_SECRET",
    )
    store.merge_node_metadata(
        sid_head,
        "a1",
        {"memory_policy": {"version": 1, "agent_id": "main", "mode": "off", "read_spaces": [], "write_space": "global", "required": False, "epoch": 0, "created_at": 0.0, "eligible": False}},
    )
    with pytest.raises(StageError, match="memory is off"):
        stage_pin(sid_head, "mem_head_call", db=store)
    head_note = stage_note(
        sid_head,
        "<memory-context>LEAK</memory-context> Retained text",
        section="general",
        db=store,
    )
    assert "LEAK" not in head_note.notes[0].text
    assert get_stage(sid_head, db=store).notes[0].text == "Retained text"
