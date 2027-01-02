"""Thread-safe bridge from Agent tools to open ONLYOFFICE browser tabs.

Lives inside the ``office_editor`` application (Layer 8) and never imports
``openprogram.interfaces.*``. The server WebSocket handlers register each
connected local owner socket together with a ``send_frame`` callback, and
deliver matching ``office_live_result`` replies back here.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import threading
import time
from typing import Any, Callable
import uuid

from .live_commands import infer_editor_kind, is_mutating_command, validate_live_command

_MAX_EDITORS_PER_OWNER = 64
_MAX_PENDING = 64
_MAX_RESULT_BYTES = 2 * 1024 * 1024


def _normalize_fs_path(path: str) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(os.path.realpath(path))
    except OSError:
        return os.path.normcase(os.path.abspath(path))


@dataclass(frozen=True)
class LiveOfficeEditor:
    """One live ONLYOFFICE editor mounted inside a connected local UI window."""

    owner_id: int
    identity_key: str
    kind: str
    file_name: str
    resolved_path: str
    normalized_path: str
    editable: bool
    project_id: str = ""
    relative_path: str = ""
    updated_at: float = 0.0

    def public_dict(self) -> dict[str, Any]:
        return {
            "identity_key": self.identity_key,
            "kind": self.kind,
            "file_name": self.file_name,
            "resolved_path": self.resolved_path,
            "editable": self.editable,
            "project_id": self.project_id,
            "path": self.relative_path,
        }


class OfficeLiveBridge:
    """Registry of open local ONLYOFFICE editors and pending command RPCs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # owner_id -> (send_frame, list[LiveOfficeEditor])
        self._owners: dict[int, tuple[Callable[[str], bool], list[LiveOfficeEditor]]] = {}
        # req_id -> (event, holder, owner_id)
        self._pending: dict[str, tuple[threading.Event, dict[str, Any], int]] = {}

    def register_editors(
        self,
        owner: Any,
        editors: list[dict[str, Any]],
        send_frame: Callable[[str], bool],
    ) -> int:
        """Replace the registered open Office editor set for ``owner``."""
        owner_id = id(owner)
        now = time.monotonic()
        accepted: list[LiveOfficeEditor] = []
        seen_keys: set[str] = set()
        for raw in editors[:_MAX_EDITORS_PER_OWNER]:
            if not isinstance(raw, dict):
                continue
            identity_key = raw.get("identity_key")
            kind = raw.get("kind")
            resolved_path = raw.get("resolved_path")
            if (
                not isinstance(identity_key, str) or not identity_key or len(identity_key) > 512
                or identity_key in seen_keys
                or kind not in {"word", "cell", "slide"}
                or not isinstance(resolved_path, str) or not resolved_path or len(resolved_path) > 4096
            ):
                continue
            seen_keys.add(identity_key)
            file_name = raw.get("file_name")
            if not isinstance(file_name, str) or not file_name:
                file_name = os.path.basename(resolved_path)
            project_id = raw.get("project_id") if isinstance(raw.get("project_id"), str) else ""
            relative_path = raw.get("path") if isinstance(raw.get("path"), str) else ""
            accepted.append(
                LiveOfficeEditor(
                    owner_id=owner_id,
                    identity_key=identity_key,
                    kind=kind,
                    file_name=file_name[:512],
                    resolved_path=resolved_path,
                    normalized_path=_normalize_fs_path(resolved_path),
                    editable=bool(raw.get("editable")),
                    project_id=project_id[:128],
                    relative_path=relative_path[:2048],
                    updated_at=now,
                )
            )
        with self._lock:
            if accepted:
                self._owners[owner_id] = (send_frame, accepted)
            else:
                self._owners.pop(owner_id, None)
        return len(accepted)

    def release_owner(self, owner: Any) -> None:
        """Drop all registered editors for a disconnected socket and wake pending waits."""
        owner_id = id(owner)
        with self._lock:
            self._owners.pop(owner_id, None)
            to_wake = [
                (ev, holder)
                for ev, holder, expected_owner in self._pending.values()
                if expected_owner == owner_id
            ]
            for ev, holder in to_wake:
                if "result" not in holder:
                    holder["result"] = {
                        "ok": False,
                        "reason_code": "editor_disconnected",
                        "error": "The OpenProgram window hosting this Office document disconnected.",
                    }
                    ev.set()

    def list_editors(self) -> list[dict[str, Any]]:
        """Snapshot of currently open local ONLYOFFICE editors."""
        with self._lock:
            return [
                entry.public_dict()
                for _send, entries in self._owners.values()
                for entry in entries
            ]

    def receive_result(self, owner: Any, req_id: str, payload: dict[str, Any]) -> bool:
        """Deliver a UI reply to the waiting command caller (claim-once, owner-checked)."""
        if not isinstance(req_id, str) or not req_id or not isinstance(payload, dict):
            return False
        if len(json.dumps(payload, default=str)) > _MAX_RESULT_BYTES:
            payload = {
                "ok": False,
                "reason_code": "result_too_large",
                "error": "Live command result exceeded the maximum allowed size.",
            }
        owner_id = id(owner)
        with self._lock:
            pending = self._pending.get(req_id)
            if pending is None:
                return False
            ev, holder, expected_owner = pending
            if expected_owner != owner_id or "result" in holder:
                return False
            holder["result"] = payload
            ev.set()
            return True

    def _find_target(self, file_path: str, *, require_editable: bool) -> tuple[Callable[[str], bool], LiveOfficeEditor] | tuple[None, str]:
        target_norm = _normalize_fs_path(file_path)
        matches: list[tuple[Callable[[str], bool], LiveOfficeEditor]] = []
        with self._lock:
            for send_frame, entries in self._owners.values():
                for entry in entries:
                    if entry.normalized_path == target_norm:
                        matches.append((send_frame, entry))
        if not matches:
            return None, "document_not_open"
        # Prefer an editable tab, most recently registered first.
        matches.sort(key=lambda pair: (pair[1].editable, pair[1].updated_at), reverse=True)
        send_frame, chosen = matches[0]
        if require_editable and not chosen.editable:
            return None, "document_readonly"
        return send_frame, chosen

    def execute_command(
        self,
        file_path: str,
        op: str,
        params: dict[str, Any] | None = None,
        *,
        save: bool = True,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Validate and execute one allowlisted command against an open ONLYOFFICE editor."""
        kind = infer_editor_kind(file_path)
        if kind is None:
            return {
                "ok": False,
                "reason_code": "unsupported_format",
                "error": f"Live ONLYOFFICE commands do not support {os.path.basename(file_path)!r}.",
            }
        try:
            command = validate_live_command(kind, op, params)
        except ValueError as exc:
            return {
                "ok": False,
                "reason_code": "invalid_command",
                "error": str(exc),
            }

        mutates = is_mutating_command(kind, op)
        send_frame, target_or_reason = self._find_target(file_path, require_editable=mutates)
        if send_frame is None:
            if target_or_reason == "document_readonly":
                return {
                    "ok": False,
                    "reason_code": "document_readonly",
                    "error": (
                        f"{os.path.basename(file_path)} is open in ONLYOFFICE in read-only mode. "
                        "Switch the document tab to edit mode or use offline file editing."
                    ),
                }
            return {
                "ok": False,
                "reason_code": "document_not_open",
                "error": (
                    f"{os.path.basename(file_path)} is not currently open in the ONLYOFFICE editor. "
                    "Open it in OpenProgram to apply live undoable commands, or edit it on disk with the office-files skill."
                ),
            }

        assert isinstance(target_or_reason, LiveOfficeEditor)
        entry = target_or_reason
        if entry.kind != kind:
            return {
                "ok": False,
                "reason_code": "editor_kind_mismatch",
                "error": f"Open editor kind ({entry.kind}) does not match {kind}.",
            }

        req_id = uuid.uuid4().hex
        ev = threading.Event()
        holder: dict[str, Any] = {}
        with self._lock:
            if len(self._pending) >= _MAX_PENDING:
                return {
                    "ok": False,
                    "reason_code": "bridge_busy",
                    "error": "Too many live Office commands are already in flight.",
                }
            self._pending[req_id] = (ev, holder, entry.owner_id)

        frame = json.dumps({
            "type": "office.live_command",
            "data": {
                "req_id": req_id,
                "identity_key": entry.identity_key,
                "kind": kind,
                "command": command,
                "save": bool(save and mutates),
            },
        })
        try:
            if not send_frame(frame):
                return {
                    "ok": False,
                    "reason_code": "send_failed",
                    "error": "Could not deliver live command to the OpenProgram window.",
                }
            if not ev.wait(max(0.1, float(timeout))):
                return {
                    "ok": False,
                    "reason_code": "timeout",
                    "error": f"Timed out waiting for ONLYOFFICE to execute {op} ({timeout:g}s).",
                }
            reply = holder.get("result")
            if not isinstance(reply, dict):
                return {
                    "ok": False,
                    "reason_code": "empty_reply",
                    "error": "ONLYOFFICE returned an empty reply.",
                }
            return reply
        finally:
            with self._lock:
                self._pending.pop(req_id, None)


__all__ = ["LiveOfficeEditor", "OfficeLiveBridge"]
