"""send_message busy-target inbox — queue, drain, limits.

Covers (design: agent-collaboration.md §5.4):
  * busy target → message queued (not delivered, not dropped)
  * drain at turn end → each entry delivered through run_agent_turn_async
    with the sender receipt header + caller routing
  * queued delivery inherits the spawn depth recorded at enqueue (+1)
  * per-target cap (50): oldest dropped + notice in the sender session
  * duplicate suppression: identical message from the same sender within
    the 60s window is rejected
"""
from __future__ import annotations

import json
import threading

import pytest

from openprogram.runtime.conversation.peer_agents import inbox
from openprogram.programs.tools.agents.send_message.send_message.send_message import (
    _send_message_impl,
)


@pytest.fixture
def two_sessions(tmp_path, monkeypatch):
    """Sender session p1 (bound on the ContextVars) + target session t1."""
    from openprogram.runtime.jobs import runner as runner_mod
    from openprogram.state.store.session.session_store import SessionStore

    # A previous test's runner can still own the ledger of an expired store.
    runner_mod.shutdown_runner()
    s = SessionStore(tmp_path / "sessions-git")
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: s)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: s)

    s.create_session("p1", "main", title="sender")
    s.append_message("p1", {"id": "u1", "role": "user", "content": "hi",
                            "timestamp": 0, "predecessor": None})
    s.append_message("p1", {"id": "a1", "role": "assistant", "content": "ok",
                            "timestamp": 0, "predecessor": "u1"})

    s.create_session("t1", "main", title="target")
    s.append_message("t1", {"id": "u2", "role": "user", "content": "yo",
                            "timestamp": 0, "predecessor": None})
    s.append_message("t1", {"id": "b1", "role": "assistant", "content": "sup",
                            "timestamp": 0, "predecessor": "u2"})

    from openprogram.runtime.execution.run_control import binding as run_control_binding
    from openprogram.state import store as store_mod
    sid_tok = run_control_binding._current_session_id.set("p1")
    turn_tok = store_mod._current_turn_id.set("a1")
    # Every message is a tracked Job, so a queued one is admitted by the job
    # runner. Build it on the empty store and stop it with the test.
    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    runner = runner_mod.get_runner()
    yield s
    runner_mod.shutdown_runner()
    for thread in (runner._dispatcher_thread, runner._reconciler_thread, runner._budget_thread):
        thread.join()
    run_control_binding._current_session_id.reset(sid_tok)
    store_mod._current_turn_id.reset(turn_tok)


@pytest.fixture
def busy_target(two_sessions, monkeypatch):
    """A turn has t1's branch until ``busy_target.clear()``."""
    from openprogram.runtime.execution import branch_holder
    busy = threading.Event()
    busy.set()
    monkeypatch.setattr(branch_holder, "taken", lambda _store, sid, _branch=None: sid == "t1" and busy.is_set())
    return busy


def _capture_async(monkeypatch):
    """Patch run_agent_turn_async at its definition site (inbox and
    send_message both import it lazily from there) and capture kwargs."""
    calls: list[dict] = []

    def fake_async(**kw):
        calls.append(kw)
        return "task_fake"

    monkeypatch.setattr(
        "openprogram.runtime.conversation.peer_agents.sub_agent_run.run_agent_turn_async", fake_async)
    return calls


def test_busy_send_enqueues(two_sessions, busy_target, monkeypatch):
    calls = _capture_async(monkeypatch)
    out = _send_message_impl("hello t1", to="t1:b1")
    assert "[queued]" in out
    assert "busy" in out
    assert calls == []                      # nothing delivered yet
    assert inbox.pending_count("t1") == 1


def test_drain_delivers_then_removes(two_sessions, busy_target, monkeypatch):
    calls = _capture_async(monkeypatch)
    _send_message_impl("hello t1", to="t1:b1")
    assert inbox.pending_count("t1") == 1

    # Release the busy state before draining (turn ended).
    busy_target.clear()

    delivered = inbox.drain("t1")
    assert delivered == 1
    assert inbox.pending_count("t1") == 0
    kw = calls[0]
    assert kw["session_id"] == "t1"
    assert kw["caller_session_id"] == "p1"   # reply routes back to sender
    assert kw["caller_msg_id"] == "a1"
    assert kw["prompt"].startswith("[message from p1:a1 (sender)]")
    assert "hello t1" in kw["prompt"]
    # Delivered onto the target's current head.
    head = (two_sessions.get_session("t1") or {}).get("head_id")
    assert kw["branch_from"] == head


def test_drain_leaves_entry_on_failed_delivery(two_sessions, busy_target, monkeypatch):
    """Deliver-then-delete: a failed submission keeps the entry queued."""
    _send_message_impl("keep me", to="t1:b1")

    def boom(**kw):
        raise RuntimeError("runner down")
    monkeypatch.setattr(
        "openprogram.runtime.conversation.peer_agents.sub_agent_run.run_agent_turn_async", boom)
    assert inbox.drain("t1") == 0
    assert inbox.pending_count("t1") == 1


def test_a_crash_after_the_delivery_does_not_deliver_it_again(two_sessions, monkeypatch):
    """The entry that stands by for a steer has no Job before it is handed over."""
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.runtime.jobs.store import list_jobs

    monkeypatch.setattr(JobRunner, "_claim_job", lambda *_args: None)  # the messages stay queued
    remove = inbox._remove

    def killed(*_args):
        raise SystemExit("the Worker is killed")

    monkeypatch.setattr(inbox, "_remove", killed)
    inbox.enqueue("t1", message="once", sender_session_id="p1", sender_msg_id="a1", sender_agent_id="main",
                  agent_id="main", target_head_id="b1", chain_messages=0, dedup=False)
    with pytest.raises(SystemExit):
        inbox.drain("t1")
    assert inbox.pending_count("t1") == 1

    monkeypatch.setattr(inbox, "_remove", remove)
    assert inbox.drain("t1") == 0
    assert inbox.pending_count("t1") == 0
    assert len(list_jobs("t1")) == 1


def _returned(store, session_id="t1"):
    """The Jobs given back, with the notice their sender gets."""
    from openprogram.runtime.jobs import notices
    from openprogram.runtime.jobs.store import list_jobs, load_job
    jobs = [job for job in list_jobs(session_id) if job.status.value == "errored"]
    pending = [entry["job_id"] for entry in notices._load(notices._path("p1"))[0]]
    assert sorted(pending) == sorted(job.id for job in jobs)
    return [load_job(session_id, job.id) for job in jobs]


def test_a_message_to_a_deleted_branch_is_given_back_at_once(two_sessions, busy_target, monkeypatch):
    """Its sender learns why, in both languages, and gets the text; a message
    for another branch waits on and is delivered."""
    from openprogram.runtime.jobs import notices
    calls = _capture_async(monkeypatch)
    s = two_sessions
    _send_message_impl("audit the config", to="t1:b1")
    s.append_message("t1", {"id": "b9", "role": "assistant", "content": "another version",
                            "timestamp": 0, "predecessor": "u2"})
    s.set_head("t1", "b9")
    _send_message_impl("and the tests", to="t1:b9")
    s.delete_branch_tail("t1", "b1")

    assert inbox.drain("t1") == 0 and calls == []
    (job,) = _returned(s)
    assert job.reason_code == "delivery.branch_deleted" and inbox.pending_count("t1") == 1
    (item,) = notices.notice_items([job])
    assert item["kind"] == "returned" and item["failed"]
    assert "no longer there" in item["message"] and "目标分支已不存在" in item["message_zh"]
    text = notices.notice_text([job])
    assert text.startswith("A message you sent was not delivered.") and "The message:\naudit the config" in text
    assert "Details:" not in text

    busy_target.clear()
    assert inbox.drain("t1") == 1 and calls[0]["branch_from"] == "b9"


def test_a_message_follows_its_branch_when_the_last_message_is_deleted(two_sessions, busy_target, monkeypatch):
    calls = _capture_async(monkeypatch)
    _send_message_impl("hello t1", to="t1:b1")
    two_sessions.delete_nodes("t1", ["b1"])
    busy_target.clear()
    assert inbox.drain("t1") == 1
    assert calls[0]["branch_from"] == "u2"


def test_a_hand_over_that_never_succeeds_ends_and_the_next_message_goes_on(two_sessions, busy_target, monkeypatch):
    from types import SimpleNamespace
    from openprogram.runtime.jobs import notices
    clock = SimpleNamespace(now=1000.0)
    for module in (inbox, notices):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock.now))
    _send_message_impl("first", to="t1:b1")
    _send_message_impl("second", to="t1:b1")
    tried: list[tuple[float, str]] = []

    def start(**kw):
        tried.append((clock.now, kw["subject"]))
        if kw["subject"] == "first":
            raise OSError("database is locked")

    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.sub_agent_run.run_agent_turn_async", start)
    busy_target.clear()
    for _ in range(400):
        inbox.drain("t1")
        clock.now += 1
    # The later message kept its place, and a restart goes on from the tries on the entry.
    assert [subject for _, subject in tried] == ["first"] * notices.ADMIT_ATTEMPTS + ["second"]
    pauses = [later - now for (now, _), (later, _) in zip(tried, tried[1:])]
    assert pauses == [2, 4, 8, 16, 32, 60, 60, 0]
    (job,) = _returned(two_sessions)
    assert job.reason_code == "delivery.not_started" and "database is locked" in job.error
    assert "Details: OSError: database is locked" in notices.notice_text([job])
    assert inbox.pending_count("t1") == 0


def test_queued_delivery_inherits_both_chain_counts(two_sessions, busy_target, monkeypatch):
    """A queued hop spends a message like a direct one, and creates no
    agent, so the generation count crosses the queue unchanged."""
    from openprogram.runtime.jobs.chain_budgets import (
        set_chain_generations, set_chain_messages,
    )
    calls = _capture_async(monkeypatch)
    tokens = [set_chain_messages(3), set_chain_generations(1)]
    try:
        _send_message_impl("deep hello", to="t1:b1")
    finally:
        for tok in tokens:
            tok.var.reset(tok)
    assert inbox.drain("t1") == 0  # the target's turn is still running
    busy_target.clear()
    delivered = inbox.drain("t1")
    assert delivered == 1
    assert calls[0]["chain_messages"] == 4      # recorded 3 messages, +1
    assert calls[0]["chain_generations"] == 1
    assert calls[0]["caller_chain_generations"] == 1


def test_drain_reads_legacy_spawn_depth_key(two_sessions, monkeypatch):
    """An inbox.json written before the rename stores the count under
    ``spawn_depth``; drain still honours it."""
    calls = _capture_async(monkeypatch)
    inbox.enqueue(
        "t1", message="old entry", sender_session_id="p1",
        sender_msg_id="a1", sender_agent_id="main", agent_id="main",
        chain_messages=0, target_head_id="b1",
    )
    path = inbox._inbox_path("t1")
    blob = json.loads(path.read_text(encoding="utf-8"))
    entry = blob["entries"][0]
    entry.pop("chain_messages")
    entry["spawn_depth"] = 5
    path.write_text(json.dumps(blob), encoding="utf-8")

    assert inbox.drain("t1") == 1
    assert calls[0]["chain_messages"] == 6      # legacy 5, child +1


def test_cap_drops_oldest_and_notifies_sender(two_sessions):
    for i in range(inbox.MAX_PENDING):
        assert inbox.enqueue(
            "t1", message=f"msg {i}", sender_session_id="p1",
            sender_msg_id="a1", sender_agent_id="main", agent_id="main",
            chain_messages=0, target_head_id="b1",
        ) == "queued"
    assert inbox.pending_count("t1") == inbox.MAX_PENDING

    assert inbox.enqueue(
        "t1", message="one too many", sender_session_id="p1",
        sender_msg_id="a1", sender_agent_id="main", agent_id="main",
        chain_messages=0, target_head_id="b1",
    ) == "queued"
    assert inbox.pending_count("t1") == inbox.MAX_PENDING
    path = inbox._inbox_path("t1")
    entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    messages = [e["message"] for e in entries]
    assert "msg 0" not in messages           # oldest dropped
    assert "one too many" in messages
    # It has no Job, and its sender gets the same notice as for one that has.
    from openprogram.runtime.jobs import notices
    ((job,), _settled) = notices._pending_jobs("p1", notices._load(notices._path("p1"))[0])
    (item,) = notices.notice_items([job])
    assert item["kind"] == "returned" and "inbox is full" in item["message"] and "已达到上限" in item["message_zh"]
    assert "\nThe message:\nmsg 0\n" in notices.notice_text([job])


def test_a_stopped_conversation_gives_its_waiting_messages_back(two_sessions, busy_target, monkeypatch):
    """Their senders learn it; what the conversation sent to itself ends with it, and nobody is told."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.jobs import notices
    from openprogram.runtime.jobs.store import list_jobs
    _capture_async(monkeypatch)
    _send_message_impl("audit the config", to="t1:b1")
    inbox.enqueue("t1", message="to itself", sender_session_id="t1", sender_msg_id="b1", sender_agent_id="main",
                  agent_id="main", chain_messages=0, target_head_id="b1")
    assert inbox.clear("t1", detail="wrong plan") == 2 and inbox.pending_count("t1") == 0
    (job,) = _returned(two_sessions)
    assert job.reason_code == "delivery.stopped" and "Details: wrong plan" in notices.notice_text([job])
    assert not notices._path("t1").exists()
    # The attempt that is shown in the target conversation says it in both languages.
    (attempt,) = AttemptStore(default_store()).list_for_execution(job.id)
    assert (attempt.failure_text, attempt.failure_text_zh) == (
        'The message to "target" was not delivered: the conversation it was sent to was stopped.',
        "发给“target”的消息没有送达：目标对话已被停止。")
    # A deleted conversation takes its Jobs with it; the sender's copy still says it.
    two_sessions.delete_session("t1")
    assert list_jobs("t1") == []
    ((told,), _settled) = notices._pending_jobs("p1", notices._load(notices._path("p1"))[0])
    assert told.id == job.id and told.reason_code == "delivery.stopped"


def test_duplicate_within_window_rejected(two_sessions, busy_target, monkeypatch):
    _capture_async(monkeypatch)
    out1 = _send_message_impl("same words", to="t1:b1")
    out2 = _send_message_impl("same words", to="t1:b1")
    assert "[queued]" in out1
    assert "duplicate message ignored" in out2
    assert inbox.pending_count("t1") == 1


def test_duplicate_outside_window_accepted(two_sessions):
    assert inbox.enqueue(
        "t1", message="same words", sender_session_id="p1",
        sender_msg_id="a1", sender_agent_id="main", agent_id="main",
        chain_messages=0, target_head_id="b1",
    ) == "queued"
    # Age the queued copy past the dedup window.
    path = inbox._inbox_path("t1")
    blob = json.loads(path.read_text(encoding="utf-8"))
    blob["entries"][0]["enqueued_at"] -= inbox.DEDUP_WINDOW_SECS + 1
    path.write_text(json.dumps(blob), encoding="utf-8")
    assert inbox.enqueue(
        "t1", message="same words", sender_session_id="p1",
        sender_msg_id="a1", sender_agent_id="main", agent_id="main",
        chain_messages=0, target_head_id="b1",
    ) == "queued"
    assert inbox.pending_count("t1") == 2


def test_sweep_delivers_once_the_target_goes_quiet(two_sessions, busy_target, monkeypatch):
    """A turn that ends without draining (cancelled, crashed) does not
    strand the message: the worker sweep delivers it once the target
    is free."""
    calls = _capture_async(monkeypatch)
    _send_message_impl("later", to="t1:b1")
    inbox.sweep()
    assert calls == [] and inbox.pending_count("t1") == 1
    busy_target.clear()
    inbox.sweep()
    assert len(calls) == 1 and inbox.pending_count("t1") == 0


def test_a_message_another_process_queued_is_looked_for_after_the_turn(two_sessions, busy_target, monkeypatch):
    _capture_async(monkeypatch)
    _send_message_impl("hello t1", to="t1:b1")
    monkeypatch.setattr(inbox, "_due", set())  # this process has not heard of it
    assert inbox.drain("t1") == 0 and inbox.has_due()


def test_same_session_send_waits_for_a_busy_branch(two_sessions, monkeypatch):
    """Inside the sender's own session only the addressed branch counts:
    a sub-agent still extending it holds the message; once it ends the
    message continues that branch's new tip, not the session head."""
    from openprogram.runtime.jobs.store import save_job
    from openprogram.runtime.jobs.types import Job, JobStatus
    s = two_sessions
    s.append_message("p1", {"id": "x1", "role": "user", "content": "side",
                            "timestamp": 0, "predecessor": "u1"})
    s.append_message("p1", {"id": "x2", "role": "assistant", "content": "side reply",
                            "timestamp": 0, "predecessor": "x1"})
    s.set_head("p1", "a1")
    worker = Job(id="w1", parent_session_id="p1", prompt="work", agent_id="main",
                 status=JobStatus.RUNNING, target_branch_head_id="x2")
    save_job("p1", worker)
    calls = _capture_async(monkeypatch)
    out = _send_message_impl("ping", to="p1:x2")
    assert out.startswith("[queued]")
    assert inbox.drain("p1") == 0
    s.append_message("p1", {"id": "x3", "role": "user", "content": "more",
                            "timestamp": 0, "predecessor": "x2"})
    s.append_message("p1", {"id": "x4", "role": "assistant", "content": "done",
                            "timestamp": 0, "predecessor": "x3"})
    s.set_head("p1", "a1")
    worker.status, worker.head_id = JobStatus.COMPLETED, "x4"
    save_job("p1", worker)
    assert inbox.drain("p1") == 1
    assert calls[0]["branch_from"] == "x4"


def test_notify_when_idle_answers_at_once_for_an_idle_target(two_sessions):
    out = _send_message_impl("", to="t1:b1", notify_when_idle=True)
    assert out.startswith("[idle] t1:b1") and "sup" in out


def test_an_idle_watch_drops_the_notice_of_the_reply_it_hands_back(two_sessions, monkeypatch):
    from openprogram.runtime.jobs import notices
    read = []
    monkeypatch.setattr(notices, "consume_reply", lambda *a: read.append(a))
    _send_message_impl("", to="t1:b1", notify_when_idle=True)
    assert read and read[0][1:] == ("t1", "b1")


def test_notify_when_idle_sends_one_notice_when_the_target_goes_quiet(
        two_sessions, busy_target, monkeypatch):
    from types import SimpleNamespace
    from openprogram.runtime.jobs import notices
    monkeypatch.setattr(notices, "_due", set())
    monkeypatch.setattr(notices, "_seeded", True)
    calls = _capture_async(monkeypatch)
    sent: list = []
    runner = SimpleNamespace(_dispatch_followup=lambda *jobs, **_options: sent.append(jobs))
    monkeypatch.setattr("openprogram.runtime.jobs.get_runner", lambda: runner)

    out = _send_message_impl("", to="t1:b1", notify_when_idle=True)
    assert out.startswith("[watching]")
    assert calls == []  # nothing was delivered to the target
    notices.sweep()
    assert sent == []
    busy_target.clear()
    notices.sweep()
    notices.sweep()
    (jobs,) = sent
    (job,) = jobs
    assert job.source == "idle_watch" and job.caller_session_id == "p1"
    text = notices.notice_text(list(jobs))
    assert "t1:b1" in text and "is idle now" in text and "sup" in text



def test_a_message_from_another_conversation_is_marked_and_still_returns(two_sessions, monkeypatch):
    """The receipt says the message is another agent's input, not the
    receiver's user, and its reply still comes back to the sender."""
    calls = _capture_async(monkeypatch)
    out = _send_message_impl("hello t1", to="t1:b1")
    assert "comes back to you automatically" in out
    kw = calls[-1]
    assert kw["caller_session_id"] == "p1"
    assert "not from your user" in kw["prompt"]
    assert "returned to the sender automatically" in kw["prompt"]


def test_a_queued_message_from_another_conversation_is_marked(two_sessions, busy_target, monkeypatch):
    calls = _capture_async(monkeypatch)
    _send_message_impl("hello t1", to="t1:b1")
    busy_target.clear()
    inbox.drain("t1")
    assert "not from your user" in calls[0]["prompt"]


def test_a_queued_cross_session_message_continues_the_branch_it_was_sent_to(
    two_sessions, busy_target, monkeypatch,
):
    """The target may select another branch while the message waits; the
    message still continues the branch it addressed, from that branch's tip."""
    s = two_sessions
    calls = _capture_async(monkeypatch)
    _send_message_impl("hello t1", to="t1:b1")
    s.append_message("t1", {"id": "b9", "role": "assistant", "content": "another version",
                            "timestamp": 0, "predecessor": "u2"})
    s.set_head("t1", "b9")
    busy_target.clear()
    assert inbox.drain("t1") == 1
    assert calls[0]["branch_from"] == "b1"


# ---- addressing, limits that outlive a restart, loops ------------------------

def test_an_agent_name_reaches_its_one_conversation(two_sessions, monkeypatch):
    from openprogram.runtime.agent_registry import manager
    two_sessions.create_session("butler1", "butler", title="Morning watch")
    two_sessions.append_message("butler1", {"id": "u9", "role": "user", "content": "watch",
                                            "timestamp": 0, "predecessor": None})
    monkeypatch.setattr(manager, "list_all", lambda: [manager.AgentSpec(id="butler", name="Butler")])
    calls = _capture_async(monkeypatch)
    out = _send_message_impl("check the build", to="BUTLER")
    assert out.startswith("[delivered]"), out
    assert calls[-1]["session_id"] == "butler1"


def test_the_hourly_send_window_survives_a_worker_restart(two_sessions, monkeypatch):
    from openprogram.runtime.jobs import chain_budgets as depth
    monkeypatch.setattr(depth, "max_sends_per_hour", lambda *, agent_id=None: 1)
    _capture_async(monkeypatch)
    assert _send_message_impl("one", to="t1:b1").startswith("[delivered]")
    # A new Worker: nothing in memory, the window is read from the session.
    depth._sends.clear()
    from openprogram.runtime.permissions.refusal import Refused
    with pytest.raises(Refused, match="sends this hour"):
        _send_message_impl("two", to="t1:b1")


def test_a_message_back_to_a_conversation_waiting_on_this_chain_is_refused(two_sessions, monkeypatch):
    from openprogram.runtime.jobs import chain_budgets as depth
    calls = _capture_async(monkeypatch)
    token = depth.set_chain_ancestors(("t1",))
    try:
        out = _send_message_impl("and you?", to="t1:b1")
    finally:
        depth._chain_ancestors.reset(token)
    assert out.startswith("[send_message refused]") and "already waiting" in out
    assert calls == []


def test_a_cross_conversation_send_carries_who_waits_above_it(two_sessions, monkeypatch):
    calls = _capture_async(monkeypatch)
    _send_message_impl("relay this", to="t1:b1")
    assert "p1" in calls[-1]["chain_ancestors"]


# ---- a message to one's own running helper is a steer ------------------------

def test_a_message_to_ones_running_helper_steers_it(two_sessions, busy_target, monkeypatch):
    from types import SimpleNamespace
    from openprogram.runtime.conversation.peer_agents import steer
    monkeypatch.setattr(steer, "spawned_running_job", lambda run_session, tip, sid: SimpleNamespace(id="j_help"))
    submitted = []
    monkeypatch.setattr(steer, "submit", lambda execution_id, text, **kw: submitted.append(
        (execution_id, text, kw["sender_session_id"])) or "send_cmd1")
    calls = _capture_async(monkeypatch)
    out = _send_message_impl("also check the tests", to="t1:b1")
    assert out.startswith("[steering] execution_id=j_help"), out
    assert submitted[0][0] == "j_help" and "also check the tests" in submitted[0][1]
    assert calls == []
    # The fallback entry waits for the turn's end; a steer the turn took is
    # dropped there, not delivered twice.
    (entry,) = inbox._load(inbox._inbox_path("t1"))
    assert entry["steer"] == {"command_id": "send_cmd1", "execution_id": "j_help"}
    monkeypatch.setattr(steer, "taken", lambda command_id: command_id == "send_cmd1")
    busy_target.clear()
    inbox.drain("t1")
    assert inbox.pending_count("t1") == 0 and calls == []


def test_a_steer_that_cannot_be_taken_queues_as_before(two_sessions, busy_target, monkeypatch):
    from types import SimpleNamespace
    from openprogram.runtime.conversation.peer_agents import steer
    monkeypatch.setattr(steer, "spawned_running_job", lambda *a: SimpleNamespace(id="j_help"))
    monkeypatch.setattr(steer, "submit", lambda *a, **k: None)
    _capture_async(monkeypatch)
    assert _send_message_impl("later", to="t1:b1").startswith("[queued]")


def test_only_the_spawner_finds_its_helper(monkeypatch):
    from openprogram.runtime.conversation.peer_agents import steer
    from openprogram.runtime.jobs.runner import _current_job_id
    from openprogram.runtime.jobs.types import Job, JobStatus
    helper = Job(id="j_help", parent_session_id="t1", prompt="x", agent_id="main", status=JobStatus.RUNNING,
                 creates_agent=True, wait=False, caller_session_id="p1", head_id="h1")
    monkeypatch.setattr("openprogram.runtime.jobs.store.list_jobs", lambda sid: [helper])
    assert steer.spawned_running_job("t1", "h1", "p1") is helper
    assert steer.spawned_running_job("t1", "h1", "other") is None
    assert steer.spawned_running_job("t1", "other-tip", "p1") is None
    token = _current_job_id.set("j_someone")
    try:
        assert steer.spawned_running_job("t1", "h1", "p1") is None
    finally:
        _current_job_id.reset(token)


def test_a_running_helper_addressed_by_its_reply_is_steered_not_run_twice(two_sessions, monkeypatch):
    """While a background helper runs, its name resolves to the reply it is
    writing (``<job>_user_reply``) and its Job has no head yet. A message
    from its spawner reaches it at its next tool step; it used to find the
    branch idle and start a second turn of the helper beside the first."""
    from openprogram.runtime.conversation.peer_agents import steer
    from openprogram.runtime.jobs.store import save_job
    from openprogram.runtime.jobs.types import Job, JobStatus
    s = two_sessions
    s.append_message("p1", {"id": "j_help_user", "role": "user", "content": "find it",
                            "timestamp": 0, "predecessor": "a1"})
    s.append_message("p1", {"id": "j_help_user_reply", "role": "assistant", "content": "",
                            "timestamp": 0, "predecessor": "j_help_user"})
    s.set_head("p1", "a1")
    helper = Job(id="j_help", parent_session_id="p1", prompt="find it", agent_id="explorer",
                 status=JobStatus.RUNNING, creates_agent=True, wait=False, caller_session_id="p1")
    save_job("p1", helper)
    assert inbox.branch_busy("p1", "j_help_user_reply")
    assert steer.spawned_running_job("p1", "j_help_user_reply", "p1").id == "j_help"

    submitted = []
    monkeypatch.setattr(steer, "submit", lambda execution_id, text, **kw: submitted.append(execution_id) or "cmd1")
    calls = _capture_async(monkeypatch)
    out = _send_message_impl("also give the line number", to="p1:j_help_user_reply")
    assert out.startswith("[steering] execution_id=j_help"), out
    assert submitted == ["j_help"] and calls == []
    helper.status, helper.head_id = JobStatus.COMPLETED, "j_help_user_reply"
    save_job("p1", helper)
    assert not inbox.branch_busy("p1", "j_help_user_reply")
