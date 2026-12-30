"""Unit tests for headless ``--print`` CI flags, parser laziness, validation, tool filters, and WS parsing."""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from openprogram.interfaces.cli import application, parser as cli_parser
from openprogram.interfaces.cli.print_mode import print_turn
from openprogram.interfaces.server import handshake
from openprogram.interfaces.server.websocket_actions.chat import turn as chat_turn
from openprogram.interfaces.server.websocket_actions.chat.turn_request import (
    TURN_OVERRIDES,
    _parse_chat_command,
    read_turn_overrides,
)
from openprogram.models.providers.streaming.budget import (
    BudgetExhaustedError,
    get_spend_circuit_breaker,
)
from openprogram.models.providers.types import AgentTool, AgentToolResult, AssistantMessage, Model, ModelCost, Usage
from openprogram.runtime.agent.turns.request import TurnRequest, following_request
from openprogram.runtime.conversation.model_tools import apply_turn_tool_filters, resolve_tools
from openprogram.runtime.conversation.production_driver.shared import normalize_agent_turn_payload
from openprogram.runtime.conversation.turn_runtime.turn_budget import TurnBudgetGuard
from tests.support.owner_client import OWNER_SCOPE


def _parse(monkeypatch: pytest.MonkeyPatch, *argv: str):
    monkeypatch.setattr(sys, "argv", ["openprogram", *argv])
    return application._parse_arguments()[1]


def _make_tool(name: str) -> AgentTool:
    async def _exec(call_id, args, cancel, on_update):
        return AgentToolResult(content=[], details={})

    return AgentTool(name=name, description=name, parameters={}, label=name, execute=_exec)


# ---------------------------------------------------------------------------
# Parser parsing + cold-start laziness + TUI detection
# ---------------------------------------------------------------------------

def test_parser_accepts_all_headless_ci_flags_and_normalizes_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    args = _parse(
        monkeypatch,
        "-p", "audit repo",
        "--max-turns", "4",
        "--max-budget-usd", "0.75",
        "--fallback-model", "anthropic/claude-haiku-4-5, openai/gpt-5-mini",
        "--fallback-model", "openai/gpt-5-mini",
        "--fallback-model", "google/gemini-2.5-flash",
        "--allowed-tools", "read, grep",
        "--allowed-tools", "read",
        "--allowed-tools", "glob",
        "--disallowed-tools", "bash,write",
        "--disallowed-tools", "bash",
        "--append-system-prompt", "Be concise and cite line numbers.",
    )
    assert args.max_turns == 4
    assert args.max_budget_usd == pytest.approx(0.75)
    assert args.fallback_models == [
        "anthropic/claude-haiku-4-5",
        "openai/gpt-5-mini",
        "google/gemini-2.5-flash",
    ]
    assert args.allowed_tools == ["read", "grep", "glob"]
    assert args.disallowed_tools == ["bash", "write"]
    assert args.append_system_prompt == "Be concise and cite line numbers."

    opts = application._print_options(args)
    assert opts == {
        "max_turns": 4,
        "max_budget_usd": pytest.approx(0.75),
        "fallback_models": [
            "anthropic/claude-haiku-4-5",
            "openai/gpt-5-mini",
            "google/gemini-2.5-flash",
        ],
        "allowed_tools": ["read", "grep", "glob"],
        "disallowed_tools": ["bash", "write"],
        "append_system_prompt": "Be concise and cite line numbers.",
    }


def test_parser_accepts_ci_flags_before_and_after_tui_verb(monkeypatch: pytest.MonkeyPatch) -> None:
    before = _parse(
        monkeypatch,
        "--max-turns", "3",
        "--max-budget-usd", "1.5",
        "--allowed-tools", "read",
        "tui", "-p", "hi",
    )
    assert (before.max_turns, before.max_budget_usd, before.allowed_tools) == (3, 1.5, ["read"])

    after = _parse(
        monkeypatch,
        "chat", "-p", "hi",
        "--max-turns", "2",
        "--disallowed-tools", "bash",
        "--append-system-prompt", "Short reply.",
    )
    assert (after.max_turns, after.disallowed_tools, after.append_system_prompt) == (
        2,
        ["bash"],
        "Short reply.",
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["-p", "hi", "--max-turns", "3"],
        ["-p", "hi", "--max-turns=3", "--max-budget-usd=0.25"],
        ["-p", "hi", "--fallback-model", "openai/gpt-5-mini", "--allowed-tools", "read,grep"],
        ["-p", "hi", "--disallowed-tools=bash", "--append-system-prompt", "Extra note"],
        ["--max-turns", "2", "--allowed-tools", "read", "-p", "hi"],
    ],
)
def test_ci_flags_preserve_parser_cold_start_laziness_and_tui_bypass(argv: list[str]) -> None:
    can_lazy, builder = cli_parser._detect_lazy_builder(argv)
    assert (can_lazy, builder) == (True, None)
    assert application._looks_like_tui_invocation(argv) is False


# ---------------------------------------------------------------------------
# CLI validation errors (exit 2)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "argv",
    [
        ("--max-turns", "3"),
        ("--max-turns", "0"),
        ("--max-budget-usd", "1.0"),
        ("--max-budget-usd", "0"),
        ("--fallback-model", "openai/gpt-5-mini"),
        ("--allowed-tools", "read"),
        ("--disallowed-tools", "bash"),
        ("--append-system-prompt", "note"),
        ("--append-system-prompt", ""),
        ("-p", "hi", "--max-turns", "0"),
        ("-p", "hi", "--max-turns", "-2"),
        ("-p", "hi", "--max-turns", "abc"),
        ("-p", "hi", "--max-budget-usd", "0"),
        ("-p", "hi", "--max-budget-usd", "-0.5"),
        ("-p", "hi", "--max-budget-usd", "nan"),
        ("-p", "hi", "--max-budget-usd", "inf"),
        ("-p", "hi", "--max-budget-usd", "not-a-number"),
        ("-p", "hi", "--fallback-model", ""),
        ("-p", "hi", "--fallback-model", " , "),
        ("-p", "hi", "--fallback-model", "gpt-5-mini"),
        ("-p", "hi", "--fallback-model", "openai/"),
        ("-p", "hi", "--fallback-model", "/gpt-5-mini"),
        ("-p", "hi", "--allowed-tools", ""),
        ("-p", "hi", "--allowed-tools", " , "),
        ("-p", "hi", "--disallowed-tools", ""),
        ("-p", "hi", "--append-system-prompt", ""),
        ("-p", "hi", "--append-system-prompt", "   \n\t "),
        ("-p", "hi", "--append-system-prompt", "x" * (print_turn.MAX_APPEND_SYSTEM_PROMPT_CHARS + 1)),
    ],
)
def test_invalid_ci_flag_values_exit_2(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
) -> None:
    with pytest.raises(SystemExit) as left:
        _parse(monkeypatch, *argv)
    assert left.value.code == 2
    assert capsys.readouterr().err.strip()


def test_programmatic_validators_reject_invalid_types_and_values() -> None:
    for bad_turns in (0, -1, True, False, "2"):
        with pytest.raises(ValueError):
            print_turn.validate_max_turns(bad_turns)  # type: ignore[arg-type]
    for bad_budget in (0, 0.0, -1.0, float("nan"), float("inf"), True, "1.0"):
        with pytest.raises(ValueError):
            print_turn.validate_max_budget_usd(bad_budget)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        print_turn.parse_fallback_models(["badformat"])
    with pytest.raises(ValueError):
        print_turn.parse_tool_list([" , "], flag="--allowed-tools")
    with pytest.raises(ValueError):
        print_turn.validate_append_system_prompt("   ")


# ---------------------------------------------------------------------------
# Worker WS command parsing, fail-closed refusal, capability, and TurnRequest
# ---------------------------------------------------------------------------

def test_worker_turn_overrides_parse_and_refuse_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "turn_print_controls" in handshake.CHAT_CAPABILITIES
    keys = {o.key: o for o in TURN_OVERRIDES}
    for key in (
        "turn_max_turns",
        "turn_max_budget_usd",
        "turn_fallback_models",
        "turn_allowed_tools",
        "turn_disallowed_tools",
        "turn_append_system_prompt",
    ):
        assert key in keys and keys[key].sticky is False

    parsed = read_turn_overrides({
        "turn_max_turns": 5,
        "turn_max_budget_usd": 0.5,
        "turn_fallback_models": ["anthropic/claude-haiku-4-5", "openai/gpt-5-mini"],
        "turn_allowed_tools": ["read", "grep"],
        "turn_disallowed_tools": ["bash"],
        "turn_append_system_prompt": "Cite file paths.",
    })
    assert parsed["turn_max_turns"] == 5
    assert parsed["turn_max_budget_usd"] == pytest.approx(0.5)
    assert parsed["turn_fallback_models"] == ["anthropic/claude-haiku-4-5", "openai/gpt-5-mini"]
    assert parsed["turn_allowed_tools"] == ["read", "grep"]
    assert parsed["turn_disallowed_tools"] == ["bash"]
    assert parsed["turn_append_system_prompt"] == "Cite file paths."

    class _FakeWS:
        def __init__(self) -> None:
            self.scope = OWNER_SCOPE
            self.sent: list[str] = []

        async def send_text(self, text: str) -> None:
            self.sent.append(text)

    for bad_cmd in (
        {"action": "chat", "text": "hi", "session_id": "s", "turn_max_turns": 0},
        {"action": "chat", "text": "hi", "session_id": "s", "turn_max_turns": -3},
        {"action": "chat", "text": "hi", "session_id": "s", "turn_max_turns": True},
        {"action": "chat", "text": "hi", "session_id": "s", "turn_max_budget_usd": 0},
        {"action": "chat", "text": "hi", "session_id": "s", "turn_max_budget_usd": -0.2},
        {"action": "chat", "text": "hi", "session_id": "s", "turn_max_budget_usd": float("nan")},
        {"action": "chat", "text": "hi", "session_id": "s", "turn_fallback_models": ["bad"]},
        {"action": "chat", "text": "hi", "session_id": "s", "turn_allowed_tools": []},
        {"action": "chat", "text": "hi", "session_id": "s", "turn_disallowed_tools": [""]},
        {"action": "chat", "text": "hi", "session_id": "s", "turn_append_system_prompt": "   "},
    ):
        ws = _FakeWS()
        result = asyncio.run(_parse_chat_command(ws, bad_cmd))
        assert result is None, bad_cmd
        assert ws.sent and "invalid_turn_override" in ws.sent[-1]


def test_one_turn_fields_and_turn_request_serialization_and_inheritance(monkeypatch: pytest.MonkeyPatch) -> None:
    enabled: list[tuple[str, str]] = []
    from openprogram.models.providers.catalog import enabled_models

    monkeypatch.setattr(
        enabled_models,
        "use_model_in_process",
        lambda prov, mid: enabled.append((prov, mid)) or True,
    )
    ws = SimpleNamespace(scope=OWNER_SCOPE)
    req = asyncio.run(
        _parse_chat_command(
            ws,
            {
                "action": "chat",
                "text": "check",
                "session_id": "s",
                "turn_max_turns": 3,
                "turn_max_budget_usd": 0.4,
                "turn_fallback_models": ["openai/gpt-5-mini", "anthropic/claude-haiku-4-5"],
                "turn_allowed_tools": ["read", "grep"],
                "turn_disallowed_tools": ["bash"],
                "turn_append_system_prompt": "Return plain bullet points.",
            },
        )
    )
    assert req is not None
    fields = chat_turn._one_turn_fields(req)
    assert fields == {
        "max_turns": 3,
        "max_budget_usd": pytest.approx(0.4),
        "fallback_models": ["openai/gpt-5-mini", "anthropic/claude-haiku-4-5"],
        "allowed_tools": ["read", "grep"],
        "disallowed_tools": ["bash"],
        "append_system_prompt": "Return plain bullet points.",
    }
    assert enabled == [("openai", "gpt-5-mini"), ("anthropic", "claude-haiku-4-5")]

    # Default None values are omitted from normalized durable payloads for backwards compatibility.
    plain_req = TurnRequest(session_id="s", user_text="hi", agent_id="main", source="cli")
    plain_payload = normalize_agent_turn_payload({
        "version": 1,
        "kind": "chat",
        "request": {
            "session_id": plain_req.session_id,
            "user_text": plain_req.user_text,
            "agent_id": plain_req.agent_id,
            "source": plain_req.source,
            "max_turns": None,
            "max_budget_usd": None,
            "fallback_models": None,
            "allowed_tools": None,
            "disallowed_tools": None,
            "append_system_prompt": None,
        },
    })
    for key in ("max_turns", "max_budget_usd", "fallback_models", "allowed_tools", "disallowed_tools", "append_system_prompt"):
        assert key not in plain_payload["request"]

    # Non-None values survive admission normalization and restart inheritance.
    bounded_payload = normalize_agent_turn_payload({
        "version": 1,
        "kind": "chat",
        "request": {
            "session_id": "s",
            "user_text": "hi",
            "agent_id": "main",
            "source": "cli",
            **fields,
        },
    })
    inherited = following_request(bounded_payload["request"], user_text="continue")
    for key, val in fields.items():
        assert bounded_payload["request"][key] == val
        assert inherited[key] == val


# ---------------------------------------------------------------------------
# Tool policy filter invariants (never weakens explicit denies)
# ---------------------------------------------------------------------------

def test_turn_tool_filters_apply_monotonic_allow_deny_without_weakening_profile_denies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = [_make_tool(n) for n in ("read", "grep", "write", "bash", "web_search", "mcp__docs__search")]

    # Allowlist + glob
    req_allow = SimpleNamespace(source="cli", allowed_tools=["read", "mcp__docs__*"], disallowed_tools=None)
    assert [t.name for t in apply_turn_tool_filters(tools, req_allow) or ()] == ["read", "mcp__docs__search"]

    # Denylist + glob
    req_deny = SimpleNamespace(source="cli", allowed_tools=None, disallowed_tools=["bash", "web_*"])
    assert [t.name for t in apply_turn_tool_filters(tools, req_deny) or ()] == [
        "read", "grep", "write", "mcp__docs__search"
    ]

    # Explicit deny wins over allow when both list the same tool
    req_both = SimpleNamespace(source="cli", allowed_tools=["read", "bash"], disallowed_tools=["bash"])
    assert [t.name for t in apply_turn_tool_filters(tools, req_both) or ()] == ["read"]

    # Unmatched allowlist fails closed (returns empty list, never all tools)
    req_none = SimpleNamespace(source="cli", allowed_tools=["does_not_exist"], disallowed_tools=None)
    assert apply_turn_tool_filters(tools, req_none) == []

    # Profile explicitly disabling bash cannot be bypassed by --allowed-tools read,bash
    from openprogram.runtime import program_host

    fake_host = SimpleNamespace(
        DEFAULT_TOOLS=["read", "bash", "write"],
        agent_tools=lambda **kw: [t for t in tools if kw.get("names") is None or t.name in kw["names"]],
        apply_tool_policy=program_host.host().apply_tool_policy,
        as_resident=lambda t: t,
    )
    monkeypatch.setattr(program_host, "host", lambda: fake_host)
    profile = {"id": "restricted", "tools": {"mode": "automatic", "disabled": ["bash"]}}
    base = resolve_tools(profile, None, source="cli")
    filtered = apply_turn_tool_filters(base, SimpleNamespace(source="cli", allowed_tools=["read", "bash"], disallowed_tools=None))
    assert [t.name for t in filtered or ()] == ["read"]


# ---------------------------------------------------------------------------
# TurnBudgetGuard (turn-scoped SpendCircuitBreaker isolation)
# ---------------------------------------------------------------------------

def test_turn_budget_guard_enforces_cap_without_mutating_global_breaker() -> None:
    global_breaker = get_spend_circuit_breaker()
    before_explicit = global_breaker._explicit_caps
    before_session_cap = global_breaker._session_cap_usd

    model = Model(
        id="fake",
        name="fake",
        api="fake-api",
        provider="fakeprov",
        base_url="http://budget.invalid",
        cost=ModelCost(input=1.0, output=2.0, cache_read=0.0, cache_write=0.0, source="configured"),
    )
    guard = TurnBudgetGuard(session_id="sess-budget", max_budget_usd=0.05, model=model, initial_message_count=1)

    # First check (no spend yet) passes.
    guard.check_before_request([SimpleNamespace(role="user")])

    # One round ($0.02: 20,000 input tokens @ $1/MTok = $0.02) still under cap.
    cheap_msg = AssistantMessage(
        content=[],
        api="fake-api",
        provider="fakeprov",
        model="fake",
        timestamp=0,
        usage=Usage(input=20_000, output=0, total_tokens=20_000),
    )
    guard.check_before_request([SimpleNamespace(role="user"), cheap_msg])

    # Second round pushes cumulative cost to $0.06 >= $0.05 -> BudgetExhaustedError.
    expensive_msg = AssistantMessage(
        content=[],
        api="fake-api",
        provider="fakeprov",
        model="fake",
        timestamp=0,
        usage=Usage(input=40_000, output=0, total_tokens=40_000),
    )
    with pytest.raises(BudgetExhaustedError):
        guard.check_before_request([SimpleNamespace(role="user"), cheap_msg, expensive_msg])

    # Process-wide SpendCircuitBreaker was never mutated.
    assert global_breaker._explicit_caps is before_explicit
    assert global_breaker._session_cap_usd == before_session_cap
