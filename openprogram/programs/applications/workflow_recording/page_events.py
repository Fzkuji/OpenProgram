"""Steps recorded in the App's browser: checked, cleaned and as the action that repeats them.

The desktop shell records them in the page
(``apps/desktop/main/web-views/webtab-recorder-preload.js``) and sends them to
``POST /api/recordings/{id}/steps``. An element is named by its role and its
accessible name, as ``computer_use`` finds it again, never by its position.

What a page says is data from outside: every field is typed and cut here. The
page's side never sends what was typed into a password field; what looks like
a key or a token in any other field, or in an address, is taken out here.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

#: The most events one request brings.
MAX_EVENTS = 100
#: The kinds a page or the shell reports. ``page`` is an address that was
#: opened, ``landed`` one that a step led to, ``tab`` another tab shown,
#: ``embedded`` a click into a page inside the page.
KINDS = ("click", "fill", "key", "file", "page", "landed", "tab", "embedded")

#: The same words as in ``webtab-recorder-preload.js``.
_SECRET_NAME = re.compile(
    r"pass(word|code|phrase)|secret|\bpin\b|one.?time|\botp\b|verification code|security code|\bcv[cv]\b|card number|"
    r"api.?key|access.?token|passwor[dt]|kennwort|mot de passe|contrase[nñ]a|\bsenha\b|парол|パスワード|暗証|認証コード|"
    r"비밀번호|인증번호|密码|密碼|口令|验证码|驗證碼|安全码|安全碼|卡号|卡號|密钥|密鑰", re.IGNORECASE)
#: What a role is written with; anything else a page says there is no role.
_ROLE = re.compile(r"[a-z][a-z ]{0,39}")
_SECRET_PARAMETER = re.compile(
    r"(?i)^(.*[-_.])?(token|key|apikey|secret|password|pwd|passwd|auth|code|state|nonce|sig|signature|session|(php|j)?sess(ion)?[-_]?id|"
    r"sid|ticket|assertion|credential|jwt|otp)$")
_REMOVED = "[removed]"


def _line(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, (str, int, float)) else ""


def without_secrets(text: str) -> str:
    """``text`` with everything that has the shape of a key, a token or a password taken out."""
    from openprogram.state.secrets.shapes import find_secrets

    for secret in find_secrets(text):
        text = text.replace(secret.value, _REMOVED)
    return text


def clean_url(value: Any) -> str:
    """A web address without the sign-in data an address can carry; empty for anything else."""
    text = _line(value, 4096)
    try:
        parts = urlsplit(text)
        host, port = parts.hostname, parts.port
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not host:
        return ""
    where = (f"[{host}]" if ":" in host else host) + (f":{port}" if port else "")
    query = urlencode([(key, _REMOVED if _SECRET_PARAMETER.match(key) else item)
                       for key, item in parse_qsl(parts.query, keep_blank_values=True)], safe="[]/:,")
    fragment = "" if "=" in parts.fragment else parts.fragment
    return without_secrets(urlunsplit((parts.scheme, where, parts.path, query, fragment)))[:2000]


def _element(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    role, said = _line(raw.get("role"), 41).lower(), _line(raw.get("name"), 200)
    element: dict[str, Any] = {"role": role if _ROLE.fullmatch(role) else "element"}
    if name := without_secrets(said):
        element["title"] = name
    if place := without_secrets(_line(raw.get("place"), 120)):
        element["ancestors"] = [place]
    # Whether role and name find it again, and how many others they fit as well.
    if raw.get("named") is True and name == said and element["role"] == role:
        element["named"] = True
    alike = raw.get("alike")
    if isinstance(alike, int) and alike > 1:
        element["alike"] = min(alike, 999)
    return element


def cleaned(raw: Any) -> dict[str, Any] | None:
    """One reported event as it is written, or None for one that is none."""
    if not isinstance(raw, dict) or raw.get("type") not in KINDS:
        return None
    kind = raw["type"]
    if kind in ("page", "landed", "tab"):
        url = clean_url(raw.get("url"))
        return {"type": kind, "url": url, "title": without_secrets(_line(raw.get("title"), 200))} if url else None
    event: dict[str, Any] = {"type": kind, "element": _element(raw.get("element"))}
    if kind == "embedded":
        event["url"] = clean_url(raw.get("url"))
        return event
    if kind == "click":
        if raw.get("button") == "right":
            event["button"] = "right"
        if raw.get("count") in (2, 3):
            event["count"] = raw["count"]
    elif kind == "key":
        event["keys"] = _line(raw.get("keys"), 40)
        if not event["keys"]:
            return None
    elif kind == "file":
        names = raw.get("files") if isinstance(raw.get("files"), list) else []
        event["files"] = [name for item in names[:10] if (name := _line(item, 200))]
    elif raw.get("secure") is True or _SECRET_NAME.search(event["element"].get("title", "")):
        event["secure"] = True
    elif isinstance(raw.get("value"), bool):
        event["value"] = raw["value"]
    elif isinstance(raw.get("value"), list):
        event["value"] = [without_secrets(_line(item, 200)) for item in raw["value"][:50]]
    else:
        event["value"] = without_secrets(str(raw.get("value") or "")[:2000])
    return event


def action_of(event: dict[str, Any]) -> dict[str, Any] | None:
    """The ``computer_use`` action that repeats an event, or None where a person's words are all there is."""
    kind = event.get("type")
    if kind == "page":
        return {"action": "navigate", "args": {"url": event["url"]}} if _REMOVED not in event["url"] else None
    element = event.get("element") or {}
    target = {"role": element.get("role"), "name": element.get("title", "")} if element.get("named") else None
    if kind == "key":
        return {"action": "press_key", "args": {"key": event["keys"], **(target or {})}}
    if target is None or event.get("secure"):
        return None
    if kind == "click":
        extra = {"mouse_button": "right"} if event.get("button") == "right" else {}
        if event.get("count"):
            extra["click_count"] = event["count"]
        return {"action": "click", "args": {**target, **extra}}
    if kind == "fill" and _REMOVED not in str(event.get("value")):
        return {"action": "set_value", "args": {**target, "value": event.get("value")}}
    return None


__all__ = ["KINDS", "MAX_EVENTS", "action_of", "clean_url", "cleaned", "without_secrets"]
