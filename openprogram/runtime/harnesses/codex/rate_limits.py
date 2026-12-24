"""Codex's plan limits, as Codex's own app-server reports them.

The usage page shows how much of the ChatGPT plan's windows is left. Here
the number comes from the app-server protocol: ``account/rateLimits/read``
when a process starts, and the sparse ``account/rateLimits/updated``
notifications merged into it after. Codex's own rollout files are the
other source (``models/usage/harnesses/codex.py``); the store keeps
whichever reading is newer. This reading never asks ChatGPT itself
(docs/reference/design/providers/auth/subscription-policy.html#codex-quota).

Only the ``codex`` limit family is the plan's: a snapshot for another
family (``limitId``) is left out, as the rollout reader leaves it out.
Each ``CODEX_HOME`` is a separate sign-in, so updates merge only into the
snapshot of the process's own home. That snapshot also says which window a
turn ran into and when it resets (:func:`spent_plan`). A Codex on another
machine has one too, and is not stored: the usage page is about this computer.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

_log = logging.getLogger(__name__)

AGENT = "codex"
#: The limit family that is the ChatGPT plan's own windows.
PLAN_LIMIT_ID = "codex"
READ_TIMEOUT_SECONDS = 15.0
#: Before the id of another machine, in place of a ``CODEX_HOME``.
_MACHINE = "machine:"

_lock = threading.Lock()
#: The last snapshot read or merged per ``CODEX_HOME``, camelCase as sent.
_last: dict[str, dict[str, Any]] = {}


def is_plan_family(limit_id: Any) -> bool:
    """Whether a snapshot's limit family is the plan's (none named counts)."""
    return not limit_id or str(limit_id).strip().lower().replace("-", "_") == PLAN_LIMIT_ID


def _window(raw: Any) -> Optional[dict]:
    if not isinstance(raw, dict) or not isinstance(raw.get("usedPercent"), (int, float)):
        return None
    return {
        "used_percent": float(raw["usedPercent"]),
        "window_minutes": raw.get("windowDurationMins"),
        "resets_at": raw.get("resetsAt"),
    }


def stored_form(snapshot: dict) -> dict:
    """A protocol ``RateLimitSnapshot`` in the shape ``harnesses.db`` keeps."""
    out: dict[str, Any] = {}
    for slot in ("primary", "secondary"):
        window = _window(snapshot.get(slot))
        if window is not None:
            out[slot] = window
    credits = snapshot.get("credits")
    if isinstance(credits, dict):
        out["credits"] = {"balance": credits.get("balance"), "unlimited": bool(credits.get("unlimited"))}
    if snapshot.get("planType"):
        out["plan_type"] = snapshot["planType"]
    return out


def spent_plan(server: Any, message: str = "") -> dict[str, Any]:
    """The failure cause (``errors.failure_cause``) of a turn the plan's limit ended.

    The window is the spent one of the last snapshot Codex sent, the one that
    resets last when both are spent; without one, what Codex's sentence says.
    """
    from openprogram.models.providers.failures.errors import CAUSE_QUOTA
    from openprogram.models.providers.failures.limit_reset import limit_name, reset_from_text
    from openprogram.models.usage.quota import window_label
    with _lock:
        snapshot = dict(_last.get(_home(server), {})) if server is not None else {}
    now = time.time()
    spent: list[tuple[float, str]] = []
    others: list[dict[str, Any]] = []
    for slot in ("primary", "secondary"):
        window = _window(snapshot.get(slot))
        if window is None or not isinstance(window["resets_at"], (int, float)) or window["resets_at"] <= now:
            continue
        label = window_label(window["window_minutes"], secondary=slot == "secondary")
        if window["used_percent"] >= 100:
            spent.append((float(window["resets_at"]), label))
        else:
            others.append({"label": label, "left_fraction": round(1 - window["used_percent"] / 100, 4),
                           "resets_at": window["resets_at"]})
    resets_at, limit = max(spent) if spent else (reset_from_text(message, now), limit_name(message))
    return {"cause": CAUSE_QUOTA, "http_status": None, "provider": "codex-harness", "limit": limit,
            "resets_at": resets_at, "account": None, "other_limits": others if spent else []}


def _merge(home: str, update: dict) -> dict:
    """Merge a sparse update into ``home``'s last snapshot: a missing or null value keeps the old one."""
    with _lock:
        last = _last.setdefault(home, {})
        for key, value in update.items():
            if value is not None:
                last[key] = value
        return dict(last)


def _replace(home: str, snapshot: dict) -> dict:
    with _lock:
        _last[home] = {k: v for k, v in snapshot.items() if v is not None}
        return dict(_last[home])


def _record(home: str, snapshot: dict) -> None:
    """Store ``home``'s snapshot off the caller's thread: an update arrives on the
    one that reads a turn's stream, and a scan of the usage files can hold the database."""
    data = stored_form(snapshot)
    if home.startswith(_MACHINE) or not data.get("primary") and not data.get("secondary"):
        return
    threading.Thread(target=_store, args=(time.time(), data), name="codex-rate-limits-store", daemon=True).start()


def _store(observed_at: float, data: dict) -> None:
    try:
        from openprogram.models.usage.harnesses import store
        store().record_quota(AGENT, observed_at, data)
    except Exception:  # noqa: BLE001 - a reading only feeds the usage page
        _log.debug("Codex plan limits not stored", exc_info=True)


def _home(server: Any) -> str:
    from .client import codex_home
    program = getattr(server, "program", None)
    if program is not None:
        return f"{_MACHINE}{program.backend.machine_id}"  # another machine's Codex has a sign-in of its own
    return codex_home(getattr(server, "env", None))


def listener(home: str):
    """App-server listener for ``home``: store each plan-family
    ``account/rateLimits/updated``. Never takes the message."""
    def on_message(message: dict) -> bool:
        if message.get("method") == "account/rateLimits/updated":
            params = message.get("params") or {}
            update = params.get("rateLimits")
            if isinstance(update, dict) and is_plan_family(update.get("limitId")):
                _record(home, _merge(home, update))
        return False
    return on_message


def read(server: Any) -> None:
    """Ask a running app-server for the plan limits and store the answer."""
    try:
        answer = server.request("account/rateLimits/read", {}, timeout=READ_TIMEOUT_SECONDS) or {}
    except Exception:  # noqa: BLE001 - an API-key login has no plan limits
        _log.debug("Codex did not report plan limits", exc_info=True)
        return
    snapshot = answer.get("rateLimits") if isinstance(answer, dict) else None
    if isinstance(snapshot, dict) and is_plan_family(snapshot.get("limitId")):
        home = _home(server)
        _record(home, _replace(home, snapshot))


def watch(server: Any) -> threading.Thread:
    """Follow a started app-server's plan limits: one read, on the thread returned, then its updates."""
    server.listen(listener(_home(server)))
    reading = threading.Thread(target=read, args=(server,), name="codex-rate-limits", daemon=True)
    reading.start()
    return reading


__all__ = ["is_plan_family", "listener", "read", "spent_plan", "stored_form", "watch"]
