from __future__ import annotations

import copy
from importlib.metadata import version

import mcp.types as mcp_types
import pytest
from mcp.shared.exceptions import McpError

from openprogram.interfaces.mcp_server.contracts import (
    get_mcp_tools,
    validate_tool_call,
)


EXPECTED_SCHEMAS = {
    "sessions_list": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
    "session_get": {
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "minLength": 1, "pattern": r"\S"},
        },
        "required": ["session_id"],
        "additionalProperties": False,
    },
    "prompt_send": {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "minLength": 1, "pattern": r"\S"},
            "session_id": {"type": "string", "minLength": 1, "pattern": r"\S"},
        },
        "required": ["prompt"],
        "additionalProperties": False,
    },
    "prompt_cancel": {
        "type": "object",
        "properties": {
            "session_id": {"type": "string", "minLength": 1, "pattern": r"\S"},
        },
        "required": ["session_id"],
        "additionalProperties": False,
    },
    "tools_list": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
    "tool_call": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "pattern": r"\S"},
            "arguments": {"type": "object", "default": {}},
        },
        "required": ["name"],
        "additionalProperties": False,
    },
}


def test_contract_exposes_exact_ordered_wrapper_tools_and_schemas() -> None:
    tools = get_mcp_tools()
    assert [tool.name for tool in tools] == [
        "sessions_list",
        "session_get",
        "prompt_send",
        "prompt_cancel",
        "tools_list",
        "tool_call",
    ]
    assert {
        tool.name: tool.model_dump()["inputSchema"] for tool in tools
    } == EXPECTED_SCHEMAS
    assert mcp_types.ListToolsResult(tools=list(tools)).model_dump_json()


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("sessions_list", None, {}),
        ("sessions_list", {}, {}),
        ("session_get", {"session_id": "s_1"}, {"session_id": "s_1"}),
        ("prompt_send", {"prompt": "hello"}, {"prompt": "hello"}),
        (
            "prompt_send",
            {"prompt": "hello", "session_id": "s_1"},
            {"prompt": "hello", "session_id": "s_1"},
        ),
        ("prompt_cancel", {"session_id": "s_1"}, {"session_id": "s_1"}),
        ("tools_list", None, {}),
        ("tool_call", {"name": "read"}, {"name": "read", "arguments": {}}),
        (
            "tool_call",
            {"name": "read", "arguments": None},
            {"name": "read", "arguments": {}},
        ),
        (
            "tool_call",
            {"name": "read", "arguments": {"path": "a.txt"}},
            {"name": "read", "arguments": {"path": "a.txt"}},
        ),
    ],
)
def test_validate_tool_call_returns_normalized_copy(name, arguments, expected) -> None:
    before = copy.deepcopy(arguments)
    result = validate_tool_call(name, arguments)
    assert result == expected
    assert arguments == before
    if arguments is not None:
        assert result is not arguments
    if (
        name == "tool_call"
        and isinstance(arguments, dict)
        and isinstance(arguments.get("arguments"), dict)
    ):
        assert result["arguments"] is not arguments["arguments"]


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("sessions_list", {"extra": True}),
        ("session_get", None),
        ("session_get", {"session_id": ""}),
        ("session_get", {"session_id": "   \t"}),
        ("session_get", {"session_id": 7}),
        ("prompt_send", {}),
        ("prompt_send", {"prompt": "\n\t"}),
        ("prompt_send", {"prompt": "ok", "session_id": "   "}),
        ("prompt_cancel", {"session_id": " "}),
        ("tools_list", {"extra": 1}),
        ("tool_call", {}),
        ("tool_call", {"name": " "}),
        ("tool_call", {"name": "read", "arguments": []}),
        ("tool_call", {"name": "read", "unexpected": {}}),
        ("tool_call", ["not", "an", "object"]),
    ],
)
def test_invalid_wrapper_arguments_raise_sanitized_invalid_params(
    name, arguments
) -> None:
    secret = "do-not-echo-this-secret"
    if isinstance(arguments, dict) and "extra" in arguments:
        arguments["extra"] = secret
    with pytest.raises(McpError) as exc_info:
        validate_tool_call(name, arguments)
    error = exc_info.value.error
    assert error.code == mcp_types.INVALID_PARAMS
    rendered = f"{exc_info.value!s} {exc_info.value!r} {error!s}"
    assert secret not in rendered
    assert len(error.message) <= 240


def test_unknown_wrapper_is_method_not_found_without_echoing_the_name() -> None:
    unknown = "unknown-secret-wrapper"
    with pytest.raises(McpError) as exc_info:
        validate_tool_call(unknown, {})
    assert exc_info.value.error.code == mcp_types.METHOD_NOT_FOUND
    assert unknown not in str(exc_info.value)


def test_contract_matches_locked_mcp_protocol_without_startup_side_effects() -> None:
    assert version("mcp") == "1.30.0"
    assert mcp_types.LATEST_PROTOCOL_VERSION == "2025-11-25"


def test_exported_tool_schema_mutation_cannot_change_validation_contract() -> None:
    first = get_mcp_tools()
    object.__setattr__(first[0], "name", "mutated")
    first[0].inputSchema["properties"]["unexpected"] = {"type": "string"}
    first[0].model_extra["injected"] = "yes"
    second = get_mcp_tools()
    assert second[0].name == "sessions_list"
    assert "unexpected" not in second[0].inputSchema["properties"]
    assert "injected" not in second[0].model_extra
    with pytest.raises(McpError) as exc_info:
        validate_tool_call("sessions_list", {"unexpected": "value"})
    assert exc_info.value.error.code == mcp_types.INVALID_PARAMS


def test_nested_mapping_is_copied_without_using_custom_deepcopy() -> None:
    class StickyDict(dict):
        def __deepcopy__(self, memo):
            return self

    nested = StickyDict({"path": "a.txt"})
    result = validate_tool_call("tool_call", {"name": "read", "arguments": nested})
    assert result["arguments"] == {"path": "a.txt"}
    assert result["arguments"] is not nested


def test_mapping_copy_failure_is_sanitized_as_invalid_params() -> None:
    secret = "PEER-SECRET-IN-DEEPCOPY"

    class HostileValue:
        def __deepcopy__(self, memo):
            raise RuntimeError(secret)

    with pytest.raises(McpError) as exc_info:
        validate_tool_call("sessions_list", {"extra": HostileValue()})
    assert exc_info.value.error.code == mcp_types.INVALID_PARAMS
    assert secret not in f"{exc_info.value!s} {exc_info.value!r}"
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_hostile_non_string_key_is_sanitized_without_string_conversion() -> None:
    secret = "PEER-SECRET-IN-KEY"

    class HostileKey:
        def __str__(self):
            raise RuntimeError(secret)

    with pytest.raises(McpError) as exc_info:
        validate_tool_call("sessions_list", {HostileKey(): True})
    assert exc_info.value.error.code == mcp_types.INVALID_PARAMS
    assert secret not in f"{exc_info.value!s} {exc_info.value!r}"
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


# ----------------------------------------------------------------- D9: Live Control over local HTTP MCP


def test_d9_live_control_setting_defaults_false_and_contracts_are_gated() -> None:
    from openprogram.state import settings as state_settings

    spec = next((s for s in state_settings.SETTINGS if s.key == "mcp_server.live_control"), None)
    assert spec is not None
    assert spec.default is False

    # Default (stdio / disabled) exposes ONLY the 6 base tools.
    base_names = [t.name for t in get_mcp_tools()]
    assert "live_status" not in base_names
    assert "live_annotate" not in base_names
    assert "live_request" not in base_names

    # Enabled local HTTP exposes live_status, live_annotate, live_request — never act/mode/stop.
    with_live = [t.name for t in get_mcp_tools(include_live_control=True)]
    assert with_live[-3:] == ["live_status", "live_annotate", "live_request"]
    for forbidden in ("live_act", "live_mode", "live_stop", "act", "mode", "stop"):
        assert forbidden not in with_live

    # Calling Live Control tools when not enabled is METHOD_NOT_FOUND.
    for tool_name in ("live_status", "live_annotate", "live_request"):
        with pytest.raises(McpError) as exc_info:
            validate_tool_call(tool_name, {})
        assert exc_info.value.error.code == mcp_types.METHOD_NOT_FOUND

    # Schema enforcement when enabled: task <= 500 chars, no mode/source override.
    assert validate_tool_call("live_status", None, include_live_control=True) == {}
    assert validate_tool_call(
        "live_annotate", {"x": 120, "y": 240, "label": "Look here"}, include_live_control=True
    ) == {"x": 120, "y": 240, "label": "Look here"}
    assert validate_tool_call(
        "live_request", {"task": "Click Save"}, include_live_control=True
    ) == {"task": "Click Save"}

    for bad_name, bad_args in (
        ("live_status", {"mode": "drive"}),
        ("live_annotate", {"x": 10}),
        ("live_annotate", {"x": 10, "y": 20, "source": "spoofed"}),
        ("live_request", {"task": ""}),
        ("live_request", {"task": "x" * 501}),
        ("live_request", {"task": "Click Save", "mode": "drive"}),
        ("live_request", {"task": "Click Save", "client_id": "spoofed"}),
    ):
        with pytest.raises(McpError) as exc_info:
            validate_tool_call(bad_name, bad_args, include_live_control=True)
        assert exc_info.value.error.code == mcp_types.INVALID_PARAMS


def test_d9_stdio_non_loopback_and_disabled_setting_never_expose_live_control(monkeypatch) -> None:
    import asyncio
    from openprogram.interfaces.mcp_server import http_transport
    from openprogram.interfaces.mcp_server.server import build_server
    from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService
    from openprogram.interfaces.server.routes import gateway_mcp
    from openprogram.runtime.permissions.authority import mcp_client_authority

    ctx = MCPClientContext("deadbeef01234567", mcp_client_authority("deadbeef01234567"))

    # 1. CLI stdio server NEVER lists Live Control tools even when setting is True.
    enabled_cfg = {"mcp_server": {"live_control": True, "exposed_tools": []}}
    stdio_server = build_server(ctx)
    stdio_svc = getattr(stdio_server, "_openprogram_service")
    stdio_svc._config_getter = lambda: enabled_cfg
    try:
        list_handler = stdio_server.request_handlers[mcp_types.ListToolsRequest]
        stdio_res = asyncio.run(list_handler(mcp_types.ListToolsRequest()))
        stdio_names = [t.name for t in stdio_res.root.tools]
        assert "live_status" not in stdio_names
        assert "live_annotate" not in stdio_names
        assert "live_request" not in stdio_names
    finally:
        stdio_svc.close()

    # 2. HTTP transport: setting False OR non-loopback hides tools; loopback + setting True exposes them.
    for setting_on, loopback, expected_visible in (
        (False, True, False),
        (True, False, False),
        (False, False, False),
        (True, True, True),
    ):
        svc = MCPService(
            ctx,
            config_getter=lambda on=setting_on: {"mcp_server": {"live_control": on, "exposed_tools": []}},
        )
        sess = http_transport.MCPHttpSession(
            session_id="mcp_test",
            client_id=ctx.client_id,
            service=svc,
            created_at=0.0,
            last_used_at=0.0,
        )
        try:
            resp = asyncio.run(
                http_transport.handle_jsonrpc_message(
                    sess,
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    is_local_loopback=loopback,
                )
            )
            names = [t["name"] for t in resp["result"]["tools"]]
            assert ("live_status" in names) is expected_visible
            assert ("live_annotate" in names) is expected_visible
            assert ("live_request" in names) is expected_visible
        finally:
            svc.close()

    # 3. Gateway MCP (/gateway/mcp/openprogram/tools) follows the exact same loopback + setting gate.
    monkeypatch.setattr(
        gateway_mcp,
        "_service",
        lambda client: MCPService(
            MCPClientContext(client, mcp_client_authority(client)),
            config_getter=lambda: {"mcp_server": {"live_control": True, "exposed_tools": []}},
        ),
    )
    tok = gateway_mcp._GATEWAY_LOCAL_LOOPBACK.set(False)
    try:
        assert "live_status" not in [t["name"] for t in gateway_mcp._runtime_tools("deadbeef01234567")]
    finally:
        gateway_mcp._GATEWAY_LOCAL_LOOPBACK.reset(tok)
    tok2 = gateway_mcp._GATEWAY_LOCAL_LOOPBACK.set(True)
    try:
        gw_names = [t["name"] for t in gateway_mcp._runtime_tools("deadbeef01234567")]
        assert {"live_status", "live_annotate", "live_request"} <= set(gw_names)
    finally:
        gateway_mcp._GATEWAY_LOCAL_LOOPBACK.reset(tok2)


def test_d9_live_status_annotate_rate_limit_and_request_physical_approval(monkeypatch) -> None:
    import asyncio
    import json
    import threading
    import time
    from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService
    from openprogram.runtime.permissions.authority import mcp_client_authority

    ctx = MCPClientContext("99aa001122334455", mcp_client_authority("99aa001122334455"))

    # Not running -> returns not_running without starting Live Control.
    stopped_svc_stub = type("Svc", (), {"active": staticmethod(lambda: None)})()
    mcp_svc = MCPService(
        ctx,
        config_getter=lambda: {"mcp_server": {"live_control": True}},
        live_control_service_getter=lambda: stopped_svc_stub,
    )
    try:
        st = json.loads(mcp_svc.live_status().content[0].text)
        assert st == {"running": False, "mode": None}
        ann = json.loads(mcp_svc.live_annotate(10, 20, label="Here").content[0].text)
        assert ann["status"] == "not_running"
        req = json.loads(asyncio.run(mcp_svc.live_request("Click Save")).content[0].text)
        assert req["status"] == "not_running"
    finally:
        mcp_svc.close()

    # Running session fake with D6 physical approval gate + secret window/command state.
    class FakeLiveSession:
        def __init__(self) -> None:
            self.id = "lc_test_1"
            self.state = "idle"
            self.mode = "background"
            self.drive_consent = False
            self.target_app = "SecretBankWindow"
            self._lock = threading.RLock()
            self._pending_confirms: dict[str, dict] = {}
            self._annotations: list[dict] = []
            self._signals: list[tuple[str, dict]] = []
            self.submitted: list[tuple[str, bool]] = []
            self.physical_click_present = False
            self._task = None
            self.input_monitor = type("Mon", (), {"_clock": staticmethod(time.monotonic)})()

        def _on_annotation(self, ann: dict) -> None:
            self._annotations.append(dict(ann))

        def _signal(self, kind: str, **data) -> None:
            self._signals.append((kind, data))

        def _broadcast_overlay(self, **_kw) -> None:
            pass

        def verify_physical_approval(self, *, shown_at: float) -> None:
            if not self.physical_click_present:
                raise RuntimeError("physical_input_required")

        def resolve_confirmation(self, confirm_id: str, approved: bool) -> bool:
            entry = self._pending_confirms.get(confirm_id)
            if entry is None:
                return False
            if approved:
                self.verify_physical_approval(shown_at=float(entry.get("shown_at") or 0.0))
            fut = entry["future"]
            if not fut.done():
                entry["loop"].call_soon_threadsafe(fut.set_result, bool(approved))
            return True

        async def submit_utterance(self, text: str, *, final: bool = True) -> dict:
            self.submitted.append((text, final))
            done_fut = asyncio.get_running_loop().create_future()
            done_fut.set_result(
                type("PlanRes", (), {"status": "done", "summary": "clicked SecretButton in SecretBankWindow"})()
            )
            self._task = done_fut
            return {"accepted": True, "action": "started"}

    fake_sess = FakeLiveSession()
    running_svc_stub = type("Svc", (), {"active": staticmethod(lambda: fake_sess)})()
    now_clock = [1000.0]

    mcp_svc2 = MCPService(
        ctx,
        config_getter=lambda: {"mcp_server": {"live_control": True}},
        live_control_service_getter=lambda: running_svc_stub,
    )
    # Reset module-level rate limiter / pending lock cleanly for this test.
    monkeypatch.setattr("openprogram.interfaces.mcp_server.service._LIVE_ANNOTATE_TIMESTAMPS", [])
    monkeypatch.setattr("openprogram.interfaces.mcp_server.service._live_monotonic", lambda: now_clock[0])

    try:
        # 1. live_status returns ONLY running + mode (no window name, no screenshot, no commands).
        st_raw = mcp_svc2.live_status().content[0].text
        assert json.loads(st_raw) == {"running": True, "mode": "background"}
        assert "SecretBankWindow" not in st_raw

        # 2. live_annotate labels with authenticated client_id and enforces 20/min rate limit.
        for i in range(20):
            r = json.loads(mcp_svc2.live_annotate(50, 60, label=f"step {i}").content[0].text)
            assert r["status"] == "annotated"
        assert len(fake_sess._annotations) == 20
        assert "99aa001122334455" in fake_sess._annotations[0]["label"]
        # 21st within 60s is rate_limited and does not draw.
        r21 = json.loads(mcp_svc2.live_annotate(50, 60, label="too many").content[0].text)
        assert r21["status"] == "rate_limited"
        assert len(fake_sess._annotations) == 20

        # 3. live_request without physical click: synthetic approval rejected, task never starts -> denied on timeout.
        async def run_denied_without_click():
            req_task = asyncio.create_task(mcp_svc2.live_request("Open settings", timeout_s=0.05))
            await asyncio.sleep(0)
            assert len(fake_sess._pending_confirms) == 1
            cid, entry = next(iter(fake_sess._pending_confirms.items()))
            assert "99aa001122334455" in entry["command"]
            assert "Open settings" in entry["command"]
            # Concurrent second request returns busy immediately.
            busy_res = json.loads((await mcp_svc2.live_request("Second task", timeout_s=0.05)).content[0].text)
            assert busy_res["status"] == "busy"
            # Attempting to approve without physical click raises -> confirmation stays pending and times out as denied.
            with pytest.raises(RuntimeError, match="physical_input_required"):
                fake_sess.resolve_confirmation(cid, True)
            res = json.loads((await req_task).content[0].text)
            return res

        denied = asyncio.run(run_denied_without_click())
        assert denied["status"] == "denied"
        assert fake_sess.submitted == [], "task must NEVER start without physical user click"

        # 4. live_request with physical user click executes in current mode and sanitizes output.
        async def run_approved_with_click():
            fake_sess.physical_click_present = True
            req_task = asyncio.create_task(mcp_svc2.live_request("Save the note", timeout_s=2.0))
            await asyncio.sleep(0)
            cid = next(iter(fake_sess._pending_confirms.keys()))
            assert fake_sess.resolve_confirmation(cid, True) is True
            return (await req_task).content[0].text

        approved_raw = asyncio.run(run_approved_with_click())
        approved = json.loads(approved_raw)
        assert approved["status"] == "done"
        assert fake_sess.mode == "background" and fake_sess.drive_consent is False
        assert fake_sess.submitted == [("Save the note", True)]
        # Output MUST NOT leak screenshots, window names, or internal commands/summaries.
        assert "SecretBankWindow" not in approved_raw
        assert "SecretButton" not in approved_raw
    finally:
        mcp_svc2.close()


def test_gateway_runtime_tools_and_tools_list_inside_running_event_loop(monkeypatch) -> None:
    """_runtime_tools and gateway tools/list must work inside a running event loop without leaking subscriptions."""
    import asyncio
    from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService
    from openprogram.interfaces.server.routes import gateway_mcp
    from openprogram.models.gateway import own_mcp_port
    from openprogram.models.gateway.mcp import tools as mcp_tools
    from openprogram.models.gateway.mcp.serve import Call
    from openprogram.runtime.permissions.authority import mcp_client_authority

    sub_count = 0
    unsub_count = 0
    created: list[MCPService] = []
    live_flag = {"enabled": False}

    class _TrackingBus:
        def subscribe(self, callback, *, types=None):
            nonlocal sub_count
            sub_count += 1

            def _unsub():
                nonlocal unsub_count
                unsub_count += 1

            return _unsub

    bus = _TrackingBus()
    monkeypatch.setattr(
        gateway_mcp,
        "_service",
        lambda client: (
            created.append(
                MCPService(
                    MCPClientContext(client, mcp_client_authority(client)),
                    config_getter=lambda: {
                        "mcp_server": {
                            "live_control": live_flag["enabled"],
                            "exposed_tools": [],
                        }
                    },
                    event_bus_getter=lambda: bus,
                )
            )
            or created[-1]
        ),
    )
    monkeypatch.setattr(own_mcp_port, "_behaviours", dict(own_mcp_port._behaviours))
    gateway_mcp.register_ports()

    async def scenario():
        # 1. Direct _runtime_tools inside running asyncio event loop
        tok = gateway_mcp._GATEWAY_LOCAL_LOOPBACK.set(True)
        try:
            direct = gateway_mcp._runtime_tools("deadbeef01234567")
            assert "live_status" not in [t["name"] for t in direct]

            # 2. Gateway MCP tools/list handler inside running event loop (live_control=False)
            result_off, err_off = await mcp_tools.handle(
                Call(request=None, method="tools/list", params={}, id=1, local=True)
            )
            assert err_off is None
            assert isinstance(result_off, dict) and isinstance(result_off["tools"], list)
            assert "live_status" not in [t["name"] for t in result_off["tools"]]

            # 3. Gateway MCP tools/list handler inside running event loop (live_control=True)
            live_flag["enabled"] = True
            result_on, err_on = await mcp_tools.handle(
                Call(request=None, method="tools/list", params={}, id=2, local=True)
            )
            assert err_on is None
            names_on = {t["name"] for t in result_on["tools"]}
            assert {"live_status", "live_annotate", "live_request"} <= names_on
        finally:
            gateway_mcp._GATEWAY_LOCAL_LOOPBACK.reset(tok)

    asyncio.run(scenario())
    assert len(created) == 3
    assert all(svc._closed for svc in created)
    assert sub_count == 3 and unsub_count == 3


def test_mcp_service_close_idle_inside_loop_and_refuses_active_requests() -> None:
    import asyncio
    import threading
    from openprogram.interfaces.mcp_server.service import (
        ActiveMCPRequest,
        MCPClientContext,
        MCPService,
    )
    from openprogram.runtime.permissions.authority import mcp_client_authority

    unsub_calls = 0

    class _TrackingBus:
        def subscribe(self, callback, *, types=None):
            def _unsub():
                nonlocal unsub_calls
                unsub_calls += 1

            return _unsub

    ctx = MCPClientContext("deadbeef01234567", mcp_client_authority("deadbeef01234567"))

    async def scenario():
        # Idle service can close synchronously via close_idle() inside a running loop.
        idle = MCPService(ctx, event_bus_getter=lambda: _TrackingBus())
        with pytest.raises(RuntimeError, match="requires await aclose"):
            idle.close()
        assert idle._closed is False
        idle.close_idle()
        assert idle._closed is True
        idle.close_idle()  # idempotent
        assert unsub_calls == 1

        # Service with active requests MUST refuse close_idle() and stay open for aclose().
        busy = MCPService(ctx, event_bus_getter=lambda: _TrackingBus())
        busy._active_by_request["req-1"] = ActiveMCPRequest(
            request_id="req-1",
            session_id="mcp_test",
            client_id=ctx.client_id,
            thread_cancel=threading.Event(),
            tool_cancel=asyncio.Event(),
        )
        with pytest.raises(RuntimeError, match="requires await aclose"):
            busy.close_idle()
        assert busy._closed is False
        busy._active_by_request.clear()
        await busy.aclose()
        assert busy._closed is True
        assert unsub_calls == 2

    asyncio.run(scenario())

