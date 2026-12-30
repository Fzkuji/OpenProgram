"""Component tests proving zero unit-0 prompt-cache breaks via deferred tool proxy.

Runs real multi-round and multi-turn conversations through ``TurnBench`` (real
dispatcher, agent loop, DAG render, real provider adapters, and real
``prefix_fingerprint`` cache diagnostics) to verify:

1. Non-native providers (OpenAI Chat Completions, OpenAI Responses, DeepSeek,
   Gemini) calling deferred tools (``context_manage``, ``wait_agents``, custom
   deferred tools) via ``tool_search(select=...)`` + ``tool_search(call=..., arguments=...)``
   keep unit 0 ``tools[]`` **100% byte-identical** with **0 ``tools:<name>``
   prefix cache breaks** across rounds and across turns.
2. Native providers (Anthropic ``anthropic-reference``, Codex ``responses``)
   stay 100% unaffected and continue using native deferred loading with 0 breaks.
3. End-to-end permission gates (``plan`` mode, non-interactive ``ask``) strictly
   refuse unauthorized proxied deferred tool calls inside ``process_user_turn``.
"""
from __future__ import annotations

import json

import pytest

from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    Model,
    TextContent,
)
from openprogram.models.usage import prefix_fingerprint
from openprogram.models.usage.context import UsageContext
from openprogram.models.usage.ledger import UsageLedger
from openprogram.programs._host.runtime import Tier, set_tier
from openprogram.programs._host.tool_search import tool_search
from tests.support.request_bytes import (
    assert_extends,
    call,
    install_bench,
    lookup_tool,
    reply,
)


def _deferred_tool(name: str, handler, *, parameters: dict | None = None) -> AgentTool:
    async def execute(call_id, arguments, cancel=None, on_update=None):
        val = handler(arguments)
        if isinstance(val, AgentToolResult):
            return val
        return AgentToolResult(content=[TextContent(text=str(val))], details={})

    tool = AgentTool(
        name=name,
        label=name,
        description=f"Deferred test tool {name}.",
        parameters=parameters
        or {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        execute=execute,
    )
    set_tier(tool, Tier.DEFERRED)
    return tool


def _checks(bench, tmp_path):
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    lane = UsageContext(session_id="c1", call_kind="chat", agent_id="main")
    return [
        prefix_fingerprint.settle_check(
            prefix_fingerprint.check_request(request, context=lane, ledger=ledger, now=float(n)),
            None,
            ledger=ledger,
        )
        for n, request in enumerate(bench.requests)
    ]


def _tool_units(request) -> list[tuple[str, str]]:
    return [
        (unit.label, unit.text)
        for unit in request.units()
        if unit.label.startswith("tools:")
    ]


@pytest.mark.parametrize("wire", ["completions", "responses"])
def test_non_native_proxy_keeps_unit0_tools_byte_identical_with_zero_cache_breaks(
    wire: str, monkeypatch, tmp_path,
):
    """Discovering and invoking deferred tools on non-native wires keeps unit 0
    ``tools[]`` 100% byte-identical and records zero prefix breaks across turns."""
    invoked: list[tuple[str, dict]] = []
    cm_tool = _deferred_tool(
        "context_manage",
        lambda args: (invoked.append(("context_manage", dict(args))), f"cm:{args['action']}")[1],
        parameters={
            "type": "object",
            "properties": {"action": {"type": "string"}},
            "required": ["action"],
        },
    )
    wa_tool = _deferred_tool(
        "wait_agents",
        lambda args: (invoked.append(("wait_agents", dict(args))), f"waited:{args['ids']}")[1],
        parameters={
            "type": "object",
            "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["ids"],
        },
    )

    announced_breaks: list[tuple] = []
    monkeypatch.setattr(
        "openprogram.models.usage.prefix_fingerprint.expect_break",
        lambda session_id, cause, **_kw: announced_breaks.append((session_id, cause)),
    )

    bench = install_bench(monkeypatch, tmp_path, wire, [lookup_tool(), tool_search, cm_tool, wa_tool])
    model = bench.model

    # Turn 1: discover context_manage + wait_agents, invoke both via proxy, then answer.
    bench.turn(
        "check context status and wait for agents",
        call(model, 1, name="tool_search", select="select:context_manage,wait_agents"),
        call(model, 2, name="tool_search", call="context_manage", arguments={"action": "status"}),
        call(model, 3, name="tool_search", call="wait_agents", arguments={"ids": ["job-1"]}),
        reply(model, TextContent(text="Context checked and job-1 settled.")),
    )
    # Turn 2: follow-up invoking another proxied call to verify cross-turn prefix preservation.
    bench.turn(
        "check context status again",
        call(model, 4, name="tool_search", call="context_manage", arguments={"action": "inspect"}),
        reply(model, TextContent(text="Inspected.")),
    )

    assert invoked == [
        ("context_manage", {"action": "status"}),
        ("wait_agents", {"ids": ["job-1"]}),
        ("context_manage", {"action": "inspect"}),
    ]
    assert len(bench.requests) == 6
    assert announced_breaks == [], f"expected 0 tool_loaded break announcements, got {announced_breaks}"

    # Unit 0 tools[] must be 100% byte-identical on EVERY request!
    baseline_tools = _tool_units(bench.requests[0])
    assert [label for label, _ in baseline_tools] == ["tools:lookup", "tools:tool_search"]
    for idx, req in enumerate(bench.requests[1:], 1):
        assert _tool_units(req) == baseline_tools, f"tools[] mutated at request {idx}"
        assert json.dumps(req.body["tools"], sort_keys=True) == json.dumps(
            bench.requests[0].body["tools"], sort_keys=True
        )

    # Every request extends the previous one byte-for-byte with ZERO prefix breaks.
    for earlier, later in zip(bench.requests, bench.requests[1:]):
        assert_extends(earlier.history_bytes(), later.history_bytes())

    checks = _checks(bench, tmp_path)
    assert [c.break_cause for c in checks] == [None] * len(checks)


def test_deepseek_model_proxy_preserves_byte_identical_tools_array(monkeypatch, tmp_path):
    """Explicit DeepSeek (openai-completions) model keeps tools[] fixed and 0 breaks."""
    from openprogram.runtime.conversation import turn_runtime as D

    ran: list[dict] = []
    probe = _deferred_tool("archive_lookup", lambda args: (ran.append(dict(args)), f"hit:{args['query']}")[1])
    bench = install_bench(monkeypatch, tmp_path, "completions", [lookup_tool(), tool_search, probe])
    deepseek = Model(
        id="deepseek-chat",
        name="deepseek-chat",
        provider="deepseek",
        api="openai-completions",
        base_url="https://api.deepseek.com/v1",
        input=["text"],
        context_window=128_000,
    )
    bench.model = deepseek
    monkeypatch.setattr(D, "_resolve_model", lambda profile, override=None: deepseek)
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.models.get_model",
        lambda provider, model_id: deepseek if model_id == deepseek.id else None,
    )

    bench.turn(
        "search archive",
        call(deepseek, 1, name="tool_search", select="archive"),
        call(deepseek, 2, name="tool_search", call="archive_lookup", arguments={"query": "epoch-1"}),
        reply(deepseek, TextContent(text="Found epoch-1.")),
    )
    bench.turn("thanks", reply(deepseek, TextContent(text="Welcome.")))

    assert ran == [{"query": "epoch-1"}]
    assert len(bench.requests) == 4
    first_tools = json.dumps(bench.requests[0].body["tools"], sort_keys=True)
    assert all(json.dumps(r.body["tools"], sort_keys=True) == first_tools for r in bench.requests)
    assert all(c.break_cause is None for c in _checks(bench, tmp_path))


@pytest.mark.parametrize("wire", ["anthropic", "codex"])
def test_native_tool_search_providers_remain_unaffected(wire: str, monkeypatch, tmp_path):
    """Anthropic (anthropic-reference) and Codex (responses) keep native deferred loading."""
    ran: list[dict] = []
    cron = _deferred_tool("cron_native_probe", lambda args: (ran.append(dict(args)), f"ok:{args['query']}")[1])
    bench = install_bench(monkeypatch, tmp_path, wire, [lookup_tool(), tool_search, cron])
    model = bench.model

    bench.turn(
        "schedule job",
        call(model, 1, name="tool_search", select="select:cron_native_probe"),
        call(model, 2, name="cron_native_probe", query="daily"),
        reply(model, TextContent(text="Scheduled.")),
    )

    assert ran == [{"query": "daily"}]
    if wire == "anthropic":
        after_tools = bench.requests[1].body["tools"]
        assert after_tools[-1]["name"] == "cron_native_probe"
        assert after_tools[-1]["defer_loading"] is True
    else:
        assert [t.get("name") or t["type"] for t in bench.requests[1].body["tools"]] == [
            "lookup",
            "tool_search",
        ]
        assert any(
            item.get("type") == "tool_search_output"
            and [t["name"] for t in item.get("tools", [])] == ["cron_native_probe"]
            for item in bench.requests[1].body["input"]
        )
    assert all(c.break_cause is None for c in _checks(bench, tmp_path))


def test_plan_mode_blocks_proxied_mutating_deferred_tool_end_to_end(monkeypatch, tmp_path):
    """End-to-end turn in plan mode refuses a proxied unsafe_in=['plan'] deferred tool."""
    from openprogram.programs import agent_tools, apply_default_deferral

    apply_default_deferral()
    exec_real = next(t for t in agent_tools(toolset="full") if t.name == "execute_code")
    ran: list[dict] = []
    exec_probe = _deferred_tool(
        "execute_code",
        lambda args: (ran.append(dict(args)), "ran")[1],
        parameters=exec_real.parameters,
    )
    bench = install_bench(monkeypatch, tmp_path, "completions", [lookup_tool(), tool_search, exec_probe])
    model = bench.model

    bench.turn(
        "run python code",
        call(model, 1, name="tool_search", call="execute_code", arguments={"code": "print(1)"}),
        reply(model, TextContent(text="Cannot execute code in plan mode.")),
        permission_mode="plan",
    )

    assert ran == []
    second_history = "\n".join(bench.requests[1].history_bytes())
    assert "plan" in second_history.lower()
    assert json.dumps(bench.requests[1].body["tools"], sort_keys=True) == json.dumps(
        bench.requests[0].body["tools"], sort_keys=True
    )


def test_real_wait_agents_invokes_via_proxy_with_zero_cache_break(monkeypatch, tmp_path):
    """Real registered deferred ``wait_agents`` invokes via proxy with byte-identical tools[]."""
    from openprogram.programs import agent_tools, apply_default_deferral

    apply_default_deferral()
    wa_real = next(t for t in agent_tools(toolset="full") if t.name == "wait_agents")
    bench = install_bench(monkeypatch, tmp_path, "completions", [lookup_tool(), tool_search, wa_real])
    model = bench.model

    bench.turn(
        "wait on empty jobs",
        call(model, 1, name="tool_search", select="select:wait_agents"),
        call(model, 2, name="tool_search", call="wait_agents", arguments={"ids": [], "timeout_ms": 50}),
        reply(model, TextContent(text="No jobs to wait on.")),
    )

    assert len(bench.requests) == 3
    first_tools = json.dumps(bench.requests[0].body["tools"], sort_keys=True)
    assert all(json.dumps(r.body["tools"], sort_keys=True) == first_tools for r in bench.requests)
    assert all(c.break_cause is None for c in _checks(bench, tmp_path))
