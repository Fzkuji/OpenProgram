"""Unit tests for the Unified Agent Communication Bus core (WP-1A)."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.runtime.conversation.peer_agents import bus, remote_port
from openprogram.runtime.conversation.peer_agents.addressing import (
    parse_machine_target,
    parse_role_target,
)
from openprogram.runtime.conversation.peer_agents.delivery import (
    bind_recipient_session,
    external_harness_header,
)


@pytest.fixture
def isolated_bus_env(tmp_path, monkeypatch):
    """Isolated session store, state directory, and job runner for bus unit tests."""
    from openprogram.runtime.jobs import notices, runner as runner_mod
    from openprogram.runtime.permissions import authority as auth_mod
    from openprogram.state.store.session.session_store import SessionStore

    runner_mod.shutdown_runner()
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

    yield store

    remote_port.unregister()
    remote_port.unregister_room_resolver()
    runner_mod.shutdown_runner()
    for thread in (runner._dispatcher_thread, runner._reconciler_thread, runner._budget_thread):
        thread.join()


# ---------------------------------------------------------------------------
# 1. Token mint / verify / revoke / TTL expiry
# ---------------------------------------------------------------------------


def test_bus_token_mint_verify_revoke_and_expiry(monkeypatch):
    clock = SimpleNamespace(mono=100.0, wall=1700000000.0)
    monkeypatch.setattr(bus.time, "monotonic", lambda: clock.mono)
    monkeypatch.setattr(bus.time, "time", lambda: clock.wall)

    tok = bus.mint_bus_token(
        session_id="local_1234567890",
        branch_id="b_main",
        turn_id="a_turn_1",
        job_id="j_parent_1",
        ttl_s=60.0,
    )
    assert tok.startswith("opbus_")

    verified = bus.verify_bus_token(tok)
    assert verified is not None
    assert verified["session_id"] == "local_1234567890"
    assert verified["branch_id"] == "b_main"
    assert verified["turn_id"] == "a_turn_1"
    assert verified["job_id"] == "j_parent_1"

    # Expiry after ttl_s
    clock.mono = 160.0
    assert bus.verify_bus_token(tok) is None

    # Revocation before expiry
    tok2 = bus.mint_bus_token(session_id="local_abcdef1234", ttl_s=300.0)
    assert bus.verify_bus_token(tok2) is not None
    assert bus.revoke_bus_token(tok2) is True
    assert bus.verify_bus_token(tok2) is None
    assert bus.revoke_bus_token(tok2) is False


def test_mint_bus_token_requires_session_id():
    with pytest.raises(ValueError, match="session_id"):
        bus.mint_bus_token("")


# ---------------------------------------------------------------------------
# 2. Caller resolution order: ContextVar > token > from_session > auto-bind > unbound
# ---------------------------------------------------------------------------


def test_resolve_caller_precedence_and_authority_bounds(isolated_bus_env, tmp_path):
    from openprogram.runtime.execution.run_control import binding as run_binding
    from openprogram.state import store as store_mod

    db = isolated_bus_env
    workdir_auto = tmp_path / "repo-auto"
    workdir_auto.mkdir()

    db.create_session("s_ctx", "main", title="Context Session", source="web")
    db.append_message("s_ctx", {"id": "u_ctx", "role": "user", "content": "hi", "timestamp": 1, "predecessor": None})
    db.append_message("s_ctx", {"id": "a_ctx", "role": "assistant", "content": "ok", "timestamp": 2, "predecessor": "u_ctx"})

    db.create_session("s_tok", "main", title="Token Session", source="antigravity", harness="antigravity")
    db.append_message("s_tok", {"id": "u_tok", "role": "user", "content": "hi", "timestamp": 3, "predecessor": None})

    db.create_session("s_from", "main", title="Explicit From", source="codex", harness="codex")
    db.append_message("s_from", {"id": "u_from", "role": "user", "content": "hi", "timestamp": 4, "predecessor": None})

    db.create_session(
        "s_auto_thread",
        "main",
        title="Synced Claude",
        source="claude-code",
        harness="claude-code",
        imported_from={"agent": "claude-code", "source_id": "thread_xyz_99", "cwd": str(workdir_auto)},
        work_dir=str(workdir_auto),
    )

    token = bus.mint_bus_token("s_tok", turn_id="u_tok", job_id="j_tok")

    # (1) ContextVar wins over token, from_session, and external auto-binding.
    sid_t = run_binding._current_session_id.set("s_ctx")
    turn_t = store_mod._current_turn_id.set("a_ctx")
    try:
        c1 = bus.resolve_caller(
            bus_token=token,
            from_session="s_from",
            external_agent="claude-code",
            external_thread_id="thread_xyz_99",
            cwd=str(workdir_auto),
        )
        assert c1.source == "contextvar"
        assert c1.session_id == "s_ctx"
        assert c1.turn_id == "a_ctx"
    finally:
        run_binding._current_session_id.reset(sid_t)
        store_mod._current_turn_id.reset(turn_t)

    # (2) Valid bus_token wins over from_session and external auto-binding.
    c2 = bus.resolve_caller(
        bus_token=token,
        from_session="s_from",
        external_agent="claude-code",
        external_thread_id="thread_xyz_99",
        cwd=str(workdir_auto),
    )
    assert c2.source == "bus_token"
    assert c2.session_id == "s_tok"
    assert c2.job_id == "j_tok"
    assert c2.authority_tier == "owner"
    assert c2.authority["interaction"] == "non-interactive"
    assert c2.authority["speaker_id"] != "owner/local"

    # (3) Explicit from_session wins over external auto-binding when token is absent/invalid.
    c3 = bus.resolve_caller(
        bus_token="opbus_invalid",
        from_session="s_from",
        external_agent="claude-code",
        external_thread_id="thread_xyz_99",
        cwd=str(workdir_auto),
    )
    assert c3.source == "from_session"
    assert c3.session_id == "s_from"
    assert c3.harness == "codex"
    assert c3.authority["interaction"] == "non-interactive"

    # (4a) External thread auto-binding by (external_agent, external_thread_id).
    c4_thread = bus.resolve_caller(
        external_agent="claude_code",
        external_thread_id="thread_xyz_99",
    )
    assert c4_thread.source == "auto_bind"
    assert c4_thread.session_id == "s_auto_thread"

    # (4b) External thread auto-binding by (external_agent, cwd) picks most recent active session.
    c4_cwd = bus.resolve_caller(
        external_agent="claude-code",
        cwd=str(workdir_auto),
    )
    assert c4_cwd.source == "auto_bind"
    assert c4_cwd.session_id == "s_auto_thread"

    # (5) Unbound caller never receives local_owner_authority(); tier is strictly "paired".
    c5 = bus.resolve_caller(external_agent="cursor", local=True)
    assert c5.source == "unbound"
    assert c5.session_id == ""
    assert c5.authority_tier == "paired"
    assert c5.authority["authority_tier"] == "paired"
    assert c5.authority["interaction"] == "non-interactive"
    assert c5.permission_mode == "ask"

    # Non-local callers are clamped to paired even with a valid token or from_session.
    c_remote = bus.resolve_caller(bus_token=token, local=False)
    assert c_remote.authority_tier == "paired"
    assert c_remote.authority["interaction"] == "non-interactive"


# ---------------------------------------------------------------------------
# 3. @role & <machine_id>:<session_id> parsing + remote_port delegation
# ---------------------------------------------------------------------------


def test_role_and_machine_target_parsing(isolated_bus_env):
    db = isolated_bus_env
    db.create_session("s1", "main", title="Short Local Session")

    assert parse_role_target("@coder") == ("", "coder")
    assert parse_role_target("backend-room:@reviewer") == ("backend-room", "reviewer")
    assert parse_role_target("@all") == ("", "all")
    assert parse_role_target("@") is None
    assert parse_role_target("new:@coder") is None
    assert parse_role_target("local_1234567890:head1") is None

    assert parse_machine_target("mac-studio:local_1234567890") == ("mac-studio", "local_1234567890")
    assert parse_machine_target("gpu-node:local_1234567890:msg_9") == ("gpu-node", "local_1234567890:msg_9")
    # Must NOT misparse local targets, harness prefixes, existing short session IDs, or spawn/role syntax
    assert parse_machine_target("local_1234567890:msg_1") is None
    assert parse_machine_target("local:local_1234567890") is None
    assert parse_machine_target("s1:msg_1") is None
    assert parse_machine_target("codex:local_1234567890") is None
    assert parse_machine_target("openprogram:local_1234567890") is None
    assert parse_machine_target("new:helper") is None
    assert parse_machine_target("@coder") is None
    assert parse_machine_target("room1:@coder") is None
    assert parse_machine_target("Note: follow up") is None


def test_room_resolver_and_remote_port_delegation(isolated_bus_env):
    db = isolated_bus_env
    db.create_session("s_orch", "main", title="Orchestrator", source="web")
    db.append_message("s_orch", {"id": "u1", "role": "user", "content": "start", "timestamp": 1, "predecessor": None})
    db.create_session("s_coder", "main", title="Coder", source="codex", harness="codex")
    db.append_message("s_coder", {"id": "u2", "role": "user", "content": "ready", "timestamp": 2, "predecessor": None})

    assert bus.session_in_any_room("s_orch") is False

    class FakeRoomResolver:
        def resolve_target(self, target: str, *, caller_session_id: str = "") -> Any:
            if target == "@coder":
                return {"session_id": "s_coder"}
            if target == "@all":
                return [
                    {"session_id": caller_session_id},
                    {"session_id": "s_coder"},
                ]
            if target == "remote-room:@worker":
                return {"machine_id": "mac-mini", "session_id": "local_9999999999"}
            return None

        def session_in_any_room(self, session_id: str) -> bool:
            return session_id in {"s_orch", "s_coder"}

    delivered_remote: list[tuple[str, str, str]] = []

    class FakeRemotePort:
        def list_sessions(self, *, machine_id: str = "", harness: str = "", status: str = "", query: str = "", limit: int = 20):
            return [{"machine_id": machine_id or "mac-mini", "id": "local_9999999999", "title": "Remote Worker", "harness": "codex", "status": "idle"}]

        def read_session(self, machine_id: str, session_id: str, **_kw: Any) -> str:
            return f"[remote transcript {machine_id}:{session_id}]"

        def deliver(self, machine_id: str, target: str, *, message: str = "", **_kw: Any) -> str:
            delivered_remote.append((machine_id, target, message))
            return f"[delivered] execution_id=rem_1 target={machine_id}:{target}"

    remote_port.register_room_resolver(FakeRoomResolver())
    remote_port.register(FakeRemotePort())

    assert bus.session_in_any_room("s_orch") is True
    assert bus.session_in_any_room("s_other") is False

    out_role = bus.bus_send("implement feature", to="@coder", from_session="s_orch")
    assert out_role.startswith("[delivered]")
    assert db.async_calls[-1]["session_id"] == "s_coder"
    assert "[OpenProgram session_id=s_coder caller_session_id=s_orch]" in db.async_calls[-1]["prompt"]

    # @all skips caller_session_id so it does not trip self-send
    out_all = bus.bus_send("sync status", to="@all", from_session="s_orch")
    assert out_all.startswith("[delivered]")

    # Room role resolving onto a remote machine delegates through RemoteBusPort
    out_rem_role = bus.bus_send("run remote benchmark", to="remote-room:@worker", from_session="s_orch")
    assert "target=mac-mini:local_9999999999" in out_rem_role
    assert delivered_remote == [("mac-mini", "local_9999999999", "run remote benchmark")]

    # Direct machine:session send, list, and read
    out_rem_direct = bus.bus_send("ping remote", to="mac-mini:local_9999999999", from_session="s_orch")
    assert "target=mac-mini:local_9999999999" in out_rem_direct
    assert "mac-mini:local_9999999999" in bus.bus_list(machine_id="mac-mini", from_session="s_orch")
    assert bus.bus_read("mac-mini:local_9999999999", from_session="s_orch") == "[remote transcript mac-mini:local_9999999999]"


# ---------------------------------------------------------------------------
# 4. closes_cycle & self-send refusal + hold_for_relay on active caller.job_id
# ---------------------------------------------------------------------------


def test_bus_send_refuses_self_send_and_cycles(isolated_bus_env):
    db = isolated_bus_env
    db.create_session("s_a", "main", title="Agent A", source="web")
    db.append_message("s_a", {"id": "ua", "role": "user", "content": "hi", "timestamp": 1, "predecessor": None})
    db.create_session("s_b", "main", title="Agent B", source="codex", harness="codex")
    db.append_message("s_b", {"id": "ub", "role": "user", "content": "hi", "timestamp": 2, "predecessor": None})

    # Self-send refused
    self_out = bus.bus_send("loop", to="s_a", from_session="s_a")
    assert "[send_message refused]" in self_out
    assert "own current turn" in self_out

    # A -> B succeeds and records s_a in B's job chain_ancestors
    ab_out = bus.bus_send("ask B", to="s_b", from_session="s_a")
    assert ab_out.startswith("[delivered]")
    b_caller = bus.CallerContext(
        session_id="s_b",
        turn_id="ub",
        agent_id="main",
        harness="codex",
        chain_ancestors=("s_a:ua", "s_a"),
        authority=bus.resolve_caller(from_session="s_b").authority,
        source="bus_token",
    )
    ba_out = bus.bus_send("ask A back while A waits", to="s_a", caller=b_caller, wait_for_reply=True)
    assert "[send_message refused]" in ba_out
    assert "already waiting on this chain" in ba_out


def test_bus_send_holds_parent_delivery_job_for_async_relay(isolated_bus_env, monkeypatch):
    """When B runs a delivery job J1 from A and sends an async message J2 to C via bus_token,
    hold_for_relay holds J1 on J2 so A does not get an early half-finished notice."""
    from openprogram.runtime.jobs import get_runner, notices
    from openprogram.runtime.jobs.types import JobStatus

    db = isolated_bus_env
    for sid, title in (("s_a", "Orchestrator"), ("s_b", "Coder"), ("s_c", "Reviewer")):
        db.create_session(sid, "main", title=title, source="web")
        db.append_message(sid, {"id": f"u_{sid}", "role": "user", "content": "hi", "timestamp": 1, "predecessor": None})

    # Step 1: A sends async message to B -> creates delivery Job J1 on B
    out_j1 = bus.bus_send("implement patch", to="s_b", from_session="s_a")
    assert out_j1.startswith("[delivered]")
    j1_id = out_j1.split("execution_id=")[1].split()[0]

    runner = get_runner()
    j1 = runner.get_job(j1_id)
    assert j1 is not None
    assert j1.message_origin == "agent_delivery"

    held_pairs: list[tuple[str, str]] = []
    orig_hold = notices.hold

    def spy_hold(passing_on: Any, *, waits_on: Any) -> bool:
        held_pairs.append((passing_on.id, waits_on.id))
        return orig_hold(passing_on, waits_on=waits_on)

    monkeypatch.setattr(notices, "hold", spy_hold)

    # Step 2: B (out-of-process with bus_token bound to J1) sends async message to C
    b_token = bus.mint_bus_token("s_b", turn_id="u_s_b", job_id=j1_id)
    out_j2 = bus.bus_send("review my patch", to="s_c", bus_token=b_token, wait_for_reply=False)
    assert out_j2.startswith("[delivered]")
    j2_id = out_j2.split("execution_id=")[1].split()[0]

    j2 = runner.get_job(j2_id)
    assert j2 is not None
    assert j2.parent_job_id == j1_id
    assert (j1_id, j2_id) in held_pairs
    assert j1.status != JobStatus.ERRORED


# ---------------------------------------------------------------------------
# 5. MODE_RANK non-escalation across bus_spawn, bus_control, and bus_send
# ---------------------------------------------------------------------------


def test_mode_rank_non_escalation_in_spawn_control_and_send(isolated_bus_env, tmp_path):
    from openprogram.state.store.session.branch_config import config_for_branch

    db = isolated_bus_env
    db.create_session("s_ask", "main", title="Ask Caller", source="web")
    ask_row = db.get_session("s_ask") or {}
    db.update_branch_config("s_ask", ask_row.get("active_branch_id"), {"permission_mode": "ask"})

    db.create_session("s_plan", "main", title="Plan Caller", source="web")
    plan_row = db.get_session("s_plan") or {}
    db.update_branch_config("s_plan", plan_row.get("active_branch_id"), {"permission_mode": "plan"})

    ask_caller = bus.resolve_caller(from_session="s_ask")
    assert ask_caller.permission_mode == "ask"

    # Ask caller cannot spawn a bypass or auto session
    esc_spawn = bus.bus_spawn(caller=ask_caller, title="Too Loose", permission_mode="bypass")
    assert "cannot escalate permission_mode" in esc_spawn

    # Ask caller spawning with no explicit permission_mode is clamped to <= "ask"
    ok_spawn = bus.bus_spawn(caller=ask_caller, title="Clamped Child", harness="codex", working_dir=str(tmp_path))
    assert "[manage_session] created session_id=" in ok_spawn
    child_sid = ok_spawn.split("session_id=")[1].split()[0]
    child_row = db.get_session(child_sid) or {}
    child_cfg = config_for_branch(child_row, child_row.get("active_branch_id"))
    assert child_cfg.get("permission_mode") == "ask"
    assert child_cfg.get("harness") == "codex"
    assert child_cfg.get("provider_override") == "codex-harness"

    # Ask caller cannot escalate child session via bus_control(action="update")
    esc_update = bus.bus_control(ask_caller, action="update", session=child_sid, permission_mode="auto")
    assert "cannot escalate permission_mode" in esc_update

    # Narrowing to "plan" succeeds
    ok_update = bus.bus_control(ask_caller, action="update", session=child_sid, permission_mode="plan")
    assert "permission_mode=plan" in ok_update

    # Plan caller cannot create or mutate sessions at all
    plan_caller = bus.resolve_caller(from_session="s_plan")
    assert "'plan' permission_mode" in bus.bus_spawn(caller=plan_caller, title="Blocked")
    assert "'plan' permission_mode" in bus.bus_control(plan_caller, action="stop", target=child_sid)

    # Unbound / paired caller cannot create or stop sessions
    unbound_caller = bus.resolve_caller(external_agent="cursor", local=True)
    assert "only owner-authorized" in bus.bus_spawn(caller=unbound_caller, title="Denied")
    assert "only owner-authorized" in bus.bus_control(unbound_caller, action="stop", target=child_sid)

    # bus_send refuses explicit permission_mode escalation
    esc_send = bus.bus_send(ask_caller, message="hi", to=child_sid, permission_mode="bypass")
    assert "cannot escalate permission_mode" in esc_send


def test_canonical_bus_operations_accept_positional_caller_first(isolated_bus_env):
    """Ensure gateway_mcp._invoke_bus(fn, caller, **kwargs) passes caller as parameter 0 on all 5 ops."""
    import inspect

    for fn in (bus.bus_list, bus.bus_send, bus.bus_read, bus.bus_spawn, bus.bus_control):
        first_param = next(iter(inspect.signature(fn).parameters))
        assert first_param in ("caller", "ctx"), f"{fn.__name__} must take caller/ctx first"


# ---------------------------------------------------------------------------
# 6. Header metadata, _harness_provider job_followup routing, notices, settings
# ---------------------------------------------------------------------------


def test_external_harness_header_includes_session_metadata_and_strips_cleanly():
    from openprogram.interfaces.server.transcript.legacy import _EXTERNAL_RECEIPT

    hdr = external_harness_header("local_caller11", "Orchestrator", recipient_session_id="local_target22")
    assert "[OpenProgram session_id=local_target22 caller_session_id=local_caller11]" in hdr

    # Bound via ContextVar (used by dispatch.deliver)
    with bind_recipient_session("local_bound33"):
        hdr_bound = external_harness_header("local_caller11", "Orchestrator")
    assert "[OpenProgram session_id=local_bound33 caller_session_id=local_caller11]" in hdr_bound

    # Transcript parser strips the entire single-line receipt cleanly without leaking metadata into UI
    body = hdr_bound + "Please review module X."
    matched = _EXTERNAL_RECEIPT.match(body)
    assert matched is not None
    assert matched.group(1) == "Orchestrator"
    assert matched.group(2) == "local_caller11"
    assert body[matched.end():] == "Please review module X."


def test_harness_provider_routes_job_followup_on_isolated_side_branches(monkeypatch):
    from openprogram.runtime import harnesses

    isolated_engine = SimpleNamespace(provider="codex-harness", label="Codex", keeps_helper_threads_apart=True)
    shared_engine = SimpleNamespace(provider="cursor-harness", label="Cursor", keeps_helper_threads_apart=False)

    monkeypatch.setattr(
        harnesses,
        "engine_for",
        lambda prov: isolated_engine if prov == "codex-harness" else (shared_engine if prov == "cursor-harness" else None),
    )

    # job_followup on side branch (advance_head=False) routes to external harness when keeps_helper_threads_apart=True
    req_ok = {
        "model_override": "codex-harness/gpt-5.4",
        "advance_head": False,
        "source": "job_followup",
    }
    assert harnesses._harness_provider(req_ok) == "codex-harness"

    # Rejected when engine does NOT keep helper threads apart
    req_shared = {
        "model_override": "cursor-harness/default",
        "advance_head": False,
        "source": "job_followup",
    }
    assert harnesses._harness_provider(req_shared) is None

    # Unrelated background triggers (e.g. cron) still stay on native loop when advance_head=False
    req_cron = {
        "model_override": "codex-harness/gpt-5.4",
        "advance_head": False,
        "source": "cron",
    }
    assert harnesses._harness_provider(req_cron) is None


def test_notice_text_adapts_hints_for_external_harness_sessions(isolated_bus_env):
    from openprogram.runtime.jobs import notices
    from openprogram.runtime.jobs.types import Job, JobStatus

    db = isolated_bus_env
    db.create_session("s_native", "main", title="Native", source="web")
    db.create_session("s_ext", "main", title="Antigravity", source="antigravity", harness="antigravity")

    job_native = Job(
        id="j_nat",
        parent_session_id="s_worker",
        caller_session_id="s_native",
        prompt="check tests",
        agent_id="main",
        status=JobStatus.COMPLETED,
        head_id="h_w1",
        result_text="All tests pass.",
    )
    native_text = notices.notice_text([job_native])
    assert 'To continue with it, use send_message(to="s_worker:h_w1").' in native_text
    assert "openprogram-sessions MCP" not in native_text

    job_ext = Job(
        id="j_ext",
        parent_session_id="s_worker",
        caller_session_id="s_ext",
        prompt="check tests",
        agent_id="main",
        status=JobStatus.COMPLETED,
        head_id="h_w1",
        result_text="All tests pass.",
    )
    ext_text = notices.notice_text([job_ext])
    assert "[OpenProgram session_id=s_ext]" in ext_text
    assert "openprogram-sessions MCP send_message" in ext_text
    assert 'from_session="s_ext"' in ext_text


def test_expose_to_harnesses_setting_registered_and_toggleable(isolated_bus_env):
    from openprogram.state import settings

    assert settings.setting_default("bus.expose_to_harnesses") is True
    assert settings.setting_value("bus.expose_to_harnesses") is True
    assert settings.get_setting("bus.expose_to_harnesses", True) is True

    res = settings.set_setting("bus.expose_to_harnesses", False)
    assert res == {"applied": "live", "value": False}
    assert settings.setting_value("bus.expose_to_harnesses") is False
    assert settings.get_setting("bus.expose_to_harnesses", True) is False


def test_bus_read_find_and_around_message_id_jump_window_and_unmatched_notice(isolated_bus_env):
    """bus_read supports find and around_message_id jump windows (-3/+4 turns, folded tool output, non-match notices)."""
    db = isolated_bus_env
    sid = "local_1111222233"
    db.create_session(sid, "main", title="Long Transcript", source="web")

    prev: str | None = None
    for idx in range(1, 13):
        msg_id = f"m_{idx}"
        role = "user" if idx % 2 == 1 else "assistant"
        text = f"turn {idx} ordinary content"
        if idx == 7:
            text = "turn 7 unique_phoenix_markerneedle in prompt"
        db.append_message(
            sid,
            {
                "id": msg_id,
                "role": role,
                "content": text,
                "timestamp": float(idx),
                "predecessor": prev,
            },
        )
        if idx == 8:
            long_tool_out = "\n".join(f"line {k}: tool_secret_beacon_{k} " + ("x" * 45) for k in range(8))
            db.append_message(
                sid,
                {
                    "id": "tool_8",
                    "role": "tool",
                    "caller": msg_id,
                    "function": "bash",
                    "input": '{"cmd": "pytest"}',
                    "content": long_tool_out,
                    "output": long_tool_out,
                    "timestamp": float(idx) + 0.1,
                },
                advance_head=False,
            )
        prev = msg_id

    # 1. `find` jumps to turn 7 with [-3, +4] window (turns 4..11), excluding turn 1 and turn 12, and folds long tool output
    found = bus.bus_read(target=sid, find="unique_phoenix_markerneedle")
    assert "[matched phrase 'unique_phoenix_markerneedle' at turn 7 of 12; showing turns 4-11]" in found
    assert "turn 7 unique_phoenix_markerneedle" in found
    assert "turn 4 ordinary content" in found
    assert "turn 11 ordinary content" in found
    assert "turn 1 ordinary content" not in found
    assert "turn 12 ordinary content" not in found
    assert "(folded; re-read with start_turn/end_turn for full tool output)" in found

    # 2. `find` also matches tool output when include_function_calls=True
    found_tool = bus.bus_read(target=sid, find="tool_secret_beacon_3")
    assert "[matched phrase 'tool_secret_beacon_3' at turn 8 of 12; showing turns 5-12]" in found_tool

    # 3. `around_message_id` jumps to a branch turn ID or detached tool message ID
    around_turn = bus.bus_read(target=sid, around_message_id="m_7")
    assert "[matched message m_7 at turn 7 of 12; showing turns 4-11]" in around_turn

    around_tool = bus.bus_read(target=sid, around_message_id="tool_8")
    assert "[matched message tool_8 at turn 8 of 12; showing turns 5-12]" in around_tool

    # 4. Unmatched `find` and `around_message_id` return explicit notices
    no_phrase = bus.bus_read(target=sid, find="never_mentioned_anywhere")
    assert f"[read_conversation] no turn in session {sid} matched 'never_mentioned_anywhere' (12 turns)." in no_phrase

    no_msg = bus.bus_read(target=sid, around_message_id="m_999")
    assert f"[read_conversation] message 'm_999' was not found on the active branch of session {sid} (12 turns)." in no_msg


def test_unbound_bus_send_and_room_wakeup_never_create_phantom_caller_session_or_notice(
    isolated_bus_env,
    monkeypatch: pytest.MonkeyPatch,
):
    """Unbound bus_send and rooms.board_post @role wakeups never materialise bus:... phantom dirs or notice turns."""
    from openprogram.runtime.conversation.peer_agents import dispatch as dispatch_mod
    from openprogram.runtime.conversation.peer_agents import rooms
    from openprogram.runtime.jobs import notices
    from openprogram.runtime.jobs import store as jobs_store
    from openprogram.runtime.jobs.types import Job, JobStatus, mint_job_id

    db = isolated_bus_env
    coder_sid = "local_coder_phantom_guard"
    peer_sid = "local_peer_phantom_guard"
    db.create_session(coder_sid, "main", title="Coder Target", source="web")
    db.append_message(coder_sid, {"id": "u_c1", "role": "user", "content": "ready", "timestamp": 1.0, "predecessor": None})
    db.create_session(peer_sid, "main", title="Real Peer Sender", source="web")
    db.append_message(peer_sid, {"id": "u_p1", "role": "user", "content": "start", "timestamp": 1.0, "predecessor": None})

    handed_jobs: list[Job] = []

    def _recording_hand_over(job: Job, **_kwargs: Any) -> str:
        jobs_store.save_job(job.parent_session_id, job)
        jobs_store.update_job_status(job.parent_session_id, job.id, JobStatus.RUNNING)
        handed_jobs.append(job)
        return "running"

    monkeypatch.setattr(dispatch_mod, "hand_over", _recording_hand_over)

    # 1. Unbound bus_send (static MCP / paired device caller with session_id == "")
    unbound_caller = bus.CallerContext(
        session_id="",
        agent_id="main",
        harness="openprogram",
        authority={"authority_tier": "owner", "speaker_kind": "runtime", "speaker_id": "bus/owner_http"},
        local=True,
        source="owner_http",
    )
    out_unbound = bus.bus_send(
        unbound_caller,
        to=coder_sid,
        message="Unbound ping",
        wait_for_reply=False,
    )
    assert out_unbound.startswith("[delivered]"), out_unbound
    assert len(handed_jobs) == 1
    unbound_job = handed_jobs[0]
    assert unbound_job.caller_session_id == "bus:openprogram"
    assert not db._session_dir(unbound_job.caller_session_id).exists()  # noqa: SLF001

    completed_unbound = jobs_store.update_job_status(
        unbound_job.parent_session_id,
        unbound_job.id,
        JobStatus.COMPLETED,
        result_text="done unbound",
    )
    assert completed_unbound is not None
    assert notices.is_outside_sender(completed_unbound.caller_session_id, completed_unbound.caller_msg_id) is True
    assert notices.qualifies(completed_unbound) is False
    assert notices.queue(completed_unbound) is False
    assert notices.watch(
        sender_session_id=completed_unbound.caller_session_id,
        target_session_id=coder_sid,
        target_head_id="u_c1",
        label="",
        agent_id="main",
        chain_messages=0,
        chain_generations=0,
        authority={},
    ) is False
    assert not db._session_dir(completed_unbound.caller_session_id).exists()  # noqa: SLF001

    # 2. Room board_post @coder wakeup (sets caller.session_id == "", harness == "room-<rid>")
    created_room = rooms.room_manage(
        action="create",
        caller=unbound_caller,
        name="Phantom Guard Room",
    )
    rid = str(created_room.get("room_id") or created_room["room"]["room_id"])
    rooms.room_manage(
        action="attach",
        caller=unbound_caller,
        room=rid,
        role="coder",
        session_id=coder_sid,
    )
    post_res = rooms.board_post(
        room=rid,
        text="@coder run check",
        caller=unbound_caller,
        sender_role="owner",
    )
    assert len(post_res["delivered"]) == 1
    assert len(handed_jobs) == 2
    room_job = handed_jobs[1]
    assert room_job.caller_session_id == f"bus:room-{rid}"
    assert not db._session_dir(room_job.caller_session_id).exists()  # noqa: SLF001

    completed_room_job = jobs_store.update_job_status(
        room_job.parent_session_id,
        room_job.id,
        JobStatus.COMPLETED,
        result_text="done room wakeup",
    )
    assert completed_room_job is not None
    assert notices.qualifies(completed_room_job) is False
    assert notices.queue(completed_room_job) is False
    assert not db._session_dir(room_job.caller_session_id).exists()  # noqa: SLF001

    # 3. CLI OUTSIDE_SENDER ("cli", "headless") also never materialises a "cli" dir on mirror
    cli_job = Job(
        id=mint_job_id(),
        parent_session_id=coder_sid,
        agent_id="main",
        caller_session_id=notices.OUTSIDE_SENDER[0],
        caller_msg_id=notices.OUTSIDE_SENDER[1],
        origin_turn_id=notices.OUTSIDE_SENDER[1],
        relation="linked",
        prompt="cli send",
        status=JobStatus.PENDING,
    )
    jobs_store.save_job(coder_sid, cli_job)
    jobs_store.update_job_status(coder_sid, cli_job.id, JobStatus.RUNNING)
    done_cli = jobs_store.update_job_status(coder_sid, cli_job.id, JobStatus.COMPLETED, result_text="ok")
    assert done_cli is not None
    assert notices.qualifies(done_cli) is False
    assert not db._session_dir("cli").exists()  # noqa: SLF001

    # 4. Real same-session background sub-agents and real cross-session sends STILL qualify and mirror
    sub_job = Job(
        id=mint_job_id(),
        parent_session_id=coder_sid,
        agent_id="main",
        caller_session_id=None,
        prompt="same-session subagent",
        wait=False,
        status=JobStatus.COMPLETED,
    )
    assert notices.qualifies(sub_job) is True

    real_peer_caller = bus.CallerContext(
        session_id=peer_sid,
        turn_id="u_p1",
        agent_id="main",
        harness="openprogram",
        authority={"authority_tier": "owner", "speaker_kind": "runtime", "speaker_id": "bus/peer"},
        local=True,
        source="contextvar",
    )
    out_peer = bus.bus_send(real_peer_caller, to=coder_sid, message="Real peer ping", wait_for_reply=False)
    assert out_peer.startswith("[delivered]"), out_peer
    peer_job = handed_jobs[2]
    done_peer = jobs_store.update_job_status(coder_sid, peer_job.id, JobStatus.COMPLETED, result_text="peer reply")
    assert done_peer is not None
    assert notices.qualifies(done_peer) is True
    assert jobs_store.load_job(peer_sid, peer_job.id) is not None


