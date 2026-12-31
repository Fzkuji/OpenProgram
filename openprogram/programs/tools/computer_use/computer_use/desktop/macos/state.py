"""A window's state: its screenshot, its tree, OCR text for sparse windows, and when it has settled."""
from __future__ import annotations

from contextlib import contextmanager
import time
from typing import Any

from openprogram.models.providers.shared.image_scaling import screenshot_scale

from ... import trace
from ..cross_platform import audio
from ..cross_platform import ocr
from ..cross_platform.base import (INCLUDE, OCR_SPARSE_NODES, AudioClip, BadArgument, ComputerUseError, NotAnswering,
    NotDispatched, Observation, ReadOutOfTime, Report, TREE_NOT_READ, claim_line, claimed,
    check_cancelled as _check_cancelled, read_limit, save_recording as _save_recording,
    window_node_count as _window_node_count)
from ..cross_platform.tree import _BIDI_MARKS, diff, leave_out, number, role_name, snapshot
from .frameworks import (BUSY_MAX, FILE_PANEL_NOTE, FILE_PANEL_OPEN_NOTE, MAX_NODES, QUICK_NODES,
    READ_MAX, SETTLE_MAX, SETTLE_MIN, WindowState, _BUSY_ROLES, _CLAIMED_ROLES, _log, _unlocked)
from .geometry import live_frame
from .accessibility import _await
from . import blank_capture
from . import frameworks
from openprogram.programs._authoring.helpers import read_duration_limit


def _report_control(info: dict[str, Any], payload: dict[str, Any]) -> None:
    from openprogram.host.resources.native_window import note_control
    note_control(payload, owner=info.get("owner"))


class WindowReading:
    """Reading a window: capture, tree, text off the screenshot, zoom, find, settle and sound."""

    @contextmanager
    def _reading(self, app):
        """One read of ``app``, READ_MAX seconds in all; NotAnswering when it ends with nothing to show."""
        started = time.monotonic()
        try:
            with read_limit(READ_MAX):
                yield
        except ReadOutOfTime:
            raise NotAnswering(str(app.localizedName() or f"pid {int(app.processIdentifier())}"),
                               time.monotonic() - started) from None
        finally:
            trace.add_read_ms((time.monotonic() - started) * 1000.0)

    def _backing_scale(self, frame: tuple[float, float, float, float] | None = None) -> float:
        appkit, _, _, _ = frameworks._frameworks()
        screens = list(appkit.NSScreen.screens() or [])
        fallback = max([1.0] + [float(s.backingScaleFactor()) for s in screens])
        if frame is None or not screens:
            return fallback
        try:
            primary = next(
                (s for s in screens if float(s.frame().origin.x) == 0.0 and float(s.frame().origin.y) == 0.0),
                screens[0],
            )
            primary_height = float(primary.frame().size.height)
            cx = float(frame[0]) + float(frame[2]) / 2.0
            # Convert CG top-left Y (+Y down) to AppKit bottom-left Y (+Y up).
            cy = primary_height - (float(frame[1]) + float(frame[3]) / 2.0)
            for screen in screens:
                sf = screen.frame()
                sx, sy = float(sf.origin.x), float(sf.origin.y)
                sw, sh = float(sf.size.width), float(sf.size.height)
                if sx <= cx < sx + sw and sy <= cy < sy + sh:
                    return max(1.0, float(screen.backingScaleFactor()))
        except Exception:
            _log.debug("resolving window screen backing scale failed", exc_info=True)
        return fallback

    def _capture(self, pid: int, frame, window_id: int = 0, *, region=None) -> tuple[bytes | None, float]:
        """PNG of the window (or of ``region``, window-relative points) and its pixels per point.

        A supplied window ID must match exactly. Without one, only a
        single window of that process at the given frame qualifies.
        """
        appkit, _, _, sc = frameworks._frameworks()
        x, y, width, height = frame
        content = _await(lambda cb: sc.SCShareableContent
                         .getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(True, False, cb))
        match = None
        for window in content.windows():
            owner = window.owningApplication()
            if owner is None or int(owner.processID()) != pid:
                continue
            if window_id:
                if int(window.windowID()) == window_id:
                    match = window
                    break
                continue
            f = window.frame()
            if (window.windowLayer() == 0 and max(
                    abs(f.origin.x - x), abs(f.origin.y - y), abs(f.size.width - width), abs(f.size.height - height)) < 3):
                if match is not None:
                    return None, 1.0
                match = window
        if match is None:
            return None, 1.0
        rx, ry, rw, rh = region if region else (0.0, 0.0, width, height)
        backing = self._backing_scale(frame)
        scale = backing * screenshot_scale(rw * backing, rh * backing)
        config = sc.SCStreamConfiguration.alloc().init()
        if region:
            config.setSourceRect_(((rx, ry), (rw, rh)))
        config.setWidth_(max(1, int(round(rw * scale))))
        config.setHeight_(max(1, int(round(rh * scale))))
        config.setShowsCursor_(False)
        content_filter = sc.SCContentFilter.alloc().initWithDesktopIndependentWindow_(match)
        image = _await(lambda cb: sc.SCScreenshotManager
                       .captureImageWithFilter_configuration_completionHandler_(content_filter, config, cb))
        bitmap = appkit.NSBitmapImageRep.alloc().initWithCGImage_(image)
        data = bitmap.representationUsingType_properties_(appkit.NSBitmapImageFileTypePNG, {})
        return bytes(data), float(config.width()) / rw if rw else scale

    def _recover_blank_capture(
        self,
        image: bytes | None,
        scale: float,
        *,
        pid: int,
        frame: tuple[float, float, float, float],
        window_id: int,
        target: Any = None,
        launcher_pids: tuple[int, ...] = (),
        allow_unocclude: bool = True,
    ) -> tuple[bytes | None, float, str]:
        """If an occluded full-window capture is solid blank, raise/activate briefly so it repaints.

        Non-blank frames, non-occluded windows, missing window IDs, and calls
        within the per-window cooldown return immediately without touching focus.
        """
        if not allow_unocclude or not image or not window_id or not frame or frame[2] < 1 or frame[3] < 1:
            return image, scale, ""
        if not blank_capture.is_blank_frame(image):
            return image, scale, ""
        if not blank_capture.window_is_occluded(window_id, frame):
            return image, scale, ""
        cooldowns: dict[int, float] = self.__dict__.setdefault("_blank_unocclude_at", {})
        now = time.monotonic()
        if now - cooldowns.get(int(window_id), 0.0) < blank_capture.UNOCCLUDE_COOLDOWN_S:
            return image, scale, ""
        cooldowns[int(window_id)] = now
        try:
            # It changes the front window for a moment, so no other agent's input goes out meanwhile.
            with self._lock:
                recovered, new_scale, _activated = blank_capture.unocclude_blank_window(
                    capture=lambda: self._capture(pid, frame, window_id),
                    window_id=window_id,
                    pid=pid,
                    bounds=frame,
                    win=target,
                    comp=self,
                    launcher_pids=launcher_pids,
                    check=_check_cancelled,
                    restore_front=True,
                )
            return recovered, new_scale, "Screenshot note: window was un-occluded briefly so it could repaint."
        except blank_capture.BlankCaptureError as exc:
            return image, scale, f"Screenshot note: {exc}"
        except ComputerUseError:
            raise
        except Exception:
            _log.debug("blank-occluded recovery failed for window %s", window_id, exc_info=True)
            return image, scale, ""

    def capture_window(self, pid: int, frame, *, region=None, window_id: int = 0) -> tuple[bytes | None, float]:
        """PNG of the window of ``pid`` at ``frame`` (x, y, width, height in points, origin top left), or of
        ``region`` of it, and its pixels per point; None when no such window is on the window server. For a
        browser target that captures its own window (Safari), and for Live Control, which knows its ``window_id``."""
        return self._capture(int(pid), tuple(frame), window_id, region=region)

    def busy_screenshot(self, session: str, query: str, busy) -> Observation | None:
        """A screenshot of the front normal window of an app that does not answer, or None.

        A read of a busy app gives up after UNANSWERED_MAX (``busy``). With the
        Screen Recording grant the window server still shows its windows, so
        the read returns a picture of the frontmost one, found with
        ``CGWindowListCopyWindowInfo``. It is kept out of ``self._states``: the
        model cannot click its pixels, and the next read is a full one.
        """
        _, _, cg, _ = frameworks._frameworks()
        preflight = getattr(cg, "CGPreflightScreenCaptureAccess", None)
        if preflight is None or not preflight():
            return None
        try:
            app = self.resolve_app(query, launch=False)
            app_pid = int(app.processIdentifier())
            assoc = getattr(self, "associated_pids", None)
            allowed_pids = set(assoc(app)) if callable(assoc) else {app_pid}
            rows = cg.CGWindowListCopyWindowInfo(
                cg.kCGWindowListOptionOnScreenOnly | cg.kCGWindowListExcludeDesktopElements, cg.kCGNullWindowID) or []
            front = None
            fallback = None
            for row in rows:  # front to back
                owner_pid = int(row.get("kCGWindowOwnerPID", -1))
                bounds = row.get("kCGWindowBounds") or {}
                bw, bh = float(bounds.get("Width", 0)), float(bounds.get("Height", 0))
                if (owner_pid in allowed_pids and row.get("kCGWindowLayer") == 0
                        and float(row.get("kCGWindowAlpha", 1) or 0) > 0 and bw > 1 and bh > 1):
                    if bw >= 80 and bh >= 60:
                        front = row
                        break
                    if fallback is None:
                        fallback = row
            front = front or fallback
            if front is None:
                return None
            pid = int(front.get("kCGWindowOwnerPID", app_pid))
            bounds = front.get("kCGWindowBounds") or {}
            frame = (float(bounds.get("X", 0)), float(bounds.get("Y", 0)), float(bounds.get("Width", 0)),
                     float(bounds.get("Height", 0)))
            wid = int(front.get("kCGWindowNumber", 0))
            image, scale = self._capture(pid, frame, wid)
            if image is not None and wid:
                image, scale, _note = self._recover_blank_capture(
                    image,
                    scale,
                    pid=pid,
                    frame=frame,
                    window_id=wid,
                    launcher_pids=(app_pid,) if app_pid != pid else (),
                )
        except ComputerUseError:
            _log.debug("busy screenshot capture failed; keeping NotAnswering error", exc_info=True)
            return None
        if image is None:
            return None
        name = str(app.localizedName() or query)
        title = str(front.get("kCGWindowName") or "")
        seconds = float(getattr(busy, "seconds", 0.0) or 0.0)
        lines = [f"App: {name} ({app.bundleIdentifier() or 'no bundle id'}, pid {pid})",
                 f'Window: "{title}" window_id {wid}' if title else f"Window: window_id {wid}",
                 "",
                 f"{name} is busy: it has not answered for {seconds:.0f} s (still carrying out its last step, or "
                 "not responding), so there is no element list. This screenshot only shows the window; its "
                 "pixels are not a frame to click in. Use action wait, then read it again with get_state."]
        return Observation(text="\n".join(lines), image=image, app=name, window_id=wid, pid=pid, window_title=title)

    def get_state(self, session: str, query: str, *, window=None, window_id=None, full=False,
                  as_diff=True, include: str = "all", claim=None, launch: bool = True) -> Observation:
        """Read one window: its tree, its screenshot, or both (``include``).

        Indices stay stable for the same window (see :func:`tree.number`);
        a tree read without ``full`` returns only what changed since the
        model last saw it. A screenshot-only read updates the coordinate
        frame and leaves the tree and its indices as they were. ``claim``
        (see :func:`base.claimed`) names a target that operates the window's
        content itself; that content is then left out of the tree.

        A read takes READ_MAX seconds at most and leaves the backend lock to
        the input of other agents and Live Control. The application's own lock
        (``AppProvider.lock``) keeps two reads of one application apart.
        """
        include = str(include or "all").lower()
        if include not in INCLUDE:
            raise BadArgument("include must be all, tree or screenshot")
        _unlocked()
        _, ax, _, _ = frameworks._frameworks()
        app = self.resolve_app(query, launch=launch)
        self._await_answer(app)
        with self._reading(app):
            app_pid = int(app.processIdentifier())
            root = ax.AXUIElementCreateApplication(app_pid)
            key = (session, app_pid)
            previous = self._states.get(key)
            if "_pick_window" in self.__dict__:
                candidates = None
                target = self._pick_window(root, window, window_id=window_id,
                                           prefer_id=previous.window_id if previous else 0)
                pid = app_pid
            else:
                candidates = self._candidate_windows(app, root)
                target, pid = self._pick_window_with_owner(root, window, app=app, window_id=window_id,
                                                           prefer_id=previous.window_id if previous else 0,
                                                           candidates=candidates)
            target_root = root if pid == app_pid else ax.AXUIElementCreateApplication(pid)
            followed = ""
            if previous is not None and window in (None, "") and window_id in (None, "", 0) and include != "screenshot":
                fresh = self._new_front_window(target_root, previous)
                if fresh is not None and fresh != target:
                    followed, target = previous.window_title, fresh
            frame = self._frame(target) if target is not None else None
            title = str(self._attr(target, "AXTitle") or "") if target is not None else ""
            minimized = bool(self._attr(target, "AXMinimized")) if target is not None else False
            if window_id not in (None, "", 0):
                # The selected AX window can disappear while its attributes are read.
                # Bounds alone cannot identify a window the caller chose by ID.
                wid = self._ax_window_id(target) if target is not None else 0
                if not wid or wid != int(window_id):
                    raise NotDispatched(f"Cannot verify window_id {window_id} after selection; call list_windows again.")
            else:
                wid = self._window_id(target, pid, frame) if target is not None else 0
            same_window = bool(previous) and (previous.window_id == wid if wid else previous.window_title == title)
            self._control(session, pid, str(app.localizedName() or ""), target, wid)
            promoted_tree = False
            if include == "screenshot" and not same_window:
                include = "all"
                promoted_tree = True
            image, scale = (None, 1.0)
            blank_note = ""
            if include != "tree" and frame is not None and frame[2] > 1 and frame[3] > 1 and not minimized:
                image, scale = self._capture(pid, frame, wid)
                if image is not None and wid:
                    image, scale, blank_note = self._recover_blank_capture(
                        image,
                        scale,
                        pid=pid,
                        frame=frame,
                        window_id=wid,
                        target=target,
                        launcher_pids=(app_pid,) if app_pid != pid else (),
                    )
            name = str(app.localizedName() or query)
            lines = [f"App: {name} ({app.bundleIdentifier() or 'no bundle id'}, pid {pid})"
                     + ("" if app.isActive() else ", in the background")]
            if target is None:
                lines.append("Window: none open. The tree lists the menu bar only.")
            else:
                notes = [n for n, on in (("minimized", minimized), ("app hidden", bool(app.isHidden()))) if on]
                note = f" ({', '.join(notes)})" if notes else ""
                where = f"window_id {wid}, " if wid else ""
                lines.append(f'Window: "{title}"{note}, {where}{int(frame[2])}x{int(frame[3])} points'
                             if frame else f'Window: "{title}"{note}')
                if image is not None:
                    w, h = int(round(frame[2] * scale)), int(round(frame[3] * scale))
                    lines.append(f"Screenshot: {w}x{h} pixels; x,y coordinates in actions are pixels of this screenshot.")
                    if blank_note:
                        lines.append(blank_note)
                elif include != "tree":
                    lines.append("Screenshot: unavailable (the window is minimized or its app is hidden; "
                                 "show_window brings it back). Use element indices.")
                if followed:
                    lines.append(f'It opened over "{followed}" after the last step, so this state and the next '
                                 "actions are of it; get_state(window=...) reads another window.")
            owner = claimed(claim, {"app": name, "bundle": str(app.bundleIdentifier() or ""), "pid": pid,
                                    "title": title, "window_id": wid,
                                    "url": str(self._attr(target, "AXDocument") or "") if target is not None else ""}
                            ) if target is not None else None
            if owner is not None:
                lines.append(claim_line(owner))
            windows = (
                self._windows(root)
                if candidates is None
                else [w for w, _ in candidates]
            )
            others = [w for w in windows if w != target]
            file_panel = self._file_panel(target, pid)
            if file_panel:
                lines.append(FILE_PANEL_NOTE)
            elif target is not None and (any(self._file_panel(w, pid) for w in others)
                                         or self.__dict__.get("_live_panels", {}).get(pid)):
                lines.append(FILE_PANEL_OPEN_NOTE)
            if others:
                lines.append("Other windows: " + "; ".join(
                    f'"{t}"' if (t := str(self._attr(w, "AXTitle") or "")) else "(untitled)" for w in others[:8])
                    + ". list_windows shows their ids; pass window=<title> or window_id to read one.")
            if include == "screenshot":
                previous.origin = (frame[0], frame[1]) if frame else previous.origin
                previous.size = (frame[2], frame[3]) if frame else previous.size
                previous.live_size = None
                previous.scale, previous.has_screenshot = scale, image is not None
                previous.text_boxes = self._read_text(image, frame, scale) if previous.sparse else []
                previous.shapes = self._read_shapes(image, frame, scale, previous.text_boxes) if previous.sparse else []
                lines.append("")
                lines.append(TREE_NOT_READ)
                lines.extend(self._text_section(previous.text_boxes, previous.shapes))
                return Observation(text="\n".join(lines), image=image, app=name, sparse=previous.sparse,
                                   window_id=wid, pid=pid, window_title=title)
            window_keys = frozenset(self._window_key(w) for w in windows)
            # Last, with the time that is left: nothing is asked of the app after it.
            nodes, elements, complete = self._read_tree(target_root, target)
            if not nodes and not complete:
                raise ReadOutOfTime
            # Cut before the element limit, the tree lacks parts the window shows: the text of the screenshot
            # stands in for them, and no change is reported, as what was not read would count as gone.
            short = not complete and len(nodes) < MAX_NODES
            left_out = _CLAIMED_ROLES if owner is not None else frozenset()
            if left_out:
                nodes, elements, _ = leave_out(nodes, elements, left_out)
            prior = previous.snapshot if same_window else None
            fresh = number(nodes, prior)
            body, is_diff = diff(prior if (as_diff and not full and not short) else None, nodes)
            state = WindowState(
                pid=pid, window_title=title, window_id=wid,
                elements={node.index: element for node, element in zip(nodes, elements)},
                nodes=nodes, by_index={node.index: node for node in nodes}, snapshot=snapshot(nodes, fresh),
                origin=(frame[0], frame[1]) if frame else (0.0, 0.0),
                size=(frame[2], frame[3]) if frame else (0.0, 0.0), scale=scale, has_screenshot=image is not None,
                window_keys=window_keys, left_out=left_out)
            if include == "tree" and same_window and previous.has_screenshot:
                state.scale, state.has_screenshot = previous.scale, True
            # A file dialog's file list is not in the tree, so its names come from the screenshot.
            state.sparse = target is not None and (
                file_panel or short or _window_node_count(nodes) < OCR_SPARSE_NODES)
            if state.sparse:
                state.text_boxes = self._read_text(image, frame, scale)
                state.shapes = self._read_shapes(image, frame, scale, state.text_boxes)
            self._states[key] = state
            if not complete:
                lines.append(f"The tree was cut after {len(nodes)} elements: a read lists at most {MAX_NODES} and "
                             f"takes at most {READ_MAX:g} s. A screenshot shows the rest of the window.")
            if promoted_tree:
                lines.append("Read the element tree as well (include=all): this window had no previous state.")
            lines.append("")
            lines.append("Accessibility tree changes since the last state:" if is_diff else "Accessibility tree:")
            lines.append(body or "(empty)")
            lines.extend(self._text_section(state.text_boxes, state.shapes))
            return Observation(text="\n".join(lines), image=image, app=name, sparse=state.sparse,
                               window_id=wid, pid=pid, window_title=title)

    def _read_text(self, image: bytes | None, frame, scale: float) -> list[ocr.TextBox]:
        if image is None or frame is None:
            return []
        try:
            return ocr.recognize(image, frame[2] * scale, frame[3] * scale)
        except Exception:  # OCR only adds to a read; a failure must not fail it
            return []

    def _read_shapes(self, image: bytes | None, frame, scale: float, text: list[ocr.TextBox]) -> list[ocr.Shape]:
        if image is None or frame is None:
            return []
        try:
            return ocr.detect_shapes(image, frame[2] * scale, frame[3] * scale, text, scale)
        except Exception:  # like OCR, shapes only add to a read
            return []

    @staticmethod
    def _text_section(boxes: list[ocr.TextBox], shapes: list[ocr.Shape] = ()) -> list[str]:
        out = []
        if boxes:
            out += ["", "Text on the screenshot (OCR; the tree lists little of this window, so act on it "
                        "with x,y at a line's centre):", ocr.render(boxes)]
        if shapes:
            out += ["", "Icons and controls without text on the screenshot (outlines; check the screenshot "
                        "for what each is, then act with x,y at its centre):", ocr.render_shapes(list(shapes))]
        return out

    def _state_for(self, session: str, query: str, app=None) -> tuple[Any, WindowState]:
        app = app if app is not None else self.resolve_app(query, launch=False)
        state = self._states.get((session, int(app.processIdentifier())))
        if state is None:
            raise NotDispatched(f"Call get_state for {query!r} first; actions use its element indices and screenshot.")
        return app, state

    def _follow_window(self, state: WindowState) -> None:
        """Move ``state.origin`` to where the window is now, and note its size now, if the window server knows it."""
        if not state.window_id:
            return
        try:
            _, _, cg, _ = frameworks._frameworks()
            rows = cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionIncludingWindow, state.window_id) or []
        except Exception:
            return
        frame = live_frame(rows, state.window_id)
        if frame is not None:
            state.origin, state.live_size = frame[:2], frame[2:]

    def _control(self, session: str, pid: int, app_name: str, window, window_id: int) -> None:
        """Mark ``window_id`` as the window this session controls (see window_watch)."""
        if not window_id:
            return
        info: dict[str, Any] = {"pid": pid, "app_name": app_name}
        try:
            from openprogram.host.resources.native_window import control_owner
            info["owner"] = control_owner()
            if window is None:
                _, ax, _, _ = frameworks._frameworks()
                window = next((w for w in self._windows(ax.AXUIElementCreateApplication(pid))
                               if self._ax_window_id(w) == window_id), None)
            if window is not None:
                info["buttons"] = self._title_buttons(window)
        except Exception:
            # The overlay is a courtesy; a step never fails because of it.
            _log.debug("window overlay info unavailable pid=%s", pid, exc_info=True)
        self._watch.touch(session, window_id, info)

    def zoom(self, session: str, query: str, x, y, width, height) -> Observation:
        """A region of the last screenshot at the display's full pixel density."""
        _unlocked()
        app, state = self._state_for(session, query)
        if not state.has_screenshot:
            raise ComputerUseError("This window has no screenshot to zoom into; call get_state first.")
        try:
            px, py, pw, ph = (float(v) for v in (x, y, width, height))
        except (TypeError, ValueError) as exc:
            raise BadArgument("zoom needs x, y, width and height in screenshot pixels") from exc
        full_w, full_h = state.size[0] * state.scale, state.size[1] * state.scale
        px, py = max(0.0, px), max(0.0, py)
        pw, ph = min(pw, full_w - px), min(ph, full_h - py)
        if pw < 4 or ph < 4:
            raise BadArgument(f"the region must lie inside the {int(full_w)}x{int(full_h)} screenshot")
        region = (px / state.scale, py / state.scale, pw / state.scale, ph / state.scale)
        image, scale = self._capture(state.pid, (*state.origin, *state.size), state.window_id, region=region)
        if image is None:
            raise ComputerUseError("The window could not be captured; call get_state again.")
        text = (f"Zoomed region ({int(px)}, {int(py)}) {int(pw)}x{int(ph)} of the last screenshot, at "
                f"{scale:g}x pixels per point. Coordinates for actions still refer to the last screenshot, "
                "not to this image.")
        return Observation.from_window(text, image, str(app.localizedName() or query), state)

    def find(self, session: str, query: str, text: str = "", role: str = "") -> str:
        """Elements of the last full tree whose label, value or placeholder contains ``text``."""
        needle = " ".join(str(text or "").split()).lower()
        wanted_role = str(role or "").strip().lower()
        if not needle and not wanted_role:
            raise BadArgument("find needs text, role, or both")
        app, state = self._state_for(session, query)
        name = str(app.localizedName() or query) if app is not None else ""
        hits = []
        for node in state.nodes:
            if wanted_role and wanted_role not in (node.role.lower(), role_name(node.role).lower(),
                                                   role_name(node.role, node.subrole).lower()):
                continue
            haystack = " ".join(_BIDI_MARKS.sub("", f"{node.label} {node.value} {node.placeholder}").split()).lower()
            if needle and needle not in haystack:
                continue
            hits.append(f"{node.index} {node.body()}")
        if not hits and needle and not wanted_role and state.has_screenshot:
            if not state.text_boxes:
                image, scale = self._capture(state.pid, (*state.origin, *state.size), state.window_id)
                if image is not None and abs(scale - state.scale) < 1e-3:
                    state.text_boxes = self._read_text(image, (*state.origin, *state.size), scale)
            seen = ocr.matching(state.text_boxes, needle)
            if seen:
                found = (f"no element matches, but the screenshot shows {len(seen)} line(s) with that text "
                         "(OCR; act with x,y at the centre):\n" + ocr.render(seen[:60]))
                return Report.for_window(found, name, state)
        if not hits:
            return Report.for_window("no element of the last tree matches; call get_state for a fresh tree, or scroll",
                                     name, state)
        more = f"\n…and {len(hits) - 60} more; narrow the search." if len(hits) > 60 else ""
        return Report.for_window(f"{len(hits)} match(es):\n" + "\n".join(hits[:60]) + more, name, state)

    def start_audio(self, session: str, query: str, max_duration=None) -> Report:
        """Record what ``query`` plays until stop_audio or the limit."""
        try:
            limit = read_duration_limit(max_duration, default=audio.DEFAULT_SECONDS, maximum=audio.MAX_SECONDS)
        except ValueError as exc:
            raise ComputerUseError(str(exc)) from exc
        with self._lock:
            frameworks._frameworks()
            running = self._recordings.get(session)
            if running is not None and not running.stopped:
                raise ComputerUseError(f"Already recording {running.app}; call stop_audio_recording first.")
            app = self.resolve_app(query)
            name = str(app.localizedName() or query)
            try:
                recording = audio.start(int(app.processIdentifier()), name, limit)
            except RuntimeError as exc:
                raise ComputerUseError(f"Could not record {name}: {exc}") from exc
            self._recordings[session] = recording
            return Report(f"Recording the sound {name} plays, for up to {limit:g} seconds; the user still hears it "
                          "and nothing else is recorded. Act as usual, then call stop_audio_recording.")

    def stop_audio(self, session: str, query: str = "") -> AudioClip:
        """Stop this session's recording and save it as a WAV."""
        with self._lock:
            recording = self._recordings.get(session)
            if recording is None:
                raise ComputerUseError("Nothing is being recorded; call start_audio_recording first.")
            if query:
                app = self._running_match(query)
                if app is not None and int(app.processIdentifier()) != recording.pid:
                    raise ComputerUseError(f"The recording is of {recording.app}, not {query}.")
            del self._recordings[session]
        data, peak = audio.finish(recording)
        return AudioClip(app=recording.app, path=_save_recording(recording.app, data), data=data,
                         seconds=round(recording.seconds, 2), peak=peak)

    def settle(self, session: str, query: str) -> float:
        """Wait for the window to stop changing after an action; returns the seconds waited."""
        _, ax, _, _ = frameworks._frameworks()
        app = self.resolve_app(query, launch=False)
        began = time.monotonic()
        # A step the app is still carrying out leaves it silent; what it shows is read once it answers.
        self._await_answer(app)
        pid = int(app.processIdentifier())
        previous = self._states.get((session, pid))
        root = ax.AXUIElementCreateApplication(pid)
        with self._reading(app):
            window, target_pid = self._pick_window_with_owner(
                root, None, app=app, prefer_id=previous.window_id if previous else 0)
        target_root = root if target_pid == pid else ax.AXUIElementCreateApplication(target_pid)
        start = time.monotonic()
        time.sleep(SETTLE_MIN)
        last, busy = None, False
        while True:
            try:
                with read_limit(start + (BUSY_MAX if busy else SETTLE_MAX) - time.monotonic()):
                    current, busy = self._quick_signature(target_root, window)
            except ReadOutOfTime:
                break
            if (current == last and not busy) or time.monotonic() - start >= (BUSY_MAX if busy else SETTLE_MAX):
                break
            last = current
            _check_cancelled()
            time.sleep(0.2)
        return time.monotonic() - began

    def _quick_signature(self, root, window) -> tuple[tuple, bool]:
        """A cheap fingerprint of the first QUICK_NODES elements, and whether anything shows busy."""
        out, busy = [], False
        queue = [window] if window is not None else []
        for child in self._attr(root, "AXChildren") or []:
            if str(self._attr(child, "AXRole") or "") in ("AXMenu", "AXSheet", "AXPopover"):
                queue.append(child)
        seen: set = {root}
        while queue and len(out) < QUICK_NODES:
            element = queue.pop(0)
            try:
                if element in seen:
                    continue
                seen.add(element)
            except TypeError:
                pass
            values = self._attrs(element, ["AXRole", "AXTitle", "AXValue", "AXEnabled", "AXChildren"])
            role = str(values.get("AXRole") or "")
            value = values.get("AXValue")
            if role in _BUSY_ROLES and not isinstance(value, (int, float)) or (
                    role == "AXProgressIndicator" and isinstance(value, (int, float)) and value < 1):
                busy = True
            out.append((role, str(values.get("AXTitle") or ""), str(value) if value is not None else "",
                        values.get("AXEnabled")))
            queue.extend(values.get("AXChildren") or [])
        return tuple(out), busy
