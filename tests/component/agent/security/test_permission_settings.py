"""Persistent permission settings, scope, and per-operation behavior."""
import asyncio
import json

import pytest

from openprogram.runtime.permissions.authority import local_owner_authority, owner_authority
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
from openprogram.runtime.permissions import permission_state, update_permission, PermissionUpdateError
from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.state.store.session.session_store import SessionStore

@pytest.fixture
def permissions(tmp_path, monkeypatch):
    db = SessionStore(tmp_path / "sessions")
    db.create_session("one", "main", permission_mode="ask")
    db.create_session("two", "main", permission_mode="ask")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    return db, local_owner_authority()

def test_version_persistence_and_conflict(permissions):
    db, actor = permissions
    assert update_permission("one", "bypass", 0, actor)["version"] == 1
    assert permission_state("one", db=SessionStore(db.root_path))["mode"] == "bypass"
    with pytest.raises(PermissionUpdateError, match="version_conflict"):
        update_permission("one", "ask", 0, actor)
    assert permission_state("one")["mode"] == "bypass"
    assert permission_state("two")["version"] == 0

@pytest.mark.parametrize("mode,version", [("invalid", 0), ("bypass", True), ("bypass", -1)])
def test_invalid_update_does_not_write(permissions, mode, version):
    with pytest.raises(PermissionUpdateError):
        update_permission("one", mode, version, permissions[1])
    assert permission_state("one")["version"] == 0

def test_call_snapshot_and_next_call_refresh(permissions):
    db, actor = permissions
    calls = []
    async def execute(*args):
        calls.append(args[0])
        return AgentToolResult(content=[], details={})
    request = TurnRequest(session_id="one", user_text="test", agent_id="main", source="web",
        permission_mode="ask", **actor)
    tool = wrap_with_approval(AgentTool(name="bash", label="bash", description="test",
        parameters={"type":"object"}, execute=execute), request, lambda event: None)
    assert tool._interaction_manifest("ask", {"command":"make test"}) is not None
    update_permission("one", "bypass", 0, actor)
    assert tool._interaction_manifest("allowed", {"command":"make test"}) is None
    update_permission("one", "ask", 1, actor)
    result = asyncio.run(tool.execute("allowed", {"command":"make test"}, None, None))
    assert result.details["reason_code"] == "PERMISSION_REVIEW_STALE"
    assert calls == []
    assert tool._interaction_manifest("next", {"command":"make test"}) is not None
    assert request.permission_mode == "ask"

@pytest.mark.parametrize("isolation", ["host", "os_sandbox", "container"])
def test_code_approval_reports_the_execution_computers_isolation(permissions, monkeypatch, isolation):
    from openprogram.runtime.execution.waits import shown_request

    monkeypatch.setattr("openprogram.host.sandbox.code_isolation", lambda: isolation)
    request = TurnRequest(session_id="one", user_text="test", agent_id="main", source="web",
                          permission_mode="ask", **permissions[1])

    async def execute(*args):
        raise AssertionError("Asking must not execute the code")

    tool = wrap_with_approval(AgentTool(name="ptc_execute", label="", description="",
        parameters={"type": "object"}, execute=execute), request, lambda event: None)
    manifest = tool._interaction_manifest("ask", {"code": "return 1"})
    # A replay on a different computer still describes the computer that asked.
    monkeypatch.setattr("openprogram.host.sandbox.code_isolation",
                        lambda: "os_sandbox" if isolation == "host" else "host")
    card = shown_request(manifest["kind"], manifest["request_metadata"])
    assert ("without a sandbox" in card["reason"]) is (isolation == "host")
    assert ("沙箱隔离" in card["reason_zh"]) is (isolation == "host")
    assert "return 1" in card["detail"]

@pytest.mark.parametrize("source,session,other_owner", [("agent_spawn", "one", False), ("web", "two", False), ("web", "one", True)])
def test_no_cross_source_session_or_principal_override(permissions, source, session, other_owner):
    from openprogram.runtime.permissions import current_permission_request
    actor = permissions[1]
    update_permission("one", "bypass", 0, actor)
    if other_owner: actor = owner_authority("owner/install/9999999999999999")
    req = TurnRequest(session_id=session, user_text="test", agent_id="main", source=source,
        permission_mode="ask", **actor)
    assert current_permission_request(req).permission_mode == "ask"

def test_authenticated_ws_update_and_scope(permissions, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.permissions import handle_set_permission
    monkeypatch.setattr("openprogram.interfaces.server.server._broadcast", lambda frame: None)
    async def reconcile(sid): pass
    monkeypatch.setattr("openprogram.runtime.permissions.reconcile_permission_waits", reconcile)
    class WS:
        scope = {"state": {"authority": {**permissions[1], "session_ids": ["one"]}}}
        frames = []
        async def send_text(self, value): self.frames.append(json.loads(value))
    ws = WS()
    asyncio.run(handle_set_permission(ws, {"session_id":"one", "mode":"bypass", "expected_version":0}))
    assert ws.frames[-1]["data"]["version"] == 1
    asyncio.run(handle_set_permission(ws, {"session_id":"two", "mode":"bypass", "expected_version":0}))
    assert ws.frames[-1]["data"]["error"] == "permission_scope_denied"
    assert permission_state("two")["version"] == 0


def test_plan_switch_restricts_pending_write_and_can_leave_plan(permissions, monkeypatch):
    import openprogram.programs as programs
    monkeypatch.setattr(programs, "_unsafe_in_for", lambda name: {"plan"} if name == "write" else set())
    actor = permissions[1]
    calls = []
    async def execute(*args):
        calls.append(args[0])
        return AgentToolResult(content=[], details={})
    req = TurnRequest(session_id="one", user_text="test", agent_id="main", source="web", permission_mode="bypass", **actor)
    tool = wrap_with_approval(AgentTool(name="write", label="write", description="test", parameters={"type":"object"}, execute=execute), req, lambda event: None)
    update_permission("one", "plan", 0, actor)
    denied = asyncio.run(tool.execute("denied", {"path":"/tmp/plan-test"}, None, None))
    assert denied.details["reason_code"] == "PLAN_MODE_DENY"
    update_permission("one", "bypass", 1, actor)
    asyncio.run(tool.execute("allowed", {"path":"/tmp/plan-test"}, None, None))
    assert calls == ["allowed"]


def test_first_message_retains_draft_permission_without_ghost_session(permissions):
    from openprogram.runtime.conversation.session_settings.session_config import save_session_run_config
    result = save_session_run_config("new-draft", agent_id="main", permission_mode="bypass")
    assert result.permission_mode == "bypass"
    assert permissions[0].get_session("new-draft") is None


def test_reading_inherited_mode_does_not_pin_project_default(permissions, monkeypatch):
    import openprogram.runtime.conversation.session_settings.session_config as config
    db, actor = permissions
    db.create_session("inherited", "main")
    defaults = {"permission_mode": "bypass"}
    monkeypatch.setattr(config, "project_defaults", lambda sid: defaults)
    assert permission_state("inherited")["mode"] == "bypass"
    config.save_session_run_config("inherited", agent_id="main", permission_mode="inherit")
    assert db.get_session("inherited").get("permission_mode") is None
    defaults["permission_mode"] = "ask"
    assert permission_state("inherited")["mode"] == "ask"
    update_permission("inherited", "bypass", 0, actor)
    assert permission_state("inherited")["mode"] == "bypass"


@pytest.mark.parametrize("name", ["memory_search", "memory_get"])
@pytest.mark.parametrize("denied", [False, True])
def test_inner_memory_reads_need_no_interactive_approval(permissions, name, denied):
    from openprogram.runtime.permissions.modes import PermissionRules
    calls = []
    async def execute(*args):
        calls.append(name)
        return AgentToolResult(content=[], details={})
    actor = {**permissions[1], "interaction": "non-interactive", "speaker_kind": "runtime"}
    req = TurnRequest(session_id="one", user_text="read weekly memory", agent_id="main",
                      source="web", permission_mode="ask", **actor)
    req.permission_rules = PermissionRules(deny=[name] if denied else [])
    tool = wrap_with_approval(AgentTool(name=name, label=name, description="Read memory",
        parameters={"type":"object"}, execute=execute), req, lambda event: None, _live=False)
    result = asyncio.run(tool.execute("read-memory", {}, None, None))
    assert calls == ([] if denied else [name]), result

def test_spawn_snapshot_of_a_web_owner_is_valid_job_input(permissions, monkeypatch):
    from types import SimpleNamespace
    from openprogram.runtime.jobs.input import JobAgentInputV1
    from openprogram.runtime.jobs.types import Job
    from openprogram.runtime.permissions.approvals.lifecycle import spawn_permission_snapshot
    from openprogram.runtime.permissions.modes import PermissionRules
    actor = permissions[1]
    monkeypatch.setattr("openprogram.runtime.execution.run_control.get_current_execution_id", lambda: "exec-parent")
    monkeypatch.setattr("openprogram.runtime.execution.run_control.get_current_session_id", lambda: "one")
    monkeypatch.setattr("openprogram.runtime.permissions.rule.load_merged_rules",
        lambda session_id: PermissionRules(allow=["bash(git status)"]))
    parent = SimpleNamespace(execution_id="exec-parent", session_id="one",
        status=SimpleNamespace(value="running"), current_attempt_id="attempt-1")
    request = {"session_id": "one", "user_text": "go", "agent_id": "main", "source": "web",
        "permission_mode": "ask", **actor}
    store = SimpleNamespace(get_job_agent_input=lambda execution_id: None,
        get_agent_turn_input=lambda execution_id: {"kind": "chat", "request": request})
    child = Job(id="job-child", parent_session_id="one", prompt="check", agent_id="main",
        subject="check", description="check", context_mode="clean", source="agent_spawn",
        caller_msg_id="msg-1", caller_session_id="one", **actor)
    snapshot = spawn_permission_snapshot(store, parent, child)
    assert snapshot == {"mode": "ask", "rules": {"allow": ["bash(git status)"], "deny": [], "ask": []}}
    turn = JobAgentInputV1.from_job(child, permission_snapshot=snapshot).to_turn_request()
    assert turn.permission_rules == PermissionRules(allow=["bash(git status)"])


def test_antigravity_external_permission_preset_in_set_permission(permissions, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.permissions import handle_set_permission
    from openprogram.runtime.harnesses.antigravity import client

    db, actor = permissions
    db.create_session("ag-app", "main", permission_mode="bypass", harness="antigravity")
    db.create_session(
        "ag-agy", "main", permission_mode="bypass", harness="antigravity",
        harness_threads={"antigravity-harness": {"main": {"thread_id": "t1", "via": "agy"}}},
    )
    refresh_calls = []

    def fake_preset(*, refresh: bool = False):
        refresh_calls.append(refresh)
        return "AGENT_PERMISSION_PRESET_TURBO"

    monkeypatch.setattr("openprogram.interfaces.server.server._broadcast", lambda frame: None)
    monkeypatch.setattr(client, "permission_preset", fake_preset)

    class WS:
        scope = {"state": {"authority": {**actor}}}
        def __init__(self):
            self.frames = []
        async def send_text(self, value):
            self.frames.append(json.loads(value))

    ws = WS()
    asyncio.run(handle_set_permission(ws, {"session_id": "one", "request_id": "r1"}))
    assert "external_permission_preset" not in ws.frames[-1]["data"]
    assert refresh_calls == []

    asyncio.run(handle_set_permission(ws, {"session_id": "ag-app", "request_id": "r2"}))
    assert ws.frames[-1]["data"]["external_permission_preset"] == "turbo"
    assert refresh_calls == [False]

    asyncio.run(handle_set_permission(ws, {"session_id": "ag-app", "request_id": "r2b", "refresh": True}))
    assert ws.frames[-1]["data"]["external_permission_preset"] == "turbo"
    assert refresh_calls == [False, True]

    asyncio.run(handle_set_permission(ws, {"session_id": "ag-agy", "request_id": "r3"}))
    assert ws.frames[-1]["data"]["external_permission_preset"] is None

    asyncio.run(handle_set_permission(ws, {"session_id": "unsent-ag", "harness": "antigravity", "request_id": "r4"}))
    assert ws.frames[-1]["data"]["error"] == "session_not_found"
    assert ws.frames[-1]["data"]["external_permission_preset"] == "turbo"
    assert refresh_calls == [False, True, False]


def test_config_cache_and_session_extra_fields(tmp_path, monkeypatch):
    from openprogram.state.user import config as cfg_mod
    from openprogram.state.store.session.session_store import SessionStore

    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(cfg_mod, "get_config_path", lambda: cfg_path)
    cfg_mod.clear_config_cache()

    assert cfg_mod.read_config() == {}
    cfg_mod.write_config({"alpha": 1, "nested": {"k": "v"}})
    d1 = cfg_mod.read_config()
    d1["nested"]["k"] = "mutated"
    d2 = cfg_mod.read_config()
    assert d2 == {"alpha": 1, "nested": {"k": "v"}}
    assert cfg_mod.read_config_value("alpha") == 1

    cfg_mod.update_config(lambda c: c.__setitem__("beta", 2))
    assert cfg_mod.read_config()["beta"] == 2
    cfg_mod.clear_config_cache()

    store = SessionStore(tmp_path / "sessions")
    store.create_session("s-extra", "main", harness="antigravity", harness_agent="default")
    row = store.get_session("s-extra")
    assert row["harness"] == "antigravity"
    assert row["harness_agent"] == "default"
    assert row["extra_meta"]["harness"] == "antigravity"


# ---- what one permission answer reads ---------------------------------

def _owner_turn(actor, **fields):
    return TurnRequest(session_id="one", user_text="test", agent_id="main", source="web",
                       permission_mode="ask", **actor, **fields)


@pytest.mark.parametrize("named_branch", [False, True])
def test_one_answer_reads_the_session_once_and_no_unrelated_setting(permissions, monkeypatch, named_branch):
    import openprogram.runtime.conversation.session_settings.session_config as config
    from openprogram.runtime.permissions import current_permission_request

    db, actor = permissions
    db.append_message("one", {"id": "m", "role": "user", "content": "hi", "predecessor": "ROOT"})
    db.update_session("one", permission_rules={"deny": ["bash(rm*)"]})
    branch = db.get_session("one")["active_branch_id"]
    assert branch
    read = []
    get_session = SessionStore.get_session
    monkeypatch.setattr(SessionStore, "get_session", lambda self, sid: read.append(sid) or get_session(self, sid))
    for name in ("_agent_settings", "_global_settings"):
        monkeypatch.setattr(config, name, lambda *_: pytest.fail("a fallback was looked up"))
    request = _owner_turn(actor, **({"branch_id": branch} if named_branch else {}))
    assert current_permission_request(request).permission_rules.deny == ["bash(rm*)"]
    assert read == ["one"]


@pytest.mark.parametrize("named_branch", [False, True])
def test_a_change_by_another_process_decides_the_next_answer(permissions, named_branch):
    from openprogram.runtime.permissions import current_permission_request

    db, actor = permissions
    db.append_message("one", {"id": "m", "role": "user", "content": "hi", "predecessor": "ROOT"})
    fields = {"branch_id": db.get_session("one")["active_branch_id"]} if named_branch else {}
    request = _owner_turn(actor, **fields)
    update_permission("one", "bypass", 0, actor, **fields)
    before = current_permission_request(request)
    assert (before.permission_mode, before._permission_version, before.permission_rules.deny) == ("bypass", 1, [])

    other = SessionStore(db.root_path)  # A process of its own has a store of its own.
    update_permission("one", "ask", 1, actor, db=other, **fields)
    now = current_permission_request(request)
    assert (now.permission_mode, now._permission_version) == ("ask", 2)

    other.update_session("one", permission_rules={"deny": ["bash"]})
    assert current_permission_request(request).permission_rules.deny == ["bash"]
    other.close()


def test_a_change_after_an_answer_is_seen_inside_a_later_reading_only(permissions):
    from openprogram.runtime.permissions.state import one_reading

    actor = permissions[1]
    with one_reading():
        assert permission_state("one")["version"] == 0
        update_permission("one", "bypass", 0, actor)
        assert permission_state("one")["version"] == 0
    assert permission_state("one")["version"] == 1
    with one_reading():
        assert permission_state("one")["version"] == 1
