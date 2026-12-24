"""The arguments of a tool call, read from the text a model wrote.

Every adapter whose provider sends the arguments as text reads them here once
the call has ended (:func:`read_tool_arguments`), and so does the model
gateway. While they arrive, ``json_parse.py`` shows what has come so far.

Text that is no JSON object is repaired only where it can mean one thing:

* line breaks and tabs that stand unescaped inside a string;
* a code fence around the object;
* a JSON string that holds the object;
* an object escaped once too often (``{\\"path\\": \\"a\\"}``);
* an empty object before the real one, the same object twice, and closing
  brackets after its end, which some servers add;
* missing closing brackets, when nothing is open but brackets.

Anything else is not guessed at: the call keeps no arguments and carries an
:class:`~openprogram.models.providers.types.UnreadableArguments`, so no tool
runs (``schema/validation.py``) and the model is told what it wrote and where
reading stopped. A reply that ended at its length limit is not answered this
way: the agent loop drops its calls and asks the model to go on.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, NamedTuple

from ..types import UnreadableArguments

_log = logging.getLogger(__name__)

#: How much of the text before and after the place where reading stopped the model is shown.
_SHOWN = 240
#: A value that is a secret under each name that says so.
_SAMPLE = "aB3$xY7!kQ9&"
#: What stands in the shown text for a key, token or password, as ``state/secrets/removal.py`` writes it.
_HIDDEN = "[secret removed]"

_FENCE = re.compile(r"(`{3,}|~{3,})[\w+-]*")
_ESCAPED = re.compile(r'\A\{(?:\s|\\[nrt])*\\"')
# A name and the quote its string opens with, and where such a string ends: at a quote
# that a comma, a bracket or the end follows, whatever quotes stand before it.
_NAMED = re.compile(r'(\\{0,8})"([\w.\-]{1,64})\1"\s{0,8}:\s{0,8}\1"')
_VALUE_END = re.compile(r'\\{0,8}"\s{0,8}(?:[,}\]]|\Z)|[\r\n]')
# A private key whose end the text does not have.
_OPEN_KEY = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?!.*-----END ).*", re.DOTALL)
_DECODER = json.JSONDecoder(strict=False)


class ReadArguments(NamedTuple):
    arguments: dict[str, Any]
    #: ``None`` when the arguments were read.
    unreadable: UnreadableArguments | None = None

    def fields(self) -> dict[str, Any]:
        """The fields of a tool call held as a dict."""
        if self.unreadable is None:
            return {"arguments": self.arguments}
        return {"arguments": self.arguments, "unreadable": self.unreadable}


class _NotRead(Exception):
    """Reading ``text`` stopped at ``at``."""

    def __init__(self, text: str, at: int, reason: str, ended: bool = False) -> None:
        super().__init__(reason)
        self.text, self.at, self.reason, self.ended = text, at, reason, ended


def read_tool_arguments(written: Any) -> ReadArguments:
    """``written`` as a provider sent it: the text of the arguments, or an object already."""
    if isinstance(written, dict):
        return ReadArguments(written)
    text = written if isinstance(written, str) else "" if written is None else json.dumps(written, default=str)
    try:
        return ReadArguments(_object_in(text))
    except _NotRead as problem:
        return ReadArguments({}, UnreadableArguments(text=text, reading_error=_told(problem)))


def repaired_arguments(text: str) -> dict[str, Any] | None:
    """The object ``text`` holds, repaired as :func:`read_tool_arguments` does, or ``None``."""
    try:
        return _object_in(text)
    except _NotRead:
        return None


def object_arguments(call: Any) -> dict[str, Any]:
    """The arguments of ``call`` for a receiver that takes an object and runs the tool itself.

    Unreadable ones are handed over as text, under names no tool has: the
    tool refuses them, and its caller sees what the model wrote.
    """
    unreadable = getattr(call, "unreadable", None)
    if unreadable is None:
        return call.arguments or {}
    return {"_raw": unreadable.text, "_error": unreadable.reading_error}


# Reading


def _object_in(text: str, depth: int = 0) -> dict[str, Any]:
    if not text.strip():
        return {}
    try:
        value = _DECODER.decode(text)
    except RecursionError:
        raise _NotRead(text, 0, "it is nested too deeply") from None
    except json.JSONDecodeError as error:
        failed = _NotRead(text, *_place(text, error))
    except ValueError:
        raise _NotRead(text, 0, "a number in it has too many digits") from None
    else:
        if isinstance(value, dict):
            return value
        if value is None or value == [] or value == "":
            return {}
        if isinstance(value, str) and depth < 3 and value.lstrip()[:1] in ("{", "`", "~", '"'):
            return _object_in(value, depth + 1)
        raise _NotRead(text, 0, f"it is {_kind(value)}, not an object")
    found = _repaired(text, depth)
    if found is None:
        raise failed
    return found


def _repaired(text: str, depth: int) -> dict[str, Any] | None:
    stripped = text.strip()
    fence = _FENCE.match(stripped)
    if fence is not None and depth < 3 and len(stripped) > fence.end() and stripped.endswith(fence[1]):
        return _object_in(stripped[fence.end():-len(fence[1])], depth + 1)  # what is wrong in it is what the model is told
    if not stripped.startswith("{"):
        return None
    for repair in (_unescaped, _one_object, _closed):
        try:
            found = repair(stripped)
        except (RecursionError, ValueError):
            continue
        if found is not None:
            return found
    return None


def _unescaped(text: str) -> dict[str, Any] | None:
    return repaired_arguments(_DECODER.decode(f'"{text}"')) if _ESCAPED.match(text) else None


def _one_object(text: str) -> dict[str, Any] | None:
    """The object in ``text`` when it is the only one there that holds something."""
    found: dict[str, Any] = {}
    at = 0
    while text.startswith("{", at):
        value, at = _DECODER.raw_decode(text, at)
        if value and found and value != found:
            return None
        found = found or value
        while text[at:at + 1].isspace():
            at += 1
    return found if not text[at:].strip(" \t\r\n}]") else None


def _closed(text: str) -> dict[str, Any] | None:
    """``text`` with the closing brackets it lacks. A value that was cut off stays unread:
    its last character is a digit or stands inside a string."""
    missing: list[str] = []
    in_string = escaped = False
    for char in text:
        if escaped:
            escaped = False
        elif in_string:
            escaped = char == "\\"
            in_string = char != '"'
        elif char == '"':
            in_string = True
        elif char in "{[":
            missing.append("}" if char == "{" else "]")
        elif char in "}]":
            if not missing or missing.pop() != char:
                return None
    if in_string or not missing or not text.endswith(('"', "}", "]", "true", "false", "null")):
        return None
    value = _DECODER.decode(text + "".join(reversed(missing)))
    return value if isinstance(value, dict) else None


def _kind(value: Any) -> str:
    if isinstance(value, str):
        return "a JSON string"
    if isinstance(value, list):
        return "a JSON array"
    return "true or false" if isinstance(value, bool) else "a number"


def _place(text: str, error: json.JSONDecodeError) -> tuple[int, str, bool]:
    """Where and why reading stopped, and whether the text ends too early."""
    if error.msg.startswith("Unterminated string"):
        return error.pos, "the string that begins here has no closing quote", True
    if error.msg == "Extra data" and text.startswith("{", error.pos):
        return error.pos, "a second JSON object begins here; one call takes one object", False
    ended = error.pos >= len(text.rstrip())
    if ended:
        return error.pos, "the text ends before the object is complete", True
    return error.pos, error.msg[:1].lower() + error.msg[1:], False


# What the model is told


def _told(problem: _NotRead) -> str:
    text, at = problem.text, min(problem.at, len(problem.text))
    line, column = text.count("\n", 0, at) + 1, at - text.rfind("\n", 0, at)
    before, after = _without_secrets(text, at)
    if len(before) > _SHOWN:
        before = f"[{len(before) - _SHOWN} characters left out]" + before[-_SHOWN:]
    if len(after) > _SHOWN:
        after = after[:_SHOWN] + f"[{len(after) - _SHOWN} characters left out]"
    told = [
        "The arguments of this call are not one JSON object, so nothing was run.",
        f"Reading stopped at line {line}, column {column} (character {min(at + 1, len(text))} of {len(text)}): {problem.reason}.",
    ]
    if before:
        told += ["", "You wrote, up to there:", before]
    told += ["", "And from there:" if before else "You wrote:", after or "(nothing more)", ""]
    told.append(
        "Make the call again with one complete JSON object. Inside a string, write a quote as \\\", "
        "a backslash as \\\\ and a line break as \\n."
        + (" If the text was too long for one call, split the work into several calls." if problem.ended else ""))
    return "\n".join(told)


def _without_secrets(text: str, at: int) -> tuple[str, str]:
    """``text`` before and after ``at`` without the keys, tokens and passwords in it.

    They are looked for in the whole text: in a piece of it, a value that was
    cut or whose name was left out would not be known for one. Placeholders
    of request redaction stay as the model wrote them.
    """
    spans = sorted(_secret_spans(text))
    parts: list[str] = []
    done, split = 0, None
    for start, end in spans:
        if end <= done:
            continue
        start = max(start, done)
        if split is None and at <= start:
            parts.append(text[done:at])
            split, done = len(parts), at
        parts += [text[done:start], _HIDDEN]
        done = end
        if split is None and at < end:
            split = len(parts) - 1  # reading stopped inside the value
    if split is None:
        parts.append(text[done:at])
        split, done = len(parts), at
    parts.append(text[done:])
    return "".join(parts[:split]), "".join(parts[split:])


def _secret_spans(text: str) -> list[tuple[int, int]]:
    from openprogram.state.secrets import choices
    from openprogram.state.secrets.shapes import field_secret, find_secrets

    values = {secret.value for secret in find_secrets(text)}
    try:
        values.update(value for value, _name in choices.own_values(text))
    except Exception:  # noqa: BLE001 - the shapes still hold
        _log.debug("the user's own entries were not looked for", exc_info=True)
    spans = [match.span() for value in values if value for match in re.finditer(re.escape(value), text)]
    spans += [match.span() for match in _OPEN_KEY.finditer(text)]
    # A password with a quote in it, which is what such text often breaks on.
    for match in _NAMED.finditer(text):
        if field_secret(match[2], _SAMPLE):
            ends = _VALUE_END.search(text, match.end(), match.end() + 512)
            end = ends.start() if ends is not None else min(len(text), match.end() + 512)
            if field_secret(match[2], text[match.end():end]):
                spans.append((match.end(), end))
    return spans


__all__ = ["ReadArguments", "object_arguments", "read_tool_arguments", "repaired_arguments"]
