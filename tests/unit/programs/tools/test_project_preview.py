"""project_preview: a start is decided as the bash call it makes; check reads the previewed page."""
from __future__ import annotations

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


def test_a_path_stays_on_the_previewed_server(project, monkeypatch):
    monkeypatch.setattr(services, "lookup", lambda name: SimpleNamespace(tabs=None))
    assert module._look(PREVIEW, "//example.com/", "session", reload=True).is_error


def test_the_tool_is_offered_and_loaded_on_demand():
    from openprogram.programs import DEFAULT_TOOLS, DEFERRED_DEFAULT_TOOLS
    assert "project_preview" in DEFAULT_TOOLS and "project_preview" in DEFERRED_DEFAULT_TOOLS
