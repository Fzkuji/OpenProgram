"""Secrets hidden in requests that are JSON and no conversation of
OpenProgram's: an agent's turn the model gateway passes on as it was written,
and texts sent to be embedded, drawn, spoken or searched.

``redaction.py`` works on a :class:`Context` and on its events. Here the same
:class:`~.redaction.Vault` works on the provider's own JSON: every string of
the body, and the answer as it streams back, whichever of the four protocols
it speaks (Responses, Chat Completions, Messages, ``generateContent``). A
body with nothing to hide, and the answer to it, go on byte for byte.
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any, AsyncIterator, Iterable, Optional

from . import redaction
from .redaction import NOTE, Vault

# Names whose string is JSON text itself: a tool call's arguments.
_JSON_TEXT = frozenset({"arguments", "partial_json"})
# Names of strings no reader of text sees: sealed by the provider, or an id.
_LEFT_ALONE = frozenset({"encrypted_content", "signature", "thoughtSignature", "thought_signature", "id", "call_id"})


def hide(body: Any, *, note: str = "", agent: str = "", place: str = "request", keep: bool = False) -> tuple[Any, Optional[Vault]]:
    """``body`` with its secrets as placeholders, and the vault its answer is
    restored with: ``None`` when the body holds none and no answer can name
    one. ``note``: the protocol whose instructions tell the model how to use a
    placeholder (:func:`with_note`). ``agent``: the gateway's agent the
    request is counted for."""
    if not redaction.redaction_enabled():
        return body, None
    vault = redaction.new_vault()
    redaction.collect_secrets(body, vault, place)
    if redaction.nothing_to_restore(vault, body):
        return body, None
    if vault:
        redaction.note_hidden(vault, body, agent=agent, keep=keep)
        body = mapped(body, vault.hide)
        if note:
            body = with_note(body, note)
    return body, vault


#: What a tool adds to its answer when :func:`without_secrets` left something out.
LEFT_OUT = "(The text held a secret, which was left out of what was sent.)"


def without_secrets(text: str) -> tuple[str, bool]:
    """``text`` for a service that has no use for a placeholder (a web search,
    a drawing, speech), and whether secrets were left out of it."""
    if not isinstance(text, str) or not text:
        return text, False
    hidden, vault = hide(text)
    if not vault or hidden == text:
        return text, False
    return re.sub(r"[ \t]{2,}", " ", redaction._PLACEHOLDER.sub("", hidden)).strip(), True


def mapped(value: Any, fn: Any, name: str = "") -> Any:
    """``value`` with ``fn`` applied to every string but sealed ones and ids."""
    if isinstance(value, str):
        return value if name in _LEFT_ALONE else fn(value)
    if isinstance(value, dict):
        return {key: mapped(item, fn, key if isinstance(key, str) else "") for key, item in value.items()}
    if isinstance(value, list):
        return [mapped(item, fn, name) for item in value]
    return value


def protocol_of(path: str) -> str:
    """The protocol of a turn at a provider's own ``path``; ``""`` for
    another call (an embedding, an upload), which takes no instructions."""
    path = path.split("?", 1)[0].rstrip("/")
    if path.endswith("/responses"):
        return "responses"
    if path.endswith("/chat/completions"):
        return "chat"
    if path.endswith("/messages"):
        return "anthropic"
    if path.endswith((":generateContent", ":streamGenerateContent")):
        return "gemini"
    return ""


def with_note(body: Any, protocol: str) -> Any:
    """``body`` with the paragraph that tells the model how to use placeholders."""
    if not isinstance(body, dict) or NOTE in json.dumps(body, ensure_ascii=False):
        return body
    body = dict(body)
    if protocol == "responses":
        # ``instructions`` stay the agent's: ChatGPT's own service compares them.
        items = body.get("input")
        if isinstance(items, str):
            items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": items}]}]
        body["input"] = [{"type": "message", "role": "developer", "content": [{"type": "input_text", "text": NOTE}]},
                         *(items if isinstance(items, list) else [])]
    elif protocol == "chat":
        messages = list(body.get("messages") or [])
        at = next((n for n, item in enumerate(messages)
                   if not isinstance(item, dict) or item.get("role") not in ("system", "developer")), len(messages))
        last = messages[at - 1] if at else {}
        if isinstance(last.get("content"), str):
            messages[at - 1] = {**last, "content": f"{last['content']}\n\n{NOTE}"}
        elif isinstance(last.get("content"), list):
            messages[at - 1] = {**last, "content": [*last["content"], {"type": "text", "text": NOTE}]}
        else:
            messages.insert(at, {"role": "system", "content": NOTE})
        body["messages"] = messages
    elif protocol == "anthropic":
        system = body.get("system")
        if isinstance(system, list):
            body["system"] = [*system, {"type": "text", "text": NOTE}]
        else:
            body["system"] = f"{system}\n\n{NOTE}" if system else NOTE
    elif protocol == "gemini":
        name = "system_instruction" if "system_instruction" in body else "systemInstruction"
        said = body.get(name)
        said = dict(said) if isinstance(said, dict) else {}
        said["parts"] = [*(said.get("parts") or []), {"text": NOTE}]
        body[name] = said
    return body


# The answer

def restored(value: Any, vault: Vault) -> Any:
    """A whole JSON answer with the real values."""
    return _restored(value, vault)


def _restored(value: Any, vault: Vault, name: str = "") -> Any:
    if isinstance(value, str):
        if "[[" not in value or name in _LEFT_ALONE:
            return value
        return vault.restore_json(value) if name in _JSON_TEXT else vault.restore(value)
    if isinstance(value, dict):
        return {key: _restored(item, vault, key if isinstance(key, str) else "") for key, item in value.items()}
    if isinstance(value, list):
        return [_restored(item, vault, name) for item in value]
    return value


class Events:
    """The events of one streamed answer with the real values. The start of a
    placeholder that ends a piece of text is held until the next piece, or
    sent as a piece of its own when the text ends."""

    def __init__(self, vault: Vault) -> None:
        self._vault = vault
        self._deltas = redaction._DeltaRestorer(vault)
        # Streaming texts with something held: the last event of each, and where its piece stands.
        self._last: dict[Any, tuple[dict[str, Any], tuple[Any, ...]]] = {}
        self._final = False  # the event at hand ends the text its pieces belong to

    def feed(self, event: Any) -> list[Any]:
        """The events to send for ``event``."""
        if not isinstance(event, dict):
            return [_restored(event, self._vault)]
        out = self.flush(_ends(event))
        self._final = _finishes(event)
        walked = self._walk(event, event, _ident(event), (), False, "")
        if self._final:  # what an earlier piece held goes out before the text ends
            out.extend(self.flush())
        out.append(walked)
        return out

    def flush(self, ended: Any = True) -> list[Any]:
        """The events that carry what is still held of the texts ``ended``
        names: ``True`` for every one, ``None`` for none."""
        out: list[Any] = []
        for key in [key for key in self._last if ended is True or ended is not None and key[1][0] == ended]:
            tail = self._deltas.flush(*key)
            event, path = self._last.pop(key)
            if tail:
                piece = copy.deepcopy(event)
                holder = piece
                for step in path[:-1]:
                    holder = holder[step]
                holder[path[-1]] = tail
                out.append(piece)
        return out

    def _walk(self, value: Any, event: dict[str, Any], ident: Any, path: tuple[Any, ...], streams: bool,
              name: str) -> Any:
        if isinstance(value, str):
            if name in _LEFT_ALONE or not value:
                return value
            if not streams:
                return _restored(value, self._vault, name)
            json_text = name in _JSON_TEXT or name == "delta" and "arguments" in str(event.get("type"))
            key = ("toolcall" if json_text else "text", (ident, _numbered(event, path)))
            piece = self._deltas.feed(*key, value)
            if self._final:
                piece += self._deltas.flush(*key)
            if self._deltas.holds(*key):
                self._last[key] = (event, path)
            else:
                self._last.pop(key, None)
            return piece
        if isinstance(value, dict):
            return {key: self._walk(item, event, ident, (*path, key), streams or _streaming(path, key), str(key))
                    for key, item in value.items()}
        if isinstance(value, list):
            return [self._walk(item, event, ident, (*path, at), streams, name) for at, item in enumerate(value)]
        return value


def _streaming(path: tuple[Any, ...], key: Any) -> bool:
    """Whether the strings under ``key`` are pieces of a longer text."""
    if key == "delta":
        return not path or path[0] == "choices"
    return key == "text" and bool(path) and path[0] in ("candidates", "choices")


def _ident(event: dict[str, Any]) -> Any:
    """Which part of the answer a piece belongs to."""
    for name in ("item_id", "index", "output_index"):
        if event.get(name) is not None:
            return event[name]
    return None


def _numbered(event: Any, path: tuple[Any, ...]) -> tuple[Any, ...]:
    """``path`` with a list's place replaced by the ``index`` its entry names."""
    out: list[Any] = []
    for step in path:
        event = event[step]
        out.append(event.get("index", step) if isinstance(step, int) and isinstance(event, dict) else step)
    return tuple(out)


def _ends(event: dict[str, Any]) -> Any:
    """Which texts end with ``event``: one part's, ``True`` for all, ``None``."""
    kind = str(event.get("type") or "")
    if kind == "content_block_stop" or kind.endswith(".done") and event.get("item_id"):
        return _ident(event)
    if kind.endswith((".completed", ".incomplete", ".failed", ".done")) or kind in (
            "message_delta", "message_stop", "error"):
        return True
    return None


def _finishes(event: dict[str, Any]) -> bool:
    """Whether a Chat Completions or ``generateContent`` event is an answer's last with text."""
    rows = [*(event.get("choices") or ()), *(event.get("candidates") or ())]
    return any(isinstance(row, dict) and (row.get("finish_reason") or row.get("finishReason")) for row in rows)


async def restored_bytes(chunks: AsyncIterator[bytes], content_type: str, vault: Optional[Vault]) -> AsyncIterator[bytes]:
    """An answer's bytes with the real values: server-sent events as they
    come, a JSON answer once it is whole, anything else as it is."""
    kind = (content_type or "").lower()
    if vault is None or not ("json" in kind or kind.startswith("text/event-stream")):
        async for chunk in chunks:
            yield chunk
        return
    if not kind.startswith("text/event-stream"):
        yield restored_json(b"".join([chunk async for chunk in chunks]), vault)
        return
    events = Events(vault)
    waiting = b""
    async for chunk in chunks:
        waiting += chunk
        while True:
            cut = _event_end(waiting)
            if cut is None:
                break
            block, waiting = waiting[:cut], waiting[cut:]
            for piece in _restored_block(block, events):
                yield piece
    if waiting:
        for piece in _restored_block(waiting, events):
            yield piece
    for event in events.flush():
        yield _block([], event)


def restored_json(body: bytes, vault: Optional[Vault]) -> bytes:
    """A whole JSON answer with the real values; as it came when it names none."""
    if vault is None or b"[[" not in body:
        return body
    try:
        return json.dumps(restored(json.loads(body), vault), ensure_ascii=False).encode("utf-8")
    except ValueError:
        return body


def _event_end(data: bytes) -> int | None:
    """Where the first whole event of ``data`` ends."""
    ends = [at + len(mark) for mark in (b"\n\n", b"\r\n\r\n") if (at := data.find(mark)) >= 0]
    return min(ends) if ends else None


def _restored_block(block: bytes, events: Events) -> Iterable[bytes]:
    lines = block.decode("utf-8", "replace").splitlines()
    data = "\n".join(line[5:].removeprefix(" ") for line in lines if line.startswith("data:"))
    head = [line for line in lines if line and not line.startswith("data:")]
    if data == "[DONE]":
        yield from (_block([], event) for event in events.flush())
        yield block
        return
    try:
        event = json.loads(data)
    except ValueError:
        yield block
        return
    sent = events.feed(event)
    for extra in sent[:-1]:
        yield _block(_head_of(head, extra), extra)
    yield block if sent[-1] == event else _block(head, sent[-1])


def _head_of(head: list[str], event: Any) -> list[str]:
    """The ``event:`` line of an event sent before its time: its own type."""
    kind = event.get("type") if isinstance(event, dict) else None
    return [f"event: {kind}"] if kind and any(line.startswith("event:") for line in head) else []


def _block(head: list[str], event: Any) -> bytes:
    return ("".join(f"{line}\n" for line in head) + f"data: {json.dumps(event, ensure_ascii=False)}\n\n").encode("utf-8")


__all__ = [
    "Events", "LEFT_OUT", "hide", "mapped", "protocol_of", "restored", "restored_bytes", "restored_json", "with_note",
    "without_secrets",
]
