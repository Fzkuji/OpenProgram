"""Request redaction: keys, tokens and passwords never reach the provider.

Before a request leaves, every API key, token, password and private key in the
system prompt, messages and tool definitions is replaced by a placeholder such
as ``[[SECRET_3f9a1c2b]]``. The reply gets the real values back in text,
thinking and tool-call arguments, so the transcript and the tools the model
calls see the original values. ``secret_shapes`` says what counts as a secret.

It applies where every model call passes (``streaming/stream.py``,
:func:`restored_events`), to the stream function a caller of the agent loop
brings (:func:`redacting_stream_fn`) and to the model gateway's requests
before they are routed (``models/gateway/masking.py``). A request that was
redacted already holds nothing more to replace and passes through.

A placeholder is made from its value: an HMAC under a key kept in this
profile's ``run-state`` folder. A value has the same placeholder in every
request, whatever stands before it, so prompt caches keep working and text the
provider wrote or sealed earlier (signed thinking, encrypted reasoning, a
server-side summary) still names the right value. The values are kept in
memory only, for requests that no longer contain them (:data:`_seen`).

On unless ``privacy.redact_requests`` is off. Mail addresses are replaced only
with ``privacy.redact_emails`` on.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import weakref
from collections import OrderedDict
from typing import Any, AsyncIterator, Callable, Iterator

from pydantic import BaseModel

from .secret_shapes import field_secret, secret_values

_EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
_PLACEHOLDER = re.compile(r"\[\[(?:SECRET|EMAIL)_[0-9a-f]{8}\]\]")
# A placeholder that is still arriving across deltas, at the end of a text.
_ARRIVING = re.compile(r"\[(?:\[(?:[A-Z]{0,6}|(?:SECRET|EMAIL)_[0-9a-f]{0,8}\]?))?\Z")
# The longest a placeholder can be.
_HOLD = len("[[SECRET_00000000]]")

#: What the model is told once a request holds a placeholder.
NOTE = (
    "Secrets in this conversation (keys, tokens, passwords) are shown to you as placeholders of the form "
    "[[SECRET_id]]. The files and messages hold the real values. Copy a placeholder exactly, brackets included, "
    "wherever the value belongs: it is replaced by the real value in your reply and in tool arguments, before a "
    "tool runs. In a shell command, put it in single quotes. Do not ask for the value or report the placeholder "
    "as an error."
)

# Fields that are not text the model reads or writes: binary payloads, opaque
# provider signatures, ids and names the wire checks. Rewriting them would
# corrupt the request.
_SKIP_FIELDS = frozenset({
    "data", "thought_signature", "thinking_signature", "text_signature", "signature", "encrypted_content",
    "id", "tool_call_id", "api", "provider", "model", "mime_type", "type", "role", "name", "tool_name",
    "cache_control", "redacted", "raw", "caller",
})

# Every value replaced so far in this process, by its placeholder: a reply may
# name one from sealed reasoning whose source has left the conversation.
_SEEN_MOST = 4096
_seen: "OrderedDict[str, str]" = OrderedDict()
# What secret_values found in a long text, by its length and hash: a
# conversation's texts are read again for every request.
_FOUND_MOST = 8192
_found: "OrderedDict[tuple[int, int], tuple[str, ...]]" = OrderedDict()
# Messages already replaced, by the id of the original (_replaced).
_MESSAGES_MOST = 2048
_messages: "OrderedDict[int, tuple[weakref.ref[Any], frozenset[str], Any]]" = OrderedDict()
_lock = threading.Lock()
_key: tuple[str, bytes] | None = None


def _placeholder_key() -> bytes:
    """This profile's key for placeholders, made on first use. A run that may
    not touch the profile, or a folder that cannot be written, gets one for
    this process."""
    global _key
    from openprogram.state.paths import get_state_dir
    from openprogram.state.standalone import profile_closed

    closed = profile_closed()
    path = None if closed else get_state_dir() / "run-state" / "redaction.key"
    with _lock:
        if _key is not None and _key[0] == str(path or ""):
            return _key[1]
        key = b""
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    key = path.read_bytes()
                except FileNotFoundError:
                    from openprogram.host._platform.filesystem import publish_new_file

                    part = path.with_name(f".redaction-{secrets.token_hex(8)}")
                    descriptor = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
                    with os.fdopen(descriptor, "wb") as handle:
                        handle.write(secrets.token_bytes(32))
                    try:
                        publish_new_file(part, path)
                    except FileExistsError:
                        pass  # another process made it first
                    finally:
                        part.unlink(missing_ok=True)
                    key = path.read_bytes()
            except OSError:
                key = b""
        if len(key) != 32:
            key = secrets.token_bytes(32)
        _key = (str(path or ""), key)
        return key


def _values_in(text: str) -> tuple[str, ...]:
    if len(text) < 512:
        return tuple(secret_values(text))
    known = (len(text), hash(text))
    with _lock:
        hit = _found.get(known)
        if hit is not None:
            _found.move_to_end(known)
            return hit
    values = tuple(secret_values(text))
    with _lock:
        _found[known] = values
        while len(_found) > _FOUND_MOST:
            _found.popitem(last=False)
    return values


class Vault:
    """The real values one provider call replaced, by their placeholders."""

    def __init__(self, *, emails: bool = False) -> None:
        self._emails = emails
        self._by_value: dict[str, str] = {}
        self._by_placeholder: dict[str, str] = {}
        self._pattern: re.Pattern[str] | None = None

    def __bool__(self) -> bool:
        return bool(self._by_value)

    def values(self) -> frozenset[str]:
        return frozenset(self._by_value)

    def add(self, value: str, kind: str = "SECRET") -> None:
        """Replace ``value`` from now on, wherever it stands."""
        if value in self._by_value:
            return
        mac = hmac.new(_placeholder_key(), value.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()
        for at in range(0, len(mac) - 8):
            placeholder = f"[[{kind}_{mac[at:at + 8]}]]"
            if self._by_placeholder.get(placeholder, value) == value:
                break
        self._by_value[value] = placeholder
        self._by_placeholder[placeholder] = value
        self._pattern = None
        with _lock:
            _seen[placeholder] = value
            _seen.move_to_end(placeholder)
            while len(_seen) > _SEEN_MOST:
                _seen.popitem(last=False)

    def collect(self, text: str) -> None:
        """Take every secret in ``text`` into the vault."""
        for value in _values_in(text):
            self.add(value)
        if self._emails and "@" in text:
            for match in _EMAIL.finditer(text):
                self.add(match.group(0), "EMAIL")

    def replace(self, text: str) -> str:
        """``text`` with every value of the vault as its placeholder, also
        where nothing around it says that it is a secret."""
        if not text or not self._by_value:
            return text
        if self._pattern is None:
            longest_first = sorted(self._by_value, key=len, reverse=True)
            self._pattern = re.compile("|".join(map(re.escape, longest_first)))
        if not any(value in text for value in self._by_value):
            return text
        return self._pattern.sub(lambda m: self._by_value[m.group(0)], text)

    def redact(self, text: str) -> str:
        self.collect(text)
        return self.replace(text)

    def _value(self, placeholder: str) -> str:
        value = self._by_placeholder.get(placeholder)
        if value is None:
            with _lock:
                value = _seen.get(placeholder, placeholder)
        return value

    def restore(self, text: str) -> str:
        if not text or "[[" not in text:
            return text
        return _PLACEHOLDER.sub(lambda m: self._value(m.group(0)), text)

    def restore_json(self, text: str) -> str:
        """:meth:`restore` inside a JSON text: a private key's line breaks and
        a password's quotes keep it valid."""
        if not text or "[[" not in text:
            return text
        return _PLACEHOLDER.sub(lambda m: json.dumps(self._value(m.group(0)), ensure_ascii=False)[1:-1], text)


def map_strings(value: Any, fn: Callable[[str], str]) -> Any:
    """A copy of ``value`` with ``fn`` applied to every model-visible string
    (pydantic models, dicts and lists walked; model fields named in
    :data:`_SKIP_FIELDS` kept as they are). Unchanged parts are shared."""
    if isinstance(value, str):
        new = fn(value)
        return value if new == value else new
    if isinstance(value, BaseModel):
        update = {}
        for name in type(value).model_fields:
            if name in _SKIP_FIELDS:
                continue
            old = getattr(value, name)
            new = map_strings(old, fn)
            if new is not old:
                update[name] = new
        return value.model_copy(update=update) if update else value
    if isinstance(value, dict):
        # Dict keys are data here (tool arguments, JSON schemas), not fields.
        out = {k: map_strings(v, fn) for k, v in value.items()}
        return out if any(out[k] is not value[k] for k in value) else value
    if isinstance(value, list):
        out = [map_strings(v, fn) for v in value]
        return out if any(a is not b for a, b in zip(out, value)) else value
    return value


def _model_texts(value: Any, field: str = "") -> Iterator[tuple[str, str]]:
    """``(name, text)`` of every string secrets are looked for in, as
    :func:`map_strings` walks them; ``name`` is the dict key a string stands
    under, or empty. Signed thinking is left out: a value the model made up
    there was the provider's own already, and changing it breaks the
    signature. A value known from elsewhere is still replaced in it."""
    if isinstance(value, str):
        yield field, value
    elif isinstance(value, BaseModel):
        if getattr(value, "thinking_signature", None):
            return
        for name in type(value).model_fields:
            if name not in _SKIP_FIELDS:
                yield from _model_texts(getattr(value, name))
    elif isinstance(value, dict):
        for name, item in value.items():
            if name != "encrypted_content":  # sealed by a provider, never words
                yield from _model_texts(item, name if isinstance(name, str) else "")
    elif isinstance(value, list):
        for item in value:
            yield from _model_texts(item)


def _unfinished_tail(text: str) -> int:
    """Where a placeholder that is still arriving (``[[SECRET_3f``, or just
    ``[``) starts at the end of ``text``; ``len(text)`` when there is none."""
    match = _ARRIVING.search(text, max(0, len(text) - _HOLD))
    return len(text) if match is None else match.start()


class _DeltaRestorer:
    """Restores placeholders in streamed deltas, holding back a tail that may
    be the start of a placeholder until the next delta completes it."""

    def __init__(self, vault: Vault) -> None:
        self._vault = vault
        self._pending: dict[tuple[str, int], str] = {}

    def feed(self, kind: str, index: int, delta: str) -> str:
        key = (kind, index)
        text = self._pending.pop(key, "") + delta
        cut = _unfinished_tail(text)
        if cut < len(text):
            self._pending[key] = text[cut:]
            text = text[:cut]
        return self._restored(kind, text)

    def flush(self, kind: str, index: int) -> str:
        return self._restored(kind, self._pending.pop((kind, index), ""))

    def _restored(self, kind: str, text: str) -> str:
        # A tool call's deltas are pieces of its arguments' JSON text.
        return self._vault.restore_json(text) if kind == "toolcall" else self._vault.restore(text)

    def reset(self) -> None:
        """Forget every held tail: the reply they belonged to is void."""
        self._pending.clear()


def _without_unfinished_tail(message: Any, index: int) -> Any:
    """``message`` with the streaming block at ``index`` cut before a
    placeholder that is still arriving, so no half placeholder is shown."""
    content = list(getattr(message, "content", None) or [])
    if not 0 <= index < len(content):
        return message
    block = content[index]
    field = "text" if hasattr(block, "text") else "thinking" if hasattr(block, "thinking") else None
    if field is None:
        return message
    text = getattr(block, field) or ""
    cut = _unfinished_tail(text)
    if cut == len(text):
        return message
    content[index] = block.model_copy(update={field: text[:cut]})
    return message.model_copy(update={"content": content})


def collect_secrets(value: Any, vault: Vault) -> None:
    """Take every secret in ``value`` (a context, a JSON body) into ``vault``."""
    for name, text in _model_texts(value):
        vault.collect(text)
        secret = field_secret(name, text) if name else ""
        if secret:
            vault.add(secret)


def redact_context(context: Any, vault: Vault) -> Any:
    """``context`` with its secrets as placeholders, and the model told how to
    use them; ``context`` itself when it holds none."""
    collect_secrets(context, vault)
    if not vault:
        return context
    system = vault.replace(context.system_prompt or "")
    return context.model_copy(update={
        "system_prompt": f"{system}\n\n{NOTE}" if system else NOTE,
        "messages": [_replaced(message, vault) for message in context.messages],
        "tools": map_strings(context.tools, vault.replace),
    })


def _replaced(message: Any, vault: Vault) -> Any:
    """``message`` with the vault's values replaced: the same object for the
    same message and values, because what readers work out for a message is
    kept with the object (``shared/message_history.py``)."""
    values = vault.values()
    with _lock:
        kept = _messages.get(id(message))
        if kept is not None and kept[0]() is message and kept[1] == values:
            _messages.move_to_end(id(message))
            return kept[2]
    out = map_strings(message, vault.replace)
    if out is not message:
        with _lock:
            _messages[id(message)] = (weakref.ref(message), values, out)
            while len(_messages) > _MESSAGES_MOST:
                _messages.popitem(last=False)
    return out


def redacted_text(text: str) -> str:
    """``text`` for a request whose reply names nothing from it (a token
    count); as it is with request redaction off."""
    return new_vault().redact(text) if redaction_enabled() else text


def nothing_to_restore(vault: Vault) -> bool:
    """No reply can hold a placeholder: this process has made none."""
    return not vault and not _seen


def redacting_stream_fn(base_stream_fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a ``stream_fn`` so each call sends a redacted context and streams
    back restored events. A request with nothing to redact passes through."""

    def _fn(model: Any, context: Any, options: Any):
        vault = new_vault()
        redacted = redact_context(context, vault)
        if nothing_to_restore(vault):
            return base_stream_fn(model, context, options)
        return restoring_stream(base_stream_fn(model, redacted, options), vault)

    return _fn


async def restored_events(inner: Any, vault: Vault) -> AsyncIterator[Any]:
    """``inner``'s events with the real values put back, up to its last one."""
    from .. import types as _types
    from ..streams.event_stream import _dict_to_assistant_event

    deltas = _DeltaRestorer(vault)
    restore = vault.restore
    delta_events = {
        "text": _types.EventTextDelta,
        "thinking": _types.EventThinkingDelta,
        "toolcall": _types.EventToolCallDelta,
    }

    def restored(ev: Any) -> Any:
        if not isinstance(ev, BaseModel):
            return map_strings(ev, restore)
        update: dict[str, Any] = {}
        for name in ("partial", "message", "error", "tool_call", "server_tool", "value"):
            if hasattr(ev, name):
                update[name] = map_strings(getattr(ev, name), restore)
        if isinstance(getattr(ev, "content", None), str):
            update["content"] = restore(ev.content)
        if ev.type in ("text_delta", "thinking_delta", "toolcall_delta"):
            update["delta"] = deltas.feed(ev.type.split("_")[0], ev.content_index, ev.delta)
            update["partial"] = _without_unfinished_tail(update["partial"], ev.content_index)
        return ev.model_copy(update=update)

    async for ev in inner:
        if isinstance(ev, dict):
            ev = _dict_to_assistant_event(ev) or ev
        etype = ev.get("type") if isinstance(ev, dict) else getattr(ev, "type", None)
        if etype == "retry" and getattr(ev, "restart", False):
            # The reply starts over: a placeholder half received
            # from the failed attempt belongs to nothing.
            deltas.reset()
        if etype in ("text_end", "thinking_end", "toolcall_end") and isinstance(ev, BaseModel):
            kind = etype.split("_")[0]
            tail = deltas.flush(kind, ev.content_index)
            if tail:
                yield delta_events[kind](
                    content_index=ev.content_index, delta=tail, partial=map_strings(ev.partial, restore))
        yield restored(ev)


def restoring_stream(inner: Any, vault: Vault) -> Any:
    """:func:`restored_events` as a stream that owns its producer, for a
    request redacted into ``vault`` already."""
    from ..streams.event_stream import AssistantMessageEventStream, close_stream
    import asyncio

    out = AssistantMessageEventStream()

    async def _run() -> None:
        try:
            async for ev in restored_events(inner, vault):
                out.push(ev)
                if getattr(ev, "type", None) in ("done", "error"):
                    await close_stream(inner, timeout=0.5)
                    return
            out.fail(RuntimeError("stream ended without a final message"))
        except BaseException as exc:  # noqa: BLE001
            out.fail(exc)
            if isinstance(exc, asyncio.CancelledError):
                # A stop: the provider request under this wrapper ends with it.
                await close_stream(inner, timeout=0.5)
                raise

    # Owned by the stream: a consumer that stops reading cancels this
    # task through ``close_stream``, and the task closes the provider's.
    out.attach_producer(asyncio.ensure_future(_run()))
    return out


def _setting(name: str, default: bool) -> bool:
    try:
        from openprogram.state.user import config as user_config

        value = (user_config.read_config_value("privacy") or {}).get(name)
    except Exception:
        return default
    return default if value is None else bool(value)


def redaction_enabled() -> bool:
    return _setting("redact_requests", True)


def new_vault() -> Vault:
    """An empty vault that follows the settings."""
    return Vault(emails=_setting("redact_emails", False))


__all__ = [
    "NOTE",
    "Vault",
    "collect_secrets",
    "map_strings",
    "new_vault",
    "nothing_to_restore",
    "redact_context",
    "redacted_text",
    "redacting_stream_fn",
    "redaction_enabled",
    "restored_events",
    "restoring_stream",
]
