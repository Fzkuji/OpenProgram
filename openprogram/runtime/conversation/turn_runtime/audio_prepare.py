"""Asynchronous pre-LLM audio attachment transcription stage for admitted turns.

Runs inside ``_process_turn_once`` AFTER durable admission and ``chat_ack``,
so slow local cold starts, model downloads, or cloud transcription never
stall message acknowledgement or pre-admission branch locks.

State transitions are atomically merged onto the persisted user node
(``metadata.audio_attachments``) under the conversation write lock and
broadcast via ``audio_transcription_updated`` events.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from openprogram.host._platform.language import tr
from openprogram.runtime import speech_link
from openprogram.state import audio_attachments as aa

_log = logging.getLogger(__name__)


@dataclass
class AudioPrepareOutcome:
    """Result of preparing a turn's audio attachments before calling the LLM."""

    proceed_to_llm: bool = True
    cancelled: bool = False
    worker_stopping: bool = False
    reason_code: str = ""
    message: str = ""
    audio_attachments: list[dict[str, Any]] = field(default_factory=list)


_merge_entry = aa.merge_audio_attachment_entry
reconcile_interrupted_audio = aa.reconcile_interrupted_audio


def _emit_update(
    on_event: Callable[[dict[str, Any]], None] | None,
    session_id: str,
    user_msg_id: str,
    entry: dict[str, Any],
) -> None:
    if on_event is None:
        return
    try:
        on_event({
            "type": "chat_response",
            "data": {
                "type": "audio_transcription_updated",
                "session_id": session_id,
                "msg_id": user_msg_id,
                "attachment_id": entry.get("attachment_id"),
                "attachment": aa.public_audio_attachment(entry),
            },
        })
    except Exception:
        _log.debug("audio_transcription_updated emission failed", exc_info=True)


def _has_non_audio_files(raw_content: str, audio_entries: list[dict[str, Any]], req_attachments: Any) -> bool:
    """Whether the message carries any image, document, or non-audio attachment."""
    import json
    from openprogram.state.messages import attachment_markers

    if isinstance(req_attachments, list):
        for att in req_attachments:
            if isinstance(att, dict) and not aa.is_audio_attachment(att):
                return True
    audio_paths = {str(e.get("stored_path") or "") for e in audio_entries if e.get("stored_path")}
    for match in attachment_markers._marker_matches(str(raw_content or "")):  # noqa: SLF001
        paths: list[str] = []
        if match.re is attachment_markers.JSON_MENTION_RE:
            for group_idx in (5, 6):
                raw_g = match.group(group_idx)
                if raw_g is not None:
                    try:
                        decoded = json.loads(raw_g)
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if isinstance(decoded, str) and decoded:
                        paths.append(decoded)
        else:
            raw_p = match.group(5).strip()
            if raw_p:
                paths.append(raw_p)
        if not any(p in audio_paths for p in paths):
            return True
    return False


def _has_native_audio(req_attachments: Any) -> bool:
    if not isinstance(req_attachments, list):
        return False
    return any(isinstance(a, dict) and a.get("type") == "audio" and a.get("data") for a in req_attachments)


def _primary_failure(entries: list[dict[str, Any]]) -> tuple[str, str]:
    """Return ``(reason_code, user_facing_message)`` for an unactionable voice-only turn."""
    for entry in entries:
        tx = entry.get("transcription") if isinstance(entry.get("transcription"), dict) else {}
        status = str(tx.get("status") or "")
        if status == "blocked_by_privacy":
            code = str(tx.get("error_code") or "cloud_consent_required")
            msg = str(tx.get("error_message") or tr(
                "Voice message could not be transcribed because cloud transcription requires authorization.",
                "语音消息未转写：使用云端语音识别需要你的确认。",
            ))
            return code, msg
    for entry in entries:
        tx = entry.get("transcription") if isinstance(entry.get("transcription"), dict) else {}
        if tx.get("status") == "failed":
            code = str(tx.get("error_code") or "transcription_failed")
            msg = str(tx.get("error_message") or tr(
                "Voice message could not be transcribed. The recording was kept so you can retry.",
                "语音消息未能转写。录音已保留，可以稍后重试。",
            ))
            return code, msg
    for entry in entries:
        tx = entry.get("transcription") if isinstance(entry.get("transcription"), dict) else {}
        if tx.get("status") == "silent":
            return (
                "audio_silent",
                tr(
                    "No speech was detected in the voice message.",
                    "语音消息中没有检测到说话内容。",
                ),
            )
    return (
        "transcription_failed",
        tr(
            "Voice message could not be transcribed. The recording was kept so you can retry.",
            "语音消息未能转写。录音已保留，可以稍后重试。",
        ),
    )


def prepare_turn_audio(
    *,
    db: Any,
    req: Any,
    user_msg_id: str,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    restarted: bool = False,
) -> AudioPrepareOutcome:
    """Run async transcription for any pending ``audio_attachments`` on ``user_msg_id``.

    Returns an :class:`AudioPrepareOutcome` indicating whether the turn should
    continue into the LLM loop, cancel cleanly, or settle without an LLM call.
    """
    node = db.get_node(req.session_id, user_msg_id)
    if node is None:
        return AudioPrepareOutcome(proceed_to_llm=True)
    meta = node.metadata or {}
    raw_entries = meta.get("audio_attachments")
    if not isinstance(raw_entries, list) or not raw_entries:
        return AudioPrepareOutcome(proceed_to_llm=True)

    entries = [dict(item) for item in raw_entries if isinstance(item, dict)]
    if not entries:
        return AudioPrepareOutcome(proceed_to_llm=True)

    # Worker-restart reconciliation: any entry stuck in ``transcribing`` or marked
    # ``worker_restarted`` from an interrupted worker is reset to ``pending`` when
    # the same ``user_msg_id`` is re-run on recovery.
    if restarted:
        for idx, entry in enumerate(entries):
            aid = str(entry.get("attachment_id") or "")
            if not aid:
                continue
            tx = entry.get("transcription") if isinstance(entry.get("transcription"), dict) else {}
            if tx.get("status") == "transcribing" or (
                tx.get("status") == "failed" and tx.get("error_code") == "worker_restarted"
            ):
                updated = _merge_entry(
                    db, req.session_id, user_msg_id, aid,
                    {"status": "pending", "progress": 0.0, "error_code": None, "error_message": None},
                )
                if updated is not None:
                    entries[idx] = updated

    session_dir = None
    try:
        session_dir = db._session_dir(req.session_id)  # noqa: SLF001
    except Exception:
        session_dir = None
    # Store cache at ``session_dir/.audio_transcripts.json`` (outside ``files/``
    # so ``record/removal.py:sweep_files`` never deletes it after 24 h).
    cache_dir = str(Path(session_dir)) if session_dir else None

    from openprogram.runtime.conversation.run_control import is_worker_stopping, woken_by_stop

    class _CompositeCancel:
        """Observe both plain ``cancel_event.set()`` and worker-shutdown wakeups."""

        def __init__(self, primary: threading.Event, woken: threading.Event) -> None:
            self._primary = primary
            self._woken = woken

        def is_set(self) -> bool:
            return self._primary.is_set() or self._woken.is_set() or is_worker_stopping()

    user_cancel = cancel_event if cancel_event is not None else threading.Event()
    any_cancelled = False
    stopped_for_worker = False
    with woken_by_stop(user_cancel) as stop_or_cancel:
        combined_cancel = _CompositeCancel(user_cancel, stop_or_cancel)
        for idx, entry in enumerate(entries):
            aid = str(entry.get("attachment_id") or "")
            if not aid:
                continue
            tx = entry.get("transcription") if isinstance(entry.get("transcription"), dict) else {}
            status = str(tx.get("status") or "")
            if status != "pending":
                continue

            if is_worker_stopping() and not user_cancel.is_set():
                stopped_for_worker = True
                break

            if user_cancel.is_set():
                updated = _merge_entry(db, req.session_id, user_msg_id, aid, {"status": "cancelled"})
                if updated is not None:
                    entries[idx] = updated
                    _emit_update(on_event, req.session_id, user_msg_id, updated)
                any_cancelled = True
                continue

            running = _merge_entry(
                db, req.session_id, user_msg_id, aid,
                {"status": "transcribing", "progress": 0.0, "error_code": None, "error_message": None},
            )
            if running is not None:
                entries[idx] = running
                _emit_update(on_event, req.session_id, user_msg_id, running)

            def _on_progress(prog: dict[str, Any], *, _aid: str = aid, _idx: int = idx) -> None:
                patched = _merge_entry(
                    db, req.session_id, user_msg_id, _aid,
                    {
                        "status": "transcribing",
                        "progress": prog.get("progress"),
                        "chunk_index": prog.get("chunk_index"),
                        "chunk_total": prog.get("chunk_total"),
                        **({"engine": prog["engine"]} if prog.get("engine") else {}),
                        **({"model": prog["model"]} if prog.get("model") else {}),
                    },
                )
                if patched is not None:
                    entries[_idx] = patched
                    _emit_update(on_event, req.session_id, user_msg_id, patched)

            try:
                result = speech_link.transcribe_attachment(
                    str(entry.get("stored_path") or ""),
                    sha256=str(entry.get("sha256") or ""),
                    language=str(tx.get("language") or "auto"),
                    cache_dir=cache_dir,
                    cancel_event=combined_cancel,
                    on_progress=_on_progress,
                )
            except Exception as exc:  # noqa: BLE001
                _log.warning("audio transcription failed for %s/%s: %s", req.session_id, aid, type(exc).__name__)
                result = {
                    "status": "failed",
                    "text": "",
                    "segments": [],
                    "error_code": "stt_unavailable",
                    "error_message": str(exc) or type(exc).__name__,
                }

            if result.get("status") == "cancelled" and is_worker_stopping() and not user_cancel.is_set():
                # Graceful worker shutdown woke the cancel token: keep the attachment
                # pending for restart recovery instead of marking it user-cancelled.
                reset = _merge_entry(
                    db, req.session_id, user_msg_id, aid,
                    {"status": "pending", "progress": None, "error_code": None, "error_message": None},
                )
                if reset is not None:
                    entries[idx] = reset
                stopped_for_worker = True
                break

            settled = _merge_entry(
                db, req.session_id, user_msg_id, aid,
                {
                    **result,
                    "progress": 1.0 if result.get("status") == "completed" else None,
                },
            )
            if settled is not None:
                entries[idx] = settled
                _emit_update(on_event, req.session_id, user_msg_id, settled)
            if result.get("status") == "cancelled":
                any_cancelled = True

    if stopped_for_worker or (is_worker_stopping() and not user_cancel.is_set()):
        return AudioPrepareOutcome(
            proceed_to_llm=False,
            worker_stopping=True,
            reason_code="worker_stopping",
            audio_attachments=entries,
        )

    if any_cancelled or user_cancel.is_set():
        return AudioPrepareOutcome(
            proceed_to_llm=False,
            cancelled=True,
            reason_code="cancelled",
            audio_attachments=entries,
        )

    raw_content = str(node.output or getattr(req, "user_text", "") or "")
    has_other = _has_non_audio_files(raw_content, entries, getattr(req, "attachments", None))
    has_native = _has_native_audio(getattr(req, "attachments", None))

    if not aa.has_actionable_turn_input(
        raw_content, entries, has_non_audio_attachments=has_other, has_native_audio=has_native,
    ):
        reason_code, message = _primary_failure(entries)
        return AudioPrepareOutcome(
            proceed_to_llm=False,
            cancelled=False,
            reason_code=reason_code,
            message=message,
            audio_attachments=entries,
        )

    # Render trust-tiered audio transcripts into the turn's in-memory model prompt
    # WITHOUT mutating ``node.output`` on disk, matching ``session_dag/render.py``.
    rendered_audio = aa.render_audio_attachments_for_model(entries)
    if rendered_audio:
        base_text = str(getattr(req, "user_text", "") or "")
        if rendered_audio not in base_text:
            req.user_text = f"{base_text}\n\n{rendered_audio}".strip() if base_text.strip() else rendered_audio

    return AudioPrepareOutcome(
        proceed_to_llm=True,
        audio_attachments=entries,
    )


__all__ = ["AudioPrepareOutcome", "prepare_turn_audio", "reconcile_interrupted_audio"]
