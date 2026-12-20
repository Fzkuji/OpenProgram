"""Task handoff from Live Control to a conversation Agent via ``start_owner_turn_when_free``.

Heavy multi-step tasks (editing code, running commands, long research) are
proposed as a draft handoff card on the floating HUD. The user reviews/edits
the task text, chooses a target conversation (or creates a new one), toggles
whether to attach the latest screenshot, and clicks Send (verified via the
physical-input gate). Once confirmed, the turn runs on a daemon thread owned
by :class:`HandoffManager` so closing the HUD never cancels the handed-off work.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import logging
import threading
import time
from typing import Any, Callable, Literal
import uuid

_log = logging.getLogger(__name__)

HANDOFF_AUTOMATION = "live_control"
DEFAULT_WAIT_SECONDS = 600
TITLE_MAX_CHARS = 30
RESULT_PREVIEW_CHARS = 200
MAX_RETAINED_HANDOFFS = 40
PHYSICAL_MIN_AGE_S = 0.5
PHYSICAL_MAX_AGE_S = 1.5

HandoffStatus = Literal["draft", "queued", "running", "done", "failed", "cancelled"]
PhysicalCheckResult = tuple[bool, str, str]
PhysicalChecker = Callable[[Any, float], PhysicalCheckResult]


class HandoffError(RuntimeError):
    """Error raised when a handoff proposal, confirmation, or cancellation fails."""

    def __init__(self, message: str, *, code: str = "handoff_error", status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


@dataclass
class HandoffRecord:
    """Lifecycle record of one Live Control -> Agent conversation handoff."""

    handoff_id: str
    live_session_id: str
    task: str
    target_session_id: str | None = None
    target_project_id: str | None = None
    target_title: str = ""
    with_screenshot: bool = True
    screenshot_jpeg_b64: str | None = None
    status: HandoffStatus = "draft"
    created_at: float = 0.0
    submitted_at: float | None = None
    completed_at: float | None = None
    execution_id: str | None = None
    result_preview: str = ""
    error: str | None = None
    fallback_notice: str | None = None
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "handoff_id": self.handoff_id,
            "live_session_id": self.live_session_id,
            "task": self.task,
            "target_session_id": self.target_session_id,
            "target_project_id": self.target_project_id,
            "target_title": self.target_title,
            "with_screenshot": self.with_screenshot,
            "has_screenshot": bool(self.screenshot_jpeg_b64),
            "status": self.status,
            "created_at": self.created_at,
            "submitted_at": self.submitted_at,
            "completed_at": self.completed_at,
            "execution_id": self.execution_id,
            "result_preview": self.result_preview,
            "error": self.error,
            "fallback_notice": self.fallback_notice,
            "cancelled": self.cancelled,
        }


def _default_session_store() -> Any:
    from openprogram.state.store.session import get_session_store

    return get_session_store()


def _default_agent_profile() -> dict[str, Any]:
    from openprogram.runtime.agent.engine_link import default_agent_profile

    return default_agent_profile() or {}


def _default_turn_starter(
    session_id: str,
    agent_id: str,
    text: str,
    **kwargs: Any,
) -> str | None:
    from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn_when_free

    return start_owner_turn_when_free(session_id, agent_id, text, **kwargs)


def _default_project_id() -> str:
    try:
        from openprogram.state.store.project import project_store as _projects

        proj = _projects.get_default_project()
        pid = getattr(proj, "id", None) if proj is not None else None
        return str(pid or _projects.DEFAULT_PROJECT_ID)
    except Exception:
        return "default"


def _extract_result_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result.strip()
    if isinstance(result, dict):
        for key in ("text", "summary", "output", "content", "message"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""
    for attr in ("text", "summary", "output", "content", "final_text"):
        val = getattr(result, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return str(result).strip()


def _capture_ring_jpeg_b64(live_session: Any) -> str | None:
    if live_session is None:
        return None
    ring = getattr(live_session, "ring", None)
    if ring is None:
        return None
    newest = ring.newest() if callable(getattr(ring, "newest", None)) else None
    jpeg = getattr(newest, "jpeg", None) if newest is not None else None
    if not jpeg:
        return None
    return base64.b64encode(bytes(jpeg)).decode("ascii")


def _default_physical_check(live_session: Any, card_created_at: float) -> PhysicalCheckResult:
    """Verify a real untagged physical user click per #wo-D6 / #wo-D7.

    Never falls back to skipping verification when the monitor is absent or stopped.
    """
    if live_session is not None:
        from .session import LiveControlError

        # Delegate directly to D6's LiveControlSession.verify_physical_approval(shown_at=...).
        sess_verify = getattr(live_session, "verify_physical_approval", None)
        if callable(sess_verify):
            try:
                res = sess_verify(shown_at=card_created_at)
            except LiveControlError as exc:
                return False, str(exc.code or "physical_input_required"), str(exc.message or exc)
            if res is None or res is True:
                return True, "", ""
            if isinstance(res, tuple) and len(res) == 3:
                return bool(res[0]), str(res[1]), str(res[2])
            return False, "physical_input_required", "Please click Send with your mouse to confirm."

        monitor = getattr(live_session, "input_monitor", None)
        if monitor is not None:
            consume = getattr(monitor, "consume_physical_approval", None)
            if callable(consume):
                is_own_point = getattr(live_session, "_is_own_window_at", None) or (lambda _pt: False)
                is_hud_focused = getattr(live_session, "_is_hud_focused", None) or (lambda: False)
                res = consume(
                    shown_at=card_created_at,
                    is_own_point=is_own_point,
                    is_hud_focused=is_hud_focused,
                    min_display_s=PHYSICAL_MIN_AGE_S,
                    window_s=PHYSICAL_MAX_AGE_S,
                )
                if isinstance(res, tuple) and len(res) == 3:
                    return bool(res[0]), str(res[1]), str(res[2])
                if res is True:
                    return True, "", ""
                return False, "physical_input_required", "Please click Send with your mouse to confirm."

            if not getattr(monitor, "is_active", False):
                return (
                    False,
                    "physical_check_unavailable",
                    "Accessibility permission is required to verify physical confirmation clicks.",
                )

    return (
        False,
        "physical_input_required",
        "Please click Send with your mouse to confirm.",
    )


def _signal_live_session(live_session: Any, event_type: str, **data: Any) -> None:
    if live_session is None:
        return
    if getattr(live_session, "state", None) == "stopped":
        return
    signal_fn = getattr(live_session, "_signal", None)
    if callable(signal_fn):
        try:
            signal_fn(event_type, **data)
        except Exception:
            _log.debug("handoff signal delivery failed", exc_info=True)


def _notify_realtime_idle(live_session: Any, summary: str) -> None:
    """Deliver a concise non-interrupting completion note to an active realtime session."""
    if live_session is None or not summary:
        return
    if getattr(live_session, "state", None) == "stopped":
        return
    rt = getattr(live_session, "_realtime", None)
    if rt is None:
        return
    note_fn = getattr(rt, "notify_when_idle", None)
    if callable(note_fn):
        try:
            note_fn(summary)
        except Exception:
            _log.debug("handoff realtime idle notice failed", exc_info=True)


class HandoffManager:
    """Owns draft, queued, running, and completed Live Control task handoffs.

    Independent of individual ``LiveControlSession`` lifecycles so closing the
    floating bar does not cancel already-submitted turns.
    """

    def __init__(
        self,
        *,
        turn_starter: Callable[..., str | None] | None = None,
        session_store_getter: Callable[[], Any] | None = None,
        default_agent_getter: Callable[[], dict[str, Any]] | None = None,
        default_project_getter: Callable[[], str] | None = None,
        physical_checker: PhysicalChecker | None = None,
        wait_s: float = DEFAULT_WAIT_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._turn_starter = turn_starter or _default_turn_starter
        self._get_store = session_store_getter or _default_session_store
        self._get_default_agent = default_agent_getter or _default_agent_profile
        self._get_default_project = default_project_getter or _default_project_id
        self._physical_checker = physical_checker or _default_physical_check
        self._wait_s = wait_s
        self._clock = clock or time.monotonic

        self._lock = threading.RLock()
        self._records: dict[str, HandoffRecord] = {}
        self._threads: dict[str, threading.Thread] = {}

    def _prune_locked(self) -> None:
        if len(self._records) <= MAX_RETAINED_HANDOFFS:
            return
        finished = sorted(
            (r for r in self._records.values() if r.status in ("done", "failed", "cancelled")),
            key=lambda r: r.completed_at or r.created_at,
        )
        excess = len(self._records) - MAX_RETAINED_HANDOFFS
        for old in finished[: max(0, excess)]:
            self._records.pop(old.handoff_id, None)
            self._threads.pop(old.handoff_id, None)

    def get(self, handoff_id: str) -> HandoffRecord | None:
        with self._lock:
            return self._records.get(handoff_id)

    def list_for_session(self, live_session_id: str | None = None) -> list[HandoffRecord]:
        with self._lock:
            items = list(self._records.values())
        if live_session_id:
            items = [r for r in items if r.live_session_id == live_session_id]
        items.sort(key=lambda r: r.created_at, reverse=True)
        return items

    def propose(
        self,
        *,
        task: str,
        target_session_id: str | None = None,
        target_project_id: str | None = None,
        with_screenshot: bool = True,
        live_session: Any = None,
        live_session_id: str = "",
        screenshot_jpeg_b64: str | None = None,
        allow_empty: bool = False,
    ) -> HandoffRecord:
        """Create a draft handoff card for user review before confirmation."""
        cleaned = (task or "").strip()
        if not cleaned and not allow_empty:
            raise HandoffError("Task description cannot be empty.", code="empty_task", status_code=400)

        sid = (target_session_id or "").strip() or None
        pid = (target_project_id or "").strip() or None
        fallback_notice: str | None = None
        target_title = cleaned[:TITLE_MAX_CHARS] or "New conversation"

        if sid is not None:
            store = self._get_store()
            meta = store.get_session_meta(sid) if store is not None else None
            if meta is None or meta.get("archived") or meta.get("deleted"):
                sid = None
                fallback_notice = "Target conversation was archived or deleted; will start a new conversation."
            else:
                target_title = str(meta.get("title") or "").strip() or cleaned[:TITLE_MAX_CHARS] or "Conversation"

        jpeg_b64 = screenshot_jpeg_b64 if screenshot_jpeg_b64 is not None else _capture_ring_jpeg_b64(live_session)
        monitor = getattr(live_session, "input_monitor", None) if live_session is not None else None
        mon_clock = getattr(monitor, "_clock", None) if monitor is not None else None
        created_at = mon_clock() if (self._clock is time.monotonic and callable(mon_clock)) else self._clock()
        rec = HandoffRecord(
            handoff_id="ho_" + uuid.uuid4().hex[:16],
            live_session_id=live_session_id or str(getattr(live_session, "id", "") or ""),
            task=cleaned,
            target_session_id=sid,
            target_project_id=pid,
            target_title=target_title,
            with_screenshot=bool(with_screenshot),
            screenshot_jpeg_b64=jpeg_b64,
            status="draft",
            created_at=created_at,
            fallback_notice=fallback_notice,
        )
        with self._lock:
            self._records[rec.handoff_id] = rec
            self._prune_locked()
        _signal_live_session(live_session, "handoff.proposed", handoff=rec.to_dict())
        return rec

    def _resolve_target_conversation(
        self,
        *,
        task: str,
        target_session_id: str | None,
        target_project_id: str | None,
    ) -> tuple[str, str, str, str | None]:
        """Return ``(session_id, agent_id, title, fallback_notice)``."""
        store = self._get_store()
        fallback_notice: str | None = None

        if target_session_id:
            meta = store.get_session_meta(target_session_id) if store is not None else None
            if meta is not None and not meta.get("archived") and not meta.get("deleted"):
                agent_id = str(meta.get("agent_id") or "").strip()
                if not agent_id:
                    prof = self._get_default_agent() or {}
                    agent_id = str(prof.get("id") or "default")
                title = str(meta.get("title") or "").strip() or task[:TITLE_MAX_CHARS]
                return target_session_id, agent_id, title, None
            fallback_notice = "Target conversation was archived or deleted; started a new conversation."

        prof = self._get_default_agent() or {}
        agent_id = str(prof.get("id") or "default")
        title = task[:TITLE_MAX_CHARS]
        new_session_id = "lc_ho_" + uuid.uuid4().hex[:16]
        project_id = target_project_id or self._get_default_project()
        if store is not None:
            store.create_session(
                new_session_id,
                agent_id,
                title=title,
                project_id=project_id,
            )
        return new_session_id, agent_id, title, fallback_notice

    def submit(
        self,
        handoff_id: str,
        *,
        task: str | None = None,
        target_session_id: str | None | object = ...,
        target_project_id: str | None | object = ...,
        with_screenshot: bool | None = None,
        live_session: Any = None,
    ) -> HandoffRecord:
        """Confirm a draft handoff card after physical-click verification and start its turn.

        Idempotent on ``handoff_id``: duplicate submits after the first transition
        return the existing record without starting a second turn.
        """
        with self._lock:
            rec = self._records.get(handoff_id)
            if rec is None:
                raise HandoffError(f"Unknown handoff {handoff_id!r}.", code="handoff_not_found", status_code=404)
            if rec.status in ("queued", "running", "done"):
                return rec
            if rec.status == "cancelled":
                raise HandoffError("Handoff was already cancelled.", code="handoff_cancelled", status_code=409)
            created_at = rec.created_at

        # Enforce D6 physical click verification BEFORE modifying/dispatching.
        ok, err_code, err_msg = self._physical_checker(live_session, created_at)
        if not ok:
            raise HandoffError(
                err_msg or "Please click Send with your mouse to confirm.",
                code=err_code or "physical_input_required",
                status_code=403,
            )

        with self._lock:
            rec = self._records.get(handoff_id)
            if rec is None:
                raise HandoffError(f"Unknown handoff {handoff_id!r}.", code="handoff_not_found", status_code=404)
            if rec.status in ("queued", "running", "done"):
                return rec
            if rec.status == "cancelled":
                raise HandoffError("Handoff was already cancelled.", code="handoff_cancelled", status_code=409)

            if task is not None:
                cleaned = task.strip()
                if not cleaned:
                    raise HandoffError("Task description cannot be empty.", code="empty_task", status_code=400)
                rec.task = cleaned
            elif not rec.task.strip():
                raise HandoffError("Task description cannot be empty.", code="empty_task", status_code=400)
            if target_session_id is not ...:
                rec.target_session_id = (str(target_session_id).strip() or None) if target_session_id is not None else None
            if target_project_id is not ...:
                rec.target_project_id = (str(target_project_id).strip() or None) if target_project_id is not None else None
            if with_screenshot is not None:
                rec.with_screenshot = bool(with_screenshot)
            if rec.with_screenshot and not rec.screenshot_jpeg_b64:
                rec.screenshot_jpeg_b64 = _capture_ring_jpeg_b64(live_session)

            # Resolve target conversation now (creating a new one if needed / archived / deleted).
            session_id, agent_id, title, fallback = self._resolve_target_conversation(
                task=rec.task,
                target_session_id=rec.target_session_id,
                target_project_id=rec.target_project_id,
            )
            rec.target_session_id = session_id
            rec.target_title = title
            if fallback is not None:
                rec.fallback_notice = fallback
            rec.error = None
            rec.cancelled = False
            rec.status = "queued"
            rec.submitted_at = self._clock()

            attachments = (
                [{"type": "image", "media_type": "image/jpeg", "data": rec.screenshot_jpeg_b64}]
                if rec.with_screenshot and rec.screenshot_jpeg_b64
                else None
            )
            text_snapshot = rec.task
            hid = rec.handoff_id

            def _on_done(result: Any) -> None:
                preview = _extract_result_text(result)[:RESULT_PREVIEW_CHARS]
                with self._lock:
                    if rec.status != "cancelled":
                        rec.result_preview = preview
                        rec.status = "done"
                        rec.completed_at = self._clock()
                    snap = rec.to_dict()
                _log.info("Live Control handoff completed (handoff_id=%s, status=%s)", hid, snap["status"])
                _signal_live_session(live_session, "handoff.updated", handoff=snap)
                if preview:
                    _notify_realtime_idle(live_session, f"Handed-off task finished: {preview}")

            def _runner() -> None:
                try:
                    exec_id = self._turn_starter(
                        session_id,
                        agent_id,
                        text_snapshot,
                        name=f"live-control-{hid}",
                        automation=HANDOFF_AUTOMATION,
                        msg_id=hid,
                        attachments=attachments,
                        wait_s=self._wait_s,
                        give_up_when=lambda: rec.cancelled,
                        on_done=_on_done,
                    )
                except Exception as exc:
                    with self._lock:
                        if rec.status != "cancelled":
                            rec.status = "failed"
                            rec.error = str(exc) or "Failed to start conversation turn."
                            rec.completed_at = self._clock()
                        snap = rec.to_dict()
                    _log.warning("Live Control handoff dispatch failed (handoff_id=%s)", hid, exc_info=True)
                    _signal_live_session(live_session, "handoff.updated", handoff=snap)
                    return

                with self._lock:
                    if exec_id is None:
                        if rec.cancelled:
                            rec.status = "cancelled"
                        else:
                            rec.status = "failed"
                            rec.error = "Conversation remained busy for 10 minutes."
                        rec.completed_at = self._clock()
                    else:
                        rec.execution_id = str(exec_id)
                        if rec.status == "queued":
                            rec.status = "running"
                    snap = rec.to_dict()
                _log.info("Live Control handoff status updated (handoff_id=%s, status=%s)", hid, snap["status"])
                _signal_live_session(live_session, "handoff.updated", handoff=snap)

            thread = threading.Thread(target=_runner, name=f"live-control-handoff-{hid}", daemon=True)
            self._threads[hid] = thread
            thread.start()
            snap = rec.to_dict()

        _signal_live_session(live_session, "handoff.updated", handoff=snap)
        return rec

    def cancel(self, handoff_id: str, *, live_session: Any = None) -> HandoffRecord:
        """Cancel a draft or queued handoff card before its turn begins."""
        with self._lock:
            rec = self._records.get(handoff_id)
            if rec is None:
                raise HandoffError(f"Unknown handoff {handoff_id!r}.", code="handoff_not_found", status_code=404)
            if rec.status in ("draft", "queued", "failed"):
                rec.cancelled = True
                rec.status = "cancelled"
                rec.completed_at = self._clock()
            snap = rec.to_dict()
        _signal_live_session(live_session, "handoff.updated", handoff=snap)
        return rec

    def join(self, handoff_id: str, timeout: float = 5.0) -> None:
        """Wait for a handoff dispatch thread (primarily for deterministic tests)."""
        with self._lock:
            thread = self._threads.get(handoff_id)
        if thread is not None:
            thread.join(timeout=timeout)


_DEFAULT_MANAGER = HandoffManager()


def get_handoff_manager() -> HandoffManager:
    """Return the process-wide Live Control handoff manager."""
    return _DEFAULT_MANAGER
