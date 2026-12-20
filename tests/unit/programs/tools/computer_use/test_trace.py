"""Structured computer_use telemetry: trace fields, all failure causes, code mode steps, privacy, and resilience."""
from __future__ import annotations

import ast
import asyncio
import contextvars
from contextlib import contextmanager, redirect_stdout
import io
import json
import time
from types import SimpleNamespace

import pytest

from openprogram.operations.diagnostics import performance_log
from openprogram.programs.tools.computer_use.computer_use import (
    context as cu_context,
    errors,
    tool,
    trace,
)
from openprogram.programs.tools.computer_use.computer_use.code_mode import calls as code_mode
from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.runner import GuiRunnerError
from openprogram.programs.tools.computer_use.computer_use.contract import Approval, Call
from openprogram.programs.tools.computer_use.computer_use.routing import dispatch, locks
from openprogram.programs.tools.computer_use.computer_use.routing.locks import Locks
from openprogram.runtime.agent.tool_execution import ToolReturn

from tests.support.screen_targets import (
    PIXELS,
    FakeProvider,
    app_approval,
    environment,
    install_machines,
    local,
)


class _ScriptedProvider(FakeProvider):
    """FakeProvider with pluggable hooks for get_state/act/list to test trace recording."""

    def __init__(self, *args, on_act=None, on_get_state=None, on_list=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._on_act = on_act
        self._on_get_state = on_get_state
        self._on_list = on_list

    def list(self, kind: str, subject: dict, args: dict, call: Call) -> ToolReturn:
        if self._on_list is not None:
            return self._on_list(kind, subject, args, call)
        return super().list(kind, subject, args, call)

    def get_state(self, subject: dict, options: dict, call: Call) -> ToolReturn:
        if self._on_get_state is not None:
            return self._on_get_state(subject, options, call)
        return super().get_state(subject, options, call)

    def act(self, subject: dict, steps, call: Call) -> ToolReturn:
        if self._on_act is not None:
            return self._on_act(subject, steps, call)
        return super().act(subject, steps, call)


@pytest.fixture
def captured(monkeypatch):
    """Capture every performance_log.record('computer_use', ...) call in order."""
    records: list[dict] = []

    def fake_record(kind: str, **fields):
        if kind == "computer_use":
            records.append({"kind": kind, **fields})
        return True

    monkeypatch.setattr(performance_log, "record", fake_record)
    return records


def _install(monkeypatch, providers: list[FakeProvider], *, code_available: bool = False):
    install_machines(monkeypatch, [local()], {"local": providers})
    environment(monkeypatch, local())
    monkeypatch.setattr(cu_context, "_code_available", lambda: code_available)


def _window(**kwargs) -> _ScriptedProvider:
    return _ScriptedProvider(
        "window",
        extras=("list_apps", "list_windows", "open_file", "focus", "menu", "paste", "copy", "show_window", "zoom"),
        approval=app_approval,
        **kwargs,
    )


def _built_in_browser(**kwargs) -> _ScriptedProvider:
    return _ScriptedProvider(
        "browser",
        extras=("list_tabs", "navigate", "create_tab", "close_tab", "back", "forward", "reload", "evaluate",
                "read_console_messages", "read_network_requests", "upload_file", "list_panes"),
        authority="browser.control",
        **kwargs,
    )


def _user_browser(app: str = "chrome", **kwargs) -> _ScriptedProvider:
    return _ScriptedProvider(
        "browser",
        app=app,
        extras=("list_tabs", "navigate", "create_tab", "close_tab"),
        **kwargs,
    )


def _screen(**kwargs) -> _ScriptedProvider:
    return _ScriptedProvider("screen", capabilities=PIXELS, extras=("list_displays", "zoom"), **kwargs)


# -- forms, targets, and core fields ------------------------------------------


def test_forms_and_targets_are_recorded_without_changing_return_value(monkeypatch, captured):
    win = _window()
    own = _built_in_browser()
    chrome = _user_browser("chrome")
    scr = _screen()
    _install(monkeypatch, [win, own, chrome, scr])

    r_action = tool.run({"type": "window", "app": "Notes", "action": "click", "args": {"x": 10, "y": 20}}, "s1")
    r_actions = tool.run({
        "type": "browser",
        "actions": [
            {"action": "navigate", "args": {"url": "https://example.com"}},
            {"action": "click", "args": {"element": "e1"}},
            {"action": "click", "args": {"element": "e2"}},
        ],
    }, "s1")
    r_chrome = tool.run({"type": "browser", "app": "chrome", "action": "list_tabs"}, "s1")
    r_screen = tool.run({"type": "screen", "action": "get_state"}, "s1")
    r_guide = tool.run({"type": "window", "action": "guide"}, "s1")

    assert r_action.text == "Done: click" and not r_action.is_error
    assert r_actions.text == "Done: navigate, click, click" and not r_actions.is_error
    assert r_chrome.text == "tabs of browser chrome" and not r_chrome.is_error
    assert r_screen.text == "state of screen" and not r_screen.is_error
    assert not r_guide.is_error and r_guide.text

    assert len(captured) == 5
    rec_action, rec_actions, rec_chrome, rec_screen, rec_guide = captured

    assert rec_action["kind"] == "computer_use"
    assert rec_action["form"] == "action"
    assert rec_action["family"] == "window"
    assert rec_action["target"] == "window"
    assert rec_action["actions"] == ["click"]
    assert rec_action["steps"] == 1
    assert rec_action["ok"] is True
    assert rec_action["ms"] >= 0 and rec_action["lock_ms"] >= 0

    assert rec_actions["form"] == "actions"
    assert rec_actions["family"] == "browser"
    assert rec_actions["target"] == "built_in"
    assert rec_actions["actions"] == ["navigate", "click"]
    assert rec_actions["steps"] == 3
    assert rec_actions["ok"] is True
    assert rec_actions["delivery"] == "page"

    assert rec_chrome["family"] == "browser"
    assert rec_chrome["target"] == "chrome"
    assert rec_chrome["actions"] == ["list_tabs"]
    assert rec_chrome["steps"] == 1

    assert rec_screen["family"] == "screen"
    assert rec_screen["target"] == "screen"
    assert rec_screen["delivery"] == "foreground"

    assert rec_guide["form"] == "guide"
    assert rec_guide["ok"] is True
    assert rec_guide["steps"] == 0


def test_actions_list_is_deduplicated_and_capped_at_twelve(monkeypatch, captured):
    own = _built_in_browser()
    _install(monkeypatch, [own])
    step_list = [
        {"action": "get_state"},
        {"action": "list_tabs"},
        {"action": "navigate", "args": {"url": "https://a.example"}},
        {"action": "click", "args": {"element": "e1"}},
        {"action": "type_text", "args": {"text": "abc"}},
        {"action": "press_key", "args": {"key": "Return"}},
        {"action": "scroll", "args": {"direction": "down"}},
        {"action": "hover", "args": {"element": "e1"}},
        {"action": "wait", "args": {"seconds": 1}},
        {"action": "find", "args": {"text": "hello"}},
        {"action": "set_value", "args": {"element": "e1", "value": "v"}},
        {"action": "back"},
        {"action": "forward"},
        {"action": "reload"},
    ]
    result = tool.run({"type": "browser", "actions": step_list}, "s1")
    assert not result.is_error
    rec = captured[-1]
    assert rec["steps"] == 14
    assert len(rec["actions"]) == 12
    assert rec["actions"][0] == "get_state"
    assert "forward" not in rec["actions"] and "reload" not in rec["actions"]


def test_recovered_and_delivery_hooks_are_recorded(monkeypatch, captured):
    def act_with_recovery(subject, steps, call):
        trace.delivery("accessibility")
        trace.recovered("auto_read")
        return ToolReturn(text="ok")

    win = _window(on_act=act_with_recovery)
    _install(monkeypatch, [win])
    result = tool.run({"type": "window", "app": "Notes", "action": "click", "args": {"element": 3}}, "s1")
    assert result.text == "ok" and not result.is_error
    rec = captured[-1]
    assert rec["ok"] is True
    assert rec["recovered"] == "auto_read"
    assert rec["delivery"] == "accessibility"


def test_lock_wait_ms_is_measured(monkeypatch, captured):
    now = [100.0]

    def fake_monotonic():
        return now[0]

    @contextmanager
    def slow_held(wanted, cancelled=None, seconds=None):
        now[0] += 0.125  # 125 ms spent waiting on lock
        yield

    monkeypatch.setattr(trace.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(dispatch.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(locks, "held", slow_held)

    def slow_act(subject, steps, call):
        now[0] += 0.050  # 50 ms executing action
        return ToolReturn(text="Done: click")

    key = locks.machine_key("local")
    win = _window(locks=lambda subject, steps: Locks(exclusive=(key,)), on_act=slow_act)
    _install(monkeypatch, [win])

    result = tool.run({"type": "window", "app": "Notes", "action": "click", "args": {"x": 1, "y": 2}}, "s1")
    assert not result.is_error
    rec = captured[-1]
    assert rec["lock_ms"] == 125
    assert rec["ms"] == 175


# -- every single failure cause -----------------------------------------------


def test_cause_arguments_for_bad_argument_and_unknown_action(monkeypatch, captured):
    _install(monkeypatch, [_window()])
    r1 = tool.run({"type": "window", "display": "1", "action": "list_apps"}, "s1")
    r2 = tool.run({"type": "window", "app": "Notes", "action": "nonexistent_action_xyz"}, "s1")

    assert r1.is_error and r1.text.startswith("BAD_ARGUMENT:")
    assert r2.is_error and r2.text.startswith("UNKNOWN_ACTION:")
    assert captured[0]["ok"] is False
    assert captured[0]["code"] == "BAD_ARGUMENT"
    assert captured[0]["cause"] == "arguments"
    assert captured[0]["sent"] is False

    assert captured[1]["ok"] is False
    assert captured[1]["code"] == "UNKNOWN_ACTION"
    assert captured[1]["cause"] == "arguments"
    assert captured[1]["sent"] is False
    assert "nonexistent_action_xyz" not in captured[1]["actions"]


def test_cause_no_target(monkeypatch, captured):
    def missing_window(subject, options, call):
        trace.fail("no_target")
        return ToolReturn(text="Error: window not found", is_error=True, json_data={"action_dispatched": False})

    _install(monkeypatch, [_window(on_get_state=missing_window)])

    r1 = tool.run({"type": "browser", "app": "firefox", "action": "list_tabs"}, "s1")
    r2 = tool.run({"type": "window", "app": "Notes", "action": "get_state"}, "s1")

    assert r1.is_error and r1.text.startswith("UNKNOWN_TARGET:")
    assert captured[0]["code"] == "UNKNOWN_TARGET"
    assert captured[0]["cause"] == "no_target"
    assert captured[0]["sent"] is False

    assert r2.is_error
    assert captured[1]["cause"] == "no_target"
    assert captured[1]["sent"] is False


def test_cause_connect_for_user_browser_unavailable(monkeypatch, captured):
    def unavailable_with_stage(kind, subject, args, call):
        trace.fail("connect", stage="extension")
        raise errors.MachineUnreachable("extension missing")

    def unavailable_fallback(kind, subject, args, call):
        raise errors.MachineUnreachable("could not connect")

    _install(monkeypatch, [_user_browser("chrome", on_list=unavailable_with_stage),
                           _user_browser("safari", on_list=unavailable_fallback)])

    r1 = tool.run({"type": "browser", "app": "chrome", "action": "list_tabs"}, "s1")
    r2 = tool.run({"type": "browser", "app": "safari", "action": "list_tabs"}, "s1")

    assert r1.is_error and r1.text.startswith("MACHINE_UNREACHABLE:")
    assert captured[0]["cause"] == "connect"
    assert captured[0]["stage"] == "extension"
    assert captured[0]["code"] == "MACHINE_UNREACHABLE"
    assert captured[0]["sent"] is False

    assert r2.is_error
    assert captured[1]["cause"] == "connect"
    assert captured[1]["code"] == "MACHINE_UNREACHABLE"


def test_cause_lost_for_user_browser_disconnect(monkeypatch, captured):
    def lost_on_click(subject, steps, call):
        trace.fail("lost")
        raise errors.OutcomeUnknown("connection dropped")

    _install(monkeypatch, [_user_browser("chrome", on_act=lost_on_click)])
    r = tool.run({"type": "browser", "app": "chrome", "action": "click", "args": {"element": "e1"}}, "s1")
    assert r.is_error and r.text.startswith("OUTCOME_UNKNOWN:")
    assert captured[-1]["cause"] == "lost"
    assert captured[-1]["code"] == "OUTCOME_UNKNOWN"
    assert captured[-1]["sent"] is True


def test_cause_element_for_raised_and_returned_element_gone(monkeypatch, captured):
    def raise_gone(subject, steps, call):
        raise errors.ElementGone("stale ref")

    def return_gone(subject, steps, call):
        return ToolReturn(
            text="ELEMENT_GONE: stale element; current state follows.",
            is_error=True,
            json_data={"status": "observation_required", "action_dispatched": False, "next_step": 1},
        )

    _install(monkeypatch, [_built_in_browser(on_act=raise_gone), _window(on_act=return_gone)])

    r1 = tool.run({"type": "browser", "action": "click", "args": {"element": "e1"}}, "s1")
    r2 = tool.run({"type": "window", "app": "Notes", "action": "click", "args": {"element": 3}}, "s1")

    assert r1.is_error and captured[0]["cause"] == "element" and captured[0]["code"] == "ELEMENT_GONE"
    assert captured[0]["sent"] is False
    assert r2.is_error and captured[1]["cause"] == "element" and captured[1]["code"] == "ELEMENT_GONE"
    assert captured[1]["sent"] is False


def test_cause_page_for_built_in_browser_no_page(monkeypatch, captured):
    def no_page(subject, options, call):
        raise errors.MachineUnreachable("window has no valid Page")

    _install(monkeypatch, [_built_in_browser(on_get_state=no_page)])
    r = tool.run({"type": "browser", "action": "get_state"}, "s1")
    assert r.is_error and r.text.startswith("MACHINE_UNREACHABLE:")
    assert captured[-1]["family"] == "browser"
    assert captured[-1]["target"] == "built_in"
    assert captured[-1]["cause"] == "page"
    assert captured[-1]["code"] == "MACHINE_UNREACHABLE"


def test_cause_timeout(monkeypatch, captured):
    def timed_out(subject, steps, call):
        err = errors.Timeout("the call ran out of time")
        err.sent = True
        raise err

    _install(monkeypatch, [_window(on_act=timed_out)])
    r = tool.run({"type": "window", "app": "Notes", "action": "click", "args": {"x": 1, "y": 2}}, "s1")
    assert r.is_error and r.text.startswith("TIMEOUT:")
    assert captured[-1]["cause"] == "timeout"
    assert captured[-1]["code"] == "TIMEOUT"
    assert captured[-1]["sent"] is True


def test_cause_app_busy(monkeypatch, captured):
    def not_answering(subject, steps, call):
        trace.fail("app_busy", sent=True)
        return ToolReturn(text="OUTCOME_UNKNOWN: Notes has not answered since (5 s)", is_error=True)

    _install(monkeypatch, [_window(on_act=not_answering)])
    r = tool.run({"type": "window", "app": "Notes", "action": "click", "args": {"x": 1, "y": 2}}, "s1")
    assert r.is_error
    assert captured[-1]["cause"] == "app_busy"
    assert captured[-1]["sent"] is True


def test_cause_screen_busy(monkeypatch, captured):
    key = locks.machine_key("local")
    now = [10.0]

    @contextmanager
    def busy_held(wanted, cancelled=None, seconds=None):
        now[0] += 0.2
        raise locks.Busy(key, 60.0)
        yield  # pragma: no cover

    monkeypatch.setattr(trace.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(locks, "held", busy_held)
    _install(monkeypatch, [_window(locks=lambda subject, steps: Locks(exclusive=(key,)))])

    r = tool.run({"type": "window", "app": "Notes", "action": "click", "args": {"x": 1, "y": 2}}, "s1")

    assert r.is_error and r.text.startswith("SCREEN_BUSY:")
    assert captured[-1]["cause"] == "screen_busy"
    assert captured[-1]["code"] == "SCREEN_BUSY"
    assert captured[-1]["sent"] is False
    assert captured[-1]["lock_ms"] == 200


def test_cause_permission(monkeypatch, captured):
    def no_perm(subject, options, call):
        raise errors.PermissionMissing("grant Accessibility")

    _install(monkeypatch, [_window(on_get_state=no_perm)])
    r = tool.run({"type": "window", "app": "Notes", "action": "get_state"}, "s1")
    assert r.is_error and r.text.startswith("PERMISSION_MISSING:")
    assert captured[-1]["cause"] == "permission"
    assert captured[-1]["code"] == "PERMISSION_MISSING"
    assert captured[-1]["sent"] is False


def test_cause_other_when_not_specified(monkeypatch, captured):
    def plain_fail(subject, steps, call):
        return ToolReturn(text="Error: unexpected failure", is_error=True, json_data={"action_dispatched": False})

    _install(monkeypatch, [_window(on_act=plain_fail)])
    r = tool.run({"type": "window", "app": "Notes", "action": "click", "args": {"x": 1, "y": 2}}, "s1")
    assert r.is_error
    assert captured[-1]["cause"] == "other"
    assert captured[-1]["sent"] is False


# -- code mode: 5 steps, threadpool context reuse, code vs step cause, timeout -


class _ContextBroker:
    """Mimics GuiBroker: runs adapters inside a captured Context that persists across calls (no real thread pool)."""

    def __init__(self):
        self.resources: dict[str, tuple] = {}
        self._owner_context = None

    def register(self, *, target, methods, validate, reads=None):
        if self._owner_context is None:
            # Captured on the FIRST call only (just like real GuiBroker._owner_context on bind_invocation reuse!)
            self._owner_context = contextvars.copy_context()
        handle = f"h{len(self.resources) + 1}"
        self.resources[handle] = (target, methods, validate, reads)
        return handle

    def revoke_resource(self, handle):
        self.resources.pop(handle, None)

    def settle(self):
        return 0

    async def call(self, handle, method, arguments):
        target, methods, validate, _ = self.resources[handle]
        validate(method, arguments, None)
        context = SimpleNamespace(check=lambda: None, deadline=time.monotonic() + 30)
        value = self._owner_context.copy().run(methods[method], arguments, None, context)
        if value.is_error:
            raise RuntimeError(value.text)
        return {"value": {"text": value.text, "json_data": value.json_data}}


class _InProcessRunner:
    def __init__(self, broker: _ContextBroker):
        self.namespace = {"ui": broker}
        self._closed = False
        self.next_raise: Exception | None = None

    def close(self):
        self._closed = True

    def execute(self, code: str, timeout: float):
        if self.next_raise is not None:
            exc, self.next_raise = self.next_raise, None
            raise exc
        out, error = io.StringIO(), None
        try:
            with redirect_stdout(out):
                compiled = compile(code, "<code>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
                pending = eval(compiled, self.namespace)
                if pending is not None:
                    asyncio.run(pending)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        return SimpleNamespace(stdout=out.getvalue(), stderr="", truncated=False, error=error)


@pytest.fixture
def code_env(monkeypatch, tmp_path):
    broker = _ContextBroker()
    runner = _InProcessRunner(broker)
    monkeypatch.setattr(code_mode, "_runner", lambda session, operator: (broker, runner, "slot"))
    monkeypatch.setattr(code_mode, "_no_scripts", lambda: False)
    monkeypatch.setattr(code_mode, "_unrestricted", lambda tool_args: False)
    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    return SimpleNamespace(broker=broker, runner=runner)


def test_code_mode_five_steps_and_second_call_isolation(monkeypatch, captured, code_env):
    _install(monkeypatch, [_window()], code_available=True)
    script_5 = "\n".join([
        "await cu.get_state()",
        "await cu.click(x=10, y=20)",
        "await cu.type_text(text='hello')",
        "await cu.click(x=30, y=40)",
        "await cu.get_state()",
    ])
    r1 = tool.run({"type": "window", "app": "Notes", "code": script_5}, "s1")
    assert not r1.is_error

    # Second code call reuses the SAME _ThreadedBroker whose _owner_context was captured during r1!
    r2 = tool.run({"type": "window", "app": "Notes", "code": "await cu.click(x=5, y=5)\nawait cu.click(x=6, y=6)"}, "s1")
    assert not r2.is_error

    assert len(captured) == 2
    assert captured[0]["form"] == "code"
    assert captured[0]["steps"] == 5
    assert captured[0]["actions"] == ["get_state", "click", "type_text"]
    assert captured[0]["ok"] is True

    assert captured[1]["form"] == "code"
    assert captured[1]["steps"] == 2
    assert captured[1]["actions"] == ["click"]
    assert captured[1]["ok"] is True


def test_code_mode_causes_code_vs_last_step_failure_and_timeout(monkeypatch, captured, code_env):
    calls_seen = {"n": 0}

    def flaky_act(subject, steps, call):
        calls_seen["n"] += 1
        if steps[0][0] == "click":
            raise errors.ElementGone("element disappeared")
        return ToolReturn(text="ok")

    _install(monkeypatch, [_window(on_act=flaky_act)], code_available=True)

    # 1. Python raises ZeroDivisionError after a succeeding step -> cause='code'
    r_code = tool.run({"type": "window", "app": "Notes", "code": "await cu.get_state()\n1 / 0"}, "s1")
    assert r_code.is_error
    assert captured[-1]["cause"] == "code"
    assert captured[-1]["steps"] == 1

    # 2. Last step fails with ElementGone and is uncaught -> cause='element' (not 'code')
    r_step = tool.run({"type": "window", "app": "Notes", "code": "await cu.get_state()\nawait cu.click(element=3)"}, "s1")
    assert r_step.is_error
    assert captured[-1]["cause"] == "element"
    assert captured[-1]["code"] == "ELEMENT_GONE"
    assert captured[-1]["steps"] == 2

    # 3. Step 1 fails with ElementGone, code catches it, step 2 succeeds, then code throws -> cause='code'
    script_caught_then_crash = (
        "try:\n"
        "    await cu.click(element=3)\n"
        "except RuntimeError:\n"
        "    pass\n"
        "await cu.get_state()\n"
        "raise ValueError('bug in script')\n"
    )
    r_caught = tool.run({"type": "window", "app": "Notes", "code": script_caught_then_crash}, "s1")
    assert r_caught.is_error
    assert captured[-1]["cause"] == "code"
    assert captured[-1]["steps"] == 2

    # 4. Script timeout (GuiRunnerError('execution deadline exceeded')) -> cause='timeout', code='TIMEOUT'
    code_env.runner.next_raise = GuiRunnerError("execution deadline exceeded")
    r_timeout = tool.run({"type": "window", "app": "Notes", "code": "await cu.get_state()"}, "s1")
    assert r_timeout.is_error
    assert captured[-1]["cause"] == "timeout"
    assert captured[-1]["code"] == "TIMEOUT"


# -- privacy invariant & resilience -------------------------------------------


def test_privacy_invariant_never_logs_titles_urls_text_code_elements_or_paths(monkeypatch, captured, code_env):
    secrets = [
        "SecretBankApp",
        "Confidential Account 998877",
        "https://private.corp.example/secret?tok=ABC123",
        "SuperSecretPassword!42",
        "SECRET_CODE_LITERAL_999",
        "SecretSubmitButton",
        "/Users/alice/private/taxes_2026.pdf",
        "SECRET_UNKNOWN_ACTION_NAME",
        "SECRET_ERROR_MESSAGE_BODY",
    ]

    def fail_with_secret(subject, steps, call):
        raise errors.ElementGone("SECRET_ERROR_MESSAGE_BODY on SecretSubmitButton")

    _install(monkeypatch, [_window(on_act=fail_with_secret), _built_in_browser()], code_available=True)

    tool.run({
        "type": "window",
        "app": "SecretBankApp",
        "title": "Confidential Account 998877",
        "action": "type_text",
        "args": {"text": "SuperSecretPassword!42", "element": 5},
    }, "s1")
    tool.run({
        "type": "window",
        "app": "SecretBankApp",
        "action": "open_file",
        "args": {"path": "/Users/alice/private/taxes_2026.pdf"},
    }, "s1")
    tool.run({
        "type": "browser",
        "title": "Confidential Account 998877",
        "action": "navigate",
        "args": {"url": "https://private.corp.example/secret?tok=ABC123"},
    }, "s1")
    tool.run({
        "type": "browser",
        "action": "click",
        "args": {"role": "button", "name": "SecretSubmitButton"},
    }, "s1")
    tool.run({
        "type": "window",
        "app": "SecretBankApp",
        "action": "SECRET_UNKNOWN_ACTION_NAME",
    }, "s1")
    tool.run({
        "type": "window",
        "app": "SecretBankApp",
        "code": "secret = 'SECRET_CODE_LITERAL_999'\nawait cu.get_state()",
    }, "s1")

    serialized = json.dumps(captured)
    assert len(captured) == 6
    for secret in secrets:
        assert secret not in serialized, f"leaked secret {secret!r} into telemetry: {serialized}"


def test_logging_failure_never_breaks_tool_run(monkeypatch):
    def exploding_record(kind: str, **fields):
        raise RuntimeError("telemetry storage exploded")

    monkeypatch.setattr(performance_log, "record", exploding_record)
    _install(monkeypatch, [_window()])
    result = tool.run({"type": "window", "app": "Notes", "action": "click", "args": {"x": 1, "y": 2}}, "s1")
    assert result.text == "Done: click"
    assert not result.is_error


def test_performance_log_computer_use_rate_limit_and_flush(tmp_path, monkeypatch):
    assert performance_log.PER_MINUTE["computer_use"] == 240
    log = performance_log.PerfLog(tmp_path / "performance.jsonl", start=False, clock=lambda: 1000.0)
    monkeypatch.setattr(performance_log, "_shared", log)
    assert performance_log.record("computer_use", form="action", family="window", target="window", ok=True, ms=12)
    assert not (tmp_path / "performance.jsonl").exists()
    performance_log.flush()
    lines = [json.loads(line) for line in (tmp_path / "performance.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1 and lines[0]["kind"] == "computer_use" and lines[0]["ms"] == 12

    class _Broken:
        def flush(self):
            raise OSError("disk gone")

    monkeypatch.setattr(performance_log, "_shared", _Broken())
    performance_log.flush()  # must not raise


def test_performance_log_shared_registers_atexit_flush_outside_pytest(tmp_path, monkeypatch):
    registered = []
    created = []

    class _StubPerfLog:
        def __init__(self, path, *, start=True):
            created.append((path, start))

        def flush(self):
            pass

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(performance_log, "_shared", None)
    monkeypatch.setattr(performance_log, "_atexit_registered", False)
    monkeypatch.setattr(performance_log, "PerfLog", _StubPerfLog)
    monkeypatch.setattr(performance_log.atexit, "register", registered.append)
    monkeypatch.setattr("openprogram.state.paths.get_logs_dir", lambda: tmp_path)

    log = performance_log.shared()
    assert log is performance_log.shared()
    assert created == [(tmp_path / performance_log.LOG_NAME, True)]
    assert registered == [performance_log.flush]
