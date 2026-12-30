"""Component tests for headless ``--print`` CI flags across standalone and Worker modes."""
from __future__ import annotations

import json
import sys

import pytest

from openprogram.interfaces.cli import chat as chat_module
from openprogram.interfaces.cli.print_mode import print_turn, worker_turn
from openprogram.models.providers.catalog import api_registry
from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
from openprogram.models.providers.failures.errors import ErrorReason, LLMError
from openprogram.models.providers.streaming.budget import get_spend_circuit_breaker
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    Model,
    ModelCost,
    TextContent,
    ToolCall,
    Usage,
)
from tests.component.cli.test_oneshot_via_worker import SESSION, _ack, _response, fake_worker
from tests.component.cli.test_print_turn import API, MODEL, MODEL_ID, PROVIDER, provider  # noqa: F401


class _RecordingProvider:
    """Fake provider capturing system prompt, wire tools, and model id per request."""

    def __init__(
        self,
        *,
        rounds: int = 0,
        fail_models: dict[str, BaseException] | None = None,
        call_tool: tuple[str, dict] | None = None,
    ) -> None:
        self.rounds = rounds
        self.fail_models = dict(fail_models or {})
        self.call_tool = call_tool
        self.calls: list[dict] = []
        self.tool_results: dict[str, str] = {}

    def stream(self, model, context, options=None):
        return self.stream_simple(model, context, options)

    async def stream_simple(self, model, context, options=None):
        if not context.tools and self.call_tool is None and self.rounds > 0:
            # Side-work call (e.g. title)
            msg = AssistantMessage(
                content=[TextContent(text="Title")],
                api=model.api,
                provider=model.provider,
                model=model.id,
                stop_reason="stop",
                timestamp=0,
            )
            yield EventStart(partial=msg)
            yield EventDone(reason="stop", message=msg)
            return

        model_ref = f"{model.provider}/{model.id}"
        self.calls.append({
            "model": model_ref,
            "system_prompt": context.system_prompt or "",
            "tools": [t.name for t in (context.tools or ())],
            "web_search": getattr(options, "web_search", None),
        })
        for item in context.messages or ():
            if getattr(item, "role", None) == "toolResult":
                self.tool_results[item.tool_call_id] = "".join(
                    getattr(part, "text", "") or "" for part in item.content
                )

        if model_ref in self.fail_models:
            raise self.fail_models[model_ref]

        n = sum(1 for c in self.calls if c["model"] not in self.fail_models)
        message = AssistantMessage(
            content=[],
            api=model.api,
            provider=model.provider,
            model=model.id,
            stop_reason="stop",
            timestamp=0,
            usage=Usage(input=100, output=10, cache_read=50, total_tokens=160),
        )
        yield EventStart(partial=message)
        if self.call_tool is not None and n == 1:
            tname, targs = self.call_tool
            message.content = [ToolCall(id="tc1", name=tname, arguments=targs)]
            message.stop_reason = "toolUse"
        elif n <= self.rounds:
            message.content = [
                ToolCall(
                    id=f"c{n}",
                    name="write",
                    arguments={"file_path": f"r{n}.txt", "content": str(n)},
                )
            ]
            message.stop_reason = "toolUse"
        else:
            message.content = [TextContent(text=f"answered by {model_ref} after {n} calls")]
        yield EventDone(reason=message.stop_reason, message=message)


def _install_recording(monkeypatch: pytest.MonkeyPatch, fake: _RecordingProvider, *extra_models: str) -> None:
    monkeypatch.setitem(api_registry._registry, API, fake)
    for ref in (MODEL, *extra_models):
        prov, _, mid = ref.partition("/")
        monkeypatch.setitem(
            ENABLED_MODELS,
            ref,
            Model(
                id=mid,
                name=mid,
                api=API,
                provider=prov,
                base_url="http://print-ci.invalid",
                cost=ModelCost(
                    input=1.0,
                    output=2.0,
                    cache_read=0.1,
                    cache_write=0.0,
                    source="configured",
                ),
            ),
        )


# ---------------------------------------------------------------------------
# --max-turns (standalone)
# ---------------------------------------------------------------------------

def test_max_turns_bounds_agent_rounds_and_fails_cleanly(provider, capsys) -> None:  # noqa: F811
    fake = provider(5)
    with pytest.raises(SystemExit) as exited:
        chat_module.run_cli_chat(
            oneshot="keep writing",
            tui=False,
            model=MODEL,
            permission_mode="bypass",
            output_format="json",
            max_turns=2,
        )
    assert exited.value.code == 1
    assert fake.calls == 2
    out = capsys.readouterr()
    record = json.loads(out.out.strip().splitlines()[-1])
    assert record["ended"] == "failed"
    assert "iteration limit (2)" in (record["error"] or "").lower()
    assert record["agent_rounds"] == 2


def test_max_turns_succeeds_when_completed_within_limit(provider, capsys) -> None:  # noqa: F811
    fake = provider(2)
    chat_module.run_cli_chat(
        oneshot="write two",
        tui=False,
        model=MODEL,
        permission_mode="bypass",
        output_format="json",
        max_turns=3,
    )
    assert fake.calls == 3
    record = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert record["ended"] == "completed"
    assert record["reply"] == "wrote 2 files"
    assert record["agent_rounds"] == 3


# ---------------------------------------------------------------------------
# --max-budget-usd (standalone)
# ---------------------------------------------------------------------------

def test_max_budget_usd_stops_run_when_spend_reaches_cap(provider, capsys) -> None:  # noqa: F811
    # Each round costs (100*$1 + 10*$2 + 50*$0.1) / 1e6 = $0.000125.
    # With cap=$0.0002, round 1 ($0.000125) and round 2 ($0.000250) run,
    # then round 3 is blocked by TurnBudgetGuard's SpendCircuitBreaker.
    global_breaker = get_spend_circuit_breaker()
    before_caps = (global_breaker._explicit_caps, global_breaker._session_cap_usd)

    fake = provider(5)
    with pytest.raises(SystemExit) as exited:
        chat_module.run_cli_chat(
            oneshot="write files",
            tui=False,
            model=MODEL,
            permission_mode="bypass",
            output_format="json",
            max_budget_usd=0.0002,
        )
    assert exited.value.code == 1
    assert fake.calls == 2
    record = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert record["ended"] == "failed"
    assert "cap" in (record["error"] or "").lower()
    assert record["cost_usd"] == pytest.approx(2 * 125 / 1_000_000)
    assert (global_breaker._explicit_caps, global_breaker._session_cap_usd) == before_caps


def test_max_budget_usd_completes_when_under_cap(provider, capsys) -> None:  # noqa: F811
    fake = provider(1)
    chat_module.run_cli_chat(
        oneshot="write one",
        tui=False,
        model=MODEL,
        permission_mode="bypass",
        output_format="json",
        max_budget_usd=0.01,
    )
    assert fake.calls == 2
    record = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert record["ended"] == "completed"
    assert record["reply"] == "wrote 1 files"


# ---------------------------------------------------------------------------
# --fallback-model (standalone, real failover_stream_fn)
# ---------------------------------------------------------------------------

def test_fallback_model_switches_in_order_on_primary_failure(
    provider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    provider(0)
    fallback_1 = f"{PROVIDER}/backup-1"
    fallback_2 = f"{PROVIDER}/backup-2"
    fake = _RecordingProvider(
        rounds=0,
        fail_models={
            MODEL: LLMError("429 rate limited", reason=ErrorReason.RATE_LIMIT, retryable=True),
            fallback_1: LLMError("503 overloaded", reason=ErrorReason.PROVIDER_INTERNAL, retryable=True),
        },
    )
    _install_recording(monkeypatch, fake, fallback_1, fallback_2)

    chat_module.run_cli_chat(
        oneshot="answer me",
        tui=False,
        model=MODEL,
        fallback_models=[fallback_1, fallback_2],
        output_format="json",
    )
    record = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert record["ended"] == "completed"
    assert record["reply"] == f"answered by {fallback_2} after 1 calls"
    assert [c["model"] for c in fake.calls] == [MODEL, fallback_1, fallback_2]


# ---------------------------------------------------------------------------
# --allowed-tools / --disallowed-tools (standalone, including deny invariants)
# ---------------------------------------------------------------------------

def test_allowed_and_disallowed_tools_filter_wire_tools_and_deny_wins(
    provider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    provider(0)
    fake = _RecordingProvider(rounds=0)
    _install_recording(monkeypatch, fake)

    chat_module.run_cli_chat(
        oneshot="inspect",
        tui=False,
        model=MODEL,
        allowed_tools=["read", "grep", "bash"],
        disallowed_tools=["bash"],
        output_format="json",
    )
    record = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert record["ended"] == "completed"
    assert set(fake.calls[0]["tools"]) == {"read", "grep"}


def test_allowed_tools_cannot_weaken_no_web_or_explicit_permission_deny(
    provider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    provider(0)
    target = tmp_path / "task" / "secret.txt"
    target.write_text("top-secret", encoding="utf-8")

    # 1. --no-web still removes web_search even when --allowed-tools names it.
    fake_web = _RecordingProvider(rounds=0)
    _install_recording(monkeypatch, fake_web)
    chat_module.run_cli_chat(
        oneshot="check",
        tui=False,
        model=MODEL,
        no_web=True,
        allowed_tools=["read", "web_search"],
        output_format="json",
    )
    assert set(fake_web.calls[0]["tools"]) == {"read"}
    assert fake_web.calls[0]["web_search"] is None
    capsys.readouterr()

    # 2. Explicit permission deny rule for read still blocks read even when --allowed-tools read.
    from openprogram.runtime.permissions.modes import as_permission_rules
    from openprogram.runtime.conversation.session_settings import session_config

    monkeypatch.setattr(
        session_config,
        "conversation_permission",
        lambda _sid: {
            "permission_mode": "bypass",
            "permission_rules": as_permission_rules({"deny": ["read"]}),
        },
    )
    fake_read = _RecordingProvider(
        rounds=0,
        call_tool=("read", {"file_path": str(target)}),
    )
    _install_recording(monkeypatch, fake_read)
    chat_module.run_cli_chat(
        oneshot="read the file",
        tui=False,
        model=MODEL,
        allowed_tools=["read"],
        output_format="json",
    )
    record = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert record["ended"] == "completed"
    assert "top-secret" not in fake_read.tool_results.get("tc1", "")
    assert any(d["tool"] == "read" for d in record["permission_denials"])


# ---------------------------------------------------------------------------
# --append-system-prompt (standalone, core prompt preserved & non-sticky)
# ---------------------------------------------------------------------------

def test_append_system_prompt_appends_without_replacing_or_persisting(
    provider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    provider(0)
    fake = _RecordingProvider(rounds=0)
    _install_recording(monkeypatch, fake)

    marker = "CUSTOM_CI_RULE: ALWAYS RETURN EXACTLY ONE LINE."
    chat_module.run_cli_chat(
        oneshot="turn 1",
        tui=False,
        model=MODEL,
        append_system_prompt=marker,
        output_format="json",
    )
    first = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert first["ended"] == "completed"
    prompt_1 = fake.calls[0]["system_prompt"]
    assert prompt_1.endswith(f"\n\n{marker}")
    # OpenProgram's core system prompt precedes the appended instructions.
    assert len(prompt_1) > len(marker) + 100

    # Resuming the same session without --append-system-prompt does NOT inherit marker.
    chat_module.run_cli_chat(
        oneshot="turn 2",
        resume=first["session_id"],
        tui=False,
        model=MODEL,
        output_format="json",
    )
    second = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert second["ended"] == "completed"
    prompt_2 = fake.calls[1]["system_prompt"]
    assert marker not in prompt_2


# ---------------------------------------------------------------------------
# Worker-backed mode (worker_turn + chat.py capability negotiation)
# ---------------------------------------------------------------------------

def test_worker_turn_sends_all_ci_flags_and_omits_when_absent() -> None:
    def script(connection, command):
        _ack(connection, command)
        _response(connection, SESSION, type="result", content="ok", msg_id="u1", assistant_msg_id="a1")

    with fake_worker(script, capabilities=("turn_overrides", "no_web", "turn_print_controls")) as (endpoint, seen):
        turn = worker_turn.run_turn_via_worker(
            endpoint,
            SESSION,
            "run ci",
            max_turns=3,
            max_budget_usd=0.25,
            fallback_models=["openai/gpt-5-mini", "anthropic/claude-haiku-4-5"],
            allowed_tools=["read", "grep"],
            disallowed_tools=["bash"],
            append_system_prompt="Be concise.",
        )
    assert turn.reply == "ok"
    cmd = seen["commands"][0]
    assert cmd["turn_max_turns"] == 3
    assert cmd["turn_max_budget_usd"] == pytest.approx(0.25)
    assert cmd["turn_fallback_models"] == ["openai/gpt-5-mini", "anthropic/claude-haiku-4-5"]
    assert cmd["turn_allowed_tools"] == ["read", "grep"]
    assert cmd["turn_disallowed_tools"] == ["bash"]
    assert cmd["turn_append_system_prompt"] == "Be concise."

    # Without the flags, none of the turn_* keys appear on the wire.
    with fake_worker(script) as (endpoint, seen_plain):
        worker_turn.run_turn_via_worker(endpoint, SESSION, "plain")
    plain_cmd = seen_plain["commands"][0]
    for key in (
        "turn_max_turns",
        "turn_max_budget_usd",
        "turn_fallback_models",
        "turn_allowed_tools",
        "turn_disallowed_tools",
        "turn_append_system_prompt",
    ):
        assert key not in plain_cmd


def test_chat_worker_mode_forwards_ci_flags_and_warns_only_for_older_worker(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(print_turn, "use_model", lambda _m: None)

    def script(connection, command):
        _ack(connection, command)
        _response(connection, command["session_id"], type="result", content="worker ok",
                  msg_id="u1", assistant_msg_id="a1")

    # Modern worker advertising turn_print_controls: no warning.
    with fake_worker(
        script,
        capabilities=("turn_overrides", "no_web", "turn_print_controls"),
    ) as (endpoint, seen_new):
        monkeypatch.setattr(worker_turn, "resolve_worker", lambda: endpoint)
        chat_module.run_cli_chat(
            oneshot="check",
            tui=False,
            max_turns=2,
            max_budget_usd=0.5,
            fallback_models=["openai/gpt-5-mini"],
            allowed_tools=["read"],
            disallowed_tools=["bash"],
            append_system_prompt="One line.",
            output_format="json",
        )
    out_new = capsys.readouterr()
    assert json.loads(out_new.out.strip())["reply"] == "worker ok"
    assert "older than this command" not in out_new.err
    cmd = seen_new["commands"][0]
    assert cmd["turn_max_turns"] == 2
    assert cmd["turn_max_budget_usd"] == pytest.approx(0.5)
    assert cmd["turn_fallback_models"] == ["openai/gpt-5-mini"]
    assert cmd["turn_allowed_tools"] == ["read"]
    assert cmd["turn_disallowed_tools"] == ["bash"]
    assert cmd["turn_append_system_prompt"] == "One line."

    # Older worker advertising capabilities without turn_print_controls: warns on stderr.
    with fake_worker(script, capabilities=("turn_overrides", "no_web")) as (endpoint, _seen_old):
        monkeypatch.setattr(worker_turn, "resolve_worker", lambda: endpoint)
        chat_module.run_cli_chat(
            oneshot="check",
            tui=False,
            max_turns=2,
            output_format="json",
        )
    out_old = capsys.readouterr()
    assert json.loads(out_old.out.strip())["reply"] == "worker ok"
    assert "older than this command" in out_old.err
