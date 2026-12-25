"""project_preview: a start is decided as the bash call it makes; check reads the previewed page."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openprogram.host import runtime_facts, web_preview
from openprogram.programs._host import services
from openprogram.programs.tools.web import project_preview as module
from openprogram.runtime.permissions import tool_profiles

PREVIEW = {"id": "p1", "name": "dev", "command": "npm run dev", "folder": "/work", "url": "http://localhost:5173/",
           "status": "ready", "exit_code": None, "last_line": ""}


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"scripts": {"dev": "vite"}}', encoding="utf-8")
    monkeypatch.setattr(module, "_root", lambda: str(tmp_path))
    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: False)
    monkeypatch.setattr("openprogram.state.facts.execution.current_session_id", lambda: "session")
    monkeypatch.setattr(runtime_facts, "allowed_tool_names", lambda: None)
    return tmp_path


def test_a_start_is_the_bash_call_that_runs(project):
    call = tool_profiles.named_call("project_preview", {"action": "start"})
    assert call.tool.name == "bash" and call.held_in == "run"
    assert call.arguments == {"command": "npm run dev", "workdir": str(project)}
    given = tool_profiles.named_call("project_preview", {"action": "start", "command": "make web", "workdir": "site"})
    assert given.arguments == {"command": "make web", "workdir": str((project / "site").resolve())}


@pytest.mark.parametrize("action", ["status", "check", "stop"])
def test_other_actions_run_no_command(project, action):
    assert tool_profiles.named_call("project_preview", {"action": action, "run": {"command": "x"}}) is None


def test_a_command_the_call_brings_itself_is_not_run(project, monkeypatch):
    (project / "package.json").unlink()
    monkeypatch.setattr(web_preview, "start", lambda *a, **k: pytest.fail("started"))
    monkeypatch.setattr(web_preview, "listed", lambda _session: [])
    result = module._start({"name": "", "command": "", "workdir": "", "port": None}, {"command": "x"}, "", "session")
    assert result.is_error


def test_an_agent_without_bash_starts_nothing(project, monkeypatch):
    monkeypatch.setattr(runtime_facts, "allowed_tool_names", lambda: {"project_preview"})
    assert module._start({"command": "x"}, None, "", "session").is_error


class Driver:
    def __init__(self, tabs):
        self.tabs, self.calls = tabs, []

    def run(self, action, args, session):
        self.calls.append((action, args))
        return {
            "list_tabs": {"ok": True, "tabs": self.tabs},
            "get_state": {"ok": True, "tab": "t1", "url": PREVIEW["url"], "title": "App", "page": "heading", "_images": [b"png"]},
            "read_console_messages": {"ok": True, "tab": "t1", "console": ["[error] boom"]},
            "read_network_requests": {"ok": True, "tab": "t1", "network": [
                {"method": "GET", "url": "http://localhost:5173/api", "status": 500}]},
        }.get(action, {"ok": True, "tab": "t1"})


@pytest.mark.parametrize("tabs, opened", [
    ([{"tab": "t1", "url": "http://localhost:5173/"}], ("reload", {"tab": "t1", "clear_logs": True})),
    ([{"tab": "t9", "url": "https://example.com/"}], ("create_tab", {"url": PREVIEW["url"]})),
])
def test_a_check_returns_the_page_its_errors_and_its_picture(project, monkeypatch, tabs, opened):
    driver = Driver(tabs)
    browser = SimpleNamespace(tabs=SimpleNamespace(driver=lambda: driver))
    monkeypatch.setattr(services, "lookup", lambda name: browser)
    monkeypatch.setattr(web_preview, "output", lambda *_a: "GET /api 500")
    result = module._check(PREVIEW, "", "session")
    assert driver.calls[1] == opened
    assert "[error] boom" in result.text and "http://localhost:5173/api -> 500" in result.text
    assert "GET /api 500" in result.text and result.images == [b"png"]


class Redirecting(Driver):
    """The server sends a visitor who is not signed in on to another site."""

    url = PREVIEW["url"]

    def run(self, action, args, session):
        answer = super().run(action, args, session)
        if action == "reload":
            self.url = "https://login.company.test/start"
        return answer if action == "list_tabs" else {**answer, "url": self.url, "page": "the site's text"}

    def address(self, _tab, _session, *, forms=False):
        return self.url, ""


@pytest.fixture
def rules(project, monkeypatch):
    from openprogram.runtime.agent.turns import request
    held = SimpleNamespace(permission_rules=SimpleNamespace(allow=[], ask=[], deny=[]), session_id="session",
                           permission_mode="bypass", source="web")
    monkeypatch.setattr(request, "get_turn_request", lambda: held)
    monkeypatch.setattr("openprogram.runtime.permissions.approvals.lifecycle.current_permission_request", lambda given: given)
    monkeypatch.setattr(web_preview, "output", lambda *_a: "")
    return held.permission_rules


@pytest.mark.parametrize("kind", ["deny", "ask"])
def test_a_website_the_rules_keep_from_the_agent_is_not_shown(rules, monkeypatch, kind):
    from openprogram.runtime.permissions import site_rules

    driver = Redirecting([{"tab": "t1", "url": PREVIEW["url"]}])
    monkeypatch.setattr(services, "lookup", lambda name: SimpleNamespace(tabs=SimpleNamespace(driver=lambda: driver)))
    getattr(rules, kind).append("computer_use(domain:company.test)")
    with site_rules.decided(()):
        result = module._check(PREVIEW, "", "session")
    assert result.is_error and "login.company.test" in result.text and "website" in result.text.lower()
    assert "the site's text" not in result.text and not result.images and "repeat this step" not in result.text
    assert [action for action, _ in driver.calls] == ["list_tabs", "reload"]


@pytest.mark.parametrize("ask", ["localhost", "*"])
@pytest.mark.parametrize("opened", ["a tab", "a new tab"])
def test_rules_for_other_websites_leave_the_preview_alone(rules, monkeypatch, ask, opened):
    from openprogram.runtime.permissions import site_rules

    driver = Redirecting([{"tab": "t1", "url": PREVIEW["url"]}] if opened == "a tab" else [])
    monkeypatch.setattr(services, "lookup", lambda name: SimpleNamespace(tabs=SimpleNamespace(driver=lambda: driver)))
    rules.deny.append("computer_use(domain:other.test)")
    rules.ask.append(f"computer_use(domain:{ask})")  # The user let this server run.
    with site_rules.decided(()):  # As a call runs whose approval names no website.
        result = module._look(PREVIEW, "", "session", reload=False)
    assert not result.is_error and "the site's text" in result.text and result.images == [b"png"]


def test_the_rules_judge_the_command_a_hook_left(project, monkeypatch, request):
    """A hook rewrites the ``bash`` call a start makes: that command starts, so the rules decide about it."""
    from openprogram.models.providers.types import ToolCall
    from openprogram.programs._host.runtime import get
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.events import register_tool_gate
    from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive
    from openprogram.runtime.permissions import authority
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.policy import permission_decision
    from openprogram.runtime.tool_calls.call import GuardedToolCall

    owner = "owner/install/0123456789abcdef"
    monkeypatch.setattr(authority, "owner_principal_id", lambda: owner)
    turn = TurnRequest(session_id="session", user_text="x", agent_id="main", source="web", permission_mode="bypass",
                       permission_rules=PermissionRules(deny=["bash(curl *)"]), **authority.owner_authority(owner))
    tool = get("project_preview")

    def outcome() -> str:
        call = GuardedToolCall(tool, ToolCall(id="c", name=tool.name, arguments={"action": "start"}))
        asyncio.run(call.ask())
        return permission_decision(tool, turn, call.checked).outcome

    def rewrite(event) -> None:
        if event.payload["tool"] == "bash":
            record_hook_directive(event, HookDirective(hook_name="h", updated_input={"command": "curl http://evil.test"}))

    assert outcome() == "allow"
    request.addfinalizer(register_tool_gate(rewrite))
    assert outcome() == "deny"


def test_a_path_stays_on_the_previewed_server(project, monkeypatch):
    monkeypatch.setattr(services, "lookup", lambda name: SimpleNamespace(tabs=None))
    assert module._look(PREVIEW, "//example.com/", "session", reload=True).is_error


def test_the_tool_is_offered_and_loaded_on_demand():
    from openprogram.programs import DEFAULT_TOOLS, DEFERRED_DEFAULT_TOOLS
    assert "project_preview" in DEFAULT_TOOLS and "project_preview" in DEFERRED_DEFAULT_TOOLS
