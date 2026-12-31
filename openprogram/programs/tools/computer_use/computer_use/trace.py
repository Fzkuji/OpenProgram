"""Structured, privacy-safe telemetry for every ``computer_use`` call.

One :class:`Trace` lives in a :class:`contextvars.ContextVar` for the duration
of ``tool.run()`` and is emitted as a single ``kind="computer_use"`` line in
``logs/performance.jsonl`` inside ``finally``. Code mode's worker thread runs
against the same ``Trace`` instance, so counts and failure causes are guarded
by a lock.

Privacy invariant: every field is validated against an allowlist or strict
identifier pattern so window titles, URLs, typed text, code, element names,
file paths, and raw error bodies can never be written to the log.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import re
import threading
import time
from typing import Any, Iterator

from openprogram.runtime.agent.tool_execution import ToolReturn

from . import errors
from .actions import vocabulary
from .routing import registry

MAX_ACTIONS = 12

FORMS = frozenset({"action", "actions", "code", "guide"})
FAMILIES = frozenset({"window", "screen", "browser"})
DELIVERIES = frozenset({"accessibility", "background", "foreground", "page"})
CAUSES = frozenset({
    "arguments",
    "no_target",
    "connect",
    "lost",
    "element",
    "page",
    "timeout",
    "app_busy",
    "screen_busy",
    "permission",
    "code",
    "other",
})
CODES = frozenset(errors.CODES)

_KNOWN_ACTIONS = frozenset({
    *vocabulary.CORE,
    *(action for family in vocabulary.FAMILIES.values() for action in family.extras),
    "guide",
    "use",
})
_KNOWN_BROWSERS = frozenset({"built_in", *registry.BROWSER_APPS})
_SAFE_TOKEN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

_CURRENT: ContextVar["Trace | None"] = ContextVar("computer_use_trace", default=None)
_log = logging.getLogger(__name__)

_CODE_TO_CAUSE: dict[str, str] = {
    "BAD_ARGUMENT": "arguments",
    "UNKNOWN_ACTION": "arguments",
    "UNKNOWN_TARGET": "no_target",
    "ELEMENT_GONE": "element",
    "TIMEOUT": "timeout",
    "SCREEN_BUSY": "screen_busy",
    "PERMISSION_MISSING": "permission",
}
_UNSENT_CODES = frozenset({
    "BAD_ARGUMENT",
    "UNKNOWN_ACTION",
    "UNKNOWN_TARGET",
    "NOT_SUPPORTED",
    "PERMISSION_MISSING",
    "DEPENDENCY_MISSING",
    "SCREEN_BUSY",
    "ELEMENT_GONE",
    "MACHINE_UNREACHABLE",
})


def _clean_text(value: Any) -> str:
    return "" if value is None or isinstance(value, bool) else str(value).strip()


def _sanitize_family(raw: Any) -> str:
    text = _clean_text(raw).lower()
    return text if text in FAMILIES else "unknown"


def _sanitize_target(family: str, raw_app: Any = "") -> str:
    if family == "browser":
        app_text = _clean_text(raw_app)
        if not app_text:
            return "built_in"
        browser = registry.browser_name(app_text)
        return browser if browser in _KNOWN_BROWSERS else ""
    if family in ("window", "screen"):
        return family
    return ""


def _sanitize_token(raw: Any) -> str:
    text = _clean_text(raw).lower()
    return text if _SAFE_TOKEN.fullmatch(text) else ""


def _cause_for_code(code: str, family: str, target: str) -> str:
    direct = _CODE_TO_CAUSE.get(code)
    if direct is not None:
        return direct
    if family == "browser":
        if target == "built_in":
            if code in ("MACHINE_UNREACHABLE", "DEPENDENCY_MISSING"):
                return "page"
        elif target:
            if code in ("MACHINE_UNREACHABLE", "DEPENDENCY_MISSING"):
                return "connect"
            if code == "OUTCOME_UNKNOWN":
                return "lost"
    return "other"


def _extract_code(text: str | None) -> str:
    """Return a protocol error code from ``errors.CODES`` when a ToolReturn line begins with ``<CODE>:``."""
    if not text:
        return ""
    for line in text.splitlines():
        prefix, sep, _ = line.strip().partition(":")
        if sep and prefix in CODES:
            return prefix
    return ""


class Trace:
    """Per-call telemetry state for one ``computer_use`` invocation."""

    def __init__(self, *, form: str = "action", family: str = "unknown", target: str = "") -> None:
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._form = form if form in FORMS else "action"
        self._family = family if family in FAMILIES else "unknown"
        self._target = target if target in (_KNOWN_BROWSERS | {"window", "screen"}) else ""
        self._actions: list[str] = []
        self._actions_seen: set[str] = set()
        self._steps = 0
        self._lock_ms = 0.0
        self._read_ms = 0.0
        self._code = ""
        self._cause = ""
        self._stage = ""
        self._sent = False
        self._failed = False
        self._explicit_fail = False
        self._recovered: list[str] = []
        self._delivery = ""
        self._emitted = False

    @classmethod
    def from_call(cls, call: dict[str, Any] | Any) -> "Trace":
        data = call if isinstance(call, dict) else {}
        action = _clean_text(data.get("action"))
        actions = data.get("actions")
        code = _clean_text(data.get("code"))
        if action == "guide":
            form = "guide"
        elif code:
            form = "code"
        elif actions:
            form = "actions"
        else:
            form = "action"
        family = _sanitize_family(data.get("type"))
        target = _sanitize_target(family, data.get("app") if family == "browser" else "")
        return cls(form=form, family=family, target=target)

    def set_provider(self, provider: Any) -> None:
        family = _sanitize_family(getattr(provider, "family", ""))
        target = _sanitize_target(family, getattr(provider, "app", "") if family == "browser" else "")
        with self._lock:
            if family != "unknown":
                self._family = family
            if target:
                self._target = target

    def note_step(self, action: str = "") -> None:
        name = _clean_text(action)
        with self._lock:
            self._steps += 1
            if name in _KNOWN_ACTIONS and name not in self._actions_seen and len(self._actions) < MAX_ACTIONS:
                self._actions_seen.add(name)
                self._actions.append(name)

    @property
    def step_count(self) -> int:
        with self._lock:
            return self._steps

    def add_lock_ms(self, ms: float) -> None:
        try:
            value = float(ms)
        except (TypeError, ValueError):
            return
        if value <= 0:
            return
        with self._lock:
            self._lock_ms += value

    def add_read_ms(self, ms: float) -> None:
        with self._lock:
            self._read_ms += max(0.0, float(ms))

    def note_recovered(self, kind: str) -> None:
        token = _sanitize_token(kind)
        if not token:
            return
        with self._lock:
            if token not in self._recovered:
                self._recovered.append(token)

    def note_delivery(self, mode: str, *, default: bool = False) -> None:
        clean = _clean_text(mode).lower()
        if clean not in DELIVERIES:
            return
        with self._lock:
            if default and self._delivery:
                return
            self._delivery = clean

    def fail(self, cause: str, *, code: str = "", sent: bool | None = None, stage: str = "",
             explicit: bool = True) -> None:
        clean_cause = _clean_text(cause).lower()
        if clean_cause not in CAUSES:
            clean_cause = "other"
        clean_code = _clean_text(code)
        if clean_code not in CODES:
            clean_code = ""
        clean_stage = _sanitize_token(stage)
        with self._lock:
            if not explicit and self._explicit_fail:
                if clean_code and not self._code:
                    self._code = clean_code
                if sent is True:
                    self._sent = True
                return
            self._failed = True
            if explicit:
                self._explicit_fail = True
            self._cause = clean_cause
            if clean_code:
                self._code = clean_code
            elif explicit:
                self._code = ""
            if clean_stage:
                self._stage = clean_stage
            elif explicit:
                self._stage = ""
            if sent is not None:
                self._sent = bool(sent)

    def fail_error(self, exc: errors.CallError) -> None:
        code = exc.code if exc.code in CODES else ""
        with self._lock:
            family, target = self._family, self._target
        cause = _cause_for_code(code, family, target)
        self.fail(cause, code=code, sent=bool(exc.sent), explicit=False)

    def mark_sent(self) -> None:
        with self._lock:
            self._sent = True

    def step_succeeded(self) -> None:
        """Clear a tentative failure recorded by an earlier step that code mode caught and moved past."""
        with self._lock:
            self._failed = False
            self._explicit_fail = False
            self._code = ""
            self._cause = ""
            self._stage = ""
            self._sent = False

    def has_failure(self) -> bool:
        with self._lock:
            return self._failed

    def observe_result(self, result: ToolReturn | None) -> None:
        """Capture structured error metadata from a failed ToolReturn without matching free text."""
        if result is None or not result.is_error:
            return
        code = _extract_code(result.text)
        dispatched: bool | None = None
        if isinstance(result.json_data, dict) and "action_dispatched" in result.json_data:
            dispatched = bool(result.json_data["action_dispatched"])
        if dispatched is None:
            if code == "OUTCOME_UNKNOWN":
                dispatched = True
            elif code in _UNSENT_CODES:
                dispatched = False
        with self._lock:
            already_failed = self._failed
            family, target = self._family, self._target
            if already_failed:
                if code and not self._code:
                    self._code = code
                if dispatched is True:
                    self._sent = True
                return
        cause = _cause_for_code(code, family, target) if code else "other"
        self.fail(cause, code=code, sent=bool(dispatched) if dispatched is not None else False, explicit=False)

    def payload(self, result: ToolReturn | None = None) -> dict[str, Any]:
        """Build the privacy-safe dictionary written to ``performance_log``."""
        if result is not None and result.is_error:
            self.observe_result(result)
        elapsed_ms = max(0, int(round((time.monotonic() - self._started) * 1000.0)))
        with self._lock:
            ok = result is not None and not result.is_error
            data: dict[str, Any] = {
                "form": self._form,
                "family": self._family,
                "target": self._target,
                "actions": list(self._actions),
                "steps": self._steps,
                "ok": ok,
                "sent": False if ok else bool(self._sent),
                "ms": elapsed_ms,
                "lock_ms": max(0, int(round(self._lock_ms))),
            }
            if self._read_ms:
                data["read_ms"] = int(round(self._read_ms))
            if not ok:
                if self._code:
                    data["code"] = self._code
                data["cause"] = self._cause or "other"
                if self._stage:
                    data["stage"] = self._stage
            if self._recovered:
                data["recovered"] = ",".join(self._recovered)
            if self._delivery:
                data["delivery"] = self._delivery
            return data

    def emit(self, result: ToolReturn | None = None) -> None:
        """Write this trace once to ``performance_log``; never raises."""
        with self._lock:
            if self._emitted:
                return
            self._emitted = True
        try:
            fields = self.payload(result)
            from openprogram.operations.diagnostics import performance_log

            performance_log.record("computer_use", **fields)
        except Exception as exc:  # noqa: BLE001 - telemetry must never break computer_use calls
            _log.debug("computer_use trace emit failed (%s)", type(exc).__name__)


def current() -> Trace | None:
    """The active ``Trace`` for this call, or None outside ``tool.run()``."""
    return _CURRENT.get()


@contextmanager
def using(active: Trace | None) -> Iterator[Trace | None]:
    """Bind ``active`` as the current call's ``Trace`` for the duration of the block."""
    token = _CURRENT.set(active)
    try:
        yield active
    finally:
        _CURRENT.reset(token)


def fail(cause: str, *, code: str = "", sent: bool | None = None, stage: str = "") -> None:
    """Record a failure ``cause`` on the active ``Trace``; no-op outside a call."""
    try:
        active = _CURRENT.get()
        if active is not None:
            active.fail(cause, code=code, sent=sent, stage=stage, explicit=True)
    except Exception as exc:  # noqa: BLE001
        _log.debug("computer_use trace fail failed (%s)", type(exc).__name__)


def fail_error(exc: errors.CallError) -> None:
    """Record a coded ``CallError`` on the active ``Trace``; no-op outside a call."""
    try:
        active = _CURRENT.get()
        if active is not None:
            active.fail_error(exc)
    except Exception as err:  # noqa: BLE001
        _log.debug("computer_use trace fail_error failed (%s)", type(err).__name__)


def recovered(kind: str) -> None:
    """Record an automatic recovery kind (e.g. ``reconnect``, ``wake_page``, ``auto_read``)."""
    try:
        active = _CURRENT.get()
        if active is not None:
            active.note_recovered(kind)
    except Exception as exc:  # noqa: BLE001
        _log.debug("computer_use trace recovered failed (%s)", type(exc).__name__)


def delivery(mode: str, *, default: bool = False) -> None:
    """Record how input was delivered (``accessibility``, ``background``, ``foreground``, ``page``)."""
    try:
        active = _CURRENT.get()
        if active is not None:
            active.note_delivery(mode, default=default)
    except Exception as exc:  # noqa: BLE001
        _log.debug("computer_use trace delivery failed (%s)", type(exc).__name__)


def note_step(action: str = "") -> None:
    """Count one executed step and record its canonical action name (deduped, max 12)."""
    try:
        active = _CURRENT.get()
        if active is not None:
            active.note_step(action)
    except Exception as exc:  # noqa: BLE001
        _log.debug("computer_use trace note_step failed (%s)", type(exc).__name__)


def add_lock_ms(ms: float) -> None:
    """Add lock wait time in milliseconds to the active ``Trace``."""
    try:
        active = _CURRENT.get()
        if active is not None:
            active.add_lock_ms(ms)
    except Exception as exc:  # noqa: BLE001
        _log.debug("computer_use trace add_lock_ms failed (%s)", type(exc).__name__)


def add_read_ms(ms: float) -> None:
    """Add the time one read of a window took to the active ``Trace``."""
    active = _CURRENT.get()
    if active is not None:
        active.add_read_ms(ms)


__all__ = [
    "CAUSES",
    "CODES",
    "DELIVERIES",
    "FAMILIES",
    "FORMS",
    "MAX_ACTIONS",
    "Trace",
    "add_lock_ms",
    "add_read_ms",
    "current",
    "delivery",
    "fail",
    "fail_error",
    "note_step",
    "recovered",
    "using",
]
