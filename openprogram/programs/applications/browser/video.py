"""Video recording of one pane of the App, for ``computer_use(type="browser")``.

The App records itself: the window that shows the conversation captures its
own page (or an owned web tab's own main frame) as a stream and writes an
H.264 MP4 (see ``apps/web/lib/desktop/recording/pane-recorder.ts``). This
module names the raw file, sends the commands over the desktop link, keeps a
lightweight sidecar JSON of pointer/click events alongside the raw MP4,
handles optional workspace output paths and first/last frame previews, stops
active recordings when their owning run ends, and exposes post-recording
effect export via ``video_export``.

- ``list_panes``: the panes on screen in that window (tabs, sidebars, panels, web tabs).
- ``start_video_recording(pane, max_duration, path?)``: returns at once; the
  Agent acts while it records.
- ``stop_video_recording(discard?, path?, include_frames?)``: the file, its
  length, its size, optional workspace copy, and optional first/last PNG frames.
- ``export_video_recording(source, path?, ...)``: renders a second MP4 with
  optional pointer cursor/click ripples, smooth click zoom, and rounded padded
  framing while keeping the raw recording intact.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import replace_file
from openprogram.programs._authoring.helpers import read_duration_limit


def _video_export():
    from openprogram.programs.applications.browser import video_export

    return video_export

ACTIONS = (
    "list_panes",
    "start_video_recording",
    "stop_video_recording",
    "export_video_recording",
)

DEFAULT_SECONDS = 60.0
MAX_SECONDS = 600.0
KEEP_RECORDINGS = 20
MAX_EVENTS = 20_000

_NO_APP = ("Video recording needs the OpenProgram desktop App with a window open; "
           "open it and call again.")


@dataclass
class _ActiveRecording:
    session: str
    execution: str
    pane: str
    raw_path: Path
    events_path: Path
    target_path: Path | None
    width: int | None
    height: int | None
    started_at: float
    events: list[dict[str, Any]] = field(default_factory=list)
    events_dropped: int = 0


_ACTIVE_LOCK = threading.Lock()
_ACTIVE: dict[str, _ActiveRecording] = {}


def folder() -> Path:
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "computer-use" / "video"


def new_path(pane: str) -> Path:
    """A fresh file name for a recording of ``pane``; older inactive recordings beyond the newest are removed."""
    root = folder()
    root.mkdir(parents=True, exist_ok=True)
    all_mp4s = sorted(root.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
    to_remove = len(all_mp4s) - (KEEP_RECORDINGS - 1)
    if to_remove > 0:
        with _ACTIVE_LOCK:
            protected = {active.raw_path.resolve() for active in _ACTIVE.values()}
        for old in all_mp4s:
            if to_remove <= 0:
                break
            if old.resolve() in protected:
                continue
            old.unlink(missing_ok=True)
            _video_export().sidecar_path(old).unlink(missing_ok=True)
            stem = old.with_suffix("")
            for suffix in ("-first.png", "-last.png"):
                Path(f"{stem}{suffix}").unlink(missing_ok=True)
            to_remove -= 1
    stem = "".join(c if c.isalnum() else "-" for c in pane).strip("-").lower()[:40] or "pane"
    path = root / f"{time.strftime('%Y%m%d-%H%M%S')}-{stem}.mp4"
    suffix = 1
    while path.exists():
        suffix += 1
        path = root / f"{time.strftime('%Y%m%d-%H%M%S')}-{stem}-{suffix}.mp4"
    return path


def _current_execution_id() -> str:
    try:
        from openprogram.runtime.execution.run_control import get_current_execution_id

        return str(get_current_execution_id() or "")
    except Exception:
        return ""


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _resolve_candidate_path(raw_path: str) -> str:
    from openprogram.host._platform.filesystem import drive_path

    candidate = drive_path(raw_path)
    if not os.path.isabs(candidate):
        try:
            from openprogram.state.worktree.path_resolve import resolve_path

            candidate, _ = resolve_path(candidate)
        except Exception:
            candidate = os.path.abspath(candidate)
    return candidate


def _resolve_read_path(raw_path: str) -> tuple[Path | None, str | None]:
    """Resolve and validate an input path against the sandbox read policy."""
    value = str(raw_path or "").strip()
    if not value:
        return None, None
    from openprogram.host.sandbox import validate_read_path

    candidate = _resolve_candidate_path(value)
    violation = validate_read_path(candidate)
    if violation:
        return None, str(violation)
    return Path(candidate), None


def _resolve_workspace_path(raw_path: str) -> tuple[Path | None, str | None]:
    """Resolve and validate an optional output MP4 path against the sandbox write policy."""
    value = str(raw_path or "").strip()
    if not value:
        return None, None
    from openprogram.host.sandbox import validate_write_path

    candidate = _resolve_candidate_path(value)
    if Path(candidate).suffix.lower() != ".mp4":
        return None, "path must end with .mp4"
    violation = validate_write_path(candidate)
    if violation:
        return None, str(violation)
    return Path(candidate), None


def _frame_snapshot_dir(video_path: Path) -> tuple[Path | None, str | None]:
    """Return ``output_dir`` for PNG snapshots, checking write policy outside ``folder()``."""
    if _is_under(video_path, folder()):
        return None, None
    from openprogram.host.sandbox import validate_write_path

    stem = video_path.with_suffix("")
    for suffix in ("-first.png", "-last.png"):
        violation = validate_write_path(f"{stem}{suffix}")
        if violation:
            return None, str(violation)
    return None, None


def _atomic_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(f".{destination.name}.{os.getpid()}.part")
    try:
        shutil.copyfile(source, tmp)
        replace_file(tmp, destination)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _write_sidecar(active: _ActiveRecording, *, duration: float, reason: str) -> Path:
    events = list(active.events)
    if not events or events[-1].get("kind") != "stop":
        events.append({"t": round(max(0.0, duration), 4), "kind": "stop", "reason": reason})
    payload: dict[str, Any] = {
        "version": 1,
        "pane": active.pane,
        "width": active.width,
        "height": active.height,
        "duration": round(max(0.0, duration), 4),
        "events": events,
    }
    if active.events_dropped:
        payload["events_dropped"] = active.events_dropped
    active.events_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = active.events_path.with_name(f".{active.events_path.name}.{os.getpid()}.part")
    try:
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        replace_file(tmp, active.events_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return active.events_path


def record_event(
    session: str,
    kind: str,
    *,
    x: float | None = None,
    y: float | None = None,
    viewport_width: float | None = None,
    viewport_height: float | None = None,
    tab_id: str | None = None,
    button: str | None = None,
) -> bool:
    """Append one pointer/click event to the session's active recording sidecar buffer."""
    if not session:
        return False
    with _ACTIVE_LOCK:
        active = _ACTIVE.get(session)
        if active is None:
            return False
        if len(active.events) >= MAX_EVENTS:
            active.events_dropped += 1
            return False
        elapsed = max(0.0, time.monotonic() - active.started_at)
        entry: dict[str, Any] = {"t": round(elapsed, 4), "kind": str(kind)}
        if x is not None and y is not None:
            entry["x"] = round(float(x), 2)
            entry["y"] = round(float(y), 2)
            if viewport_width and viewport_height and viewport_width > 0 and viewport_height > 0:
                vw = float(viewport_width)
                vh = float(viewport_height)
                entry["viewport"] = {"width": round(vw, 2), "height": round(vh, 2)}
                entry["nx"] = round(max(0.0, min(1.0, float(x) / vw)), 5)
                entry["ny"] = round(max(0.0, min(1.0, float(y) / vh)), 5)
        if tab_id:
            entry["tab_id"] = str(tab_id)
        if button:
            entry["button"] = str(button)
        active.events.append(entry)
        return True


def active_session_ids() -> tuple[str, ...]:
    with _ACTIVE_LOCK:
        return tuple(_ACTIVE.keys())


def _request(command: dict, session: str, timeout: float) -> dict:
    from openprogram.host.resources import desktop_link

    return desktop_link.request({**command, "session_id": session}, timeout)


def _failure(reply: dict) -> dict:
    """A window's refusal as it stands; no answer at all means no App window is connected."""
    if reply.get("reason_code") and reply.get("error"):
        result = {"ok": False, "reason_code": reply["reason_code"], "error": reply["error"]}
        if reply.get("panes"):
            result["error"] += ". Panes: " + _pane_list(reply["panes"])
        return result
    return {"ok": False, "reason_code": "desktop_app_unavailable", "error": _NO_APP}


def _pane_list(panes: list[dict]) -> str:
    return "; ".join(
        f"{pane.get('id')} ({pane.get('kind')}{', ' + pane['title'] if pane.get('title') else ''}, "
        f"{pane.get('width')}×{pane.get('height')})" for pane in panes) or "none"


def _stop_recording(
    session: str,
    *,
    discard: bool = False,
    reason: str = "stopped",
    output_path_arg: str | None = None,
    include_frames: bool = False,
) -> dict[str, Any]:
    target_path: Path | None = None
    if not discard and output_path_arg:
        target_path, path_error = _resolve_workspace_path(output_path_arg)
        if path_error:
            return {"ok": False, "reason_code": "invalid_argument", "error": path_error}

    command: dict[str, Any] = {"op": "record_stop", "discard": discard}
    if reason and reason != "stopped":
        command["reason"] = reason
    reply = _request(command, session, 20.0)
    with _ACTIVE_LOCK:
        active = _ACTIVE.pop(session, None)

    if not reply.get("ok"):
        if active is not None:
            # Keep the recorded events beside the raw path if the recording had already ended unexpectedly.
            try:
                _write_sidecar(active, duration=time.monotonic() - active.started_at, reason=reason)
            except OSError:
                pass
        return _failure(reply)

    recording = reply.get("recording") or {}
    if recording.get("discarded"):
        if active is not None:
            active.events_path.unlink(missing_ok=True)
        return {"ok": True, "discarded": True, "done": "The recording was discarded; nothing was saved."}

    raw_path_str = str(recording.get("path") or "")
    if not raw_path_str or not Path(raw_path_str).is_file():
        return {"ok": False, "reason_code": "recording_missing",
                "error": f"the App reported the recording at {raw_path_str or '(no path)'}, but no such file is on this computer"}

    raw_path = Path(raw_path_str)
    seconds = recording.get("seconds")
    ended = str(recording.get("ended") or reason or "stopped")

    events_path_str = ""
    if active is not None:
        try:
            duration = float(seconds) if isinstance(seconds, (int, float)) else (time.monotonic() - active.started_at)
            events_path_str = str(_write_sidecar(active, duration=duration, reason=ended))
        except OSError:
            events_path_str = ""
    else:
        candidate_sidecar = _video_export().sidecar_path(raw_path)
        if candidate_sidecar.is_file():
            events_path_str = str(candidate_sidecar)

    final_path = raw_path
    copied_from = ""
    chosen_target = target_path or (active.target_path if active is not None else None)
    if chosen_target is not None and chosen_target.resolve() != raw_path.resolve():
        try:
            _atomic_copy(raw_path, chosen_target)
            final_path = chosen_target
            copied_from = str(raw_path)
        except OSError as exc:
            return {"ok": False, "reason_code": "copy_failed",
                    "error": f"recording saved to {raw_path}, but copying to {chosen_target} failed: {exc}"}

    result: dict[str, Any] = {
        "ok": True,
        "path": str(final_path),
        "seconds": seconds,
        "width": recording.get("width"),
        "height": recording.get("height"),
        "fps": recording.get("fps"),
        "bytes": final_path.stat().st_size if final_path.is_file() else recording.get("bytes"),
        "ended": ended,
    }
    if copied_from:
        result["raw_path"] = copied_from
    if events_path_str:
        result["events_path"] = events_path_str

    why = "" if ended == "stopped" else f" It ended before this call: {ended}."
    done_parts = [
        f"Recorded {seconds} seconds of {recording.get('pane')}, "
        f"{recording.get('width')}×{recording.get('height')} at up to {recording.get('fps')} fps, "
        f"saved to {final_path}.{why}"
    ]
    if events_path_str:
        done_parts.append(f"Events sidecar: {events_path_str}.")

    if include_frames:
        _, frame_path_error = _frame_snapshot_dir(final_path)
        if frame_path_error:
            result["frames_warning"] = f"frame previews blocked by write policy: {frame_path_error}"
            done_parts.append(f"Frame previews unavailable: {frame_path_error}.")
        else:
            snaps = _video_export().extract_frame_snapshots(final_path)
            if snaps.get("ok"):
                images: list[bytes] = []
                if snaps.get("first_frame_path"):
                    result["first_frame_path"] = snaps["first_frame_path"]
                    if snaps.get("first_frame_bytes"):
                        images.append(snaps["first_frame_bytes"])
                if snaps.get("last_frame_path"):
                    result["last_frame_path"] = snaps["last_frame_path"]
                    if snaps.get("last_frame_bytes"):
                        images.append(snaps["last_frame_bytes"])
                if images:
                    result["_images"] = images
                done_parts.append("Attached first and last frame previews.")
            elif snaps.get("error"):
                result["frames_warning"] = str(snaps["error"])
                done_parts.append(f"Frame previews unavailable: {snaps['error']}.")

    result["done"] = " ".join(done_parts)
    return result


def stop_if_active(session: str, execution: str = "", *, reason: str = "run_ended", only_if_execution: bool = False) -> dict[str, Any] | None:
    """Stop the session's active recording automatically if one is running."""
    with _ACTIVE_LOCK:
        active = _ACTIVE.get(session)
        if active is None:
            return None
        if only_if_execution and execution and active.execution != execution:
            return None
    return _stop_recording(session, discard=False, reason=reason)


def _bool_arg(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return bool(value)


def _export_action(args: dict[str, Any], session: str) -> dict[str, Any]:
    raw_source = str(args.get("source") or "").strip()
    if not raw_source:
        return {"ok": False, "reason_code": "invalid_argument", "error": "source MP4 path is required"}
    source, source_error = _resolve_read_path(raw_source)
    if source_error or source is None:
        return {"ok": False, "reason_code": "invalid_argument", "error": source_error or "source MP4 path is invalid"}

    events_path: Path | None = None
    if args.get("events_path"):
        events_path, events_error = _resolve_read_path(str(args["events_path"]))
        if events_error:
            return {"ok": False, "reason_code": "invalid_argument", "error": events_error}
    else:
        default_sidecar = _video_export().sidecar_path(source)
        if default_sidecar.is_file():
            events_path, events_error = _resolve_read_path(str(default_sidecar))
            if events_error:
                return {"ok": False, "reason_code": "invalid_argument", "error": events_error}

    if args.get("path"):
        dest_path, path_error = _resolve_workspace_path(str(args["path"]))
        if path_error or dest_path is None:
            return {"ok": False, "reason_code": "invalid_argument", "error": path_error or "output path is invalid"}
    else:
        dest_path = Path(f"{source.with_suffix('')}-exported.mp4")
        if not _is_under(dest_path, folder()):
            from openprogram.host.sandbox import validate_write_path

            violation = validate_write_path(str(dest_path))
            if violation:
                return {"ok": False, "reason_code": "invalid_argument", "error": str(violation)}

    if dest_path.resolve() == source.resolve():
        return {"ok": False, "reason_code": "invalid_argument",
                "error": "output path must be different from source so the raw recording is not overwritten"}

    try:
        padding = int(args["padding"]) if args.get("padding") is not None else 48
        corner_radius = int(args["corner_radius"]) if args.get("corner_radius") is not None else 16
        zoom_scale = float(args["zoom_scale"]) if args.get("zoom_scale") is not None else 1.5
    except (TypeError, ValueError) as exc:
        return {"ok": False, "reason_code": "invalid_argument",
                "error": f"padding, corner_radius, and zoom_scale must be numbers: {exc}"}
    if not math.isfinite(zoom_scale) or zoom_scale < 1.0:
        return {"ok": False, "reason_code": "invalid_argument",
                "error": "zoom_scale must be a finite number >= 1.0"}

    pointer = _bool_arg(args.get("pointer"), True)
    zoom = _bool_arg(args.get("zoom"), True)
    background = str(args.get("background") or "#181c24")
    include_frames = _bool_arg(args.get("include_frames", args.get("frames")), False)

    exported = _video_export().export_video(
        source,
        output_path=dest_path,
        events_path=events_path,
        pointer=pointer,
        zoom=zoom,
        zoom_scale=zoom_scale,
        padding=padding,
        corner_radius=corner_radius,
        background=background,
    )
    if not exported.get("ok"):
        return exported

    out_path = Path(exported["path"])
    done = (
        f"Exported {out_path} ({exported['width']}×{exported['height']}, "
        f"{exported['frames']} frames at {exported['fps']} fps, "
        f"pointer={'on' if exported['effects']['pointer'] else 'off'}, "
        f"zoom={'on' if exported['effects']['zoom'] else 'off'}). "
        f"Raw recording preserved at {source}."
    )
    if include_frames:
        _, frame_path_error = _frame_snapshot_dir(out_path)
        if frame_path_error:
            exported["frames_warning"] = f"frame previews blocked by write policy: {frame_path_error}"
            done += f" Frame previews unavailable: {frame_path_error}."
        else:
            snaps = _video_export().extract_frame_snapshots(out_path)
            if snaps.get("ok"):
                images: list[bytes] = []
                if snaps.get("first_frame_path"):
                    exported["first_frame_path"] = snaps["first_frame_path"]
                    if snaps.get("first_frame_bytes"):
                        images.append(snaps["first_frame_bytes"])
                if snaps.get("last_frame_path"):
                    exported["last_frame_path"] = snaps["last_frame_path"]
                    if snaps.get("last_frame_bytes"):
                        images.append(snaps["last_frame_bytes"])
                if images:
                    exported["_images"] = images
                done += " Attached first and last frame previews."
    exported["done"] = done
    return exported


def run(action: str, args: dict[str, Any], session: str) -> dict[str, Any]:
    """One recording action; a failure is a result with ``ok: False``."""
    if action == "list_panes":
        reply = _request({"op": "record_panes"}, session, 5.0)
        if not reply.get("ok"):
            return _failure(reply)
        panes = reply.get("panes") or []
        lines = [f"- {pane.get('id')}: {pane.get('kind')}"
                 f"{' · ' + pane['title'] if pane.get('title') else ''} · {pane.get('width')}×{pane.get('height')}"
                 for pane in panes]
        return {"ok": True, "panes": panes,
                "done": "Panes on screen (pass an id as pane; \"conversation\" is this conversation's own pane, "
                        "\"window\" the whole window):\n" + ("\n".join(lines) or "(none)")}

    if action == "start_video_recording":
        try:
            limit = read_duration_limit(args.get("max_duration"), default=DEFAULT_SECONDS, maximum=MAX_SECONDS)
        except ValueError as exc:
            return {"ok": False, "reason_code": "invalid_argument", "error": str(exc)}
        pane = str(args.get("pane") or "").strip()
        if not pane:
            return {"ok": False, "reason_code": "invalid_argument",
                    "error": "pane is required: \"conversation\", \"window\", or an id from list_panes"}
        target_path, path_error = _resolve_workspace_path(str(args.get("path") or ""))
        if path_error:
            return {"ok": False, "reason_code": "invalid_argument", "error": path_error}
        with _ACTIVE_LOCK:
            has_prior = session in _ACTIVE
        if has_prior:
            _stop_recording(session, discard=False, reason="replaced")
        raw_path = new_path(pane)
        reply = _request({"op": "record_start", "pane": pane, "max_duration": limit, "path": str(raw_path)},
                         session, 15.0)
        if not reply.get("ok"):
            return _failure(reply)
        recording = reply.get("recording") or {}
        events_path = _video_export().sidecar_path(raw_path)
        active = _ActiveRecording(
            session=session,
            execution=_current_execution_id(),
            pane=str(recording.get("pane") or pane),
            raw_path=raw_path,
            events_path=events_path,
            target_path=target_path,
            width=recording.get("width") if isinstance(recording.get("width"), int) else None,
            height=recording.get("height") if isinstance(recording.get("height"), int) else None,
            started_at=time.monotonic(),
            events=[{"t": 0.0, "kind": "start", "pane": str(recording.get("pane") or pane)}],
        )
        with _ACTIVE_LOCK:
            _ACTIVE[session] = active
        result: dict[str, Any] = {
            "ok": True,
            "pane": pane,
            "width": recording.get("width"),
            "height": recording.get("height"),
            "max_duration": limit,
            "events_path": str(events_path),
            "done": f"Recording {pane}, {recording.get('width')}×{recording.get('height')}, for up to "
                    f"{limit:g} seconds. Act as usual, then call stop_video_recording.",
        }
        if target_path is not None:
            result["path"] = str(target_path)
            result["done"] += f" On stop it will be copied to {target_path}."
        return result

    if action == "export_video_recording":
        return _export_action(args, session)

    discard = bool(args.get("discard"))
    include_frames = _bool_arg(args.get("include_frames", args.get("frames")), False)
    return _stop_recording(
        session,
        discard=discard,
        reason="stopped",
        output_path_arg=str(args.get("path") or "").strip() or None,
        include_frames=include_frames,
    )
