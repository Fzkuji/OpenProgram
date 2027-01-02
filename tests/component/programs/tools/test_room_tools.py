"""Component tests for Multi-Agent Room ``@function`` tools, worktree isolation,
dynamic ``host_tools`` exposure, ``gateway_mcp`` room routing, and built-in orchestrator agents."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
from typing import Any

import pytest

import openprogram.programs.tools  # noqa: F401 — triggers built-in @function tool registration
from openprogram.programs._host.runtime import all_tools
from openprogram.runtime.agent_registry import builtin_agents, manager
from openprogram.runtime.conversation.peer_agents import (
    bus,
    remote_port,
    rooms,
    team_coordinator,
)
from openprogram.runtime.execution.run_control import binding as run_binding
from openprogram.runtime.harnesses import host_tools
from openprogram.state.store.project import work_board as wb_mod


@pytest.fixture
def isolated_room_tools_env(tmp_path, monkeypatch):
    """Component fixture with isolated session store, git repo, and real registered Room tools."""
    from openprogram.runtime.conversation.session_settings import knowledge
    from openprogram.runtime.jobs import notices, runner as runner_mod
    from openprogram.runtime.permissions import authority as auth_mod
    from openprogram.state.store.session.session_store import SessionStore

    monkeypatch.setattr(knowledge, "used_by", lambda _req: [])
    monkeypatch.setattr(knowledge, "section", lambda _cols: "")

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
    store.state_dir = state_dir  # type: ignore[attr-defined]

    yield store

    remote_port.unregister()
    remote_port.unregister_room_resolver()
    rooms.reset_rooms_cache()
    team_coordinator.reset_team_coordinators()
    wb_mod.close_work_boards()
    runner_mod.shutdown_runner()
    for thread in (runner._dispatcher_thread, runner._reconciler_thread, runner._budget_thread):
        thread.join()


def _init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@openprogram.local"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, capture_output=True)
    return repo_dir


def test_room_tools_registered_and_execute_with_worktree_isolation(isolated_room_tools_env, tmp_path):
    import asyncio
    from openprogram.programs.tools.agents.rooms.room_tools import (
        _board_post_impl,
        _board_read_impl,
        _room_manage_impl,
        _work_item_impl,
        room_manage as room_manage_tool,
    )

    db = isolated_room_tools_env
    repo_dir = _init_git_repo(tmp_path / "sample-repo")

    registered = {t.name: t for t in all_tools()}
    for name in ("room_manage", "board_post", "board_read", "work_item"):
        assert name in registered, f"{name} missing from @function registry"

    db.create_session("s_lead", "session-manager", title="Session Manager", source="web", work_dir=str(repo_dir))
    db.append_message("s_lead", {"id": "u1", "role": "user", "content": "orchestrate", "timestamp": 1, "predecessor": None})

    tok = run_binding._current_session_id.set("s_lead")
    try:
        # Execute directly through AgentTool.execute (the exact path native LLM tool dispatch uses)
        exec_res = asyncio.run(
            room_manage_tool.execute(
                "call_1",
                {"action": "create", "name": "Worktree Team", "goal": "Parallel isolated edits"},
                None,
                None,
            )
        )
        created_json = exec_res.content[0].text
        created = json.loads(created_json)
        rid = created["room_id"]
        assert created["lead_session_id"] == "s_lead"

        # Spawn @coder with real git worktree isolation
        spawned_json = _room_manage_impl(
            action="spawn",
            room=rid,
            role="coder",
            harness="codex",
            working_dir=str(repo_dir),
            isolation="worktree",
            brief="Implement parser in isolated worktree",
        )
        spawned = json.loads(spawned_json)
        wt_info = spawned["worktree"]
        assert wt_info is not None
        wt_path = Path(wt_info["worktree_path"])
        assert wt_path.is_dir()
        assert wt_path != repo_dir
        assert (wt_path / "README.md").is_file()
        assert spawned["member"]["workdir"] == str(wt_path)

        # Create, claim, and complete a work item via @function tool impl
        wi_created = json.loads(_work_item_impl(action="create", title="Add parser tests"))
        iid = wi_created["item"]["item_id"]
        wi_claimed = json.loads(_work_item_impl(action="claim", item_id=iid))
        assert wi_claimed["item"]["owner_role"] == "orchestrator"
        wi_done = json.loads(_work_item_impl(action="complete", item_id=iid, result="All parser tests green"))
        assert wi_done["item"]["status"] == "done"

        # Post and read via @function tools without repeating `room` (auto-bound from active caller session)
        posted = json.loads(_board_post_impl(text="@coder great progress, merge ready!"))
        assert posted["mentions"] == ["coder"]

        read_back = json.loads(_board_read_impl(since=0))
        assert len(read_back["messages"]) == 2

        # Clean error string returned on invalid action (never unhandled traceback)
        err_out = _room_manage_impl(action="nonexistent")
        assert err_out.startswith("[room_manage error]")
    finally:
        run_binding._current_session_id.reset(tok)


def test_host_tools_and_gateway_mcp_expose_and_dispatch_real_rooms(isolated_room_tools_env, monkeypatch):
    from openprogram.interfaces.server.routes import gateway_mcp

    db = isolated_room_tools_env
    tool_map = {t.name: t for t in all_tools()}
    monkeypatch.setattr(host_tools, "_tool", lambda name: tool_map.get(name))

    db.create_session("s_plain", "main", title="Plain Codex Chat", source="codex", harness="codex")
    db.append_message("s_plain", {"id": "u_p", "role": "user", "content": "hi", "timestamp": 1, "predecessor": None})

    def _req(sid: str, agent_id: str = "main") -> SimpleNamespace:
        return SimpleNamespace(
            session_id=sid,
            agent_id=agent_id,
            assistant_msg_id="msg_a1",
            branch_id="branch_main",
            job_id=None,
            tools_override=None,
            permission_mode="auto",
            permission_rules=None,
            source="web",
            authority_tier="owner",
            speaker_kind="owner",
            interaction="interactive",
        )

    # 1. Before joining a Room, s_plain sees BUS_TOOLS but NOT ROOM_TOOLS
    with host_tools.turn(_req("s_plain"), "codex", cancel_event=threading.Event(), execution_context={}) as access:
        assert access is not None
        before_names = {row["name"] for row in host_tools.listed(access.token)}
    assert set(host_tools.BUS_TOOLS) <= before_names
    assert not (set(host_tools.ROOM_TOOLS) & before_names)

    # 2. Orchestrator agents (planner / session-manager) always receive ROOM_TOOLS
    with host_tools.turn(_req("s_plain", agent_id="session-manager"), "codex", cancel_event=threading.Event(), execution_context={}) as access:
        assert access is not None
        orch_names = {row["name"] for row in host_tools.listed(access.token)}
    assert set(host_tools.ROOM_TOOLS) <= orch_names

    # 3. Create Room and attach s_plain via gateway_mcp static MCP dispatch -> s_plain now gets ROOM_TOOLS!
    db.create_session("s_mgr", "session-manager", title="Manager", source="web")
    mgr_tok = bus.mint_bus_token("s_mgr")
    create_raw = gateway_mcp._room_manage(
        action="create",
        title="MCP Bridge Room",
        bus_token=mgr_tok,
    )
    created = json.loads(create_raw)
    rid = created["room_id"]

    gateway_mcp._room_manage(
        action="attach",
        room=rid,
        role="coder",
        session="s_plain",
        bus_token=mgr_tok,
    )

    with host_tools.turn(_req("s_plain"), "codex", cancel_event=threading.Event(), execution_context={}) as access:
        assert access is not None
        after_names = {row["name"] for row in host_tools.listed(access.token)}
    assert set(host_tools.ROOM_TOOLS) <= after_names

    # gateway_mcp board_post / board_read / work_item round-trip with openprogram-sessions aliases
    post_raw = gateway_mcp._board_post(
        room=rid,
        message="@coder hello from static MCP!",
        bus_token=mgr_tok,
    )
    post_obj = json.loads(post_raw)
    assert post_obj["seq"] == 1
    assert post_obj["mentions"] == ["coder"]

    plain_tok = bus.mint_bus_token("s_plain")
    read_raw = gateway_mcp._board_read(room=rid, since=0, bus_token=plain_tok)
    read_obj = json.loads(read_raw)
    assert len(read_obj["messages"]) == 1
    assert read_obj["messages"][0]["text"] == "@coder hello from static MCP!"

    wi_raw = gateway_mcp._work_item(
        action="create",
        room=rid,
        title="Verify static MCP wiring",
        assignee="coder",
        bus_token=mgr_tok,
    )
    wi_obj = json.loads(wi_raw)
    assert wi_obj["item"]["owner_role"] == "coder"


def test_builtin_planner_and_session_manager_include_room_tools_and_known_fingerprints(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "_state_root", lambda: tmp_path)
    builtin_agents.create_builtin_agents(language="en")

    planner_en = manager.get("planner")
    sess_mgr_en = manager.get("session-manager")
    assert planner_en is not None and sess_mgr_en is not None

    room_tool_set = {"room_manage", "board_post", "board_read", "work_item"}
    assert room_tool_set <= set(planner_en.tools["allowed"])
    assert room_tool_set <= set(sess_mgr_en.tools["allowed"])
    assert planner_en.system_prompt == ""
    assert "room_manage" in sess_mgr_en.system_prompt
    assert "board_post" in sess_mgr_en.system_prompt

    # Both English and Chinese shipped records match _KNOWN_FINGERPRINTS so follow_language upgrades cleanly
    for aid in ("planner", "session-manager"):
        for lang in ("en", "zh"):
            fp = builtin_agents._fingerprint(builtin_agents._shipped_record(aid, lang))
            assert builtin_agents._KNOWN_FINGERPRINTS[aid].get(fp) == lang

    rewritten = builtin_agents.follow_language("zh")
    assert "planner" in rewritten and "session-manager" in rewritten
    sess_mgr_zh = manager.get("session-manager")
    assert sess_mgr_zh is not None
    assert "多智能体协作房间" in sess_mgr_zh.system_prompt
