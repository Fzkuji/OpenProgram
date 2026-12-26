"""A caller with less than the owner's access never acts with the owner's.

An API key, another scoped identity and any speaker the server does not know
are limited (``rbac.limited_access``). What they start runs with their own
authority (``caller.authority_of``), and what tells of the whole computer is
not answered to them. The owner's page, a paired device, a paired computer and
local agents with the gateway key go on as before.
"""
from __future__ import annotations

import ast
import asyncio
import functools
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server import server  # noqa: F401 - loaded before its parts
from openprogram.interfaces.server.rbac import (
    WS_ADMIN_ACTIONS,
    WS_CHANNEL_MANAGE_ACTIONS,
    authorize_ws_action,
    caller_tenant,
    limited_access,
)
from openprogram.interfaces.server.websocket_actions.index import MODULE_OF
from tests.component.agent.execution import test_agent_continuation_real as _real
from tests.component.providers.scripted_provider import ScriptedText
from tests.support.owner_client import OWNER_SCOPE, owner_client

real_agent_chat = _real.real_agent_chat  # a fixture

ROOT = Path(__file__).resolve().parents[3]
OWNER = OWNER_SCOPE["state"]["authority"]
KEY = {
    "speaker_kind": "api_key", "speaker_id": "key/1", "speaker_display": "A script",
    "principal_id": "user/script", "authority_tier": "paired", "interaction": "non-interactive",
    "role": "member", "scopes": ["ws:connect", "chat:read", "chat:write", "executions:read", "executions:write",
                                 "files:read", "files:write"],
    "workspace_id": "default",
}


class _WS:
    def __init__(self, authority: dict | None) -> None:
        self.scope = {"state": {"authority": authority} if authority else {}}
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


@pytest.fixture
def turn_authority(monkeypatch):
    """The authority the turn of a ``chat`` frame would be admitted with."""
    from openprogram.interfaces.server.websocket_actions.chat import turn
    from openprogram.runtime.conversation import surface_context

    monkeypatch.setattr(surface_context, "capture", lambda *args, **kwargs: None)
    server = SimpleNamespace(_parse_chat_input=lambda text: {"text": text},
                             _release_run_reservation=lambda *args: None)

    def admitted(authority: dict | None, **cmd) -> dict:
        request = SimpleNamespace(session_id="s", text="hello", cmd=cmd, surface_ref=None)
        return turn._capture_turn_inputs(server, _WS(authority), request, "m")[1]

    return admitted


def test_a_message_of_a_limited_key_runs_with_the_keys_authority(turn_authority):
    admitted = turn_authority(KEY)
    assert (admitted["speaker_kind"], admitted["authority_tier"], admitted["principal_id"]) == (
        "api_key", "paired", "user/script")
    # Only what a stored message holds: the key's scopes and workspace are the connection's.
    assert set(admitted) == set(OWNER)


def test_a_limited_key_is_answered_and_its_message_says_whose_it_is(real_agent_chat):
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    h = real_agent_chat
    h.provider.add_response(ScriptedText("the answer"))
    ws = _WS({**KEY, "session_ids": [h.session_id]})
    asyncio.run(handle_chat(ws, {"text": "hello", "session_id": h.session_id}))
    execution = next(frame for frame in ws.sent if frame["type"] == "chat_ack")["data"]["execution_id"]
    _real._wait(lambda: h.store.get_execution(execution).status.value == "completed"
                and not h.server._is_run_active(h.session_id))
    asked, answer = h.sessions.get_messages(h.session_id)
    assert (asked["speaker_kind"], asked["authority_tier"], asked["principal_id"]) == ("api_key", "paired", "user/script")
    assert answer["content"] == "the answer"


def test_a_message_of_the_owner_runs_as_the_owner(turn_authority):
    assert turn_authority(OWNER) == OWNER
    assert turn_authority(OWNER, interaction="non-interactive") == {**OWNER, "interaction": "non-interactive"}


def test_a_message_of_nobody_is_refused(turn_authority):
    from openprogram.interfaces.server.ws_errors import OperationError

    with pytest.raises(OperationError) as refused:
        turn_authority(None)
    assert refused.value.code == "unauthorized"


@pytest.mark.parametrize("as_owner, tier", [(False, "paired"), (True, "owner")])
def test_a_paired_computer_has_what_the_owner_gave_it(turn_authority, as_owner, tier):
    from openprogram.interfaces.server.remote_machines.mesh_bridge import _CaptureWS
    from openprogram.runtime.permissions.authority import release_mesh_peer, serve_mesh_peer

    sink = _CaptureWS(peer_node_id="n1", peer_permissions=("send_messages",)).scope["state"]["authority"]
    serving = serve_mesh_peer("n1", "Laptop", as_owner=as_owner)
    try:
        assert turn_authority(sink)["authority_tier"] == tier
    finally:
        release_mesh_peer(serving)


@pytest.mark.parametrize("authority, limited", [
    (OWNER, False), (KEY, True), ({**KEY, "scopes": ["*"], "authority_tier": "owner"}, True),
    ({**OWNER, "speaker_kind": "something new"}, True), (None, True),
])
def test_only_the_owner_has_the_owners_access(authority, limited):
    assert limited_access(_WS(authority).scope) is limited


# What a limited key may ask without naming a project or a conversation. An
# action added to ``websocket_actions/index.py`` is refused until it is
# sorted in ``rbac``; put it here only when it tells of no conversation, or
# its handler checks the run or the revision that it names.
UNNAMED = set("""
acknowledge_user_error changes_since chat client_language close_view execution.cancel execution.continue execution.fork
execution.pause execution.replay execution.retry execution.steer execution.step execution.wait.answer
execution.wait.decline get_running_sessions get_security_posture get_settings list_agents list_harnesses
list_models list_permission_presets list_user_errors mark_session_read mark_sessions_read private_chats_open reminder_shown
replay_frames review_agent_cancel review_agent_wait revision.approve revision.draft.create
revision.draft.discard revision.draft.get revision.draft.replace revision.publish revision.validate
set_window_hidden subscribe_sessions
""".split())


def _answered(monkeypatch, authority: dict, cmds: list[dict]) -> set[str]:
    """The actions of ``cmds`` that reach their handler; the others are answered ``forbidden``."""
    from openprogram.interfaces.server.server_runtime import websocket_dispatch

    reached: set[str] = set()

    async def handle(_ws, cmd):
        reached.add(cmd["action"])

    monkeypatch.setattr(websocket_dispatch.state, "_handle_ws_command", handle)

    async def send_all() -> None:
        for cmd in cmds:
            ws = _WS(authority)
            await websocket_dispatch._run_command(ws, cmd)
            assert (cmd["action"] in reached) != bool(ws.sent and ws.sent[0]["error"] == "forbidden"), cmd

    asyncio.run(send_all())
    return reached


def test_every_action_is_refused_to_a_limited_key_that_names_nothing(monkeypatch):
    every = [{"action": action} for action in MODULE_OF]
    assert _answered(monkeypatch, KEY, every) == UNNAMED
    assert _answered(monkeypatch, OWNER, every) == set(MODULE_OF)
    # A key with every scope also changes settings and channels, but is told no more.
    full = _answered(monkeypatch, {**KEY, "scopes": ["*"]}, every)
    assert full - UNNAMED <= WS_ADMIN_ACTIONS | WS_CHANNEL_MANAGE_ACTIONS
    assert "clear_sessions" not in full


@pytest.mark.parametrize("cmd, allowed", [
    ({"action": "list_sessions", "project_id": "default"}, True),
    ({"action": "search_messages", "project_id": "default", "query": "x"}, True),
    ({"action": "list_project_sessions", "project_id": "default"}, True),
    ({"action": "list_sessions", "project_id": "somebody-elses"}, False),
    # A name that the action does not look at narrows nothing.
    ({"action": "list_sessions", "session_id": "s"}, False),
    ({"action": "list_sessions", "workspace_id": "default"}, False),
    ({"action": "search_messages", "session_id": "s", "query": "x"}, False),
    ({"action": "list_projects", "session_id": "s"}, False),
    ({"action": "stats", "session_id": "s"}, False),
    ({"action": "archive_stale_sessions", "current_session_id": "s"}, False),
    ({"action": "list_worktrees", "session_id": "s"}, True),
    ({"action": "list_worktrees", "session_id": "s", "scope": "all"}, False),
    ({"action": "git_folder_status", "path": "/", "session_id": "s"}, False),
    ({"action": "list_security_audit_events", "session_id": "s"}, True),
    ({"action": "load_session", "session_id": "s"}, True),
    # The answer goes into a turn that runs as the owner.
    ({"action": "follow_up_answer", "session_id": "s", "answer": "yes"}, False),
    ({"action": "merge_branches", "session_id": "s", "sub_sessions": ["s"], "message": "Run it."}, False),
    # A pull request is opened in the worktree that was looked up, or else in the folder of the frame.
    ({"action": "git_create_pr", "worktree_id": "w", "verified": True}, True),
    ({"action": "git_create_pr", "worktree_id": "w", "path": "/"}, False),
    # The owner's sign-in at GitHub, answers the owner asked for, and a question outside every turn.
    *(({"action": action, "session_id": "s", "project_id": "default", "worktree_id": "w", "message_id": "m"}, False)
      for action in sorted(MODULE_OF) if action.startswith(("git_pull_request", "git_folder", "git_switch", "git_create_w"))
      or action in ("compare_retry", "compare_stop", "compare_take", "side_question")),
])
def test_a_limited_key_gets_what_it_names(monkeypatch, cmd, allowed):
    from openprogram.state.worktree import manager

    monkeypatch.setattr("openprogram.state.store.project.project_for_session", lambda _sid: None)
    monkeypatch.setattr(manager.get_manager(), "get_worktree", lambda _id: SimpleNamespace(parent_session="s"))
    assert authorize_ws_action(_WS(KEY).scope, cmd["action"], cmd=cmd)[0] is allowed
    assert authorize_ws_action(_WS(OWNER).scope, cmd["action"], cmd=cmd)[0] is True


@pytest.mark.parametrize("authority, told", [(OWNER, True), (KEY, False)])
def test_moving_a_conversation_tells_a_limited_key_of_no_other_project(monkeypatch, authority, told):
    from openprogram.interfaces.server.websocket_actions import project

    monkeypatch.setattr(project, "_move_session_to_project", lambda *_ids: (True, None, "default", "n"))
    monkeypatch.setattr(project, "_projects_changed", lambda *_ids: None)
    monkeypatch.setattr(project, "_projects_snapshot", lambda *_a, **_k: {"projects": [{"id": "theirs"}], "status": "x"})
    ws = _WS(authority)
    asyncio.run(project.handle_move_session_to_project(ws, {"session_id": "s", "project_id": "default"}))
    assert [frame["type"] for frame in ws.sent] == ["session_moved", *(["projects_list"] if told else [])]


def test_a_job_is_answered_as_its_conversation_is(monkeypatch):
    from openprogram.runtime import jobs

    job = SimpleNamespace(parent_session_id="mine")
    monkeypatch.setattr(jobs, "get_runner", lambda: SimpleNamespace(get_job=lambda _id: job))
    monkeypatch.setattr("openprogram.state.store.project.project_for_session", lambda sid: None if sid == "mine"
                        else SimpleNamespace(id="other", is_default=False))
    scope, cmd = _WS(KEY).scope, {"action": "get_job", "job_id": "j"}
    assert authorize_ws_action(scope, "get_job", cmd=cmd) == (True, None)
    job.parent_session_id = "theirs"
    assert authorize_ws_action(scope, "get_job", cmd=cmd)[0] is False


def test_a_paired_computer_still_lists_and_searches():
    from openprogram.interfaces.server.remote_machines.mesh_bridge import _CaptureWS

    scope = _CaptureWS(peer_node_id="n1", peer_permissions=("read_projects",)).scope
    for action in ("list_projects", "search_messages", "get_running_sessions"):
        assert authorize_ws_action(scope, action, cmd={"action": action}) == (True, None)


def test_live_frames_reach_the_owner_and_the_workspace_they_are_of():
    from openprogram.interfaces.server.server_runtime.broadcasts import _ws_allows_broadcast

    unbound = {**KEY, "workspace_id": None}
    bound = _WS(unbound)
    bound.scope["state"]["session_id"] = "s"
    for ws, session_id, workspace, heard in (
        (_WS(OWNER), "s", "other", True), (_WS(KEY), "s", "default", True), (_WS(KEY), "s", "other", False),
        (_WS(unbound), "s", "default", False), (bound, "s", "default", True), (bound, "t", "default", False),
        (_WS(None), "s", "default", False), (SimpleNamespace(), "s", "default", False),
    ):
        assert _ws_allows_broadcast(ws, {}, session_id, workspace) is heard, (ws, session_id, workspace)


def test_routes_tell_the_owner_from_a_tenant_in_one_way():
    assert caller_tenant(OWNER) == ("default", None, True, OWNER["principal_id"])
    assert caller_tenant({**KEY, "workspace_id": " ws ", "org_id": "org"}) == ("ws", "org", False, "user/script")
    assert caller_tenant({**KEY, "scopes": ["*"]})[2] is True
    assert caller_tenant({**OWNER, "speaker_kind": "something new"})[2] is False
    assert caller_tenant(None)[2] is False


def test_a_limited_key_changes_nothing_the_owners_turns_go_by(monkeypatch):
    """Each of these is reached with the scope its route asks for, in a conversation the key may write in."""
    from openprogram.interfaces.server.routes import projects
    from openprogram.interfaces.server.routes.execution import limit_continuation, research
    from openprogram.runtime.context.prompt_assembly import project_rules

    monkeypatch.setattr("openprogram.state.store.project.project_for_session", lambda _sid: None)
    monkeypatch.setattr(project_rules, "available", lambda _folder: pytest.fail("read for a limited caller"))
    app = FastAPI()
    for routes in (limit_continuation, research, projects):
        routes.register(app)

    async def asked(scope, receive, send):
        scope["state"] = _WS({**KEY, "scopes": [*KEY["scopes"], "projects:read", "projects:write"]}).scope["state"]
        await app(scope, receive, send)

    client = TestClient(asked)
    assert client.get("/api/sessions/s/research").status_code == 200
    for path, body in (("/api/sessions/s/limit-continuation", {"action": "schedule"}),
                       ("/api/sessions/s/research/r", {"action": "cancel"}),
                       ("/api/projects/default/rule-files", {"path": ".cursorrules", "used": True})):
        assert client.post(path, json=body).status_code == 403, path


@pytest.mark.parametrize("authority, reads", [(OWNER, True), (KEY, False)])
def test_a_file_of_this_computer_is_read_only_for_its_owner(monkeypatch, authority, reads):
    """A message can name any path; for a conversation on another machine the file there is kept with it."""
    from openprogram.interfaces.server.websocket_actions.chat import attachments, turn, turn_request
    from openprogram.state.messages.attachment_markers import format_marker

    seen = []
    monkeypatch.setattr(attachments, "files_of_this_computer", lambda _sid, text: seen.append(text) or text)
    monkeypatch.setattr(turn, "files_of_this_computer", attachments.files_of_this_computer, raising=False)
    text = f"read {format_marker('a.txt', '/home/a.txt', 4)}"

    async def send() -> None:
        request = await turn_request._parse_chat_command(_WS(authority), {"text": text, "session_id": "s"})
        await turn._persist_turn_attachments(server, request, "m")

    asyncio.run(send())
    assert bool(seen) is reads
    seen.clear()
    attachments._persist_attachments("s", [], text, named_here=reads)
    assert bool(seen) is reads


def _conversations_of_two_projects(tmp_path) -> str:
    """One conversation in the home project and one in another, whose id is returned."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.project import project_store

    folder = tmp_path / "other"
    folder.mkdir()
    other = project_store.resolve_project(str(folder)).id
    default_db().create_session("in-home", "main", title="Talk at home")
    default_db().create_session("in-other", "main", title="Talk in the other", project_id=other)
    return other


def test_a_limited_key_is_told_of_the_project_it_names_and_no_other(tmp_path):
    from openprogram.interfaces.server.websocket_actions.session.listing import handle_list_sessions

    other = _conversations_of_two_projects(tmp_path)

    def listed(workspace: str) -> dict:
        ws = _WS({**KEY, "workspace_id": workspace})
        asyncio.run(handle_list_sessions(ws, {"action": "list_sessions", "project_id": workspace}))
        return ws.sent[0]

    assert listed("no-such-project")["data"] == []
    home = listed("default")
    assert "in-home" in {row["id"] for row in home["data"]} and "in-other" not in {row["id"] for row in home["data"]}
    assert other not in json.dumps(home)
    assert {"counts", "total_active", "archived_count"}.isdisjoint(home)

    owner = _WS(OWNER)
    asyncio.run(handle_list_sessions(owner, {"action": "list_sessions", "project_id": "default"}))
    assert owner.sent[0]["counts"]["projects"][other] == 1


def test_a_search_in_a_project_that_does_not_exist_finds_nothing(tmp_path):
    from openprogram.interfaces.server.websocket_actions.session.search import handle_search_messages

    _conversations_of_two_projects(tmp_path)

    def found(authority: dict, **where) -> list[dict]:
        ws = _WS(authority)
        asyncio.run(handle_search_messages(ws, {"query": "Talk", "include_titles": True, "group_by_session": True, **where}))
        return ws.sent[-1]["data"]["results"]

    assert found(OWNER), "the search itself finds them"
    assert found({**KEY, "workspace_id": "no-such-project"}, project_id="no-such-project") == []


@pytest.mark.parametrize("route", ["/api/file-raw", "/api/file-read"])
def test_a_project_named_beside_a_path_opens_nothing_for_a_limited_key(tmp_path, monkeypatch, route):
    """A route that does not look in the project it is told of reads the path as it does without one."""
    from openprogram.interfaces.server.routes.files import file_search, limited_callers
    from openprogram.state import attachments

    other = _conversations_of_two_projects(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    private = home / "diary.txt"
    private.write_text("private words", encoding="utf-8")
    # The owner reads it there: a conversation without a project has the home folder.
    monkeypatch.setattr(attachments, "readable_roots", lambda *_args, **_kwargs: [home])
    monkeypatch.setattr(limited_callers, "_roots", lambda _session_id: [])
    app = FastAPI()
    file_search.register(app)

    async def as_key(scope, receive, send):
        scope.setdefault("state", {})["authority"] = {**KEY, "scopes": ["*"]}
        await app(scope, receive, send)

    assert TestClient(app).get(route, params={"path": str(private), "session_id": "in-home"}).status_code == 200
    client = TestClient(as_key)
    for named in ({}, {"project_id": other}):
        answer = client.get(route, params={"path": str(private), "session_id": "in-home", **named})
        assert answer.status_code == 403 and "private words" not in answer.text


@pytest.mark.parametrize("authority", [OWNER, KEY])
def test_an_edit_over_http_says_whether_the_owner_sent_it(monkeypatch, authority):
    from openprogram.interfaces.server.routes import chat_branches

    seen = []
    monkeypatch.setattr(chat_branches, "_fork_user_turn_and_run", lambda *_a, **fork: seen.append(fork["from_owner"]) or {})
    request = Request({"type": "http", "headers": [], **_WS(authority).scope})
    asyncio.run(chat_branches._fork_once(request, {}, "s", "m"))
    assert seen == [authority is OWNER]


def test_a_limited_caller_runs_no_function():
    from openprogram.interfaces.server.routes.chat import run_agent_method_call

    refused = run_agent_method_call("bash", {"command": "ls"}, None, authority=KEY)
    assert (refused["code"], refused["status_code"]) == ("forbidden", 403)


def test_a_limited_caller_runs_no_command_that_acts_here(monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat import turn_local_command

    ran = []
    command = SimpleNamespace(command_name="references", kind="local", raw_args="add x / --writable",
                              local_handler=lambda _context, args: ran.append(args) or {"text": "added"})
    monkeypatch.setattr(turn_local_command, "_resolve_local_command", lambda _text, _sid: command)

    def send(authority: dict) -> dict:
        ws = _WS(authority)
        request = SimpleNamespace(session_id="s", text="/references", surface_ref=None, side_branch_id=None)
        assert asyncio.run(turn_local_command._run_local_command(ws, request)) is False
        return ws.sent[0]["data"]

    assert send(KEY)["code"] == "forbidden" and ran == []
    assert send(OWNER)["content"] == "added" and len(ran) == 1


def test_only_the_owners_tier_schedules_a_task(monkeypatch):
    from openprogram.interfaces.server.routes.execution import scheduler
    from openprogram.runtime.scheduler import service

    created = []
    monkeypatch.setattr(service, "create_task", lambda **fields: created.append(fields))
    app = FastAPI()
    scheduler.register(app)

    async def asked(scope, receive, send):
        scope["state"] = _WS({**KEY, "scopes": ["*"]}).scope["state"]
        await app(scope, receive, send)

    assert TestClient(asked).post("/api/scheduler/tasks", json={"title": "x"}).status_code == 403
    assert created == []
    assert scheduler._may_schedule(_WS(OWNER)) is True


def test_a_local_agent_with_the_gateway_key_reaches_the_app_without_an_authority(tmp_path, monkeypatch):
    """The model APIs and ``/gateway/mcp`` take the owner for it themselves; ``authority_of`` would refuse it."""
    from openprogram.models.gateway.keys import gateway_key

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    app, seen = FastAPI(), []

    @app.get("/gateway/probe")
    def probe(request: Request):
        seen.append(request.scope["state"].get("authority"))
        return {}

    client = owner_client(app)
    client.headers.pop("Authorization")
    assert client.get("/gateway/probe", headers={"Authorization": f"Bearer {gateway_key()}"}).status_code == 200
    assert seen == [None]


# -- who fetches the owner without being asked by them -----------------------

S = "interfaces/server"
#: Why each file takes the owner's authority. A request path takes
#: ``caller.authority_of`` instead.
TAKES_THE_OWNER = {
    "runtime/permissions/authority.py": "defines it",
    "runtime/scheduler/service.py": "tasks run inside the process",
    "runtime/conversation/always_on/runtime.py": "check-ins run inside the process",
    "runtime/conversation/turn_admission/owner_turn.py": "default of an owner turn",
    "programs/tools/planning/goal/chat.py": "default of a Goal's own turns",
    "programs/applications/live_control/jobs.py": "what the owner asks for in Live Control",
    "programs/applications/live_control/direct_tools.py": "non-interactive tools behind the local owner check",
    "programs/applications/live_control/history.py": "what the owner said to Live Control",
    "interfaces/cli/print_mode/print_turn.py": "the CLI is the owner's",
    "interfaces/cli/repl/turn.py": "the CLI is the owner's",
    "interfaces/acp/server.py": "an editor of the owner starts it",
    f"{S}/caller.py": "a paired computer that may act as the owner",
    f"{S}/owner_auth.py": "makes the owner's sign-in",
    f"{S}/server.py": "a turn a paired computer sends",
    f"{S}/routes/chat.py": "default of a run started inside the process",
    f"{S}/routes/chat_branches.py": "default of a fork started inside the process",
    f"{S}/routes/execution/scheduler.py": "a task runs as the owner; only the owner's tier makes one",
    f"{S}/routes/gateway_mcp.py": "local agents with the gateway key",
    f"{S}/routes/anthropic_compatible.py": "local agents with the gateway key",
    f"{S}/routes/openai_compatible.py": "local agents with the gateway key",
}
#: The calls that start something and leave out whose authority it has.
NAMES_NOBODY = {
    ("interfaces/cli/repl/handlers.py", "start_from_controls"): "the CLI is the owner's",
    ("programs/tools/planning/goal/standing.py", "start_from_controls"): "a standing Goal wakes by itself",
    ("programs/_host/ui/host_calls.py", "start_owner_turn"): "an application the owner opened, without tools",
    ("runtime/scheduler/reminders.py", "start_owner_turn_when_free"): "a reminder of the owner comes due",
    ("programs/tools/planning/work_board/runs.py", "start_owner_turn"):
        "the board starts what the owner released; a task of a limited caller waits for them",
    ("programs/tools/planning/work_board/runs.py", "start_owner_turn_when_free"): "news for the owner's coordinator",
    (f"{S}/routes/settings/versions.py", "start_owner_turn"): "the route lets in the owner alone",
    # In ``**options``:
    ("programs/applications/live_control/jobs.py", "start_owner_turn_when_free"): "passes the non-interactive owner",
    ("runtime/conversation/turn_admission/owner_turn.py", "start_owner_turn"): "passes on what its caller said",
    (f"{S}/routes/chat.py", "start_from_controls"): "passes on what its caller said",
}
#: Function: the argument that names its caller.
STARTS = {"start_owner_turn": "authority", "start_owner_turn_when_free": "authority",
          "start_from_controls": "trusted_actor", "run_agent_method_call": "authority"}


@functools.cache
def _sources():
    package, found = ROOT / "openprogram", []
    for path in sorted(package.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "local_owner_authority" in text or any(name in text for name in STARTS):
            found.append((path.relative_to(package).as_posix(), ast.parse(text)))
    return found


def test_no_other_file_takes_the_owners_authority():
    found = {path for path, tree in _sources() for node in ast.walk(tree)
             if isinstance(node, (ast.Name, ast.Attribute, ast.FunctionDef))
             and "local_owner_authority" in (getattr(node, "id", ""), getattr(node, "attr", ""), getattr(node, "name", ""))}
    assert found == set(TAKES_THE_OWNER)


def test_no_other_call_leaves_out_whose_turn_it_is():
    found = set()
    for path, tree in _sources():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name in STARTS and STARTS[name] not in {keyword.arg for keyword in node.keywords}:
                found.add((path, name))
    assert found == set(NAMES_NOBODY)
