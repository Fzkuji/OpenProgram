"""Claude Code's Claude plan, served by running the user's own Claude Code.

After yetone/magpie ``internal/gateway/claude_subscription.go``
(``subscriptionBridge``, ``startRun``, ``claudeCLIArgs``, ``claudeRunName``,
``cleanClaudeEnvTTL``, ``claudeRunEnv``, ``claudeWorkDir``, ``clientWorkDir``,
``renderClaudePrompt``, ``renderClaudeTurn``, ``renderCachedParts``,
``historyEnd``, ``nextTurn``, ``turnKey``, ``bridgeToolName``, ``bridgeTools``,
``toolChoiceAsk``, ``mcpCall``, ``readOutput``, ``keepIdle``, ``claudeTUI``,
``claudePrint``, ``leanSystem``, ``setTUIEffort``, ``savedSession``, ``shelve``,
``unshelve``, ``branch``, ``branchAt``, ``cutReply``, ``cutAfterReply``,
``cutSessionWhere``, ``removeSession``, ``letGo``, ``rewind``,
``unstreamedQuiet``, ``currentTurnOpen``, ``imageNotesNote``),
``claude_persist.go``, ``internal/claudetui`` (the interactive mode's helper,
``claude_plan_tui.py``),
``claude_text_calls.go`` (``pastCallsNote``), ``claude_warmup.go``
(``claudeRunSettings``, ``claudeModelEnv``), ``claude_signin.go``
(``claudeSignIn``, ``keepsSignIn``, ``refusedMessage``),
``internal/tuitools/mcp.go`` (the MCP helper, ``claude_plan_mcp.py``) and
``internal/agent/claude.go`` (the sign-in field) (MIT License, Copyright (c)
yetone).

Claude Code's Sign-in field at Beside Claude plan (``agents/claude_code.py``,
``login`` ``claudeai``) leaves its ``ANTHROPIC_AUTH_TOKEN`` empty, so Claude Code
stays signed in to its plan and sends that sign-in as its bearer, at an
address carrying the row's path key, which lets it in whatever bearer it
sends. The sign-in is never read, kept or sent anywhere: a request for one of
Anthropic's own Claude models (a bare ``claude-…`` id the gateway doesn't
serve, :func:`anthropic_own`) is answered by running the user's own ``claude``
(``claude -p`` in stream-JSON mode), which asks Anthropic on the sign-in it
keeps itself (:class:`Run`). Driving the genuine Claude Code, not replaying
its token over HTTP, keeps the request Claude Code's own, as Anthropic's plan
checks want (magpie's reason). Every other model runs on OpenProgram's
providers as before.

A run is Claude Code's interactive mode, as a person runs it, where a
pseudo-terminal is had (``claude_plan_tui.py`` drives it and speaks ``-p``'s
stream-JSON, :func:`print_why`): the plan counts a ``-p`` request at about
twice an interactive one. A message the interactive mode can't take (an
image not taken from its path) is asked again as ``claude -p``; the Claude
Code row's "Runs" choice makes every run ``-p``.

A run has none of its own tools (WebSearch only when the
caller offered a web search), the user's settings unread (``--setting-sources
""``: the user's settings.json points Claude Code at the gateway), and an
environment without the gateway's address or any key, so it reaches
Anthropic as the user's plain ``claude`` does. The caller's tools are an MCP
server (``claude_plan_mcp.py``) whose ``tools/call`` blocks until the caller's
next request brings the result (:func:`mcp_call`), so one Claude Code turn spans
the caller's tool round trips. A turn that ends leaves its Claude Code running
for the conversation's next turn (:data:`IDLE_LONGEST`, at most
:data:`IDLE_MOST` waiting), told only what the user said since; any other
request starts a run told the whole conversation in one message, earlier turns
marked as answered. Each run keeps its session on disk: a run let go past
:data:`IDLE_MOST`, or while memory is short (:func:`end_idle`), leaves it on a
shelf, and the conversation's next turn resumes it (``--resume``) told only
what came since; a request going on from an earlier reply (a fork, an edit, a
retry, tool results whose run is gone) resumes a copy of that run's session
cut after the reply (:func:`cut_session`). A caller that goes away mid-reply
has the turn taken back (``rewind_conversation``), its run waiting again where
it was (:meth:`Run.let_go`). The sessions are the runs' own and are removed once
nothing goes on from them.

The run is served as an OpenProgram API (:data:`API`), so the gateway's
Messages writer, usage ledger and errors apply as to any provider. A refusal
Claude Code would read as its sign-in refused is told as what it is (magpie
``keepsSignIn``): on a request carrying the sign-in, a 401, or a 403 saying the
OAuth token was revoked, is a 502, and ``x-api-key`` in any error is said as
"API key" (:func:`told`, :func:`kept_stream`).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import glob
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Mapping, Optional

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.files.text_encoding import read_text

_log = logging.getLogger(__name__)

#: The OpenProgram API (and provider) a plan run is served as.
API = "claude-plan"
#: The Sign-in field's value that keeps the Claude plan sign-in (magpie ``claudeai``).
LOGIN = "claudeai"
#: The agent id (and id prefix of its other config folders' rows) whose path key a plan request comes by.
AGENT = "claude_code"
#: Where a run's MCP helper hands a tool call back, under the row's path key, then the run's token.
MCP_PATH = "/claude-plan/mcp/"
#: The MCP server's name in the run: its tools are ``mcp__openprogram__<name>``.
SERVER = "openprogram"
_PREFIX = f"mcp__{SERVER}__"

#: How long a run waits for its conversation's next turn (magpie ``idleLongest``).
IDLE_LONGEST = 3600.0
#: How many runs wait at once (magpie ``idleMost``).
IDLE_MOST = 6
#: How many messages of the history go in one block (magpie ``historyChunk``).
HISTORY_CHUNK = 16

#: Claude models Claude Code knows to 1M itself (magpie ``claudeKnownLong``).
KNOWN_LONG = ("claude-fable-5", "claude-fable-5-1", "claude-mythos-5", "claude-mythos-5-1", "claude-opus-5",
              "claude-opus-5-5", "claude-sonnet-5", "claude-sonnet-5-5", "claude-haiku-5-5")
_GEN = re.compile(r"^claude-(?:opus|sonnet|haiku|fable|mythos)-([0-9]+)(?:-[0-9]+)?$")
#: An id of Anthropic's own Claude model as Claude Code asks for it: bare, no provider.
_OWN = re.compile(r"^claude-[a-z0-9][a-z0-9.\-]*(\[1m\])?$")
_X_API_KEY = re.compile(r"(?i)x-api-key")
_BILLING = re.compile(r"^x-anthropic-billing-header:(\s*[A-Za-z_]+=[^;\s]*;)*\s*")
_TOOL_OK = re.compile(r"^[A-Za-z0-9_-]{1,51}$")
_TOOL_BAD = re.compile(r"[^A-Za-z0-9_-]")
_TOOL_HASHED = re.compile(r"_[0-9a-f]{12}$")
_SAID_WORK_DIR = re.compile(r"(?m)^\s*(?:-\s*)?(?:Primary working directory|Working directory|Current working directory|CWD):"
                            r" *([^\r\n]+)$|<cwd>\s*([^<\r\n]+?)\s*</cwd>")
_WAS_DIR = re.compile(r"\s*\(was [^)]*\)\s*$")

#: Claude Code's model routing variables, never Anthropic's (magpie ``claudeModelEnv``).
MODEL_ENV = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL",
             "CLAUDE_CODE_AUTO_MODE_MODEL",
             *(f"ANTHROPIC_DEFAULT_{tier}_MODEL{part}" for tier in ("OPUS", "SONNET", "HAIKU", "FABLE")
               for part in ("", "_NAME", "_DESCRIPTION", "_SUPPORTED_CAPABILITIES")))
#: What a run's environment never carries (magpie ``cleanClaudeEnvTTL``): the
#: gateway's address and every key, so it asks Anthropic on its own sign-in.
BLOCKED_ENV = frozenset({
    "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_PROMPT_CACHE_TTL", "FORCE_PROMPT_CACHING_5M",
    "CLAUDE_CODE_EXTRA_BODY", "ANTHROPIC_BETAS", "ANTHROPIC_CUSTOM_HEADERS", *MODEL_ENV,
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
})
#: Keep Claude Code's feature flags unread (magpie ``claudeQuietVars``): kept as the user set them.
QUIET_ENV = ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DO_NOT_TRACK")
#: Keep a turn waiting on the caller's tools however long they take (magpie ``claudeToolWaitVars``).
TOOL_WAIT_ENV = (("CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS", "0"), ("CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT", "0"))
#: The run's own settings, with the model routing variables empty (magpie ``claudeRunSettings``).
RUN_SETTINGS = json.dumps({"disableDeepLinkRegistration": "disable", "showThinkingSummaries": True,
                           "env": {name: "" for name in MODEL_ENV}}, separators=(",", ":"))

HISTORY_OPEN = ("<conversation_history>\nThe conversation so far, each turn of it answered already. "
                "Images and files in it were sent with those earlier messages: none of them is new, and none "
                "needs answering again.\n\n")
HISTORY_CLOSE = "</conversation_history>\n\n<current_turn>\nThe turn to answer now:\n\n"
IMAGE_NOTES = ("(The images above, those in tool results too, are attached to this message as image content you "
               "can see. Any \"[Image: …]\" notes after it are Claude Code's record of where it keeps them, on its "
               "own computer: a path in one is not something to open, and the image itself is in the message.)")
PAST_CALLS = ("(The \"[tool call …]\" and \"[tool result …]\" lines above record calls made earlier. "
              "Writing such a line calls nothing: call a tool only with the tool itself.)")
ENV_ELSEWHERE = ("\n\nThe environment these instructions describe (working directory, platform, OS, shell, git "
                 "status) is the one every tool runs in. Where an environment given before them differs, go by "
                 "these instructions; nothing has changed and there is no need to check.")
#: The answer a call gets when the caller chose no tool for the turn (magpie ``mcpCall``).
NO_TOOL = "No tool can be used for this reply. Answer without tools."


# Which requests are the plan's

def _bearer(headers: Mapping[str, str]) -> str:
    value = str(headers.get("authorization") or "").strip()
    return value[7:].strip() if len(value) > 7 and value[:7].lower() == "bearer " else ""


def is_sign_in(headers: Mapping[str, str]) -> bool:
    """A request whose key is a Claude sign-in: an Anthropic OAuth access
    token (magpie ``claudeSignIn``). It is looked at, never kept or sent."""
    return _bearer(headers).startswith("sk-ant-oat")


def caller(scope: Any) -> str:
    """The Claude Code row whose own path key the request came by (its config
    folders' rows and WSL distros' carry its key), ``""`` for any other."""
    from ..attribution import PATH_KEY_STATE
    state = getattr(scope, "scope", scope).get("state") or {}
    keyed = str(state.get(PATH_KEY_STATE) or "")
    return keyed if keyed == AGENT or keyed.startswith(AGENT + "#") else ""


def served_here(model: Any) -> bool:
    """``model`` is one the gateway serves on OpenProgram's providers."""
    from ..conversion import GatewayError, resolve_model_at
    try:
        resolve_model_at(model)
    except GatewayError:
        return False
    return True


def anthropic_own(model: Any) -> bool:
    """``model`` names one of Anthropic's own Claude models as Claude Code asks
    for it (a bare ``claude-…`` id) and isn't one the gateway serves."""
    return isinstance(model, str) and bool(_OWN.match(model.strip().lower())) and not served_here(model.strip())


def keeps(values: Optional[Mapping[str, Any]]) -> bool:
    """A Claude Code row's picks keep its Claude plan sign-in."""
    return bool(values) and values.get("login") == LOGIN


def model_for(scope: Any, headers: Mapping[str, str], body: Any):
    """The plan's Model for this Messages request, ``None`` when it isn't the
    plan's: from a Claude Code row's path key, carrying its sign-in, for one of
    Anthropic's own models."""
    agent = caller(scope)
    if not agent or not is_sign_in(headers) or not isinstance(body, dict) or not anthropic_own(body.get("model")):
        return None
    thinking = body.get("thinking") if isinstance(body.get("thinking"), dict) else {}
    return plan_model(str(body["model"]).strip(), agent, thinking_off=thinking.get("type") == "disabled")


def plan_model(model_id: str, agent: str = AGENT, thinking_off: bool = False):
    """The plan's Model for ``model_id``, its run in ``agent``'s config folder."""
    from openprogram.models.providers.types import Model
    ensure_registered()
    bare = model_id.removesuffix("[1m]")
    found = _GEN.match(bare.lower())
    long = bare.lower() in KNOWN_LONG or bool(found and int(found.group(1)) >= 5) or model_id.endswith("[1m]")
    return Model(id=bare, name=bare, api=API, provider=API, base_url="", reasoning=True,
                 thinking_levels=["low", "medium", "high", "xhigh", "max"], default_thinking_level="medium",
                 input=["text", "image"], context_window=1_000_000 if long else 200_000, max_tokens=64000,
                 compat={"claude_plan_agent": agent, "claude_plan_thinking_off": thinking_off})


def run_name(model: str) -> str:
    """The name a run asks Claude Code for ``model`` by (magpie ``claudeRunName``):
    a Claude model of the 5 generation or later Claude Code doesn't know goes
    marked ``[1m]``, or it holds it to 200K; one it knows keeps its id, as
    does every 4 generation one, whose 1M a plan without usage credits refuses."""
    model_id = model.lower()
    found = _GEN.match(model_id)
    if found is None or model_id in KNOWN_LONG or int(found.group(1)) < 5:
        return model
    return model + "[1m]"


# Errors told to a Claude Code carrying its sign-in (magpie keepsSignIn)

def refused_message(message: str, status: int) -> str:
    """A provider's refusal of OpenProgram's credential, as a Claude Code signed
    in to its plan is told it (magpie ``refusedMessage``): ``message`` is the
    gateway's, "<provider>: <reason>"."""
    name, reason = "", (message or "").strip()
    head, sep, tail = reason.partition(": ")
    if sep and 0 < len(head) <= 64 and not any(c in head for c in "\n{"):
        name, reason = head, tail.strip()
    said = f"{name or 'The provider'} refused OpenProgram's credential (HTTP {status})"
    return said + (": " + _X_API_KEY.sub("API key", reason) if reason else "")


def told(error: Any) -> Any:
    """``error`` (a ``GatewayError``) as a Claude Code carrying its sign-in is
    told it: a 401, or a 403 saying the OAuth token was revoked, as the 502 it
    is; any other at its status, ``x-api-key`` said as "API key"."""
    from ..conversion import GatewayError
    status, message = error.status, error.message or ""
    if status == 401 or status == 403 and "OAuth token has been revoked" in message:
        return GatewayError(502, "api_error", refused_message(message, status))
    if _X_API_KEY.search(message):
        return GatewayError(status, error.kind, _X_API_KEY.sub("API key", message),
                            code=getattr(error, "code", None), param=getattr(error, "param", None))
    return error


async def kept_stream(chunks: AsyncIterator[Any]) -> AsyncIterator[Any]:
    """A Messages stream as a Claude Code carrying its sign-in is told it: an
    error event after the 200 went says ``x-api-key`` as "API key"."""
    async for chunk in chunks:
        raw = chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8")
        if raw.startswith(b"event: error\n") and b"x-api-key" in raw.lower():
            text = _X_API_KEY.sub("API key", raw.decode("utf-8", "replace"))
            chunk = text.encode("utf-8") if isinstance(chunk, (bytes, bytearray)) else text
        yield chunk


# The conversation as a run is told it (magpie renderClaudePrompt, renderClaudeTurn)

@dataclass
class Msg:
    """A message as a run reads it: ``user`` (the caller's words, images and
    tool results) or ``assistant`` (words and tool calls; thinking is never told)."""

    role: str
    parts: list[dict[str, Any]] = field(default_factory=list)


def _content_parts(content: Any) -> list[dict[str, Any]]:
    from openprogram.models.providers.types import ImageContent, TextContent
    if isinstance(content, str):
        return [{"kind": "text", "text": content}] if content else []
    out = []
    for block in content or []:
        if isinstance(block, TextContent):
            out.append({"kind": "text", "text": block.text})
        elif isinstance(block, ImageContent):
            out.append({"kind": "image", "mime": block.mime_type, "data": block.data})
    return out


def normalize(messages: list[Any]) -> list[Msg]:
    """OpenProgram's messages as the caller's turns: tool results join the
    user message they arrived in."""
    from openprogram.models.providers.types import (AssistantMessage, ImageContent, TextContent, ToolCall,
                                                    ToolResultMessage)
    out: list[Msg] = []

    def user() -> Msg:
        if not out or out[-1].role != "user":
            out.append(Msg("user"))
        return out[-1]

    for message in messages:
        if isinstance(message, AssistantMessage):
            parts = []
            for block in message.content:
                if isinstance(block, TextContent) and block.text:
                    parts.append({"kind": "text", "text": block.text})
                elif isinstance(block, ToolCall):
                    parts.append({"kind": "call", "id": block.id, "name": block.name, "args": block.arguments or {}})
            out.append(Msg("assistant", parts))
        elif isinstance(message, ToolResultMessage):
            text = "".join(b.text for b in message.content if isinstance(b, TextContent))
            images = [{"kind": "image", "mime": b.mime_type, "data": b.data}
                      for b in message.content if isinstance(b, ImageContent)]
            user().parts.append({"kind": "result", "id": message.tool_call_id, "text": text,
                                 "error": bool(message.is_error), "images": images})
        else:
            user().parts.extend(_content_parts(getattr(message, "content", "")))
    return out


def calls_tool(message: Msg) -> bool:
    return message.role == "assistant" and any(p["kind"] == "call" for p in message.parts)


def history_end(msgs: list[Msg]) -> int:
    """Where the turn to answer begins: the message after the last reply that
    calls no tool; 0 when there is none, or nothing after it (magpie ``historyEnd``)."""
    for j in range(len(msgs) - 1, -1, -1):
        if msgs[j].role == "assistant" and not calls_tool(msgs[j]):
            return 0 if j == len(msgs) - 1 else j + 1
    return 0


def count_images(msgs: list[Msg]) -> int:
    return sum(1 for m in msgs for p in m.parts if p["kind"] == "image") + \
        sum(len(p.get("images") or []) for m in msgs for p in m.parts if p["kind"] == "result")


def conversation_key(msgs: list[Msg]) -> str:
    """What a conversation has been so far, for the run that had it (magpie
    ``turnKey``, ``messageWords``): each message's role, words, calls and results."""
    digest = hashlib.sha256()
    for message in msgs:
        digest.update(message.role.encode() + b"\x00")
        for part in message.parts:
            if part["kind"] == "text":
                words = "t:" + part["text"]
            elif part["kind"] == "call":
                # unreadable arguments come back with the reading error or without it, by the caller's protocol
                args = part["args"].get("_raw", part["args"])
                words = f"c:{part['id']}:{part['name']}:" + json.dumps(args, sort_keys=True, ensure_ascii=False)
            elif part["kind"] == "result":
                words = f"r:{part['id']}:{int(part['error'])}:" + part["text"]
            else:
                words = "i:" + hashlib.sha256(str(part.get("data") or "").encode()).hexdigest()
            digest.update(words.encode("utf-8") + b"\x01")
        digest.update(b"\x02")
    return digest.hexdigest()


def tool_name(name: str) -> str:
    """The name the MCP helper offers a caller's tool under (magpie
    ``bridgeToolName``): Claude Code takes ``[A-Za-z0-9_-]`` only, within 64
    with its prefix; a name it would change is told apart by a hash of it."""
    if _TOOL_OK.match(name) and not _TOOL_HASHED.search(name):
        return name
    short = _TOOL_BAD.sub("_", name)[:38]
    return short + "_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]


def bridge_name(name: str) -> str:
    """The name the run's Claude Code calls a caller's tool by (magpie ``bridgeName``)."""
    return _PREFIX + tool_name(name)


def without_billing(system: str) -> str:
    """The caller's instructions without Claude Code's billing line (magpie
    ``withoutBillingHeader``): the run's Claude Code sends its own."""
    return _BILLING.sub("", system or "")


def tool_choice_ask(choice: Any) -> str:
    """The caller's tool choice in words, which Claude Code takes no flag for (magpie ``toolChoiceAsk``)."""
    if choice == "required":
        return "\nYou must call at least one available tool before answering."
    if isinstance(choice, dict) and choice.get("name"):
        return f"\nYou must call the {bridge_name(str(choice['name']))} tool."
    return ""


def _run_mark(ttl: str) -> dict[str, str]:
    return {"type": "ephemeral", "ttl": "5m"} if ttl == "5m" else {"type": "ephemeral", "ttl": "1h"}


def _current_turn_open(msgs: list[Msg], split: int) -> str:
    earlier, now = count_images(msgs[:split]), count_images(msgs[split:])
    if earlier == 0:
        return HISTORY_CLOSE
    if now == 0:
        return ("</conversation_history>\n\n<current_turn>\nThe turn to answer now. Any \"[Image: …]\" notes after "
                "it are about the images in the conversation history above, not images sent with this turn.\n\n")
    return ("</conversation_history>\n\n<current_turn>\nThe turn to answer now. Any \"[Image: …]\" notes after it "
            "are about the images above in their order: the conversation history's first, then this turn's.\n\n")


class _Blocks:
    """A message's content blocks as they are written: text runs between images."""

    def __init__(self) -> None:
        self.blocks: list[dict[str, Any]] = []
        self.text: list[str] = []

    def write(self, value: str) -> None:
        self.text.append(value)

    def flush(self) -> None:
        if self.text:
            self.blocks.append({"type": "text", "text": "".join(self.text)})
            self.text = []

    def image(self, part: dict[str, Any]) -> None:
        self.flush()
        if part.get("data"):
            self.blocks.append({"type": "image", "source": {"type": "base64", "media_type": part.get("mime") or "image/png",
                                                            "data": part["data"]}})

    def close(self) -> list[dict[str, Any]]:
        self.flush()
        return self.blocks or [{"type": "text", "text": "[continue]"}]


def _render_parts(out: _Blocks, parts: list[dict[str, Any]], offered: set[str]) -> None:
    """The parts as text, a call of an offered tool under the name the run can
    call it by (magpie ``renderCachedParts``). The user's words after a tool
    result are closed off from it, so the model never reads them as its output."""
    open_result = ""
    for part in parts:
        kind = part["kind"]
        if open_result and kind == "text":
            out.write(f"\n[end of tool result id={open_result}]\n\n[user message]\n")
            open_result = ""
        if kind == "text":
            out.write(part["text"])
        elif kind == "call":
            name = bridge_name(part["name"]) if part["name"] in offered else part["name"]
            out.write(f"\n[tool call {name} id={part['id']} args="
                      f"{json.dumps(part['args'], ensure_ascii=False, separators=(',', ':'))}]")
        elif kind == "result":
            out.write(f"\n[tool result id={part['id']}{' error' if part['error'] else ''}]\n{part['text']}")
            open_result = part["id"]
            for image in part.get("images") or []:
                out.image(image)
        elif kind == "image":
            out.image(part)


def render_prompt(system: str, msgs: list[Msg], tools: list[Any], choice: Any = None, note: str = "",
                  ttl: str = "1h") -> list[dict[str, Any]]:
    """The whole conversation as a new run's first message (magpie
    ``renderClaudePrompt``): the caller's instructions in a block of their own,
    the turns already answered, then the turn to answer, marked as such."""
    out = _Blocks()
    instructions = without_billing(system) + note + tool_choice_ask(choice)
    marked = -1
    if instructions:
        out.write("<external_system_instructions>\n" + instructions + "\n</external_system_instructions>\n\n")
        out.flush()
        out.blocks[-1]["cache_control"] = _run_mark(ttl)
        marked = len(out.blocks) - 1
    offered = {t.name for t in tools or []}
    split = history_end(msgs)
    chunked = split if split else len(msgs) - 1
    chunk = -1
    for i, message in enumerate(msgs):
        if split > 0 and i == 0:
            out.write(HISTORY_OPEN)
        if split > 0 and i == split:
            out.write(_current_turn_open(msgs, split))
        out.write(("Assistant" if message.role == "assistant" else "Human") + ": ")
        _render_parts(out, message.parts, offered)
        out.write("\n\n")
        if i + 1 <= chunked and (i + 1) % HISTORY_CHUNK == 0:
            out.flush()
            chunk = len(out.blocks) - 1
    if count_images(msgs[split:]) > 0 and (split == 0 or count_images(msgs[:split]) == 0):
        out.write(IMAGE_NOTES + "\n\n")
    if any(calls_tool(m) for m in msgs):
        out.write(PAST_CALLS + "\n\n")
    if split > 0:
        out.write("</current_turn>")
    if chunk >= 0:
        # the one mark moves to the history's last whole chunk, which a later
        # run told the same conversation reads from the cache
        if marked >= 0:
            out.blocks[marked].pop("cache_control", None)
        out.blocks[chunk]["cache_control"] = _run_mark(ttl)
    return out.close()


def render_turn(msgs: list[Msg], tools: list[Any]) -> list[dict[str, Any]]:
    """The messages since a reply in a conversation Claude Code already has, as
    it would be told them itself (magpie ``renderClaudeTurn``)."""
    out = _Blocks()
    labeled = any(m.role == "assistant" for m in msgs)
    offered = {t.name for t in tools or []}
    for i, message in enumerate(msgs):
        if i:
            out.write("\n\n")
        if labeled:
            out.write(("Assistant" if message.role == "assistant" else "Human") + ": ")
        _render_parts(out, message.parts, offered)
    if count_images(msgs):
        out.write("\n\n" + IMAGE_NOTES)
    if any(calls_tool(m) for m in msgs):
        out.write("\n\n" + PAST_CALLS)
    return out.close()


# Running Claude Code (magpie startRun, claudeCLIArgs, cleanClaudeEnv)

def binary() -> Optional[str]:
    """The user's own Claude Code, as the runtime's harness finds it (``claude_code_port``)."""
    from .. import claude_code_port
    return claude_code_port.binary()


def cli_args(model: str, mcp_config: str, effort: str = "", web: bool = False, think_off: bool = False) -> list[str]:
    """Claude Code run with none of its own tools but, when the caller offered
    a web search, its WebSearch, which searches as the plan does (magpie
    ``claudeCLIArgs``)."""
    args = ["-p", "--output-format", "stream-json", "--input-format", "stream-json",
            "--include-partial-messages", "--verbose", "--model", model,
            "--tools", "WebSearch" if web else "", "--strict-mcp-config", "--mcp-config", mcp_config,
            "--setting-sources", "", "--settings", RUN_SETTINGS, "--dangerously-skip-permissions",
            "--no-session-persistence"]
    if effort:
        args += ["--effort", effort, "--thinking-display", "summarized"]
    if think_off:
        args += ["--thinking", "disabled"]
    return args


def _config_dir(agent: str) -> Optional[Path]:
    """The Claude Code folder whose sign-in a row's run uses: its own folder
    for another config folder's row, else Claude Code's default."""
    if agent.startswith(AGENT + "#"):
        from ..agents import find
        found = find(agent)
        if found is not None and found.dir is not None:
            try:
                return Path(found.dir())
            except Exception:  # noqa: BLE001 - its folder not known: the default's
                return None
    return None


def _picked_ttl(env: Mapping[str, str], folder: Optional[Path]) -> str:
    """How long the run's prompt cache is kept: the user's pick for Claude Code,
    an hour with none (magpie ``claudeRunTTL``)."""
    settings: dict[str, Any] = {}
    try:
        settings = json.loads(read_text((folder or _default_dir()) / "settings.json"))
    except (OSError, ValueError):
        settings = {}
    own_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}

    def value(name: str) -> str:
        return str(env.get(name) or own_env.get(name) or "")
    if value("FORCE_PROMPT_CACHING_5M") not in ("", "0", "false"):
        return "5m"
    picked = value("CLAUDE_CODE_PROMPT_CACHE_TTL") or str(settings.get("promptCacheTtl") or "")
    return "5m" if picked == "5m" else "1h"


def _default_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")).expanduser()


def run_env(env: Mapping[str, str], ttl: str, folder: Optional[Path] = None) -> dict[str, str]:
    """The environment a run starts in (magpie ``cleanClaudeEnvTTL``,
    ``claudeRunEnv``): no gateway, no key, no routing names; no claude.ai MCP
    servers, auto compaction or auto memory; the quiet variables as the user
    set them; the caller's tools waited on however long they take."""
    out = {k: v for k, v in env.items() if k not in BLOCKED_ENV and k not in QUIET_ENV}
    out.update({"ENABLE_CLAUDEAI_MCP_SERVERS": "0", "DISABLE_AUTO_COMPACT": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1", "CLAUDE_CODE_PROMPT_CACHE_TTL": ttl})
    try:
        own = json.loads(read_text((folder or _default_dir()) / "settings.json")).get("env") or {}
    except (OSError, ValueError, AttributeError):
        own = {}
    for name in QUIET_ENV:
        value = str((own.get(name) if isinstance(own, dict) else "") or env.get(name) or "")
        if value:
            out[name] = value
    for name, value in TOOL_WAIT_ENV:
        out.setdefault(name, env.get(name) or value)
    out.update({"DISABLE_AUTOUPDATER": "1", "DISABLE_ERROR_REPORTING": "1"})
    if folder is not None:
        out["CLAUDE_CONFIG_DIR"] = str(folder)
    return out


def work_dir() -> Path:
    """The folder a run works in when the caller names none here (magpie
    ``claudeWorkDir``): one in the temp folder, outside any git repository,
    the user's own, so every run's prompt is the same past Claude Code's part."""
    name = "openprogram-claude-work"
    if hasattr(os, "getuid"):
        name += f"-{os.getuid()}"
    folder = Path(tempfile.gettempdir()) / name
    folder.mkdir(mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
    return folder


def client_work_dir(system: str) -> tuple[str, str]:
    """The working directory the caller's instructions name (magpie
    ``clientNamedWorkPlace``), and it again when it is a folder here (magpie
    ``clientWorkDir``), the run then working in it; ``""`` for none."""
    named = ""
    for found in _SAID_WORK_DIR.finditer(system or ""):
        for group in found.groups():
            value = _WAS_DIR.sub("", (group or "").strip().strip("`'\""))
            if value:
                named = value
                break
        if named:
            break
    if named and os.path.isabs(named) and os.path.isdir(named):
        return named, os.path.normpath(named)
    return named, ""


class _Process:
    """``claude -p`` in stream-JSON mode (or the interactive mode's helper,
    which speaks the same) with exactly the environment given
    (the harness's ``ClaudeProcess`` merges this process's own, which names the gateway)."""

    def __init__(self, argv: list[str], cwd: str, env: dict[str, str]) -> None:
        from .. import claude_code_port
        self.inner = claude_code_port.process(argv, cwd=cwd, env=env)
        self.env = env

    def start(self) -> None:
        from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
        from .. import claude_code_port
        inner = self.inner
        inner._process = subprocess.Popen(
            claude_code_port.start_argv(inner.argv, self.env), cwd=inner.cwd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self.env, text=True, encoding="utf-8", errors="replace", bufsize=1, **process_tree_popen_kwargs())
        inner._stderr_reader = threading.Thread(target=inner._read_stderr, name="claude-plan-stderr", daemon=True)
        inner._stderr_reader.start()
        threading.Thread(target=inner._read, name="claude-plan-reader", daemon=True).start()


# Which mode a run is (magpie claudeTUI, claudePrint, claudeMachineWhy)

#: False where the interactive mode's helper can't run here (the tests' fake
#: Claude Codes are -p ones; magpie ``claudeTUIRuns``).
TUI_RUNS = True
#: The Claude Code row's choice that makes every run ``claude -p`` (magpie ``ClaudePrintMode``).
RUNS_PRINT = "print"
#: How long turns with images run as -p after the interactive mode here didn't
#: take an image pasted into it (magpie ``unpastedFor``).
UNPASTED_FOR = 600.0
#: How long a caller's folder Claude Code asked to trust is passed over (magpie ``untrustedFor``).
UNTRUSTED_FOR = 600.0
TUI_HELPER = str(Path(__file__).with_name("tui.py"))
#: How long runs are -p on Windows after the interactive mode didn't come up there,
#: or didn't take a run's first message.
NOT_UP_FOR = 600.0
_not_up: dict[str, tuple[float, str]] = {}      # a row → when that was, and why
_unpasted_at = 0.0
_untrusted: dict[str, float] = {}


def _kept(agent: str) -> dict[str, str]:
    """The Claude Code row's own choices (``Field.kept``), its config folder's row first."""
    from ..kept_picks import kept
    picks = dict(kept(AGENT))
    if agent != AGENT:
        picks.update(kept(agent))
    return picks


def print_why(agent: str, msgs: list[Msg]) -> str:
    """Why a run is ``claude -p``, ``""`` when it is Claude Code's interactive
    mode, as a person runs it: the plan counts a -p request (its entrypoint
    ``sdk-cli``) at about twice the interactive mode's, and a -p run starts
    without the interactive mode's cache (magpie ``claudePrint``)."""
    if not TUI_RUNS:
        return "no helper"
    from . import pseudo_terminal
    if not pseudo_terminal():
        return "no pseudo-terminal here"
    if _kept(agent).get("runs") == RUNS_PRINT:
        return "the interactive mode is turned off"
    at, not_up = _not_up.get(agent, (0.0, ""))
    if time.time() - at < NOT_UP_FOR:
        return f"Claude Code's interactive mode didn't come up here: {not_up}"
    if count_images(msgs) and time.time() - _unpasted_at < UNPASTED_FOR:
        return "Claude Code's interactive mode here didn't take an image pasted into it"
    return ""


def _not_up_now(agent: str, why: str) -> None:
    """Windows: the interactive mode failed for ``agent``'s row, whose runs are
    ``claude -p`` for a while. A computer's policy, its console or its Claude
    Code can be the cause, and the plan stays usable."""
    _not_up[agent] = (time.time(), why)
    _log.warning("Claude plan: Claude Code's interactive mode didn't come up, so runs are claude -p for the next "
                 "%d minutes, which the plan counts at about twice as much: %s", NOT_UP_FOR // 60, why)


def lean_system(system: str, note: str, choice: Any) -> str:
    """The caller's instructions as an interactive run is given them, after
    Claude Code's own system prompt, in the block it marks for the cache
    itself (magpie ``leanSystem``, ``appendsPrompt``)."""
    return (without_billing(system) + note + tool_choice_ask(choice)).strip()


# Sessions kept on disk (magpie savedSession, cutSession)

#: How many saved sessions the shelf keeps (magpie ``shelfMost``).
SHELF_MOST = 64
#: How many replies a branch can be cut after.
LINES_MOST = 256
#: How long a branch waits for the line it cuts after (magpie ``cutWait``).
CUT_WAIT = 2.0
#: How long Claude Code may take to answer a rewind (magpie ``rewindLongest``).
REWIND_LONGEST = 10.0


def _projects(cfg: Optional[Path]) -> Path:
    return (cfg or _default_dir()) / "projects"


def session_file(cfg: Optional[Path], sid: str) -> Optional[Path]:
    """Where Claude Code keeps session ``sid``: ``<config>/projects/<folder>/<sid>.jsonl``."""
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        return None
    found = glob.glob(os.path.join(glob.escape(str(_projects(cfg))), "*", sid + ".jsonl"))
    return Path(found[0]) if found else None


def _cut_after_reply(data: bytes, message_id: str) -> int:
    """Where the last whole assistant line of message ``message_id`` ends, -1 for none."""
    mark = f'"id":"{message_id}"'.encode()
    end, at = -1, 0
    while at < len(data):
        nl = data.find(b"\n", at)
        if nl < 0:
            break
        line, start = data[at:nl], at
        at = nl + 1
        if mark not in line.replace(b'": "', b'":"'):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        if row.get("type") == "assistant" and not row.get("isSidechain") and message.get("id") == message_id:
            end = at
        del start
    return end


def cut_session(cfg: Optional[Path], sid: str, message_id: str) -> str:
    """A copy of session ``sid`` as far as the last line of reply ``message_id``,
    under a new id beside it: Claude Code resumes the copy as the conversation
    stood after that reply, and reads it from Anthropic's cache as the run
    asked it (magpie ``cutReply``, ``cutSessionWhere``). Each line is the
    session's as written, its sessionId the copy's."""
    from ..conversion import GatewayError
    deadline = time.monotonic() + CUT_WAIT
    while True:
        last = time.monotonic() > deadline
        path = session_file(cfg, sid)
        if path is not None:
            try:
                data = path.read_bytes()
            except OSError:
                data = b""
            end = _cut_after_reply(data, message_id)
            if end > 0:
                new = str(uuid.uuid4())
                lines = data[:end].replace(f'"sessionId":"{sid}"'.encode(), f'"sessionId":"{new}"'.encode())
                copy = path.with_name(new + ".jsonl")
                copy.write_bytes(lines)
                _private(copy)
                with _lock:
                    _ours.add(new)
                return new
        if last:
            raise GatewayError(502, "api_error", f"reply {message_id} isn't in session {sid}")
        time.sleep(0.02)


@dataclass
class Saved:
    """A run's session kept for its conversation's next turn (magpie
    ``savedSession``): that turn starts Claude Code on it (``--resume``),
    told only the messages since, so Anthropic is asked a prefix it has
    cached, where a run started anew writes the whole conversation again."""

    sid: str
    cfg: Optional[Path]
    agent: str
    model: str
    tools: set[str]
    tui: bool
    append: str = ""
    message_id: str = ""      # for a branch: the reply it is cut after
    at: float = field(default_factory=time.time)
    key: str = ""
    timer: Optional[threading.Timer] = None


_ours: set[str] = set()                  # sessions the runs made, removed once nothing goes on from them
_shelf: dict[str, Saved] = {}            # the conversation so far → its saved session
_lines: dict[str, Saved] = {}            # the conversation through a reply → where to cut a branch


def _referenced(sid: str) -> bool:
    return any(r.sid == sid and not r.ended for r in _runs.values()) or \
        any(s.sid == sid for s in _shelf.values()) or any(s.sid == sid for s in _lines.values())


def _release(sid: str, cfg: Optional[Path]) -> None:
    """Remove a session of the runs' own once nothing goes on from it, so the
    user's own ``claude --resume`` never lists it (magpie ``sweepSessions``)."""
    with _lock:
        if not sid or sid not in _ours or _referenced(sid):
            return
        _ours.discard(sid)
    path = session_file(cfg, sid)
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass
        # the session's own folder beside it (its tool results, its images)
        shutil.rmtree(path.with_suffix(""), ignore_errors=True)


def _note_line(key: str, saved: Saved) -> None:
    gone: list[Saved] = []
    with _lock:
        _lines.pop(key, None)
        _lines[key] = saved
        now = time.time()
        for k in [k for k, s in _lines.items() if now - s.at > IDLE_LONGEST]:
            gone.append(_lines.pop(k))
        while len(_lines) > LINES_MOST:
            gone.append(_lines.pop(next(iter(_lines))))
    for s in gone:
        _release(s.sid, s.cfg)


def shelve(run: "Run") -> None:
    """Keep ``run``'s session for its conversation's next turn as long as the
    run would have waited, and let the run go (magpie ``shelve``)."""
    key, sid = run.idle_key, run.sid
    if not key or not sid or run.rewound and not run.replied:
        run.end()
        return
    saved = Saved(sid=sid, cfg=run.cfg, agent=run.agent, model=run.model.id, tools=set(run.tool_names),
                  tui=run.tui, append=run.append, at=run.idle_since or time.time(), key=key)
    gone: list[Saved] = []
    with _lock:
        _shelf[key] = saved
        while len(_shelf) > SHELF_MOST:
            gone.append(_shelf.pop(next(iter(_shelf))))
        wait = max(1.0, IDLE_LONGEST - (time.time() - saved.at))
        saved.timer = threading.Timer(wait, _unshelf_expired, args=(key, saved))
        saved.timer.daemon = True
        saved.timer.start()
    run.end()
    for s in gone:
        if s.timer is not None:
            s.timer.cancel()
        _release(s.sid, s.cfg)


def _unshelf_expired(key: str, saved: Saved) -> None:
    with _lock:
        if _shelf.get(key) is saved:
            _shelf.pop(key, None)
    _release(saved.sid, saved.cfg)


def unshelve(key: str) -> Optional[Saved]:
    with _lock:
        saved = _shelf.pop(key, None) if key else None
    if saved is not None and saved.timer is not None:
        saved.timer.cancel()
    return saved


# The runs (magpie subscriptionBridge)

_lock = threading.RLock()
_runs: dict[str, "Run"] = {}    # callback token → run
_calls: dict[str, "Run"] = {}   # a call of the caller's tool → the run waiting on its result
_idle: dict[str, "Run"] = {}    # the conversation so far → the run waiting for its next turn

_END = object()
_PRINT_AGAIN = object()          # the interactive mode didn't take the message: asked again as -p


class Run:
    """One Claude Code for a conversation: its turns, and the caller's tool
    calls within them, answered as segments of events (magpie ``subscriptionRun``)."""

    def __init__(self, model, agent: str, tools: list[Any], no_tools: bool, tui: bool = False) -> None:
        self.model = model
        self.tools = list(tools or [])
        self.agent = agent
        self.cfg = _config_dir(agent)
        self.token = secrets.token_urlsafe(24)
        self.tool_names = {t.name for t in tools or []}
        self.names = {tool_name(t.name): t.name for t in tools or []}
        self.no_tools = no_tools
        self.tui = tui
        self.append = ""
        self.effort = ""
        self.tmp = Path(tempfile.mkdtemp(prefix="openprogram-claude-"))
        self.guard = self.tmp / "guard.json"
        self.process: Optional[_Process] = None
        self.pending: dict[str, concurrent.futures.Future] = {}
        self.early: dict[str, dict[str, Any]] = {}
        self.segment: Optional[queue.Queue] = None
        self.msgs: list[Msg] = []
        self.sid = ""
        self.idle_key = ""
        self.idle_since = 0.0
        self.back_key = ""       # the conversation before the turn, for the turn to be taken back to
        self.turn_uuid = ""      # the turn's user message, as Claude Code was told it
        self.up = False          # the interactive mode's helper said Claude Code shows its prompt
        self.taken = False       # it said the transcript has the turn's message
        self.rewound = False
        self.replied = False
        self.ended = False
        self.started = threading.Event()
        self.owed_results = 0  # turns ended at their reply's end whose result line is still to come
        self._state = _Reading(self)

    # starting and telling it

    def start(self, prompt: list[dict[str, Any]], effort: str, web: bool, think_off: bool, work: str,
              resume: str = "") -> None:
        """Start Claude Code (``--resume`` on a saved session, else a session of
        its own) and tell it ``prompt``."""
        from ..conversion import GatewayError
        exe = binary()
        if not exe:
            raise GatewayError(502, "api_error", "Claude Code isn't installed on this computer, so its Claude plan "
                                                 "can't answer; install it, or pick an OpenProgram model")
        from ..claude_code_port import command
        self.effort = effort
        tools = [{"name": tool_name(t.name), "description": t.description or "",
                  "inputSchema": _object_schema(t.parameters)} for t in self.tools]
        (self.tmp / "tools.json").write_text(json.dumps(tools, ensure_ascii=False), encoding="utf-8")
        callback = self.tmp / "callback"
        # the token lets the helper's calls in; in a file only this user
        # reads, never on the command line
        callback.write_text(_callback_url(self.token), encoding="utf-8")
        _private(self.tmp / "tools.json")
        _private(callback)
        helper = str(Path(__file__).with_name("mcp.py"))
        mcp_args = [helper, str(callback), str(self.tmp / "tools.json")]
        if self.tui:
            mcp_args.append(str(self.tmp / "listed"))
        mcp = json.dumps({"mcpServers": {SERVER: {"command": sys.executable, "args": mcp_args}}})
        env = run_env(dict(os.environ), _picked_ttl(os.environ, self.cfg), self.cfg)
        # the run's session is kept on disk, for a turn after it is let go,
        # or a branch of it, to go on with it (magpie startRun)
        args = [a for a in cli_args(run_name(self.model.id), mcp, effort, web, think_off)
                if a != "--no-session-persistence"]
        if resume:
            args += ["--resume", resume]
            self.sid = resume
        else:
            self.sid = str(uuid.uuid4())
            args += ["--session-id", self.sid]
            with _lock:
                _ours.add(self.sid)
        if self.tui:
            if self.append:
                (self.tmp / "append.md").write_text(self.append, encoding="utf-8")
                _private(self.tmp / "append.md")
                args += ["--append-system-prompt-file", str(self.tmp / "append.md")]
            # the effort the run was told since it started, which its tap
            # asks each main request at (claude_plan_tap.js)
            self.guard.write_text(json.dumps({"effort": effort} if effort else {}), encoding="utf-8")
            _private(self.guard)
            from .tui import GUARD_ENV, TRUST_ENV
            env[GUARD_ENV] = str(self.guard)
            if os.path.realpath(work) == os.path.realpath(str(work_dir())):
                env[TRUST_ENV] = "1"  # the folder is the runs' own: asked whether to trust it, say yes
            argv = [sys.executable, TUI_HELPER, exe, *args]
        else:
            argv = [*command(exe), *args]
        self.process = _Process(argv, cwd=work, env=env)
        with _lock:
            _runs[self.token] = self
        try:
            self.process.start()
        except (OSError, ValueError) as exc:
            self.end()
            raise GatewayError(502, "api_error", f"Claude Code didn't start: {exc}") from None
        threading.Thread(target=self._read, name="claude-plan-run", daemon=True).start()
        if self.tui:
            from .tui import READY_WAIT
            # the interactive mode is up once its helper says so (its init)
            self.started.wait(READY_WAIT + 15)
            if not self.started.is_set() or self.ended:
                why = self._helper_why()
                self.end()
                raise _NotUp(why or "Claude Code's interactive mode didn't come up")
        self.tell(prompt)

    def _helper_why(self) -> str:
        """Why the interactive mode's helper ended, as its stderr says."""
        assert self.process is not None
        tail = self.process.inner.stderr_tail().strip().splitlines()
        return next((line.removeprefix("claude-tui: ") for line in tail if line.startswith("claude-tui: ")
                     and not line.startswith("claude-tui: screen|")), tail[-1] if tail else "")

    def _ask_as_print(self) -> bool:
        """Windows: a turn the interactive mode ended on before it had the
        message is asked again as ``claude -p``. A run that never replied has
        its row's runs stay ``-p`` for a while; False where the turn failed."""
        if sys.platform != "win32" or not self.up or self.taken or self._state.started:
            return False
        why = self._helper_why() or "Claude Code's interactive mode ended before it took the message"
        if self.replied:
            _log.warning("Claude plan: a turn is asked again as claude -p, which the plan counts at about twice as "
                         "much: %s", why)
        else:
            _not_up_now(self.agent, why)
        self.finish(_PRINT_AGAIN)
        return True

    def tell(self, content: list[dict[str, Any]]) -> None:
        assert self.process is not None
        from ..claude_code_port import process_error
        # a message of the run's own id: a turn the caller gives up on is
        # taken back to before it (magpie letGo, rewind)
        self.turn_uuid = str(uuid.uuid4())
        self.taken = False
        try:
            self.process.inner.send({"type": "user", "uuid": self.turn_uuid,
                                     "message": {"role": "user", "content": content}})
        except process_error():
            again = self._ask_as_print()
            self.end()
            if again:
                return
            from ..conversion import GatewayError
            raise GatewayError(502, "api_error", "Claude Code ended before it was told the turn") from None

    def set_effort(self, effort: str) -> bool:
        """Have the run think at ``effort`` from its next turn: -p told so
        (``apply_flag_settings``), the interactive mode by its tap; False when
        it can't be (magpie ``setTUIEffort``)."""
        if effort == self.effort:
            return True
        if not effort:
            return False
        if self.tui:
            if not self.guard.with_name(self.guard.name + ".live").exists():
                return False
            self.guard.write_text(json.dumps({"effort": effort}), encoding="utf-8")
        else:
            assert self.process is not None
            try:
                self.process.inner.control_async({"subtype": "apply_flag_settings",
                                                  "settings": {"effortLevel": effort}})
            except Exception:  # noqa: BLE001 - it ended
                return False
        self.effort = effort
        return True

    def attach(self) -> queue.Queue:
        """A new segment: what the run says next, up to a reply's end or its calls of the caller's tools."""
        segment: queue.Queue = queue.Queue()
        with _lock:
            self.segment = segment
            self._state.begin()
        return segment

    def put(self, item: Any) -> None:
        segment = self.segment
        if segment is not None:
            segment.put(item)

    def finish(self, item: Any = _END) -> None:
        """The segment's end: ``item`` an error, else its end."""
        with _lock:
            segment, self.segment = self.segment, None
        if segment is not None:
            if item is not _END:
                segment.put(item)
            segment.put(_END)

    # the caller's tools (magpie mcpCall)

    def answer(self, results: list[dict[str, Any]]) -> None:
        """Hand the caller's tool results to the calls waiting on them; one not
        called yet is kept for its call."""
        for part in results:
            content = [{"type": "text", "text": part["text"]}] if part["text"] or not part.get("images") else []
            content += [{"type": "image", "data": im["data"], "mimeType": im.get("mime") or "image/png"}
                        for im in part.get("images") or []]
            result = {"content": content, "is_error": part["error"]}
            with _lock:
                _calls.pop(part["id"], None)
                waiting = self.pending.pop(part["id"], None)
                if waiting is None:
                    self.early[part["id"]] = result
            if waiting is not None and not waiting.done():
                waiting.set_result(result)

    # waiting for the next turn (magpie keepIdle)

    def keep_idle(self, key: str) -> None:
        drop: list[Run] = []
        with _lock:
            if self.ended:
                return
            if _idle.get(self.idle_key) is self:  # given up as its reply ended: it waits at one place
                del _idle[self.idle_key]
            self.idle_key = key
            self.idle_since = time.time()
            if key in _idle:  # the same conversation, held twice
                drop.append(_idle.pop(key))
            _idle[key] = self
            while len(_idle) > IDLE_MOST:
                oldest = next(iter(_idle))
                drop.append(_idle.pop(oldest))
        for run in drop:
            # its session waits on the shelf
            shelve(run)

    def let_go(self) -> None:
        """The caller went away mid-reply: a turn told to a run that had the
        conversation before it is taken back, Claude Code told to rewind to
        before the turn's message, which stops the reply, and the run waits
        there again for the caller's resend; any other run is ended (magpie
        ``letGo``, ``rewind``). The interactive mode can't be taken back."""
        with _lock:
            turn, back = self.turn_uuid, self.back_key
            can = not self.ended and not self.tui and self.process is not None and bool(turn) and bool(back) \
                and not self.pending and not self.waits_on()
            if can:
                self.turn_uuid, self.back_key = "", ""
                self.rewound, self.replied = True, False
        if not can:
            self.end()
            return
        # the reply goes to no one from here: what Claude Code says as it
        # stops (an interrupted result) is read past
        self._state.rewinding = True
        self.finish()
        # found at once by a resend
        self.keep_idle(back)
        if self.ended:
            return
        assert self.process is not None
        try:
            reply = self.process.inner.control({"subtype": "rewind_conversation", "target_message_uuid": turn,
                                                "interrupt_if_running": True}, timeout=REWIND_LONGEST)
        except Exception as exc:  # noqa: BLE001 - refused, unanswered or ended: let go
            _log.info("Claude plan: a turn the caller gave up on could not be taken back (%s)", exc)
            self.end()
            return
        if not (isinstance(reply, dict) and reply.get("rewound")):
            _log.info("Claude plan: Claude Code did not rewind the turn the caller gave up on")
            self.end()
            return
        with _lock:
            self.early.clear()

    def waits_on(self) -> set[str]:
        with _lock:
            return {call for call, run in _calls.items() if run is self}

    def end(self) -> None:
        """End the run: its process, its waiting calls and its files."""
        with _lock:
            if self.ended:
                return
            self.ended = True
            _runs.pop(self.token, None)
            for call in [c for c, r in _calls.items() if r is self]:
                _calls.pop(call, None)
            if self.idle_key and _idle.get(self.idle_key) is self:
                _idle.pop(self.idle_key, None)
            pending, self.pending = self.pending, {}
        self.started.set()
        for waiting in pending.values():
            if not waiting.done():
                waiting.set_exception(RuntimeError("the run ended"))
        if self.process is not None:
            try:
                self.process.inner.kill()
            except Exception:  # noqa: BLE001 - gone already
                _log.debug("Claude plan run not killed", exc_info=True)
        shutil.rmtree(self.tmp, ignore_errors=True)
        _release(self.sid, self.cfg)

    # its output (magpie readOutput)

    def _read(self) -> None:
        assert self.process is not None
        messages = self.process.inner.messages
        while True:
            line = messages.get()
            if line.get("type") == "openprogram/exited":
                break
            if line.get("type") == "system" and line.get("subtype") == "init" and line.get("session_id"):
                self.sid = str(line["session_id"])
                self.up = self.tui
                self.started.set()
                continue
            if line.get("type") == "command_lifecycle" and line.get("command_uuid") == self.turn_uuid:
                self.taken = True
            try:
                self._state.line(line)
            except Exception:  # noqa: BLE001 - one line not read is no reason to drop the run
                _log.debug("a Claude plan run's line not read", exc_info=True)
        self._state.settle()
        from ..conversion import GatewayError
        if self.segment is not None and not self.ended and not self._ask_as_print():
            tail = self.process.inner.stderr_tail().strip().splitlines()
            why = f": {tail[-1]}" if tail else ""
            self.finish(GatewayError(502, "api_error", f"Claude Code ended before its reply was whole{why}"))
        self.end()


class _NotUp(Exception):
    """The interactive mode didn't come up, saying why."""


def _object_schema(schema: Any) -> dict[str, Any]:
    if not isinstance(schema, dict) or not schema:
        return {"type": "object", "properties": {}}
    return schema if schema.get("type") == "object" else {**schema, "type": "object"}


def _private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _callback_url(token: str) -> str:
    from ..address import worker_base_url
    from ..keys import path_key, token_for
    return f"{worker_base_url()}/gateway/agent/{path_key(token_for(AGENT))}{MCP_PATH}{token}"


#: How long a message told in whole messages waits for its next block (magpie ``unstreamedQuiet``).
UNSTREAMED_QUIET = 0.3


class _Reading:
    """A run's output read into the current segment's events (magpie
    ``readOutput``): words, thinking and the caller's tool calls as they
    stream; Claude Code's own calls (WebSearch) left out, the reply going on
    in the next message; a reply that calls the caller's tools ends the
    segment there, one that is whole ends the turn. A message not streamed
    (the interactive mode without its tap, a -p attempt without a stream)
    comes a block a line under its id, and is whole when anything else
    comes, or nothing does for :data:`UNSTREAMED_QUIET`."""

    def __init__(self, run: Run) -> None:
        self.run = run
        self.streamed: set[str] = set()
        self.rewinding = False
        self.lock = threading.RLock()
        self.unstreamed: Optional[dict[str, Any]] = None
        self.quiet: Optional[threading.Timer] = None
        self.begin()

    def begin(self) -> None:
        from openprogram.models.providers.types import AssistantMessage, Usage
        model = self.run.model
        self.partial = AssistantMessage(content=[], api=model.api, provider=model.provider, model=model.id,
                                        usage=Usage(), timestamp=int(time.time() * 1000))
        self.started = False
        self.blocks: dict[int, tuple[str, int]] = {}   # this message's block index → (kind, content index)
        self.args: dict[int, list[str]] = {}
        self.own: set[int] = set()
        self.theirs = False
        self.stop = ""
        self.done = False
        self.message_ids: list[str] = []

    def emit(self, event: Any) -> None:
        self.run.put(event)

    def line(self, line: dict[str, Any]) -> None:
        with self.lock:
            kind = line.get("type")
            message = line.get("message") if isinstance(line.get("message"), dict) else {}
            nxt = kind == "assistant" and message.get("id") and message.get("id") not in self.streamed \
                and message.get("model") != "<synthetic>"
            if self.unstreamed is not None and not (nxt and message.get("id") == self.unstreamed.get("id")):
                self.settle()
            if kind == "stream_event":
                self.event(line.get("event") or {})
            elif kind == "assistant":
                if nxt:
                    self.gather(message)
            elif kind == "result":
                self.result(line)

    def gather(self, message: dict[str, Any]) -> None:
        """A block of a message not streamed: kept with its message's others."""
        if self.unstreamed is None:
            self.unstreamed = {**message, "content": list(message.get("content") or [])}
        else:
            self.unstreamed["content"] += list(message.get("content") or [])
            if message.get("stop_reason"):
                self.unstreamed["stop_reason"] = message["stop_reason"]
            if message.get("usage"):
                self.unstreamed["usage"] = message["usage"]
        if self.quiet is not None:
            self.quiet.cancel()
        self.quiet = threading.Timer(UNSTREAMED_QUIET, self._quiet)
        self.quiet.daemon = True
        self.quiet.start()

    def _quiet(self) -> None:
        with self.lock:
            self.settle()

    def settle(self) -> None:
        """The message gathered is whole: told as its stream would have been.
        One that calls the caller's tools ends there, as Claude Code goes on
        to call them and waits."""
        with self.lock:
            message, self.unstreamed = self.unstreamed, None
            if self.quiet is not None:
                self.quiet.cancel()
                self.quiet = None
            if message is None:
                return
            stop = message.get("stop_reason")
            if not stop and any(b.get("type") == "tool_use" and str(b.get("name") or "").startswith(_PREFIX)
                                for b in message["content"] if isinstance(b, dict)):
                stop = "tool_use"
            self.whole({**message, "stop_reason": stop})

    def whole(self, message: dict[str, Any]) -> None:
        """A message told whole: told as its stream would have been."""
        self.event({"type": "message_start", "message": {**message, "content": []}}, whole=True)
        for index, block in enumerate(message.get("content") or []):
            start = dict(block)
            if block.get("type") == "text":
                start["text"] = ""
            elif block.get("type") == "thinking":
                start["thinking"] = ""
            elif block.get("type") == "tool_use":
                start["input"] = {}
            self.event({"type": "content_block_start", "index": index, "content_block": start})
            if block.get("type") == "text":
                self.event({"type": "content_block_delta", "index": index,
                            "delta": {"type": "text_delta", "text": block.get("text") or ""}})
            elif block.get("type") == "thinking":
                self.event({"type": "content_block_delta", "index": index,
                            "delta": {"type": "thinking_delta", "thinking": block.get("thinking") or ""}})
                if block.get("signature"):
                    self.event({"type": "content_block_delta", "index": index,
                                "delta": {"type": "signature_delta", "signature": block["signature"]}})
            elif block.get("type") == "tool_use":
                self.event({"type": "content_block_delta", "index": index,
                            "delta": {"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {})}})
            self.event({"type": "content_block_stop", "index": index})
        self.event({"type": "message_delta", "delta": {"stop_reason": message.get("stop_reason")},
                    "usage": {"output_tokens": (message.get("usage") or {}).get("output_tokens") or 0}})
        self.event({"type": "message_stop"})

    def _usage(self, usage: dict[str, Any], start: bool) -> None:
        u = self.partial.usage
        if start:
            u.input += int(usage.get("input_tokens") or 0)
            u.cache_read += int(usage.get("cache_read_input_tokens") or 0)
            u.cache_write += int(usage.get("cache_creation_input_tokens") or 0)
        u.output += int(usage.get("output_tokens") or 0) if not start else 0
        u.total_tokens = u.input + u.output + u.cache_read + u.cache_write
        u.tokens_reported = True

    def event(self, event: dict[str, Any], whole: bool = False) -> None:
        from openprogram.models.providers.types import (EventStart, EventTextDelta, EventTextEnd, EventTextStart,
                                                        EventThinkingDelta, EventThinkingEnd, EventThinkingStart,
                                                        EventToolCallDelta, EventToolCallEnd, EventToolCallStart,
                                                        TextContent, ThinkingContent, ToolCall)
        from openprogram.models.providers.streams.tool_arguments import read_tool_arguments
        kind = event.get("type")
        if kind == "message_start" and not whole:
            message = event.get("message") or {}
            if message.get("id"):
                self.streamed.add(message["id"])
        if self.run.segment is None:
            return
        content = self.partial.content
        if kind == "message_start":
            message = event.get("message") or {}
            self.rewinding = False  # a new turn's: what the taken-back one said is past
            if message.get("id"):
                self.message_ids.append(str(message["id"]))
            self.blocks, self.args, self.own, self.stop = {}, {}, set(), ""
            self._usage(message.get("usage") or {}, True)
            if not self.started:
                self.started = True
                self.emit(EventStart(partial=self.partial))
        elif kind == "content_block_start":
            index, block = int(event.get("index") or 0), event.get("content_block") or {}
            at = len(content)
            if block.get("type") == "text":
                content.append(TextContent(text=""))
                self.blocks[index] = ("text", at)
                self.emit(EventTextStart(content_index=at, partial=self.partial))
            elif block.get("type") == "thinking":
                content.append(ThinkingContent(thinking=""))
                self.blocks[index] = ("thinking", at)
                self.emit(EventThinkingStart(content_index=at, partial=self.partial))
            elif block.get("type") == "redacted_thinking":
                content.append(ThinkingContent(thinking="", thinking_signature=block.get("data"), redacted=True))
                self.blocks[index] = ("thinking", at)
                self.emit(EventThinkingStart(content_index=at, partial=self.partial))
            elif block.get("type") == "tool_use" and str(block.get("name") or "").startswith(_PREFIX):
                name = str(block["name"])[len(_PREFIX):]
                call = ToolCall(id=str(block.get("id") or ""), name=self.run.names.get(name, name))
                content.append(call)
                self.blocks[index] = ("tool", at)
                self.args[index] = []
                self.theirs = True
                with _lock:
                    _calls[call.id] = self.run
                self.emit(EventToolCallStart(content_index=at, partial=self.partial))
            else:
                # Claude Code's own call (WebSearch) and what it gives back: run by Claude Code
                self.own.add(index)
        elif kind == "content_block_delta":
            index, delta = int(event.get("index") or 0), event.get("delta") or {}
            if index in self.own or index not in self.blocks:
                return
            what, at = self.blocks[index]
            dtype = delta.get("type")
            if dtype == "text_delta" and what == "text":
                content[at].text += delta.get("text") or ""
                self.emit(EventTextDelta(content_index=at, delta=delta.get("text") or "", partial=self.partial))
            elif dtype == "thinking_delta" and what == "thinking":
                content[at].thinking += delta.get("thinking") or ""
                self.emit(EventThinkingDelta(content_index=at, delta=delta.get("thinking") or "", partial=self.partial))
            elif dtype == "signature_delta" and what == "thinking":
                content[at].thinking_signature = (content[at].thinking_signature or "") + (delta.get("signature") or "")
            elif dtype == "input_json_delta" and what == "tool":
                self.args[index].append(delta.get("partial_json") or "")
                self.emit(EventToolCallDelta(content_index=at, delta=delta.get("partial_json") or "", partial=self.partial))
        elif kind == "content_block_stop":
            index = int(event.get("index") or 0)
            if index in self.own or index not in self.blocks:
                return
            what, at = self.blocks.pop(index)
            if what == "text":
                self.emit(EventTextEnd(content_index=at, content=content[at].text, partial=self.partial))
            elif what == "thinking":
                self.emit(EventThinkingEnd(content_index=at, content=content[at].thinking, partial=self.partial))
            else:
                read = read_tool_arguments("".join(self.args.pop(index, [])))
                content[at].arguments, content[at].unreadable = read
                self.emit(EventToolCallEnd(content_index=at, tool_call=content[at], partial=self.partial))
        elif kind == "message_delta":
            self._usage(event.get("usage") or {}, False)
            stop = (event.get("delta") or {}).get("stop_reason")
            if stop:
                self.stop = str(stop)
        elif kind == "message_stop":
            if not self.stop:
                return  # an attempt cut short: Claude Code asks again, and the reply goes on there
            if self.stop == "tool_use" and not self.theirs:
                return  # only Claude Code's own calls: the reply goes on in its next message
            self.end_segment()

    def reply(self) -> Msg:
        """The reply so far as the caller keeps it: its words and its calls."""
        from openprogram.models.providers.streams.tool_arguments import object_arguments
        parts: list[dict[str, Any]] = []
        for block in self.partial.content:
            kind = getattr(block, "type", "")
            if kind == "text" and block.text:
                parts.append({"kind": "text", "text": block.text})
            elif kind == "toolCall":
                parts.append({"kind": "call", "id": block.id, "name": block.name, "args": object_arguments(block)})
        return Msg("assistant", parts)

    def end_segment(self, by_result: bool = False) -> None:
        from openprogram.models.providers.types import EventDone
        if self.done:
            return
        self.done = True
        run = self.run
        reply = self.reply()
        if self.message_ids and run.sid:
            # where a branch of this conversation is cut: after this reply
            _note_line(conversation_key([*run.msgs, reply]),
                       Saved(sid=run.sid, cfg=run.cfg, agent=run.agent, model=run.model.id, tools=set(run.tool_names),
                             tui=run.tui, append=run.append, message_id=self.message_ids[-1]))
        if self.stop == "tool_use" and self.theirs:
            self.partial.stop_reason = "toolUse"
            self.emit(EventDone(reason="toolUse", message=self.partial))
            run.finish()
            return
        reason = "length" if self.stop == "max_tokens" else "stop"
        self.partial.stop_reason = reason
        self.emit(EventDone(reason=reason, message=self.partial))
        # the turn is whole: the run waits for the conversation's next one
        if not by_result:
            run.owed_results += 1
        run.replied = True
        run.finish()
        run.keep_idle(conversation_key([*run.msgs, reply]))

    def result(self, line: dict[str, Any]) -> None:
        if self.rewinding:
            # the taken-back turn's own end
            self.rewinding = False
            return
        if self.run.owed_results:
            # the result of a turn whose reply already ended it
            self.run.owed_results -= 1
            return
        if self.run.segment is None or self.done:
            return
        said = str(line.get("result") or "")
        if self.run.tui and line.get("is_error"):
            from .tui import IMAGE_NOT_TAKEN, UNPASTABLE
        if self.run.tui and line.get("is_error") and said.startswith(UNPASTABLE):
            # the interactive mode didn't take the message: asked again as -p
            # (magpie claudetui.Unpastable)
            global _unpasted_at
            if IMAGE_NOT_TAKEN in said:
                _unpasted_at = time.time()
            self.done = True
            self.run.finish(_PRINT_AGAIN)
            self.run.end()
            return
        if line.get("is_error") or str(line.get("subtype") or "").startswith("error"):
            self.done = True
            self.run.finish(result_error(line))
            self.run.end()
            return
        self.stop = self.stop or "end_turn"
        if not self.started:
            from openprogram.models.providers.types import EventStart
            self.started = True
            self.emit(EventStart(partial=self.partial))
        self.end_segment(by_result=True)


def result_error(line: dict[str, Any]):
    """A failed turn's error, never a 401 (magpie ``keepsSignIn``): Claude Code
    would take one for its own sign-in refused."""
    from ..conversion import GatewayError
    said = str(line.get("result") or "") or "; ".join(str(e) for e in line.get("errors") or []) or \
        str(line.get("subtype") or "error")
    said = _X_API_KEY.sub("API key", said.strip())
    lower = said.lower()
    if "login" in lower or "api key" in lower or "authenticat" in lower or "oauth" in lower:
        return GatewayError(502, "api_error", "Claude Code isn't signed in to a Claude plan on this computer "
                                              f"(Settings → Third-Party Clients → Claude Code → Sign In): {said}")
    if "limit" in lower and ("usage" in lower or "rate" in lower or "reset" in lower):
        return GatewayError(429, "rate_limit", f"Claude plan: {said}")
    return GatewayError(502, "api_error", f"Claude Code: {said}")


def next_turn(msgs: list[Msg]) -> tuple[str, list[Msg]]:
    """The conversation a request goes on from, and its messages since (magpie ``nextTurn``)."""
    split = history_end(msgs)
    if split <= 0:
        return "", msgs
    return conversation_key(msgs[:split]), msgs[split:]


def calls_answered(msgs: list[Msg]) -> tuple[str, list[Msg]]:
    """For a request bringing tool results: the conversation through the reply
    that made the calls, and the messages since (magpie ``branch``)."""
    i = len(msgs)
    while i > 0 and msgs[i - 1].role != "assistant":
        i -= 1
    if i == 0 or i == len(msgs) or not calls_tool(msgs[i - 1]):
        return "", []
    return conversation_key(msgs[:i]), msgs[i:]


def _effort(options: Any) -> tuple[str, bool]:
    level = getattr(options, "reasoning", None)
    if level == "off":
        return "", True
    if level in ("low", "medium", "high", "xhigh", "max"):
        return str(level), False
    if level == "minimal":
        return "low", False
    return "", False


def _fits(model_id: str, tools: list[Any], tui: bool, saved_model: str, saved_tools: set[str], saved_tui: bool) -> bool:
    return saved_model == model_id and {t.name for t in tools} <= saved_tools and saved_tui == tui


def turn(model, context, options, force_print: bool = False) -> queue.Queue:
    """The segment that answers this request: the caller's tool results handed
    to the run waiting on them; a turn told to the run waiting at its
    conversation, or to one resumed on its saved session or on a branch cut
    of a session at the reply it goes on from; else a new run told the whole
    conversation."""
    msgs = normalize(list(context.messages or []))
    tools = list(context.tools or [])
    compat = model.compat if isinstance(model.compat, dict) else {}
    agent = str(compat.get("claude_plan_agent") or AGENT)
    choice = getattr(options, "tool_choice", None)
    effort, think_off = _effort(options)
    think_off = think_off or bool(compat.get("claude_plan_thinking_off"))
    web = bool(getattr(options, "web_search", None))
    why = "" if not force_print else "asked again as claude -p"
    why = why or print_why(agent, msgs)
    tui = not why
    last = msgs[-1] if msgs else None
    results = [p for p in (last.parts if last and last.role == "user" else []) if p["kind"] == "result"]
    with _lock:
        waiting = next((_calls[p["id"]] for p in results if p["id"] in _calls), None)
    if waiting is not None and not waiting.ended:
        waiting.msgs = msgs
        waiting.no_tools = choice == "none"
        segment = waiting.attach()
        waiting.answer(results)
        return segment
    key, since = next_turn(msgs)
    with _lock:
        run = _idle.get(key) if key else None
        if run is not None and (run.ended or not _fits(model.id, tools, tui, run.model.id, run.tool_names, run.tui)):
            run = None
        if run is not None:
            _idle.pop(key, None)
            run.idle_key = ""
    if run is not None and not think_off and run.set_effort(effort):
        run.msgs = msgs
        run.no_tools = choice == "none"
        run.back_key = key
        segment = run.attach()
        run.tell(render_turn(since, tools))
        return segment
    if run is not None:
        # its effort is set at its start: its session goes on in one started at the new one
        run.idle_key = key
        shelve(run)
    named, here = client_work_dir(context.system_prompt or "")
    note = ENV_ELSEWHERE if named and not here else ""
    work = here or str(work_dir())
    if here and time.time() - _untrusted.get(here, 0.0) < UNTRUSTED_FOR:
        work, note = str(work_dir()), ENV_ELSEWHERE
    # a saved session, or a branch of one, the conversation goes on from
    froms: list[tuple[str, Saved, list[Msg]]] = []
    calls_key, calls_since = calls_answered(msgs) if results else ("", [])
    if calls_key:
        with _lock:
            line = _lines.get(calls_key)
        if line is not None:
            froms.append(("branch", line, calls_since))
    saved = unshelve(key)
    if saved is not None:
        froms.append(("shelf", saved, since))
    if key:
        with _lock:
            line = _lines.get(key)
        if line is not None:
            froms.append(("branch", line, since))
    for how, src, told_since in froms:
        if not _fits(model.id, tools, tui, src.model, src.tools, src.tui) or src.agent != agent:
            continue
        resume = src.sid
        if how == "branch":
            try:
                resume = cut_session(src.cfg, src.sid, src.message_id)
            except Exception as exc:  # noqa: BLE001 - not cut: a new run is told the whole conversation
                _log.info("Claude plan: a branch of a run's session couldn't be cut (%s)", exc)
                continue
        elif session_file(src.cfg, src.sid) is None:
            continue
        run = Run(model, agent, tools, no_tools=choice == "none", tui=tui)
        run.msgs, run.append, run.back_key = msgs, src.append, calls_key if told_since is calls_since else key
        segment = run.attach()
        try:
            run.start(render_turn(told_since, tools), effort, web, think_off, work, resume=resume)
        except _NotUp as exc:
            _log.info("Claude plan: a run on a saved session didn't come up (%s)", exc)
            if how == "shelf":
                _release(src.sid, src.cfg)
            continue
        return segment
    run = Run(model, agent, tools, no_tools=choice == "none", tui=tui)
    run.msgs = msgs
    ttl = _picked_ttl(os.environ, run.cfg)
    if tui:
        # the caller's instructions after Claude Code's own system prompt, in
        # the block it marks for the cache itself (magpie appendsPrompt)
        run.append = lean_system(context.system_prompt or "", note, choice)
        prompt = render_prompt("", msgs, tools, None, "", ttl)
    else:
        prompt = render_prompt(context.system_prompt or "", msgs, tools, choice, note, ttl)
    segment = run.attach()
    try:
        run.start(prompt, effort, web, think_off, work)
    except _NotUp as exc:
        from .tui import UNTRUSTED
        if UNTRUSTED in str(exc) and work != str(work_dir()):
            # the caller's folder isn't trusted in the user's Claude Code: the
            # turn runs in the runs' own folder (magpie startTrusted)
            _untrusted[work] = time.time()
            return turn(model, context, options, force_print)
        if sys.platform == "win32":
            _not_up_now(agent, str(exc))
            return turn(model, context, options, force_print=True)
        from ..conversion import GatewayError
        raise GatewayError(502, "api_error", f"Claude Code's interactive mode didn't run: {exc}") from None
    return segment


async def mcp_call(token: str, body: bytes) -> tuple[int, dict[str, Any]]:
    """A run's MCP helper handing a call of the caller's tool back: held until
    the caller's next request brings its result (magpie ``mcpCall``)."""
    with _lock:
        run = next((r for t, r in _runs.items() if hmac.compare_digest(t, token)), None)
    if run is None:
        return 404, {"error": "unknown or ended Claude plan run"}
    try:
        call = json.loads(body or b"{}")
    except ValueError:
        return 400, {"error": "invalid tool call"}
    call_id = str(call.get("tool_call_id") or "") if isinstance(call, dict) else ""
    if not call_id:
        return 400, {"error": "invalid tool call"}
    if run.no_tools:
        # the caller chose no tool for this turn: answered here, and Claude Code goes on in words
        return 200, {"content": [{"type": "text", "text": NO_TOOL}], "is_error": True}
    waiting: concurrent.futures.Future = concurrent.futures.Future()
    with _lock:
        early = run.early.pop(call_id, None)
        if early is None:
            run.pending[call_id] = waiting
            _calls.setdefault(call_id, run)
    if early is not None:
        return 200, early
    try:
        return 200, await asyncio.wait_for(asyncio.wrap_future(waiting), IDLE_LONGEST)
    except asyncio.TimeoutError:
        run.end()
        return 504, {"error": "the caller never sent the tool's result"}
    except RuntimeError:
        return 410, {"error": "the run ended"}


# Served as an OpenProgram API

class Provider:
    """The plan's API: each request a segment of a run (:func:`turn`)."""

    requires_credentials = False
    supports_web_search = True

    def stream(self, model, context, options=None):
        return self.stream_simple(model, context, options)

    async def stream_simple(self, model, context, options=None):
        force_print = False
        while True:
            segment = await asyncio.to_thread(turn, model, context, options, force_print)
            whole = False
            again = False
            try:
                while True:
                    try:
                        item = await asyncio.to_thread(segment.get, True, 1.0)
                    except queue.Empty:
                        continue
                    if item is _END:
                        whole = True
                        break
                    if item is _PRINT_AGAIN:
                        whole = again = True
                        break
                    if isinstance(item, BaseException):
                        whole = True
                        raise item
                    if getattr(item, "type", None) == "done":
                        whole = True  # the run waits on, for the caller's tool results or next turn
                    yield item
            finally:
                if not whole:
                    # the caller gave up mid-reply: the turn is taken back, or
                    # the run goes with it (Run.let_go)
                    with _lock:
                        gone = [r for r in _runs.values() if r.segment is segment]
                    for run in gone:
                        threading.Thread(target=run.let_go, name="claude-plan-let-go", daemon=True).start()
            if not again:
                return
            force_print = True


_registered = threading.Lock()
_provider: Optional[Provider] = None


def ensure_registered() -> None:
    """Register the plan's API once."""
    global _provider
    with _registered:
        from openprogram.models.providers.catalog.api_registry import get_api_provider, register_api_provider
        if _provider is not None and get_api_provider(API) is not None:
            return
        _provider = Provider()
        register_api_provider(API, _provider, supports_web_search=True)


def end_idle(at_most: Optional[float] = None) -> list[str]:
    """Shelve the runs that wait for :data:`IDLE_LONGEST`, or ``at_most`` when that is
    shorter; their sessions. The shelf keeps a session for what is left of its hour."""
    longest = IDLE_LONGEST if at_most is None else min(IDLE_LONGEST, at_most)
    with _lock:
        over = [run for run in _idle.values() if time.time() - run.idle_since >= longest]
        for run in over:
            del _idle[run.idle_key]
    for run in over:
        shelve(run)
    return [run.sid for run in over]


def end_all() -> None:
    """End every run, and forget the saved sessions (tests, a stop)."""
    with _lock:
        runs = list(_runs.values())
        shelved = list(_shelf.values())
        _shelf.clear()
        lines = list(_lines.values())
        _lines.clear()
    for run in runs:
        run.end()
    for saved in [*shelved, *lines]:
        if saved.timer is not None:
            saved.timer.cancel()
        _release(saved.sid, saved.cfg)
