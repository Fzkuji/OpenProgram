"""Claude Code's advisor on ``/v1/messages``, run by the gateway.

After yetone/magpie ``internal/gateway/advisor.go``, ``advisor_serve.go``
and ``advisor_usage.go`` (MIT License, Copyright (c) yetone). Claude Code's
advisor (``/advisor``, settings.json's ``advisorModel`` with
``CLAUDE_CODE_ENABLE_EXPERIMENTAL_ADVISOR_TOOL``, which the Claude Code
row's "Advisor model" writes: ``agents/claude_code.py``) is Anthropic's
server tool ``{"type": "advisor_20260301", "name": "advisor", "model": …}``:
the model calls ``advisor()`` with no arguments, Anthropic's server asks the
advisor model about the whole conversation, and the reply carries both, a
``server_tool_use`` block and an ``advisor_tool_result`` with the advice,
before the model goes on.

Every model behind the gateway is asked through ``stream_simple``, so no
upstream runs that server tool here. Where OpenProgram serves the advisor's
model (:func:`advisor_model`), the gateway runs it (:class:`AdvisedCall`,
after magpie's ``searchRounds`` and the loop of :mod:`.web_search`):

* the model is offered an ``advisor`` function tool of its own, which names
  no vendor and no gateway. Claude Code's instructions for the advisor stay
  as it wrote them; nothing about it is added to the prompt;
* a call of it is answered by asking the advisor model (:func:`advise`) the
  conversation as :func:`ask_for` gives it: the model's system prompt, its
  messages and what it said before the call, its tools offered with none to
  call, and an ask after. Its reasoning is left out, and so are Claude Code's
  instructions to call the advisor, with which it answered as the executor
  that it has no advisor (magpie #6804). Calls in one reply are answered in
  order, each seeing what the model said before it; past :data:`USES` a call
  is answered ``max_uses_exceeded``, as Anthropic's server answers it;
* a call that fails is told as Anthropic's server tells it, an
  ``advisor_tool_result_error`` with its ``error_code``, and the model goes
  on; the log says what failed (magpie #7354);
* the client hears each call as Anthropic's own (:func:`blocks`), and the
  next turn's history, which carries those blocks in the assistant's
  message, goes to the model as its call and the call's result
  (:func:`apart`);
* the advisor's call is a request of its own in the usage ledger (magpie
  ``advisorRows``): under the advisor's model, ``call_kind`` ``advisor``,
  labelled with the request's agent and in its session; the executor's own
  counts are its own, nothing taken from them or added to them.

An advisor OpenProgram doesn't serve is left out, and Claude Code's
instructions for it are said to be void as Claude Code says it
(:func:`void`), so the model doesn't call ``advisor()`` as one of the
agent's tools ("No such tool available: advisor").
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from typing import Any, AsyncIterator, Awaitable, Callable

from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    EventDone,
    EventServerToolEnd,
    Model,
    ServerToolUse,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)

from . import conversion as cv
from . import web_search
from .conversion import GatewayError

_log = logging.getLogger(__name__)

#: The name Claude Code gives its advisor tool, and the one the model calls it by.
TOOL = "advisor"
#: How many times one reply may call the advisor (magpie ``advisorUses``).
USES = 3
#: The longest reply the advisor model is asked for (magpie ``adviceMaxTokens``).
MAX_TOKENS = 4096
#: The usage ledger's ``call_kind`` of an advisor call (magpie ``usage.KindAdvisor``).
CALL_KIND = "advisor"
DESCRIPTION = ("Ask a stronger reviewer model for advice. Takes no parameters: the whole conversation so far is "
               "passed to it, and its advice comes back as the result.")
_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}
#: What the advisor model is asked after the conversation (magpie ``advisorAsk``).
ASK = ("You are the advisor the assistant has just consulted. Review the conversation above, in which the "
       "assistant works on the user's task, and answer its consultation yourself. Give the assistant brief, "
       "concrete advice for what to do next: the approach to take, what to check first, and any mistake or "
       "risk you see. Write plain text addressed to the assistant; do not call tools.")
#: Where the instructions Claude Code adds with its advisor on begin
#: ("# Advisor Tool\n\nYou have access to an `advisor` tool …"), and what
#: Claude Code itself says there once the advisor is turned off.
NOTE = "# Advisor Tool\n"
GONE = "The advisor tool is no longer available; disregard the earlier advisor instructions."
_REMINDER_END = "</system-reminder>"


# Which advisor a request asks for

def _named(value: Any) -> str:
    """The advisor model as Claude Code names it, its ``[1m]``/``[2m]`` mark
    dropped (magpie ``advisorID``)."""
    name = str(value or "").strip()
    return name.removesuffix("[1m]").removesuffix("[2m]")


def asks(raw_tools: Any) -> bool:
    """Whether a Messages request's tools hold Claude Code's advisor server
    tool (``advisor_*``)."""
    return any(isinstance(tool, dict) and str(tool.get("type") or "").startswith("advisor_")
               for tool in (raw_tools if isinstance(raw_tools, list) else []))


def asked(raw_tools: Any) -> str:
    """The advisor model a Messages request asks for, ``""`` when it asks
    for none or has a tool of its own by the advisor's name (magpie
    ``advisorAsked``)."""
    found = ""
    for tool in raw_tools if isinstance(raw_tools, list) else []:
        if not isinstance(tool, dict):
            continue
        if str(tool.get("type") or "").startswith("advisor_"):
            found = found or _named(tool.get("model"))
            continue
        if tool.get("name") == TOOL:
            return ""  # a tool of the client's own goes by the name
    return found


def advisor_model(raw_tools: Any) -> Model | None:
    """The model OpenProgram serves for the advisor a request asks for, by
    any spelling the gateway takes a request's own model by (a ``provider/
    model`` ref, its flat or dashed spelling, an alias, ``:<level>`` after
    it, which is dropped as magpie's ``advisorNamed`` drops it); ``None``
    for none asked or one not set up here."""
    name = asked(raw_tools)
    if not name:
        return None
    try:
        return cv.resolve_model_at(name)[0]
    except GatewayError:
        return None


# Claude Code's instructions for it

def _note_span(text: str) -> tuple[int, int] | None:
    i = text.find(NOTE)
    if i < 0:
        return None
    j = text.find(_REMINDER_END, i)
    return i, (j if j >= 0 else len(text))


def gone_in(text: str) -> tuple[str, bool]:
    """``text`` with the advisor's instructions, up to the end of the
    reminder they are in or of the text, said to be void as Claude Code says
    it, and whether it held them (magpie ``advisorGoneIn``)."""
    span = _note_span(text)
    if span is None:
        return text, False
    i, end = span
    note = text[i:end]
    trail = note[len(note.rstrip(" \t\r\n")):]
    return text[:i] + GONE + trail + text[end:], True


def cut(text: str) -> tuple[str, bool]:
    """``text`` without the advisor's instructions, up to the end of the
    reminder they are in or of the text, and whether it held them (magpie
    ``advisorCut``): what the advisor model is asked with."""
    span = _note_span(text)
    if span is None:
        return text, False
    i, end = span
    return text[:i].rstrip(" \t\r\n") + text[end:], True


def void(context: Context) -> None:
    """Say Claude Code's instructions for an advisor that is left out to be
    void, wherever they stand in ``context`` (magpie ``readAnthropic``,
    ``withoutAdvisor``)."""
    if context.system_prompt:
        context.system_prompt = gone_in(context.system_prompt)[0]
    for message in context.messages:
        if not isinstance(message, UserMessage):
            continue
        if isinstance(message.content, str):
            message.content = gone_in(message.content)[0]
            continue
        for block in message.content:
            if isinstance(block, TextContent):
                block.text = gone_in(block.text)[0]


# The history Claude Code sends back

def server_id(call_id: str) -> str:
    """The id an advisor call is given to the client by: Anthropic's own are
    ``srvtoolu_…`` (magpie ``adviceOutID``); :func:`call_id` turns it back."""
    base = cv.split_tool_call_id(call_id)[0] or call_id
    if base.startswith("srvtoolu_") and len(base) <= 64 and re.fullmatch(r"[A-Za-z0-9_-]+", base):
        return base
    if base and re.fullmatch(r"[A-Za-z0-9_-]+", base) and len("srvtoolu_" + base) <= 64:
        return "srvtoolu_" + base
    if not call_id:
        return cv.new_id("srvtoolu_")
    return "srvtoolu_" + hashlib.sha256(call_id.encode("utf-8")).hexdigest()[:32]


def call_id(server: str) -> str:
    """The model's id of the advisor call the client knows as ``server``
    (magpie ``adviceInID``)."""
    return server.removeprefix("srvtoolu_") or server


def call_of(block: dict[str, Any]) -> ToolCall:
    """A history's ``server_tool_use`` block of the advisor as the model's call."""
    return ToolCall(id=call_id(str(block.get("id") or "")), name=TOOL, arguments={})


def advice_of(content: Any) -> tuple[str, bool]:
    """The advice in an ``advisor_tool_result``'s content, and whether it is
    an error's (magpie ``adviceOf``)."""
    content = content if isinstance(content, dict) else {}
    kind = content.get("type")
    if kind == "advisor_result":
        return str(content.get("text") or ""), False
    if kind == "advisor_redacted_result":
        return "The advice is not readable here.", False
    return f"The advisor failed: {content.get('error_code') or 'unavailable'}", True


def result_of(block: dict[str, Any]) -> ToolResultMessage:
    """A history's ``advisor_tool_result`` block as the call's result."""
    text, failed = advice_of(block.get("content"))
    return ToolResultMessage(tool_call_id=call_id(str(block.get("tool_use_id") or "")), tool_name=TOOL,
                             content=[TextContent(text=text)], is_error=failed, timestamp=cv.now_ms())


def apart(model: Model, parts: list[Any]) -> list[Any]:
    """An assistant message of Claude Code's history, its advisor results
    (``ToolResultMessage``) among its parts, as the model's turns (magpie
    ``adviceApart``): Anthropic's server writes the advisor's result in the
    assistant's message, after its call, where every other API has a tool's
    result in a message of its own. A call with no result, or a result with
    no call, is left out."""
    called = {p.id for p in parts if isinstance(p, ToolCall) and p.name == TOOL}
    answered = {p.tool_call_id for p in parts if isinstance(p, ToolResultMessage)}
    out: list[Any] = []
    said: list[Any] = []
    results: list[ToolResultMessage] = []

    def flush() -> None:
        if said:
            out.append(cv.assistant_message(model, list(said)))
            said.clear()
        out.extend(results)
        results.clear()

    for part in parts:
        if isinstance(part, ToolCall) and part.name == TOOL and part.id not in answered:
            continue
        if isinstance(part, ToolResultMessage):
            if part.tool_call_id in called:
                results.append(part)
            continue
        if results:
            flush()
        said.append(part)
    flush()
    return out


# Rendering, as Anthropic's own advisor tells it

def renders(block: Any) -> bool:
    return isinstance(block, ServerToolUse) and block.name == TOOL


def result_block(block: ServerToolUse) -> dict[str, Any]:
    """The ``advisor_tool_result`` block of a call: the advice, or the
    ``error_code`` of a call that failed (magpie ``adviceBlock``)."""
    found = block.results[0] if block.results and isinstance(block.results[0], dict) else {}
    if block.status == "failed":
        content = {"type": "advisor_tool_result_error", "error_code": str(found.get("error_code") or "unavailable")}
    else:
        content = {"type": "advisor_result", "text": str(found.get("text") or "")}
    return {"type": "advisor_tool_result", "tool_use_id": block.id, "content": content}


def blocks(block: ServerToolUse) -> list[dict[str, Any]]:
    """A whole reply's blocks of a call: its ``server_tool_use``, then its result."""
    return [{"type": "server_tool_use", "id": block.id, "name": TOOL, "input": {}}, result_block(block)]


# Asking the advisor

def ask_for(model: Model, context: Context, said: list[Any]) -> Context:
    """The conversation the advisor model is asked (magpie ``adviceFor``):
    the model's own system prompt, messages and tools but the advisor's,
    with what it said before the call (``said``, its words only: a call in
    the same round has no result yet) and :data:`ASK` after. Reasoning is
    left out (another model's signatures are nothing to it), and so are
    Claude Code's instructions to call the advisor (:func:`cut`)."""
    def keep(content: list[Any]) -> list[Any]:
        kept = []
        for block in content:
            if isinstance(block, ThinkingContent):
                continue
            if isinstance(block, TextContent):
                text = cut(block.text)[0]
                if not text.strip():
                    continue
                block = block.model_copy(update={"text": text})
            kept.append(block)
        return kept

    messages: list[Any] = []
    for message in context.messages:
        if isinstance(message, UserMessage) and isinstance(message.content, str):
            text = cut(message.content)[0]
            if text.strip():
                messages.append(message.model_copy(update={"content": text}))
        elif isinstance(message, (UserMessage, AssistantMessage)):
            content = keep(list(message.content))
            if content:
                messages.append(message.model_copy(update={"content": content}))
        else:
            messages.append(message)
    words = keep([block for block in said if isinstance(block, TextContent)])
    if words:
        messages.append(cv.assistant_message(model, words))
    ask = TextContent(text=ASK)
    last = messages[-1] if messages else None
    if isinstance(last, UserMessage):
        content = [TextContent(text=last.content)] if isinstance(last.content, str) else list(last.content)
        messages[-1] = last.model_copy(update={"content": [*content, ask]})
    else:
        messages.append(UserMessage(content=[ask], timestamp=cv.now_ms()))
    tools = [tool for tool in context.tools or [] if tool.name != TOOL]
    system = cut(context.system_prompt)[0] if context.system_prompt else None
    return Context(system_prompt=system or None, messages=messages, tools=tools or None)


class AdviceError(Exception):
    """An advisor call that failed, with the ``error_code`` the client is told."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_OVERLOADED = re.compile(r"overloaded|\b(?:503|529)\b", re.IGNORECASE)


def _code(reason: str, text: str) -> str:
    """The ``error_code`` Anthropic's server gives a failed advisor call of
    this failure (magpie ``advise``)."""
    if reason == "rate_limit":
        return "too_many_requests"
    if reason == "context":
        return "prompt_too_long"
    if reason == "timeout":
        return "execution_time_exceeded"
    if _OVERLOADED.search(text or ""):
        return "overloaded"
    return "unavailable"


def _failed(ref: str, code: str, began: float, what: str) -> AdviceError:
    """Log what the gateway knows of a failed advisor call (magpie
    ``adviseLog``): the client is told only the code, and the call's usage
    row says it ran and what it cost; without this a timeout, a broken reply
    and a refused request looked the same."""
    took = int((time.monotonic() - began) * 1000)
    _log.warning("advisor: asking %s failed in %dms (the client is told %r): %s", ref, took, code, what)
    return AdviceError(code, f"{ref}: {what}")


async def advise(advisor: Model, model: Model, context: Context, said: list[Any], *,
                 harness: str, session_id: str | None = None) -> str:
    """Ask ``advisor`` about ``context``, the model's request, and what it
    said before calling it; raises :class:`AdviceError`. The call goes
    through ``stream_simple`` on OpenProgram's own credentials for the
    advisor's provider, recorded as the agent's advisor call."""
    from openprogram.models.providers import stream_simple
    from openprogram.models.usage import usage_scope

    ref = cv.model_ref(advisor)
    began = time.monotonic()
    options = SimpleStreamOptions(max_tokens=MAX_TOKENS, tool_choice="none", session_id=session_id)
    final: AssistantMessage | None = None
    try:
        with usage_scope(call_kind=CALL_KIND, call_label=harness):
            async for event in stream_simple(advisor, ask_for(model, context, said), options):
                kind = getattr(event, "type", None)
                if kind == "error":
                    error = getattr(event, "error", None)
                    reason = str(getattr(error, "error_reason", "") or "")
                    text = str(getattr(error, "error_message", "") or "the model returned an error")
                    if getattr(error, "stop_reason", None) == "aborted":
                        raise _failed(ref, "execution_time_exceeded", began, "the ask was cut short")
                    raise _failed(ref, _code(reason, text), began, f"{reason or 'error'}: {text}")
                if kind == "done":
                    final = event.message
    except (AdviceError, asyncio.CancelledError):
        raise
    except Exception as exc:  # noqa: BLE001 - told to the model as Anthropic's server tells it
        reason = "timeout" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else ""
        if not reason:
            try:
                from openprogram.models.providers.failures.errors import classify_error
                reason = classify_error(exc)[0].value
            except Exception:  # noqa: BLE001 - classification is best effort
                reason = ""
        raise _failed(ref, _code(reason, str(exc)), began, str(exc) or type(exc).__name__) from exc
    if final is None:
        raise _failed(ref, "unavailable", began, "it ended without a reply")
    advice = "".join(block.text for block in final.content if isinstance(block, TextContent)).strip()
    if not advice:
        # the call ran and was billed, with nothing in it for the model: how
        # it ended, what it wrote and how much tell a reply cut at max_tokens
        # (its words spent on thinking) from one that said nothing
        kinds = [getattr(block, "type", type(block).__name__) for block in final.content]
        output = cv.UsageCounts.of(final.usage).output
        raise _failed(ref, "unavailable", began,
                      f"it answered with no advice (stop_reason {final.stop_reason!r}, "
                      f"{output} output tokens of {MAX_TOKENS}, blocks {kinds})")
    return advice


# The gateway's own advisor

class AdvisedCall(web_search.SearchCall):
    """A Messages reply whose advisor calls the gateway answers, and its
    ``web_search`` calls too when ``search`` (magpie answers both in one
    loop, ``searchRounds``), read like an
    :class:`~openprogram.models.gateway.stream.UpstreamCall`."""

    def __init__(self, model: Model, context: Context, open_round: Callable[[Context], Awaitable[Any]],
                 advisor: Model, *, search: bool = False, harness: str = "anthropic",
                 session_id: str | None = None) -> None:
        self.model = model
        self.advisor = advisor
        self.harness = harness
        self.session_id = session_id
        tools = list(context.tools or [])
        self.tool = web_search._tool_name(tools) if search else ""
        if search:
            tools.append(Tool(name=self.tool, description=web_search.DESCRIPTION, parameters=web_search._SCHEMA))
        tools.append(Tool(name=TOOL, description=DESCRIPTION, parameters=dict(_SCHEMA)))
        self.context = context.model_copy(update={"messages": list(context.messages), "tools": tools})
        self._open = open_round
        self._call: Any = None
        self._asked = 0  # the advisor's calls so far

    def _ours(self, name: str) -> bool:
        return name == TOOL or bool(self.tool) and name == self.tool

    async def _advice(self, call: ToolCall, said: list[Any]) -> tuple[ToolResultMessage, ServerToolUse]:
        """Answer the model's advisor call (magpie ``adviceRound``): the
        result the model is given, and the block the client is told of it by."""
        self._asked += 1
        code = ""
        if self._asked > USES:
            code = "max_uses_exceeded"
            text = "The advisor failed: max_uses_exceeded. Go on without it."
        else:
            try:
                text = await advise(self.advisor, self.model, self.context, said,
                                    harness=self.harness, session_id=self.session_id)
            except AdviceError as error:
                code = error.code
                text = f"The advisor failed: {code}"
        result = ToolResultMessage(tool_call_id=call.id, tool_name=call.name, content=[TextContent(text=text)],
                                   is_error=bool(code), timestamp=cv.now_ms())
        block = ServerToolUse(id=server_id(call.id), name=TOOL, input={}, status="failed" if code else "completed",
                              results=[{"error_code": code} if code else {"text": text}])
        return result, block

    async def events(self) -> AsyncIterator[Any]:
        content: list[Any] = []
        usage = None
        for n in range(1, web_search.ROUNDS + 3):
            final: AssistantMessage | None = None
            theirs = False
            async for event in self._call.events():
                kind = getattr(event, "type", None)
                if kind == "toolcall_end":
                    if self._ours(event.tool_call.name):
                        continue
                    theirs = True
                if kind == "done":
                    final = event.message
                    continue
                if kind == "start" and n > 1:
                    continue
                yield event
            if final is None:
                raise GatewayError(502, "api_error", "the model ended without a reply")
            mine = [(at, block) for at, block in enumerate(final.content)
                    if isinstance(block, ToolCall) and self._ours(block.name)]
            content += [block for block in final.content if not (isinstance(block, ToolCall) and self._ours(block.name))]
            if usage is None:
                usage = final.usage.model_copy(deep=True)
            else:
                web_search._add(usage, final.usage)
            # a reply that calls the client's tools goes to the client: it
            # can't answer the advisor, and doesn't see the calls left out
            if not mine or theirs or n > web_search.ROUNDS + 1:
                stop = final.stop_reason
                if mine and not theirs:
                    stop = "stop"
                message = final.model_copy(update={"content": content, "usage": usage, "stop_reason": stop})
                yield EventDone(reason=stop if stop in ("stop", "length", "toolUse") else "stop", message=message)
                return
            searches = [call for _, call in mine if call.name != TOOL]
            found = dict(zip((call.id for call in searches),
                             await asyncio.gather(*(self._search(call, n) for call in searches))))
            answered: list[tuple[ToolResultMessage, ServerToolUse | None]] = []
            for at, call in mine:
                if call.name == TOOL:
                    # the advisor, in order, each seeing what the model said before it
                    answered.append(await self._advice(call, final.content[:at]))
                else:
                    answered.append(found[call.id])
            for _, block in answered:
                if block is not None:
                    content.append(block)
                    yield EventServerToolEnd(content_index=len(content) - 1, server_tool=block, partial=final)
            self.context.messages.extend([final, *(result for result, _ in answered)])
            self._call = await self._open(self.context)
