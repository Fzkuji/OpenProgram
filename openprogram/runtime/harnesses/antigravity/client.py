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
import logging
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Optional

from openprogram.runtime.harnesses.failure import not_installed, not_started
from openprogram.state.store.session.external_import.antigravity_db import (
    parse_model_selection,
    split_effort_model,
)

_log = logging.getLogger(__name__)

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


def update_annotations(
    cid: str,
    annotations: dict[str, Any],
    *,
    app_home: Optional[Path] = None,
    timeout: float = 15.0,
) -> Optional[bool]:
    """Update user-editable ``annotations`` (``title``, ``archived``, ``pinned``, …) on
    conversation ``cid`` via the running app's ``ConversationService/UpdateConversation``.

    Returns ``True`` when applied, or ``None`` when the app is not currently running
    (never launches the app just to sync metadata).
    """
    if not cid or not annotations:
        return None
    known = hub(app_home)
    if known is None:
        return None
    port, token = known
    _post(port, token, CONVERSATIONS, "UpdateConversation",
          {"conversationId": cid, "annotations": dict(annotations)}, timeout=timeout)
    return True


def set_archived(cid: str, archived: bool, *, app_home: Optional[Path] = None,
                 timeout: float = 15.0) -> Optional[bool]:
    """Archive or unarchive conversation ``cid`` via the running app's local server.

    Returns ``True`` when applied, or ``None`` when the app is not currently running
    (never launches the app just to sync an archive flag).
    """
    return update_annotations(cid, {"archived": bool(archived)}, app_home=app_home, timeout=timeout)


def list_annotations(
    *,
    app_home: Optional[Path] = None,
    timeout: float = 5.0,
    max_pages: int = 5,
    page_size: int = 100,
) -> Optional[dict[str, dict[str, Any]]]:
    """Read user-editable ``annotations`` (``pinned``, ``title``, ``archived``, …) for active
    conversations via documented ``ConversationService/ListConversations``.

    Returns ``None`` when Antigravity App is not running (never launches a closed app).
    """
    known = hub(app_home)
    if known is None:
        return None
    port, token = known
    out: dict[str, dict[str, Any]] = {}
    page_token = ""
    for _ in range(max(1, max_pages)):
        body: dict[str, Any] = {"pageSize": page_size, "includeArchived": False}
        if page_token:
            body["pageToken"] = page_token
        answer = _post(port, token, CONVERSATIONS, "ListConversations", body, timeout=timeout)
        rows = answer.get("conversations")
        if not isinstance(rows, list):
            break
        for row in rows:
            if not isinstance(row, dict):
                continue
            cid = str(row.get("id") or "").strip()
            if not cid:
                continue
            ann = row.get("annotations") if isinstance(row.get("annotations"), dict) else {}
            out[cid] = {
                "pinned": bool(ann.get("pinned")),
                "title": str(ann.get("title") or "").strip(),
                "archived": bool(ann.get("archived")),
            }
        next_token = str(answer.get("nextPageToken") or "").strip()
        if not next_token or next_token == page_token:
            break
        page_token = next_token
    return out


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
        previous = _preset_cache.get(cache_key)
        prev_norm = normalize_permission_preset(previous[1]) if previous is not None else None
        _preset_cache[cache_key] = (time.monotonic(), val)
    if previous is not None and normalize_permission_preset(val) != prev_norm:
        try:
            from openprogram.runtime.events import emit_ws_frame
            emit_ws_frame({"type": "agent_settings_changed", "data": {}})
        except Exception:  # noqa: BLE001 - best-effort UI notification
            _log.debug("Antigravity permission preset change notification skipped", exc_info=True)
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


#: Legacy tier aliases accepted by ``CreateConversation`` alongside concrete model IDs.
TIER_ALIASES = ("flash", "pro", "flash_lite")

_EFFORT_ORDER = ("minimal", "low", "medium", "high", "xhigh", "max")
_EFFORT_RANK = {level: idx for idx, level in enumerate(_EFFORT_ORDER)}
_AVAILABLE_MODELS_RE = re.compile(r"available models:\s*(.+?)(?:\s*\(error ID:[^)]*\))?\s*$", re.IGNORECASE)
_CATALOG_PROBE_MODEL = "__openprogram_model_catalog_probe__"
_PLANNER_BASES = frozenset({"gemini-4-neon", "gemini-4-carbon", "gemini-4-argon"})

#: Known Antigravity model display metadata: ``base_id -> (order, label, provider_mark, default_effort)``.
_KNOWN_MODELS: dict[str, tuple[int, str, str, Optional[str]]] = {
    "gemini-4-neon": (10, "Gemini Neon", "google", "high"),
    "gemini-4-carbon": (20, "Gemini Carbon", "google", "medium"),
    "gemini-helium": (30, "Gemini Helium", "google", "high"),
    "gemini-4-hydrogen": (40, "Gemini Hydrogen", "google", "medium"),
    "gemini-pro-orchestrator": (50, "Orchestrator", "antigravity-color", None),
    "gemini-4-argon": (55, "Gemini Argon", "google", "high"),
    "gemini-3.8-flash": (60, "Gemini 3.8 Flash", "google", None),
    "gemini-3.7-flash": (61, "Gemini 3.7 Flash", "google", None),
    "gemini-3.6-flash": (62, "Gemini 3.6 Flash", "google", None),
    "gemini-3.1-pro": (63, "Gemini 3.1 Pro", "google", None),
    "claude-opus-5-5": (70, "Claude Opus 5.5", "anthropic", "medium"),
    "claude-sonnet-5-5": (80, "Claude Sonnet 5.5", "anthropic", "medium"),
    "gemini-3.5-flash-lite": (95, "Gemini 3.5 Flash Lite", "google", None),
}

_INTERNAL_SUBAGENT_BASES = frozenset({"gemini-3.5-flash-lite"})


def _provider_mark_for(base_id: str) -> str:
    known = _KNOWN_MODELS.get(base_id)
    if known is not None:
        return known[2]
    low = base_id.lower()
    if low.startswith("claude-"):
        return "anthropic"
    if "orchestrator" in low:
        return "antigravity-color"
    return "google"


def _label_for(base_id: str) -> str:
    known = _KNOWN_MODELS.get(base_id)
    if known is not None:
        return known[1]
    parts = [p for p in base_id.split("-") if p]
    if not parts:
        return base_id
    # Collapse adjacent numeric version segments (e.g. claude-opus-5-6 -> Claude Opus 5.6).
    merged: list[str] = []
    for part in parts:
        if part.isdigit() and merged and merged[-1].replace(".", "").isdigit():
            merged[-1] = f"{merged[-1]}.{part}"
        else:
            merged.append(part.capitalize() if not part[0].isdigit() else part)
    return " ".join(merged)


def _default_effort_for(base_id: str, efforts: list[str]) -> Optional[str]:
    if not efforts:
        return None
    known = _KNOWN_MODELS.get(base_id)
    preferred = known[3] if known is not None else None
    if preferred and preferred in efforts:
        return preferred
    if "medium" in efforts:
        return "medium"
    return efforts[len(efforts) // 2]


def _orchestrator_entry(*, has_neon: bool, extra_variants: Iterable[str] = ()) -> dict[str, Any]:
    variants: list[dict[str, Any]] = []
    seen: set[str] = set()
    if has_neon:
        variants.append({"id": "gemini-pro-orchestrator-neon", "label": "Gemini Neon", "provider": "google"})
        seen.add("gemini-pro-orchestrator-neon")
    variants.append({"id": "gemini-pro-orchestrator", "label": "App default", "default": True, "provider": "antigravity-color"})
    seen.add("gemini-pro-orchestrator")
    for raw in extra_variants:
        if raw in seen:
            continue
        seen.add(raw)
        suffix = raw.removeprefix("gemini-pro-orchestrator-")
        label = _label_for(f"gemini-4-{suffix}") if suffix in ("neon", "carbon", "argon") else _label_for(suffix)
        variants.append({"id": raw, "label": label, "provider": _provider_mark_for(suffix)})
    return {
        "id": "gemini-pro-orchestrator",
        "label": "Orchestrator",
        "default": False,
        "efforts": [],
        "default_effort": None,
        "provider": "antigravity-color",
        "variants": variants,
    }


def group_models(raw_ids: Iterable[str], *, include_orchestrator: bool = True) -> list[dict[str, Any]]:
    """Group concrete Antigravity model ids (e.g. ``gemini-4-neon-{low,medium,high,xhigh}``)
    into structured HarnessModel rows with sorted ``efforts``, brand ``provider`` marks,
    and Orchestrator submenu ``variants``."""
    cleaned = [str(item).strip() for item in raw_ids if str(item or "").strip()]
    if not cleaned:
        return []
    non_tiered = [item for item in cleaned if "-tiered" not in item]
    candidates = non_tiered or cleaned

    grouped: dict[str, list[str]] = {}
    bare_seen: set[str] = set()
    orchestrator_variants: list[str] = []
    for raw in candidates:
        if raw == "gemini-pro-orchestrator" or raw.startswith("gemini-pro-orchestrator-"):
            grouped.setdefault("gemini-pro-orchestrator", [])
            bare_seen.add("gemini-pro-orchestrator")
            if raw != "gemini-pro-orchestrator" and raw not in orchestrator_variants:
                orchestrator_variants.append(raw)
            continue
        base, effort = split_effort_model(raw)
        if not base:
            continue
        if effort is not None:
            levels = grouped.setdefault(base, [])
            if effort not in levels:
                levels.append(effort)
        else:
            grouped.setdefault(base, [])
            bare_seen.add(base)

    # Hide internal lightweight subagent models when primary interactive models exist.
    primary_bases = [b for b in grouped if b not in _INTERNAL_SUBAGENT_BASES]
    selected_bases = primary_bases if primary_bases else list(grouped)

    entries: list[dict[str, Any]] = []
    for base in selected_bases:
        efforts = sorted(grouped[base], key=lambda lv: _EFFORT_RANK.get(lv, len(_EFFORT_ORDER)))
        entry: dict[str, Any] = {
            "id": base,
            "label": _label_for(base),
            "default": False,
            "efforts": efforts,
            "default_effort": _default_effort_for(base, efforts),
            "provider": _provider_mark_for(base),
        }
        if base == "gemini-pro-orchestrator":
            entry = _orchestrator_entry(
                has_neon="gemini-4-neon" in grouped or "gemini-pro-orchestrator-neon" in orchestrator_variants,
                extra_variants=orchestrator_variants,
            )
        elif not efforts and base in bare_seen:
            entry["efforts"] = []
        entries.append(entry)

    if include_orchestrator and "gemini-pro-orchestrator" not in grouped and any(b in _PLANNER_BASES for b in grouped):
        entries.append(_orchestrator_entry(has_neon="gemini-4-neon" in grouped))

    entries.sort(key=lambda row: (_KNOWN_MODELS.get(row["id"], (90, "", "", None))[0], row["label"].lower()))
    if entries and not any(row.get("default") for row in entries):
        entries[0]["default"] = True
    return entries


def clone_models(models: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Shallow-safe copy of structured Antigravity model dicts (including nested lists/variants)."""
    out: list[dict[str, Any]] = []
    for row in models:
        copied = dict(row)
        if "efforts" in copied and isinstance(copied["efforts"], list):
            copied["efforts"] = list(copied["efforts"])
        if "variants" in copied and isinstance(copied["variants"], list):
            copied["variants"] = [dict(v) for v in copied["variants"]]
        out.append(copied)
    return out


def nearest_effort(requested: Optional[str], supported: list[str], default: Optional[str] = None) -> Optional[str]:
    """Clamp ``requested`` to the nearest level in ``supported`` (or ``default`` when unset)."""
    if not supported:
        return None
    norm = str(requested or "").strip().lower()
    if not norm or norm in ("off", "none", "auto", "default"):
        if default and default in supported:
            return default
        return supported[len(supported) // 2]
    if norm in supported:
        return norm
    target_rank = _EFFORT_RANK.get(norm)
    if target_rank is None:
        return default if default in supported else supported[len(supported) // 2]
    return min(supported, key=lambda lv: (abs(_EFFORT_RANK.get(lv, 99) - target_rank), _EFFORT_RANK.get(lv, 99)))


def parse_available_models_error(message: str) -> list[str]:
    """Extract the comma-separated model IDs from CreateConversation's ``available models: ...`` error."""
    match = _AVAILABLE_MODELS_RE.search(str(message or ""))
    if not match:
        return []
    return [token.strip() for token in match.group(1).split(",") if token.strip()]


MODELS_CACHE_SECONDS = 300.0
_models_lock = threading.Lock()
_models_cache: dict[tuple[str, int, str], tuple[float, list[str]]] = {}


def clear_models_cache() -> None:
    """Drop cached live Antigravity App model discoveries."""
    with _models_lock:
        _models_cache.clear()


def available_models(*, app_home: Optional[Path] = None, timeout: float = 5.0, refresh: bool = False) -> list[str]:
    """The concrete model IDs accepted by the running Antigravity App's ``CreateConversation``.

    Never launches the App when it is closed. Returns ``[]`` when closed or unreadable.
    """
    target = Path(app_home) if app_home is not None else home()
    known = hub(target)
    home_key = str(target)
    if known is None:
        with _models_lock:
            for k in [k for k in _models_cache if k[0] == home_key]:
                _models_cache.pop(k, None)
        return []
    port, token = known
    cache_key = (home_key, port, token)
    if not refresh:
        with _models_lock:
            cached = _models_cache.get(cache_key)
            if cached is not None and time.monotonic() - cached[0] < MODELS_CACHE_SECONDS:
                return list(cached[1])
    listed: list[str] = []
    try:
        answer = _post(port, token, CONVERSATIONS, "CreateConversation",
                       {"model": _CATALOG_PROBE_MODEL}, timeout=timeout)
    except AntigravityError as exc:
        listed = parse_available_models_error(str(exc))
    else:
        # Defensive cleanup if an unexpected build ever accepted the probe sentinel.
        conversation = answer.get("conversation") if isinstance(answer.get("conversation"), dict) else {}
        cid = str(conversation.get("id") or "")
        if cid:
            try:
                _post(port, token, CONVERSATIONS, "DeleteConversation", {"conversationId": cid}, timeout=timeout)
            except AntigravityError:
                pass
    if listed:
        with _models_lock:
            _models_cache[cache_key] = (time.monotonic(), list(listed))
    return listed


def discover_models(*, app_home: Optional[Path] = None, timeout: float = 5.0, refresh: bool = False) -> list[dict[str, Any]]:
    """Structured model list discovered from the running Antigravity App, or ``[]`` when unavailable."""
    raw = available_models(app_home=app_home, timeout=timeout, refresh=refresh)
    return group_models(raw) if raw else []


#: Fallback models when Antigravity App is installed but closed and no live catalog has been cached yet.
MODELS: tuple[dict[str, Any], ...] = tuple(group_models([
    "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high", "gemini-4-neon-xhigh",
    "gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high",
    "gemini-helium-low", "gemini-helium-medium", "gemini-helium-high",
    "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh",
    "claude-opus-5-5-low", "claude-opus-5-5-medium", "claude-opus-5-5-high",
    "claude-sonnet-5-5-low", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-high",
]))
