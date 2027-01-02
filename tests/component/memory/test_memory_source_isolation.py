"""A pending memory batch is scoped to its session, source versions and destination."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.memory import store, writing
from openprogram.state.memory.management.transaction import TransactionError, staged_edit

MARKER = writing.WRITTEN_NODE_MARKER


@pytest.fixture
def memory(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    db = SessionDB(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(writing, "_counter", lambda: len)
    monkeypatch.setattr(writing, "_agent", lambda *_args, **_kwargs: object())
    for sid in ("alpha", "beta"):
        db.append_message(sid, {
            "id": "u1", "role": "user", "content": f"{sid} uses Python",
            **owner_authority("owner/install/0000000000000000"),
        })
    try:
        yield db, store.ensure()
    finally:
        db.close()


def _write(sid, messages):
    return writing.write_session(sid, messages, token_threshold=10_000, force=True)


def test_repeated_offers_and_same_id_corrections_across_sessions(memory, monkeypatch):
    db, _ = memory
    calls = []

    def extract(*_args, sessions, **_kw):
        calls.append((sessions[0]["refs"], sessions[0]["turns"][-1][1]))
        return []

    monkeypatch.setattr(writing, "extract_facts", extract)
    db.append_message("alpha", {
        "id": "u2", "role": "user", "content": "Run tests", "predecessor": "u1",
        **owner_authority("owner/install/0000000000000000"),
    })
    first = db.get_branch("alpha")
    assert _write("alpha", first)
    assert not _write("alpha", first)
    assert _write("beta", db.get_branch("beta"))
    db.update_node("alpha", "u1", output="Correction: alpha uses Go")
    corrected = db.get_branch("alpha")
    assert _write("alpha", corrected)
    assert not _write("alpha", corrected)
    assert calls == [
        (["openprogram/alpha/u1", "openprogram/alpha/u2"], "Run tests"),
        (["openprogram/beta/u1"], "beta uses Python"),
        (["openprogram/alpha/u1"], "Correction: alpha uses Go"),
    ]


def test_what_a_turn_cost_is_no_new_source_and_what_it_says_is(memory, monkeypatch):
    """Usage and cost are written to a message after its turn. They do not offer
    it to memory again. A receipt for other words does not cover it."""
    from openprogram.state.memory.waiting_turns import WRITTEN_SOURCE_VERSION, current_marker

    db, _ = memory
    calls = []
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, sessions, **_kw: calls.append(sessions[0]["refs"]) or [])
    assert _write("alpha", db.get_branch("alpha"))
    marker = current_marker(db.get_branch("alpha")[0])
    assert marker

    db.update_node("alpha", "u1", metadata={
        "tokens": 900, "cost": 0.42, "input_tokens": 700, "output_tokens": 200,
        "cache_read_tokens": 600, "usage": {"total_tokens": 900}, "tool_calls": [{"id": "t"}], "finished_at": 9.0,
    })
    billed = db.get_branch("alpha")
    assert (billed[0]["cost"], billed[0]["tokens"]) == (0.42, 900)
    assert current_marker(billed[0]) == marker
    assert not _write("alpha", billed)
    assert calls == [["openprogram/alpha/u1"]]

    assert current_marker({**billed[0], "content": "other words"}) is None
    assert current_marker({**billed[0], WRITTEN_SOURCE_VERSION: "0" * 64}) is None


def test_a_batch_from_another_session_is_refused_before_extraction(memory, monkeypatch):
    db, _ = memory
    calls = []
    monkeypatch.setattr(writing, "extract_facts", lambda *a, **kw: calls.append(kw) or [])
    with pytest.raises(TransactionError) as error:
        _write("beta", db.get_branch("alpha"))
    assert error.value.code == "SOURCE_NOT_ALLOWED"
    assert calls == []
    assert not db.get_branch("beta")[0].get(MARKER)


def test_while_a_model_waits_an_edit_and_an_independent_writer_can_finish(memory, monkeypatch):
    db, root = memory
    started, release = Event(), Event()

    def extract(*_args, sessions, **_kw):
        if sessions[0]["refs"] == ["openprogram/alpha/u1"]:
            started.set()
            assert release.wait(8)
        return []

    monkeypatch.setattr(writing, "extract_facts", extract)
    first = db.get_branch("alpha")
    with ThreadPoolExecutor(max_workers=1) as pool:
        blocked = pool.submit(_write, "alpha", first)
        try:
            assert started.wait(4)
            ok, message = staged_edit(
                root,
                lambda stage: (stage / "topics/owner.md").write_text("# Owner\n\nUse Python.\n"),
                timeout_s=0,
            )
            assert ok, message
            assert "Use Python" in (root / "topics/owner.md").read_text()
            with pytest.raises(TransactionError) as error:
                _write("alpha", first)
            assert error.value.code == "CONCURRENT_UPDATE"
            assert _write("beta", db.get_branch("beta"))
            assert db.get_branch("beta")[0].get(MARKER)
            assert not blocked.done()
        finally:
            release.set()
        assert blocked.result(5)
    assert not _write("alpha", first)


@pytest.mark.parametrize("mutation", ["text", "authority", "destination", "automation"])
def test_a_late_decline_cannot_mark_a_changed_source(memory, monkeypatch, mutation):
    db, root = memory
    from openprogram.state.memory import project_layer
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    db.merge_node_metadata("alpha", "u1", {"source": "web"})

    def extract(*_args, **_kw):
        if mutation == "text":
            db.update_node("alpha", "u1", output="alpha uses Go")
        elif mutation == "authority":
            db.merge_node_metadata("alpha", "u1", {"authority_tier": "paired"})
        elif mutation == "automation":
            db.merge_node_metadata("alpha", "u1", {"automation": "reminder"})
        else:
            monkeypatch.setattr(project_layer, "write_root", lambda *_: root / "other")
        return []

    monkeypatch.setattr(writing, "extract_facts", extract)
    with pytest.raises(TransactionError) as error:
        _write("alpha", db.get_branch("alpha"))
    assert error.value.code == "CONCURRENT_UPDATE"
    assert not db.get_branch("alpha")[0].get(MARKER)
    assert RuntimeStateStore(root).load().local_batches == 0


def _stage_language(cwd):
    from openprogram.state.memory.chat_references import link

    path = Path(cwd) / "topics/language.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("# Language\n\nAlpha uses Python.[^e1]\n\n"
                    f"[^e1]: Time: `2026-08-10`; Sources: [note]({link('openprogram/alpha/u1')})\n")
    return SimpleNamespace(
        turns=[], reply="done", text="done", num_turns=1,
        input_tokens=10, output_tokens=5, stop_reason="end_turn",
        anthropic_equivalent_cost_usd=0.0,
    )


@pytest.mark.parametrize("when", ["before_install", "during_install", "unchanged"])
def test_the_real_staged_install_checks_its_source_and_never_retries_stale_edits(memory, monkeypatch, when):
    from openprogram.state.memory.management import agent as management
    from openprogram.state.memory.management import block_views

    db, root = memory
    runs = []
    stale = when != "unchanged"
    if when == "during_install":
        original = block_views.replace_file
        changed = False

        def replace(source, destination):
            nonlocal changed
            original(source, destination)
            if not changed and destination == root / "topics":
                changed = True
                db.update_node("alpha", "u1", output="Correction: alpha uses Go")

        monkeypatch.setattr(block_views, "replace_file", replace)

    def run(*, cwd, **_):
        runs.append(cwd)
        result = _stage_language(cwd)
        if when == "before_install":
            db.update_node("alpha", "u1", output="Correction: alpha uses Go")
        return result

    monkeypatch.setattr(management, "management_tools", lambda *_: [])
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, **_kw: None)
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_kw: SimpleNamespace(run=run))
    first = db.get_branch("alpha")
    if stale:
        with pytest.raises(TransactionError) as error:
            _write("alpha", first)
        assert error.value.code == "CONCURRENT_UPDATE"
    else:
        assert _write("alpha", first)
    assert len(runs) == 1
    assert (root / "topics/language.md").is_file() is not stale
    assert bool(db.get_branch("alpha")[0].get(MARKER)) is not stale


@pytest.mark.parametrize("case", ["suppress", "cooperate", "expired"])
def test_a_detached_agent_has_a_deadline_and_its_own_provider_recovery(tmp_path, monkeypatch, case):
    from openprogram.models.providers.failures.recovery import RecoveryState, current_recovery
    from openprogram.models.providers.types import AssistantMessage, Model, Usage
    from openprogram.runtime.conversation import memory_agent
    from openprogram.state.memory.writer_agent import AgentExecutionError

    signals = []
    foreground = RecoveryState()

    class Blocked:
        messages = [AssistantMessage(content=[], api="scripted", provider="scripted", model="stub",
                                     usage=Usage(input=11, output=2), timestamp=0)]

        def __init__(self, *args, **kwargs):
            pass

        def abort(self):
            signals.append("abort")

        async def run(self, prompt):
            signals.append(current_recovery.get() is not foreground)
            if case == "expired":
                return None
            try:
                await asyncio.wait_for(asyncio.Event().wait(), timeout=0.5)
            except asyncio.CancelledError:
                if case != "suppress":
                    raise
                return None

    model = Model(id="stub", name="stub", api="scripted", provider="scripted",
                  base_url="https://scripted.invalid")
    monkeypatch.setattr(memory_agent, "AgentSession", Blocked)
    monkeypatch.setattr(memory_agent, "_default_model", lambda _: model)
    monkeypatch.setattr(memory_agent, "WRITER_TIMEOUT_SECONDS", 0 if case == "expired" else 0.02)
    token = current_recovery.set(foreground)
    try:
        with pytest.raises(AgentExecutionError) as error:
            memory_agent.OpenProgramAgent().run(prompt="write", system_prompt="writer", cwd=tmp_path)
        assert error.value.retryable and error.value.reason == "timeout"
        assert (error.value.input_tokens, error.value.output_tokens) == (11, 2)
        assert current_recovery.get() is foreground
        assert signals == [True, "abort"]
    finally:
        current_recovery.reset(token)


def test_foreground_turn_commits_with_the_real_backend_waiting_in_extraction(tmp_path, monkeypatch):
    """Only model outputs are scripted. The actual queue, backend and session store run."""
    from tests.support.request_bytes import install_bench, reply

    from openprogram.models.providers.types import TextContent
    from openprogram.runtime.conversation import turn_runtime
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    bench = install_bench(monkeypatch, tmp_path, "codex", [])
    sid = "hang"
    owner = owner_authority("owner/install/0000000000000000")
    backend = LocalMemoryBackend()
    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: backend)
    monkeypatch.setattr(writing, "_counter", lambda: len)
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_kw: object())
    started, release, timed_out = Event(), Event(), Event()
    batches = []

    def extract(*_a, sessions, **_kw):
        batches.append(sessions[0]["refs"])
        if len(batches) == 1:
            started.set()
            if not release.wait(8):
                timed_out.set()
        return []

    monkeypatch.setattr(writing, "extract_facts", extract)
    writing.note_compacted(sid)
    try:
        try:
            bench.turn("first", reply(bench.model, TextContent(text="answer 1")), session_id=sid, **owner)
            assert started.wait(4)
            bench.turn("second", reply(bench.model, TextContent(text="answer 2")), session_id=sid, **owner)
            assert not timed_out.is_set() and len(batches) == 1
            rows = bench.db.get_branch(sid)
            assert [row["content"] for row in rows if row["role"] == "assistant"] == ["answer 1", "answer 2"]
        finally:
            release.set()
            turn_runtime._memory_jobs.join()
        rows = bench.db.get_branch(sid)
        assert len(batches) == 2 and not set(batches[0]).intersection(batches[1])
        assert all(row.get(MARKER) for row in rows if row["role"] in ("user", "assistant"))
    finally:
        writing._compacted.discard(sid)
        bench.db.close()


def test_the_pending_count_includes_a_corrected_version(memory, monkeypatch):
    from openprogram.state.memory import waiting_turns
    from openprogram.state.memory.runtime.writer_status import pending_turn_count

    db, root = memory
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, **_kw: [])
    for sid in ("alpha", "beta"):
        assert _write(sid, db.get_branch(sid))
    workspace = store.workspace_id()

    def counts():
        groups = {sid: facts["memory"] for sid, facts in db.facts_for(["alpha", "beta"]).items()}
        return waiting_turns.waiting_counts(groups, workspace)

    assert counts() == {"alpha": 0, "beta": 0}
    assert pending_turn_count(root, db) == (0, 0)
    db.update_node("alpha", "u1", output="Correction: alpha uses Go")
    assert pending_turn_count(root, db) == (1, 0)
    assert counts() == {"alpha": 1, "beta": 0}
    assert _write("alpha", db.get_branch("alpha"))
    assert pending_turn_count(root, db) == (0, 0)
    assert counts() == {"alpha": 0, "beta": 0}


def test_a_stale_offer_advances_past_a_consumed_batch(memory, monkeypatch):
    db, _ = memory
    calls = []
    db.append_message("alpha", {
        "id": "u2", "role": "user", "content": "Run tests", "predecessor": "u1",
        **owner_authority("owner/install/0000000000000000"),
    })

    def extract(*_a, sessions, **_kw):
        calls.append(sessions[0]["refs"])
        return []

    monkeypatch.setattr(writing, "extract_facts", extract)
    stale = db.get_branch("alpha")
    assert writing.write_session("alpha", stale, token_threshold=1)
    assert writing.write_session("alpha", stale, token_threshold=1)
    assert not writing.write_session("alpha", stale, token_threshold=1)
    assert calls == [["openprogram/alpha/u1"], ["openprogram/alpha/u2"]]


def test_an_older_empty_pass_cannot_clear_a_newer_compaction(memory, monkeypatch):
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    db, _ = memory
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, **_kw: [])
    assert _write("alpha", db.get_branch("alpha"))
    get_branch = db.get_branch

    def compact_again(*args, **kwargs):
        writing.note_compacted("alpha")
        return get_branch(*args, **kwargs)

    writing.note_compacted("alpha")
    backend = LocalMemoryBackend()
    try:
        with monkeypatch.context() as scope:
            scope.setattr(db, "get_branch", compact_again)
            assert backend.write(session_id="alpha") is None
        assert writing.write_due("alpha")
        assert backend.write(session_id="alpha") is None
        assert not writing.write_due("alpha")
    finally:
        writing._compacted.discard("alpha")


def test_a_moved_project_is_rejected_even_if_it_changed_before_the_first_read(memory, monkeypatch):
    from openprogram.state.memory import project_layer

    db, root = memory
    monkeypatch.setattr(project_layer, "write_root", lambda *_: root / "another")
    calls = []
    monkeypatch.setattr(writing, "extract_facts", lambda *a, **kw: calls.append(kw) or [])
    with pytest.raises(TransactionError) as error:
        _write("alpha", db.get_branch("alpha"))
    assert error.value.code == "CONCURRENT_UPDATE"
    assert calls == []
    assert not db.get_branch("alpha")[0].get(MARKER)


@pytest.mark.parametrize("origin", [{"automation": "reminder"}, {"message_origin": "agent_delivery"}])
def test_an_owner_authorized_wake_and_its_reply_are_not_memory_sources(tmp_path, monkeypatch, origin):
    from tests.support.request_bytes import install_bench, reply

    from openprogram.models.providers.types import TextContent
    from openprogram.runtime.conversation import turn_runtime
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    bench = install_bench(monkeypatch, tmp_path, "codex", [])
    sid = "automated"
    owner = owner_authority("owner/install/0000000000000000")
    backend = LocalMemoryBackend()
    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: backend)
    monkeypatch.setattr(writing, "_counter", lambda: len)
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_kw: object())
    calls = []

    def extract(*_a, sessions, **_kw):
        calls.append([text for speaker, text in sessions[0]["turns"]])
        return []

    monkeypatch.setattr(writing, "extract_facts", extract)
    try:
        for trigger in (origin, {}):
            writing.note_compacted(sid)
            answer = "automatic reply" if trigger else "human reply"
            bench.turn("Act on it now.", reply(bench.model, TextContent(text=answer)),
                       session_id=sid, source="web", **trigger, **owner)
            turn_runtime._memory_jobs.join()
        assert calls == [["Act on it now.", "human reply"]]
        rows = [row for row in bench.db.get_branch(sid) if row["role"] in ("user", "assistant")]
        key, value = next(iter(origin.items()))
        assert rows[1].get(key) == value
        assert not rows[2].get(key) and not rows[3].get(key)
        assert [bool(row.get(MARKER)) for row in rows] == [False, False, True, True]
    finally:
        writing._compacted.discard(sid)
        bench.db.close()


@pytest.mark.parametrize("extra", [
    {"automation": "handoff"}, {"automation": "automatic_goal"}, {"source": "live_control_followup", "automation": "live_control"},
    {"origin": "agent_delivery"}, {"steering": True, "origin": "agent", "message_origin": "agent_delivery"},
])
def test_machine_origin_is_never_promoted_by_owner_permissions(memory, monkeypatch, extra):
    db, _ = memory
    db.merge_node_metadata("alpha", "u1", {"source": "web", **extra})
    calls = []
    monkeypatch.setattr(writing, "extract_facts", lambda *a, **kw: calls.append(kw) or [])
    assert not _write("alpha", db.get_branch("alpha"))
    assert not calls


@pytest.mark.parametrize("phase", ["extract_empty", "after_agent", "during_install"])
@pytest.mark.parametrize("change", ["imports", "backend", "writer", "native", "unchanged"])
def test_live_writer_permissions_guard_files_and_receipts(memory, monkeypatch, change, phase):
    from openprogram.state.memory import policy
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.management import agent as management
    from openprogram.state.memory.management import block_views
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    db, root = memory
    settings = {"backend": "local", "writer": {"imported_sessions": True}}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {"memory": settings})
    db.merge_node_metadata("alpha", "u1", {"source": "web" if change == "native" else "import"})
    checks = []

    def change_permission():
        assert policy.current() is None
        checks.append(phase)
        if change in ("imports", "native"):
            settings["writer"]["imported_sessions"] = False
        elif change == "backend":
            settings["backend"] = "none"
        elif change == "writer":
            settings["writer"]["enabled"] = False

    def extract(*_args, **_kw):
        if phase == "extract_empty":
            change_permission()
            return []
        return None

    def run(*, cwd, **_):
        result = _stage_language(cwd)
        if phase == "after_agent":
            change_permission()
        return result

    replace = block_views.replace_file

    def install(source, destination):
        replace(source, destination)
        if phase == "during_install" and not checks and destination == root / "topics":
            change_permission()

    monkeypatch.setattr(block_views, "replace_file", install)
    monkeypatch.setattr(management, "management_tools", lambda *_: [])
    monkeypatch.setattr(writing, "extract_facts", extract)
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_kw: SimpleNamespace(run=run))
    failure = LocalMemoryBackend().write(session_id="alpha", force=True)
    allowed = change in ("unchanged", "native")
    assert checks == [phase]
    assert (root / "topics/language.md").is_file() is (allowed and phase != "extract_empty")
    assert bool(db.get_branch("alpha")[0].get(MARKER)) is allowed
    assert RuntimeStateStore(root).load().local_batches == int(allowed)
    if allowed:
        assert failure is None
    else:
        assert failure is not None and failure.reason_code == "CONCURRENT_UPDATE"


def test_failed_receipt_rolls_back_the_topic_and_does_not_count_a_batch(memory, monkeypatch):
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.management import agent as management
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    db, root = memory
    attempts = []

    def fail_mark(*args):
        attempts.append(args[0])
        raise TransactionError("CONCURRENT_UPDATE", "source no longer writable", retryable=True)

    monkeypatch.setattr(db, "merge_node_metadata_batch", fail_mark)
    monkeypatch.setattr(management, "management_tools", lambda *_: [])
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, **_kw: None)
    runner = SimpleNamespace(run=lambda *, cwd, **_: _stage_language(cwd))
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_kw: runner)
    failure = LocalMemoryBackend().write(session_id="alpha", force=True)
    assert attempts == ["alpha"]
    assert failure is not None and failure.reason_code == "CONCURRENT_UPDATE"
    assert not (root / "topics/language.md").exists()
    assert not db.get_branch("alpha")[0].get(MARKER)
    assert RuntimeStateStore(root).load().local_batches == 0


def test_an_edit_between_validation_and_marking_stays_unmarked(memory, monkeypatch):
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.runtime.batch_sources import BatchSources
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    db, root = memory
    mark = BatchSources.mark

    def correct_then_mark(self, batch):
        db.update_node("alpha", "u1", output="Use Go instead")
        mark(self, batch)

    monkeypatch.setattr(BatchSources, "mark", correct_then_mark)
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, **_kw: [])
    failure = LocalMemoryBackend().write(session_id="alpha", force=True)
    row = db.get_branch("alpha")[0]
    assert row["content"] == "Use Go instead"
    assert not row.get(MARKER)
    assert failure is not None and failure.reason_code == "CONCURRENT_UPDATE"
    assert RuntimeStateStore(root).load().local_batches == 0


@pytest.mark.parametrize("retry_after_reopen", [False, True])
@pytest.mark.parametrize("outcome", ["topic", "decline"])
def test_a_failed_second_mark_keeps_the_whole_batch_pending(
    memory, monkeypatch, outcome, retry_after_reopen,
):
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.management import agent as management
    from openprogram.state.memory.runtime.state import RuntimeStateStore
    from openprogram.state.store.session.conversation import Conversation

    db, root = memory
    db.append_message("alpha", {
        "id": "u2", "role": "user", "content": "Run tests", "predecessor": "u1",
        **owner_authority("owner/install/0000000000000000"),
    })
    refs = ["openprogram/alpha/u1", "openprogram/alpha/u2"]
    batches, attempts = [], []

    def extract(*_args, sessions, **_kw):
        batches.append(sessions[0]["refs"])
        return [] if outcome == "decline" else None

    change = Conversation.change

    def fail_second(self, node_id, fields, metadata):
        if MARKER in (metadata or {}):
            attempts.append(node_id)
            if node_id == "u2":
                raise OSError("cannot append second source mark")
        return change(self, node_id, fields, metadata)

    monkeypatch.setattr(management, "management_tools", lambda *_: [])
    monkeypatch.setattr(writing, "extract_facts", extract)
    runner = SimpleNamespace(run=lambda *, cwd, **_: _stage_language(cwd))
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_kw: runner)
    backend = LocalMemoryBackend()
    with monkeypatch.context() as broken:
        broken.setattr(Conversation, "change", fail_second)
        failure = backend.write(session_id="alpha", force=True)
    assert attempts[:2] == ["u1", "u2"]
    assert not (root / "topics/language.md").exists()
    assert RuntimeStateStore(root).load().local_batches == 0
    reopened = SessionDB(db.root_path)
    try:
        def marked(reader):
            return [row["id"] for row in reader.get_branch("alpha") if row.get(MARKER)]

        assert (marked(db), marked(reopened)) == ([], [])
        assert failure is not None and failure.retryable
        assert attempts == ["u1", "u2"]
        if retry_after_reopen:
            monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: reopened)
        assert backend.write(session_id="alpha", force=True) is None
        assert batches == [refs, refs]
        assert (root / "topics/language.md").is_file() is (outcome == "topic")
        assert marked(db) == marked(reopened) == ["u1", "u2"]
        assert RuntimeStateStore(root).load().local_batches == 1
    finally:
        reopened.close()


@pytest.mark.parametrize("second", [False, True])
def test_an_error_after_the_marks_are_committed_keeps_topics_and_receipts(memory, monkeypatch, second):
    import errno

    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.management import agent as management
    from openprogram.state.memory.runtime.state import RuntimeStateStore
    from openprogram.state.store.catalog import Catalog

    db, root = memory
    if second:
        db.append_message("alpha", {
            "id": "u2", "role": "user", "content": "Run tests", "predecessor": "u1",
            **owner_authority("owner/install/0000000000000000"),
        })
    monkeypatch.setattr(management, "management_tools", lambda *_: [])
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, **_kw: None)
    runner = SimpleNamespace(run=lambda *, cwd, **_: _stage_language(cwd))
    monkeypatch.setattr(writing, "_agent", lambda *_a, **_kw: runner)
    errors = []

    def fail(_catalog, record):
        # The first thing that happens after the commit.
        errors.append(record.path)
        raise OSError(errno.EIO, "the catalog cannot be written")

    backend = LocalMemoryBackend()
    with monkeypatch.context() as fault:
        fault.setattr(Catalog, "update", fail)
        failure = backend.write(session_id="alpha", force=True)
    assert errors
    assert failure is None
    assert (root / "topics/language.md").exists()
    reopened = SessionDB(db.root_path)
    try:
        for reader in (db, reopened):
            expected = ["u1", "u2"] if second else ["u1"]
            assert [row["id"] for row in reader.get_branch("alpha") if row.get(MARKER)] == expected
        assert backend.write(session_id="alpha", force=True) is None
        assert RuntimeStateStore(root).load().local_batches == 1
    finally:
        reopened.close()


def _say(db, sid, number, chars):
    db.append_message(sid, {
        "id": f"m{number}", "role": "user", "content": f"fact {number} " + "x" * chars,
        "predecessor": "u1" if number == 1 else f"m{number - 1}",
        **owner_authority("owner/install/0000000000000000"),
    })


def test_auto_writes_when_the_tokens_gather_before_the_turns_do(memory, monkeypatch):
    from openprogram.state.memory import local_backend
    from openprogram.state.memory.management.config import MemoryConfig

    db, _ = memory
    monkeypatch.setattr(local_backend, "load_memory_config", lambda: MemoryConfig(writer_trigger_tokens=8_000))
    written = []
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, sessions, **_kw: written.append(sessions[0]["refs"]) or [])
    backend = local_backend.LocalMemoryBackend()
    writing._live_turns.reset("alpha")
    try:
        _say(db, "alpha", 1, 3_000)
        assert backend.write(session_id="alpha") is None and written == []
        # The second turn reaches memory.writer.trigger_tokens, long before trigger_turns.
        _say(db, "alpha", 2, 6_000)
        assert backend.write(session_id="alpha") is None
        assert written == [["openprogram/alpha/u1", "openprogram/alpha/m1", "openprogram/alpha/m2"]]
        # What was written no longer counts.
        _say(db, "alpha", 3, 100)
        assert backend.write(session_id="alpha") is None and len(written) == 1
    finally:
        writing._live_turns.reset("alpha")


def test_looking_for_gathered_tokens_reads_no_more_than_the_unwritten_end(memory, monkeypatch):
    db, _ = memory
    monkeypatch.setattr(writing, "extract_facts", lambda *_a, **_kw: [])
    for number in range(1, 21):
        _say(db, "alpha", number, 10)
    assert _write("alpha", db.get_branch("alpha"))
    _say(db, "alpha", 21, 10)
    read = []
    back = db.iter_branch_back

    def counted(session_id):
        for row in back(session_id):
            read.append(row["id"])
            yield row

    monkeypatch.setattr(db, "iter_branch_back", counted)
    assert not writing.tokens_gathered("alpha", token_threshold=8_000)
    assert read == ["m21", "m20"]
    assert [row["id"] for row in back("alpha")] == [row["id"] for row in db.get_branch("alpha")][::-1]
    assert not writing.tokens_gathered("unknown", token_threshold=8_000)
