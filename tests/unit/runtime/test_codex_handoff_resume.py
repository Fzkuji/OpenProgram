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


def test_plan_thread_self_heals_hijacked_branch_when_real_external_thread_advanced_ahead():
    """Reproduces the exact Legion state: branch_52c2 stayed pinned to a split-off orphan thread
    (``01a2c0a1`` at turn 19), while the real Codex thread (``01a26d5f``) appended newer turns
    onto branch_52c2 and updated its shared record at turn 311. ``plan_thread`` must resume
    ``01a26d5f`` with zero missed history instead of misrouting to ``01a2c0a1`` with a huge
    ``<conversation_so_far>`` handoff dump."""
    history = [
        {"id": "imp_0700", "role": "user", "content": "what dataset"},
        {"id": "imp_0700_reply", "role": "assistant", "content": "LongBench"},
        {"id": "op_latex", "role": "user", "content": "我是让你吧latex文本发我"},
        {"id": "op_latex_reply", "role": "assistant", "content": "latex table"},
        {"id": "imp_orphan_0005", "role": "user", "content": "autodl status"},
        {"id": "imp_orphan_0005_reply", "role": "assistant", "content": "checked"},
        {"id": "imp_0704", "role": "user", "content": "optimize fig2"},
        {"id": "imp_0704_reply", "role": "assistant", "content": "done"},
        {"id": "imp_0848", "role": "user", "content": "what happened to triton"},
        {"id": "imp_0848_reply", "role": "assistant", "content": "checked triton"},
    ]
    records = {
        "branch_99c5": {
            "thread_id": "01a26d5f",
            "seen": "old_branch_reply",
            "own_turns": ["t-old"],
            "at": 100.0,
            "shared": False,
        },
        "branch_52c2": {
            "thread_id": "01a2c0a1",
            "seen": "imp_orphan_0005_reply",
            "own_turns": ["t-orphan"],
            "at": 200.0,
            "shared": False,
        },
        "shared:01a26d5f": {
            "thread_id": "01a26d5f",
            "seen": "imp_0848_reply",
            "at": 300.0,
            "synced_at": 300.0,
            "shared": True,
        },
    }
    plan = handoff.plan_thread(records, "branch_52c2", history, "继续完成呀")
    assert plan.action == "resume"
    assert plan.thread_id == "01a26d5f"
    assert plan.missed == []


def test_plan_thread_does_not_steal_thread_from_newer_sibling_branch():
    """Guard for ``_record_ahead``: if a sibling branch ran in ``t1`` *more recently* than a
    stale ``shared`` record synced, a new branch must NOT resume ``t1`` via the stale shared record."""
    history = [
        {"id": "m1", "role": "user", "content": "q1"},
        {"id": "m1_reply", "role": "assistant", "content": "a1"},
    ]
    records = {
        "main": {"thread_id": "t1", "seen": "m1_reply", "shared": True, "at": 100.0, "synced_at": 100.0},
        "branch_1": {"thread_id": "t1", "seen": "m2_reply", "own_turns": ["op1"], "shared": False, "at": 200.0},
    }
    plan = handoff.plan_thread(records, "branch_2", history, "diverge here")
    assert plan.action != "resume"


def test_plan_thread_recovers_unmigrated_external_rollover_record():
    """On a legacy store where an external sync advanced ``shared:<tid>`` onto a new branch
    more recently than an abandoned branch's owned record, ``plan_thread`` resumes ``<tid>``."""
    history = [
        {"id": "imp_0700", "role": "user", "content": "after rollover"},
        {"id": "imp_0700_reply", "role": "assistant", "content": "replied"},
    ]
    records = {
        "branch_old": {"thread_id": "01a26d5f", "seen": "old_turn", "own_turns": ["op1"], "shared": False, "at": 100.0},
        "shared:01a26d5f": {"thread_id": "01a26d5f", "seen": "imp_0700_reply", "shared": True, "at": 200.0, "synced_at": 200.0},
    }
    plan = handoff.plan_thread(records, "branch_new", history, "continue")
    assert plan.action == "resume"
    assert plan.thread_id == "01a26d5f"
    assert plan.missed == []


def test_write_record_enforces_single_owner_and_cleans_shared_shadow():
    """When a branch claims non-shared ownership of a thread, any earlier live non-shared branch
    record for the same thread is marked ``handed_over`` and its ``shared:<tid>`` shadow is removed."""
    class MemDB:
        def __init__(self, initial):
            self._row = {"harness_threads": initial}

        def get_session(self, _sid):
            return self._row

        def update_session(self, _sid, **fields):
            self._row.update(fields)

    db = MemDB({
        "codex-harness": {
            "branch_old": {"thread_id": "tid-1", "seen": "m1", "own_turns": ["t1"], "shared": False},
            "shared:tid-1": {"thread_id": "tid-1", "seen": "m2", "shared": True},
        },
    })
    handoff.write_record(db, "s1", "codex-harness", "branch_new", {
        "thread_id": "tid-1", "seen": "m3", "own_turns": ["t2"],
    })
    recs = db.get_session("s1")["harness_threads"]["codex-harness"]
    assert recs["branch_new"]["thread_id"] == "tid-1"
    assert recs["branch_new"]["seen"] == "m3"
    assert recs["branch_old"]["handed_over"] is True
    assert "shared:tid-1" not in recs


def test_sync_external_tip_active_branch_takeover_and_migration_across_all_harnesses():
    """``sync_external_tip`` must work identically across every harness provider:
    1. Take over ``active_branch`` when a real external thread advances it past a stray split thread.
    2. Migrate owned thread records across rewound/new branches without any Codex-only special case.
    """
    class MemStore:
        def __init__(self, initial):
            self._row = {"harness_threads": initial}

        def update_session_dict(self, _sid, field, fn):
            self._row[field] = fn(self._row.get(field) or {})

    providers = (
        "codex-harness",
        "claude-code-harness",
        "antigravity-harness",
        "cursor-harness",
        "deepseek-harness",
        "hermes-harness",
    )
    for provider in providers:
        # 1. Active-branch takeover from a stray split thread.
        store = MemStore({
            provider: {
                "branch_old": {"thread_id": "real-tid", "seen": "m0", "own_turns": ["t0"], "shared": False, "at": 10.0},
                "branch_active": {"thread_id": "stray-tid", "seen": "m1", "own_turns": ["s1"], "shared": False, "at": 20.0, "cwd": "/repo"},
                "shared:real-tid": {"thread_id": "real-tid", "seen": "m2", "shared": True, "at": 30.0},
            },
        })
        handoff.sync_external_tip(
            store, "s1", "real-tid", "m2", "m3", provider,
            branch_id="branch_active", branch_switched=False, known_branches={"branch_old", "branch_active"}, shown=True,
        )
        recs = store._row["harness_threads"][provider]
        assert recs["branch_active"]["thread_id"] == "real-tid"
        assert recs["branch_active"]["seen"] == "m3"
        assert recs["branch_active"]["shared"] is False
        assert "t0" in recs["branch_active"]["own_turns"]
        assert any(lt["id"] == "stray-tid" for lt in recs["branch_active"].get("left_threads") or [])
        assert recs["branch_old"]["handed_over"] is True
        assert "shared:real-tid" not in recs

        # 2. Cross-branch migration from "main" on branch_switched=True (works for EVERY harness).
        store2 = MemStore({
            provider: {
                "main": {"thread_id": "real-tid", "seen": "m1", "own_turns": ["t1"], "shared": False, "at": 10.0},
            },
        })
        handoff.sync_external_tip(
            store2, "s1", "real-tid", "m1", "m2_rewound", provider,
            branch_id="branch_rewound", branch_switched=True, known_branches={"branch_rewound"}, shown=True,
        )
        recs2 = store2._row["harness_threads"][provider]
        assert recs2["branch_rewound"]["thread_id"] == "real-tid"
        assert recs2["branch_rewound"]["seen"] == "m2_rewound"
        assert recs2["branch_rewound"]["shared"] is False
        assert recs2["main"]["handed_over"] is True


def test_resolve_turn_plan_aligns_cli_and_web_across_all_harness_providers():
    """Every harness provider using ``resolve_turn_plan`` must keep CLI (omitted ``branch_id``)
    and Web (explicit ``active_branch_id``) on the exact same thread record without forking."""
    class FakeDB:
        def __init__(self, active, refs, threads):
            self._row = {"active_branch_id": active, "branch_refs": refs, "harness_threads": threads}

        def get_session(self, _sid):
            return self._row

    history = [{"id": "u1", "role": "user", "content": "hi"}, {"id": "u1_reply", "role": "assistant", "content": "yo"}]
    providers = (
        "codex-harness",
        "claude-code-harness",
        "antigravity-harness",
        "cursor-harness",
        "deepseek-harness",
        "hermes-harness",
        "gemini-cli-harness",
        "opencode-harness",
    )
    for provider in providers:
        # Web wrote under branch_active -> CLI (branch_id=None) resolves to branch_active and resumes.
        db_web_first = FakeDB(
            "branch_active",
            {"branch_active": {"head_id": "u1_reply"}},
            {provider: {"branch_active": {"thread_id": "tid-1", "seen": "u1_reply", "own_turns": ["x"]}}},
        )
        key, _, plan = handoff.resolve_turn_plan(
            db_web_first, SimpleNamespace(session_id="s1", branch_id=None, user_text="next"), provider, history,
        )
        assert key == "branch_active"
        assert plan.action == "resume" and plan.thread_id == "tid-1" and plan.missed == []

        # CLI wrote under "main" on a single-branch session -> Web (branch_id=branch_active) reuses "main".
        db_cli_first = FakeDB(
            "branch_active",
            {"branch_active": {"head_id": "u1_reply"}},
            {provider: {"main": {"thread_id": "tid-1", "seen": "u1_reply", "own_turns": ["x"]}}},
        )
        key2, _, plan2 = handoff.resolve_turn_plan(
            db_cli_first, SimpleNamespace(session_id="s1", branch_id="branch_active", user_text="next"), provider, history,
        )
        assert key2 == "main"
        assert plan2.action == "resume" and plan2.thread_id == "tid-1" and plan2.missed == []
