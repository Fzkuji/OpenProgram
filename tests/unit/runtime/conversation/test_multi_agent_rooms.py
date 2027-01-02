"""Unit tests for Multi-Agent Collaboration Rooms, Shared Message Board, and Work Board wiring (WP-2A)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.runtime import interface_link
from openprogram.runtime.conversation.peer_agents import (
    bus,
    remote_port,
    rooms,
    team_coordinator,
)
from openprogram.state.relational import open_relational_store
from openprogram.state.store.project import work_board as wb_mod


@pytest.fixture
def isolated_rooms_env(tmp_path, monkeypatch):
    """Isolated session store, state directory, work boards, interface link, and job runner."""
    from openprogram.runtime.jobs import notices, runner as runner_mod
    from openprogram.runtime.permissions import authority as auth_mod
    from openprogram.state.store.session.session_store import SessionStore

    runner_mod.shutdown_runner()
    wb_mod.close_work_boards()
    team_coordinator.reset_team_coordinators()
    rooms.reset_rooms_cache()

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state_dir)
    auth_mod._reset_owner_cache_for_tests()

    store = SessionStore(tmp_path / "sessions-git")
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    monkeypatch.setattr(notices, "_seeded", True)

    remote_port.unregister()
    remote_port.unregister_room_resolver()
    rooms.ensure_resolver_registered()

    frames: list[dict[str, Any]] = []
    fake_link = SimpleNamespace(broadcast=lambda frame: frames.append(frame))
    prev_link = interface_link.current()
    interface_link.register(fake_link)

    runner = runner_mod.get_runner()
    calls: list[dict[str, Any]] = []

    def fake_async(**kw: Any) -> str:
        calls.append(kw)
        return str(kw.get("job_id") or "job_fake")

    monkeypatch.setattr(
        "openprogram.runtime.conversation.peer_agents.sub_agent_run.run_agent_turn_async",
        fake_async,
    )
    store.async_calls = calls  # type: ignore[attr-defined]
    store.ws_frames = frames  # type: ignore[attr-defined]
    store.state_dir = state_dir  # type: ignore[attr-defined]

    yield store

    interface_link.unregister(fake_link)
    if prev_link is not None:
        interface_link.register(prev_link)
    remote_port.unregister()
    remote_port.unregister_room_resolver()
    rooms.reset_rooms_cache()
    team_coordinator.reset_team_coordinators()
    wb_mod.close_work_boards()
    runner_mod.shutdown_runner()
    for thread in (runner._dispatcher_thread, runner._reconciler_thread, runner._budget_thread):
        thread.join()


# ---------------------------------------------------------------------------
# 1. SchemaMigration v3 non-destructive upgrade & TeamCoordinator round-trip
# ---------------------------------------------------------------------------


def test_work_board_v3_migration_preserves_v2_data_and_indexes(tmp_path):
    db_file = tmp_path / "legacy_work_board.sqlite"
    legacy_store = open_relational_store("work_board", db_file)
    legacy_store.execute("PRAGMA foreign_keys=ON")
    legacy_store.apply_migrations("work_board", wb_mod._WORK_BOARD_MIGRATIONS[:2])
    legacy_store.execute(
        "INSERT INTO team_members (team_id, member_id, role, skills_json, max_concurrent, updated_at) "
        "VALUES ('team_alpha', 'coder', 'coder', '[\"python\"]', 2, 100.0)"
    )
    legacy_store.execute(
        "INSERT INTO team_messages (team_id, sender_id, recipient_id, body, kind, item_id, created_at) "
        "VALUES ('team_alpha', 'orchestrator', NULL, 'hello v2', 'note', NULL, 101.0)"
    )
    legacy_store.close()

    with wb_mod.ProjectWorkBoard(db_file) as board:
        members = board.list_team_members("team_alpha")
        assert len(members) == 1
        m = members[0]
        assert m["member_id"] == "coder"
        assert m["role"] == "coder"
        assert m["skills"] == ("python",)
        assert m["max_concurrent"] == 2
        assert m["session_id"] == ""
        assert m["branch_id"] == ""
        assert m["machine_id"] == ""
        assert m["harness"] == ""
        assert m["model"] == ""
        assert m["workdir"] == ""
        assert m["last_read_seq"] == 0
        assert m["status"] == "active"

        indexes = {
            str(r[0])
            for r in board._store.fetchall(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert "idx_team_members_session" in indexes
        assert "idx_team_members_team_role" in indexes
        assert "idx_collaboration_rooms_status" in indexes

        coord = team_coordinator.TeamCoordinator("team_alpha", board)
        coord.register_member(
            team_coordinator.TeamMember(
                member_id="reviewer",
                role="reviewer",
                skills=("rust",),
                session_id="local_rev",
                branch_id="b_1",
                harness="claude-code",
                model="claude-opus-4-6",
                workdir="/tmp/repo",
                last_read_seq=3,
                status="active",
            )
        )
        board.update_member_read_seq("team_alpha", "reviewer", 2)  # monotonic max stays 3
        assert board.get_team_member("team_alpha", "reviewer")["last_read_seq"] == 3
        assert board.update_member_read_seq("team_alpha", "reviewer", 7) == 7

        status = coord.team_status()
        assert status["members"]["reviewer"]["session_id"] == "local_rev"
        assert status["members"]["reviewer"]["harness"] == "claude-code"
        assert status["members"]["reviewer"]["last_read_seq"] == 7


# ---------------------------------------------------------------------------
# 2. Room create / spawn / attach / remove / close + MODE_RANK & fast check
# ---------------------------------------------------------------------------


def test_room_lifecycle_spawn_attach_remove_close_and_permission_bounds(isolated_rooms_env, tmp_path):
    db = isolated_rooms_env
    workdir = tmp_path / "workspace"
    workdir.mkdir()

    # Fast check creates no projects/ folder when empty
    assert bus.session_in_any_room("s_orch") is False
    assert rooms.list_rooms() == []
    assert not (db.state_dir / "projects").exists()

    db.create_session("s_orch", "planner", title="Lead Orchestrator", source="web", work_dir=str(workdir))
    db.append_message("s_orch", {"id": "u_o", "role": "user", "content": "coordinate", "timestamp": 1, "predecessor": None})

    db.create_session("s_claude", "main", title="Claude Reviewer", source="claude-code", harness="claude-code")
    db.append_message("s_claude", {"id": "u_c", "role": "user", "content": "ready", "timestamp": 2, "predecessor": None})

    orch_caller = bus.resolve_caller(from_session="s_orch")
    created = rooms.room_manage(
        caller=orch_caller,
        action="create",
        name="Auth Rewrite",
        goal="Ship token verification & tests",
    )
    rid = created["room_id"]
    assert created["name"] == "Auth Rewrite"
    assert created["lead_session_id"] == "s_orch"
    assert created["member_count"] == 1
    assert created["members"][0]["role"] == "orchestrator"
    assert created["members"][0]["session_id"] == "s_orch"
    assert bus.session_in_any_room("s_orch") is True

    # Spawn a Codex @coder with an onboarding brief -> creates session, posts brief, wakes @coder
    spawn_res = rooms.room_manage(
        caller=orch_caller,
        action="spawn",
        room=rid,
        role="@Coder",
        harness="codex",
        model="gpt-5.4",
        working_dir=str(workdir),
        brief="Implement JWT signature check in auth.py",
    )
    coder = spawn_res["member"]
    coder_sid = coder["session_id"]
    assert coder["role"] == "coder"
    assert coder["harness"] == "codex"
    assert coder["last_read_seq"] == 1
    assert coder["unread_count"] == 0
    assert bus.session_in_any_room(coder_sid) is True
    assert db.async_calls[-1]["session_id"] == coder_sid
    assert "Implement JWT signature check" in db.async_calls[-1]["prompt"]

    # Duplicate active role is rejected
    with pytest.raises(ValueError, match="already active"):
        rooms.room_manage(caller=orch_caller, action="spawn", room=rid, role="coder")

    # MODE_RANK non-escalation & paired/plan refusal
    db.create_session("s_ask", "main", title="Ask Lead", source="web")
    ask_meta = db.get_session("s_ask") or {}
    db.update_branch_config("s_ask", ask_meta.get("active_branch_id"), {"permission_mode": "ask"})
    ask_caller = bus.resolve_caller(from_session="s_ask")
    with pytest.raises(ValueError, match="cannot escalate permission_mode"):
        rooms.room_manage(
            caller=ask_caller,
            action="spawn",
            room=rid,
            role="unsafe",
            permission_mode="bypass",
        )

    unbound_paired = bus.resolve_caller(external_agent="cursor", local=True)
    with pytest.raises(PermissionError, match="owner-authorized"):
        rooms.room_manage(caller=unbound_paired, action="create", name="Unauthorized")

    # Attach existing local Claude Code session and remote paired-machine session
    att_local = rooms.room_manage(
        caller=orch_caller,
        action="attach",
        room="Auth Rewrite",  # case-insensitive name lookup
        role="reviewer",
        session_id="s_claude",
    )
    assert att_local["member"]["role"] == "reviewer"
    assert att_local["member"]["harness"] == "claude-code"
    assert bus.session_in_any_room("s_claude") is True

    att_remote = rooms.room_manage(
        caller=orch_caller,
        action="attach",
        room=rid,
        role="gpu-worker",
        session_id="legion:local_9999888877",
        harness="antigravity",
    )
    assert att_remote["member"]["machine_id"] == "legion"
    assert att_remote["member"]["session_id"] == "local_9999888877"

    full = rooms.get_room(rid)
    assert full is not None
    assert full["member_count"] == 4
    assert {m["role"] for m in full["members"]} == {"orchestrator", "coder", "reviewer", "gpu-worker"}

    # Remove @reviewer -> leaves active roster and clears session_in_any_room
    rem = rooms.room_manage(
        caller=orch_caller,
        action="remove",
        room=rid,
        role="reviewer",
        stop_session=True,
    )
    assert rem["role"] == "reviewer"
    assert bus.session_in_any_room("s_claude") is False
    assert rooms.get_room(rid)["member_count"] == 3

    # Close room -> clears active room membership for remaining members
    closed = rooms.room_manage(caller=orch_caller, action="close", room=rid)
    assert closed["status"] == "closed"
    assert bus.session_in_any_room("s_orch") is False
    assert bus.session_in_any_room(coder_sid) is False
    assert rooms.list_rooms() == []
    assert len(rooms.list_rooms(include_closed=True)) == 1


# ---------------------------------------------------------------------------
# 3. @role, <room>:@<role>, and @all resolution through bus.bus_send
# ---------------------------------------------------------------------------


def test_bus_send_resolves_room_roles_all_remote_and_disambiguates(isolated_rooms_env):
    db = isolated_rooms_env
    for sid, title, harness in (
        ("s_orch", "Orchestrator", "openprogram"),
        ("s_coder1", "Coder One", "codex"),
        ("s_coder2", "Coder Two", "codex"),
        ("s_rev", "Reviewer", "claude-code"),
    ):
        db.create_session(
            sid,
            "main",
            title=title,
            source="web" if harness == "openprogram" else harness,
            **({"harness": harness} if harness != "openprogram" else {}),
        )
        db.append_message(sid, {"id": f"u_{sid}", "role": "user", "content": "hi", "timestamp": 1, "predecessor": None})

    remote_deliveries: list[tuple[str, str, str]] = []

    class FakeRemotePort:
        def list_sessions(self, **_kw: Any):
            return []

        def read_session(self, machine_id: str, session_id: str, **_kw: Any) -> str:
            return ""

        def deliver(self, machine_id: str, target: str, *, message: str = "", **_kw: Any) -> str:
            remote_deliveries.append((machine_id, target, message))
            return f"[delivered] execution_id=rem_exec_1 target={machine_id}:{target}"

    remote_port.register(FakeRemotePort())

    orch_caller = bus.resolve_caller(from_session="s_orch")
    r1 = rooms.room_manage(caller=orch_caller, action="create", room_id="room_api", name="API Room")
    rid1 = r1["room_id"]
    rooms.room_manage(caller=orch_caller, action="attach", room=rid1, role="coder", session_id="s_coder1")
    rooms.room_manage(caller=orch_caller, action="attach", room=rid1, role="reviewer", session_id="s_rev")
    rooms.room_manage(caller=orch_caller, action="attach", room=rid1, role="winbox", session_id="legion:local_1234567890")

    # Direct @role send from room member resolves unambiguously
    out_coder = bus.bus_send("please check routes.py", to="@coder", from_session="s_orch")
    assert out_coder.startswith("[delivered]")
    assert db.async_calls[-1]["session_id"] == "s_coder1"

    # Remote role send delegates transparently via RemoteBusPort
    out_rem = bus.bus_send("run windows check", to="@winbox", from_session="s_orch")
    assert "target=legion:local_1234567890" in out_rem
    assert remote_deliveries[-1][:2] == ("legion", "local_1234567890")

    # @all fans out to coder, reviewer, and winbox while skipping caller s_orch
    before_local = len(db.async_calls)
    before_remote = len(remote_deliveries)
    out_all = bus.bus_send("freeze branch for test run", to="@all", from_session="s_orch")
    assert "[delivered]" in out_all
    woken_local = {c["session_id"] for c in db.async_calls[before_local:]}
    assert woken_local == {"s_coder1", "s_rev"}
    assert len(remote_deliveries) == before_remote + 1

    # Second active room with overlapping @coder role forces explicit <room>:@coder disambiguation
    r2 = rooms.room_manage(caller=orch_caller, action="create", room_id="room_ui", name="UI Room")
    rid2 = r2["room_id"]
    rooms.room_manage(caller=orch_caller, action="attach", room=rid2, role="coder", session_id="s_coder2")

    ambig = bus.bus_send("which coder?", to="@coder", from_session="s_orch")
    assert "[send_message error]" in ambig
    assert "ambiguous" in ambig

    explicit_1 = bus.bus_send("API task", to=f"{rid1}:@coder", from_session="s_orch")
    assert explicit_1.startswith("[delivered]")
    assert db.async_calls[-1]["session_id"] == "s_coder1"

    explicit_2 = bus.bus_send("UI task", to=f"{rid2}:@coder", from_session="s_orch")
    assert explicit_2.startswith("[delivered]")
    assert db.async_calls[-1]["session_id"] == "s_coder2"


# ---------------------------------------------------------------------------
# 4. Shared Message Board incremental unread delivery, @all, WS frames, & ping-pong
# ---------------------------------------------------------------------------


def test_board_post_incremental_wakeups_board_read_cursors_and_ping_pong(isolated_rooms_env):
    from openprogram.runtime.jobs import chain_budgets

    db = isolated_rooms_env
    for sid, title, harness in (
        ("s_orch", "Orchestrator", "openprogram"),
        ("s_coder", "Coder", "codex"),
        ("s_rev", "Reviewer", "claude-code"),
    ):
        db.create_session(
            sid,
            "main",
            title=title,
            source="web" if harness == "openprogram" else harness,
            **({"harness": harness} if harness != "openprogram" else {}),
        )
        db.append_message(sid, {"id": f"u_{sid}", "role": "user", "content": "hi", "timestamp": 1, "predecessor": None})

    orch_caller = bus.resolve_caller(from_session="s_orch")
    coder_caller = bus.resolve_caller(from_session="s_coder")
    rev_caller = bus.resolve_caller(from_session="s_rev")

    room = rooms.room_manage(caller=orch_caller, action="create", name="Kernel Room", goal="Zero regressions")
    rid = room["room_id"]
    rooms.room_manage(caller=orch_caller, action="attach", room=rid, role="coder", session_id="s_coder")
    rooms.room_manage(caller=orch_caller, action="attach", room=rid, role="reviewer", session_id="s_rev")

    db.ws_frames.clear()
    db.async_calls.clear()

    # Post #1 & #2 without mentioning @coder -> zero wakeups, coder unread_count == 2
    p1 = rooms.board_post(caller=orch_caller, room=rid, text="Context note 1: freeze schema.")
    p2 = rooms.board_post(caller=orch_caller, room=rid, text="Context note 2: target latency < 5ms.")
    assert p1["seq"] == 1 and p1["delivered"] == []
    assert p2["seq"] == 2 and p2["delivered"] == []
    assert db.async_calls == []

    snap = rooms.get_room(rid)
    by_role = {m["role"]: m for m in snap["members"]}
    assert by_role["orchestrator"]["last_read_seq"] == 2
    assert by_role["coder"]["last_read_seq"] == 0
    assert by_role["coder"]["unread_count"] == 2

    # Post #3 mentioning @coder -> wakes s_coder with incremental #1..#3 and advances coder.last_read_seq to 3
    p3 = rooms.board_post(caller=orch_caller, room=rid, text="@coder please implement migration v3 now.")
    assert p3["seq"] == 3
    assert p3["mentions"] == ["coder"]
    assert len(p3["delivered"]) == 1
    assert p3["delivered"][0]["role"] == "coder"
    assert p3["delivered"][0]["from_seq"] == 1
    assert p3["delivered"][0]["upto_seq"] == 3
    assert p3["delivered"][0]["last_read_seq"] == 3
    assert len(db.async_calls) == 1
    wakeup_prompt = db.async_calls[-1]["prompt"]
    assert "(#1..#3)" in wakeup_prompt
    assert "Context note 1: freeze schema." in wakeup_prompt
    assert "Context note 2: target latency < 5ms." in wakeup_prompt
    assert "@coder please implement migration v3 now." in wakeup_prompt

    # WS frames emitted for live UI
    frame_types = [f["type"] for f in db.ws_frames]
    assert "room_message_posted" in frame_types
    assert "room_updated" in frame_types

    # Simulate @coder replying back to @orchestrator WHILE s_orch is in ambient _chain_ancestors
    anc_tok = chain_budgets._chain_ancestors.set(("s_orch", "s_orch:u_s_orch"))
    try:
        coder_reply_caller = bus.CallerContext(
            session_id="s_coder",
            turn_id="u_s_coder",
            job_id="j_active_coder",
            agent_id="main",
            harness="codex",
            chain_ancestors=("s_orch", "s_orch:u_s_orch"),
            authority=coder_caller.authority,
            source="bus_token",
        )
        p4 = rooms.board_post(
            caller=coder_reply_caller,
            room=rid,
            text="@orchestrator @reviewer migration v3 is ready for audit!",
            kind="result",
        )
    finally:
        chain_budgets._chain_ancestors.reset(anc_tok)

    assert p4["seq"] == 4
    assert p4["mentions"] == ["orchestrator", "reviewer"]
    assert {d["role"] for d in p4["delivered"] if d["ok"]} == {"orchestrator", "reviewer"}
    # Reviewer was at last_read_seq=0 -> receives #1..#4; Orchestrator was at 3 -> receives only #4!
    deliv_by_role = {d["role"]: d for d in p4["delivered"]}
    assert deliv_by_role["orchestrator"]["from_seq"] == 4
    assert deliv_by_role["reviewer"]["from_seq"] == 1

    # Post #5 @all from reviewer -> skips reviewer, wakes orchestrator & coder with only #5
    p5 = rooms.board_post(caller=rev_caller, room=rid, text="@all LGTM — zero defects.")
    assert p5["seq"] == 5
    assert p5["mentions"] == ["all"]
    assert {d["role"] for d in p5["delivered"]} == {"orchestrator", "coder"}

    # board_read with explicit since, mentions_only, seqs, and default cursor advancement
    p6 = rooms.board_post(caller=orch_caller, room=rid, text="Unaddressed status note 6.")
    p7 = rooms.board_post(caller=orch_caller, room=rid, text="Note 7 for @reviewer only.")
    assert p6["seq"] == 6 and p7["seq"] == 7

    # Coder's last_read_seq is 5; board_read(mentions_only=True) sees no coder mentions in #6..#7 and advances cursor to 7
    read_mentions = rooms.board_read(caller=coder_caller, room=rid, mentions_only=True)
    assert read_mentions["since"] == 5
    assert read_mentions["messages"] == []
    coder_entry = next(m for m in read_mentions["members"] if m["role"] == "coder")
    assert coder_entry["last_read_seq"] == 7
    assert coder_entry["unread_count"] == 0

    # Specific seq lookup does not disturb cursors
    by_seqs = rooms.board_read(caller=coder_caller, room=rid, seqs=[1, 4])
    assert [m["seq"] for m in by_seqs["messages"]] == [1, 4]


# ---------------------------------------------------------------------------
# 5. Work Board DAG dependencies, lease claims, heartbeats, & auto-waking handoff
# ---------------------------------------------------------------------------


def test_work_item_dag_claim_heartbeat_handoff_complete_and_fail(isolated_rooms_env):
    db = isolated_rooms_env
    for sid, title, harness in (
        ("s_orch", "Orchestrator", "openprogram"),
        ("s_coder", "Coder", "codex"),
        ("s_rev", "Reviewer", "claude-code"),
    ):
        db.create_session(
            sid,
            "main",
            title=title,
            source="web" if harness == "openprogram" else harness,
            **({"harness": harness} if harness != "openprogram" else {}),
        )
        db.append_message(sid, {"id": f"u_{sid}", "role": "user", "content": "hi", "timestamp": 1, "predecessor": None})

    orch_caller = bus.resolve_caller(from_session="s_orch")
    coder_caller = bus.resolve_caller(from_session="s_coder")
    rev_caller = bus.resolve_caller(from_session="s_rev")

    room = rooms.room_manage(caller=orch_caller, action="create", name="Release Pipeline")
    rid = room["room_id"]
    rooms.room_manage(caller=orch_caller, action="attach", room=rid, role="coder", session_id="s_coder")
    rooms.room_manage(caller=orch_caller, action="attach", room=rid, role="reviewer", session_id="s_rev")

    it1 = rooms.work_item(
        caller=orch_caller,
        action="create",
        room=rid,
        title="Write schema migration",
        description="Add v3 columns",
        skills=["sqlite"],
    )["item"]
    it2 = rooms.work_item(
        caller=orch_caller,
        action="create",
        room=rid,
        title="Run integration verification",
        depends_on=[it1["item_id"]],
    )["item"]

    # Cannot claim it2 before it1 is done
    with pytest.raises(ValueError, match="unsatisfied dependencies"):
        rooms.work_item(caller=coder_caller, action="claim", room=rid, item_id=it2["item_id"])

    # Claim it1 as @coder
    claimed_1 = rooms.work_item(caller=coder_caller, action="claim", room=rid, item_id=it1["item_id"])["item"]
    assert claimed_1["status"] == "claimed"
    assert claimed_1["owner_role"] == "coder"
    assert claimed_1["session_id"] == "s_coder"

    # Heartbeat renews lease
    hb = rooms.work_item(caller=coder_caller, action="heartbeat", room=rid, item_id=it1["item_id"])
    assert hb["renewed"] is True

    # Handoff from @coder to @reviewer transfers lease, posts to board, and wakes s_rev!
    db.async_calls.clear()
    ho = rooms.work_item(
        caller=coder_caller,
        action="handoff",
        room=rid,
        item_id=it1["item_id"],
        to_role="@reviewer",
        result="Migration implemented + unit tested",
    )
    assert ho["item"]["owner_role"] == "reviewer"
    assert ho["item"]["status"] == "claimed"
    assert ho["board_post"]["mentions"] == ["reviewer"]
    assert len(db.async_calls) == 1
    assert db.async_calls[-1]["session_id"] == "s_rev"
    assert f"[handoff {it1['item_id']}]" in db.async_calls[-1]["prompt"]

    # Reviewer completes it1 -> unlocks it2
    done_1 = rooms.work_item(
        caller=rev_caller,
        action="complete",
        room=rid,
        item_id=it1["item_id"],
        result="Verified green",
    )["item"]
    assert done_1["status"] == "done"
    assert done_1["output"] == "Verified green"

    # Now @coder can claim it2, and mark fail -> transitions to blocked with error output
    claimed_2 = rooms.work_item(caller=coder_caller, action="claim", room=rid, item_id=it2["item_id"])["item"]
    assert claimed_2["owner_role"] == "coder"

    failed_2 = rooms.work_item(
        caller=coder_caller,
        action="fail",
        room=rid,
        item_id=it2["item_id"],
        error="Port 18100 fixture collision",
    )["item"]
    assert failed_2["status"] == "blocked"
    assert failed_2["output"] == {"error": "Port 18100 fixture collision"}

    listed = rooms.work_item(caller=orch_caller, action="list", room=rid)
    assert listed["summary"]["total"] == 2
    assert listed["summary"]["by_status"] == {"done": 1, "blocked": 1}
