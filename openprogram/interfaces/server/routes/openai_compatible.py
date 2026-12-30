"""OpenAI-compatible endpoints: an OpenProgram Agent as a model for other tools.

``GET /v1/models`` lists the Agents; ``POST /v1/chat/completions`` runs one
Agent turn and answers in OpenAI's Chat Completions shape, whole or as
server-sent ``chat.completion.chunk`` events ending in ``data: [DONE]``.
Both sit on the Web server's port behind its owner authentication: the
caller sends the server's Web token as ``Authorization: Bearer``, exactly
as any other API client of the server does, and a refusal there comes back
in OpenAI's error shape (``auth_error_body``).

The request's ``model`` names the Agent. Each request starts a conversation
of that Agent, as Hermes Agent's and OpenClaw's endpoints do: the last user
message is the turn's input and the messages before it (instructions, earlier
user and assistant turns) are given to the turn as the caller's context
(:func:`turn_text`). A request that names an earlier conversation in the
``conversation_id`` extension field adds a turn to it instead, and only its
last user message is sent; every answer names its conversation in the same
field and in the ``X-OpenProgram-Conversation-Id`` header.

The turn is the conversation's normal turn (``owner_turn.start_owner_turn``):
it takes the conversation's branch, runs the Agent's own model, tools and
permission mode, is stored in the conversation and shows in the App while it
runs. No one is behind the request to answer an approval or a question, so it
is admitted non-interactive, as ``openprogram --print`` is: an operation that
would ask is refused at once. A streamed request whose client goes away
cancels its turn.
"""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
import difflib
import hashlib
import json
import logging
import math
import re
import threading
import time
import uuid
from typing import Any, AsyncIterator

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

_log = logging.getLogger(__name__)

#: The ``source`` of a turn this endpoint starts.
SOURCE = "api"

#: The extension field (request and answer) and header naming the conversation.
CONVERSATION_FIELD = "conversation_id"
CONVERSATION_HEADER = "X-OpenProgram-Conversation-Id"

_CONVERSATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_ROLES = frozenset({"system", "developer", "user", "assistant", "tool"})
_ROLE_LABELS = {"system": "Instructions", "developer": "Instructions",
                "user": "User", "assistant": "Assistant", "tool": "Tool result"}


class OpenAIError(Exception):
    """A request answered with OpenAI's error body."""

    def __init__(self, status: int, message: str, *, type_: str = "invalid_request_error",
                 code: str | None = None, param: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.type = type_
        self.code = code
        self.param = param

    def body(self) -> dict[str, Any]:
        return {"error": {"message": self.message, "type": self.type,
                          "param": self.param, "code": self.code}}

    def response(self, conversation_id: str | None = None) -> JSONResponse:
        headers = {CONVERSATION_HEADER: conversation_id} if conversation_id else None
        return JSONResponse(self.body(), status_code=self.status, headers=headers)


_AUTH_ERRORS = {
    "authentication_required": OpenAIError(
        401, "Missing or invalid API key. Send the OpenProgram Web token as "
             "'Authorization: Bearer <token>'.",
        type_="authentication_error", code="invalid_api_key"),
    "request_origin_rejected": OpenAIError(
        403, "The request's Host or Origin is not one this OpenProgram server accepts.",
        type_="permission_error", code="origin_rejected"),
}


def auth_error_body(error: str) -> bytes:
    """The body of an owner-authentication refusal of a ``/v1`` request."""
    refusal = _AUTH_ERRORS.get(error) or OpenAIError(
        400, error.replace("_", " "), code=error)
    return json.dumps(refusal.body(), separators=(",", ":")).encode("utf-8")


_RESPONSE_MAP_MAX = 4096
_RESPONSE_LOCK = threading.Lock()
_RESPONSE_CONVERSATIONS: OrderedDict[str, str] = OrderedDict()
_KV_ADAPTER_OVERRIDE: Any = None


def set_response_kv_adapter(adapter: Any | None) -> None:
    """Override the KVStateAdapter used for cross-worker /v1/responses state (tests)."""
    global _KV_ADAPTER_OVERRIDE
    _KV_ADAPTER_OVERRIDE = adapter


def _active_kv_adapter() -> Any | None:
    if _KV_ADAPTER_OVERRIDE is not None:
        return _KV_ADAPTER_OVERRIDE
    try:
        from openprogram.state.backend_adapter import (
            distributed_coordination_enabled,
            get_state_backend_adapter,
        )

        if distributed_coordination_enabled():
            return get_state_backend_adapter()
    except Exception:
        _log.debug("KVStateAdapter lookup skipped", exc_info=True)
    return None


def remember_response_conversation(response_id: str, conversation_id: str) -> None:
    """Remember ``response_id -> conversation_id`` for Responses API continuation."""
    if not response_id or not conversation_id:
        return
    with _RESPONSE_LOCK:
        _RESPONSE_CONVERSATIONS.pop(response_id, None)
        _RESPONSE_CONVERSATIONS[response_id] = conversation_id
        while len(_RESPONSE_CONVERSATIONS) > _RESPONSE_MAP_MAX:
            _RESPONSE_CONVERSATIONS.popitem(last=False)
    kv = _active_kv_adapter()
    if kv is not None:
        try:
            kv.set(
                "v1_responses",
                response_id,
                conversation_id.encode("utf-8"),
                ttl_s=86400.0,
            )
        except Exception:
            _log.debug("KV persist failed for response %s", response_id, exc_info=True)


def resolve_previous_response(previous_response_id: str) -> str | None:
    """Look up the conversation mapped to an earlier ``/v1/responses`` id."""
    key = str(previous_response_id or "")
    if not key:
        return None
    with _RESPONSE_LOCK:
        found = _RESPONSE_CONVERSATIONS.get(key)
    if found is not None:
        return found
    kv = _active_kv_adapter()
    if kv is not None:
        try:
            raw = kv.get("v1_responses", key)
            if raw is not None:
                conv_id = raw.decode("utf-8", errors="replace").strip()
                if conv_id:
                    with _RESPONSE_LOCK:
                        _RESPONSE_CONVERSATIONS.pop(key, None)
                        _RESPONSE_CONVERSATIONS[key] = conv_id
                        while len(_RESPONSE_CONVERSATIONS) > _RESPONSE_MAP_MAX:
                            _RESPONSE_CONVERSATIONS.popitem(last=False)
                    return conv_id
        except Exception:
            _log.debug("KV lookup failed for response %s", key, exc_info=True)
    return None


def _authorize_v1(request: Request, scope: str) -> JSONResponse | None:
    """Enforce RBAC ``scope`` when a non-owner scoped authority is attached."""
    from openprogram.state.authority import authority_has_scope

    authority = (request.scope.get("state") or {}).get("authority")
    if not isinstance(authority, dict) or not authority:
        return None
    if authority.get("speaker_kind") in {"api_key", "oidc", "saml"} or authority.get("authority_tier") != "owner":
        if not authority_has_scope(authority, scope):
            return OpenAIError(
                403,
                f"missing required scope: {scope}",
                type_="permission_error",
                code="insufficient_scope",
            ).response()
    return None


def _resolve_policy_model_for_target(requested_model: str) -> str:
    """Resolve an Agent ID to its configured provider/model ID when available."""
    try:
        from openprogram.runtime.agent_registry import manager

        spec = manager.get(requested_model)
    except Exception:
        spec = None
    if spec is not None:
        ref = getattr(spec, "model", None)
        model_name = str(getattr(ref, "id", "") or getattr(ref, "model", "") or "").strip()
        provider_name = str(getattr(ref, "provider", "") or "").strip()
        if model_name:
            if provider_name and "/" not in model_name:
                return f"{provider_name}/{model_name}"
            return model_name
    return requested_model


def _enforce_v1_model_policy(requested_model: Any, authority: Any) -> None:
    """Enforce Org->Workspace model allowlist for API gateway requests."""
    if not isinstance(requested_model, str) or not requested_model.strip():
        return
    if not isinstance(authority, dict):
        return
    from openprogram.models.providers.streaming.budget import (
        QuotaExceeded,
        enforce_org_model_policy,
    )

    effective_model = _resolve_policy_model_for_target(requested_model.strip())
    try:
        enforce_org_model_policy(
            effective_model,
            org_id=authority.get("org_id") if isinstance(authority.get("org_id"), str) else None,
            workspace_id=(
                authority.get("workspace_id")
                if isinstance(authority.get("workspace_id"), str)
                else None
            ),
        )
    except QuotaExceeded as exc:
        raise OpenAIError(
            403,
            str(exc),
            type_="policy_error",
            param="model",
            code=exc.reason_code,
        ) from exc


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------

_DATA_IMAGE_URI_RE = re.compile(
    r"^data:(image/(?:png|jpeg|jpg|webp|gif|heic|heif));base64,([A-Za-z0-9+/=\s]+)$",
    re.IGNORECASE,
)
_DATA_ANY_URI_RE = re.compile(
    r"^data:([a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+);base64,([A-Za-z0-9+/=\s]+)$",
    re.IGNORECASE,
)
_MAX_MULTIMODAL_BYTES = 25 * 1024 * 1024
_TEXT_FILE_MIMES = frozenset({
    "application/json",
    "application/jsonl",
    "application/x-ndjson",
    "application/xml",
    "application/javascript",
})


_ALLOWED_AUDIO_FORMATS = frozenset({"wav", "mp3", "ogg", "flac", "webm", "m4a", "aac", "pcm16"})


def _actor_workspace_id(authority: Any) -> str | None:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    if isinstance(authority, dict):
        ws = authority.get("workspace_id")
        if isinstance(ws, str) and ws.strip():
            return ws.strip()
        if authority.get("speaker_kind") in SCOPED_SPEAKER_KINDS and "*" not in (authority.get("scopes") or ()):
            return "default"
    return None


def _validate_external_media_url(url: str, *, param: str) -> str:
    from openprogram.host.security.url_policy import (
        URLPolicyError,
        URLTrustClass,
        evaluate_url,
        resolve_all,
    )

    try:
        decision = evaluate_url(
            "v1.multimodal",
            "GET",
            url,
            trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
            allowed_schemes=frozenset({"https", "http"}),
            allowed_methods=frozenset({"GET"}),
            resolver=resolve_all,
        )
        return decision.normalized_url
    except URLPolicyError as exc:
        raise OpenAIError(400, f"rejected image URL: {exc}", param=param) from exc


def _decode_b64_payload(raw_b64: str, *, param: str) -> tuple[bytes, str]:
    compact = re.sub(r"\s+", "", raw_b64)
    if not compact:
        raise OpenAIError(400, "base64 media payload must not be empty", param=param)
    try:
        raw = base64.b64decode(compact, validate=True)
    except Exception as exc:
        raise OpenAIError(400, "invalid base64 media payload", param=param) from exc
    if not raw or len(raw) > _MAX_MULTIMODAL_BYTES:
        raise OpenAIError(
            400,
            f"media payload size must be between 1 and {_MAX_MULTIMODAL_BYTES} bytes",
            param=param,
        )
    return raw, base64.b64encode(raw).decode("ascii")


def _parse_image_ref(
    url_or_data: Any,
    *,
    file_id: Any,
    param: str,
    workspace_id: str | None,
) -> tuple[str, dict[str, Any]]:
    if isinstance(file_id, str) and file_id.strip():
        from openprogram.state.api_files import get_api_file_store

        loaded = get_api_file_store().read_content(file_id.strip(), workspace_id=workspace_id)
        if loaded is None:
            raise OpenAIError(
                404,
                f"no file {file_id!r}",
                param=param,
                code="file_not_found",
            )
        meta, raw = loaded
        mime = str(meta.get("mime_type") or "")
        if not mime.startswith("image/"):
            raise OpenAIError(400, f"file {file_id!r} is not an image ({mime})", param=param)
        att = {"type": "image", "data": base64.b64encode(raw).decode("ascii"), "media_type": mime}
        return f"[Attached image: {meta['filename']}]", att

    if not isinstance(url_or_data, str) or not url_or_data.strip():
        raise OpenAIError(400, "image part requires a non-empty url or file_id", param=param)
    ref = url_or_data.strip()
    if ref.startswith("data:"):
        match = _DATA_IMAGE_URI_RE.fullmatch(ref)
        if match is None:
            raise OpenAIError(400, "malformed base64 image data URI", param=param)
        mime = match.group(1).lower()
        if mime == "image/jpg":
            mime = "image/jpeg"
        _raw, clean_b64 = _decode_b64_payload(match.group(2), param=param)
        return "", {"type": "image", "data": clean_b64, "media_type": mime}
    if ref.startswith(("https://", "http://")):
        safe_url = _validate_external_media_url(ref, param=param)
        return f"[Image URL: {safe_url}]", {"type": "image_url", "url": safe_url}
    raise OpenAIError(400, "unsupported image URL scheme", param=param)


def _parse_file_part(
    *,
    file_id: Any,
    file_data: Any,
    filename: Any,
    param: str,
    workspace_id: str | None,
) -> tuple[str, dict[str, Any] | None]:
    clean_name = str(filename or "").strip() or "attachment"
    if isinstance(file_id, str) and file_id.strip():
        from openprogram.state.api_files import get_api_file_store

        loaded = get_api_file_store().read_content(file_id.strip(), workspace_id=workspace_id)
        if loaded is None:
            raise OpenAIError(404, f"no file {file_id!r}", param=param, code="file_not_found")
        meta, raw = loaded
        clean_name = str(meta.get("filename") or clean_name)
        mime = str(meta.get("mime_type") or "application/octet-stream")
    elif isinstance(file_data, str) and file_data.strip():
        raw_str = file_data.strip()
        match = _DATA_ANY_URI_RE.fullmatch(raw_str)
        if match is not None:
            mime = match.group(1).lower()
            raw, _ = _decode_b64_payload(match.group(2), param=param)
        else:
            raw, _ = _decode_b64_payload(raw_str, param=param)
            mime = "application/pdf" if raw.startswith(b"%PDF-") else "application/octet-stream"
    else:
        raise OpenAIError(400, "file part requires file_id or file_data", param=param)

    if mime.startswith("image/"):
        b64 = base64.b64encode(raw).decode("ascii")
        return f"[Attached image: {clean_name}]", {"type": "image", "data": b64, "media_type": mime}
    if mime.startswith("text/") or mime in _TEXT_FILE_MIMES:
        try:
            text_body = raw[:262_144].decode("utf-8")
            return f"[Attached file {clean_name} ({mime})]:\n{text_body}", None
        except UnicodeDecodeError:
            pass
    b64 = base64.b64encode(raw).decode("ascii")
    return (
        f"[Attached document: {clean_name} ({mime}, {len(raw)} bytes)]",
        {"type": "document", "data": b64, "media_type": mime, "filename": clean_name},
    )


def extract_content_parts(
    content: Any,
    param: str,
    *,
    workspace_id: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Extract rendered text and structured multimodal attachments from message content."""
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise OpenAIError(400, "content must be a string or a list of content parts",
                          param=param)
    parts: list[str] = []
    attachments: list[dict[str, Any]] = []
    for index, part in enumerate(content):
        part_param = f"{param}[{index}]"
        if not isinstance(part, dict):
            raise OpenAIError(400, "content part must be an object", param=part_param)
        kind = part.get("type")
        if kind in ("text", "input_text"):
            text = part.get("text")
            if not isinstance(text, str):
                raise OpenAIError(400, "a text part needs a string 'text'",
                                  param=f"{part_param}.text")
            parts.append(text)
        elif kind == "image_url":
            img_obj = part.get("image_url")
            url_val = img_obj.get("url") if isinstance(img_obj, dict) else img_obj
            fid_val = img_obj.get("file_id") if isinstance(img_obj, dict) else part.get("file_id")
            note, att = _parse_image_ref(
                url_val, file_id=fid_val, param=part_param, workspace_id=workspace_id
            )
            if note:
                parts.append(note)
            attachments.append(att)
        elif kind == "input_image":
            note, att = _parse_image_ref(
                part.get("image_url"),
                file_id=part.get("file_id"),
                param=part_param,
                workspace_id=workspace_id,
            )
            if note:
                parts.append(note)
            attachments.append(att)
        elif kind == "file":
            fobj = part.get("file") if isinstance(part.get("file"), dict) else {}
            note, att = _parse_file_part(
                file_id=fobj.get("file_id", part.get("file_id")),
                file_data=fobj.get("file_data", part.get("file_data")),
                filename=fobj.get("filename", part.get("filename")),
                param=part_param,
                workspace_id=workspace_id,
            )
            if note:
                parts.append(note)
            if att is not None:
                attachments.append(att)
        elif kind == "input_file":
            note, att = _parse_file_part(
                file_id=part.get("file_id"),
                file_data=part.get("file_data"),
                filename=part.get("filename"),
                param=part_param,
                workspace_id=workspace_id,
            )
            if note:
                parts.append(note)
            if att is not None:
                attachments.append(att)
        elif kind == "input_audio":
            audio_obj = part.get("input_audio") if isinstance(part.get("input_audio"), dict) else {}
            raw_b64 = audio_obj.get("data")
            fmt = str(audio_obj.get("format") or "wav").strip().lower()
            if fmt not in _ALLOWED_AUDIO_FORMATS:
                raise OpenAIError(400, f"unsupported input_audio format {fmt!r}", param=part_param)
            if not isinstance(raw_b64, str):
                raise OpenAIError(400, "input_audio requires string base64 'data'", param=part_param)
            _, clean_b64 = _decode_b64_payload(raw_b64, param=part_param)
            attachments.append({"type": "audio", "data": clean_b64, "media_type": f"audio/{fmt}"})
            parts.append(f"[Attached audio: {fmt}]")
        else:
            raise OpenAIError(400, f"content part type {kind!r} is not supported", param=part_param)
    return "\n".join(parts), attachments


def _fit_images(attachments: list[dict[str, Any]], param: str) -> list[str]:
    """Put each inline image of ``attachments`` in the size the model sees, and
    say of a scaled one what its size was."""
    from openprogram.models.providers.shared.image_scaling import Unreadable, fit_attachment

    notes = []
    for index, attachment in enumerate(attachments):
        if attachment["type"] != "image":
            continue
        try:
            attachments[index], note = fit_attachment(attachment)
        except Unreadable as exc:
            raise OpenAIError(400, f"image cannot be read: {exc}", param=param) from exc
        if note:
            notes.append(f"[{note}]")
    return notes


def content_text(content: Any, param: str) -> str:
    """The text of one message's ``content``: a string or a list of content parts."""
    text, _ = extract_content_parts(content, param)
    return text


def turn_input_parts(
    messages: Any,
    *,
    continuing: bool,
    workspace_id: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Build turn prompt text and structured multimodal attachments for ``messages``."""
    if not isinstance(messages, list) or not messages:
        raise OpenAIError(400, "messages must be a non-empty list", param="messages")
    rendered: list[tuple[str, str, list[dict[str, Any]]]] = []
    for index, message in enumerate(messages):
        param = f"messages[{index}]"
        if not isinstance(message, dict):
            raise OpenAIError(400, "each message must be an object", param=param)
        role = message.get("role")
        if role not in _ROLES:
            raise OpenAIError(400, f"unknown message role {role!r}", param=f"{param}.role")
        text_part, msg_atts = extract_content_parts(
            message.get("content"), f"{param}.content", workspace_id=workspace_id
        )
        rendered.append((role, text_part, msg_atts))
    role, last, last_atts = rendered[-1]
    if role != "user":
        raise OpenAIError(400, "the last message must be the user's",
                          param=f"messages[{len(messages) - 1}].role")
    if not last.strip():
        if last_atts:
            last = "[Attached media]"
        else:
            raise OpenAIError(400, "the last user message has no text",
                              param=f"messages[{len(messages) - 1}].content")
    # Only the last message's images are sent; the client sends the earlier ones each time.
    last = "\n".join([last, *_fit_images(last_atts, f"messages[{len(messages) - 1}].content")])
    earlier = [(r, t) for r, t, _a in rendered[:-1] if t.strip()]
    if continuing or not earlier:
        return last, last_atts
    instructions = [t.strip() for r, t in earlier if r in ("system", "developer")]
    history = [f"{_ROLE_LABELS[r]}: {t.strip()}" for r, t in earlier
               if r not in ("system", "developer")]
    blocks: list[str] = []
    if instructions:
        blocks.append("Instructions from the application sending this message:\n"
                      + "\n\n".join(instructions))
    if history:
        blocks.append("The conversation so far in that application:\n"
                      + "\n\n".join(history))
    blocks.append("Current message:\n" + last)
    return "\n\n".join(blocks), last_atts


def turn_text(messages: Any, *, continuing: bool) -> str:
    """The turn's input text for ``messages``."""
    text, _ = turn_input_parts(messages, continuing=continuing)
    return text


def _append_structured_format_directive(text: str, text_format: Any) -> str:
    if not isinstance(text_format, dict):
        return text
    fmt_type = str(text_format.get("type") or "").strip().lower()
    if fmt_type == "json_object":
        return f"{text}\n\nRespond with a valid JSON object only."
    if fmt_type == "json_schema":
        schema = text_format.get("schema")
        schema_str = json.dumps(schema, ensure_ascii=False) if isinstance(schema, dict) else "{}"
        return (
            f"{text}\n\nRespond with valid JSON strictly conforming to this JSON Schema:\n"
            f"{schema_str}"
        )
    return text


def responses_input_parts(
    input_value: Any,
    *,
    instructions: Any = None,
    continuing: bool = False,
    text_format: Any = None,
    workspace_id: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Convert OpenAI Responses ``input`` + ``instructions`` into turn prompt text and attachments."""
    inst_parts: list[str] = []
    if isinstance(instructions, str) and instructions.strip():
        inst_parts.append(instructions.strip())
    if isinstance(input_value, str):
        if not input_value.strip():
            raise OpenAIError(400, "input must not be empty", param="input")
        base = input_value
        if inst_parts and not continuing:
            base = (
                "Instructions from the application sending this message:\n"
                + "\n\n".join(inst_parts)
                + "\n\nCurrent message:\n"
                + input_value
            )
        elif inst_parts and continuing:
            base = f"Instructions: {inst_parts[0]}\n\n{input_value}"
        return _append_structured_format_directive(base, text_format), []

    if isinstance(input_value, list) and input_value:
        messages: list[dict[str, Any]] = []
        for idx, item in enumerate(input_value):
            if not isinstance(item, dict):
                raise OpenAIError(400, "each input item must be an object", param=f"input[{idx}]")
            role = item.get("role") or "user"
            if "content" in item:
                content_val = item["content"]
            elif item.get("type") in {"input_text", "input_image", "input_file", "input_audio", "image_url", "file"}:
                content_val = [item]
            else:
                content_val = item.get("text", "")
            if (
                role == "user"
                and messages
                and messages[-1]["role"] == "user"
                and isinstance(messages[-1]["content"], list)
                and isinstance(content_val, list)
            ):
                messages[-1]["content"].extend(content_val)
            else:
                messages.append({"role": role, "content": list(content_val) if isinstance(content_val, list) else content_val})
        if inst_parts and not continuing:
            messages = [{"role": "system", "content": "\n\n".join(inst_parts)}, *messages]
        rendered, atts = turn_input_parts(messages, continuing=continuing, workspace_id=workspace_id)
        if inst_parts and continuing:
            rendered = f"Instructions: {inst_parts[0]}\n\n{rendered}"
        return _append_structured_format_directive(rendered, text_format), atts

    raise OpenAIError(400, "input must be a non-empty string or item list", param="input")


def responses_input_text(
    input_value: Any,
    *,
    instructions: Any = None,
    continuing: bool = False,
    text_format: Any = None,
) -> str:
    """Convert OpenAI Responses ``input`` + ``instructions`` into turn prompt text."""
    rendered, _ = responses_input_parts(
        input_value,
        instructions=instructions,
        continuing=continuing,
        text_format=text_format,
    )
    return rendered


def _agent_ids() -> list[str]:
    from openprogram.runtime.agent_registry import manager

    default = manager.get_default()
    ids = manager.list_ids()
    if default is not None and default.id in ids:
        ids = [default.id, *(i for i in ids if i != default.id)]
    return ids


def resolve_target(
    model: Any,
    conversation_id: Any,
    *,
    actor: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    """The Agent and, when the request continues one, the conversation."""
    if model is not None and not isinstance(model, str):
        raise OpenAIError(400, "model must be a string", param="model")
    model = (model or "").strip()
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not _CONVERSATION_ID.fullmatch(conversation_id):
            raise OpenAIError(400, "conversation_id is not a conversation id",
                              param=CONVERSATION_FIELD)
        from openprogram.runtime.context.session_database import default_db

        row = default_db().get_session(conversation_id)
        if not isinstance(row, dict):
            raise OpenAIError(404, f"no conversation {conversation_id!r}",
                              param=CONVERSATION_FIELD, code="conversation_not_found")
        if not _conversation_allowed_for_actor(conversation_id, row, actor):
            raise OpenAIError(
                403,
                f"conversation {conversation_id!r} does not belong to caller workspace",
                type_="permission_error",
                param=CONVERSATION_FIELD,
                code="conversation_forbidden",
            )
        agent_id = str(row.get("agent_id") or "")
        from openprogram.models.providers.streaming.bandit_router import is_auto_routing_alias

        if model and not is_auto_routing_alias(model) and model != agent_id:
            raise OpenAIError(400, f"conversation {conversation_id!r} belongs to the "
                                   f"Agent {agent_id!r}, not {model!r}", param="model")
        return agent_id, conversation_id
    if not model:
        raise OpenAIError(400, "model is required: name an Agent from GET /v1/models",
                          param="model")
    if model not in _agent_ids():
        raise OpenAIError(404, f"the model {model!r} does not exist; the models are "
                               "this server's Agents (GET /v1/models)",
                          param="model", code="model_not_found")
    return model, None


def _new_conversation(agent_id: str, *, authority: dict[str, Any] | None = None) -> str:
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    for _ in range(8):
        candidate = f"api_{uuid.uuid4().hex[:16]}"
        if db.get_session(candidate) is None:
            db.create_session(candidate, agent_id, title="", source=SOURCE)
            _remember_conversation_owner(candidate, authority)
            return candidate
    raise OpenAIError(500, "no conversation could be created", type_="api_error")


_CONVERSATION_OWNER_LOCK = threading.Lock()
_CONVERSATION_OWNERS: OrderedDict[str, tuple[str | None, str | None]] = OrderedDict()


def _remember_conversation_owner(
    session_id: str,
    authority: dict[str, Any] | None,
) -> None:
    if not session_id or not isinstance(authority, dict):
        return
    ws = authority.get("workspace_id") if isinstance(authority.get("workspace_id"), str) else None
    pid = authority.get("principal_id") if isinstance(authority.get("principal_id"), str) else None
    with _CONVERSATION_OWNER_LOCK:
        _CONVERSATION_OWNERS.pop(session_id, None)
        _CONVERSATION_OWNERS[session_id] = (ws, pid)
        while len(_CONVERSATION_OWNERS) > _RESPONSE_MAP_MAX:
            _CONVERSATION_OWNERS.popitem(last=False)
    kv = _active_kv_adapter()
    if kv is not None:
        try:
            payload = json.dumps(
                {"workspace_id": ws, "principal_id": pid},
                separators=(",", ":"),
            ).encode("utf-8")
            kv.set("v1_conv_owners", session_id, payload, ttl_s=86400.0)
        except Exception:
            _log.debug("KV owner persist failed for conversation %s", session_id, exc_info=True)


def _lookup_conversation_owner(conversation_id: str) -> tuple[str | None, str | None] | None:
    with _CONVERSATION_OWNER_LOCK:
        owner_meta = _CONVERSATION_OWNERS.get(conversation_id)
    if owner_meta is not None:
        return owner_meta
    kv = _active_kv_adapter()
    if kv is not None:
        try:
            raw = kv.get("v1_conv_owners", conversation_id)
            if raw is not None:
                data = json.loads(raw.decode("utf-8"))
                if isinstance(data, dict):
                    ws = data.get("workspace_id") if isinstance(data.get("workspace_id"), str) else None
                    pid = data.get("principal_id") if isinstance(data.get("principal_id"), str) else None
                    meta = (ws, pid)
                    with _CONVERSATION_OWNER_LOCK:
                        _CONVERSATION_OWNERS.pop(conversation_id, None)
                        _CONVERSATION_OWNERS[conversation_id] = meta
                        while len(_CONVERSATION_OWNERS) > _RESPONSE_MAP_MAX:
                            _CONVERSATION_OWNERS.popitem(last=False)
                    return meta
        except Exception:
            _log.debug("KV owner lookup failed for conversation %s", conversation_id, exc_info=True)
    return None


def _conversation_allowed_for_actor(
    conversation_id: str,
    row: dict[str, Any],
    actor: dict[str, Any] | None,
) -> bool:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    if not isinstance(actor, dict) or actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS:
        return True
    if "*" in (actor.get("scopes") or ()):
        return True
    actor_ws = actor.get("workspace_id")
    actor_pid = actor.get("principal_id")
    owner_meta = _lookup_conversation_owner(conversation_id)
    row_ws = row.get("workspace_id") or (owner_meta[0] if owner_meta else None)
    row_pid = row.get("principal_id") or (owner_meta[1] if owner_meta else None)
    if not row_ws and isinstance(actor_ws, str) and actor_ws:
        try:
            from openprogram.runtime.execution.projections.public import project_id_for_session

            row_ws = project_id_for_session(conversation_id)
        except Exception:
            row_ws = None
    if isinstance(actor_ws, str) and actor_ws:
        if row_ws:
            return row_ws == actor_ws
        if row_pid and actor_pid:
            return row_pid == actor_pid
        return False
    if row_pid and actor_pid:
        return row_pid == actor_pid
    return True


# ---------------------------------------------------------------------------
# Turn
# ---------------------------------------------------------------------------

def _turn_stream_event(
    frame: Any, session_id: str, own_ids: frozenset, *, stream_text: Any = None,
) -> tuple[str, Any] | None:
    """Extract typed stream delta (``text``, ``thinking``, or ``tool_call``) for one turn frame."""
    if not isinstance(frame, dict) or frame.get("type") != "chat_response":
        return None
    data = frame.get("data") or {}
    if (data.get("type") != "stream_event"
            or data.get("session_id") not in (None, session_id)
            or data.get("msg_id") not in own_ids):
        return None
    event = data.get("event") or {}
    etype = event.get("type")
    if etype == "text":
        if stream_text is not None:
            txt = stream_text.event(event)
        else:
            from openprogram.state.messages.reply_text import stream_text as _stream_text
            txt = _stream_text(event)
        return ("text", txt) if txt else None
    if etype == "retry" and stream_text is not None:
        tail = stream_text.event(event)
        return ("text", tail) if tail else None
    if etype in {"thinking", "reasoning"}:
        delta = event.get("thinking") or event.get("text") or event.get("delta")
        return ("thinking", delta) if isinstance(delta, str) and delta else None
    if etype in {"tool_call", "tool_use", "tool_start"}:
        call_id = str(event.get("id") or event.get("tool_call_id") or event.get("call_id") or "")
        name = str(event.get("name") or event.get("tool") or "")
        args = (
            event.get("arguments")
            if "arguments" in event
            else event.get("input", event.get("args", {}))
        )
        if name or call_id or args is not None:
            return ("tool_call", {"id": call_id, "name": name, "arguments": args})
    return None


def _text_delta(frame: Any, session_id: str, own_ids: frozenset) -> str | None:
    """The reply text a turn frame adds (with the blank line that opens a
    passage after a tool call), if it is one of this turn's own.

    A frame of another message in the same conversation (a sub-agent branch
    the turn started, say) is not this reply, as for a channel's bound reply
    (``bound_reply.BoundReply._observe``).
    """
    parsed = _turn_stream_event(frame, session_id, own_ids)
    if parsed is not None and parsed[0] == "text":
        return parsed[1]
    return None


class TurnRun:
    """One turn started for a request, read back on the request's event loop."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        # The turn's user message id; its reply is ``<id>_reply``.
        self.msg_id = uuid.uuid4().hex
        self.own_ids = frozenset({None, self.msg_id, f"{self.msg_id}_reply"})
        self.execution_id: str | None = None
        self.loop = asyncio.get_running_loop()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.done = False
        # The request has its answer or its client went: nothing reads on.
        self.left = False
        self.last_usage: dict[str, Any] = {}
        self.last_final_text: str = ""
        self.last_error: str | None = None
        from openprogram.state.messages.reply_text import StreamText
        self._stream_text = StreamText()

    def _put(self, item: tuple[str, Any]) -> None:
        if self.left:
            return
        try:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, item)
        except RuntimeError:
            # The request's event loop is gone: so is its reader.
            self.left = True

    def on_event(self, frame: dict) -> None:
        parsed = _turn_stream_event(
            frame, self.session_id, self.own_ids, stream_text=self._stream_text,
        )
        if parsed is not None:
            if parsed[0] == "tool_call" and (tail := self._stream_text.flush()):
                self._put(("text", tail))
            self._put(parsed)

    def on_done(self, result: Any) -> None:
        if tail := self._stream_text.flush():
            self._put(("text", tail))
        raw_usage = getattr(result, "usage", None)
        if isinstance(raw_usage, dict):
            self.last_usage = dict(raw_usage)
        raw_text = getattr(result, "final_text", None)
        if isinstance(raw_text, str):
            self.last_final_text = raw_text
        raw_err = getattr(result, "error_message", None)
        if isinstance(raw_err, str) and raw_err:
            self.last_error = raw_err
        self._put(("done", result))

    async def events(self) -> AsyncIterator[tuple[str, Any]]:
        while not self.done:
            kind, value = await self.queue.get()
            if kind == "done":
                self.done = True
            yield kind, value

    def leave(self) -> None:
        """The request is over; a turn still running lost its client and stops."""
        self.left = True
        if self.done or not self.execution_id:
            return
        execution_id = self.execution_id

        def stop() -> None:
            from openprogram.runtime.execution.run_control import cancel_execution_for_reason

            try:
                cancel_execution_for_reason(execution_id, "cancel.api_client_gone")
            except Exception:  # noqa: BLE001 - already ended
                _log.debug("API turn %s not cancelled", execution_id, exc_info=True)

        self.loop.run_in_executor(None, stop)


def _start(
    run: TurnRun,
    agent_id: str,
    text: str,
    authority: dict[str, Any],
    *,
    attachments: list[dict[str, Any]] | None = None,
    call_kind: str | None = None,
    cost_multiplier: float | None = None,
) -> str:
    from contextlib import nullcontext
    from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn
    from openprogram.runtime.execution.branch_holder import BranchTaken
    from openprogram.state.store.session.files.session_lock import SessionLockTimeout

    try:
        extra_kwargs: dict[str, Any] = {}
        if attachments:
            extra_kwargs["attachments"] = attachments
        if call_kind is not None or cost_multiplier is not None:
            from openprogram.models.usage.context import usage_scope

            ws = authority.get("workspace_id") if isinstance(authority.get("workspace_id"), str) else None
            org = authority.get("org_id") if isinstance(authority.get("org_id"), str) else None
            principal = authority.get("principal_id") if isinstance(authority.get("principal_id"), str) else None
            tenant = authority.get("tenant_id") if isinstance(authority.get("tenant_id"), str) else None
            scope_cm = usage_scope(
                call_kind=call_kind,
                cost_multiplier=cost_multiplier,
                org_id=org,
                workspace_id=ws,
                principal_id=principal,
                tenant_id=tenant,
            )
        else:
            scope_cm = nullcontext()
        with scope_cm:
            return start_owner_turn(
                run.session_id, agent_id, text, name="openai-compatible-turn",
                on_done=run.on_done, msg_id=run.msg_id,
                source=SOURCE, authority=authority, unattended=True, on_event=run.on_event,
                notify_on_pause=True,
                **extra_kwargs,
            )
    except BranchTaken as exc:
        raise OpenAIError(409, f"conversation {run.session_id!r} is already running a turn",
                          param=CONVERSATION_FIELD, code="conversation_busy") from exc
    except SessionLockTimeout as exc:
        # Nothing was admitted: the conversation was held (a long load or a
        # move), not running. The same request can be sent again.
        raise OpenAIError(503, f"conversation {run.session_id!r} is locked; try again",
                          type_="api_error", param=CONVERSATION_FIELD,
                          code="conversation_locked") from exc


def result_error(result: Any) -> OpenAIError | None:
    """The error a finished turn answers with, or ``None`` when it replied."""
    if result is None:
        return OpenAIError(500, "the turn ended without a result",
                           type_="api_error", code="turn_failed")
    if getattr(result, "_execution_safe_point_handoff", False):
        return OpenAIError(409, "the turn stopped to wait for an answer; continue it in OpenProgram",
                           type_="api_error", code="turn_waiting")
    if not getattr(result, "failed", False):
        return None
    message = str(result.error or result.error_reason or "the turn failed")
    reason = getattr(result, "error_reason", None)
    if reason == "rate_limit":
        return OpenAIError(429, message, type_="rate_limit_error", code="rate_limit_exceeded")
    if reason == "context":
        return OpenAIError(400, message, code="context_length_exceeded")
    return OpenAIError(502, message, type_="api_error", code=reason or "turn_failed")


def _usage_tokens(raw: Any, *names: str) -> int:
    for name in names:
        value = raw.get(name) if isinstance(raw, dict) else getattr(raw, name, None)
        if isinstance(value, (int, float)) and value:
            return int(value)
    return 0


def cache_usage(result: Any) -> dict[str, int]:
    """Return prompt-cache read/creation token counts from a turn result."""
    raw = getattr(result, "usage", None) or {}
    return {
        "cache_read_input_tokens": _usage_tokens(raw, "cache_read_tokens", "cache_read_input_tokens", "cache_read"),
        "cache_creation_input_tokens": _usage_tokens(raw, "cache_write_tokens", "cache_creation_input_tokens", "cache_write"),
    }


def usage(result: Any) -> dict[str, Any]:
    raw = getattr(result, "usage", None) or {}
    cu = cache_usage(result)
    prompt = (
        _usage_tokens(raw, "input_tokens", "input", "prompt_tokens")
        + cu["cache_read_input_tokens"]
        + cu["cache_creation_input_tokens"]
    )
    completion = _usage_tokens(raw, "output_tokens", "output", "completion_tokens")
    out: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if cu["cache_read_input_tokens"] > 0:
        out["prompt_tokens_details"] = {"cached_tokens": cu["cache_read_input_tokens"]}
    return out


def _sse(payload: Any, *, event: str | None = None) -> bytes:
    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    if event:
        return f"event: {event}\ndata: {data}\n\n".encode("utf-8")
    return f"data: {data}\n\n".encode("utf-8")


def _responses_payload(
    *,
    response_id: str,
    created: int,
    model: str,
    status: str,
    output_text: str,
    session_id: str,
    usage_dict: dict[str, Any] | None = None,
    cache_dict: dict[str, int] | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    extra_output_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    msg_id = f"msg_{response_id}"
    u = usage_dict or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    output: list[dict[str, Any]] = []
    if status == "completed":
        output.append(
            {
                "id": msg_id,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": output_text, "annotations": []}],
            }
        )
        if extra_output_items is not None:
            output.extend(extra_output_items)
        else:
            for idx, tc in enumerate(tool_calls or ()):
                call_id = str(tc.get("id") or f"call_{response_id}_{idx}")
                args_raw = tc.get("arguments", {})
                args_str = args_raw if isinstance(args_raw, str) else json.dumps(args_raw, ensure_ascii=False)
                output.append(
                    {
                        "id": f"fc_{call_id}",
                        "type": "function_call",
                        "call_id": call_id,
                        "name": str(tc.get("name") or "tool"),
                        "arguments": args_str,
                        "status": "completed",
                    }
                )
    usage_obj: dict[str, Any] = {
        "input_tokens": u["prompt_tokens"],
        "output_tokens": u["completion_tokens"],
        "total_tokens": u["total_tokens"],
    }
    cr = int((cache_dict or {}).get("cache_read_input_tokens") or 0)
    if cr > 0:
        usage_obj["input_tokens_details"] = {"cached_tokens": cr}
    return {
        "id": response_id,
        "object": "response",
        "created_at": created,
        "status": status,
        "model": model,
        "output": output,
        "output_text": output_text if status == "completed" else "",
        "usage": usage_obj,
        CONVERSATION_FIELD: session_id,
    }


def _record_dlp_anomaly(
    decision: Any,
    *,
    direction: str,
    authority: dict[str, Any] | None,
) -> None:
    if not getattr(decision, "matched", False):
        return
    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    actor_key = (
        auth.get("principal_id")
        if isinstance(auth.get("principal_id"), str) and auth.get("principal_id")
        else f"workspace:{ws}"
    )
    from openprogram.state.safeguards.dlp import get_anomaly_detector

    get_anomaly_detector().record_event(
        actor_key,
        kind=f"dlp.{direction}",
        dlp_hits=len(decision.findings),
    )


def _dlp_block_error(decision: Any, *, direction: str) -> OpenAIError:
    status = 400 if direction == "prompt_ingress" else 422
    return OpenAIError(
        status,
        getattr(decision, "reason", None) or "request blocked by DLP policy",
        type_="policy_error",
        code="dlp_blocked",
    )


def apply_v1_dlp(
    text: str,
    *,
    direction: str,
    authority: dict[str, Any] | None,
) -> tuple[str, OpenAIError | None]:
    """Enforce active tenant/org/global DLP policy on ``/v1/*`` prompt ingress or response egress."""
    if not text:
        return text, None
    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    org = auth.get("org_id") if isinstance(auth.get("org_id"), str) and auth.get("org_id") else None
    from openprogram.state.safeguards.dlp import get_dlp_engine

    engine = get_dlp_engine()
    if not engine.is_active(org_id=org, workspace_id=ws):
        return text, None
    decision = engine.inspect_text(
        text,
        direction=direction,
        org_id=org,
        workspace_id=ws,
        record_audit=True,
    )
    if decision.matched:
        _record_dlp_anomaly(decision, direction=direction, authority=auth)
    if decision.blocked:
        return "", _dlp_block_error(decision, direction=direction)
    return decision.sanitized_text, None


async def apply_v1_dlp_async(
    text: str,
    *,
    direction: str,
    authority: dict[str, Any] | None,
) -> tuple[str, OpenAIError | None]:
    if not text:
        return text, None
    return await asyncio.to_thread(
        apply_v1_dlp,
        text,
        direction=direction,
        authority=authority,
    )


async def apply_v1_guardrails_async(
    text: str,
    *,
    authority: dict[str, Any] | None,
    direction: str = "response_egress",
    trace_id: str | None = None,
) -> tuple[str, OpenAIError | None]:
    """Evaluate active workspace online guardrails on ``/v1/*`` outputs."""
    if not text:
        return text, None
    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    from openprogram.runtime.evals.live_hook import get_live_guardrail_registry

    report = await get_live_guardrail_registry().aevaluate_live(
        text,
        workspace_id=ws,
        direction=direction,
        trace_id=trace_id,
    )
    if report is None:
        return text, None
    if report.blocked:
        return "", OpenAIError(
            422,
            "response blocked by online guardrail policy",
            type_="policy_error",
            code="guardrail_blocked",
        )
    return report.sanitized_text or text, None


def new_v1_guardrail_stream_filter(
    *,
    direction: str = "response_egress",
    authority: dict[str, Any] | None = None,
    trace_id: str | None = None,
):
    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    from openprogram.runtime.evals.live_hook import (
        StreamingGuardrailFilter,
        get_live_guardrail_registry,
    )

    return StreamingGuardrailFilter(
        get_live_guardrail_registry(),
        workspace_id=ws,
        direction=direction,
        trace_id=trace_id,
    )


async def push_v1_guardrail_stream_async(
    gr_filter: Any,
    chunk: str,
) -> tuple[str, OpenAIError | None]:
    emit, report = await gr_filter.apush(chunk)
    if report is not None and report.blocked:
        return "", OpenAIError(
            422,
            "response blocked by online guardrail policy",
            type_="policy_error",
            code="guardrail_blocked",
        )
    return emit, None


async def finish_v1_guardrail_stream_async(
    gr_filter: Any,
) -> tuple[str, OpenAIError | None]:
    emit, report = await gr_filter.afinish()
    if report is not None and report.blocked:
        return "", OpenAIError(
            422,
            "response blocked by online guardrail policy",
            type_="policy_error",
            code="guardrail_blocked",
        )
    return emit, None


def _principal_scope_digest(authority: dict[str, Any] | None) -> str:
    auth = authority if isinstance(authority, dict) else {}
    scopes = sorted(str(s) for s in (auth.get("scopes") or ()) if isinstance(s, str))
    spec = {
        "principal_id": str(auth.get("principal_id") or ""),
        "role": str(auth.get("role") or ""),
        "project_id": str(auth.get("project_id") or ""),
        "tier": str(auth.get("authority_tier") or ""),
        "scopes": scopes,
    }
    return hashlib.sha256(
        json.dumps(spec, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]


def _v1_policy_epoch(workspace_id: str, org_id: str | None) -> str:
    parts: list[str] = []
    try:
        from openprogram.state.safeguards.dlp import get_dlp_engine

        dp = get_dlp_engine().get_policy(org_id=org_id, workspace_id=workspace_id)
        raw_pats = json.dumps(list(dp.custom_patterns or ()), ensure_ascii=False, sort_keys=True, default=str)
        pats_sig = hashlib.sha256(raw_pats.encode("utf-8")).hexdigest()[:12]
        parts.append(f"dlp:{int(bool(dp.enabled))}:{dp.mode}:{pats_sig}")
    except Exception:
        parts.append("dlp:0")
    try:
        from openprogram.runtime.evals.live_hook import get_live_guardrail_registry

        gp = get_live_guardrail_registry()._resolve_entry(workspace_id)
        if gp is not None:
            _pipe, gmode, grules = gp
            parts.append(f"gr:1:{gmode}:{sorted((grules or {}).items())}")
        else:
            parts.append("gr:0")
    except Exception:
        parts.append("gr:0")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]


def v1_extract_cache_context(
    body: dict[str, Any],
    *,
    attachments: Any = None,
    model: str = "",
    authority: dict[str, Any] | None = None,
) -> tuple[bool, float | None, dict[str, Any]]:
    """Compute cache bypass flag, safe temperature, and canonical extra_key fields."""
    if attachments:
        return True, None, {}
    if any(body.get(k) for k in ("tools", "tool_choice", "functions", "function_call")):
        return True, None, {}

    raw_temp = body.get("temperature")
    if isinstance(raw_temp, bool):
        return True, None, {}
    temp_val: float | None = None
    if isinstance(raw_temp, (int, float)):
        fval = float(raw_temp)
        if not math.isfinite(fval):
            return True, None, {}
        temp_val = fval

    extra: dict[str, Any] = {}
    for k in (
        "max_tokens",
        "max_output_tokens",
        "max_completion_tokens",
        "top_p",
        "top_k",
        "presence_penalty",
        "frequency_penalty",
        "logit_bias",
        "stop",
        "stop_sequences",
        "seed",
        "response_format",
        "text",
        "reasoning",
        "thinking",
    ):
        if k in body and body[k] is not None:
            extra[k] = body[k]
    if temp_val is not None:
        extra["temperature"] = temp_val

    try:
        from openprogram.runtime.context.prompt_assembly.rollout_port import resolve_active_prompt_variant

        ws = _actor_workspace_id(authority) or "default"
        sel = resolve_active_prompt_variant(model or "main", workspace_id=ws)
        if isinstance(sel, dict):
            extra["prompt_version"] = sel.get("version")
            extra["prompt_hash"] = sel.get("prompt_hash")
    except Exception:
        _log.debug("prompt rollout metadata lookup skipped during cache key build", exc_info=True)
    return False, temp_val, extra


def v1_payload_has_tool_calls(payload: dict[str, Any]) -> bool:
    for choice in payload.get("choices") or ():
        if isinstance(choice, dict):
            msg = choice.get("message")
            if isinstance(msg, dict) and msg.get("tool_calls"):
                return True
    for item in payload.get("output") or ():
        if isinstance(item, dict) and item.get("type") in {"function_call", "tool_use", "tool_call"}:
            return True
    for block in payload.get("content") or ():
        if isinstance(block, dict) and block.get("type") == "tool_use":
            return True
    return False


def v1_extract_unit_cost(payload: dict[str, Any]) -> float:
    u = payload.get("usage")
    if not isinstance(u, dict):
        return 0.0
    raw_cost = u.get("cost_usd")
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost > 0:
        return float(raw_cost)
    inp = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    out = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    if inp <= 0 and out <= 0:
        return 0.0
    return round((inp * 1e-6) + (out * 3e-6), 6)


async def v1_sanitize_cached_payload_async(
    endpoint: str,
    payload: dict[str, Any],
    *,
    authority: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], OpenAIError | None]:
    """Strip cross-user session/id fields, regenerate fresh IDs, and re-run egress DLP & guardrails."""
    out = json.loads(json.dumps(payload))
    out.pop("openprogram_conversation_id", None)
    out.pop(CONVERSATION_FIELD, None)
    now_ts = int(time.time())
    if endpoint == "/v1/chat/completions":
        out["id"] = f"chatcmpl-{uuid.uuid4().hex}"
        out["created"] = now_ts
        for choice in out.get("choices") or ():
            if isinstance(choice, dict) and isinstance(choice.get("message"), dict):
                msg = choice["message"]
                if isinstance(msg.get("content"), str) and msg["content"]:
                    clean, err = await apply_v1_dlp_async(
                        msg["content"], direction="response_egress", authority=authority
                    )
                    if err is not None:
                        return out, err
                    clean, gerr = await apply_v1_guardrails_async(
                        clean, authority=authority
                    )
                    if gerr is not None:
                        return out, gerr
                    msg["content"] = clean
    elif endpoint == "/v1/responses":
        out["id"] = f"resp_{uuid.uuid4().hex}"
        out["created_at"] = now_ts
        rebuilt_parts: list[str] = []
        for item in out.get("output") or ():
            if isinstance(item, dict) and isinstance(item.get("content"), list):
                for part in item["content"]:
                    if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"]:
                        clean, err = await apply_v1_dlp_async(
                            part["text"], direction="response_egress", authority=authority
                        )
                        if err is not None:
                            return out, err
                        clean, gerr = await apply_v1_guardrails_async(
                            clean, authority=authority
                        )
                        if gerr is not None:
                            return out, gerr
                        part["text"] = clean
                        rebuilt_parts.append(clean)
        if rebuilt_parts:
            out["output_text"] = "".join(rebuilt_parts)
        elif isinstance(out.get("output_text"), str) and out["output_text"]:
            clean_ot, err = await apply_v1_dlp_async(
                out["output_text"], direction="response_egress", authority=authority
            )
            if err is not None:
                return out, err
            clean_ot, gerr = await apply_v1_guardrails_async(
                clean_ot, authority=authority
            )
            if gerr is not None:
                return out, gerr
            out["output_text"] = clean_ot
    elif endpoint == "/v1/messages":
        out["id"] = f"msg_{uuid.uuid4().hex}"
        for block in out.get("content") or ():
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and isinstance(block.get("text"), str) and block["text"]:
                clean, err = await apply_v1_dlp_async(
                    block["text"], direction="response_egress", authority=authority
                )
                if err is not None:
                    return out, err
                clean, gerr = await apply_v1_guardrails_async(
                    clean, authority=authority
                )
                if gerr is not None:
                    return out, gerr
                block["text"] = clean
            elif btype == "thinking" and isinstance(block.get("thinking"), str) and block["thinking"]:
                clean_th, err = await apply_v1_dlp_async(
                    block["thinking"], direction="response_egress", authority=authority
                )
                if err is not None:
                    return out, err
                clean_th, gerr = await apply_v1_guardrails_async(
                    clean_th, authority=authority
                )
                if gerr is not None:
                    return out, gerr
                block["thinking"] = clean_th
    return out, None


def v1_evaluate_budget_action(
    authority: dict[str, Any] | None,
    model: str | None,
) -> tuple[dict[str, str], OpenAIError | None]:
    """Evaluate tenant soft/hard budget via SpendCircuitBreaker and emit gateway headers."""
    from openprogram.models.providers.streaming.budget import get_spend_circuit_breaker

    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    org = auth.get("org_id") if isinstance(auth.get("org_id"), str) and auth.get("org_id") else None
    proj = auth.get("project_id") if isinstance(auth.get("project_id"), str) and auth.get("project_id") else None
    decision = get_spend_circuit_breaker().evaluate_budget_action(
        tenant_id=ws,
        org_id=org,
        project_id=proj,
        model=model,
    )
    act = str(decision.get("action") or "allow")
    if act == "block":
        return {}, OpenAIError(
            429,
            f"Budget cap reached ({decision.get('reason') or 'hard_budget_exceeded'})",
            type_="rate_limit_error",
            code="budget_exhausted",
        )
    headers: dict[str, str] = {"X-OpenProgram-Budget-Action": act}
    if decision.get("remaining_usd") is not None:
        headers["X-OpenProgram-Budget-Remaining-USD"] = f"{float(decision['remaining_usd']):.6f}"
    if act == "downgrade" and decision.get("target_model"):
        headers["X-OpenProgram-Target-Model"] = str(decision["target_model"])
    return headers, None


_SHADOW_LOCK = threading.Lock()
_SHADOW_TASKS: set[asyncio.Task[Any]] = set()
_MAX_SHADOW_TASKS = 64


def v1_resolve_routing_plan(
    authority: dict[str, Any] | None,
    requested_model: str,
    *,
    is_shadow: bool = False,
    sticky_key: str | None = None,
) -> tuple[str, dict[str, Any], dict[str, str], OpenAIError | None]:
    """Resolve effective model (soft-budget downgrade), routing policy & shadow mirror target."""
    budget_headers, budget_err = v1_evaluate_budget_action(authority, requested_model)
    if budget_err is not None:
        return requested_model, {}, {}, budget_err

    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    b_act = budget_headers.get("X-OpenProgram-Budget-Action", "allow")
    b_target = budget_headers.get("X-OpenProgram-Target-Model")
    try:
        from openprogram.models.providers.streaming.routing_policy import get_gateway_routing_policy_store

        plan = get_gateway_routing_policy_store().resolve_effective_route(
            ws,
            requested_model,
            budget_decision={"action": b_act, "target_model": b_target},
            allow_shadow=not is_shadow,
            sticky_key=sticky_key,
        )
    except Exception:
        plan = {
            "workspace_id": ws,
            "requested_model": requested_model,
            "effective_model": b_target if (b_act == "downgrade" and b_target) else requested_model,
            "downgraded": bool(b_act == "downgrade" and b_target and b_target != requested_model),
            "fallback_chain": [],
            "hedge_spec": None,
            "shadow_target": None,
        }

    eff_model = requested_model
    cand = str(plan.get("effective_model") or "").strip()
    if cand and cand != requested_model:
        try:
            resolved_id, _ = resolve_target(cand, None, actor=auth)
            _enforce_v1_model_policy(resolved_id, auth)
            eff_model = resolved_id
            budget_headers["X-OpenProgram-Budget-Action"] = "downgrade"
            budget_headers["X-OpenProgram-Target-Model"] = eff_model
            budget_headers["X-OpenProgram-Effective-Model"] = eff_model
            plan["effective_model"] = eff_model
            plan["downgraded"] = True
        except Exception:
            plan["effective_model"] = requested_model
            plan["downgraded"] = False
            budget_headers.pop("X-OpenProgram-Target-Model", None)
            budget_headers.pop("X-OpenProgram-Effective-Model", None)
            if budget_headers.get("X-OpenProgram-Budget-Action") == "downgrade":
                budget_headers["X-OpenProgram-Budget-Action"] = "warn"
    elif b_act == "downgrade" and b_target:
        budget_headers["X-OpenProgram-Effective-Model"] = eff_model

    return eff_model, plan, budget_headers, None


async def v1_resolve_routing_plan_async(
    authority: dict[str, Any] | None,
    requested_model: str,
    *,
    is_shadow: bool = False,
    sticky_key: str | None = None,
) -> tuple[str, dict[str, Any], dict[str, str], OpenAIError | None]:
    return await asyncio.to_thread(
        v1_resolve_routing_plan,
        authority,
        requested_model,
        is_shadow=is_shadow,
        sticky_key=sticky_key,
    )


def _v1_rate_limit_tenant(authority: dict[str, Any] | None) -> str:
    auth = authority if isinstance(authority, dict) else {}
    for key in ("org_id", "workspace_id", "principal_id"):
        val = auth.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "default"


def _v1_extract_total_tokens(usage_obj: Any) -> int:
    if not isinstance(usage_obj, dict):
        return 0
    explicit = usage_obj.get("total_tokens")
    if isinstance(explicit, int) and not isinstance(explicit, bool) and explicit > 0:
        return explicit
    return max(
        0,
        sum(
            int(usage_obj.get(k) or 0)
            for k in ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens")
            if isinstance(usage_obj.get(k), int) and not isinstance(usage_obj.get(k), bool)
        ),
    )


async def v1_reserve_tpm_budget_async(
    authority: dict[str, Any] | None,
    prompt_text: str,
    *,
    max_tokens_hint: Any = 512,
) -> tuple[int, OpenAIError | None]:
    """Pre-flight cluster TPM budget reservation before starting an upstream LLM turn."""
    from openprogram.interfaces.server.rate_limit import get_default_rate_limiter

    limiter = get_default_rate_limiter()
    tenant = _v1_rate_limit_tenant(authority)
    hint = 512
    if isinstance(max_tokens_hint, int) and not isinstance(max_tokens_hint, bool) and max_tokens_hint > 0:
        hint = min(16_384, max_tokens_hint)
    est = max(1, (len(prompt_text) // 4) + hint)
    verdict = await asyncio.to_thread(limiter.reserve_tpm_budget, tenant, est)
    if verdict.limit <= 0:
        return 0, None
    if not verdict.allowed:
        return 0, OpenAIError(
            429,
            f"TPM quota exceeded ({verdict.reason or 'tpm_exceeded'})",
            type_="rate_limit_error",
            code="rate_limit_exceeded",
        )
    return est, None


async def v1_settle_tpm_budget_async(
    authority: dict[str, Any] | None,
    reserved_tokens: int,
    actual_tokens: int = 0,
) -> None:
    """Reconcile a prior ``v1_reserve_tpm_budget_async`` reservation cleanly."""
    if reserved_tokens <= 0:
        return
    from openprogram.interfaces.server.rate_limit import (
        forward_usage_to_default_limiter,
        get_default_rate_limiter,
    )

    eff_actual = max(0, int(actual_tokens))
    if eff_actual > 0:
        try:
            from openprogram.operations.telemetry.metrics_export import _usage_observers

            if forward_usage_to_default_limiter in _usage_observers:
                # Usage observer already recorded actual tokens; cancel only temporary hold.
                eff_actual = 0
        except Exception:
            _log.debug("usage observer inspection skipped during TPM settle", exc_info=True)
    limiter = get_default_rate_limiter()
    tenant = _v1_rate_limit_tenant(authority)
    await asyncio.to_thread(limiter.settle_tpm_budget, tenant, reserved_tokens, eff_actual)


def _extract_chunk_total_tokens(item: Any) -> int:
    if isinstance(item, (bytes, str)):
        raw_s = item.decode("utf-8", errors="ignore") if isinstance(item, bytes) else item
        for line in raw_s.splitlines():
            clean = line.strip()
            if clean.startswith("data:"):
                clean = clean[5:].strip()
            if not clean or clean == "[DONE]" or "usage" not in clean:
                continue
            try:
                doc = json.loads(clean)
            except ValueError:
                continue
            if isinstance(doc, dict) and isinstance(doc.get("usage"), dict):
                u = doc["usage"]
                tot = u.get("total_tokens")
                if isinstance(tot, int) and tot > 0:
                    return tot
                in_t = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
                out_t = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
                if (in_t + out_t) > 0:
                    return in_t + out_t
    return 0


async def v1_with_tpm_settlement_stream(
    chunk_iter: AsyncIterator[Any],
    *,
    authority: dict[str, Any] | None,
    reserved_tokens: int,
) -> AsyncIterator[Any]:
    """Ensure streaming SSE routes always settle pre-flight TPM reservations on finish or cancel."""
    settled = False
    observed_tokens = 0
    try:
        async for item in chunk_iter:
            tok = _extract_chunk_total_tokens(item)
            if tok > observed_tokens:
                observed_tokens = tok
            yield item
    finally:
        if reserved_tokens > 0 and not settled:
            settled = True
            await asyncio.shield(
                v1_settle_tpm_budget_async(authority, reserved_tokens, observed_tokens)
            )


def is_auto_routing_model(model: Any) -> bool:
    from openprogram.models.providers.streaming.bandit_router import is_auto_routing_alias

    return is_auto_routing_alias(model)


def _extract_v1_response_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            return msg["content"]
    if isinstance(payload.get("output_text"), str) and payload["output_text"]:
        return payload["output_text"]
    content = payload.get("content")
    if isinstance(content, list):
        parts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if parts:
            return "\n".join(p for p in parts if p)
    return ""


async def v1_resolve_auto_cascade_async(
    *,
    authority: dict[str, Any] | None,
    requested_model: str,
    endpoint: str,
    prompt_text: str,
    tools_count: int = 0,
    has_structured_output: bool = False,
    attachments_count: int = 0,
    conversation_turns: int = 1,
) -> tuple[str, Any, dict[str, str]]:
    """Select an eligible model & escalation chain using BanditModelRouter."""
    from openprogram.models.providers.streaming.bandit_router import get_bandit_model_router

    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    org = auth.get("org_id") if isinstance(auth.get("org_id"), str) and auth.get("org_id") else None

    def _resolve() -> tuple[str, Any, dict[str, str]]:
        avail = sorted(_agent_ids())

        def _allow(cand: str) -> bool:
            try:
                resolved, _ = resolve_target(cand, None, actor=auth)
                _enforce_v1_model_policy(resolved, auth)
                return True
            except Exception:
                return False

        dec = get_bandit_model_router().select_route(
            workspace_id=ws,
            prompt_text=prompt_text,
            requested_model=requested_model,
            endpoint=endpoint,
            org_id=org,
            tools_count=tools_count,
            has_structured_output=has_structured_output,
            attachments_count=attachments_count,
            conversation_turns=conversation_turns,
            available_models=avail,
            allow_model_fn=_allow,
        )
        if dec is None:
            raise OpenAIError(
                400,
                f"no eligible model available for auto-routing ({requested_model!r})",
                param="model",
                code="auto_routing_unavailable",
            )
        resolved_agent, _ = resolve_target(dec.selected_arm.model, None, actor=auth)
        _enforce_v1_model_policy(resolved_agent, auth)
        return resolved_agent, dec, dec.routing_headers()

    return await asyncio.to_thread(_resolve)


async def v1_record_cascade_outcome_async(
    decision: Any,
    *,
    final_arm: Any = None,
    escalated: bool = False,
    escalation_reason: str = "",
    draft_confidence: float | None = None,
    actual_cost_usd: float = 0.0,
    latency_ms: float = 0.0,
    quality_score: float = 1.0,
) -> None:
    if decision is None:
        return
    from openprogram.models.providers.streaming.bandit_router import get_bandit_model_router

    try:
        await asyncio.to_thread(
            get_bandit_model_router().record_outcome,
            decision,
            final_arm=final_arm,
            escalated=escalated,
            escalation_reason=escalation_reason,
            draft_confidence=draft_confidence,
            actual_cost_usd=actual_cost_usd,
            latency_ms=latency_ms,
            quality_score=quality_score,
        )
    except Exception:
        _log.debug("cascade outcome record failed", exc_info=True)


def v1_sync_cascade_budget_downgrade(
    cascade_decision: Any,
    cascade_headers: dict[str, str],
    agent_id: str,
    route_plan: dict[str, Any],
    budget_headers: dict[str, str],
) -> bool:
    """Sync soft-budget downgrade into cascade headers and forbid re-escalation above cap."""
    if cascade_decision is None:
        return True
    if route_plan.get("downgraded") or budget_headers.get("X-OpenProgram-Budget-Action") == "downgrade":
        if agent_id != cascade_decision.selected_arm.model:
            cascade_headers["X-OpenProgram-Routing-Model"] = agent_id
        cascade_headers["X-OpenProgram-Routing-Budget-Downgraded"] = "1"
        return False
    return True


async def v1_with_cascade_outcome_stream(
    inner: Any,
    *,
    decision: Any,
    run: TurnRun,
    t0: float,
) -> Any:
    stream_aborted = False
    try:
        async for chunk in inner:
            if isinstance(chunk, (bytes, bytearray)):
                text_chunk = chunk.decode("utf-8", errors="ignore")
            else:
                text_chunk = str(chunk or "")
            if (
                "dlp_blocked" in text_chunk
                or "guardrail_blocked" in text_chunk
                or "response.failed" in text_chunk
                or "event: error" in text_chunk
            ):
                stream_aborted = True
            yield chunk
    finally:
        if decision is not None:
            lat_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
            ucost = v1_extract_unit_cost({"usage": run.last_usage})
            if ucost == 0.0 and decision.selected_arm.unit_cost_per_1k > 0.0:
                ucost = (max(1, decision.est_tokens) / 1000.0) * decision.selected_arm.unit_cost_per_1k
            ok = (not bool(run.last_error)) and (not stream_aborted)
            await v1_record_cascade_outcome_async(
                decision,
                final_arm=decision.selected_arm,
                escalated=False,
                escalation_reason="",
                draft_confidence=1.0 if ok else 0.0,
                actual_cost_usd=ucost,
                latency_ms=lat_ms,
                quality_score=0.90 if ok else 0.0,
            )


async def v1_execute_non_streaming_with_cascade(
    *,
    cascade_decision: Any,
    initial_agent_id: str,
    initial_run: TurnRun,
    authority: dict[str, Any],
    prompt_text: str,
    attachments: Any,
    expect_json: bool,
    make_response: Any,
    allow_escalation: bool = True,
) -> tuple[JSONResponse, str, dict[str, Any] | None, str, dict[str, str]]:
    """Run draft turn and escalate sequentially through stronger arms when draft fails verification."""
    if cascade_decision is None:
        try:
            resp = await make_response(initial_run, initial_agent_id)
            return resp, initial_agent_id, initial_run.last_usage, initial_run.last_final_text, {}
        finally:
            initial_run.leave()

    from openprogram.models.providers.streaming.cascade_executor import verify_draft_response
    from openprogram.state.store.session.conversation_work import run_for_conversation

    t0 = time.monotonic()
    cur_run = initial_run
    cur_agent = initial_agent_id
    cur_arm = cascade_decision.selected_arm
    total_cost = 0.0
    escalated = False
    esc_reason = ""
    draft_conf: float | None = None

    async def _run_once(run_obj: TurnRun, ag: str, arm_obj: Any) -> tuple[JSONResponse, str, Any, str, float]:
        nonlocal total_cost
        try:
            r = await make_response(run_obj, ag)
            l_text = str(run_obj.last_final_text or "")
            l_usage = run_obj.last_usage
            if not l_text and r.status_code == 200:
                try:
                    l_text = _extract_v1_response_text(json.loads(r.body.decode("utf-8")))
                except (ValueError, UnicodeDecodeError):
                    pass
            uc = v1_extract_unit_cost({"usage": l_usage})
            if uc == 0.0 and getattr(arm_obj, "unit_cost_per_1k", 0.0) > 0.0:
                uc = (max(1, cascade_decision.est_tokens) / 1000.0) * arm_obj.unit_cost_per_1k
            total_cost += uc
            return r, l_text, l_usage, l_text, uc
        finally:
            run_obj.leave()

    cur_resp, cur_text, cur_usage, _, _ = await _run_once(cur_run, cur_agent, cur_arm)
    ver = verify_draft_response(
        cur_text,
        complexity=cascade_decision.complexity,
        ok=(cur_resp.status_code == 200),
        expect_json=expect_json,
        threshold=cascade_decision.confidence_threshold,
    )
    draft_conf = ver.confidence

    esc_candidates = (
        list(cascade_decision.escalation_chain[: max(0, cascade_decision.max_cascades - 1)])
        if allow_escalation
        else []
    )
    for idx, esc_arm in enumerate(esc_candidates):
        if ver.passed:
            break
        try:
            esc_agent, _ = resolve_target(esc_arm.model, None, actor=authority)
            _enforce_v1_model_policy(esc_agent, authority)
            _bh, b_err = await asyncio.to_thread(v1_evaluate_budget_action, authority, esc_agent)
            if b_err is not None or _bh.get("X-OpenProgram-Budget-Action") == "downgrade":
                break
            esc_session = await asyncio.to_thread(lambda ea=esc_agent: _new_conversation(ea, authority=authority))
            esc_run = TurnRun(esc_session)
            esc_run.execution_id = await run_for_conversation(
                esc_session,
                lambda r, a, t, auth: _start(r, a, t, auth, attachments=attachments or None),
                esc_run,
                esc_agent,
                prompt_text,
                authority,
            )
        except Exception:
            _log.debug("cascade escalation target %s skipped", esc_arm.model, exc_info=True)
            continue

        escalated = True
        esc_reason = esc_reason or ver.reason
        cur_arm = esc_arm
        cur_agent = esc_agent
        cur_resp, cur_text, cur_usage, _, _ = await _run_once(esc_run, esc_agent, esc_arm)
        ver = verify_draft_response(
            cur_text,
            complexity=cascade_decision.complexity,
            ok=(cur_resp.status_code == 200),
            expect_json=expect_json,
            threshold=cascade_decision.confidence_threshold,
        )
        if ver.passed or idx == len(esc_candidates) - 1:
            break

    lat_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
    baseline_cost = max(
        0.0,
        (max(1, cascade_decision.est_tokens) / 1000.0) * cascade_decision.frontier_baseline_cost_per_1k,
    )
    cost_saved = max(0.0, baseline_cost - total_cost)
    final_q = ver.confidence if cur_resp.status_code == 200 else 0.0
    await v1_record_cascade_outcome_async(
        cascade_decision,
        final_arm=cur_arm,
        escalated=escalated,
        escalation_reason=esc_reason,
        draft_confidence=draft_conf,
        actual_cost_usd=total_cost,
        latency_ms=lat_ms,
        quality_score=final_q,
    )
    r_headers = cascade_decision.routing_headers(
        final_model=cur_agent if not allow_escalation else cur_arm.model,
        escalated=escalated,
        cost_saved_usd=cost_saved,
    )
    if not allow_escalation:
        r_headers["X-OpenProgram-Routing-Budget-Downgraded"] = "1"
    for hk, hv in r_headers.items():
        cur_resp.headers[hk] = hv
    return cur_resp, cur_agent, cur_usage, cur_text, r_headers


def v1_is_shadow_request(request: Request, authority: dict[str, Any] | None) -> bool:
    if isinstance(authority, dict) and authority.get("shadow_mirror"):
        return True
    if not request.headers.get("x-openprogram-shadow-origin"):
        return False
    from openprogram.state.authority import authority_has_scope, is_scoped_principal

    if not is_scoped_principal(authority):
        return True
    return authority_has_scope(authority, "routing:manage") or authority_has_scope(
        authority, "analytics:write"
    )


def v1_schedule_shadow_mirror(
    *,
    authority: dict[str, Any] | None,
    primary_model: str,
    shadow_model: str,
    prompt_text: str,
    primary_text: str = "",
    attachments: Any = None,
) -> asyncio.Task[Any] | None:
    """Spawn a bounded fire-and-forget shadow turn and record text-diff & latency comparison."""
    auth = dict(authority) if isinstance(authority, dict) else {}
    auth["interaction"] = "non-interactive"
    auth["shadow_mirror"] = True
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None

    async def _run_shadow() -> None:
        from openprogram.models.providers.streaming.routing_policy import get_gateway_routing_policy_store
        from openprogram.state.store.session.conversation_work import run_for_conversation

        t0 = time.monotonic()
        shadow_run: TurnRun | None = None
        ok = False
        err_msg: str | None = None
        shadow_text = ""
        try:
            _bh, b_err = await asyncio.to_thread(v1_evaluate_budget_action, auth, shadow_model)
            if b_err is not None:
                err_msg = f"shadow_budget_blocked:{b_err.code}"
                raise RuntimeError(err_msg)
            target_agent, _ = resolve_target(shadow_model, None, actor=auth)
            _enforce_v1_model_policy(target_agent, auth)
            session_id = await asyncio.to_thread(lambda: _new_conversation(target_agent, authority=auth))
            shadow_run = TurnRun(session_id)
            shadow_run.execution_id = await run_for_conversation(
                session_id,
                lambda r, a, t, a_ctx: _start(r, a, t, a_ctx, attachments=attachments or None),
                shadow_run,
                target_agent,
                prompt_text,
                auth,
            )

            async def _drain() -> None:
                nonlocal shadow_text, err_msg, ok
                assert shadow_run is not None
                async for kind, value in shadow_run.events():
                    if kind == "done":
                        result = value
                        shadow_text = str(getattr(result, "final_text", "") or shadow_run.last_final_text or "")
                        err_msg = getattr(result, "error_message", None) or shadow_run.last_error
                        ok = not bool(err_msg)
                        break

            await asyncio.wait_for(_drain(), timeout=30.0)
        except Exception as exc:
            ok = False
            err_msg = f"{type(exc).__name__}: {exc}"
        finally:
            if shadow_run is not None:
                shadow_run.leave()
        latency_ms = (time.monotonic() - t0) * 1000.0
        diff_ratio = (
            difflib.SequenceMatcher(None, (primary_text or "")[:4000], shadow_text[:4000]).ratio()
            if ok
            else None
        )
        try:
            await asyncio.to_thread(
                get_gateway_routing_policy_store().record_shadow_result,
                workspace_id=ws,
                primary_model=primary_model,
                shadow_model=shadow_model,
                ok=ok,
                latency_ms=latency_ms,
                diff_ratio=diff_ratio,
                error=err_msg,
            )
        except Exception:
            _log.debug("shadow result record failed", exc_info=True)

    def _on_done(t: asyncio.Task[Any]) -> None:
        with _SHADOW_LOCK:
            _SHADOW_TASKS.discard(t)

    with _SHADOW_LOCK:
        if len(_SHADOW_TASKS) >= _MAX_SHADOW_TASKS:
            return None
        task = loop.create_task(_run_shadow(), name=f"v1-shadow-{shadow_model}")
        _SHADOW_TASKS.add(task)
        task.add_done_callback(_on_done)
        return task


async def lookup_v1_response_cache_async(
    *,
    endpoint: str,
    model: str,
    prompt_text: str,
    authority: dict[str, Any] | None,
    temperature: float | None = None,
    cache_control: str | None = None,
    extra_key: dict[str, Any] | None = None,
):
    from openprogram.models.providers.streaming.response_cache import get_gateway_response_cache

    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    org = auth.get("org_id") if isinstance(auth.get("org_id"), str) and auth.get("org_id") else None
    cache = get_gateway_response_cache()
    p_scope = _principal_scope_digest(auth)
    p_epoch = await asyncio.to_thread(_v1_policy_epoch, ws, org)
    return await asyncio.to_thread(
        cache.lookup,
        workspace_id=ws,
        org_id=org,
        endpoint=endpoint,
        model=model,
        prompt_text=prompt_text,
        temperature=temperature,
        cache_control=cache_control,
        extra_key=extra_key,
        principal_scope=p_scope,
        policy_epoch=p_epoch,
    )


async def store_v1_response_cache_async(
    *,
    endpoint: str,
    model: str,
    prompt_text: str,
    payload: dict[str, Any],
    authority: dict[str, Any] | None,
    temperature: float | None = None,
    cache_control: str | None = None,
    extra_key: dict[str, Any] | None = None,
    unit_cost_usd: float = 0.0,
) -> str | None:
    if v1_payload_has_tool_calls(payload):
        return None
    from openprogram.models.providers.streaming.response_cache import get_gateway_response_cache

    sanitized_store = json.loads(json.dumps(payload))
    sanitized_store.pop("openprogram_conversation_id", None)
    sanitized_store.pop(CONVERSATION_FIELD, None)
    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    org = auth.get("org_id") if isinstance(auth.get("org_id"), str) and auth.get("org_id") else None
    cache = get_gateway_response_cache()
    p_scope = _principal_scope_digest(auth)
    p_epoch = await asyncio.to_thread(_v1_policy_epoch, ws, org)
    eff_cost = float(unit_cost_usd) if unit_cost_usd > 0 else v1_extract_unit_cost(sanitized_store)
    return await asyncio.to_thread(
        cache.put,
        workspace_id=ws,
        org_id=org,
        endpoint=endpoint,
        model=model,
        prompt_text=prompt_text,
        payload=sanitized_store,
        temperature=temperature,
        cache_control=cache_control,
        extra_key=extra_key,
        principal_scope=p_scope,
        policy_epoch=p_epoch,
        unit_cost_usd=eff_cost,
    )


async def v1_stream_cache_replay_response(
    endpoint: str,
    cache_lookup: Any,
    *,
    authority: dict[str, Any] | None,
    budget_headers: dict[str, str],
    include_usage: bool = False,
) -> StreamingResponse | None:
    """Sanitize a cached payload via DLP/guardrails and return an SSE replay StreamingResponse."""
    if not (cache_lookup is not None and cache_lookup.hit and isinstance(cache_lookup.payload, dict)):
        return None
    hit_payload, hit_err = await v1_sanitize_cached_payload_async(
        endpoint, cache_lookup.payload, authority=authority
    )
    if hit_err is not None:
        raise hit_err
    from openprogram.models.providers.streaming.response_cache import stream_replay_chunks

    frames = stream_replay_chunks(endpoint, hit_payload, include_usage=include_usage)

    async def _replay_iter() -> AsyncIterator[bytes]:
        for frame in frames:
            yield frame

    return StreamingResponse(
        _replay_iter(),
        media_type="text/event-stream",
        headers={
            "X-OpenProgram-Cache": cache_lookup.header_value,
            "X-OpenProgram-Cache-Replay": "stream",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **budget_headers,
        },
    )


def new_v1_dlp_stream_filter(
    *,
    direction: str = "response_egress",
    authority: dict[str, Any] | None = None,
):
    auth = authority if isinstance(authority, dict) else {}
    ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) and auth.get("workspace_id") else "default"
    org = auth.get("org_id") if isinstance(auth.get("org_id"), str) and auth.get("org_id") else None
    from openprogram.state.safeguards.dlp import StreamingDLPFilter, get_dlp_engine

    engine = get_dlp_engine()
    return StreamingDLPFilter(
        engine,
        direction=direction,
        org_id=org,
        workspace_id=ws,
    )


async def push_v1_dlp_stream_async(
    stream_filter: Any,
    chunk: str,
    *,
    authority: dict[str, Any] | None = None,
    direction: str = "response_egress",
) -> tuple[str, OpenAIError | None]:
    def _step() -> tuple[str, Any]:
        return stream_filter.push(chunk)

    emit, dec = await asyncio.to_thread(_step)
    if dec is not None and dec.blocked:
        await asyncio.to_thread(_record_dlp_anomaly, dec, direction=direction, authority=authority)
        return "", _dlp_block_error(dec, direction=direction)
    return emit, None


async def finish_v1_dlp_stream_async(
    stream_filter: Any,
    *,
    authority: dict[str, Any] | None = None,
    direction: str = "response_egress",
) -> tuple[str, OpenAIError | None]:
    emit, dec = await asyncio.to_thread(stream_filter.finish)
    if dec is not None and dec.matched:
        await asyncio.to_thread(_record_dlp_anomaly, dec, direction=direction, authority=authority)
    if dec is not None and dec.blocked:
        return "", _dlp_block_error(dec, direction=direction)
    return emit, None


async def sanitize_v1_tool_call_async(
    tc: dict[str, Any],
    *,
    authority: dict[str, Any] | None,
) -> tuple[dict[str, Any], OpenAIError | None]:
    raw_args = tc.get("arguments", {})
    if isinstance(raw_args, str):
        args_str = raw_args
    else:
        args_str = json.dumps(raw_args, ensure_ascii=False, default=str)
    clean_str, err = await apply_v1_dlp_async(
        args_str,
        direction="response_egress",
        authority=authority,
    )
    if err is not None:
        return tc, err
    clean_str, gr_err = await apply_v1_guardrails_async(
        clean_str,
        authority=authority,
        direction="response_egress",
    )
    if gr_err is not None:
        return tc, gr_err
    if clean_str == args_str:
        return tc, None
    updated = dict(tc)
    if isinstance(raw_args, dict):
        try:
            parsed = json.loads(clean_str)
            updated["arguments"] = parsed if isinstance(parsed, dict) else {"redacted": clean_str}
        except ValueError:
            updated["arguments"] = {"redacted": clean_str}
    else:
        updated["arguments"] = clean_str
    return updated, None


async def sanitize_v1_embeddings_input_async(
    inp: Any,
    *,
    authority: dict[str, Any] | None,
) -> tuple[Any, OpenAIError | None]:
    if isinstance(inp, str):
        clean, err = await apply_v1_dlp_async(inp, direction="prompt_ingress", authority=authority)
        return clean, err
    if isinstance(inp, list):
        out: list[Any] = []
        for item in inp:
            if isinstance(item, str):
                clean_item, err = await apply_v1_dlp_async(
                    item, direction="prompt_ingress", authority=authority
                )
                if err is not None:
                    return inp, err
                out.append(clean_item)
            else:
                out.append(item)
        return out, None
    return inp, None


async def _response_completion(
    run: TurnRun,
    model: str,
    response_id: str,
    created: int,
    *,
    authority: dict[str, Any] | None = None,
) -> JSONResponse:
    result = None
    tool_calls: list[dict[str, Any]] = []
    async for kind, value in run.events():
        if kind == "tool_call" and isinstance(value, dict):
            tool_calls.append(value)
        elif kind == "done":
            result = value
    error = result_error(result)
    if error is not None:
        return error.response(run.session_id)
    final_text, dlp_err = await apply_v1_dlp_async(
        result.final_text or "",
        direction="response_egress",
        authority=authority,
    )
    if dlp_err is not None:
        return dlp_err.response(run.session_id)
    final_text, gr_err = await apply_v1_guardrails_async(
        final_text,
        authority=authority,
        direction="response_egress",
        trace_id=getattr(run, "execution_id", None),
    )
    if gr_err is not None:
        return gr_err.response(run.session_id)
    safe_tools: list[dict[str, Any]] = []
    for tc in tool_calls:
        safe_tc, tc_err = await sanitize_v1_tool_call_async(tc, authority=authority)
        if tc_err is not None:
            return tc_err.response(run.session_id)
        safe_tools.append(safe_tc)
    body = _responses_payload(
        response_id=response_id,
        created=created,
        model=model,
        status="completed",
        output_text=final_text,
        session_id=run.session_id,
        usage_dict=usage(result),
        cache_dict=cache_usage(result),
        tool_calls=safe_tools,
    )
    return JSONResponse(body, headers={CONVERSATION_HEADER: run.session_id})


async def _response_chunks(
    run: TurnRun,
    model: str,
    response_id: str,
    created: int,
    *,
    authority: dict[str, Any] | None = None,
    on_complete_cache_payload: Any | None = None,
) -> AsyncIterator[bytes]:
    item_id = f"msg_{response_id}"
    sent = ""
    try:
        created_payload = _responses_payload(
            response_id=response_id,
            created=created,
            model=model,
            status="in_progress",
            output_text="",
            session_id=run.session_id,
        )
        yield _sse({"type": "response.created", "response": created_payload}, event="response.created")
        yield _sse({"type": "response.in_progress", "response": created_payload}, event="response.in_progress")
        yield _sse(
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": item_id,
                    "type": "message",
                    "status": "in_progress",
                    "role": "assistant",
                    "content": [],
                },
            },
            event="response.output_item.added",
        )
        yield _sse(
            {
                "type": "response.content_part.added",
                "item_id": item_id,
                "output_index": 0,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            },
            event="response.content_part.added",
        )
        result = None
        tool_calls: list[dict[str, Any]] = []
        next_output_index = 1
        reasoning_id = f"rs_{response_id}"
        reasoning_output_index: int | None = None
        reasoning_parts: list[str] = []
        streamed_items: dict[int, dict[str, Any]] = {}
        dlp_filter = new_v1_dlp_stream_filter(authority=authority)
        gr_filter = new_v1_guardrail_stream_filter(
            authority=authority,
            trace_id=getattr(run, "execution_id", None),
        )
        emitted_parts: list[str] = []
        async for kind, value in run.events():
            if kind == "text":
                raw_delta = value
                clean_delta, dlp_err = await push_v1_dlp_stream_async(
                    dlp_filter, raw_delta, authority=authority
                )
                if dlp_err is not None:
                    yield _sse({"type": "response.failed", "error": dlp_err.body()["error"]}, event="response.failed")
                    return
                clean_delta, gr_err = await push_v1_guardrail_stream_async(gr_filter, clean_delta)
                if gr_err is not None:
                    yield _sse({"type": "response.failed", "error": gr_err.body()["error"]}, event="response.failed")
                    return
                sent += raw_delta
                if clean_delta:
                    emitted_parts.append(clean_delta)
                    yield _sse(
                        {
                            "type": "response.output_text.delta",
                            "item_id": item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "delta": clean_delta,
                        },
                        event="response.output_text.delta",
                    )
            elif kind == "thinking":
                if reasoning_output_index is None:
                    reasoning_output_index = next_output_index
                    next_output_index += 1
                    yield _sse(
                        {
                            "type": "response.output_item.added",
                            "output_index": reasoning_output_index,
                            "item": {
                                "id": reasoning_id,
                                "type": "reasoning",
                                "status": "in_progress",
                                "summary": [],
                            },
                        },
                        event="response.output_item.added",
                    )
                if isinstance(value, str):
                    clean_r, r_err = await apply_v1_dlp_async(
                        value, direction="response_egress", authority=authority
                    )
                    if r_err is not None:
                        yield _sse({"type": "response.failed", "error": r_err.body()["error"]}, event="response.failed")
                        return
                    clean_r, r_gr_err = await apply_v1_guardrails_async(
                        clean_r,
                        authority=authority,
                        direction="response_egress",
                        trace_id=getattr(run, "execution_id", None),
                    )
                    if r_gr_err is not None:
                        yield _sse({"type": "response.failed", "error": r_gr_err.body()["error"]}, event="response.failed")
                        return
                    reasoning_parts.append(clean_r)
                    yield _sse(
                        {
                            "type": "response.reasoning_summary_text.delta",
                            "item_id": reasoning_id,
                            "output_index": reasoning_output_index,
                            "summary_index": 0,
                            "delta": clean_r,
                        },
                        event="response.reasoning_summary_text.delta",
                    )
            elif kind == "tool_call" and isinstance(value, dict):
                safe_tc, tc_err = await sanitize_v1_tool_call_async(value, authority=authority)
                if tc_err is not None:
                    yield _sse({"type": "response.failed", "error": tc_err.body()["error"]}, event="response.failed")
                    return
                tool_calls.append(safe_tc)
                fc_idx = next_output_index
                next_output_index += 1
                call_id = str(safe_tc.get("id") or f"call_{response_id}_{fc_idx}")
                name = str(safe_tc.get("name") or "tool")
                args_raw = safe_tc.get("arguments", {})
                args_str = args_raw if isinstance(args_raw, str) else json.dumps(args_raw, ensure_ascii=False)
                fc_item_id = f"fc_{call_id}"
                yield _sse(
                    {
                        "type": "response.output_item.added",
                        "output_index": fc_idx,
                        "item": {
                            "id": fc_item_id,
                            "type": "function_call",
                            "call_id": call_id,
                            "name": name,
                            "arguments": "",
                            "status": "in_progress",
                        },
                    },
                    event="response.output_item.added",
                )
                yield _sse(
                    {
                        "type": "response.function_call_arguments.delta",
                        "item_id": fc_item_id,
                        "output_index": fc_idx,
                        "delta": args_str,
                    },
                    event="response.function_call_arguments.delta",
                )
                fc_done_item = {
                    "id": fc_item_id,
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": args_str,
                    "status": "completed",
                }
                streamed_items[fc_idx] = fc_done_item
                yield _sse(
                    {
                        "type": "response.output_item.done",
                        "output_index": fc_idx,
                        "item": fc_done_item,
                    },
                    event="response.output_item.done",
                )
            elif kind == "done":
                result = value
        error = result_error(result)
        if error is not None:
            yield _sse({"type": "response.failed", "error": error.body()["error"]}, event="response.failed")
            return
        if reasoning_output_index is not None:
            rs_done_item = {
                "id": reasoning_id,
                "type": "reasoning",
                "status": "completed",
                "summary": [{"type": "summary_text", "text": "".join(reasoning_parts)}],
            }
            streamed_items[reasoning_output_index] = rs_done_item
            yield _sse(
                {
                    "type": "response.output_item.done",
                    "output_index": reasoning_output_index,
                    "item": rs_done_item,
                },
                event="response.output_item.done",
            )
        final_raw = result.final_text or ""
        if final_raw.startswith(sent) and len(final_raw) > len(sent):
            tail_raw = final_raw[len(sent):]
            tail_emit, dlp_err = await push_v1_dlp_stream_async(
                dlp_filter, tail_raw, authority=authority
            )
            if dlp_err is not None:
                yield _sse({"type": "response.failed", "error": dlp_err.body()["error"]}, event="response.failed")
                return
            if tail_emit:
                tail_emit, gr_tail_err = await push_v1_guardrail_stream_async(gr_filter, tail_emit)
                if gr_tail_err is not None:
                    yield _sse({"type": "response.failed", "error": gr_tail_err.body()["error"]}, event="response.failed")
                    return
                if tail_emit:
                    emitted_parts.append(tail_emit)
                    yield _sse(
                        {
                            "type": "response.output_text.delta",
                            "item_id": item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "delta": tail_emit,
                        },
                        event="response.output_text.delta",
                    )
        flushed_tail, dlp_final_err = await finish_v1_dlp_stream_async(
            dlp_filter, authority=authority
        )
        if dlp_final_err is not None:
            yield _sse({"type": "response.failed", "error": dlp_final_err.body()["error"]}, event="response.failed")
            return
        gr_tail, gr_tail_err = await push_v1_guardrail_stream_async(gr_filter, flushed_tail)
        if gr_tail_err is not None:
            yield _sse({"type": "response.failed", "error": gr_tail_err.body()["error"]}, event="response.failed")
            return
        gr_flush, gr_flush_err = await finish_v1_guardrail_stream_async(gr_filter)
        if gr_flush_err is not None:
            yield _sse({"type": "response.failed", "error": gr_flush_err.body()["error"]}, event="response.failed")
            return
        combined_resp_tail = (gr_tail or "") + (gr_flush or "")
        if combined_resp_tail:
            emitted_parts.append(combined_resp_tail)
            yield _sse(
                {
                    "type": "response.output_text.delta",
                    "item_id": item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "delta": combined_resp_tail,
                },
                event="response.output_text.delta",
            )
        final = "".join(emitted_parts) if sent or flushed_tail else final_raw
        if final and not sent:
            final, dlp_final_err2 = await apply_v1_dlp_async(
                final, direction="response_egress", authority=authority
            )
            if dlp_final_err2 is not None:
                yield _sse({"type": "response.failed", "error": dlp_final_err2.body()["error"]}, event="response.failed")
                return
        yield _sse(
            {
                "type": "response.output_text.done",
                "item_id": item_id,
                "output_index": 0,
                "content_index": 0,
                "text": final,
            },
            event="response.output_text.done",
        )
        yield _sse(
            {
                "type": "response.content_part.done",
                "item_id": item_id,
                "output_index": 0,
                "content_index": 0,
                "part": {"type": "output_text", "text": final, "annotations": []},
            },
            event="response.content_part.done",
        )
        yield _sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": item_id,
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": final, "annotations": []}],
                },
            },
            event="response.output_item.done",
        )
        completed_payload = _responses_payload(
            response_id=response_id,
            created=created,
            model=model,
            status="completed",
            output_text=final,
            session_id=run.session_id,
            usage_dict=usage(result),
            cache_dict=cache_usage(result),
            tool_calls=tool_calls,
            extra_output_items=[streamed_items[i] for i in sorted(streamed_items)],
        )
        if on_complete_cache_payload is not None and not tool_calls:
            try:
                await on_complete_cache_payload(
                    completed_payload,
                    v1_extract_unit_cost({"usage": getattr(result, "usage", None)}),
                )
            except Exception:
                _log.debug("failed to store streaming /v1/responses cache entry", exc_info=True)
        yield _sse({"type": "response.completed", "response": completed_payload}, event="response.completed")
    finally:
        run.leave()


def _format_chat_tool_call(
    tc: dict[str, Any],
    *,
    completion_id: str,
    index: int,
) -> dict[str, Any]:
    call_id = str(tc.get("id") or f"call_{completion_id}_{index}")
    name = str(tc.get("name") or "tool")
    args_raw = tc.get("arguments", {})
    args_str = args_raw if isinstance(args_raw, str) else json.dumps(args_raw, ensure_ascii=False)
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": args_str,
        },
    }


async def _completion(
    run: TurnRun,
    model: str,
    completion_id: str,
    created: int,
    *,
    authority: dict[str, Any] | None = None,
) -> JSONResponse:
    result = None
    tool_calls: list[dict[str, Any]] = []
    async for kind, value in run.events():
        if kind == "tool_call" and isinstance(value, dict):
            tool_calls.append(value)
        elif kind == "done":
            result = value
    error = result_error(result)
    if error is not None:
        return error.response(run.session_id)
    final_text, dlp_err = await apply_v1_dlp_async(
        result.final_text or "", direction="response_egress", authority=authority
    )
    if dlp_err is not None:
        return dlp_err.response(run.session_id)
    final_text, gr_err = await apply_v1_guardrails_async(
        final_text,
        authority=authority,
        direction="response_egress",
        trace_id=getattr(run, "execution_id", None),
    )
    if gr_err is not None:
        return gr_err.response(run.session_id)
    safe_tools: list[dict[str, Any]] = []
    for tc in tool_calls:
        safe_tc, tc_err = await sanitize_v1_tool_call_async(tc, authority=authority)
        if tc_err is not None:
            return tc_err.response(run.session_id)
        safe_tools.append(safe_tc)
    message: dict[str, Any] = {"role": "assistant", "content": final_text}
    if safe_tools:
        message["tool_calls"] = [
            _format_chat_tool_call(tc, completion_id=completion_id, index=idx)
            for idx, tc in enumerate(safe_tools)
        ]
    stop_reason = getattr(result, "stop_reason", None)
    finish_reason = (
        "tool_calls"
        if tool_calls and (not final_text or stop_reason in ("tool_use", "tool_calls"))
        else "stop"
    )
    return JSONResponse({
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason,
        }],
        "usage": usage(result),
        CONVERSATION_FIELD: run.session_id,
    }, headers={CONVERSATION_HEADER: run.session_id})


async def _chunks(
    run: TurnRun,
    model: str,
    completion_id: str,
    created: int,
    include_usage: bool,
    *,
    authority: dict[str, Any] | None = None,
    on_complete_cache_payload: Any | None = None,
) -> AsyncIterator[bytes]:
    def chunk(delta: dict, finish: str | None = None) -> dict:
        return {"id": completion_id, "object": "chat.completion.chunk", "created": created,
                "model": model, CONVERSATION_FIELD: run.session_id,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    sent = ""
    emitted_text_parts: list[str] = []
    tool_call_index = 0
    saw_tool_calls = False
    dlp_filter = new_v1_dlp_stream_filter(authority=authority)
    gr_filter = new_v1_guardrail_stream_filter(
        authority=authority,
        trace_id=getattr(run, "execution_id", None),
    )
    try:
        yield _sse(chunk({"role": "assistant", "content": ""}))
        result = None
        async for kind, value in run.events():
            if kind == "text":
                clean_delta, dlp_err = await push_v1_dlp_stream_async(
                    dlp_filter, value, authority=authority
                )
                if dlp_err is not None:
                    yield _sse(dlp_err.body())
                    yield _sse("[DONE]")
                    return
                clean_delta, gr_err = await push_v1_guardrail_stream_async(gr_filter, clean_delta)
                if gr_err is not None:
                    yield _sse(gr_err.body())
                    yield _sse("[DONE]")
                    return
                sent += value
                if clean_delta:
                    emitted_text_parts.append(clean_delta)
                    yield _sse(chunk({"content": clean_delta}))
            elif kind == "tool_call" and isinstance(value, dict):
                safe_tc, tc_err = await sanitize_v1_tool_call_async(value, authority=authority)
                if tc_err is not None:
                    yield _sse(tc_err.body())
                    yield _sse("[DONE]")
                    return
                formatted = _format_chat_tool_call(
                    safe_tc, completion_id=completion_id, index=tool_call_index
                )
                yield _sse(chunk({"tool_calls": [{"index": tool_call_index, **formatted}]}))
                tool_call_index += 1
                saw_tool_calls = True
            elif kind == "done":
                result = value
        error = result_error(result)
        if error is not None:
            yield _sse(error.body())
        else:
            final = result.final_text or ""
            # Text the turn adds to its reply after streaming (attachments).
            if final.startswith(sent) and len(final) > len(sent):
                tail_emit, dlp_err = await push_v1_dlp_stream_async(
                    dlp_filter, final[len(sent):], authority=authority
                )
                if dlp_err is not None:
                    yield _sse(dlp_err.body())
                    yield _sse("[DONE]")
                    return
                if tail_emit:
                    tail_emit, gr_tail_err = await push_v1_guardrail_stream_async(gr_filter, tail_emit)
                    if gr_tail_err is not None:
                        yield _sse(gr_tail_err.body())
                        yield _sse("[DONE]")
                        return
                    if tail_emit:
                        emitted_text_parts.append(tail_emit)
                        yield _sse(chunk({"content": tail_emit}))
            flushed, flush_err = await finish_v1_dlp_stream_async(dlp_filter, authority=authority)
            if flush_err is not None:
                yield _sse(flush_err.body())
                yield _sse("[DONE]")
                return
            gr_flushed_a, gr_err_a = await push_v1_guardrail_stream_async(gr_filter, flushed)
            if gr_err_a is not None:
                yield _sse(gr_err_a.body())
                yield _sse("[DONE]")
                return
            gr_flushed_b, gr_err_b = await finish_v1_guardrail_stream_async(gr_filter)
            if gr_err_b is not None:
                yield _sse(gr_err_b.body())
                yield _sse("[DONE]")
                return
            combined_flush = (gr_flushed_a or "") + (gr_flushed_b or "")
            if combined_flush:
                emitted_text_parts.append(combined_flush)
                yield _sse(chunk({"content": combined_flush}))
            stop_reason = getattr(result, "stop_reason", None)
            finish_reason = (
                "tool_calls"
                if saw_tool_calls and (not final or stop_reason in ("tool_use", "tool_calls"))
                else "stop"
            )
            usage_payload = usage(result)
            if on_complete_cache_payload is not None and not saw_tool_calls:
                canonical_payload = {
                    "id": completion_id,
                    "object": "chat.completion",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "".join(emitted_text_parts)},
                            "finish_reason": finish_reason,
                        }
                    ],
                    "usage": usage_payload,
                }
                try:
                    await on_complete_cache_payload(
                        canonical_payload,
                        v1_extract_unit_cost({"usage": getattr(result, "usage", None)}),
                    )
                except Exception:
                    _log.debug("failed to store streaming /v1/chat/completions cache entry", exc_info=True)
            yield _sse(chunk({}, finish_reason))
            if include_usage:
                yield _sse({"id": completion_id, "object": "chat.completion.chunk",
                            "created": created, "model": model, "choices": [],
                            "usage": usage_payload, CONVERSATION_FIELD: run.session_id})
        yield _sse("[DONE]")
    finally:
        run.leave()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def register(app) -> None:
    @app.get("/v1/models")
    async def list_models(request: Request):
        denied = _authorize_v1(request, "chat:read")
        if denied is not None:
            return denied
        from openprogram.runtime.agent_registry import manager

        def read() -> list[dict[str, Any]]:
            rows = []
            for agent_id in _agent_ids():
                try:
                    spec = manager.get(agent_id)
                except Exception:  # noqa: BLE001 - one unreadable Agent is left out
                    _log.warning("Agent %s not listed", agent_id, exc_info=True)
                    continue
                if spec is None:
                    continue
                rows.append({"id": spec.id, "object": "model",
                             "created": int(spec.created_at or 0), "owned_by": "openprogram",
                             "name": spec.name or spec.id})
            return rows

        try:
            rows = await asyncio.to_thread(read)
        except Exception:  # noqa: BLE001 - the registry unreadable: OpenAI's shape still
            _log.exception("Agents not listed for /v1/models")
            return OpenAIError(500, "the Agents could not be listed", type_="api_error",
                               code="internal_error").response()
        return JSONResponse({"object": "list", "data": rows})

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        denied = _authorize_v1(request, "chat:write")
        if denied is not None:
            return denied
        from openprogram.state.store.session.files.session_lock import SessionLockTimeout

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - any unreadable body
            return OpenAIError(400, "the request body is not JSON").response()
        if not isinstance(body, dict):
            return OpenAIError(400, "the request body must be a JSON object").response()
        conversation_id = body.get(CONVERSATION_FIELD)
        try:
            n = body.get("n", 1)
            if n not in (None, 1):
                raise OpenAIError(400, "only n=1 is supported", param="n")
            stream = body.get("stream") is True
            options = body.get("stream_options")
            include_usage = isinstance(options, dict) and options.get("include_usage") is True
            # A named conversation is read, and the turn admitted, under its
            # lock: in its lane, so requests queued on one held conversation
            # never take the threads the others need.
            from openprogram.state.store.session.conversation_work import run_for_conversation

            req_authority = (request.scope.get("state") or {}).get("authority")
            raw_model = body.get("model")
            auto_mode = conversation_id is None and is_auto_routing_model(raw_model)
            cascade_decision = None
            cascade_headers: dict[str, str] = {}
            agent_id = ""
            if not auto_mode:
                _enforce_v1_model_policy(raw_model, req_authority)
                agent_id, conversation_id = await run_for_conversation(
                    conversation_id if isinstance(conversation_id, str) else None,
                    lambda m, c: resolve_target(
                        m, c, actor=req_authority if isinstance(req_authority, dict) else None
                    ),
                    raw_model,
                    conversation_id,
                )
                _enforce_v1_model_policy(agent_id, req_authority)
            text, attachments = await asyncio.to_thread(
                lambda: turn_input_parts(
                    body.get("messages"),
                    continuing=conversation_id is not None,
                    workspace_id=_actor_workspace_id(req_authority),
                )
            )
            from openprogram.runtime.conversation.turn_admission.turn_input import input_too_large

            too_large = input_too_large(text)
            if too_large:
                raise OpenAIError(400, too_large, param="messages", code="input_too_large")
            text, dlp_err = await apply_v1_dlp_async(
                text,
                direction="prompt_ingress",
                authority=req_authority if isinstance(req_authority, dict) else None,
            )
            if dlp_err is not None:
                raise dlp_err
            authority = dict(req_authority or {})
            if not authority:
                from openprogram.runtime.permissions.authority import local_owner_authority

                authority = local_owner_authority()
            authority["interaction"] = "non-interactive"
            rf_cfg = body.get("response_format")
            expect_json = isinstance(rf_cfg, dict) and str(rf_cfg.get("type") or "").lower() in {
                "json_object",
                "json_schema",
            }
            if auto_mode:
                agent_id, cascade_decision, cascade_headers = await v1_resolve_auto_cascade_async(
                    authority=authority,
                    requested_model=str(raw_model or "auto"),
                    endpoint="/v1/chat/completions",
                    prompt_text=text,
                    tools_count=len(body.get("tools") or []) if isinstance(body.get("tools"), list) else 0,
                    has_structured_output=expect_json,
                    attachments_count=len(attachments or ()),
                    conversation_turns=len(body.get("messages") or []) if isinstance(body.get("messages"), list) else 1,
                )
            is_shadow = v1_is_shadow_request(request, authority)
            agent_id, route_plan, budget_headers, budget_err = await v1_resolve_routing_plan_async(
                authority,
                agent_id,
                is_shadow=is_shadow,
                sticky_key=conversation_id if isinstance(conversation_id, str) else None,
            )
            if budget_err is not None:
                raise budget_err
            cascade_allow_escalation = v1_sync_cascade_budget_downgrade(
                cascade_decision, cascade_headers, agent_id, route_plan, budget_headers
            )
            cache_ctrl = request.headers.get("cache-control")
            cache_bypass, temp_val, cache_extra = v1_extract_cache_context(
                body, attachments=attachments, model=agent_id, authority=authority
            )
            cache_lookup = None
            if conversation_id is None and not cache_bypass:
                cache_lookup = await lookup_v1_response_cache_async(
                    endpoint="/v1/chat/completions",
                    model=agent_id,
                    prompt_text=text,
                    authority=authority,
                    temperature=temp_val,
                    cache_control=cache_ctrl,
                    extra_key=cache_extra,
                )
                if cache_lookup.hit and isinstance(cache_lookup.payload, dict):
                    if cascade_decision is not None:
                        await v1_record_cascade_outcome_async(
                            cascade_decision,
                            final_arm=cascade_decision.selected_arm,
                            escalated=False,
                            escalation_reason="cache_hit",
                            draft_confidence=1.0,
                            actual_cost_usd=0.0,
                            latency_ms=0.0,
                            quality_score=1.0,
                        )
                    merged_headers = {**budget_headers, **cascade_headers}
                    if stream:
                        replay_resp = await v1_stream_cache_replay_response(
                            "/v1/chat/completions",
                            cache_lookup,
                            authority=authority,
                            budget_headers=merged_headers,
                            include_usage=include_usage,
                        )
                        if replay_resp is not None:
                            return replay_resp
                    else:
                        hit_payload, hit_err = await v1_sanitize_cached_payload_async(
                            "/v1/chat/completions", cache_lookup.payload, authority=authority
                        )
                        if hit_err is not None:
                            raise hit_err
                        return JSONResponse(
                            hit_payload,
                            headers={"X-OpenProgram-Cache": cache_lookup.header_value, **merged_headers},
                        )
            reserved_tpm = 0
            session_id = conversation_id or await asyncio.to_thread(
                lambda: _new_conversation(agent_id, authority=authority)
            )
            reserved_tpm, tpm_err = await v1_reserve_tpm_budget_async(
                authority,
                text,
                max_tokens_hint=body.get("max_completion_tokens") or body.get("max_tokens") or 512,
            )
            if tpm_err is not None:
                raise tpm_err
            run = TurnRun(session_id)
            run.execution_id = await run_for_conversation(
                session_id,
                lambda r, a, t, auth: _start(r, a, t, auth, attachments=attachments or None),
                run,
                agent_id,
                text,
                authority,
            )
        except OpenAIError as error:
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            return error.response(conversation_id if isinstance(conversation_id, str) else None)
        except SessionLockTimeout:
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            # Reading the conversation waited out its lock: nothing started.
            return OpenAIError(503, f"conversation {conversation_id!r} is locked; try again",
                               type_="api_error", param=CONVERSATION_FIELD,
                               code="conversation_locked").response(
                conversation_id if isinstance(conversation_id, str) else None)
        except Exception:  # noqa: BLE001 - any other failure still answers in OpenAI's shape
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            _log.exception("OpenAI-compatible request failed before its turn started")
            return OpenAIError(500, "the request could not be started", type_="api_error",
                               code="internal_error").response(
                conversation_id if isinstance(conversation_id, str) else None)
        completion_id = f"chatcmpl-{run.execution_id or uuid.uuid4().hex}"
        created = int(time.time())
        if not stream:
            final_usage: Any = None
            try:
                resp, final_agent, final_usage, final_text, _ = await v1_execute_non_streaming_with_cascade(
                    cascade_decision=cascade_decision,
                    initial_agent_id=agent_id,
                    initial_run=run,
                    authority=authority,
                    prompt_text=text,
                    attachments=attachments or None,
                    expect_json=expect_json,
                    make_response=lambda r_obj, ag: _completion(
                        r_obj, ag, f"chatcmpl-{r_obj.execution_id or uuid.uuid4().hex}", created, authority=authority
                    ),
                    allow_escalation=cascade_allow_escalation,
                )
            finally:
                await v1_settle_tpm_budget_async(
                    authority,
                    reserved_tpm,
                    _v1_extract_total_tokens(final_usage),
                )
            for hk, hv in budget_headers.items():
                resp.headers[hk] = hv
            if cache_bypass and resp.status_code == 200:
                resp.headers["X-OpenProgram-Cache"] = "BYPASS"
            if cache_lookup is not None:
                resp.headers["X-OpenProgram-Cache"] = cache_lookup.header_value
                if resp.status_code == 200 and conversation_id is None:
                    try:
                        cached_body = json.loads(resp.body.decode("utf-8"))
                        if isinstance(cached_body, dict):
                            await store_v1_response_cache_async(
                                endpoint="/v1/chat/completions",
                                model=final_agent,
                                prompt_text=text,
                                payload=cached_body,
                                authority=authority,
                                temperature=temp_val,
                                cache_control=cache_ctrl,
                                extra_key=cache_extra,
                                unit_cost_usd=v1_extract_unit_cost({"usage": final_usage}),
                            )
                    except (ValueError, UnicodeDecodeError):
                        pass
            if resp.status_code == 200 and route_plan.get("shadow_target"):
                v1_schedule_shadow_mirror(
                    authority=authority,
                    primary_model=final_agent,
                    shadow_model=str(route_plan["shadow_target"]),
                    prompt_text=text,
                    primary_text=final_text,
                    attachments=attachments or None,
                )
            return resp
        async def _store_chat_stream_cache(payload_obj: dict[str, Any], ucost: float) -> None:
            await store_v1_response_cache_async(
                endpoint="/v1/chat/completions",
                model=agent_id,
                prompt_text=text,
                payload=payload_obj,
                authority=authority,
                temperature=temp_val,
                cache_control=cache_ctrl,
                extra_key=cache_extra,
                unit_cost_usd=ucost,
            )

        stream_headers = {
            CONVERSATION_HEADER: session_id,
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **budget_headers,
            **cascade_headers,
        }
        if cache_bypass:
            stream_headers["X-OpenProgram-Cache"] = "BYPASS"
        elif cache_lookup is not None:
            stream_headers["X-OpenProgram-Cache"] = cache_lookup.header_value
        chunk_iter = _chunks(
            run,
            agent_id,
            completion_id,
            created,
            include_usage,
            authority=authority,
            on_complete_cache_payload=(
                _store_chat_stream_cache if (cache_lookup is not None and conversation_id is None) else None
            ),
        )
        if cascade_decision is not None:
            chunk_iter = v1_with_cascade_outcome_stream(
                chunk_iter, decision=cascade_decision, run=run, t0=time.monotonic()
            )
        chunk_iter = v1_with_tpm_settlement_stream(
            chunk_iter, authority=authority, reserved_tokens=reserved_tpm
        )
        return StreamingResponse(
            chunk_iter,
            media_type="text/event-stream",
            headers=stream_headers,
        )

    @app.post("/v1/responses")
    async def responses_create(request: Request):
        denied = _authorize_v1(request, "chat:write")
        if denied is not None:
            return denied
        from openprogram.state.store.session.files.session_lock import SessionLockTimeout

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - any unreadable body
            return OpenAIError(400, "the request body is not JSON").response()
        if not isinstance(body, dict):
            return OpenAIError(400, "the request body must be a JSON object").response()

        conversation_id = body.get(CONVERSATION_FIELD)
        previous_response_id = body.get("previous_response_id")
        try:
            if conversation_id is None and previous_response_id is not None:
                if not isinstance(previous_response_id, str) or not previous_response_id.strip():
                    raise OpenAIError(
                        400,
                        "previous_response_id must be a non-empty string",
                        param="previous_response_id",
                    )
                mapped = await asyncio.to_thread(resolve_previous_response, previous_response_id)
                if mapped is None:
                    raise OpenAIError(
                        404,
                        f"no previous response {previous_response_id!r}",
                        param="previous_response_id",
                        code="previous_response_not_found",
                    )
                conversation_id = mapped

            stream = body.get("stream") is True
            text_cfg = body.get("text")
            text_format = text_cfg.get("format") if isinstance(text_cfg, dict) else None
            from openprogram.state.store.session.conversation_work import run_for_conversation

            req_authority = (request.scope.get("state") or {}).get("authority")
            raw_model = body.get("model")
            auto_mode = (
                conversation_id is None
                and previous_response_id is None
                and is_auto_routing_model(raw_model)
            )
            cascade_decision = None
            cascade_headers: dict[str, str] = {}
            agent_id = ""
            resolved_conv_id = conversation_id if isinstance(conversation_id, str) else None
            if not auto_mode:
                _enforce_v1_model_policy(raw_model, req_authority)
                agent_id, resolved_conv_id = await run_for_conversation(
                    conversation_id if isinstance(conversation_id, str) else None,
                    lambda m, c: resolve_target(
                        m, c, actor=req_authority if isinstance(req_authority, dict) else None
                    ),
                    raw_model,
                    conversation_id,
                )
                _enforce_v1_model_policy(agent_id, req_authority)
            text, attachments = await asyncio.to_thread(
                lambda: responses_input_parts(
                    body.get("input"),
                    instructions=body.get("instructions"),
                    continuing=resolved_conv_id is not None,
                    text_format=text_format,
                    workspace_id=_actor_workspace_id(req_authority),
                )
            )
            from openprogram.runtime.conversation.turn_admission.turn_input import input_too_large

            too_large = input_too_large(text)
            if too_large:
                raise OpenAIError(400, too_large, param="input", code="input_too_large")
            text, dlp_err = await apply_v1_dlp_async(
                text,
                direction="prompt_ingress",
                authority=req_authority if isinstance(req_authority, dict) else None,
            )
            if dlp_err is not None:
                raise dlp_err
            authority = dict(req_authority or {})
            if not authority:
                from openprogram.runtime.permissions.authority import local_owner_authority

                authority = local_owner_authority()
            authority["interaction"] = "non-interactive"
            expect_json = isinstance(text_format, dict) and str(text_format.get("type") or "").lower() in {
                "json_object",
                "json_schema",
            }
            if auto_mode:
                agent_id, cascade_decision, cascade_headers = await v1_resolve_auto_cascade_async(
                    authority=authority,
                    requested_model=str(raw_model or "auto"),
                    endpoint="/v1/responses",
                    prompt_text=text,
                    tools_count=len(body.get("tools") or []) if isinstance(body.get("tools"), list) else 0,
                    has_structured_output=expect_json,
                    attachments_count=len(attachments or ()),
                    conversation_turns=len(body.get("input") or []) if isinstance(body.get("input"), list) else 1,
                )
            is_shadow = v1_is_shadow_request(request, authority)
            agent_id, route_plan, budget_headers, budget_err = await v1_resolve_routing_plan_async(
                authority,
                agent_id,
                is_shadow=is_shadow,
                sticky_key=conversation_id if isinstance(conversation_id, str) else None,
            )
            if budget_err is not None:
                raise budget_err
            cascade_allow_escalation = v1_sync_cascade_budget_downgrade(
                cascade_decision, cascade_headers, agent_id, route_plan, budget_headers
            )
            cache_ctrl = request.headers.get("cache-control")
            cache_bypass, temp_val, cache_extra = v1_extract_cache_context(
                body, attachments=attachments, model=agent_id, authority=authority
            )
            cache_lookup = None
            if resolved_conv_id is None and previous_response_id is None and not cache_bypass:
                cache_lookup = await lookup_v1_response_cache_async(
                    endpoint="/v1/responses",
                    model=agent_id,
                    prompt_text=text,
                    authority=authority,
                    temperature=temp_val,
                    cache_control=cache_ctrl,
                    extra_key=cache_extra,
                )
                if cache_lookup.hit and isinstance(cache_lookup.payload, dict):
                    if cascade_decision is not None:
                        await v1_record_cascade_outcome_async(
                            cascade_decision,
                            final_arm=cascade_decision.selected_arm,
                            escalated=False,
                            escalation_reason="cache_hit",
                            draft_confidence=1.0,
                            actual_cost_usd=0.0,
                            latency_ms=0.0,
                            quality_score=1.0,
                        )
                    merged_headers = {**budget_headers, **cascade_headers}
                    if stream:
                        replay_resp = await v1_stream_cache_replay_response(
                            "/v1/responses",
                            cache_lookup,
                            authority=authority,
                            budget_headers=merged_headers,
                        )
                        if replay_resp is not None:
                            return replay_resp
                    else:
                        hit_payload, hit_err = await v1_sanitize_cached_payload_async(
                            "/v1/responses", cache_lookup.payload, authority=authority
                        )
                        if hit_err is not None:
                            raise hit_err
                        return JSONResponse(
                            hit_payload,
                            headers={"X-OpenProgram-Cache": cache_lookup.header_value, **merged_headers},
                        )
            reserved_tpm = 0
            session_id = resolved_conv_id or await asyncio.to_thread(
                lambda: _new_conversation(agent_id, authority=authority)
            )
            reserved_tpm, tpm_err = await v1_reserve_tpm_budget_async(
                authority,
                text,
                max_tokens_hint=body.get("max_output_tokens") or 512,
            )
            if tpm_err is not None:
                raise tpm_err
            run = TurnRun(session_id)
            run.execution_id = await run_for_conversation(
                session_id,
                lambda r, a, t, auth: _start(r, a, t, auth, attachments=attachments or None),
                run,
                agent_id,
                text,
                authority,
            )
        except OpenAIError as error:
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            return error.response(conversation_id if isinstance(conversation_id, str) else None)
        except SessionLockTimeout:
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            return OpenAIError(
                503,
                f"conversation {conversation_id!r} is locked; try again",
                type_="api_error",
                param=CONVERSATION_FIELD,
                code="conversation_locked",
            ).response(conversation_id if isinstance(conversation_id, str) else None)
        except Exception:  # noqa: BLE001
            await v1_settle_tpm_budget_async(locals().get("authority"), locals().get("reserved_tpm", 0), 0)
            _log.exception("OpenAI-compatible /v1/responses request failed before its turn started")
            return OpenAIError(
                500, "the request could not be started", type_="api_error", code="internal_error"
            ).response(conversation_id if isinstance(conversation_id, str) else None)

        response_id = f"resp_{run.execution_id or uuid.uuid4().hex}"
        await asyncio.to_thread(remember_response_conversation, response_id, session_id)
        created = int(time.time())
        if not stream:
            async def _make_resp(r_obj: TurnRun, ag: str) -> JSONResponse:
                rid = response_id if r_obj is run else f"resp_{r_obj.execution_id or uuid.uuid4().hex}"
                if r_obj is not run:
                    await asyncio.to_thread(remember_response_conversation, rid, r_obj.session_id)
                return await _response_completion(r_obj, ag, rid, created, authority=authority)

            final_usage: Any = None
            try:
                resp, final_agent, final_usage, final_text, _ = await v1_execute_non_streaming_with_cascade(
                    cascade_decision=cascade_decision,
                    initial_agent_id=agent_id,
                    initial_run=run,
                    authority=authority,
                    prompt_text=text,
                    attachments=attachments or None,
                    expect_json=expect_json,
                    make_response=_make_resp,
                    allow_escalation=cascade_allow_escalation,
                )
            finally:
                await v1_settle_tpm_budget_async(
                    authority,
                    reserved_tpm,
                    _v1_extract_total_tokens(final_usage),
                )
            for hk, hv in budget_headers.items():
                resp.headers[hk] = hv
            if cache_bypass and resp.status_code == 200:
                resp.headers["X-OpenProgram-Cache"] = "BYPASS"
            if cache_lookup is not None:
                resp.headers["X-OpenProgram-Cache"] = cache_lookup.header_value
                if resp.status_code == 200 and resolved_conv_id is None and previous_response_id is None:
                    try:
                        cached_body = json.loads(resp.body.decode("utf-8"))
                        if isinstance(cached_body, dict):
                            await store_v1_response_cache_async(
                                endpoint="/v1/responses",
                                model=final_agent,
                                prompt_text=text,
                                payload=cached_body,
                                authority=authority,
                                temperature=temp_val,
                                cache_control=cache_ctrl,
                                extra_key=cache_extra,
                                unit_cost_usd=v1_extract_unit_cost({"usage": final_usage}),
                            )
                    except (ValueError, UnicodeDecodeError):
                        pass
            if resp.status_code == 200 and route_plan.get("shadow_target"):
                v1_schedule_shadow_mirror(
                    authority=authority,
                    primary_model=final_agent,
                    shadow_model=str(route_plan["shadow_target"]),
                    prompt_text=text,
                    primary_text=final_text,
                    attachments=attachments or None,
                )
            return resp
        async def _store_resp_stream_cache(payload_obj: dict[str, Any], ucost: float) -> None:
            await store_v1_response_cache_async(
                endpoint="/v1/responses",
                model=agent_id,
                prompt_text=text,
                payload=payload_obj,
                authority=authority,
                temperature=temp_val,
                cache_control=cache_ctrl,
                extra_key=cache_extra,
                unit_cost_usd=ucost,
            )

        stream_headers = {
            CONVERSATION_HEADER: session_id,
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            **budget_headers,
            **cascade_headers,
        }
        if cache_bypass:
            stream_headers["X-OpenProgram-Cache"] = "BYPASS"
        elif cache_lookup is not None:
            stream_headers["X-OpenProgram-Cache"] = cache_lookup.header_value
        chunk_iter = _response_chunks(
            run,
            agent_id,
            response_id,
            created,
            authority=authority,
            on_complete_cache_payload=(
                _store_resp_stream_cache
                if (cache_lookup is not None and resolved_conv_id is None and previous_response_id is None)
                else None
            ),
        )
        if cascade_decision is not None:
            chunk_iter = v1_with_cascade_outcome_stream(
                chunk_iter, decision=cascade_decision, run=run, t0=time.monotonic()
            )
        chunk_iter = v1_with_tpm_settlement_stream(
            chunk_iter, authority=authority, reserved_tokens=reserved_tpm
        )
        return StreamingResponse(
            chunk_iter,
            media_type="text/event-stream",
            headers=stream_headers,
        )

    @app.post("/v1/embeddings")
    async def embeddings_create(request: Request):
        denied = _authorize_v1(request, "chat:write")
        if denied is not None:
            return denied
        from fastapi.responses import Response
        from openprogram.models.gateway import media
        from openprogram.models.gateway.conversion import GatewayError
        from openprogram.models.usage.context import usage_scope

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return OpenAIError(400, "the request body is not JSON").response()
        if not isinstance(body, dict):
            return OpenAIError(400, "the request body must be a JSON object").response()

        model = body.get("model")
        if not isinstance(model, str) or not model.strip():
            return OpenAIError(400, "model is required", param="model").response()
        inp = body.get("input")
        if not (isinstance(inp, str) and inp) and not (isinstance(inp, list) and len(inp) > 0):
            return OpenAIError(
                400,
                "input must be a non-empty string or non-empty array",
                param="input",
            ).response()

        req_authority = (request.scope.get("state") or {}).get("authority")
        try:
            _enforce_v1_model_policy(model, req_authority)
            clean_inp, dlp_err = await sanitize_v1_embeddings_input_async(
                inp,
                authority=req_authority if isinstance(req_authority, dict) else None,
            )
            if dlp_err is not None:
                raise dlp_err
            emb_body = {**body, "input": clean_inp}
            auth = req_authority if isinstance(req_authority, dict) else {}
            ws = auth.get("workspace_id") if isinstance(auth.get("workspace_id"), str) else None
            org = auth.get("org_id") if isinstance(auth.get("org_id"), str) else None
            principal = auth.get("principal_id") if isinstance(auth.get("principal_id"), str) else None
            tenant = auth.get("tenant_id") if isinstance(auth.get("tenant_id"), str) else None
            with usage_scope(org_id=org, workspace_id=ws, principal_id=principal, tenant_id=tenant):
                status, answer = await media.retrieve(emb_body, "embedding", harness="openai-v1")
            return Response(content=answer, status_code=status, media_type="application/json")
        except OpenAIError as error:
            return error.response()
        except GatewayError as error:
            err_type = {
                "invalid_request": "invalid_request_error",
                "authentication": "authentication_error",
                "permission": "permission_error",
                "not_found": "invalid_request_error",
                "rate_limit": "rate_limit_error",
            }.get(error.kind, "api_error")
            return OpenAIError(
                error.status,
                error.message,
                type_=err_type,
                code=error.code,
                param=error.param,
            ).response()

    @app.api_route("/v1/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def unknown_endpoint(rest: str, request: Request):
        return OpenAIError(404, f"{request.method} /v1/{rest} is not served; this server "
                                "offers GET /v1/models, POST /v1/chat/completions, "
                                "POST /v1/responses, POST /v1/embeddings, "
                                "POST /v1/messages, /v1/files, and /v1/batches",
                           code="unknown_url").response()


__all__ = [
    "CONVERSATION_FIELD", "CONVERSATION_HEADER", "OpenAIError", "SOURCE", "TurnRun",
    "_actor_workspace_id", "_authorize_v1", "_enforce_v1_model_policy", "_new_conversation", "_start",
    "apply_v1_dlp", "apply_v1_dlp_async", "apply_v1_guardrails_async", "auth_error_body", "cache_usage", "content_text", "extract_content_parts",
    "finish_v1_dlp_stream_async", "finish_v1_guardrail_stream_async", "lookup_v1_response_cache_async", "new_v1_dlp_stream_filter", "new_v1_guardrail_stream_filter", "push_v1_dlp_stream_async", "push_v1_guardrail_stream_async",
    "register", "remember_response_conversation", "resolve_previous_response",
    "resolve_target", "responses_input_parts", "responses_input_text", "result_error",
    "sanitize_v1_embeddings_input_async", "sanitize_v1_tool_call_async",
    "set_response_kv_adapter", "store_v1_response_cache_async", "turn_input_parts", "turn_text", "usage",
    "v1_evaluate_budget_action", "v1_extract_cache_context", "v1_extract_unit_cost",
    "v1_payload_has_tool_calls", "v1_resolve_routing_plan", "v1_sanitize_cached_payload_async",
    "v1_schedule_shadow_mirror", "v1_stream_cache_replay_response",
]
