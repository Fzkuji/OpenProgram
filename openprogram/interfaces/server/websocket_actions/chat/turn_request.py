"""The ``chat`` action's first phases: parse the command into a turn request.

``_ChatRequest`` carries what the client asked for between the phases of
:func:`~.turn.handle_chat`; later phases update ``text``, the tool flags and
the attachments in place as the message is expanded and persisted.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from openprogram.host._platform.language import Both, said, tr
from .message_input import MessageRefused, _with_recording


# The ``client_request_id`` of the ``chat`` command being handled. Every
# frame that answers the send before its ``chat_ack`` (and the ack itself)
# echoes it, so a client rejects only the pending send it belongs to.
_client_request_id: ContextVar[str | None] = ContextVar(
    "chat_client_request_id", default=None,
)


def client_request_id_of(cmd: dict) -> str | None:
    value = cmd.get("client_request_id")
    return value if isinstance(value, str) and 0 < len(value) <= 128 else None


def request_fingerprint(kind: str, payload: dict) -> str:
    """Hash the original command, before paths, generated ids or defaults are added.

    A new connection may change its lease or transport envelope. The
    requested surface, branch, controls, text and attachment bytes remain
    part of the command. Both entry points use the same schema defaults.
    Called off-loop, as the command can include large attachments.
    """
    envelope = {"action", "request_id", "client_request_id", "session_id", "origin_window_id", "wait", "now"}
    body = {key: value for key, value in payload.items() if key not in envelope}
    output = body.get("response_format")
    if output is not None:
        from openprogram.models.providers.structured_output import JsonSchemaOutput, normalize_response_format

        if not isinstance(output, JsonSchemaOutput):
            output = normalize_response_format(output)
        body["response_format"] = asdict(output)
    else:
        body.pop("response_format", None)
    encoded = json.JSONEncoder(sort_keys=True, separators=(",", ":")).iterencode([kind, body])
    digest = hashlib.sha256()
    for part in encoded:
        digest.update(part.encode("utf-8"))
    return digest.hexdigest()


def request_receipt_fields(result: dict) -> dict:
    """Only the public identity, snapshot and retry delay belong in a reply."""
    return {field: result[field] for field in ("execution_id", "original_msg_id", "status",
                                               "status_version", "retry_after_ms",
                                               "admitted_branch_id") if field in result}


def _with_client_request_id(data: dict) -> dict:
    request_id = _client_request_id.get()
    if request_id is not None:
        data["client_request_id"] = request_id
    return data


def _chat_error_data(session_id: str | None, code: str, content: str, *,
                     retry_query: str | None = None, **extra: Any) -> dict:
    """The ``chat_response`` error payload that ends a chat turn early.

    The client resolves its pending user bubble only from a frame that
    names the session and carries a message id, so every turn-ending
    error has both. The id is fresh: no reply row stands behind it.
    ``content`` is said in the language of whoever sent the message.
    """
    data = {
        "type": "error",
        "session_id": session_id,
        "msg_id": uuid.uuid4().hex,
        "code": code,
        "content": said(content),
        "timestamp": time.time(),
        **extra,
    }
    if retry_query is not None:
        data["retry_query"] = retry_query
    return _with_client_request_id(data)


async def _send_chat_error(ws, session_id: str | None, code: str, content: str, *,
                           retry_query: str | None = None, **extra: Any) -> None:
    await ws.send_text(json.dumps({
        "type": "chat_response",
        "data": _chat_error_data(
            session_id, code, content, retry_query=retry_query, **extra,
        ),
    }, default=str))


@dataclass
class _ChatRequest:
    cmd: dict
    text: str
    session_id: str | None
    agent_id: str | None
    thinking_effort: str | None
    tools_flag: list | None
    web_search_flag: bool | None
    permission_mode: str | None
    sandbox_flag: Any
    surface_ref: dict | None
    service_tier: str | None
    response_format: Any
    attachments: list | None
    client_request_fingerprint: str | None = None
    recording_meta: Any = None
    recording_images: list = field(default_factory=list)
    agent_invocation: dict | None = None
    project_id: str | None = None
    # Server-only guard for a draft that materializes during first-send admission.
    initial_branch_id: str | None = None
    # The attachments the user sent, before recording frames are appended.
    user_attachments: list | None = None
    # Structured audio attachment entries created at persistence time (before async STT).
    audio_attachments: list[dict[str, Any]] = field(default_factory=list)
    # A ``/skill`` message's SKILL.md activation block, read by the model
    # only; the typed message stays the visible one.
    skill_name: str | None = None
    skill_activation: str | None = None
    # A recorded branch that is not the selected one, named by the message's
    # ``branch_id``: the turn runs there, beside the selected branch.
    side_branch_id: str | None = None
    # The branch taken for the message (``branch_holder.Claim``).
    claim: Any = None
    # This turn's own model, effort and permission mode (``turn_*`` keys,
    # sent by ``openprogram --print``): never saved on the branch.
    turn_model: str | None = None
    turn_effort: str | None = None
    turn_permission_mode: str | None = None
    # The conversation's whole list of folders beside its project's. A draft
    # has no id to set them on, so its first message brings them
    # (additional-working-directories.html); ``None`` leaves the list alone.
    additional_working_dirs: Any = None
    # The knowledge collections chosen for a draft, by id, brought by its first
    # message (``session_settings/knowledge.py``); ``None`` leaves the choice alone.
    knowledge: Any = None
    # ``openprogram --print --no-web``: no web tool and no provider search
    # this turn.
    turn_no_web: bool | None = None
    # ``openprogram --print`` per-turn CI controls: bounded turns, USD budget,
    # explicit fallback models, monotonic tool filters, and appended system
    # prompt instructions. Never saved on the branch.
    turn_max_turns: int | None = None
    turn_max_budget_usd: float | None = None
    turn_fallback_models: list[str] | None = None
    turn_allowed_tools: list[str] | None = None
    turn_disallowed_tools: list[str] | None = None
    turn_append_system_prompt: str | None = None
    # The message sets a Goal (``/goal <objective>``): written on its user
    # message as ``starts_goal``.
    starts_goal: bool = False
    # Several models answer the message (``conversation/comparison.py``).
    comparison: Any = None
    # The local command the text named has run; ``text`` is what it sends to the model.
    command_ran: bool = False
    # Of a message that waited for its turn: its files are kept already, and these are its audio entries.
    kept_audio: list[dict[str, Any]] | None = None
    # Whether the sender has the owner's access: the files of this computer
    # that the message only names are then read for it.
    from_owner: bool = True


@dataclass(frozen=True)
class TurnOverride:
    """A setting a ``chat`` frame may override for its turn.

    A frame that leaves the key out, or sends ``None``, changes nothing: the
    turn runs with the conversation's own value (the CLI and the TUI send
    only what the person chose; the Web composer sends every setting).
    ``read`` turns a sent value into the request's value, ``None`` again
    meaning unchanged. ``sticky`` settings are saved on the branch the
    message goes to and apply to its later turns too; the others apply to
    this turn only. ``action`` names the WebSocket action that changes the
    same setting: a message changes it only for a caller who may use that
    action (:func:`_permitted_overrides`).
    """

    attribute: str
    key: str
    read: Callable[[Any], Any]
    sticky: bool
    action: str | None = None


def _permission_mode(value: Any) -> Any:
    from openprogram.runtime.permissions.modes import normalize_permission

    if isinstance(value, str) and value.strip().lower() in ("", "inherit"):
        return None
    # An illegal value is treated like no value: the turn inherits.
    return normalize_permission(value)


def _turn_model(value: Any) -> Any:
    """``provider/id``, else ``None`` (an illegal value changes nothing)."""
    if not isinstance(value, str):
        return None
    provider, sep, model_id = value.strip().partition("/")
    return f"{provider.strip()}/{model_id.strip()}" if sep and provider.strip() and model_id.strip() else None


_MAX_APPEND_SYSTEM_PROMPT_CHARS = 64_000


def _turn_max_turns(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _turn_max_budget_usd(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) and num > 0.0 else None


def _turn_fallback_models(value: Any) -> list[str] | None:
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.split(",")]
    elif isinstance(value, list):
        if not value or any(not isinstance(item, str) for item in value):
            return None
        raw_items = [part.strip() for item in value for part in item.split(",")]
    else:
        return None
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        parsed = _turn_model(item)
        if parsed is None:
            return None
        if parsed not in seen:
            seen.add(parsed)
            out.append(parsed)
    return out or None


def _turn_tool_list(value: Any) -> list[str] | None:
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.split(",")]
    elif isinstance(value, list):
        if not value or any(not isinstance(item, str) for item in value):
            return None
        raw_items = [part.strip() for item in value for part in item.split(",")]
    else:
        return None
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not item:
            continue
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out or None


def _turn_append_system_prompt(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_APPEND_SYSTEM_PROMPT_CHARS:
        return None
    return value


_STRICT_TURN_OVERRIDE_KEYS = (
    ("turn_max_turns", "turn_max_turns", "--max-turns must be a positive integer"),
    ("turn_max_budget_usd", "turn_max_budget_usd", "--max-budget-usd must be a positive number"),
    ("turn_fallback_models", "turn_fallback_models", "--fallback-model takes PROVIDER/MODEL_ID values"),
    ("turn_allowed_tools", "turn_allowed_tools", "--allowed-tools requires at least one tool name"),
    ("turn_disallowed_tools", "turn_disallowed_tools", "--disallowed-tools requires at least one tool name"),
    ("turn_append_system_prompt", "turn_append_system_prompt",
     f"--append-system-prompt must be non-empty text of at most {_MAX_APPEND_SYSTEM_PROMPT_CHARS:,} characters"),
)


#: Every per-turn override a ``chat`` frame carries, in one place.
TURN_OVERRIDES: tuple[TurnOverride, ...] = (
    TurnOverride("thinking_effort", "thinking_effort", lambda value: value or None, True),
    TurnOverride("web_search_flag", "web_search", bool, True),
    TurnOverride("permission_mode", "permission_mode", _permission_mode, True, "set_permission"),
    TurnOverride("sandbox_flag", "sandbox_enabled", lambda value: value, True, "set_sandbox"),
    TurnOverride("additional_working_dirs", "additional_working_dirs", lambda value: value, True,
                 "set_working_dirs"),
    TurnOverride("knowledge", "knowledge", lambda value: value if isinstance(value, list) else None, True,
                 "set_working_dirs"),
    # Speed / priority tier from the composer's Fast control ("priority" =
    # Fast, "default" = standard).
    TurnOverride("service_tier", "service_tier", lambda value: value or None, True),
    # The desktop surface the message was sent from.
    TurnOverride("surface_ref", "surface",
                 lambda value: value if isinstance(value, dict) else None, False),
    # A one-shot run's own choices (``openprogram --print --model / --effort
    # / --permission-mode``): this turn only, whatever the branch has saved.
    TurnOverride("turn_model", "turn_model", _turn_model, False),
    TurnOverride("turn_effort", "turn_effort", lambda value: str(value) if value else None, False),
    TurnOverride("turn_permission_mode", "turn_permission_mode", _permission_mode, False, "set_permission"),
    TurnOverride("turn_no_web", "turn_no_web", lambda value: True if value is True else None, False),
    TurnOverride("turn_max_turns", "turn_max_turns", _turn_max_turns, False),
    TurnOverride("turn_max_budget_usd", "turn_max_budget_usd", _turn_max_budget_usd, False),
    TurnOverride("turn_fallback_models", "turn_fallback_models", _turn_fallback_models, False),
    TurnOverride("turn_allowed_tools", "turn_allowed_tools", _turn_tool_list, False),
    TurnOverride("turn_disallowed_tools", "turn_disallowed_tools", _turn_tool_list, False),
    TurnOverride("turn_append_system_prompt", "turn_append_system_prompt", _turn_append_system_prompt, False),
)


def read_turn_overrides(cmd: dict) -> dict[str, Any]:
    """The request values of :data:`TURN_OVERRIDES` a frame carries, ``None``
    for each it leaves out."""
    return {
        override.attribute: (None if cmd.get(override.key) is None
                             else override.read(cmd[override.key]))
        for override in TURN_OVERRIDES
    }


def _permitted_overrides(ws, overrides: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """What the caller may change of ``overrides``, and whether the frame
    asks for something its turn may not have.

    Clients send the sticky settings with every message, whatever they are,
    so one the caller may not change reads as left out and the message runs
    with the conversation's own. A one-turn setting is sent only when someone
    chose it: the turn does not run with another one in its place.
    """
    from openprogram.interfaces.server.rbac import authorize_ws_action

    scope = getattr(ws, "scope", None)
    permitted, refused = dict(overrides), False
    for override in TURN_OVERRIDES:
        if override.action is None or overrides[override.attribute] is None:
            continue
        if authorize_ws_action(scope, override.action)[0]:
            continue
        permitted[override.attribute] = None
        refused = refused or not override.sticky
    return permitted, refused


def _read_comparison(raw: Any, text: str, pictures: bool) -> tuple[Any, tuple[str, str] | None]:
    """The models a message goes to (``compare``), or the code and the words of the refusal."""
    from openprogram.runtime.conversation.comparison import ComparisonError
    from ..compare import parse_comparison
    try:
        return parse_comparison(raw, text, pictures=pictures), None
    except ComparisonError as exc:
        return None, (exc.code, Both.of(exc))


async def _parse_chat_command(ws, cmd: dict) -> _ChatRequest | None:
    """Read the composer's fields. ``None`` means the turn stops here."""
    from openprogram.interfaces.server.rbac import limited_access

    text = cmd.get("text", "").strip()
    session_id = cmd.get("session_id")
    from openprogram.runtime.conversation.turn_admission.turn_input import INPUT_TOO_LARGE, input_too_large
    too_large = input_too_large(text)
    if too_large:
        # Refused before anything is written; the composer keeps the text.
        await _send_chat_error(ws, session_id, INPUT_TOO_LARGE, too_large)
        return None
    agent_id = cmd.get("agent_id") or None
    # The Agent's configuration decides the tool set; a turn only narrows
    # it to a /skill's allowed-tools (later) or overlays web search.
    tools_flag = None
    raw_overrides = read_turn_overrides(cmd)
    for key, attr, detail in _STRICT_TURN_OVERRIDE_KEYS:
        if cmd.get(key) is not None and raw_overrides.get(attr) is None:
            await _send_chat_error(
                ws, session_id, "invalid_turn_override",
                tr(f"Invalid {key}: {detail}", f"{key} 参数无效：{detail}"),
                retry_query=text,
            )
            return None
    overrides, refused = _permitted_overrides(ws, raw_overrides)
    if refused:
        await _send_chat_error(
            ws, session_id, "permission_mode_forbidden",
            tr("Your access does not include choosing the permission mode. "
               "Send the message without one to use the conversation's.",
               "你的访问权限不允许选择权限模式。请不要指定权限模式再发送，这样会使用对话的权限模式。"),
            retry_query=text,
        )
        return None
    response_format = None
    if cmd.get("response_format") is not None:
        from openprogram.models.providers.structured_output import (
            StructuredOutputError,
            normalize_response_format,
        )
        try:
            response_format = normalize_response_format(cmd["response_format"])
        except StructuredOutputError as exc:
            await _send_chat_error(
                ws, session_id, exc.code, tr("Structured output request is invalid", "结构化输出的请求无效"),
                retry_query=text, issues=exc.issues,
            )
            return None
    raw_attachments = cmd.get("attachments") or None
    attachments = None
    if raw_attachments is not None and (not isinstance(raw_attachments, list) or len(raw_attachments) > 20):
        raise MessageRefused("attachment_refused", Both("A message takes a list of at most 20 files", "一条消息最多带 20 个文件"))
    if isinstance(raw_attachments, list) and raw_attachments:
        if any(not isinstance(a, dict) or not isinstance(a.get("data"), str)
               for a in raw_attachments):
            raise MessageRefused("attachment_refused", Both("An attachment has no content", "有一个附件没有内容"))
        attachments = raw_attachments
    recording_meta = None
    recording_images: list = []
    if cmd.get("recording") is not None:
        text, recording_meta, recording_images = await asyncio.to_thread(
            _with_recording, text, cmd.get("recording"))
    if not text and not attachments:
        # Answered, not dropped: the sender holds a pending bubble and a
        # running indicator that only a reply to its send releases.
        await _send_chat_error(ws, session_id, "empty_message",
                               tr("The message was empty, so nothing was sent.", "消息为空，没有发送任何内容。"))
        return None
    if not text and attachments:
        text = "(see attachment)"
    comparison = None
    if cmd.get("compare") is not None:
        # It looks up the models, which can load their catalogue.
        comparison, refused = await asyncio.to_thread(
            _read_comparison, cmd["compare"], text,
            bool(recording_images) or any(item.get("type") == "image" for item in attachments or ()))
        if refused is not None:
            await _send_chat_error(ws, session_id, *refused, retry_query=text)
            return None
    return _ChatRequest(
        cmd=cmd,
        text=text,
        session_id=session_id,
        agent_id=agent_id,
        tools_flag=tools_flag,
        **overrides,
        response_format=response_format,
        attachments=attachments,
        recording_meta=recording_meta,
        recording_images=recording_images,
        comparison=comparison,
        from_owner=not limited_access(getattr(ws, "scope", None)),
    )


async def _prepare_agent_and_environment(ws, req: _ChatRequest) -> bool:
    """Validate the Agent invocation and the environment pick.

    Returns ``False`` after sending the error frame that stops the turn.
    """
    cmd = req.cmd
    from ..agent_invocation import AgentInvocationError, prepare_agent_invocation
    try:
        # It reads the conversation's row under its lock: off the loop.
        req.agent_invocation = await asyncio.to_thread(prepare_agent_invocation, cmd)
    except AgentInvocationError as exc:
        await _send_chat_error(
            ws, req.session_id, exc.code, said(exc), retry_query=req.text,
        )
        return False
    if req.agent_invocation is not None:
        # A new Agent conversation starts from its configuration. Unrelated
        # composer defaults must not replace the Agent's effort or tools.
        req.thinking_effort = (
            req.agent_invocation["profile_snapshot"].get("thinking_effort") or None
        )
        req.tools_flag = None
        req.web_search_flag = None
    return True
