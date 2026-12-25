"""Request redaction: keys, tokens and passwords never reach the provider.

Before a request leaves, every API key, token, password and private key in the
system prompt, messages and tool definitions is replaced by a placeholder such
as ``[[SECRET_3f9a1c2b]]``. The reply gets the real values back in text,
thinking and tool-call arguments, so the transcript and the tools the model
calls see the original values. ``state/secrets/shapes.py`` says what counts as
a secret, ``state/secrets/choices.py`` what the user added and what the model
may see, and ``state/secrets/hidden.py`` keeps what was hidden where, without
the values.

It applies where every model call passes (``streaming/stream.py``,
:func:`restored_events`), to the stream function a caller of the agent loop
brings (:func:`redacting_stream_fn`) and to the model gateway's requests
before they are routed (``models/gateway/masking.py``). Requests that are no
conversation, or that are passed on as an agent wrote them, are
``raw_requests.py``'s. A request that was redacted already holds nothing more
to replace and passes through.

A placeholder is made from its value: an HMAC under a key kept in this
profile (``choices.placeholder_key``). A value has the same placeholder in every
request, whatever stands before it, so prompt caches keep working and text the
provider wrote or sealed earlier (signed thinking, encrypted reasoning, a
server-side summary) still names the right value. For requests that no longer
contain them, values are kept in memory (:data:`_seen`), and those of a request
with sealed text also encrypted in the profile (``hidden.kept``).

On unless ``privacy.redact_requests`` is off. Mail addresses are replaced only
with ``privacy.redact_emails`` on.
"""

from __future__ import annotations

import json
import re
import threading
import time
import weakref
from collections import OrderedDict
from functools import lru_cache
from typing import Any, AsyncIterator, Callable, Iterable, Iterator, NamedTuple

from pydantic import BaseModel

from openprogram.state.secrets import choices, hidden
from openprogram.state.secrets.shapes import Secret, field_secret, find_secrets

from ..shared.message_history import history
from ..types import Context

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
    # What the model is told of arguments it wrote wrongly, with the placeholders as it wrote them.
    "reading_error",
})

# Names of strings a provider sealed, in a request's own JSON: never words.
_SEALED_NAMES = frozenset({"encrypted_content", "signature", "thoughtSignature", "thought_signature", "b64_json"})

# Every value replaced so far in this process, by its placeholder, and whose
# requests held it (Vault): a reply may name one from sealed reasoning whose
# source has left the conversation.
_SEEN_MOST = 4096
_seen: "OrderedDict[str, tuple[str, frozenset[str]]]" = OrderedDict()
# What find_secrets found in a long text, by its length and hash: a
# conversation's texts are read again for every request.
_FOUND_MOST = 8192
_found: "OrderedDict[tuple[int, int], tuple[Secret, ...]]" = OrderedDict()
# Messages already replaced, by the id of the original (_replaced). An entry
# goes with its original.
_MESSAGES_MOST = 2048
_messages: "OrderedDict[int, tuple[weakref.ref[Any], frozenset[tuple[str, str]], Any]]" = OrderedDict()
# Placeholders a reply named that stand for no known value, and those that are
# text of a request themselves (a page about redaction): only the first are
# errors in a tool call (misnamed_placeholder).
_unknown: "OrderedDict[str, None]" = OrderedDict()
_literal: "OrderedDict[str, None]" = OrderedDict()
_lock = threading.Lock()
_key: tuple[str, bytes] | None = None


def _placeholder_key() -> bytes:
    return choices.placeholder_key()


def _secrets_in(text: str) -> tuple[Secret, ...]:
    if len(text) < 512:
        return tuple(find_secrets(text))
    known = (len(text), hash(text))
    with _lock:
        hit = _found.get(known)
        if hit is not None:
            _found.move_to_end(known)
            return hit
    found = tuple(find_secrets(text))
    with _lock:
        _found[known] = found
        while len(_found) > _FOUND_MOST:
            _found.popitem(last=False)
    return found


# A placeholder stands inside a quoted string of source code or JSON: after an
# opening quote that follows ``:``, ``=`` with spaces around it, ``=>`` or an
# opening bracket. ``KEY="…"`` of a shell script takes a value as it is.
_QUOTED = re.compile(r"""(?:[:,(\[{]\s{0,8}|\s=\s{1,8}|=>\s{0,8})(\\*)"\Z""")
# The start of the line a placeholder stands in, where a value's other lines
# need it too: a line a patch adds or removes, or an indented line of its own.
_LINE_START = re.compile(r"(?:\A|\n)(?:(\+)[^\n]*|(-)|([ \t]+))\Z")
# A placeholder a model changed: without its brackets, or with a space.
_ALTERED = re.compile(r"(?<![A-Za-z0-9_])SECRET[_ -]([0-9a-f]{8})(?![A-Za-z0-9_])")
#: How much of the text before a placeholder tells where it stands.
_BEFORE = 200


def fitted(value: str, before: str) -> str:
    """``value`` as it has to stand after ``before``: a private key's line
    breaks and a password's quotes escaped inside a string of JSON or source
    code, the lines of a key given a patch's ``+`` or a block's indentation,
    and a key taken from a string with its line breaks put back where it
    stands alone. Every other value stands as it was found."""
    if "\n" in value or re.search(r'(?<!\\)"', value):
        quoted = _QUOTED.search(before)
        if quoted is not None:
            for _ in range(1 + len(quoted.group(1))):
                value = json.dumps(value, ensure_ascii=False)[1:-1]
            return value
        line = _LINE_START.search(before)
        start = next(filter(None, line.groups()), "") if line is not None else ""
        following = value.split("\n")[1:]
        if start and following and not all(text.startswith(start) for text in following):
            return value.replace("\n", "\n" + start)
    elif value.startswith("-----BEGIN") and "\\n" in value and (not before or before.endswith("\n")):
        return value.replace("\\r", "").replace("\\n", "\n")
    return value


# A document written inside a command: what stands there is no shell word.
_DOCUMENT = re.compile(r"<<|@['\"]\s*\n")


def fitted_command(value: str, before: str, *, powershell: bool) -> str:
    """``value`` as it has to stand in a shell command after ``before``, so
    that the program gets the value itself: what a quoted word reads as its
    end, a variable or an escape is escaped."""
    quote = "" if _DOCUMENT.search(before) else _open_quote(before, powershell=powershell)
    if quote == "'":
        return fitted(value, before[-_BEFORE:]).replace("'", "''" if powershell else "'\\''")
    if quote == '"' and "\n" not in value:
        if before.endswith('\\"'):  # JSON in the word
            value = json.dumps(value, ensure_ascii=False)[1:-1]
        return re.sub(r'([`"$])', r"`\1", value) if powershell else re.sub(r'([\\"$`])', r"\\\1", value)
    return fitted(value, before[-_BEFORE:])


def _open_quote(before: str, *, powershell: bool) -> str:
    """The quote a shell command that starts with ``before`` goes on inside, or ``""``."""
    quote, skip = "", False
    for char in before:
        if skip:
            skip = False
        elif quote == "'":
            quote = "" if char == "'" else quote
        elif char == ("`" if powershell else "\\"):
            skip = True
        elif char == quote:
            quote = ""
        elif not quote and char in "'\"":
            quote = char
    return quote


def _string_before(text: str) -> str:
    """What stands before the end of ``text`` in the JSON string it breaks
    off in, decoded; ``text`` is the end of a longer JSON text."""
    opening = None
    for match in re.finditer(r'\\.|"', text, re.DOTALL):
        if match.group(0) == '"':
            opening = match.end() if opening is None or opening == -1 else -1
    part = text[opening:] if opening not in (None, -1) else text
    for start in range(min(7, len(part) + 1)):  # the cut may stand inside an escape
        try:
            return json.loads(f'"{part[start:]}"')
        except ValueError:
            continue
    return ""


class _Found(NamedTuple):
    """What a message, or another part of a request, holds."""

    secrets: tuple[Secret, ...]
    #: Placeholders that are text of the part itself.
    placeholders: tuple[str, ...]
    #: What the part is, of a message; empty for others.
    place: str = ""


class _Finder(NamedTuple):
    """Looks for secrets in one part of a request. Two finders are equal when
    they find the same, so a conversation keeps what was found in its messages
    until the settings change (``shared/list_values.py``)."""

    #: ``choices.own_entries``.
    own: tuple[Any, ...]
    emails: bool

    def __call__(self, part: Any) -> _Found | None:
        """The secrets of ``part``, in the order they stand; ``None`` when it
        holds none."""
        secrets: list[Secret] = []
        placeholders: list[str] = []
        for field, text in _model_texts(part):
            if "[[" in text:
                placeholders += _PLACEHOLDER.findall(text)
            if self.own:
                secrets += [Secret(value, "own", name) for value, name in choices.own_values(text, self.own)]
            secrets += _secrets_in(text)
            if self.emails and "@" in text:
                secrets += [Secret(match.group(0), "email") for match in _EMAIL.finditer(text)]
            named = field_secret(field, text) if field else ""
            if named:
                secrets.append(Secret(named, "named", field))
        if not secrets and not placeholders:
            return None
        role = getattr(part, "role", None)
        return _Found(tuple(secrets), tuple(placeholders), _PLACES.get(role, "request") if role else "")


_PLACES = {"user": "message", "assistant": "reply", "toolResult": "tool_result"}


class _Replacer(NamedTuple):
    """Puts placeholders into a message, also where nothing around a value says
    that it is a secret. Equal for the same values, as :class:`_Finder`."""

    #: Each value with its placeholder.
    hidden: frozenset[tuple[str, str]]

    def __call__(self, message: Any) -> Any:
        """``message`` with placeholders; ``None`` when it holds no value."""
        texts = list(_strings(message))
        held = frozenset([pair for pair in self.hidden for text in texts if pair[0] in text])
        return _replaced(message, held) if held else None


class Vault:
    """The real values one provider call replaced, by their placeholders.

    ``agent`` is the outside agent of the model gateway the call is made for,
    empty for a call of OpenProgram's own. A reply gets back a value of the
    call itself or of an earlier one for the same agent, never one that another
    agent's requests or OpenProgram's own conversations held."""

    def __init__(self, *, emails: bool = False, allowed: frozenset[str] = frozenset(), agent: str = "") -> None:
        self._agent = agent
        self._emails = emails
        self._allowed = allowed
        self._shown: set[str] = set()  # values the user lets the model see
        self._by_value: dict[str, str] = {}
        self._by_placeholder: dict[str, str] = {}
        self._pattern: re.Pattern[str] | None = None
        #: What was found, by placeholder id: ``hidden.note`` takes it.
        self.found: dict[str, dict[str, Any]] = {}

    def __bool__(self) -> bool:
        return bool(self._by_value)

    def values(self) -> frozenset[str]:
        return frozenset(self._by_value)

    def replacer(self) -> _Replacer:
        """What puts the vault's placeholders into messages."""
        return _Replacer(frozenset(self._by_value.items()))

    def add(self, value: str, kind: str = "named", *, name: str = "", place: str = "") -> None:
        """Replace ``value`` from now on, wherever it stands."""
        if value in self._by_value or value in self._shown:
            return
        mac = choices.digest(value, _placeholder_key())
        if mac in self._allowed:
            self._shown.add(value)
            return
        prefix = "EMAIL" if kind == "email" else "SECRET"
        for at in range(0, len(mac) - 8):
            placeholder = f"[[{prefix}_{mac[at:at + 8]}]]"
            if self._by_placeholder.get(placeholder, value) == value:
                break
        self._by_value[value] = placeholder
        self._by_placeholder[placeholder] = value
        self.found[placeholder] = {"value": value, "digest": mac, "kind": kind, "name": name, "place": place}
        self._pattern = None
        _keep_seen(placeholder, value, self._agent)

    def finder(self) -> _Finder:
        """What looks for secrets as the settings are now."""
        return _Finder(choices.own_entries(), self._emails)

    def take(self, found: _Found | None, place: str = "") -> None:
        """Take what a :class:`_Finder` found into the vault."""
        if found is None:
            return
        place = place or found.place
        if place != "reply" and found.placeholders:
            _remember(_literal, found.placeholders)
        for secret in found.secrets:
            self.add(secret.value, secret.kind, name=secret.name, place=place)

    def collect(self, text: str, place: str = "") -> None:
        """Take every secret in ``text`` into the vault."""
        self.take(self.finder()(text), place)

    def hide(self, text: str) -> str:
        """``text`` with every value of the vault as its placeholder, also
        where nothing around it says that it is a secret."""
        if not text or not self._by_value:
            return text
        if self._pattern is None:
            self._pattern = _any_of(self._by_value)
        if not any(value in text for value in self._by_value):
            return text
        return self._pattern.sub(lambda m: self._by_value[m.group(0)], text)

    def redact(self, text: str) -> str:
        self.collect(text)
        return self.hide(text)

    def _value(self, placeholder: str) -> str:
        value = self._by_placeholder.get(placeholder)
        if value is None:
            with _lock:
                seen, agents = _seen.get(placeholder, ("", frozenset()))
            if self._agent in agents:
                value = seen
        if value is None:
            value = hidden.kept(placeholder, self._agent)
            if value is None:
                _remember(_unknown, [placeholder])
                return placeholder
            _keep_seen(placeholder, value, self._agent)
        return value

    def restore(self, text: str, before: str = "") -> str:
        """``text`` with the real values. ``before``: the end of the text it
        continues."""
        if not text or "[[" not in text:
            return text
        return _PLACEHOLDER.sub(lambda m: fitted(
            self._value(m.group(0)), (before + text[max(0, m.start() - _BEFORE):m.start()])[-_BEFORE:]), text)

    def restore_json(self, text: str, before: str = "") -> str:
        """:meth:`restore` inside a JSON text: a private key's line breaks and
        a password's quotes keep it valid."""
        if not text or "[[" not in text:
            return text

        def value(match: re.Match[str]) -> str:
            ahead = (before + text[max(0, match.start() - _BEFORE):match.start()])[-_BEFORE:]
            return json.dumps(fitted(self._value(match.group(0)), _string_before(ahead)), ensure_ascii=False)[1:-1]
        return _PLACEHOLDER.sub(value, text)


    def restore_command(self, command: str) -> str:
        """:meth:`restore` in a shell command (:func:`fitted_command`)."""
        from openprogram.host._platform.command_shell import resolve_shell

        def value(match: re.Match[str]) -> str:
            real = self._value(match.group(0))
            if real == match.group(0) or real.isalnum():
                return real
            return fitted_command(real, command[:match.start()], powershell=bool(resolve_shell().is_powershell))
        return _PLACEHOLDER.sub(value, command)


def _keep_seen(placeholder: str, value: str, agent: str) -> None:
    """Remember that a request of ``agent`` held ``value``."""
    with _lock:
        known, agents = _seen.get(placeholder, (value, frozenset()))
        # Two values with one placeholder: the later one, for those that have it.
        _seen[placeholder] = value, (agents if known == value else frozenset()) | {agent}
        _seen.move_to_end(placeholder)
        while len(_seen) > _SEEN_MOST:
            _seen.popitem(last=False)


def _any_of(values: Iterable[str]) -> re.Pattern[str]:
    """Matches each of ``values``, a longer one before a shorter one it holds."""
    return re.compile("|".join(map(re.escape, sorted(values, key=len, reverse=True))))


def _remember(held: "OrderedDict[str, None]", placeholders: list[str]) -> None:
    with _lock:
        for placeholder in placeholders:
            held[placeholder] = None
            held.move_to_end(placeholder)
        while len(held) > _SEEN_MOST:
            held.popitem(last=False)


def misnamed_placeholder(arguments: Any) -> str:
    """Why a tool call must not run as the model wrote it: its arguments
    still name a placeholder, which would end up in a file or a command in
    place of the value. ``""`` for every other call, also where the
    placeholder is text the conversation holds itself."""
    if isinstance(arguments, dict):
        return next(filter(None, map(misnamed_placeholder, arguments.values())), "")
    if isinstance(arguments, (list, tuple)):
        return next(filter(None, map(misnamed_placeholder, arguments)), "")
    if not isinstance(arguments, str) or "SECRET" not in arguments and "[[EMAIL_" not in arguments:
        return ""
    for placeholder in _PLACEHOLDER.findall(arguments):
        with _lock:
            wrong = placeholder in _unknown and placeholder not in _literal
        if wrong:
            return (f"{placeholder} stands for no value in this conversation, so nothing was run. Read the file or "
                    "message that holds the value again and copy its placeholder exactly. If this text itself is "
                    "meant, send the same call again.")
    for match in _ALTERED.finditer(_PLACEHOLDER.sub("", arguments)):
        placeholder = f"[[SECRET_{match.group(1)}]]"
        with _lock:
            known = placeholder in _seen
        if known:
            return (f"The arguments hold {match.group(0)!r}, which is not replaced by the value, so nothing was run. "
                    f"Write {placeholder} exactly, brackets included.")
    return ""


@lru_cache(maxsize=None)
def _read_fields(model: type[BaseModel]) -> tuple[str, ...]:
    """The fields of ``model`` that are walked, worked out once for the class."""
    return tuple(name for name in model.model_fields if name not in _SKIP_FIELDS)


#: What holds no text and nothing else to walk.
_NO_TEXT = (type(None), bool, int, float)


def map_strings(value: Any, fn: Callable[[str], str]) -> Any:
    """A copy of ``value`` with ``fn`` applied to every model-visible string
    (pydantic models, dicts and lists walked; model fields named in
    :data:`_SKIP_FIELDS` kept as they are). Unchanged parts are shared."""
    if isinstance(value, str):
        new = fn(value)
        return value if new == value else new
    if isinstance(value, BaseModel):
        update = {}
        for name in _read_fields(type(value)):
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


def _strings(value: Any) -> Iterator[str]:
    """Every string :func:`map_strings` applies its function to."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, BaseModel):
        for name in _read_fields(type(value)):
            yield from _strings(getattr(value, name))
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _model_texts(value: Any, texts: list[tuple[str, str]] | None = None) -> list[tuple[str, str]]:
    """``(name, text)`` of every string secrets are looked for in, as
    :func:`map_strings` walks them; ``name`` is the dict key a string stands
    under, or empty. Signed thinking is left out: a value the model made up
    there was the provider's own already, and changing it breaks the
    signature. A value known from elsewhere is still replaced in it. Files
    in base64 are left out too. ``texts``: the list they are added to."""
    texts = [] if texts is None else texts
    if isinstance(value, str):
        parts = [("", value)]
    elif isinstance(value, dict):
        if value.get("signature") and "thinking" in value or value.get("thought") and value.get("thoughtSignature"):
            return texts
        file = "mime_type" in value or "mimeType" in value or "media_type" in value
        parts = [(name if isinstance(name, str) else "", item) for name, item in value.items()
                 if name not in _SEALED_NAMES and not (file and name == "data")]
    elif isinstance(value, list):
        parts = [("", item) for item in value]
    elif isinstance(value, BaseModel) and not value.__dict__.get("thinking_signature"):
        parts = [("", getattr(value, name)) for name in _read_fields(type(value))]
    else:
        return texts
    for name, item in parts:
        if isinstance(item, str):
            if not (item.startswith("data:") and ";base64," in item[:200]):
                texts.append((name, item))
        elif not isinstance(item, _NO_TEXT):
            _model_texts(item, texts)
    return texts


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
        self._pending: dict[Any, str] = {}
        self._before: dict[Any, str] = {}

    def feed(self, kind: str, index: Any, delta: str) -> str:
        key = (kind, index)
        text = self._pending.pop(key, "") + delta
        cut = _unfinished_tail(text)
        if cut < len(text):
            self._pending[key] = text[cut:]
            text = text[:cut]
        return self._restored(kind, index, text)

    def flush(self, kind: str, index: Any) -> str:
        return self._restored(kind, index, self._pending.pop((kind, index), ""))

    def holds(self, kind: str, index: Any) -> bool:
        return (kind, index) in self._pending

    def _restored(self, kind: str, index: Any, text: str) -> str:
        before = self._before.get((kind, index), "")
        self._before[(kind, index)] = (before + text)[-_BEFORE:]
        # A tool call's deltas are pieces of its arguments' JSON text.
        return self._vault.restore_json(text, before) if kind == "toolcall" else self._vault.restore(text, before)

    def reset(self) -> None:
        """Forget every held tail: the reply they belonged to is void."""
        self._pending.clear()
        self._before.clear()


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


def collect_secrets(value: Any, vault: Vault, place: str = "") -> None:
    """Take every secret in ``value`` (a context, a JSON body) into ``vault``."""
    vault.take(vault.finder()(value), place)


def _collect_context(context: Any, vault: Vault) -> None:
    """:func:`collect_secrets` of each part, noting which part it was. The
    conversation comes first: a value it shares with a tool's description is
    the conversation's. A message is searched once, by the first request that
    holds it (``shared/message_history.py``)."""
    for found in dict.fromkeys(history(context.messages).where(vault.finder())[1]):
        vault.take(found)
    collect_secrets(context.system_prompt or "", vault, "instructions")
    collect_secrets(context.tools, vault, "tools")


def redact_context(context: Any, vault: Vault) -> Any:
    """``context`` with its secrets as placeholders, and the model told how to
    use them; ``context`` itself when it holds none."""
    _collect_context(context, vault)
    if not vault:
        return context
    system = vault.hide(context.system_prompt or "")
    messages = list(context.messages)
    for at, message in zip(*history(context.messages).where(vault.replacer())):
        messages[at] = message
    return context.model_copy(update={
        "system_prompt": f"{system}\n\n{NOTE}" if system else NOTE,
        "messages": messages,
        "tools": map_strings(context.tools, vault.hide),
    })


def _replaced(message: Any, held: frozenset[tuple[str, str]]) -> Any:
    """``message`` with a placeholder for each value of ``held``, those that
    stand in it. The same object for the same message and values, also after
    another secret joined the conversation, because what readers work out for a
    message is kept with the object (``shared/message_history.py``)."""
    key = id(message)
    with _lock:
        kept = _messages.get(key)
        if kept is not None and kept[0]() is message and kept[1] == held:
            _messages.move_to_end(key)
            return kept[2]
    placeholders = dict(held)
    pattern = _any_of(placeholders)
    out = map_strings(message, lambda text: pattern.sub(lambda match: placeholders[match.group(0)], text))
    # The callback takes no lock: a message may be collected while this thread holds it.
    original = weakref.ref(message, lambda _gone: _messages.pop(key, None))
    with _lock:
        _messages[key] = (original, held, out)
        while len(_messages) > _MESSAGES_MOST:
            _messages.popitem(last=False)
    return out


def redacted_text(text: str) -> str:
    """``text`` for a request whose reply names nothing from it (a token
    count); as it is with request redaction off."""
    return new_vault().redact(text) if redaction_enabled() else text


def _sealed(value: Any) -> bool:
    """Whether a request carries text only its provider can read."""
    if isinstance(value, dict):
        if value.get("encrypted_content") or value.get("signature") or value.get("thoughtSignature"):
            return True
        parts: Iterable[Any] = value.values()
    elif isinstance(value, list):
        parts = value
    elif isinstance(value, BaseModel):
        if value.__dict__.get("thinking_signature") or value.__dict__.get("encrypted_content"):
            return True
        parts = [getattr(value, name) for name in _read_fields(type(value))]
    else:
        return False
    for part in parts:
        if not isinstance(part, (str, *_NO_TEXT)) and _sealed(part):
            return True
    return False


def _request_sealed(request: Any) -> bool:
    """:func:`_sealed` of a request. Of a conversation, each message is looked
    at once, and nothing else: instructions and tool definitions are written
    here, not by a provider."""
    if isinstance(request, Context):
        return bool(history(request.messages).where(_sealed)[0])
    return _sealed(request)


# Conversations whose kept values this process has read, and the day it did.
_recalled: dict[str, str] = {}


def _recall(session: str) -> None:
    """Read what an earlier process kept for ``session``'s sealed text, before its first
    request of a day; what is read counts as used."""
    today = time.strftime("%Y-%m-%d")
    if not session or _recalled.get(session) == today:
        return
    _recalled[session] = today
    kept = hidden.kept_values(session)
    if kept:
        hidden.still_used(session)
    for placeholder, value in kept.items():
        _keep_seen(placeholder, value, "")


def nothing_to_restore(vault: Vault, request: Any = None) -> bool:
    """No reply can hold a placeholder: the request has none, this process
    has made none, and nothing in it is sealed."""
    return not vault and not _seen and not _request_sealed(request)


def note_hidden(vault: Vault, request: Any, *, agent: str = "", keep: bool = False) -> None:
    """Record what this request hid: under its conversation, or under
    ``agent`` for one of the model gateway. The values are not recorded."""
    if not vault:
        return
    session = f"{hidden.AGENT}{agent}" if agent else _session()
    private = bool(session) and not agent and _is_private(session)
    hidden.note(session, vault.found, private=private, keep=keep or _request_sealed(request))


def prepared(context: Any) -> tuple[Any, Vault | None]:
    """A conversation's request as it leaves, and the vault its reply is
    restored with: ``None`` when there is nothing to put back. It reads the
    disk and long texts, so a caller on an event loop runs it on a thread."""
    if not redaction_enabled():
        return context, None
    vault = new_vault(agent=_gateway_agent())
    sent = redact_context(context, vault)
    if _request_sealed(context):
        _recall(_session())
    if nothing_to_restore(vault, context):
        return context, None
    note_hidden(vault, context)
    return sent, vault


def _session() -> str:
    from ..usage_port import request_context

    return getattr(request_context(), "session_id", None) or ""


#: The usage kinds of the calls the gateway makes for an outside agent, whose name is the call's
#: label: its turn, and the advisor's reading of it (``models/gateway/advisor.py``).
_AGENT_CALLS = frozenset({"harness", "advisor"})


def _gateway_agent() -> str:
    """The outside agent whose turn the model gateway makes this call for, or empty."""
    from ..usage_port import request_context

    here = request_context()
    return str(getattr(here, "call_label", None) or "") if getattr(here, "call_kind", None) in _AGENT_CALLS else ""


def _session_field(session: str, name: str) -> Any:
    """A field of the conversation's record; ``None`` when it has none, or there is no such conversation."""
    from openprogram.state.store.session.session_store import default_store

    return (default_store().get_session(session) or {}).get(name)


def _is_private(session: str) -> bool:
    try:
        return bool(_session_field(session, "private"))
    except Exception:  # noqa: BLE001 - not known: treated as private, so nothing of it is stored
        return True


def redacting_stream_fn(base_stream_fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a ``stream_fn`` so each call sends a redacted context and streams
    back restored events. A request with nothing to redact passes through."""

    def _fn(model: Any, context: Any, options: Any):
        redacted, vault = prepared(context)
        if vault is None:
            return base_stream_fn(model, context, options)
        return restoring_stream(base_stream_fn(model, redacted, options), vault)

    return _fn


def _commands_restored(value: Any, vault: Vault) -> Any:
    """``value`` (a tool call, or a message with some) with the real values in the shell commands its calls run."""
    arguments = getattr(value, "arguments", None)
    if isinstance(arguments, dict):
        commands = {name: vault.restore_command(text) for name in ("command", "cmd")
                    if isinstance(text := arguments.get(name), str) and "[[" in text}
        return value.model_copy(update={"arguments": {**arguments, **commands}}) if commands else value
    content = getattr(value, "content", None)
    if isinstance(content, list):
        blocks = [_commands_restored(block, vault) for block in content]
        if any(new is not old for new, old in zip(blocks, content)):
            return value.model_copy(update={"content": blocks})
    return value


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
                update[name] = map_strings(_commands_restored(getattr(ev, name), vault), restore)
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
            out.exhaust()  # The loop knows a reply that was cut off by its missing end.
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


def _project() -> str:
    session = _session()
    try:
        return str(_session_field(session, "project_id") or "") if session else ""
    except Exception:  # noqa: BLE001 - not known: nothing allowed for a project applies
        return ""


def new_vault(*, agent: str = "") -> Vault:
    """An empty vault that follows the settings and what the user allows here;
    ``agent`` as :class:`Vault` has it."""
    from ..usage_port import request_context

    allowed = choices.allowed_digests(_project)
    here = request_context()
    session, execution = getattr(here, "session_id", None), getattr(here, "execution_id", None)
    if session and execution:
        allowed |= hidden.once_digests(session, execution)
    return Vault(emails=_setting("redact_emails", False), allowed=allowed, agent=agent)


def hiding_rules() -> tuple[Any, ...]:
    """What decides which values a request made here hides: the settings, the
    user's own entries, and what the model may see. Two requests of one text
    hide the same values when their rules are equal. Nothing is taken: an
    allowance for one turn counts only for the turn that has it."""
    from ..usage_port import request_context

    if not redaction_enabled():
        return ()
    here = request_context()
    once = hidden.shown_once(getattr(here, "session_id", None) or "", getattr(here, "execution_id", None) or "")
    return _setting("redact_emails", False), choices.own_entries(), choices.allowed_digests(_project) | once


__all__ = [
    "NOTE",
    "Vault",
    "collect_secrets",
    "fitted",
    "fitted_command",
    "hiding_rules",
    "map_strings",
    "misnamed_placeholder",
    "new_vault",
    "note_hidden",
    "nothing_to_restore",
    "prepared",
    "redact_context",
    "redacted_text",
    "redacting_stream_fn",
    "redaction_enabled",
    "restored_events",
    "restoring_stream",
]
