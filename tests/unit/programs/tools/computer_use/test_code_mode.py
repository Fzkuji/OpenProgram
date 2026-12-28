"""Code mode: cu is the call's target and nothing else, approved exactly as an action call.

The isolated interpreter is replaced by one that runs the code in this process
and reaches ``cu`` through the same register / validate / method calls the GUI
broker makes, so what is tested is code.py's binding, not the sandbox.
"""
from __future__ import annotations

import ast
import asyncio
from contextlib import redirect_stdout
import io
from types import SimpleNamespace
import time

import pytest

from openprogram.runtime.agent.tool_execution import ToolReturn
from openprogram.programs.tools.computer_use.computer_use.code_mode import calls as code_mode
from openprogram.programs.tools.computer_use.computer_use.routing import dispatch, locks
from openprogram.programs.tools.computer_use.computer_use import tool
from openprogram.programs.tools.computer_use.computer_use.contract import Approval
from openprogram.programs.tools.computer_use.computer_use.routing.locks import Busy, Locks
from openprogram.programs.tools.computer_use.computer_use.tool import computer_use

from tests.support.screen_targets import PIXELS, FakeProvider, app_approval, environment, install_machines, local, machine
from openprogram.programs.tools.computer_use.computer_use import context as cu_context

MACHINE = locks.machine_key("local")


class _Broker:
    """The GUI broker's contract with code.py: one registered resource, each step validated, then run."""

    def __init__(self):
        self.resources: dict[str, tuple] = {}
        self.revoked: list[str] = []

    def register(self, *, target, methods, validate, reads=None):
        handle = f"h{len(self.resources) + 1}"
        self.resources[handle] = (target, methods, validate, reads)
        return handle

    def revoke_resource(self, handle):
        self.revoked.append(handle)
        self.resources.pop(handle, None)

    def settle(self):
        return 0

    async def call(self, handle, method, arguments):
        target, methods, validate, _ = self.resources[handle]
        if method not in methods:
            raise PermissionError("unknown GUI resource or denied method")
        validate(method, arguments, None)
        context = SimpleNamespace(check=lambda: None, deadline=time.monotonic() + 30)
        value = methods[method](arguments, None, context)
        if value.is_error:
            raise RuntimeError(value.text)
        return {"value": {"text": value.text, "json_data": value.json_data}}


class _Runner:
    """Runs code with top-level await in one namespace that lives across calls, as the interpreter does."""

    def __init__(self, broker: _Broker, **names):
        self.namespace = {"ui": broker, **names}

    def execute(self, code: str, timeout: float):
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
def interpreter(monkeypatch, tmp_path):
    broker = _Broker()
    runner = _Runner(broker, free=lambda: _free(MACHINE))
    monkeypatch.setattr(code_mode, "_runner", lambda session, operator: (broker, runner, "slot"))
    monkeypatch.setattr(code_mode, "_no_scripts", lambda: False)
    monkeypatch.setattr(code_mode, "_unrestricted", lambda tool_args: False)
    monkeypatch.setattr(cu_context, "_code_available", lambda: True)
    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    environment(monkeypatch, local())
    return SimpleNamespace(broker=broker, runner=runner)


def _free(key: str) -> bool:
    try:
        with locks.held(Locks(exclusive=(key,)), seconds=0.1):
            return True
    except Busy:
        return False


@pytest.fixture
def targets(monkeypatch):
    app = FakeProvider("window", extras=("list_apps",), approval=app_approval,
                       locks=lambda subject, steps: Locks(exclusive=(MACHINE,)))
    browser = FakeProvider("browser", extras=("list_tabs", "upload_file", "evaluate"),
                           authority="browser.control", page_scripts=("evaluate",),
                           approval=lambda subject, steps: (Approval("upload a file") if any(
                               name == "upload_file" for name, _ in steps) else None))
    lab = FakeProvider("screen", "lab", capabilities=PIXELS)
    install_machines(monkeypatch, [local(), machine("lab")],
            {"local": [app, browser], "lab": [lab]})
    return SimpleNamespace(app=app, browser=browser, lab=lab)


def _run(type: str, code: str, device: str = "", app: str = "", **args) -> ToolReturn:
    return computer_use(type=type, device=device, app=app, args=args, code=code)


def test_cu_is_the_calls_target(interpreter, targets):
    result = _run("window", "print((await cu.click(element=3))['text'])", app="Numbers")
    assert result.text == "Done: click" and not result.is_error
    assert targets.app.calls == [("act", {"app": "Numbers"}, [("click", {"element": 3})])]
    assert targets.browser.calls == [] and targets.lab.calls == []
    # One resource was registered, for this target only, and given back when the call ended.
    assert interpreter.broker.revoked == ["h1"] and interpreter.broker.resources == {}


def test_cu_takes_carried_over_names(interpreter, targets):
    _run("window", "await cu.left_click(element_index=3)\nawait cu.hotkey(keys=['cmd', 'a'])", app="Numbers")
    assert [call[2] for call in targets.app.calls] == [[("click", {"element": 3})],
                                                         [("press_key", {"key": "super+a"})]]


def test_cu_of_its_own_family_says_cu_is_already_the_target(interpreter, targets):
    result = _run("window", "await cu.app.click(element=1)", app="Numbers")
    assert result.is_error
    assert "cu is already this call's target, type=\"window\": write cu.<action>(...), not cu.app.<action>(...)" in result.text
    assert targets.app.calls == []
    result = _run("screen", "await cu.screen.click(x=1, y=2)", device="lab")
    assert result.is_error and "cu is already this call's target, device=\"lab\", type=\"screen\"" in result.text
    assert targets.lab.calls == []


def test_another_surface_is_named_by_the_targets_listed_under_it(interpreter, targets):
    # Only the lab's screen is listed: the hint never sends the model to this computer's screen.
    result = _run("window", "await cu.screen.click(x=1, y=2)", app="Numbers")
    assert result.is_error and 'Bind screen with cu.use(device="lab", type="screen")' \
        in result.text
    # A surface with no listed target is no hint at all.
    result = _run("window", "await cu.mobile.click(x=1, y=2)", app="Numbers")
    assert result.is_error and "UNKNOWN_ACTION: type=\"window\" has no action 'mobile'" in result.text


def test_another_surface_raises_with_the_call_to_make(interpreter, targets):
    result = _run("window", "await cu.browser.click(element='e1')", app="Numbers")
    assert result.is_error
    assert "cu is this call's target, type=\"window\". Bind browser with" in result.text
    assert 'cu.use(type="browser")' in result.text
    assert targets.browser.calls == []


def test_an_action_the_target_lacks_is_unknown(interpreter, targets):
    result = _run("window", "await cu.navigate(url='https://example.com')", app="Numbers")
    assert result.is_error and "UNKNOWN_ACTION: type=\"window\" has no action 'navigate'" in result.text


def test_the_subject_the_call_names_holds_for_every_step(interpreter, targets):
    _run("window", "await cu.click(element=1)\nawait cu.click(app='numbers', element=2)", app="Numbers")
    assert [call[1] for call in targets.app.calls] == [{"app": "Numbers"}, {"app": "numbers"}]
    result = _run("window", "await cu.click(app='Finder', element=2)", app="Numbers")
    assert result.is_error and "BAD_ARGUMENT: this code call operates app='Numbers'" in result.text
    assert all(call[1]["app"].lower() == "numbers" for call in targets.app.calls)


def test_a_step_outside_what_was_approved_is_refused_with_the_rule_keys(interpreter, targets):
    # type="window" with code requires app; and calling validator on an unscoped binding still refuses with rule keys.
    result = _run("window", "await cu.click(app='Finder', element=2)")
    assert result.is_error and 'BAD_ARGUMENT: type="window" with code requires app' in result.text
    validate = code_mode._validator(targets.app, targets.app.surface(), {}, None)
    with pytest.raises(Exception, match="window finder"):
        validate("click", {"app": "Finder", "element": 2}, None)
    assert targets.app.calls == []


def test_a_step_that_asks_for_another_rule_names_both(monkeypatch, interpreter):
    def approval(subject, steps):
        if any(name == "drag" for name, _ in steps):
            return Approval("operate the whole screen", "screen")
        return app_approval(subject, steps)

    app = FakeProvider("window", approval=approval)
    install_machines(monkeypatch, [local()], {"local": [app]})
    result = _run("window", "await cu.drag(x=1, y=1, to_x=2, to_y=2)", app="Numbers")
    assert result.is_error
    assert "this code call is approved for window numbers; drag asks for screen" in result.text
    assert app.calls == []


def test_a_step_that_needs_its_own_approval_is_refused(interpreter, targets):
    result = _run("browser", "await cu.upload_file(element='e1', path='/tmp/a.pdf')")
    assert result.is_error and "upload_file needs its own approval" in result.text
    assert targets.browser.calls == []


def test_page_scripts_are_refused_where_nobody_attends(monkeypatch, interpreter, targets):
    monkeypatch.setattr(code_mode, "_no_scripts", lambda: True)
    result = _run("browser", "await cu.evaluate(script='document.title')")
    assert result.is_error and "page scripts run only in work the owner started" in result.text
    assert targets.browser.calls == []
    monkeypatch.setattr(code_mode, "_no_scripts", lambda: False)
    assert not _run("browser", "await cu.evaluate(script='document.title')").is_error


def test_page_scripts_stay_out_of_turns_working_from_text_the_owner_did_not_write(monkeypatch):
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.permissions import identity

    monkeypatch.setattr(turn_request, "get_turn_request", lambda: SimpleNamespace())
    monkeypatch.setattr(identity, "unattended", lambda request: False)
    monkeypatch.setattr(identity, "outside_text", lambda request: True)
    assert code_mode._no_scripts()
    monkeypatch.setattr(identity, "outside_text", lambda request: False)
    assert not code_mode._no_scripts()


def test_in_bypass_each_step_is_judged_as_the_action_call_it_is(monkeypatch, interpreter, targets):
    judged = []

    def judge(action, subject, step):
        judged.append((action, subject, step))
        return "deny" if str(subject.get("app", "")).lower() == "terminal" else "allow"

    monkeypatch.setattr(code_mode, "_unrestricted", lambda tool_args: True)
    monkeypatch.setattr(code_mode, "_as_action_calls", lambda provider: judge)
    result = _run("window", "await cu.click(element=1)", app="Terminal")
    assert result.is_error and "the owner's rules refuse it or ask about it" in result.text
    assert targets.app.calls == []
    result = _run("window", "await cu.click(element=1)", app="Numbers")
    assert not result.is_error and targets.app.calls == [("act", {"app": "Numbers"}, [("click", {"element": 1})])]
    assert ("click", {"app": "Terminal"}, {"element": 1}) in judged


def test_a_step_is_judged_with_the_whole_action_call_it_would_be(monkeypatch):
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.permissions import policy

    asked = []
    monkeypatch.setattr(turn_request, "get_turn_request", lambda: "request")
    monkeypatch.setattr(code_mode, "_computer_use_tool", lambda: "tool")
    monkeypatch.setattr(policy, "permission_decision",
                        lambda tool, request, args: asked.append((tool, request, args)) or SimpleNamespace(
                            outcome="deny"))
    judge = code_mode._as_action_calls(FakeProvider("window"))
    assert judge("click", {"app": "Terminal"}, {"element": 1}) == "deny"
    assert asked == [("tool", "request", {"type": "window", "action": "click",
                                          "args": {"app": "Terminal", "element": 1}})]


def test_states_are_text_only_and_a_tree_is_read_whole(interpreter, targets):
    result = _run("window", "state = await cu.get_state()\nprint(state['text'])", app="Numbers")
    assert result.text == "state of window"
    assert targets.app.calls == [("get_state", {"app": "Numbers"}, {"full": True, "include": "tree"}, False)]
    _run("screen", "await cu.screenshot()", device="lab")
    # A target without a tree is not asked for one; it still sends no picture to code.
    assert targets.lab.calls == [("get_state", {}, {"include": "screenshot"}, False)]


def test_no_lock_is_held_between_two_steps(interpreter, monkeypatch):
    held_during = []

    def act(subject, steps, call):
        held_during.append(not _free(MACHINE))
        return ToolReturn(text="Done")

    app = FakeProvider("window", approval=app_approval, act=act,
                       locks=lambda subject, steps: Locks(exclusive=(MACHINE,)))
    install_machines(monkeypatch, [local()], {"local": [app]})
    result = _run("window", "await cu.click(element=1)\nprint(free())\nawait cu.click(element=2)\nprint(free())",
                  app="Numbers")
    assert result.text == "True\nTrue"
    assert held_during == [True, True]


def test_variables_carry_over_between_calls_on_two_targets(interpreter, targets):
    _run("window", "seen = (await cu.get_state())['text']", app="Numbers")
    result = _run("screen", "print(seen)\nawait cu.click(x=1, y=2)", device="lab")
    assert result.text == '[device="lab", type="screen"]\nstate of window'
    assert targets.lab.calls[-1] == ("act", {}, [("click", {"x": 1, "y": 2})])


def test_code_with_an_action_is_refused(interpreter, targets):
    result = computer_use(type="window", action="click", args={"element": 1}, code="pass")
    assert result.is_error and result.text.startswith("BAD_ARGUMENT: send code, or action / actions, not both.")
    assert targets.app.calls == []


def test_code_is_approved_as_the_action_call_with_its_subject(targets):
    asked = tool.approval({"type": "window", "app": "Numbers", "code": "await cu.click(element=1)"})
    assert asked == Approval("computer_use controls Numbers", "window numbers")
    assert tool.rule_key({"type": "window", "app": "Numbers", "code": "pass"}) == \
        tool.rule_key({"type": "window", "app": "Numbers"}) == \
        tool.rule_key({"type": "window", "args": {"app": "Numbers"}, "code": "pass"})


def test_code_mode_browser_supports_close_tab_with_title_and_use_with_tab(monkeypatch, interpreter):
    browser = FakeProvider("browser", extras=("list_tabs", "close_tab"), authority="browser.control",
                           approval=lambda subject, steps: None)
    app = FakeProvider("window", extras=("list_apps",), approval=lambda subject, steps: None)
    install_machines(monkeypatch, [local()], {"local": [app, browser]})
    monkeypatch.setattr(code_mode, "_allowed_now", lambda other, named, subject=None: True)
    result = _run("window", "other = await cu.use(type='browser', tab='tiir3')\nawait other.close_tab(title='tiir3')",
                  app="Numbers")
    assert not result.is_error
    assert browser.calls == [("act", {"tab": "tiir3"}, [("close_tab", {})])]


# -- Work Order B5: positional arguments, progress reporting, and variable preservation --

def test_positional_arguments_cover_all_window_and_browser_forms(monkeypatch, interpreter):
    app = FakeProvider("window", extras=("paste", "menu", "open_file"), approval=app_approval,
                       locks=lambda subject, steps: Locks(exclusive=(MACHINE,)))
    browser = FakeProvider("browser", extras=("navigate", "create_tab", "evaluate", "close_tab"),
                           authority="browser.control", page_scripts=("evaluate",),
                           approval=lambda subject, steps: None)
    install_machines(monkeypatch, [local()], {"local": [app, browser]})

    win_code = "\n".join([
        "await cu.click(3)",
        "await cu.hover(4)",
        "await cu.click(100, 200)",
        "await cu.hover(150, 250)",
        "await cu.type_text('hello')",
        "await cu.paste('clip')",
        "await cu.find('Save')",
        "await cu.press_key('Return')",
        "await cu.set_value(5, 'Ada')",
        "await cu.wait(2)",
        "await cu.wait('Ready')",
        "await cu.scroll('down')",
        "await cu.menu('File > Save')",
        "await cu.open_file('/tmp/a.txt')",
    ])
    res_win = _run("window", win_code, app="Numbers")
    assert not res_win.is_error, res_win.text
    assert [call[2][0] for call in app.calls] == [
        ("click", {"element": 3}),
        ("hover", {"element": 4}),
        ("click", {"x": 100, "y": 200}),
        ("hover", {"x": 150, "y": 250}),
        ("type_text", {"text": "hello"}),
        ("paste", {"text": "clip"}),
        ("find", {"text": "Save"}),
        ("press_key", {"key": "Return"}),
        ("set_value", {"element": 5, "value": "Ada"}),
        ("wait", {"seconds": 2}),
        ("wait", {"text": "Ready"}),
        ("scroll", {"direction": "down"}),
        ("menu", {"menu_path": "File > Save"}),
        ("open_file", {"path": "/tmp/a.txt"}),
    ]

    # Also verify carried-over action names accept positional arguments cleanly.
    carried_code = "\n".join([
        "await cu.left_click(10, 20)",
        "await cu.double_click(7)",
        "await cu.type('yo')",
        "await cu.hotkey(['cmd', 'a'])",
        "await cu.sleep(0.5)",
    ])
    app.calls.clear()
    res_carried = _run("window", carried_code, app="Numbers")
    assert not res_carried.is_error, res_carried.text
    assert [call[2][0] for call in app.calls] == [
        ("click", {"x": 10, "y": 20}),
        ("click", {"element": 7, "click_count": 2}),
        ("type_text", {"text": "yo"}),
        ("press_key", {"key": "super+a"}),
        ("wait", {"seconds": 0.5}),
    ]

    browser_code = "\n".join([
        "await cu.navigate('https://example.com')",
        "await cu.create_tab('https://example.org')",
        "await cu.evaluate('1 + 1')",
        "await cu.close_tab('t1')",
    ])
    res_browser = _run("browser", browser_code)
    assert not res_browser.is_error, res_browser.text
    assert [(call[1], call[2][0]) for call in browser.calls] == [
        ({}, ("navigate", {"url": "https://example.com"})),
        ({}, ("create_tab", {"url": "https://example.org"})),
        ({}, ("evaluate", {"script": "1 + 1"})),
        ({"tab": "t1"}, ("close_tab", {})),
    ]


def test_positional_duplicate_or_invalid_arity_fails_without_dispatching(interpreter, targets):
    dup = _run("window", "await cu.click(3, element=4)", app="Numbers")
    assert dup.is_error and "BAD_ARGUMENT:" in dup.text and "click(" in dup.text
    bad_arity = _run("window", "await cu.click(1, 2, 3)", app="Numbers")
    assert bad_arity.is_error and "BAD_ARGUMENT:" in bad_arity.text and "click(" in bad_arity.text
    assert targets.app.calls == []


def test_positional_arguments_enforce_validator_and_permissions(monkeypatch, interpreter, targets):
    # Cross-app attempt with positional args is refused without dispatching.
    other = _run("window", "await cu.click(3, app='Finder')", app="Numbers")
    assert other.is_error and "BAD_ARGUMENT: this code call operates app='Numbers'" in other.text
    # Unscoped validator refuses positional click on unapproved app with rule key.
    validate = code_mode._validator(targets.app, targets.app.surface(), {}, None)
    with pytest.raises(Exception, match="window finder"):
        validate("click", {"_positional": [3], "app": "Finder"}, None)
    # Bypass judge sees resolved coordinates, not raw _positional.
    judged = []

    def judge(action, subject, step):
        judged.append((action, subject, step))
        return "deny"

    monkeypatch.setattr(code_mode, "_unrestricted", lambda tool_args: True)
    monkeypatch.setattr(code_mode, "_as_action_calls", lambda provider: judge)
    denied = _run("window", "await cu.click(100, 200)", app="Terminal")
    assert denied.is_error and "the owner's rules refuse it or ask about it" in denied.text
    assert ("click", {"app": "Terminal"}, {"x": 100, "y": 200}) in judged
    # Page scripts refused even when called positionally.
    monkeypatch.setattr(code_mode, "_unrestricted", lambda tool_args: False)
    monkeypatch.setattr(code_mode, "_no_scripts", lambda: True)
    script = _run("browser", "await cu.evaluate('document.cookie')")
    assert script.is_error and "page scripts run only in work the owner started" in script.text
    assert targets.app.calls == [] and targets.browser.calls == []


def test_single_step_error_preserves_variables_and_avoids_empty_adapter_error(monkeypatch, interpreter):
    def act(subject, steps, call):
        if steps[0][0] == "click":
            return ToolReturn(text="", is_error=True)
        return ToolReturn(text="ok")

    app = FakeProvider("window", approval=app_approval, act=act,
                       locks=lambda subject, steps: Locks(exclusive=(MACHINE,)))
    install_machines(monkeypatch, [local()], {"local": [app]})

    first = _run("window", "x = 41\nawait cu.click(3)", app="Numbers")
    assert first.is_error
    assert "GUI adapter failed" not in first.text
    assert "click failed" in first.text
    assert "RuntimeError: RuntimeError:" not in first.text

    second = _run("window", "print(x + 1)", app="Numbers")
    assert not second.is_error and second.text == "42"


def test_timeout_reports_partial_step_progress_up_to_twenty(monkeypatch, interpreter):
    from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.runner import GuiRunnerError

    def execute_timeout(code, timeout):
        if "class _Cu:" in code:
            return interpreter.runner._orig_execute(code, timeout)
        interpreter.runner._orig_execute(
            "for i in range(25):\n    await cu.click(i)\nprint('before timeout')", timeout
        )
        raise GuiRunnerError("execution deadline exceeded", stdout="before timeout\n")

    app = FakeProvider("window", approval=app_approval,
                       locks=lambda subject, steps: Locks(exclusive=(MACHINE,)))
    install_machines(monkeypatch, [local()], {"local": [app]})
    interpreter.runner._orig_execute = interpreter.runner.execute
    monkeypatch.setattr(interpreter.runner, "execute", execute_timeout)

    result = _run("window", "await cu.click(1)", app="Numbers")
    assert result.is_error
    assert "25" in result.text
    step_lines = [line for line in result.text.splitlines() if line.strip().startswith(tuple(f"{n}. " for n in range(1, 26)))]
    assert len(step_lines) == 20
    assert all("click" in line and "done" in line for line in step_lines)


def _real_interpreter(tmp_path, monkeypatch, answers):
    """Real sandboxed GuiPythonRunner + GuiBroker for end-to-end timeout / SIGINT tests."""
    from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.broker import GuiBroker
    from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.runner import GuiPythonRunner
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.model import CapabilitySet
    from openprogram.runtime.execution.recovery.effects import EffectStore
    from openprogram.runtime.execution.store import ExecutionStore

    executions = ExecutionStore(tmp_path / "effects.db")
    revision = executions.create_revision(manifest={"entrypoint": "b5-test"})
    execution = executions.create_execution(execution_id="exec", run_id="run", session_id="session",
                                            revision_id=revision.revision_id, capabilities=CapabilitySet())
    attempts = AttemptStore(executions)
    leased, reserved = attempts.lease("exec", expected_version=execution.status_version,
                                      owner_id="worker", attempt_id="attempt")
    active, _ = attempts.activate("attempt", generation=leased.generation,
                                  expected_execution_version=reserved.status_version)
    effects = EffectStore(executions)
    broker = GuiBroker(effects=effects, execution_id="exec", attempt_id="attempt",
                       generation=active.generation, invocation_id="call-1")
    runner = GuiPythonRunner(broker=broker).__enter__()

    state = {"broker": broker, "runner": runner}

    def get_runner(session, operator):
        if state["runner"]._closed:
            b = GuiBroker(effects=effects, execution_id="exec", attempt_id="attempt",
                          generation=active.generation, invocation_id="call-2")
            r = GuiPythonRunner(broker=b).__enter__()
            state["broker"], state["runner"] = b, r
        return state["broker"], state["runner"], session

    def close_slot(slot):
        state["runner"].close()

    monkeypatch.setattr(code_mode, "_runner", get_runner)
    monkeypatch.setattr(code_mode, "close", close_slot)
    monkeypatch.setattr(code_mode, "_no_scripts", lambda: False)
    monkeypatch.setattr(code_mode, "_unrestricted", lambda tool_args: False)

    def act(subject, steps, call):
        if "act" in answers:
            return answers["act"](subject, steps, call)
        return ToolReturn(text=f"did {steps[0][0]}")

    app = FakeProvider("window", approval=app_approval, act=act)
    return app, state, effects


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="strict macOS sandbox")
def test_real_timeout_preserves_variables_on_wait_loop_and_inflight_step(tmp_path, monkeypatch):
    import threading

    answers = {}
    app, state, effects = _real_interpreter(tmp_path, monkeypatch, answers)
    try:
        # 1. Timeout during await asyncio.sleep preserves variables & reports completed steps.
        r1 = code_mode.run("import asyncio\nx = 10\nawait cu.click(1)\nawait asyncio.sleep(10)",
                           app, {"app": "Numbers"}, "s", timeout=0.4)
        assert r1.is_error and "ran longer than" in r1.text
        assert "kept for the next code call" in r1.text
        assert "click" in r1.text
        assert not state["runner"]._closed
        check1 = code_mode.run("print(x)", app, {"app": "Numbers"}, "s")
        assert not check1.is_error and check1.text == "10"

        # 2. Timeout during CPU infinite loop preserves variables.
        r2 = code_mode.run("x = 20\nwhile True:\n    pass", app, {"app": "Numbers"}, "s", timeout=0.4)
        assert r2.is_error and "kept for the next code call" in r2.text
        assert not state["runner"]._closed
        check2 = code_mode.run("print(x)", app, {"app": "Numbers"}, "s")
        assert not check2.is_error and check2.text == "20"

        # 3. Timeout while waiting for an in-flight step that returns within 5s preserves variables
        #    and still settles the uncertain step.
        gate = threading.Event()

        def slow_step(subject, steps, call):
            gate.wait(0.7)
            return ToolReturn(text="late")

        answers["act"] = slow_step
        r3 = code_mode.run("x = 30\nawait cu.click(2)", app, {"app": "Numbers"}, "s", timeout=0.3)
        assert r3.is_error and "kept for the next code call" in r3.text
        assert "may or may not have been applied" in r3.text
        assert "Steps before stopping" in r3.text and "1. click: outcome unknown" in r3.text
        assert effects.list_unresolved("exec") == []
        assert not state["runner"]._closed
        answers.clear()
        check3 = code_mode.run("print(x)", app, {"app": "Numbers"}, "s")
        assert not check3.is_error and check3.text == "30"

        # 3b. Positional read action (find) that fails is recognized as a read (no uncertain effect).
        answers["act"] = lambda subject, steps, call: ToolReturn(text="Error: not found", is_error=True)
        r_read = code_mode.run("await cu.find('Missing')", app, {"app": "Numbers"}, "s")
        assert r_read.is_error and "not found" in r_read.text
        assert "may or may not have been applied" not in r_read.text
        assert effects.list_unresolved("exec") == []
        answers.clear()

        # 4. Exceeding 100 actions stops cleanly and preserves variables.
        r4 = code_mode.run("x = 40\nfor i in range(105):\n    await cu.click(1)",
                           app, {"app": "Numbers"}, "s", timeout=15)
        assert r4.is_error and "more than 100 actions" in r4.text
        assert "kept for the next code call" in r4.text
        assert not state["runner"]._closed
        check4 = code_mode.run("print(x)", app, {"app": "Numbers"}, "s")
        assert not check4.is_error and check4.text == "40"

        # 5. Swallowing BaseException forces teardown after 2s and reports variables lost.
        r5 = code_mode.run(
            "import threading\nx = 50\nev = threading.Event()\nwhile True:\n"
            "    try:\n        ev.wait(10)\n    except BaseException:\n        pass",
            app, {"app": "Numbers"}, "s", timeout=0.3,
        )
        assert r5.is_error and "starts again" in r5.text and "without the variables" in r5.text
        assert state["runner"]._closed
        check5 = code_mode.run("print('x' in globals())", app, {"app": "Numbers"}, "s")
        assert not check5.is_error and check5.text == "False"
    finally:
        state["runner"].close()


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="strict macOS sandbox")
def test_real_runner_strips_duplicate_runtime_error_prefix(tmp_path, monkeypatch):
    answers = {"act": lambda subject, steps, call: ToolReturn(text="", is_error=True)}
    app, state, _ = _real_interpreter(tmp_path, monkeypatch, answers)
    try:
        res = code_mode.run("await cu.click(3)", app, {"app": "Numbers"}, "s")
        assert res.is_error
        assert "RuntimeError: RuntimeError:" not in res.text
        assert "GUI adapter failed" not in res.text
        assert "click failed" in res.text
    finally:
        state["runner"].close()


def test_allow_any_app_lets_cu_use_switch_to_ordinary_app_but_refuses_keychain_and_browsers(monkeypatch, interpreter):
    from openprogram.host import machines, system_access
    from openprogram.programs.tools.computer_use.computer_use.desktop import backends
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import base as cu_base
    from openprogram.programs.tools.computer_use.computer_use.providers.window import (
        agents as window_agents,
        provider as window_provider,
    )
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.permissions import identity, policy, tool_authority
    from openprogram.state.user import config as user_config

    dispatched = []

    class _FakeDesktop:
        def app_name(self, query):
            return ""

        def app_key(self, query):
            return query.lower()

        def act(self, agent, action, args):
            dispatched.append((action, dict(args)))
            return f"did {action}"

        def settle(self, agent, app):
            return 0.0

        def get_state(self, agent, app, **kwargs):
            return cu_base.Observation(f"state of {app}", None, app)

    monkeypatch.setattr(backends, "backend", lambda: _FakeDesktop())
    monkeypatch.setattr(window_provider, "_rule_names", {})
    for name in ("_acted", "_seen"):
        monkeypatch.setattr(window_agents, name, {})
    cfg = {"allow_any_app": True, "refused_apps": ["SecretApp"]}
    monkeypatch.setattr(user_config, "read_config_value", lambda key, default=None: cfg if key == "computer_use" else default)
    monkeypatch.setattr(user_config, "read_config", lambda: {"computer_use": cfg})
    monkeypatch.setattr(identity, "scope_violation", lambda *a, **k: None)
    monkeypatch.setattr(policy, "can_approve", lambda req: True)
    monkeypatch.setattr(tool_authority, "decide_tool_authority",
                        lambda *a, **k: SimpleNamespace(allowed=True, reason_code="", capability=""))
    monkeypatch.setattr(system_access, "missing_access_error", lambda *a, **k: None)

    real_window = window_provider.AppProvider(machines.local_machine({}), "s", system="Darwin")
    install_machines(monkeypatch, [local()], {"local": [real_window]})

    req = SimpleNamespace(
        permission_mode="default",
        permission_rules=SimpleNamespace(allow=[], ask=[], deny=[]),
        session_id="s",
        source="web",
        surface_context=None,
        authority_tier="owner",
        principal_id="owner",
        automation=None,
        goal_trigger=False,
    )
    tok = turn_request.set_turn_request(req)
    try:
        ok = _run("window", "other = await cu.use(app='Notes')\nawait other.click(1)", app="Numbers")
        assert not ok.is_error, ok.text
        assert ("click", {"app": "Notes", "element": 1}) in dispatched

        dispatched.clear()
        for blocked in ("SecretApp", "OpenProgram", "Google Chrome"):
            denied = _run("window", f"other = await cu.use(app={blocked!r})\nawait other.click(1)", app="Numbers")
            assert denied.is_error, f"{blocked} should have been refused"
        assert dispatched == []

        for allowed in ("Keychain Access", "com.apple.keychainaccess", "1Password"):
            res = _run("window", f"other = await cu.use(app={allowed!r})\nawait other.click(1)", app="Numbers")
            assert not res.is_error, f"{allowed} should be allowed: {res.text}"
    finally:
        turn_request.reset_turn_request(tok)


def test_a_held_step_stops_the_code_and_the_steps_after_it(interpreter, targets):
    answers = iter([None, "Not sent: read what the user added.", None])
    conversation = cu_context._session_id()
    dispatch.set_hold(conversation, lambda: next(answers))
    try:
        result = _run("window", "await cu.click(element=1)\ntry:\n    await cu.click(element=2)\n"
                                "except Exception:\n    pass\nawait cu.click(element=3)", app="Numbers")
    finally:
        dispatch.set_hold(conversation, None)
    assert result.is_error and "read what the user added" in result.text
    assert [call[2] for call in targets.app.calls] == [[("click", {"element": 1})]]
