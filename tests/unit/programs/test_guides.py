"""Tool guides reach the model through the agent loop, once per view of them."""
from __future__ import annotations

import asyncio
import time

import pytest

from openprogram.runtime.agent.loop.session import AgentSession
from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.programs._authoring import guides
from openprogram.models.providers.types import (
    AssistantMessage, EventDone, EventStart, Model, TextContent, ToolCall, ToolResultMessage,
)

TOOL = "guided_probe"


@pytest.fixture(autouse=True)
def probe_guides():
    guides.register(TOOL, [
        guides.Guide(TOOL, "How the probe works.", mode="open"),
        guides.Guide(f"{TOOL}.fast", "Fast mode rules.", mode="included", when=lambda args: args.get("fast")),
        guides.Guide(f"{TOOL}.deep", "Deep mode rules.", summary="deep probing",
                     required_for=lambda args: args.get("deep")),
        guides.Guide(f"{TOOL}.recover", "When a probe fails, retry once.", mode="on_error"),
    ])
    from openprogram.programs._host import runtime as host_runtime

    tools = set(host_runtime._registry)
    yield
    guides._registry.pop(TOOL, None)
    for name in set(host_runtime._registry) - tools:
        host_runtime.unregister(name)


def _text(result) -> str:
    """What the model reads for this call: the guides recorded beside the
    result (sent after the group of results), then the tool's own text."""
    from openprogram.models.providers.shared.tool_attachments import record

    entry = record(getattr(result, "details", None))
    own = "".join(part.text for part in result.content if hasattr(part, "text"))
    return (entry["text"] if entry else "") + own


def _result(text="ok", error=False) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text=text)], is_error=error)


def _assistant(content) -> AssistantMessage:
    calls = any(isinstance(item, ToolCall) for item in content)
    return AssistantMessage(content=content, api="openai-completions", provider="openai", model="fake",
                            stop_reason="toolUse" if calls else "stop", timestamp=int(time.time() * 1000))


def test_the_loop_delivers_a_guide_once_and_again_after_it_leaves_the_context():
    replies = [_assistant([ToolCall(id=f"c{i}", name=TOOL, arguments={})]) for i in range(2)]
    replies.append(_assistant([TextContent(text="done")]))
    seen: list[list[str]] = []

    def stream_fn(model, context, opts):
        seen.append([_text(m) for m in context.messages if isinstance(m, ToolResultMessage)])
        message = replies[min(len(seen) - 1, len(replies) - 1)]

        async def gen():
            yield EventStart(partial=message)
            yield EventDone(reason="toolUse" if message.stop_reason == "toolUse" else "stop", message=message)
        return gen()

    async def execute(call_id, args, cancel, on_update):
        return _result("probed")
    session = AgentSession(model=Model(id="fake", name="fake", api="openai-completions", provider="openai",
                                       base_url="https://example.invalid/v1"),
                           tools=[AgentTool(name=TOOL, label=TOOL, description="probe",
                                            parameters={"type": "object", "properties": {}}, execute=execute)])
    session._agent.stream_fn = stream_fn
    asyncio.run(session.run("go"))
    first, second = seen[1][0], seen[2][1]
    assert first.startswith(f'{guides.marker(TOOL)}\nHow the probe works.')
    assert f'help("{TOOL}.deep"): deep probing' in first and first.endswith("probed")
    assert second == "probed"


def test_included_and_error_guides_follow_the_call():
    token = guides.begin_loop()
    try:
        assert TOOL in _text(guides.attach(TOOL, {}, _result()))
        assert "Fast mode rules." in _text(guides.attach(TOOL, {"fast": True}, _result()))
        assert "Fast mode rules." not in _text(guides.attach(TOOL, {"fast": True}, _result()))
        assert "retry once" in _text(guides.attach(TOOL, {}, _result("broke", error=True)))
        guides.observe_request([{"content": "summary of earlier turns"}])
        assert "How the probe works." in _text(guides.attach(TOOL, {}, _result()))
    finally:
        guides.end_loop(token)


def test_a_required_guide_is_refused_then_carried_by_the_refusal(monkeypatch):
    from openprogram.runtime.permissions.authority import owner_authority
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
    monkeypatch.setattr("openprogram.runtime.permissions.rule.load_merged_rules", lambda _sid: None)
    ran = []

    async def execute(call_id, args, cancel, on_update):
        ran.append(args)
        return _result("deep result")
    req = TurnRequest(session_id="guides", user_text="t", agent_id="main", source="web",
                      permission_mode="bypass", **owner_authority("owner/install/0123456789abcdef"))
    tool = wrap_with_approval(AgentTool(name=TOOL, label=TOOL, description="probe",
                                        parameters={"type": "object"}, execute=execute), req, lambda event: None)
    token = guides.begin_loop()
    try:
        refused = asyncio.run(tool.execute("c1", {"deep": True}, None, None))
        assert refused.is_error and refused.details["reason_code"] == "GUIDE_REQUIRED" and not ran
        delivered = _text(guides.attach(TOOL, {"deep": True}, refused))
        assert "Deep mode rules." in delivered and "needs its instructions first" in delivered
        guides.observe_request([{"content": delivered}])
        assert _text(asyncio.run(tool.execute("c2", {"deep": True}, None, None))) == "deep result"
    finally:
        guides.end_loop(token)


def test_help_reads_a_guide_by_name_or_tool():
    from openprogram.programs.tools.runtime.help import guide_help as tool

    def guide_help(name):
        return _text(asyncio.run(tool.execute("h", {"name": name}, None, None)))
    token = guides.begin_loop()
    try:
        assert guide_help(f"{TOOL}.deep").startswith(f'{guides.marker(TOOL + ".deep")}\nDeep mode rules.')
        assert guides.known(f"{TOOL}.deep")
        assert "How the probe works." in guide_help(TOOL)
        assert guide_help("nothing_here").startswith("[help error] no guide named")
    finally:
        guides.end_loop(token)


def _activated_tool(name: str):
    from openprogram.programs._host.runtime import function

    @function(name=name, description="Made by the guide.", defer=True)
    def activated() -> str:
        return "ok"
    return activated


def test_a_delivered_guide_names_its_tools_and_loads_nothing():
    """Deferred-tools A4: the guide ends with the line that names its tools
    and the select call that loads them; the result carries no load record,
    so the tools array changes only after the model's own search."""
    from openprogram.programs import loaded_tools
    from openprogram.models.providers.shared.tool_attachments import record
    from openprogram.models.providers.types import ToolResultMessage

    _activated_tool("guide_activated_probe")
    guides.register(TOOL, [guides.Guide(TOOL, "Uses it.", mode="open", activates=("guide_activated_probe",))])
    token = guides.begin_loop()
    try:
        first = guides.attach(TOOL, {}, _result())
    finally:
        guides.end_loop(token)
    message = ToolResultMessage(tool_call_id="c1", tool_name=TOOL, content=first.content,
                                details=first.details, timestamp=0)
    assert loaded_tools([message]) == []
    assert not (first.details or {}).get("loads")
    assert ("Tools for this: `guide_activated_probe`. Load them with "
            "`tool_search select:guide_activated_probe`.") in record(first.details)["text"]


def test_help_names_the_tools_its_guide_teaches():
    _activated_tool("help_activated_probe")
    guides.register(TOOL, [guides.Guide(TOOL, "Uses it.", mode="open", activates=("help_activated_probe",))])
    token = guides.begin_loop()
    try:
        text = guides.help_text(TOOL)
        result = guides.attach("help", {"name": TOOL}, _result())
    finally:
        guides.end_loop(token)
    assert "`tool_search select:help_activated_probe`" in text
    assert not (result.details or {}).get("loads")


def test_autoload_guide_records_in_scope_deferred_tools_and_notes_loaded():
    from openprogram.programs import loaded_tools, split_tools_for_dispatch
    from openprogram.programs._host import runtime as host_runtime
    from openprogram.programs._host import tool_search
    from openprogram.models.providers.shared.tool_attachments import record
    from openprogram.models.providers.types import ToolResultMessage

    probe_deferred_a = _activated_tool("guide_autoload_a")
    probe_deferred_b = _activated_tool("guide_autoload_b")
    probe_denied = _activated_tool("guide_autoload_denied")

    @host_runtime.function(name="guide_autoload_resident", description="Resident.", defer=False)
    def _resident() -> str:
        return "ok"

    guides.register(TOOL, [
        guides.Guide(
            TOOL,
            "Uses A and B.",
            mode="open",
            activates=("guide_autoload_a", "guide_autoload_a", "guide_autoload_b",
                       "guide_autoload_denied", "guide_autoload_resident", "missing_tool"),
            autoload=True,
        ),
    ])
    loaded_tok = tool_search._request_loaded.set(frozenset())
    allowed_tok = host_runtime._allowed_tool_names.set(
        {TOOL, "guide_autoload_a", "guide_autoload_b", "guide_autoload_resident"}
    )
    turn_res_tok = host_runtime._turn_resident_names.set((None, frozenset()))
    loop_tok = guides.begin_loop()
    try:
        first = guides.attach(TOOL, {}, _result())
    finally:
        guides.end_loop(loop_tok)
        host_runtime._turn_resident_names.reset(turn_res_tok)
        host_runtime._allowed_tool_names.reset(allowed_tok)
        tool_search._request_loaded.reset(loaded_tok)

    loaded_names = [entry["name"] for entry in (first.details or {}).get("loads", [])]
    assert loaded_names == ["guide_autoload_a", "guide_autoload_b"]
    note = record(first.details)["text"]
    assert "Tools for this are now loaded: `guide_autoload_a`, `guide_autoload_b`." in note
    assert (
        "Tools for this: `guide_autoload_denied`, `guide_autoload_resident`, `missing_tool`. "
        "Load them with `tool_search select:guide_autoload_denied,guide_autoload_resident,missing_tool`."
    ) in note

    message = ToolResultMessage(tool_call_id="c1", tool_name=TOOL, content=first.content,
                                details=first.details, timestamp=0)
    assert loaded_tools([message]) == ["guide_autoload_a", "guide_autoload_b"]
    provider_tools, _ = split_tools_for_dispatch(
        [_resident, probe_deferred_b, probe_deferred_a, probe_denied],
        loaded_tools([message]),
    )
    assert [t.name for t in provider_tools] == [
        "guide_autoload_resident", "guide_autoload_a", "guide_autoload_b",
    ]


def test_autoload_skips_error_results_without_losing_queued_activations():
    from openprogram.programs._host import runtime as host_runtime
    from openprogram.programs._host import tool_search
    from openprogram.models.providers.shared.tool_attachments import record

    _activated_tool("guide_err_probe")
    guides.register(TOOL, [
        guides.Guide(TOOL, "Uses it.", mode="open", activates=("guide_err_probe",), autoload=True),
    ])
    loaded_tok = tool_search._request_loaded.set(frozenset())
    allowed_tok = host_runtime._allowed_tool_names.set(None)
    loop_tok = guides.begin_loop()
    try:
        errored = guides.attach(TOOL, {}, _result("boom", error=True))
        assert not (errored.details or {}).get("loads")
        err_text = record(errored.details)["text"]
        assert "Tools for this are now loaded:" not in err_text
        assert "Tools for this: `guide_err_probe`. Load them with `tool_search select:guide_err_probe`." in err_text
        succeeded = guides.attach(TOOL, {}, _result("ok"))
    finally:
        guides.end_loop(loop_tok)
        host_runtime._allowed_tool_names.reset(allowed_tok)
        tool_search._request_loaded.reset(loaded_tok)

    assert [e["name"] for e in (succeeded.details or {}).get("loads", [])] == ["guide_err_probe"]


def test_autoload_skips_already_loaded_and_deduplicates_across_guides():
    from openprogram.programs._host import runtime as host_runtime
    from openprogram.programs._host import tool_search
    from openprogram.models.providers.shared.tool_attachments import record

    _activated_tool("guide_seen_in_request")
    _activated_tool("guide_shared_probe")
    _activated_tool("guide_fresh_probe")
    guides.register(TOOL, [
        guides.Guide(TOOL, "Open.", mode="open",
                     activates=("guide_seen_in_request", "guide_shared_probe"), autoload=True),
        guides.Guide(f"{TOOL}.fast", "Fast.", mode="included", when=lambda args: args.get("fast"),
                     activates=("guide_shared_probe", "guide_fresh_probe"), autoload=True),
    ])
    loaded_tok = tool_search._request_loaded.set(frozenset({"guide_seen_in_request"}))
    allowed_tok = host_runtime._allowed_tool_names.set(None)
    loop_tok = guides.begin_loop()
    try:
        first = guides.attach(TOOL, {}, _result())
        second = guides.attach(TOOL, {"fast": True}, _result())
    finally:
        guides.end_loop(loop_tok)
        host_runtime._allowed_tool_names.reset(allowed_tok)
        tool_search._request_loaded.reset(loaded_tok)

    assert [e["name"] for e in (first.details or {}).get("loads", [])] == ["guide_shared_probe"]
    first_text = record(first.details)["text"]
    assert "Tools for this are now loaded: `guide_shared_probe`." in first_text
    assert "Load them with `tool_search select:guide_seen_in_request`." in first_text
    assert [e["name"] for e in (second.details or {}).get("loads", [])] == ["guide_fresh_probe"]
    second_text = record(second.details)["text"]
    assert "Tools for this are now loaded: `guide_fresh_probe`." in second_text
    assert "Load them with `tool_search select:guide_shared_probe`." in second_text


def test_help_records_loads_for_autoload_guide():
    from openprogram.programs._host import runtime as host_runtime
    from openprogram.programs._host import tool_search

    _activated_tool("help_autoload_probe")
    _activated_tool("help_autoload_denied")
    guides.register(TOOL, [
        guides.Guide(
            TOOL,
            "Uses it.",
            mode="open",
            activates=("help_autoload_probe", "help_autoload_denied", "missing_help_tool"),
            autoload=True,
        ),
    ])
    loaded_tok = tool_search._request_loaded.set(frozenset())
    allowed_tok = host_runtime._allowed_tool_names.set({TOOL, "help", "help_autoload_probe"})
    loop_tok = guides.begin_loop()
    try:
        text = guides.help_text(TOOL)
        result = guides.attach("help", {"name": TOOL}, _result())
    finally:
        guides.end_loop(loop_tok)
        host_runtime._allowed_tool_names.reset(allowed_tok)
        tool_search._request_loaded.reset(loaded_tok)

    assert "Tools for this are now loaded: `help_autoload_probe`." in text
    assert (
        "Tools for this: `help_autoload_denied`, `missing_help_tool`. "
        "Load them with `tool_search select:help_autoload_denied,missing_help_tool`."
    ) in text
    assert [e["name"] for e in (result.details or {}).get("loads", [])] == ["help_autoload_probe"]


def test_autoload_all_loaded_omits_tool_search_fallback():
    from openprogram.programs._host import runtime as host_runtime
    from openprogram.programs._host import tool_search
    from openprogram.models.providers.shared.tool_attachments import record

    _activated_tool("guide_only_a")
    _activated_tool("guide_only_b")
    guides.register(TOOL, [
        guides.Guide(TOOL, "Uses A and B.", mode="open",
                     activates=("guide_only_a", "guide_only_b"), autoload=True),
    ])
    loaded_tok = tool_search._request_loaded.set(frozenset())
    allowed_tok = host_runtime._allowed_tool_names.set(None)
    loop_tok = guides.begin_loop()
    try:
        res = guides.attach(TOOL, {}, _result())
    finally:
        guides.end_loop(loop_tok)
        host_runtime._allowed_tool_names.reset(allowed_tok)
        tool_search._request_loaded.reset(loaded_tok)

    note = record(res.details)["text"]
    assert "Tools for this are now loaded: `guide_only_a`, `guide_only_b`." in note
    assert "tool_search select:" not in note


def test_self_update_guide_defaults_autoload_off():
    import openprogram.programs.tools.system.self_update  # noqa: F401
    open_guide = next(g for g in guides.guides_for("self_update") if g.name == "self_update")
    assert open_guide.autoload is False


def test_outside_an_agent_loop_guides_stay_out_of_the_way():
    assert _text(guides.attach(TOOL, {}, _result())) == "ok"
    assert guides.missing_required(TOOL, {"deep": True}) == []


def test_self_update_reads_its_action_guide_before_installing():
    import openprogram.programs.tools.system.self_update  # noqa: F401 — registers its guides
    token = guides.begin_loop()
    try:
        assert [g.name for g in guides.missing_required("self_update", {"action": "prepare"})] == ["self_update.prepare"]
        assert guides.missing_required("self_update", {}) == []
        opening = _text(guides.attach("self_update", {}, _result()))
        assert 'help("self_update.retry")' in opening and "worktree_create" in opening
    finally:
        guides.end_loop(token)
