"""Reach the Antigravity app on this computer: its local server, as its own agents do.

While the Antigravity app runs, its language server listens on this
computer and writes where in ``~/.gemini/antigravity/daemon/hub_<port>.json``
(``pid``, ``httpPort``, ``csrfToken``). Requests are Connect JSON posts to
``http://127.0.0.1:<httpPort>/<service>/<method>`` with the token in
``x-antigravity-csrf-token``, as the app documents for its own agents
(``ConversationService``) and as its ``agentapi`` command sends them:

* ``ConversationService/CreateConversation`` ``{"title", "model"}`` makes an empty
  conversation and answers its id (its ``prompt`` takes no pictures, so the first
  message is sent as every later one);
* ``LanguageServerService/SendUserCascadeMessage`` ``{"cascadeId", "items": [{"text"}],
  "media": [{"mimeType", "uri"}]}`` sends the person's message into one, as typed in
  the app, with its pictures as the app keeps them: files in the conversation's
  ``.user_uploaded`` folder (inline ``data`` is accepted and never reaches the model);
* ``LanguageServerService/CancelCascadeInvocation`` ``{"cascadeId"}`` stops its turn.

What the agent then does is written to the conversation's transcript, which
the engine reads as it grows (``state.store.session.external_import.antigravity``).
"""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

APP = Path("/Applications/Antigravity.app")
#: How long the app is waited for after it is opened.
START_SECONDS = 60.0
CONVERSATIONS = "product.v1.ConversationService"
LANGUAGE_SERVER = "exa.language_server_pb.LanguageServerService"


class AntigravityError(Exception):
    pass


def home() -> Path:
    from openprogram.state.store.session.external_import.antigravity import default_homes
    return default_homes()[0]


def installed() -> bool:
    return APP.is_dir() or (home() / "daemon").is_dir()


def app_version() -> str:
    try:
        with open(APP / "Contents" / "Info.plist", "rb") as fh:
            return str(plistlib.load(fh).get("CFBundleShortVersionString") or "")
    except (OSError, plistlib.InvalidFileException):
        return ""


def _alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def hub() -> Optional[tuple[int, str]]:
    """The running app's server: (port, token), None while the app is closed."""
    found: list[tuple[float, int, str]] = []
    for path in (home() / "daemon").glob("hub_*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            port, token = int(data["httpPort"]), str(data["csrfToken"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if _alive(data.get("pid")):
            found.append((path.stat().st_mtime, port, token))
    if not found:
        return None
    _, port, token = max(found)
    return port, token


def running(wait: float = START_SECONDS) -> tuple[int, str]:
    """The app's server, opening the app in the background when it is closed."""
    known = hub()
    if known is not None:
        return known
    if not APP.is_dir():
        raise AntigravityError("Antigravity is not installed")
    subprocess.run(["open", "-g", "-a", str(APP)], check=False, capture_output=True, timeout=30)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        known = hub()
        if known is not None:
            return known
        time.sleep(0.5)
    raise AntigravityError("Antigravity did not start")


def call(service: str, method: str, body: dict, timeout: float = 60.0) -> dict:
    port, token = running()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/{service}/{method}", data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                 "x-antigravity-csrf-token": token})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - this computer's own app
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = str(json.loads(detail).get("message") or detail)
        except (json.JSONDecodeError, AttributeError):
            pass
        raise AntigravityError(detail or f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AntigravityError(str(exc)) from exc
    try:
        answer = json.loads(raw or b"{}")
    except json.JSONDecodeError as exc:
        raise AntigravityError("Antigravity answered something unreadable") from exc
    return answer if isinstance(answer, dict) else {}


def create(*, title: Optional[str] = None, model: Optional[str] = None) -> str:
    """A new, empty conversation in the app; its id."""
    body: dict[str, Any] = {}
    if title:
        body["title"] = title
    if model:
        body["model"] = model
    answer = call(CONVERSATIONS, "CreateConversation", body)
    conversation = answer.get("conversation") if isinstance(answer.get("conversation"), dict) else {}
    cid = str(conversation.get("id") or "")
    if not cid:
        raise AntigravityError("Antigravity did not start a conversation")
    return cid


def uploads(cid: str) -> Path:
    """Where the app keeps the pictures sent in conversation ``cid``."""
    return home() / "brain" / cid / ".user_uploaded"


def send(cid: str, text: str, pictures: Optional[list[tuple[str, bytes]]] = None) -> None:
    """The person's message in conversation ``cid``, with its pictures (media type, bytes),
    saved where the app saves the ones attached in it."""
    body: dict[str, Any] = {"cascadeId": cid, "items": [{"text": text}]}
    media = []
    for k, (mime, data) in enumerate(pictures or []):
        folder = uploads(cid)
        folder.mkdir(parents=True, exist_ok=True)
        suffix = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}.get(mime, "")
        path = folder / f"media_{int(time.time() * 1000)}_{os.getpid():x}{k:02d}{suffix}"
        path.write_bytes(data)
        media.append({"mimeType": mime, "uri": str(path)})
    if media:
        body["media"] = media
    call(LANGUAGE_SERVER, "SendUserCascadeMessage", body)


def permission_preset() -> Optional[str]:
    """The app's own permission setting for its agents (``AGENT_PERMISSION_PRESET_TURBO``, …),
    which every conversation runs under: a message's own override is not applied."""
    try:
        answer = call(LANGUAGE_SERVER, "GetPermissionSettings", {}, timeout=10)
    except AntigravityError:
        return None
    return str(answer.get("globalPreset") or "") or None


def cancel(cid: str) -> None:
    call(LANGUAGE_SERVER, "CancelCascadeInvocation", {"cascadeId": cid}, timeout=20)


#: The models a new conversation can start on (``CreateConversation``'s ``model``); one
#: synced from the app goes on with the model it has.
MODELS = (
    {"id": "flash", "label": "Gemini Flash", "default": True},
    {"id": "pro", "label": "Gemini Pro"},
    {"id": "flash_lite", "label": "Gemini Flash Lite"},
)
