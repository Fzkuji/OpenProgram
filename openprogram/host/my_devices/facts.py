"""Signed envelopes: the facts of the list, and the card on which a device says how it is reached.

An envelope is ``{"b": body, "s": signature}``: the JSON body as bytes in
base64url and the signature of the device that wrote it, a fact's ``on`` or
a card's ``key``. The bytes are kept and passed on as they came, never
written anew, so what a newer version added survives an older one. A fact's
number is the start of the SHA-256 of the signed bytes.

A fact or card of an unknown version, or a fact of an unknown type, opens
too: it is kept and passed on, and has no effect (``rules.known``).
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from openprogram.host.my_devices import key

FACT, CARD = "fact", "card"
# Of the body. A removal names at most every fact of a full list twice, which stays below the size of a frame.
MAX_BYTES = {FACT: 160 * 1024, CARD: 8 * 1024}
MAX_WAYS = 8
_LIST = re.compile(r"[0-9a-f]{32}")
_NONCE = re.compile(r"[0-9a-f]{16}")


def is_id(value: object) -> bool:
    """Whether this is the id of a list or the number of a fact."""
    return isinstance(value, str) and bool(_LIST.fullmatch(value))


def _numbers(value: object) -> bool:
    return isinstance(value, list) and all(map(is_id, value))


def _count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53


def _text(value: object) -> bool:
    # Encoded once: half a character pair could be read, but never be written again.
    return isinstance(value, str) and value.encode("utf-8") is not None


_ANY_FACT = {"list": is_id, "on": key.is_key}
_EVERY_FACT = {**_ANY_FACT, "id": key.is_key, "by": key.is_key, "at": _count, "re": _numbers,
               "n": lambda value: isinstance(value, str) and bool(_NONCE.fullmatch(value))}
_FACTS = {"add": {**_EVERY_FACT, "kind": _text},
          "remove": {**_EVERY_FACT, "ends": _numbers, "knew": _numbers, "lost": lambda value: isinstance(value, bool)}}
_ANY_CARD = {"key": key.is_key, "rev": _count}
_CARD = {**_ANY_CARD, **dict.fromkeys(("label", "kind", "name", "system", "profile", "owner"), _text),
         "ways": lambda value: isinstance(value, list) and len(value) <= MAX_WAYS and all(
             isinstance(way, dict) and _text(way.get("way")) and _text(way.get("url")) for way in value)}


def number(type: str, envelope: dict[str, str]) -> str:
    """The number of an envelope's body; nothing is checked but its form and size."""
    return hashlib.sha256(key.signed_bytes(type, _text_of(type, envelope))).hexdigest()[:32]


def _text_of(type: str, envelope: Any) -> str:
    if not isinstance(envelope, dict) or not isinstance(coded := envelope.get("b"), str):
        raise ValueError("not an envelope")
    if len(coded) > MAX_BYTES[type] * 4 // 3 + 4:
        raise ValueError("the envelope is too large")
    return key.unb64(coded).decode("utf-8")


def body(type: str, envelope: dict[str, str]) -> dict[str, Any]:
    """The body of an envelope that was checked before (``open_``)."""
    try:
        found = json.loads(_text_of(type, envelope))
    except RecursionError as exc:
        raise ValueError("the envelope is nested too deeply") from exc
    if not isinstance(found, dict):
        raise ValueError("the envelope holds no object")
    return found


def seal(type: str, body: dict[str, Any]) -> dict[str, str]:
    """``body`` signed by this computer."""
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return {"b": key.b64(text.encode("utf-8")), "s": key.sign(type, text)}


def open_(type: str, envelope: Any) -> tuple[str, dict[str, Any]]:
    """The number and body of an envelope whose signature and fields are right; ``ValueError`` otherwise."""
    found = body(type, envelope)
    if type == CARD:
        fields, signer = _CARD if found.get("v") == 1 else _ANY_CARD, found.get("key")
    else:
        kind = found.get("t") if found.get("v") == 1 else None
        fields, signer = _FACTS.get(kind, _ANY_FACT) if isinstance(kind, str) else _ANY_FACT, found.get("on")
    for name, right in fields.items():
        if not right(found.get(name)):
            raise ValueError(f"the field {name} is missing or malformed")
    if not key.check(signer, envelope.get("s"), type, _text_of(type, envelope)):
        raise ValueError("the signature is not the writer's")
    return number(type, envelope), found


__all__ = ["CARD", "FACT", "MAX_WAYS", "body", "is_id", "number", "open_", "seal"]
