"""Synchronous memory-writer adapter over OpenProgram's normal Agent.

The memory store (``openprogram.state.memory``) asks for a writer through
``state.memory.writer_agent``; ``openprogram.runtime`` registers
:class:`OpenProgramAgent` there when it loads.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from openprogram.models.usage import usage_scope
from openprogram.models.usage.event import CALL_KIND_MEMORY
from openprogram.runtime.agent.loop.runner import ITERATION_LIMIT_MESSAGE
from openprogram.runtime.agent.loop.session import AgentSession
from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.models.providers.types import (
    AssistantMessage,
    Model,
    TextContent,
    ToolCall,
    ToolResultMessage,
)

from openprogram.state.memory.writer_agent import (
    AgentExecutionError,
    AgentResult,
    WriterModelUnavailable,
)

logger = logging.getLogger(__name__)

# One detached trajectory can span many tool rounds. Keep a hung endpoint
# from consuming a post-turn worker and a session reservation indefinitely.
WRITER_TIMEOUT_SECONDS = 300.0


async def _run_detached(session: AgentSession, prompt: str, system_prompt: str):
    from openprogram.models.providers.failures.recovery import RecoveryState, current_recovery

    # SessionJobs copies context variables, including mutable foreground
    # recovery state. Give this independent invocation its own allowances.
    token = current_recovery.set(RecoveryState())
    loop = asyncio.get_running_loop()
    expires = loop.time() + WRITER_TIMEOUT_SECONDS
    deadline = asyncio.timeout_at(expires)
    abort = loop.call_at(expires, session.abort)
    try:
        async with deadline:
            final = await session.run(prompt)
        if not deadline.expired():
            if loop.time() < expires:
                return final
            # A provider that returned without yielding prevented both
            # timers from firing. Its result is still beyond the deadline.
            session.abort()
    except TimeoutError:
        if not deadline.expired():
            raise
    finally:
        abort.cancel()
        current_recovery.reset(token)
    # Also reject a late answer from a stream that handled cancellation.
    reported = [msg.usage for msg in session.messages
                if isinstance(msg, AssistantMessage) and msg.usage.tokens_reported]
    raise AgentExecutionError(
        "Memory writer exceeded its invocation deadline",
        _turn_records(session.messages), system_prompt=system_prompt, prompt=prompt,
        reason="timeout", retryable=True,
        input_tokens=sum(usage.input for usage in reported) if reported else None,
        output_tokens=sum(usage.output for usage in reported) if reported else None,
    )


FAST_MODEL_PREFIX = "auto:fast"


def _select_fast_model(profile: dict[str, Any]) -> Model | None:
    """Return the cheapest ready, allowed ``fast``-class model, or None."""
    from openprogram.models.listing import auto_model
    from openprogram.runtime.conversation.model_tools import resolve_model

    try:
        rows = auto_model.overview()
    except Exception:  # noqa: BLE001 - fall back to session/default model
        return None
    for row in rows:
        if (
            row.get("class") == "fast"
            and row.get("ready")
            and row.get("allowed", True)
            and row.get("provider")
            and row.get("id")
        ):
            try:
                return resolve_model(profile, f"{row['provider']}/{row['id']}")
            except Exception:  # noqa: BLE001
                continue
    return None


def _default_model_with_tier(override: str | None) -> tuple[Model, bool]:
    """Resolve ``(model, used_fast_tier)`` for a memory writer/extractor."""
    from openprogram.runtime.conversation.model_tools import (
        load_agent_profile,
        resolve_model,
    )
    from openprogram.runtime.agent_registry import manager
    from openprogram.models.providers.streaming.background_llm import background_model

    spec = manager.get_default()
    profile = load_agent_profile(spec.id if spec is not None else "main")
    if override and (
        override == FAST_MODEL_PREFIX
        or override.startswith(FAST_MODEL_PREFIX + "|")
    ):
        fallback_override = (
            override.split("|", 1)[1].strip() or None
            if "|" in override else None
        )
        fast = _select_fast_model(profile)
        if fast is not None:
            return fast, True
        override = fallback_override
    if not override:
        pair = background_model()
        if pair:
            try:
                return resolve_model(profile, f"{pair[0]}/{pair[1]}"), False
            except Exception as exc:  # noqa: BLE001 - a stale pick: the Agent's own model
                logger.info("memory writer: last used model %s/%s unavailable (%s)",
                            pair[0], pair[1], exc)
    return resolve_model(profile, override), False


def _default_model(override: str | None) -> Model:
    """The model a writer runs on.

    ``override`` is the model asked for: ``memory.writer.extract_model``,
    ``memory.writer.model``, ``auto:fast[|<fallback>]`` (cheapest ready fast
    model for Phase-1 extraction with graceful fallback), or the model the
    conversation being written was chatting with. Without one (an organize
    pass, which belongs to no conversation) it is the last used chat model,
    and when that does not resolve, the default Agent's own model.
    """
    return _default_model_with_tier(override)[0]


def _fallback_models() -> list[Model]:
    """Models to write on when the chosen one cannot be used at all.

    The default Agent's own model, then the last used one: both are
    models this install is known to reach, which a hand-set writer model
    is not.
    """
    from openprogram.runtime.conversation.model_tools import (
        load_agent_profile,
        resolve_model,
    )
    from openprogram.runtime.agent_registry import manager
    from openprogram.models.providers.streaming.background_llm import background_model

    candidates: list[Model] = []
    try:
        spec = manager.get_default()
        profile = load_agent_profile(spec.id if spec is not None else "main")
    except Exception:  # noqa: BLE001 - no fallback is not a failure
        return candidates
    pair = background_model()
    overrides = [None] if profile.get("model") else []
    if pair:
        overrides.append(f"{pair[0]}/{pair[1]}")
    for override in overrides:
        try:
            candidates.append(resolve_model(profile, override))
        except Exception:  # noqa: BLE001
            continue
    return candidates


# Failures that say this model cannot serve this account at all: a
# rejected credential, a plan without access, a model the provider does
# not offer. Waiting does not fix them; another model does.
_UNUSABLE_MODEL = frozenset({
    "auth", "authentication", "authz", "authorization",
    "invalid", "invalid_request",
})


def _model_unusable(exc: AgentExecutionError) -> bool:
    reason = str(getattr(exc.reason, "value", exc.reason) or "").lower()
    if reason in _UNUSABLE_MODEL:
        return True
    # An exhausted usage plan is reported as a rate limit nobody should
    # wait out.
    return reason == "rate_limit" and exc.retryable is False


def _not_offered(exc: AgentExecutionError) -> bool:
    """A model refused as not offered, rather than a credential or a plan:
    with every candidate refused so, there is no model to write on. A
    rejected credential keeps its own reason, and an exhausted plan is
    waited out."""
    reason = str(getattr(exc.reason, "value", exc.reason) or "").lower()
    return reason in ("invalid", "invalid_request")


def _same(left: Model, right: Model) -> bool:
    return (left.provider, left.id) == (right.provider, right.id)


_JSON_TYPES = {
    "string": str,
    "boolean": bool,
    "array": list,
    "object": dict,
    "integer": int,
    "number": (int, float),
}
_FENCED = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _schema_instruction(schema: dict[str, Any]) -> str:
    return (
        "Reply with exactly one JSON object and nothing else: no prose, "
        "no code fence. It must match this JSON Schema:\n"
        + json.dumps(schema, ensure_ascii=False)
    )


def _structured(text: str, schema: dict[str, Any]) -> dict[str, Any] | None:
    """The JSON object a reply carries, if it matches the schema's shape.

    The model is asked for bare JSON, but a fenced block or a sentence
    around the object is common enough to accept. A reply that does not
    parse, or misses a required field, is None; the caller asks again.
    """
    candidates = [text.strip()]
    candidates += _FENCED.findall(text)
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict) and _matches(value, schema):
            return value
    return None


def _matches(value: dict[str, Any], schema: dict[str, Any]) -> bool:
    properties = schema.get("properties") or {}
    for key in schema.get("required") or ():
        if key not in value:
            return False
    for key, spec in properties.items():
        if key not in value or not isinstance(spec, dict):
            continue
        expected = _JSON_TYPES.get(str(spec.get("type")))
        if expected is None:
            continue
        item = value[key]
        if expected is not bool and isinstance(item, bool):
            return False
        if not isinstance(item, expected):
            return False
    return True


def _native_tool(definition: Any) -> AgentTool:
    """Adapt a managed memory tool without duplicating its policy."""

    async def execute(call_id, arguments, cancel, on_update):
        result = await definition.handler(arguments)
        blocks = result.get("content") or []
        text = "\n".join(
            str(block.get("text") or "")
            for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        )
        if result.get("is_error"):
            raise RuntimeError(text or f"{definition.name} failed")
        return AgentToolResult(content=[TextContent(text=text or "(no output)")])

    return AgentTool(
        name=definition.name,
        description=definition.description,
        parameters=definition.input_schema,
        label=definition.name,
        execute=execute,
    )


def _turn_records(messages: list[Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, AssistantMessage):
            records.extend({
                "tool": block.name,
                "arguments": {
                    key: str(value)[:200]
                    for key, value in block.arguments.items()
                },
            } for block in message.content if isinstance(block, ToolCall))
        elif isinstance(message, ToolResultMessage):
            text = "\n".join(
                block.text for block in message.content
                if isinstance(block, TextContent)
            )
            records.append({"result": text[:300], "is_error": message.is_error})
    return records



def _least_reasoning(model: Any) -> str:
    """The least reasoning this model can be asked for.

    ``"off"`` where the model can say so (an off value on the wire) or
    reasons only when asked (Claude: no thinking field, no thinking).
    Elsewhere ``"off"`` sends nothing and the model runs at its own default,
    high on several: measured, such models spent four to eight output tokens
    thinking for each one they wrote. They are asked for their lowest level
    instead (``"minimal"`` is clamped to the nearest one a model has).
    """
    if not getattr(model, "reasoning", False):
        return "off"
    from openprogram.models.providers.settings.thinking_spec import off_wire_value

    model_id = str(getattr(model, "id", "") or "")
    api = getattr(model, "api", None)
    try:
        if off_wire_value(getattr(model, "provider", ""), model_id, api) is not None:
            return "off"
    except Exception:  # noqa: BLE001 - an unreadable spec keeps the old request
        return "off"
    if api == "anthropic-messages" and "claude" in model_id.lower():
        return "off"
    return "minimal"

class OpenProgramAgent:
    """Run a detached AgentSession on the model asked for (the setting, or
    the conversation's own), else the last used one, else the default
    Agent's; a model that cannot be used falls back along the same line."""

    def __init__(
        self,
        model: str | None = None,
        *,
        stream_fn: Any | None = None,
    ) -> None:
        self.used_fast_tier = False
        is_fast_request = bool(
            isinstance(model, str)
            and (model == FAST_MODEL_PREFIX or model.startswith(FAST_MODEL_PREFIX + "|"))
        )
        try:
            if is_fast_request:
                self.model, self.used_fast_tier = _default_model_with_tier(model)
            else:
                self.model = _default_model(model)
                self.used_fast_tier = False
        except Exception as exc:
            # A writer model that no longer resolves is a stale setting or
            # a conversation's retired model, not a reason to stop writing
            # memory.
            fallback = next(iter(_fallback_models()), None) if model else None
            if fallback is None:
                raise WriterModelUnavailable(
                    f"no model to write memory on: {exc}"
                ) from exc
            logger.warning(
                "memory writer model %s is unavailable; writing on %s/%s",
                model, fallback.provider, fallback.id,
            )
            self.model = fallback
        self._stream_fn = stream_fn

    def run(self, **kwargs: Any) -> AgentResult:
        """Run on the chosen model; if it cannot be used at all, on the next.

        Only a failure before any tool ran moves to another model, so a
        retry never starts over a half-edited workspace. The model that
        worked stays chosen for the rest of this writer's runs.
        """
        tried = [self.model]
        while True:
            try:
                return self._run_once(**kwargs)
            except AgentExecutionError as exc:
                if exc.turns or not _model_unusable(exc):
                    raise
                fallback = next((
                    candidate for candidate in _fallback_models()
                    if not any(_same(candidate, seen) for seen in tried)
                ), None)
                if fallback is None:
                    if _not_offered(exc):
                        raise WriterModelUnavailable(
                            f"no model to write memory on: {exc}"
                        ) from exc
                    raise
                logger.warning(
                    "memory writer on %s/%s failed (%s); retrying on %s/%s",
                    self.model.provider, self.model.id, exc,
                    fallback.provider, fallback.id,
                )
                tried.append(fallback)
                self.model = fallback

    def _run_once(
        self,
        *,
        prompt: str,
        system_prompt: str,
        cwd: str | Path,
        tools: list[Any] | None = None,
        max_turns: int = 20,
        max_budget_usd: float | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> AgentResult:
        if max_turns < 1:
            raise ValueError("max_turns must be positive")
        if max_budget_usd is not None:
            raise ValueError(
                "max_budget_usd is not supported by the OpenProgram writer"
            )
        if output_schema is not None:
            system_prompt = f"{system_prompt}\n\n{_schema_instruction(output_schema)}"
        resolved_cwd = Path(cwd).resolve()
        if not resolved_cwd.is_dir():
            raise ValueError(f"agent working directory does not exist: {resolved_cwd}")

        started = time.monotonic()
        session = AgentSession(
            self.model,
            tools=[_native_tool(tool) for tool in tools or []],
            system_prompt=system_prompt,
            thinking_level=_least_reasoning(self.model),
            max_iterations=max_turns,
            stream_fn=self._stream_fn,
        )
        # Every memory write, organize and verify pass comes through here.
        with usage_scope(call_kind=CALL_KIND_MEMORY):
            final = asyncio.run(_run_detached(session, prompt, system_prompt))
        messages = session.messages

        turns = _turn_records(messages)
        if final is None:
            raise AgentExecutionError(
                "OpenProgram Agent ended without an assistant result",
                turns, system_prompt=system_prompt, prompt=prompt,
            )
        stopped_at_limit = (
            final.stop_reason == "error"
            and ITERATION_LIMIT_MESSAGE in str(final.error_message or "")
        )
        if stopped_at_limit:
            # Every edit was checked as it landed, so what the run wrote by
            # its last step is a valid workspace. Keeping it is what any
            # model needs: one that takes more steps than the cap would
            # otherwise pay for the whole run and keep nothing, every time.
            logger.info("memory writer on %s/%s stopped at %d steps; keeping its edits",
                        self.model.provider, self.model.id, max_turns)
        assistants = [
            message for message in messages
            if isinstance(message, AssistantMessage)
        ]
        if not stopped_at_limit and final.stop_reason == "error":
            raise AgentExecutionError(
                final.error_message or "OpenProgram Agent failed",
                turns,
                system_prompt=system_prompt,
                prompt=prompt,
                retryable=final.error_retryable,
                reason=final.error_reason,
                input_tokens=sum(m.usage.input for m in assistants),
                output_tokens=sum(m.usage.output for m in assistants),
            )
        text = "\n".join(
            block.text for block in final.content
            if isinstance(block, TextContent)
        ).strip()
        input_tokens = sum(message.usage.input for message in assistants)
        output_tokens = sum(message.usage.output for message in assistants)
        cache_creation = sum(message.usage.cache_write for message in assistants)
        cache_read = sum(message.usage.cache_read for message in assistants)
        cost = sum(message.usage.cost.total for message in assistants)
        duration_ms = int((time.monotonic() - started) * 1000)
        return AgentResult(
            text=text,
            structured_output=(
                _structured(text, output_schema)
                if output_schema is not None else None
            ),
            num_turns=len(assistants),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_input_tokens=cache_creation,
            cache_read_input_tokens=cache_read,
            anthropic_equivalent_cost_usd=cost or None,
            duration_ms=duration_ms,
            duration_api_ms=duration_ms,
            stop_reason="max_turns" if stopped_at_limit else final.stop_reason,
            session_id="memory-writer",
            turns=turns,
            system_prompt=system_prompt,
            prompt=prompt,
            reply=text,
        )
