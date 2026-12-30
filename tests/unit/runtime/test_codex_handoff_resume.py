"""Unit tests for harness thread planning, retry recovery, and branch key resolution."""
from __future__ import annotations

from types import SimpleNamespace

from openprogram.runtime.harnesses import handoff


def test_held_record_continued_on_another_engine_resumes_original_thread():
    """Reproduces the forensic local_ce0d0483 scenario:
    a Codex turn failed after accepting the user message (leaving held_text + prior),
    the user retried the same prompt on OpenProgram/Grok on a sibling branch,
    and later switched back to Codex. plan_thread must resume the original Codex thread
    with only the turns after the retried user message as missed handoff.
    """
    prompt = "https://www.google.com/about/careers/applications/jobs/results/85623069250331334-research-scientist-autonomous-agents-deepmind 投一下吧"
    prior_history = [
        {"id": "imp_0032", "role": "user", "content": "old ask"},
        {"id": "imp_0032_reply", "role": "assistant", "content": "old answer"},
    ]
    held = handoff.held_record(prior_history, "ae09adef", prompt)
    records = {
        "main": {"thread_id": "01a25aad", "seen": "imp_0032_reply", "shared": True},
        "branch_1fa4": {"thread_id": "01a25aad", "own_turns": ["01a28d18"], **held},
    }
    sibling_history = [
        *prior_history,
        {"id": "089fd2ed", "role": "user", "content": prompt},
        {"id": "089fd2ed_reply", "role": "assistant", "content": "grok answer 1"},
        {"id": "131ee9ac", "role": "user", "content": "next question"},
        {"id": "131ee9ac_reply", "role": "assistant", "content": "grok answer 2"},
    ]

    # Sibling branch switching back to Codex resumes 01a25aad instead of starting a new orphan thread.
    plan = handoff.plan_thread(records, "branch_a4b9", sibling_history, "continue on codex")
    assert plan.action == "resume"
    assert plan.thread_id == "01a25aad"
    assert [m["id"] for m in plan.missed] == ["089fd2ed_reply", "131ee9ac", "131ee9ac_reply"]
    assert handoff.resumed_position(sibling_history, plan) == "089fd2ed"

    # Same branch (branch_1fa4) switching back to Codex after the same continuation also resumes.
    same_plan = handoff.plan_thread(records, "branch_1fa4", sibling_history, "continue on codex")
    assert same_plan.action == "resume"
    assert same_plan.thread_id == "01a25aad"
    assert [m["id"] for m in same_plan.missed] == ["089fd2ed_reply", "131ee9ac", "131ee9ac_reply"]


def test_edited_failed_message_still_starts_new_thread_and_helper_cannot_steal():
    prior_history = [{"id": "m1", "role": "user", "content": "hi"}, {"id": "m1_reply", "role": "assistant", "content": "yo"}]
    held = handoff.held_record(prior_history, "m2_failed", "original question")
    records = {
        "branch_a": {"thread_id": "tid-1", "own_turns": ["t1"], **held},
    }

    # Editing the failed message on branch_a must NOT resume the thread holding the original text.
    edited = handoff.plan_thread(records, "branch_a", prior_history, "completely edited question")
    assert edited.action == "start"
    assert [m["id"] for m in edited.missed] == ["m1", "m1_reply"]

    # Continuing on another engine with a DIFFERENT prompt must NOT attach to the held thread.
    diverged_history = [
        *prior_history,
        {"id": "m2_alt", "role": "user", "content": "completely edited question"},
        {"id": "m2_alt_reply", "role": "assistant", "content": "alt answer"},
    ]
    diverged = handoff.plan_thread(records, "branch_b", diverged_history, "follow up")
    assert diverged.action == "start"

    # A helper branch (agent:...) must NEVER resume the caller's held thread.
    same_history = [
        *prior_history,
        {"id": "m2_retry", "role": "user", "content": "original question"},
        {"id": "m2_retry_reply", "role": "assistant", "content": "answer"},
    ]
    helper_plan = handoff.plan_thread(records, "agent:child", same_history, "follow up")
    assert helper_plan.action != "resume"


def test_pre_turn_retry_record_preserves_missed_turns_when_retried_on_sibling_branch():
    """When thread/resume failed before turn/start (e.g. active writer lock), ``seen`` stays at
    what Codex actually saw while ``prior``/``held_text`` mark the failed turn. Retrying on a
    sibling branch must resume and still hand over any intermediate OpenProgram turns."""
    history = [
        {"id": "m1", "role": "user", "content": "c1"},
        {"id": "m1_reply", "role": "assistant", "content": "r1"},
        {"id": "op1", "role": "user", "content": "asked openprogram"},
        {"id": "op1_reply", "role": "assistant", "content": "answered by openprogram"},
    ]
    retry = handoff.retry_record(history, "back to codex")
    records = {
        "branch_a": {"thread_id": "tid-1", "seen": "m1_reply", "own_turns": ["t1"], **retry},
    }

    # Direct retry on sibling branch preserves op1/op1_reply as missed handoff.
    plan = handoff.plan_thread(records, "branch_b", history, "back to codex")
    assert plan.action == "resume"
    assert plan.thread_id == "tid-1"
    assert [m["id"] for m in plan.missed] == ["op1", "op1_reply"]

    # If the user instead ran "back to codex" on Grok first, switching back to Codex hands over
    # BOTH op1/op1_reply AND the Grok turn because Codex never took "back to codex".
    continued = [
        *history,
        {"id": "g1", "role": "user", "content": "back to codex"},
        {"id": "g1_reply", "role": "assistant", "content": "grok replied"},
    ]
    plan2 = handoff.plan_thread(records, "branch_b", continued, "now codex")
    assert plan2.action == "resume"
    assert plan2.thread_id == "tid-1"
    assert [m["id"] for m in plan2.missed] == ["op1", "op1_reply", "g1", "g1_reply"]


def test_resolve_thread_key_matches_active_branch_without_breaking_legacy_main():
    class FakeDB:
        def __init__(self, active, refs=None):
            self._session = {"active_branch_id": active, "branch_refs": refs or {}}

        def get_session(self, _sid):
            return self._session

    req_none = SimpleNamespace(session_id="s1", branch_id=None)
    req_active = SimpleNamespace(session_id="s1", branch_id="branch_active")
    req_other = SimpleNamespace(session_id="s1", branch_id="b2")

    # Explicit non-active branch_id always keeps its own key (so intentional forks still fork).
    assert handoff.resolve_thread_key(
        FakeDB("branch_active"), req_other, [], {"main": {"thread_id": "t1"}},
    ) == "b2"
    # Omitted branch_id resolves to active_branch_id when active_branch_id already owns a record.
    assert handoff.resolve_thread_key(
        FakeDB("branch_active"), req_none, [],
        {"main": {"thread_id": "t1", "shared": True}, "branch_active": {"thread_id": "t1", "own_turns": ["x"]}},
    ) == "branch_active"
    # Fresh session with omitted branch_id and no active_branch_id record keeps "main".
    assert handoff.resolve_thread_key(
        FakeDB("branch_active"), req_none, [],
        {"main": {"thread_id": "t1", "shared": True}},
    ) == "main"
    # Explicit active_branch_id on a single-branch session whose earlier CLI turn wrote under "main"
    # reuses "main" instead of forking the sole branch.
    assert handoff.resolve_thread_key(
        FakeDB("branch_active", refs={"branch_active": {"head_id": "m1"}}),
        req_active, [],
        {"main": {"thread_id": "t1", "own_turns": ["x"]}},
    ) == "main"
    # When "main" is itself a distinct recorded branch in branch_refs, b2 does NOT alias to "main".
    assert handoff.resolve_thread_key(
        FakeDB("b2", refs={"main": {"head_id": "m1"}, "b2": {"head_id": "m1"}}),
        req_other, [],
        {"main": {"thread_id": "t1", "own_turns": ["x"]}},
    ) == "b2"
    # Helper turns stay isolated under agent:<root>.
    helper_req = SimpleNamespace(session_id="s1", branch_id=None, advance_head=False, source="agent_spawn", user_msg_id="h1")
    assert handoff.resolve_thread_key(FakeDB("branch_active"), helper_req, [], {}) == "agent:h1"


def test_helper_thread_key_ignores_assistant_replies_with_agent_spawn_source():
    """Real OpenProgram turns stamp ``source='agent_spawn'`` on both the helper's user root
    and its assistant reply. Turn 2 on that helper must keep ``agent:<helper_user_id>``
    instead of drifting to ``agent:<helper_user_id>_reply`` and starting a new thread."""
    history = [
        {"id": "h1", "role": "user", "content": "check repo", "source": "agent_spawn", "spawn_branch_root": True},
        {"id": "h1_reply", "role": "assistant", "content": "checked", "source": "agent_spawn"},
    ]
    followup = SimpleNamespace(
        session_id="s1", branch_id=None, advance_head=False,
        source="agent", message_origin="agent_delivery", user_msg_id="h2",
    )
    assert handoff.thread_key(followup, history) == "agent:h1"

    # A stray non-user node carrying agent_spawn metadata must not hijack a normal branch.
    branch_req = SimpleNamespace(session_id="s1", branch_id="branch_main", source="web", user_msg_id="u2")
    main_history = [
        {"id": "u1", "role": "user", "content": "hi", "source": "web"},
        {"id": "u1_reply", "role": "assistant", "content": "hello", "source": "agent_spawn"},
    ]
    assert handoff.thread_key(branch_req, main_history) == "branch_main"
