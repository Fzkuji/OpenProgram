"""Coverage for the @tool decorator + runtime layer.

Verifies the parts that govern how every future tool will behave:
schema generation, sync/async wrap, error wrap, the declared result cap,
approval gate evaluation, cache, cancel/on_update injection, and
registry filtering.
"""
from __future__ import annotations

from openprogram.runtime.agent import Agent

import asyncio
import importlib
import json
import time
from pathlib import Path
from typing import Optional

import pytest
from mcp.types import CallToolResult, ImageContent as MCPImageContent, TextContent as MCPTextContent

from openprogram.models.providers.types import AgentToolResult
from openprogram.host.backend import RunResult
from openprogram.programs._host import runtime as R
from openprogram.runtime.agent import tool_execution
from openprogram.programs._host.runtime import (
    ToolReturn,
    filter_for,
    get,
    reset_registry,
    restore_registry,
    snapshot_registry,
    function,
    tool_requires_approval,
)
from openprogram.runtime.agent.tool_schema import _build_parameters_schema, _parse_docstring
from openprogram.extensions.mcp.adapter import convert_call_result
from openprogram.models.providers.types import ImageContent, TextContent


@pytest.fixture(autouse=True)
def _isolate_registry():
    """Each test gets a fresh registry so @tool registrations don't leak.

    Snapshot the real (fully-populated) registry first, wipe it for the
    test's own registrations, then RESTORE it afterwards. A bare
    reset_registry() in teardown would leave the shared process-wide
    registry empty — and because the real tool modules are already imported
    (cached in sys.modules) their @function decorators won't re-fire — so
    every later-running test (e.g. test_session_config_tools_intent) would
    see an empty registry. Collection order is filesystem-dependent, so that
    only bit on Linux CI, not macOS. Restore keeps the isolation local."""
    saved = snapshot_registry()
    tool_execution._cache.clear()
    reset_registry()
    yield
    restore_registry(saved)
    tool_execution._cache.clear()


def _run(coro):
    """Run a coroutine to completion in a fresh event loop.

    Each test gets an isolated loop — using ``asyncio.get_event_loop``
    is deprecated in 3.10+ when no loop is running, and hits
    "Event loop is closed" once a previous test's loop got cleaned up.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# Docstring parsing
# ---------------------------------------------------------------------------

def test_parse_docstring_description_and_args() -> None:
    doc = """Run a shell command.

    Returns combined stdout/stderr/exit_code.

    Args:
        command: Shell command to execute.
        timeout: Max seconds before kill.
    """
    desc, args = _parse_docstring(doc)
    assert desc == "Run a shell command."
    assert args["command"] == "Shell command to execute."
    assert args["timeout"] == "Max seconds before kill."


def test_parse_docstring_no_args_section() -> None:
    desc, args = _parse_docstring("Just a sentence.")
    assert desc == "Just a sentence."
    assert args == {}


# ---------------------------------------------------------------------------
# Schema generation
# ---------------------------------------------------------------------------

def test_schema_basic_types() -> None:
    def fn(name: str, count: int = 5, enabled: bool = True) -> str:
        """Demo.

        Args:
            name: The name.
            count: How many.
            enabled: Whether on.
        """
        return ""
    schema = _build_parameters_schema(fn)
    assert schema["type"] == "object"
    assert schema["properties"]["name"] == {"type": "string", "description": "The name."}
    assert schema["properties"]["count"] == {"type": "integer", "description": "How many."}
    assert schema["properties"]["enabled"] == {"type": "boolean", "description": "Whether on."}
    assert schema["required"] == ["name"]


def test_schema_optional_strips_none() -> None:
    def fn(x: Optional[int] = None) -> str:
        return ""
    schema = _build_parameters_schema(fn)
    assert schema["properties"]["x"] == {"type": "integer"}
    assert "required" not in schema or "x" not in schema["required"]


def test_schema_skips_framework_kwargs() -> None:
    def fn(query: str, *, on_update=None, cancel=None) -> str:
        return ""
    schema = _build_parameters_schema(fn)
    assert set(schema["properties"].keys()) == {"query"}


# ---------------------------------------------------------------------------
# Decorator: schema + name + description
# ---------------------------------------------------------------------------

def test_decorator_extracts_name_description_schema() -> None:
    @function
    def echo(message: str, repeat: int = 1) -> str:
        """Repeat `message` `repeat` times.

        Args:
            message: The text to echo.
            repeat: Number of repetitions.
        """
        return message * repeat

    assert echo.name == "echo"
    assert "Repeat" in echo.description
    assert echo.parameters["properties"]["message"]["description"] == "The text to echo."
    assert "message" in echo.parameters["required"]
    assert get("echo") is echo


def test_decorator_with_overrides() -> None:
    @function(name="custom", description="overridden", toolset=["core"])
    def fn(x: int) -> str:
        return str(x)
    assert fn.name == "custom"
    assert fn.description == "overridden"
    # Toolset filter sees it
    assert fn in filter_for(toolset="core")


# ---------------------------------------------------------------------------
# Sync vs async + error wrap
# ---------------------------------------------------------------------------

def test_sync_function_invoked_correctly() -> None:
    @function
    def add(a: int, b: int) -> str:
        """Add two ints."""
        return str(a + b)

    result = _run(add.execute("call_1", {"a": 2, "b": 3}, None, None))
    assert result.content[0].text == "5"


def test_async_function_invoked_correctly() -> None:
    @function
    async def slow_add(a: int, b: int) -> str:
        """Add two ints, async."""
        await asyncio.sleep(0)
        return str(a + b)

    result = _run(slow_add.execute("call_1", {"a": 7, "b": 8}, None, None))
    assert result.content[0].text == "15"


def test_exception_caught_and_wrapped() -> None:
    @function
    def bad(x: int) -> str:
        """Fails."""
        raise RuntimeError("boom")

    result = _run(bad.execute("call_1", {"x": 1}, None, None))
    assert result.is_error is True
    assert result.details and "is_error" not in result.details
    assert "boom" in result.content[0].text


# ---------------------------------------------------------------------------
# The declared result cap: recorded by the tool, applied once by the loop
# ---------------------------------------------------------------------------

def _stored(result, call_id: str = "c1"):
    from types import SimpleNamespace
    from openprogram.runtime.agent.loop.tool_dispatch import _as_stored
    return _as_stored(SimpleNamespace(id=call_id, name="big", arguments={}), result)


def test_the_tool_never_cuts_its_own_text_and_records_its_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_execution, "_tool_results_dir", lambda: tmp_path)

    @function(max_result_weight=200)
    def big() -> str:
        """Huge."""
        return "Z" * 50_000

    result = _run(big.execute("c1", {}, None, None))
    assert result.content[0].text == "Z" * 50_000
    assert result.details["cap"] == 200
    assert list(tmp_path.iterdir()) == []


def test_a_result_within_the_declared_cap_is_stored_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_execution, "_tool_results_dir", lambda: tmp_path)

    @function(max_result_weight=200)
    def small() -> str:
        return "A" * 800                      # weight 200

    stored = _stored(_run(small.execute("c1", {}, None, None)))
    assert stored.content[0].text == "A" * 800
    assert list(tmp_path.iterdir()) == []


def test_the_loop_bounds_once_to_the_declared_cap_and_keeps_the_whole_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.state.store.session.weight import weight
    monkeypatch.setattr(tool_execution, "_tool_results_dir", lambda: tmp_path)

    @function(max_result_weight=200)
    def big() -> str:
        """Persist everything."""
        return "\n".join(f"line {i}" for i in range(10_000))

    whole = "\n".join(f"line {i}" for i in range(10_000))
    stored = _stored(_run(big.execute("c123", {}, None, None)), "c123")
    text = stored.content[0].text
    assert weight(text) <= 200 < weight(whole)
    persisted, = tmp_path.glob("*.txt")
    assert str(persisted) in text and persisted.read_text() == whole
    assert stored.details["output"]["full_path"] == str(persisted)
    assert stored.details["preview"] == whole[:4_000]


# ---------------------------------------------------------------------------
# ToolReturn structured output
# ---------------------------------------------------------------------------

def test_tool_return_struct() -> None:
    @function
    def info() -> ToolReturn:
        """Returns mixed content."""
        return ToolReturn(text="hello", json_data={"x": 1})

    result = _run(info.execute("c1", {}, None, None))
    assert result.content[0].text == "hello"
    assert result.details["json"] == {"x": 1}


def test_tool_return_png_bytes_are_typed_as_provider_image_content() -> None:
    @function
    def screenshot() -> ToolReturn:
        """Returns a viewport image."""
        return ToolReturn(images=[b"\x89PNG fake"])

    result = _run(screenshot.execute("c1", {}, None, None))

    assert isinstance(result.content[0], ImageContent)
    assert result.content[0].mime_type == "image/png"


def test_tool_return_error_flag() -> None:
    @function
    def failing() -> ToolReturn:
        """Marks itself as error without raising."""
        return ToolReturn(text="oops", is_error=True)

    result = _run(failing.execute("c1", {}, None, None))
    assert result.is_error is True
    assert result.details is None or "is_error" not in result.details


def test_remote_mcp_error_flag_is_typed_not_stored_in_details() -> None:
    result = convert_call_result(
        CallToolResult(
            content=[MCPTextContent(type="text", text="remote failed")],
            isError=True,
        ),
        server="remote",
        tool_name="probe",
    )

    assert result.is_error is True
    assert result.details == {"mcp_server": "remote", "mcp_tool": "probe"}


def test_a_picture_a_remote_tool_returns_reaches_the_model_as_one() -> None:
    result = convert_call_result(
        CallToolResult(content=[
            MCPTextContent(type="text", text="the page"),
            MCPImageContent(type="image", data="aGk=", mimeType="image/webp"),
        ]),
        server="remote",
        tool_name="screenshot",
    )

    assert result.content == [TextContent(text="the page"), ImageContent(data="aGk=", mime_type="image/webp")]


# ---------------------------------------------------------------------------
# Approval gate
# ---------------------------------------------------------------------------

def test_approval_static_true() -> None:
    @function(requires_approval=True)
    def dangerous() -> str:
        """Always asks."""
        return "ok"

    needs, reason = tool_requires_approval(dangerous, {})
    assert needs is True
    assert reason is None


def test_approval_callable_returns_string_reason() -> None:
    def gate(command: str) -> Optional[str]:
        if "rm" in command:
            return f"Destructive: {command}"
        return None

    @function(requires_approval=gate)
    def shell(command: str) -> str:
        """Run cmd."""
        return ""

    needs, reason = tool_requires_approval(shell, {"command": "ls"})
    assert needs is False
    needs, reason = tool_requires_approval(shell, {"command": "rm -rf /"})
    assert needs is True
    assert "Destructive" in reason


def test_approval_callable_exception_defaults_to_require() -> None:
    def angry_gate(**_):
        raise ValueError("oops")

    @function(requires_approval=angry_gate)
    def stuff() -> str:
        return ""

    needs, reason = tool_requires_approval(stuff, {})
    assert needs is True


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

def test_cache_hits() -> None:
    counter = {"n": 0}

    @function(cache=True, cache_ttl=60)
    def expensive(x: int) -> str:
        """Counts calls."""
        counter["n"] += 1
        return str(x * 2)

    _run(expensive.execute("c1", {"x": 5}, None, None))
    _run(expensive.execute("c2", {"x": 5}, None, None))
    _run(expensive.execute("c3", {"x": 6}, None, None))
    # 5 hit, 5 hit again (cache), 6 fresh = 2 actual invocations
    assert counter["n"] == 2


@pytest.mark.parametrize("registration", ["private", "global", "method"])
def test_cache_belongs_to_the_registration(registration):
    calls = []

    class Reader(Agent):
        method_options = {"read_value": {"tool": True, "cache": True, "register_globally": False}}

        def read_value(self, x: int) -> str:
            calls.append(self.label)
            return f"{self.label} {x}"

    def make(label):
        if registration == "method":
            reader = Reader()
            reader.label = label
            return reader.read_value._agent_tool

        @function(cache=True, register_globally=registration == "global")
        def read_value(x: int) -> str:
            calls.append(label)
            return f"{label} {x}"

        return read_value

    def read(tool):
        result = _run(tool.execute("call", {"x": 100}, None, None))
        assert not result.is_error
        return result.content[0].text

    first = make("old")
    assert read(first) == "old 100"
    second = make("new")
    if registration == "global":
        assert get("read_value") is second
    assert read(second) == read(second) == "new 100"
    assert read(first) == "old 100"
    assert calls == ["old", "new"]


def test_cache_does_not_keep_an_unregistered_function_alive():
    import gc
    import weakref

    def original() -> str:
        return "ok"

    reference = weakref.ref(original)
    tool = function(cache=True, register_globally=False)(original)
    assert _run(tool.execute("call", {}, None, None)).content[0].text == "ok"
    del tool, original
    gc.collect()
    assert reference() is None


def test_cache_registration_is_not_part_of_the_checkpoint():
    from types import SimpleNamespace
    from openprogram.runtime.conversation.checkpoint import runtime_contract_snapshot, validate_runtime_contract

    class Reader(Agent):
        method_options = {"read_value": {"tool": True, "cache": True, "register_globally": False}}

        def read_value(self, x: int) -> str:
            return str(x)

    def snapshot():
        @function(cache=True, register_globally=False)
        def echo(x: int) -> str:
            return str(x)

        return runtime_contract_snapshot(
            model={"id": "test", "api": "test", "provider": "test", "base_url": "local"},
            system_prompt="test", tools=[echo, Reader().read_value._agent_tool],
            request=SimpleNamespace(_execution_revision_id="test"),
        )

    validate_runtime_contract(json.loads(json.dumps(snapshot())), snapshot())


def test_cache_keeps_the_lookup_key_when_arguments_and_scope_change(monkeypatch):
    scope = ["s1", "/one"]
    calls = []
    monkeypatch.setattr(tool_execution, "_current_cache_scope", lambda: tuple(scope))

    @function(cache=True, timeout_max=5, register_globally=False)
    def change(values: list[int], timeout: float) -> str:
        calls.append(timeout)
        values.append(2)
        scope[:] = ["s2", "/two"]
        return str(len(calls))

    def run(values):
        return _run(change.execute("call", {"values": values, "timeout": 90}, None, None)).content[0].text

    assert run([1]) == "1"
    assert run([1, 2]) == "2"
    scope[:] = ["s1", "/one"]
    assert run([1]) == "1"
    scope[:] = ["s1", "/two"]
    assert run([1]) == "3"
    scope[:] = ["s2", "/one"]
    assert run([1]) == "4"
    assert calls == [5, 5, 5, 5]


def test_cache_skips_errors() -> None:
    counter = {"n": 0}

    @function(cache=True, cache_ttl=60)
    def maybe_fails(x: int) -> str:
        """Fails on x=1."""
        counter["n"] += 1
        if x == 1:
            raise RuntimeError("nope")
        return "ok"

    _run(maybe_fails.execute("c1", {"x": 1}, None, None))
    _run(maybe_fails.execute("c2", {"x": 1}, None, None))
    # Both calls invoke fn (errors not cached)
    assert counter["n"] == 2


def test_cache_skips_typed_errors_without_details() -> None:
    counter = {"n": 0}

    @function(cache=True, cache_ttl=60)
    def typed_failure() -> AgentToolResult:
        counter["n"] += 1
        return AgentToolResult(
            content=[TextContent(text="failed")],
            is_error=True,
        )

    _run(typed_failure.execute("c1", {}, None, None))
    _run(typed_failure.execute("c2", {}, None, None))

    assert counter["n"] == 2


# ---------------------------------------------------------------------------
# Cancel + on_update injection
# ---------------------------------------------------------------------------

def test_on_update_callback_received() -> None:
    seen = []

    @function
    def chatty(msg: str, *, on_update=None) -> str:
        """Emits progress."""
        on_update(f"working on {msg}")
        return "done"

    _run(chatty.execute(
        "c1", {"msg": "hi"}, None, lambda t: seen.append(t)))
    assert seen == ["working on hi"]


def test_cancel_event_threaded_in() -> None:
    @function
    def watcher(*, cancel=None) -> str:
        """Reads cancel flag."""
        return f"set={cancel.is_set()}" if cancel else "no_cancel"

    ev = asyncio.Event()
    ev.set()
    result = _run(watcher.execute("c1", {}, ev, None))
    assert result.content[0].text == "set=True"


# ---------------------------------------------------------------------------
# Timeout
# ---------------------------------------------------------------------------

def test_timeout_kills_long_tool() -> None:
    @function(timeout=0.05)
    async def slow() -> str:
        """Hangs."""
        await asyncio.Event().wait()
        return "never"

    result = _run(slow.execute("c1", {}, None, None))
    assert result.is_error is True
    assert result.details and result.details.get("timeout")
    assert "is_error" not in result.details


def test_governed_async_tool_uses_task_deadline_and_records_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing either governance call lets a strict task exceed its budget."""
    activity: list[str] = []

    def bounded(timeout, *, preemptibility):
        assert timeout is None
        assert preemptibility == "async"
        return 0.01

    monkeypatch.setattr(
        "openprogram.runtime.jobs.runner.current_job_operation_timeout", bounded,
    )
    monkeypatch.setattr(
        "openprogram.runtime.jobs.runner.record_current_job_activity",
        lambda kind: activity.append(kind) or True,
    )
    monkeypatch.setattr(
        "openprogram.runtime.jobs.runner.current_job_operation_timeout_reason",
        lambda _timeout: "budget.runtime_exhausted",
    )

    @function
    async def progress(on_update=None) -> str:
        on_update("working")
        await asyncio.Event().wait()
        return "late"

    result = _run(progress.execute("governed", {}, None, None))

    assert result.is_error is True
    assert result.details == {
        "timeout": True,
        "reason_code": "budget.runtime_exhausted",
    }
    assert activity == ["operation_start", "tool_progress"]


def test_governed_sync_tool_without_process_boundary_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wait_for timeout cannot terminate the executor thread of a sync tool."""
    from openprogram.runtime.jobs.runner import NonPreemptibleOperation

    def reject(_timeout, *, preemptibility):
        assert preemptibility == "none"
        raise NonPreemptibleOperation("error.nonpreemptible_operation")

    monkeypatch.setattr(
        "openprogram.runtime.jobs.runner.current_job_operation_timeout", reject,
    )

    @function
    def blocking() -> str:
        return "must not run"

    result = _run(blocking.execute("sync-governed", {}, None, None))

    assert result.is_error is True
    assert result.details == {"reason_code": "error.nonpreemptible_operation"}
    assert "error.nonpreemptible_operation" in result.content[0].text


def test_bash_sandbox_denial_uses_typed_error(monkeypatch) -> None:
    bash_module = importlib.import_module(
        "openprogram.programs.tools.files.bash.bash"
    )

    class DeniedBackend:
        backend_id = "local"

        def run(self, command, timeout, cwd=None):
            return RunResult(
                exit_code=1,
                stdout="",
                stderr="denied",
                sandbox_error="denied",
            )

    monkeypatch.setattr(bash_module, "get_active_backend", DeniedBackend)
    result = _run(
        bash_module.bash.execute(
            "bash-denied", {"command": "blocked"}, None, None
        )
    )

    assert result.is_error is True
    assert result.details["sandbox"]["kind"] == "denied"
    assert "is_error" not in result.details


@pytest.mark.parametrize(
    ("run_result", "detail_key"),
    [
        (RunResult(exit_code=7, stdout="", stderr="failed"), "exit_code"),
        (
            RunResult(
                exit_code=-1,
                stdout="partial",
                stderr="timed out",
                timed_out=True,
            ),
            "timeout",
        ),
    ],
)
def test_bash_execution_failures_use_typed_error(
    monkeypatch, run_result, detail_key
) -> None:
    bash_module = importlib.import_module(
        "openprogram.programs.tools.files.bash.bash"
    )

    class FailedBackend:
        backend_id = "local"

        def run(self, command, timeout, cwd=None):
            return run_result

    monkeypatch.setattr(bash_module, "get_active_backend", FailedBackend)
    result = _run(
        bash_module.bash.execute("bash-failed", {"command": "false"}, None, None)
    )

    assert result.is_error is True
    assert detail_key in result.details
    assert "is_error" not in result.details


@pytest.mark.parametrize(
    ("subprocess_result", "expected_text", "expected_reason"),
    [
        (
            {"error": "subprocess failed"},
            "subprocess failed",
            "agentic_subprocess_error",
        ),
        (
            {
                "error": "subprocess died without writing result",
                "killed": True,
                "signal": 11,
            },
            "subprocess died without writing result",
            "agentic_subprocess_error",
        ),
        (
            {"killed": True, "signal": 9},
            "[cancelled by user]",
            "agentic_subprocess_cancelled",
        ),
        (
            {
                "error": "agentic subprocess timed out after 90 seconds",
                "killed": True,
                "timed_out": True,
                "progress": {"events": 2, "steps": ["plan: completed"]},
            },
            "agentic subprocess timed out after 90 seconds",
            "agentic_subprocess_timeout",
        ),
    ],
)
def test_agentic_subprocess_failure_reaches_agent_loop_as_typed_error(
    monkeypatch, subprocess_result, expected_text, expected_reason
) -> None:
    from contextlib import nullcontext

    import openprogram.runtime.conversation.process_runner as process_runner
    import openprogram.runtime.context.session_database as session_db
    import openprogram.runtime.execution.projections.dag as exec_dag
    from openprogram.runtime.agent.loop.session import AgentSession
    from openprogram.runtime.conversation.turn_runtime.runtime_attach import (
        _wrap_agentic_runtime_block,
    )
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.models.providers.types import AgentTool
    from openprogram.models.providers.types import (
        AssistantMessage,
        EventDone,
        EventStart,
        Model,
        ToolCall,
        ToolResultMessage,
    )

    class FakeDB:
        def invalidate_cache(self, session_id):
            pass

    async def original_execute(call_id, args, cancel, on_update):
        return AgentToolResult(content=[TextContent(text="original")])

    tool = AgentTool(
        name="agentic_probe",
        description="probe",
        parameters={"type": "object", "properties": {}},
        label="probe",
        execute=original_execute,
    )
    setattr(tool, "_is_agent_method", True)
    monkeypatch.setattr(
        process_runner,
        "run_agent_method_in_subprocess",
        lambda **kwargs: subprocess_result,
    )
    monkeypatch.setattr(session_db, "default_db", lambda: FakeDB())
    monkeypatch.setattr(exec_dag, "live_progress", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(exec_dag, "build_exec_dag", lambda *a, **kw: None)

    wrapped = _wrap_agentic_runtime_block(
        tool,
        TurnRequest(
            session_id="typed-error",
            user_text="",
            agent_id="main",
            source="web",
        ),
        lambda event: None,
        "assistant-1",
    )

    def assistant(content, stop_reason):
        return AssistantMessage(
            content=content,
            api="openai-completions",
            provider="openai",
            model="fake",
            stop_reason=stop_reason,
            timestamp=int(time.time() * 1000),
        )

    replies = [
        assistant(
            [ToolCall(id="call-1", name="agentic_probe", arguments={})],
            "toolUse",
        ),
        assistant([TextContent(text="done")], "stop"),
    ]
    call_index = 0

    def stream_fn(model, context, options):
        nonlocal call_index
        reply = replies[min(call_index, len(replies) - 1)]
        call_index += 1

        async def generate():
            yield EventStart(partial=reply)
            yield EventDone(reason=reply.stop_reason, message=reply)

        return generate()

    session = AgentSession(
        model=Model(
            id="fake",
            name="fake",
            api="openai-completions",
            provider="openai",
            base_url="https://example.invalid/v1",
        ),
        tools=[wrapped],
    )
    session._agent.stream_fn = stream_fn
    _run(session.run("go"))

    results = [
        message
        for message in session._agent.state.messages
        if isinstance(message, ToolResultMessage)
    ]
    assert len(results) == 1
    assert results[0].content[0].text == expected_text
    assert results[0].is_error is True
    assert results[0].details["reason_code"] == expected_reason
    if subprocess_result.get("killed"):
        assert results[0].details["killed"] is True
    if subprocess_result.get("signal") is not None:
        assert results[0].details["signal"] == subprocess_result["signal"]
    if subprocess_result.get("timed_out"):
        assert results[0].details["timed_out"] is True
        assert results[0].details["progress"] == subprocess_result["progress"]


def test_worker_resident_agentic_tool_does_not_spawn(monkeypatch) -> None:
    from contextlib import nullcontext

    import openprogram.runtime.conversation.process_runner as process_runner
    import openprogram.runtime.context.session_database as session_db
    import openprogram.runtime.execution.projections.dag as exec_dag
    from openprogram.runtime.conversation.turn_runtime.runtime_attach import (
        _wrap_agentic_runtime_block,
    )
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.models.providers.types import AgentTool

    class FakeDB:
        def invalidate_cache(self, session_id):
            pass

    calls = []

    async def original_execute(call_id, args, cancel, on_update):
        calls.append((call_id, args))
        return AgentToolResult(content=[TextContent(text="worker")])

    tool = AgentTool(
        name="worker_probe",
        description="probe",
        parameters={"type": "object", "properties": {}},
        label="probe",
        execute=original_execute,
    )
    setattr(tool, "_is_agent_method", True)
    setattr(tool, "_run_in_worker", True)
    monkeypatch.setattr(
        process_runner,
        "run_agent_method_in_subprocess",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("spawned")),
    )
    monkeypatch.setattr(session_db, "default_db", lambda: FakeDB())
    monkeypatch.setattr(exec_dag, "live_progress", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(exec_dag, "build_exec_dag", lambda *a, **kw: None)

    wrapped = _wrap_agentic_runtime_block(
        tool,
        TurnRequest(
            session_id="worker-resident",
            user_text="",
            agent_id="main",
            source="web",
        ),
        lambda event: None,
        "assistant-1",
    )
    result = _run(wrapped.execute("call-1", {}, None, None))

    assert result.content[0].text == "worker"
    assert calls == [("call-1", {})]


@pytest.mark.parametrize("reports_runtime_id", [True, False])
@pytest.mark.parametrize(
    ("initial_status", "subprocess_out", "expected_status"),
    [
        ("running", {}, "completed"),
        ("running", {"error": "child failed"}, "error"),
        ("running", {"killed": True}, "interrupted"),
        ("cancelling", {"killed": True}, "cancelled"),
        ("completed", {"error": "late failure"}, "completed"),
        ("error", {}, "error"),
        ("interrupted", {}, "interrupted"),
        ("cancelled", {}, "cancelled"),
    ],
)
def test_gui_agent_parent_cleanup_failure_reaches_message_result(
    monkeypatch,
    tmp_path,
    reports_runtime_id,
    initial_status,
    subprocess_out,
    expected_status,
) -> None:
    from contextlib import nullcontext

    import openprogram.runtime.conversation.process_runner as process_runner
    import openprogram.runtime.context.session_database as session_db
    import openprogram.runtime.execution.projections.dag as exec_dag
    from openprogram.runtime.conversation.turn_runtime.runtime_attach import (
        _wrap_agentic_runtime_block,
    )
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.models.providers.types import AgentTool
    from openprogram.runtime.agent.scopes.state import create_pending_call_node
    from openprogram.state.store import SessionNodeWriter, SessionStore

    store = SessionStore(tmp_path / "sessions-git")
    store.create_session("gui-cleanup", "main", title="t")
    writer = SessionNodeWriter(store, "gui-cleanup")

    async def original_execute(call_id, args, cancel, on_update):
        raise AssertionError("gui_agent should run in the subprocess")

    tool = AgentTool(
        name="gui_agent",
        description="probe",
        parameters={"type": "object", "properties": {}},
        label="probe",
        execute=original_execute,
    )
    setattr(tool, "_is_agent_method", True)
    cleanup_result = {
        "status": "infeasible",
        "success": False,
        "infeasible_declared": True,
        "reason_code": "page_cleanup_failed",
        "summary": (
            "The agent-created background Page could not be confirmed closed."
        ),
        "handoff_instruction": "Close the remaining background Page.",
    }

    def run_subprocess(**kwargs):
        node = create_pending_call_node(
            pending_id="gui-call",
            function_name="gui_agent",
            arguments={"task": "inspect", "surface": "browser"},
            expose="io",
            caller="assistant-1",
            store=writer,
        )
        assert node is not None
        writer.append(node)
        original_result = {"status": "succeeded", "success": True}
        original_metadata = {"status": initial_status}
        if initial_status in {"cancelling", "cancelled"}:
            original_metadata["reason_code"] = "cancel.user"
        if initial_status == "error":
            original_metadata["error"] = "original failure"
        if initial_status in {"completed", "error", "interrupted", "cancelled"}:
            original_metadata["finished_at"] = 123.0
        writer.update(
            "gui-call",
            output=original_result,
            metadata=original_metadata,
        )
        child_result = {
            "page_cleanup_failed": True,
            "page_cleanup_result": cleanup_result,
            **subprocess_out,
        }
        if reports_runtime_id:
            child_result.update({
                "ok": True,
                "runtime_msg_id": "gui-call",
                "text": json.dumps({"status": "succeeded", "success": True}),
            })
        return child_result

    monkeypatch.setattr(
        process_runner,
        "run_agent_method_in_subprocess",
        run_subprocess,
    )
    monkeypatch.setattr(session_db, "default_db", lambda: store)
    monkeypatch.setattr(exec_dag, "live_progress", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(exec_dag, "build_exec_dag", lambda *a, **kw: None)

    wrapped = _wrap_agentic_runtime_block(
        tool,
        TurnRequest(
            session_id="gui-cleanup",
            user_text="",
            agent_id="main",
            source="web",
        ),
        lambda event: None,
        "assistant-1",
    )
    result = _run(wrapped.execute(
        "call-1",
        {"task": "inspect", "surface": "browser"},
        None,
        None,
    ))

    assert json.loads(result.content[0].text) == cleanup_result
    assert result.details == cleanup_result
    assert result.is_error is False
    persisted = next(
        item for item in store.get_nodes("gui-cleanup") if item.id == "gui-call"
    )
    assert persisted.metadata["status"] == expected_status
    assert persisted.output == cleanup_result
    if initial_status in {"cancelling", "cancelled"}:
        assert persisted.metadata["reason_code"] == "cancel.user"
    if initial_status == "error":
        assert persisted.metadata["error"] == "original failure"
    if initial_status in {"completed", "error", "interrupted", "cancelled"}:
        assert persisted.metadata["finished_at"] == 123.0
    else:
        assert persisted.metadata["finished_at"] > 0


def test_approval_wrapper_preserves_worker_resident_marker() -> None:
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
    from openprogram.models.providers.types import AgentTool

    async def execute(call_id, args, cancel, on_update):
        return AgentToolResult(content=[TextContent(text="worker")])

    tool = AgentTool(
        name="worker_probe",
        description="probe",
        parameters={"type": "object", "properties": {}},
        label="probe",
        execute=execute,
    )
    setattr(tool, "_is_agent_method", True)
    setattr(tool, "_run_in_worker", True)

    wrapped = wrap_with_approval(
        tool,
        TurnRequest(
            session_id="worker-resident",
            user_text="",
            agent_id="main",
            source="web",
        ),
        lambda event: None,
    )

    assert getattr(wrapped, "_run_in_worker", False) is True


# ---------------------------------------------------------------------------
# Registry + toolset + unsafe_in
# ---------------------------------------------------------------------------

def test_registry_filter_by_toolset_and_source() -> None:
    @function(toolset=["core"])
    def safe() -> str:
        """OK in any channel."""
        return ""

    @function(toolset=["core"], unsafe_in=["wechat"])
    def bash_like() -> str:
        """Hidden in wechat."""
        return ""

    core = filter_for(toolset="core")
    assert {t.name for t in core} == {"safe", "bash_like"}

    in_wechat = filter_for(toolset="core", source="wechat")
    assert {t.name for t in in_wechat} == {"safe"}


def test_registry_filter_by_explicit_names() -> None:
    @function
    def a() -> str:
        return ""

    @function
    def b() -> str:
        return ""

    @function
    def c() -> str:
        return ""

    picked = filter_for(names=["a", "c", "missing"])
    assert {t.name for t in picked} == {"a", "c"}




# ---------------------------------------------------------------------------
# Layer 1 — available_if (Claude Code "conditional import" equivalent)
# ---------------------------------------------------------------------------

def test_available_if_false_skips_registration() -> None:
    """A function decorated with ``available_if=lambda: False`` is
    never registered. ``get(name)`` returns None for the rest of the
    process, mirroring Claude Code's ``feature(...) ? require(...) : []``
    pattern."""
    @function(name="ant_only", available_if=lambda: False)
    def ant_only() -> str:
        return "x"
    assert get("ant_only") is None


def test_available_if_true_registers_normally() -> None:
    @function(name="generally_available", available_if=lambda: True)
    def fn() -> str:
        """Always on."""
        return "x"
    assert get("generally_available") is not None


def test_available_if_exception_treats_as_false() -> None:
    """If the predicate raises, we fail closed — skip registration so
    a misconfigured feature doesn't expose its tool by accident."""
    @function(name="broken_gate", available_if=lambda: 1 / 0)
    def fn() -> str:
        return "x"
    assert get("broken_gate") is None


# ---------------------------------------------------------------------------
# Layer 6 — defer + tool_search (Claude Code "shouldDefer" equivalent)
# ---------------------------------------------------------------------------

def test_defer_sidecar_set() -> None:
    @function(name="rare", defer=True)
    def rare() -> str:
        """A deferred tool."""
        return "x"
    t = get("rare")
    assert t is not None
    assert getattr(t, "_defer") is True


def test_split_partitions_provider_vs_catalog() -> None:
    from openprogram.programs._host.tool_search import split_tools_for_dispatch

    @function(name="common")
    def common() -> str:
        """Always shipped with full schema."""
        return "x"

    @function(name="rare2", defer=True)
    def rare() -> str:
        """Only loaded on demand."""
        return "x"

    provider, catalog = split_tools_for_dispatch([get("common"), get("rare2")], ())
    assert [t.name for t in provider] == ["common"]
    assert catalog == [("rare2", "Only loaded on demand.")]


def test_tool_search_promotes_deferred_into_provider_list() -> None:
    from openprogram.models.providers.types import ToolResultMessage
    from openprogram.programs._host.tool_search import (
        loaded_tools,
        split_tools_for_dispatch,
        tool_search,
    )

    @function(name="lazy_tool", defer=True)
    def lazy() -> str:
        """Loaded only when asked."""
        return "x"

    result = _run(tool_search.execute(
        "c1", {"select": "select:lazy_tool"}, None, None
    ))
    assert "Loaded 1 deferred tool" in result.content[0].text

    # The next request reads the load from the search result in its messages.
    message = ToolResultMessage(tool_call_id="c1", tool_name="tool_search",
                                content=result.content, details=result.details, timestamp=0)
    assert split_tools_for_dispatch([get("lazy_tool")], ())[0] == []
    provider, catalog = split_tools_for_dispatch([get("lazy_tool")], loaded_tools([message]))
    assert [t.name for t in provider] == ["lazy_tool"]
    # Still named in the prompt: loading a tool must not change the prompt.
    assert catalog == [("lazy_tool", "Loaded only when asked.")]


def test_tool_search_handles_unknown_names() -> None:
    from openprogram.programs._host.tool_search import tool_search
    result = _run(tool_search.execute(
        "c1", {"select": "select:no_such_tool"}, None, None
    ))
    text = result.content[0].text
    assert "Loaded" not in text
    assert text.startswith("No tool named no_such_tool is offered")
    # The same words travel as the note, for a wire that sends no text.
    assert result.details == {"note": text}


def test_tool_search_capitalized_names_use_only_current_scope() -> None:
    from openprogram.programs._host import runtime
    from openprogram.programs._host.tool_search import install_allowed_tool_names, tool_search

    @function(name="bash")
    def bash() -> str:
        return "ok"

    @function(name="read")
    def read() -> str:
        return "ok"

    token = install_allowed_tool_names({"tool_search", "bash", "read"})
    try:
        text = _run(tool_search.execute(
            "c1", {"select": "select:Bash,Read,Write"}, None, None
        )).content[0].text
    finally:
        runtime._allowed_tool_names.reset(token)

    assert "`bash` is already callable" in text
    assert "`read` is already callable" in text
    assert "No tool named Write is offered" in text and "`write`" not in text


def test_tool_search_cannot_load_program_outside_resolved_scope() -> None:
    from openprogram.programs._host.tool_search import install_allowed_tool_names, tool_search

    @function(name="allowed_report", defer=True)
    def allowed_report() -> str:
        return "allowed"

    @function(name="private_report", defer=True)
    def private_report() -> str:
        return "private"

    token = install_allowed_tool_names({"tool_search", "allowed_report"})
    try:
        explicit = _run(tool_search.execute(
            "c1", {"select": "select:private_report"}, None, None
        )).content[0].text
        keyword = _run(tool_search.execute(
            "c2", {"select": "report", "max_results": 5}, None, None
        )).content[0].text
    finally:
        R._allowed_tool_names.reset(token)

    assert explicit.startswith("No tool named private_report is offered")
    assert "private_report" not in keyword
    assert "allowed_report" in keyword


def test_a_loaded_tool_whose_server_disconnects_stays_and_says_why() -> None:
    """Deferred-tools A5: the array keeps the loaded definition, a call says
    the server is disconnected, and a reconnect brings the real tool back."""
    from openprogram.models.providers.shared.tool_loads import loaded_records
    from openprogram.models.providers.types import ToolResultMessage
    from openprogram.programs._host.runtime import _departed, mark_unavailable, unregister
    from openprogram.programs._host.tool_search import split_tools_for_dispatch, tool_search

    @function(name="linear__create_issue", defer=True)
    def create_issue(title: str) -> str:
        """Create a Linear issue."""
        return f"created {title}"

    real = get("linear__create_issue")
    result = _run(tool_search.execute("c1", {"select": "select:linear__create_issue"}, None, None))
    messages = [ToolResultMessage(tool_call_id="c1", tool_name="tool_search", content=result.content,
                                  details=result.details, timestamp=0)]
    records = loaded_records(messages)
    names = list(records)
    before, _ = split_tools_for_dispatch([real], names, records)

    mark_unavailable(["linear__create_issue"], "MCP server 'linear' is disconnected")
    unregister("linear__create_issue")
    after, catalog = split_tools_for_dispatch([], names, records)
    assert [(t.name, t.description, t.parameters) for t in after] == \
        [(t.name, t.description, t.parameters) for t in before]
    assert catalog == []
    called = _run(after[0].execute("c2", {"title": "x"}, None, None))
    assert called.is_error
    assert called.content[0].text == ("Tool linear__create_issue is unavailable: "
                                      "MCP server 'linear' is disconnected.")

    R.register(real)
    assert "linear__create_issue" not in _departed
    again, _ = split_tools_for_dispatch([get("linear__create_issue")], names, records)
    assert again == [real]


def test_a_stopped_or_failed_search_loads_nothing() -> None:
    from openprogram.models.providers.shared.tool_loads import loaded_tools
    from openprogram.models.providers.types import TextContent as TC, ToolResultMessage

    record = {"loads": [{"name": "cron", "definition": {"name": "cron", "description": "",
                                                        "parameters": {"type": "object"}}}]}
    stopped = ToolResultMessage(tool_call_id="c1", tool_name="tool_search", content=[TC(text="stopped")],
                                details={**record, "stopped": {"reason_code": "cancel.user"}}, timestamp=0)
    failed = ToolResultMessage(tool_call_id="c2", tool_name="tool_search", content=[TC(text="x")],
                               details=record, is_error=True, timestamp=0)
    assert loaded_tools([stopped, failed]) == []


def test_deferred_catalog_text_format() -> None:
    """Turn-start context names the deferred tools, without descriptions."""
    from openprogram.programs._host.tool_search import deferred_catalog_text
    block = deferred_catalog_text([("CronCreate", "Create a cron job"),
                                    ("WebFetch",   "Fetch a URL")])
    assert "deferred tools" in block
    assert "tool_search" in block, "must name the actual registered tool"
    assert "2" in block
    assert "CronCreate, WebFetch" in block
    assert "Create a cron job" not in block
    assert "keyword" in block.lower()

    # Empty input → empty string (so callers can unconditionally concat).
    assert deferred_catalog_text([]) == ""


# ---------------------------------------------------------------------------
# Agent method bridge — shared registry
# ---------------------------------------------------------------------------

def test_agent_method_registers_into_shared_registry() -> None:
    """An Agent method should produce an AgentTool entry in
    ``openprogram.programs._host.runtime._registry`` so the dispatcher
    treats it identically to @function-decorated tools (toolset
    membership, 6 gating layers, deferred loading)."""
    from openprogram.runtime.agent import Agent

    class _MyAgenticToolAgent(Agent):
        method_options = {'my_agentic_tool': {'toolset': ["core"], 'description': "Test agentic function registered as a tool.", 'tool': True, 'expose': 'io', 'capture_io': True, 'name': 'my_agentic_tool'}}

        def my_agentic_tool(self, question: str) -> str:
            """One-line description for the LLM."""
            return f"answered: {question}"

    _MyAgenticToolAgent().my_agentic_tool

    t = get("my_agentic_tool")
    assert t is not None, "agent_method should appear in _registry"
    assert t.description.startswith("Test agentic"), \
        "description override should win over docstring"
    # Sidecar attrs forwarded from agentic kwargs
    assert getattr(t, "_check_fn", None) is None
    assert getattr(t, "_defer", False) is False
    # Toolset membership picked up by Hermes-style filter
    assert t in filter_for(toolset="core")


def test_agent_method_as_tool_false_skips_registration() -> None:
    """``as_tool=False`` keeps the agentic semantics (DAG, inner agent
    loop) but does NOT expose the function to the LLM."""
    from openprogram.runtime.agent import Agent

    class _PrivateHelperAgent(Agent):
        method_options = {'private_helper': {'name': "private_helper", 'tool': False, 'expose': 'io', 'capture_io': True}}

        def private_helper(self, x: str) -> str:
            """Should NOT appear in tool registry."""
            return x

    _PrivateHelperAgent().private_helper

    assert get("private_helper") is None


def test_agent_method_register_globally_false() -> None:
    """``register_globally=False`` skips the shared AgentTool registry
    but still attaches the wrapper to the instance (so Python-direct
    invoke still works). Mirror of @function's ``register_globally`` kwarg."""
    from openprogram.runtime.agent import Agent

    class _OffGridAgent(Agent):
        method_options = {'off_grid': {'register_globally': False, 'name': "off_grid", 'tool': True, 'expose': 'io', 'capture_io': True}}

        def off_grid(self, x: str) -> str:
            """Should not appear in shared _registry."""
            return f"local-{x}"

    off_grid = _OffGridAgent().off_grid

    # Not in the shared registry — dispatcher can't find it
    assert get("off_grid") is None
    # …but still callable as Python and the sidecar AgentTool exists
    # (in case some local caller wants to drive it manually)
    assert off_grid._agent_tool is not None
    assert off_grid._agent_tool.name == "off_grid"


def test_agent_method_tool_visible_false_registers_unexposed() -> None:
    """``tool_visible=False`` wires Layer-2 exposure through the
    decorator: the tool registers (Python-callable, in _registry) but
    stays out of ``exposed_names()`` — the "user-visible, agent-tool
    invisible" contract auto_workflow needs."""
    from openprogram.runtime.agent import Agent
    from openprogram.programs._host.runtime import exposed_names

    class _UserOnlyProbeAgent(Agent):
        method_options = {'user_only_probe': {'tool_visible': False, 'name': "user_only_probe", 'tool': True, 'expose': 'io', 'capture_io': True}}

        def user_only_probe(self, x: str) -> str:
            return x

    _UserOnlyProbeAgent().user_only_probe

    assert get("user_only_probe") is not None
    assert "user_only_probe" not in exposed_names()

    class _DefaultVisibleProbeAgent(Agent):
        method_options = {'default_visible_probe': {'name': "default_visible_probe", 'tool': True, 'expose': 'io', 'capture_io': True}}

        def default_visible_probe(self, x: str) -> str:
            return x

    _DefaultVisibleProbeAgent().default_visible_probe

    assert "default_visible_probe" in exposed_names()


def test_agent_method_available_if_false_remains_callable_without_registration() -> None:
    """An unavailable method remains callable and does not register a tool."""
    from openprogram.runtime.agent import Agent

    class _GatedAgent(Agent):
        method_options = {'gated': {'available_if': lambda: False, 'name': "gated_agentic", 'tool': True, 'expose': 'io', 'capture_io': True}}

        def gated(self, x: str) -> str:
            return x

    gated = _GatedAgent().gated

    assert gated('value') == 'value'
    assert get("gated_agentic") is None


# ---------------------------------------------------------------------------
# Layer 2 — exposure (registration-driven, opt out with expose=False)
# ---------------------------------------------------------------------------

def test_exposure_is_registration_driven() -> None:
    """Layer 2 is registration-driven: a normally-registered tool is
    exposed without any whitelist edit; ``expose=False`` hides it from
    every LLM-facing query (agent_tools / get_agent_tool /
    list_registered_agent_tools) while keeping it in the registry."""
    import openprogram.programs as F

    @function(name="exposed_probe")
    def p1() -> str:
        return "x"

    @function(name="hidden_probe", expose=False)
    def p2() -> str:
        return "x"

    # Exposed by registration; hidden by expose=False — no TOOLSETS edit.
    names = [t.name for t in F.agent_tools(names=["exposed_probe", "hidden_probe"])]
    assert names == ["exposed_probe"]
    assert F.get_agent_tool("exposed_probe") is not None
    assert F.get_agent_tool("hidden_probe") is None
    listed = F.list_registered_agent_tools()
    assert "exposed_probe" in listed
    assert "hidden_probe" not in listed


def test_full_preset_is_exactly_the_exposed_universe() -> None:
    """``full`` is computed, not written down: it resolves to exactly
    ``exposed_names()``, so a freshly registered tool is in it with no
    edit to any list."""
    import openprogram.programs as F
    from openprogram.programs._host.runtime import exposed_names

    @function(name="full_preset_probe")
    def p() -> str:
        return "x"

    resolved = {t.name for t in F.agent_tools(toolset="full",
                                              include_disabled=True)}
    assert resolved == exposed_names()
    assert "full_preset_probe" in resolved


def test_full_preset_leaks_no_private_helper(monkeypatch) -> None:
    """Private helpers stay out of ``full``: leaf tools opt out with
    ``expose=False``, and internal Agent methods with
    ``as_tool=False`` never enter the shared registry at all. Deleting
    the hand-written whitelist must not let either reach the LLM."""
    import openprogram.programs as F

    class _FullPresetAgenticPrivateProbeAgent(Agent):
        method_options = {'full_preset_agentic_private_probe': {'tool': False, 'expose': 'io', 'capture_io': True, 'name': 'full_preset_agentic_private_probe'}}

        def full_preset_agentic_private_probe(self, ) -> str:
            return "private"

    full_preset_agentic_private_probe = _FullPresetAgenticPrivateProbeAgent().full_preset_agentic_private_probe

    @function(name="full_preset_private_probe", expose=False)
    def p() -> str:
        return "x"

    resolved = {t.name for t in F.agent_tools(toolset="full",
                                              include_disabled=True)}
    assert "full_preset_private_probe" not in resolved
    assert full_preset_agentic_private_probe() == 'private'
    assert 'full_preset_agentic_private_probe' not in resolved
    assert get('full_preset_agentic_private_probe') is None


def test_exposure_disabled_via_monkeypatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Setting ``_exposed_set`` to return ``None`` disables the exposure
    filter entirely (a test-harness escape hatch)."""
    import openprogram.programs as F

    @function(name="probe_hidden_expose_false", expose=False)
    def p() -> str:
        return "x"

    # expose=False → hidden by default.
    assert F.get_agent_tool("probe_hidden_expose_false") is None

    monkeypatch.setattr(F, "_exposed_set", lambda: None)
    # Filter disabled → even an expose=False tool resolves.
    assert F.get_agent_tool("probe_hidden_expose_false") is not None


@pytest.mark.parametrize("expose", ["hidden", "io", "llm", "full"])
@pytest.mark.parametrize("live_permission", [True, False])
def test_dispatcher_wrappers_preserve_tool_dag_exposure(expose, live_permission):
    from openprogram.runtime.conversation.turn_runtime.runtime_attach import _wrap_agentic_runtime_block
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
    from openprogram.models.providers.types import AgentTool

    async def execute(call_id, args, cancel, on_update):
        raise AssertionError("Wrapping must not execute the tool")

    tool = AgentTool(name="private_probe", description="probe", label="probe",
                     parameters={"type": "object", "properties": {}}, execute=execute)
    tool._is_agent_method = True
    tool._dag_expose = expose
    request = TurnRequest(session_id="exposure", user_text="", agent_id="main", source="web")
    wrapped = _wrap_agentic_runtime_block(tool, request, lambda event: None, "assistant")
    approved = wrap_with_approval(wrapped, request, lambda event: None, _live=live_permission)
    assert getattr(wrapped, "_dag_expose", None) == expose
    assert getattr(approved, "_dag_expose", None) == expose
