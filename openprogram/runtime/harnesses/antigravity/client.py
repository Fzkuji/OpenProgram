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
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

from openprogram.runtime.harnesses.failure import not_installed, not_started

APP = Path("/Applications/Antigravity.app")
#: How long the app is waited for after it is opened.
START_SECONDS = 60.0
CONVERSATIONS = "product.v1.ConversationService"
LANGUAGE_SERVER = "exa.language_server_pb.LanguageServerService"


class AntigravityError(Exception):
    def __init__(self, message: str, *, status_code: Optional[int] = None, error_code: str = "", zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh
        self.status_code = status_code
        self.error_code = error_code


def home() -> Path:
    from openprogram.state.store.session.external_import.antigravity import default_homes
    return default_homes()[0]


def _windows_exe() -> Optional[Path]:
    if sys.platform != "win32":
        return None
    from openprogram.models.gateway.agents import desktop_apps
    from openprogram.models.gateway.agents.antigravity import APP as AGENT_APP
    folder, _ = desktop_apps.registered(AGENT_APP)
    if folder and AGENT_APP.win:
        candidate = Path(folder) / Path(AGENT_APP.win).name
        if candidate.is_file():
            return candidate
    programs = desktop_apps.local_programs()
    if programs is not None and AGENT_APP.win:
        candidate = programs / AGENT_APP.win
        if candidate.is_file():
            return candidate
    return None


def installed() -> bool:
    if sys.platform == "win32":
        return _windows_exe() is not None or (home() / "daemon").is_dir()
    return APP.is_dir() or (home() / "daemon").is_dir()


def app_version() -> str:
    if sys.platform == "win32":
        from openprogram.models.gateway.agents import desktop_apps
        from openprogram.models.gateway.agents.antigravity import APP as AGENT_APP
        return desktop_apps.version(AGENT_APP)
    try:
        with open(APP / "Contents" / "Info.plist", "rb") as fh:
            return str(plistlib.load(fh).get("CFBundleShortVersionString") or "")
    except (OSError, plistlib.InvalidFileException):
        return ""


def _alive(pid: Any) -> bool:
    if isinstance(pid, bool):
        return False
    try:
        num = int(pid)
    except (TypeError, ValueError):
        return False
    if num <= 0:
        return False
    from openprogram.host._platform.processes import process_alive
    return process_alive(num)


HUB_CACHE_SECONDS = 5.0
_hub_lock = threading.Lock()
_hub_cache: dict[str, tuple[float, tuple[int, str, Any] | None]] = {}


def clear_hub_cache() -> None:
    """Drop cached Antigravity hub port/token discoveries."""
    with _hub_lock:
        _hub_cache.clear()


def hub(app_home: Optional[Path] = None) -> Optional[tuple[int, str]]:
    """The running app's server: (port, token), None while the app is closed."""
    target = Path(app_home) if app_home is not None else home()
    key = str(target)
    now = time.monotonic()
    with _hub_lock:
        held = _hub_cache.get(key)
        if held is not None and now - held[0] < HUB_CACHE_SECONDS:
            entry = held[1]
            if entry is None:
                return None
            port, token, pid = entry
            if _alive(pid):
                return port, token
            _hub_cache.pop(key, None)

    found: list[tuple[float, int, str, Any]] = []
    for path in (target / "daemon").glob("hub_*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            port, token = int(data["httpPort"]), str(data["csrfToken"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        pid = data.get("pid")
        if _alive(pid):
            found.append((path.stat().st_mtime, port, token, pid))
    if not found:
        with _hub_lock:
            _hub_cache[key] = (now, None)
        return None
    _, port, token, pid = max(found)
    with _hub_lock:
        _hub_cache[key] = (now, (port, token, pid))
    return port, token


def _launch_windows(exe: Path) -> None:
    DETACHED_PROCESS = 0x00000008
    CREATE_NO_WINDOW = 0x08000000
    subprocess.Popen(
        [str(exe)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS,
        close_fds=True,
    )


def running(wait: float = START_SECONDS) -> tuple[int, str]:
    """The app's server, opening the app in the background when it is closed."""
    known = hub()
    if known is not None:
        return known
    if sys.platform == "win32":
        exe = _windows_exe()
        if exe is None:
            raise AntigravityError(**not_installed("Antigravity", "antigravity"))
        try:
            _launch_windows(exe)
        except OSError as exc:
            raise AntigravityError(**not_started("Antigravity", exc)) from exc
    else:
        if not APP.is_dir():
            raise AntigravityError(**not_installed("Antigravity", "antigravity"))
        subprocess.run(["open", "-g", "-a", str(APP)], check=False, capture_output=True, timeout=30)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        known = hub()
        if known is not None:
            return known
        time.sleep(0.5)
    raise AntigravityError(**not_started("Antigravity"))


def _post(port: int, token: str, service: str, method: str, body: dict, timeout: float = 60.0) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/{service}/{method}", data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                 "x-antigravity-csrf-token": token})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - this computer's own app
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        error_code = ""
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict):
                error_code = str(parsed.get("code") or "")
                detail = str(parsed.get("message") or detail)
        except (json.JSONDecodeError, AttributeError):
            pass
        raise AntigravityError(detail or f"HTTP {exc.code}", status_code=exc.code, error_code=error_code) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise AntigravityError(str(exc)) from exc
    try:
        answer = json.loads(raw or b"{}")
    except json.JSONDecodeError as exc:
        raise AntigravityError("Antigravity answered something unreadable") from exc
    return answer if isinstance(answer, dict) else {}


def call(service: str, method: str, body: dict, timeout: float = 60.0) -> dict:
    port, token = running()
    return _post(port, token, service, method, body, timeout=timeout)


def set_archived(cid: str, archived: bool, *, app_home: Optional[Path] = None,
                 timeout: float = 15.0) -> Optional[bool]:
    """Archive or unarchive conversation ``cid`` via the running app's local server.

    Returns ``True`` when applied, or ``None`` when the app is not currently running
    (never launches the app just to sync an archive flag).
    """
    known = hub(app_home)
    if known is None:
        return None
    port, token = known
    _post(port, token, CONVERSATIONS, "UpdateConversation",
          {"conversationId": cid, "annotations": {"archived": bool(archived)}}, timeout=timeout)
    return True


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
        raise AntigravityError("Antigravity did not start a conversation", zh="Antigravity 没有开始对话")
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


def normalize_permission_preset(raw: Optional[str]) -> Optional[str]:
    """Normalize an Antigravity ``globalPreset`` enum into a short token."""
    text = str(raw or "").strip()
    if not text:
        return None
    token = text.upper()
    if token.startswith("AGENT_PERMISSION_PRESET_"):
        token = token[len("AGENT_PERMISSION_PRESET_"):]
    if token in ("", "UNSPECIFIED"):
        return None
    aliases = {
        "TURBO": "turbo",
        "ALWAYS_PROCEED": "turbo",
        "AUTO": "auto",
        "DEFAULT": "default",
        "PROCEED_IN_SANDBOX": "default",
        "SANDBOX": "default",
        "REQUEST_REVIEW": "request_review",
        "REVIEW": "request_review",
        "ASK": "request_review",
        "STRICT": "request_review",
    }
    return aliases.get(token, token.lower())


PRESET_CACHE_SECONDS = 30.0
_preset_lock = threading.Lock()
_preset_cache: dict[tuple[str, int, str], tuple[float, Optional[str]]] = {}
_preset_refreshing: set[tuple[str, int, str]] = set()


def clear_permission_preset_cache() -> None:
    """Drop cached Antigravity permission presets."""
    with _preset_lock:
        _preset_cache.clear()
        _preset_refreshing.clear()


def _fetch_permission_preset(cache_key: tuple[str, int, str], port: int, token: str, timeout: float) -> Optional[str]:
    try:
        answer = _post(port, token, LANGUAGE_SERVER, "GetPermissionSettings", {}, timeout=timeout)
    except AntigravityError:
        return None
    val = str(answer.get("globalPreset") or "") or None
    with _preset_lock:
        _preset_cache[cache_key] = (time.monotonic(), val)
    return val


def permission_preset(*, app_home: Optional[Path] = None, timeout: float = 3.0, refresh: bool = False) -> Optional[str]:
    """The app's own permission setting for its agents (``AGENT_PERMISSION_PRESET_TURBO``, …),
    read when the app is running (never launches it when closed)."""
    known = hub(app_home)
    home_key = str(app_home or "")
    if known is None:
        with _preset_lock:
            for k in [k for k in _preset_cache if k[0] == home_key]:
                _preset_cache.pop(k, None)
        return None
    port, token = known
    cache_key = (home_key, port, token)
    if not refresh:
        with _preset_lock:
            cached = _preset_cache.get(cache_key)
            if cached is not None:
                cached_at, cached_val = cached
                if time.monotonic() - cached_at >= PRESET_CACHE_SECONDS and cache_key not in _preset_refreshing:
                    _preset_refreshing.add(cache_key)

                    def _bg() -> None:
                        try:
                            _fetch_permission_preset(cache_key, port, token, timeout)
                        finally:
                            with _preset_lock:
                                _preset_refreshing.discard(cache_key)

                    threading.Thread(target=_bg, daemon=True, name="ag-preset-refresh").start()
                return cached_val
    return _fetch_permission_preset(cache_key, port, token, timeout)


def cancel(cid: str) -> None:
    call(LANGUAGE_SERVER, "CancelCascadeInvocation", {"cascadeId": cid}, timeout=20)


#: The models a new conversation can start on (``CreateConversation``'s ``model``); one
#: synced from the app goes on with the model it has.
MODELS = (
    {"id": "flash", "label": "Gemini Flash", "default": True},
    {"id": "pro", "label": "Gemini Pro"},
    {"id": "flash_lite", "label": "Gemini Flash Lite"},
)
