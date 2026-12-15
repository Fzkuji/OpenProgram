"""``App`` commands: which parameter gets the cancel event, one argument check for
the command line, ``call``/``acall`` and MCP, and the MCP tool's result."""
from __future__ import annotations

import asyncio
import enum
import io
import json
import threading
from typing import Any, Literal, TypedDict

import pytest

from openprogram import App, Cancelled, check_cancelled
from openprogram.interfaces.app import CommandArgumentError


def _mcp_call(app: App, name: str, arguments: dict[str, Any]) -> Any:
    import mcp.types as mcp_types

    server = app.build_mcp_server()

    async def _run() -> Any:
        await server.request_handlers[mcp_types.ListToolsRequest](
            mcp_types.ListToolsRequest(method="tools/list"))
        req = mcp_types.CallToolRequest(
            method="tools/call",
            params=mcp_types.CallToolRequestParams(name=name, arguments=arguments),
        )
        return (await server.request_handlers[mcp_types.CallToolRequest](req)).root

    return asyncio.run(_run())


def _mcp_tools(app: App) -> dict[str, Any]:
    import mcp.types as mcp_types

    server = app.build_mcp_server()
    result = asyncio.run(server.request_handlers[mcp_types.ListToolsRequest](
        mcp_types.ListToolsRequest(method="tools/list"))).root
    return {tool.name: tool for tool in result.tools}


def test_a_parameter_named_signal_with_a_data_type_is_an_argument() -> None:
    app = App("audio")

    @app.command
    def process(signal: str, gain: float = 1.0, cancel: threading.Event | None = None) -> dict:
        """Process one input signal."""
        return {"signal": signal, "gain": gain, "event": isinstance(cancel, threading.Event)}

    schema = app.schema("process")["inputSchema"]
    assert set(schema["properties"]) == {"signal", "gain"}
    assert app.call("process", {"signal": "mic1"}) == {"signal": "mic1", "gain": 1.0, "event": True}

    out = io.StringIO()
    assert app.main(["process", "--signal", "mic2", "--json"], stdout=out, stderr=io.StringIO()) == 0
    assert json.loads(out.getvalue())["signal"] == "mic2"
    assert json.loads(_mcp_call(app, "process", {"signal": "mic3"}).content[0].text)["signal"] == "mic3"


def test_an_unannotated_cancel_parameter_still_receives_the_event() -> None:
    app = App("legacy")

    @app.command
    def wait(n: int, cancel=None) -> bool:
        """Wait."""
        return isinstance(cancel, threading.Event)

    assert "cancel" not in app.schema("wait")["inputSchema"]["properties"]
    assert app.call("wait", {"n": 1}) is True
    with pytest.raises(CommandArgumentError, match="cancel event"):
        app.call("wait", {"n": 1, "cancel": True})


class Runtime:
    """Stands for any object a JSON value cannot carry."""


def test_registration_rejects_what_could_only_fail_later() -> None:
    app = App("strict")

    def uses_runtime(query: str, runtime: Runtime | None = None) -> str:
        return query

    with pytest.raises(TypeError, match="parameter 'runtime' is annotated"):
        app.add_command(uses_runtime)

    def has_json(json: bool = False) -> None:
        return None

    with pytest.raises(ValueError, match="--json flag"):
        app.add_command(has_json)

    def two_events(a: threading.Event, b: asyncio.Event) -> None:
        return None

    with pytest.raises(TypeError, match="more than one parameter"):
        app.add_command(two_events)
    assert app.commands == {}


def test_call_cli_and_mcp_check_arguments_the_same_way() -> None:
    app = App("check")

    @app.command
    def count(n: int, mode: Literal["a", "b"] = "a") -> int:
        """Count."""
        return n

    for bad, reason in (
        ({"n": "three"}, "is not of type 'integer'"),
        ({"n": 1, "extra": 1}, "'extra' was unexpected"),
        ({}, "'n' is a required property"),
        ({"n": 1, "mode": "c"}, "is not one of"),
    ):
        with pytest.raises(CommandArgumentError, match=reason):
            app.call("count", bad)
        result = _mcp_call(app, "count", bad)
        assert result.isError is True
        assert result.content[0].text.startswith("Input validation error:")
        assert reason.strip("'") .split("'")[0] in result.content[0].text

    err = io.StringIO()
    assert app.main(["count", "--n", "x"], stdout=io.StringIO(), stderr=err) == 2


class Speed(enum.Enum):
    FAST = "fast"
    SLOW = "slow"


class Window(TypedDict, total=False):
    start: int
    end: int


def test_enum_and_typeddict_parameters() -> None:
    app = App("typed")

    @app.command
    def tune(speed: Speed, window: Window | None = None) -> str:
        """Tune."""
        return f"{speed.name}:{(window or {}).get('start', 0)}"

    schema = app.schema("tune")["inputSchema"]["properties"]
    assert schema["speed"] == {"enum": ["fast", "slow"]}
    assert app.call("tune", {"speed": "slow", "window": {"start": 3}}) == "SLOW:3"
    with pytest.raises(CommandArgumentError):
        app.call("tune", {"speed": "fast", "window": {"start": "x"}})


def test_async_commands_run_from_inside_an_event_loop() -> None:
    app = App("loop")

    @app.command
    async def ping(n: int) -> int:
        """Ping."""
        await asyncio.sleep(0)
        return n

    @app.command
    def plain(n: int) -> int:
        """Plain."""
        return n * 2

    async def main() -> tuple[int, int, int]:
        return app.call("ping", {"n": 1}), await app.acall("ping", {"n": 2}), await app.acall("plain", {"n": 3})

    assert asyncio.run(main()) == (1, 2, 6)
    assert app.call("ping", {"n": 4}) == 4


def test_cancelling_acall_sets_the_command_event() -> None:
    app = App("cancel")
    started, finished = threading.Event(), threading.Event()
    seen: dict[str, bool] = {}

    @app.command
    def long_task(cancel: threading.Event) -> str:
        """Run until cancelled."""
        started.set()
        seen["stopped"] = cancel.wait(5)
        finished.set()
        return "done"

    async def main() -> None:
        task = asyncio.ensure_future(app.acall("long_task"))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert finished.wait(5)
    assert seen == {"stopped": True}


def test_mcp_tool_output_schema_meta_and_a_cancelled_command() -> None:
    app = App("mcp_out")

    @app.command(meta={"io.example/owner": "team-a"}, search_hint="Find things")
    def find(query: str) -> dict[str, int]:
        """Find things."""
        return {"hits": len(query)}

    @app.command
    def stops(n: int) -> str:
        """Stops on its cancel event."""
        raise Cancelled("stopped by the user")

    tools = _mcp_tools(app)
    assert tools["find"].outputSchema == {"type": "object", "additionalProperties": {"type": "integer"}}
    assert tools["find"].meta == {"io.example/owner": "team-a", "anthropic/searchHint": "Find things"}
    assert tools["stops"].outputSchema is None

    found = _mcp_call(app, "find", {"query": "abc"})
    assert found.isError is False and found.structuredContent == {"hits": 3}

    stopped = _mcp_call(app, "stops", {"n": 1})
    assert stopped.isError is True
    assert stopped.content[0].text == "Cancelled: stopped by the user"


def test_check_cancelled_reads_the_command_event() -> None:
    app = App("cooperative")

    @app.command
    def loop(cancel: threading.Event) -> str:
        """Loop."""
        cancel.set()
        check_cancelled()
        return "not reached"

    with pytest.raises(Cancelled):
        app.call("loop")


def test_agent_tool_named_signal_gets_the_models_argument() -> None:
    from openprogram.runtime.agent.runtime.shared import _invoke_adapted_executor

    seen: dict[str, Any] = {}

    def route(signal: str, cancel: threading.Event | None = None) -> str:
        seen["signal"], seen["cancel"] = signal, cancel
        return "ok"

    marker = threading.Event()
    assert asyncio.run(_invoke_adapted_executor(route, {"signal": "SIGTERM"}, marker,
                                                allow_dict_fallback=False)) == "ok"
    assert seen == {"signal": "SIGTERM", "cancel": marker}
