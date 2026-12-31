"""An application's windows: picking one, windows on other Spaces, and the system file dialogs."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import threading
import time
from typing import Any

_log = logging.getLogger(__name__)

from ..cross_platform.base import ComputerUseError, Report, check_cancelled as _check_cancelled
from ..cross_platform.tree import role_name
from .frameworks import (OPEN_TIMEOUT, WindowState, _CANCEL_TITLES, _DIALOG_SUBROLES, _FILE_PANELS,
    _LAUNCHING_SUFFIXES, _PANEL_SERVICE, _SHELL_BUNDLES, _unlocked)
from .geometry import _same_frame, panel_hosts
from . import frameworks
from . import processes
from . import skylight


class AppWindows:
    """Which window of an application a call means, and the file dialogs that belong to it."""

    def _is_system_overlay_chrome(self, window) -> bool:
        """ScreenCaptureKit attaches a tiny non-modal AXDialog badge (e.g. 52x20
        ``WindowSharingSessionButton``) to a captured app's ``AXWindows``. It is
        OS indicator chrome, never an application window or dialog."""
        if str(self._attr(window, "AXSubrole") or "") not in _DIALOG_SUBROLES:
            return False
        if self._attr(window, "AXModal") is True:
            return False
        if self._panel_element(window):
            return False
        frame = self._frame(window)
        return frame is not None and (frame[2] < 80 or frame[3] < 60)

    def _windows(self, root) -> list[Any]:
        # Some apps (QuickTime Player with no document open) list the
        # application element itself among their windows.
        windows = [w for w in self._attr(root, "AXWindows") or []
                   if w != root and self._attr(w, "AXRole") == "AXWindow"
                   and not self._is_system_overlay_chrome(w)]
        windows += self._other_space_windows(root, windows)
        return windows + self._service_panel_windows(root, windows)

    def _is_panel_service(self, pid: int) -> bool:
        cache = self.__dict__.setdefault("_services", {})
        if pid not in cache:
            app = frameworks._appkit().NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            cache[pid] = app is not None and str(app.bundleIdentifier() or "") == _PANEL_SERVICE
        return cache[pid]

    def _panels_for(self, pid: int) -> list[tuple[int, int, int, tuple[float, float, float, float]]]:
        """The out-of-process file dialogs on screen for ``pid`` (see :func:`panel_hosts`).

        Also records which app window shows each service window, so both
        report the window id the app's window has on screen.
        """
        try:
            rows = self._window_rows()
            owners = {int(r.get("kCGWindowOwnerPID", -1)) for r in rows}
            services = {p for p in owners if p > 0 and p != pid and self._is_panel_service(p)}
            panels = panel_hosts(rows, pid, services) if services else []
        except Exception:  # detecting a dialog only adds to a read; it must not fail it
            panels = []
        self.__dict__.setdefault("_panel_ids", {}).update({sid: hid for _, sid, hid, _ in panels})
        self.__dict__.setdefault("_live_panels", {})[pid] = [(hid, bounds) for _, _, hid, bounds in panels]
        return panels

    def _service_panel_windows(self, root, windows: list[Any]) -> list[Any]:
        """File dialog windows of the app that only the panel service's Accessibility tree has.

        A sandboxed app lists its out-of-process dialog among its windows
        while the dialog's link to it holds; when that drops, the dialog stays
        on screen and is read from the service process instead.
        """
        _, ax, _, _ = frameworks._frameworks()
        error, pid = ax.AXUIElementGetPid(root, None)
        if error:
            return []
        panels = self._panels_for(pid)
        if not panels or not skylight.skylight().available:
            return []
        known = {self._ax_window_id(w) for w in windows}
        frames = [f for f in (self._frame(w) for w in windows) if f is not None]
        found = []
        for service, sid, hid, bounds in panels:
            if hid in known or any(_same_frame(f, bounds) for f in frames):
                continue
            for window in self._attr(ax.AXUIElementCreateApplication(service), "AXWindows") or []:
                if skylight.skylight().window_id(window) == sid:
                    found.append(window)
                    break
        return found

    def _other_space_windows(self, root, windows: list[Any]) -> list[Any]:
        """Windows of the app on other Spaces, which ``AXWindows`` leaves out.

        Their ids are the app's off-screen ordinary windows that no listed
        window has; their elements come from SkyLight's remote-token lookup,
        repeated when the set of ids changes or a partial result expires.
        """
        if not skylight.skylight().available:
            return []
        _, ax, cg, _ = frameworks._frameworks()
        error, pid = ax.AXUIElementGetPid(root, None)
        if error:
            return []
        onscreen = {int(r.get("kCGWindowNumber", 0)) for r in cg.CGWindowListCopyWindowInfo(
            cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or []}
        listed = {self._ax_window_id(w) for w in windows}
        wanted = set()
        for row in self._window_rows():
            wid = int(row.get("kCGWindowNumber", 0))
            bounds = row.get("kCGWindowBounds") or {}
            if (int(row.get("kCGWindowOwnerPID", -1)) == pid and row.get("kCGWindowLayer") == 0
                    and row.get("kCGWindowAlpha", 1) > 0 and wid not in onscreen and wid not in listed
                    and float(bounds.get("Width", 0)) >= 80 and float(bounds.get("Height", 0)) >= 60):
                wanted.add(wid)
        if not wanted:
            return []
        key = frozenset(wanted)
        cached = self._remote.get(pid)
        if cached is None or cached[0] != key or time.monotonic() >= cached[2]:
            found = skylight.skylight().remote_windows(pid, wanted)
            # Don't lose a slow window forever or restart a timed-out search on every frame.
            retry = float("inf") if found.keys() == key else time.monotonic() + 10
            cached = (key, found, retry)
            self._remote[pid] = cached
        return [element for wid, element in sorted(cached[1].items()) if wid in wanted]

    def _ax_window_id(self, window) -> int:
        """The window server's id of an Accessibility window; for a file dialog
        drawn by the panel service, the id of the app window that shows it."""
        wid = (skylight.skylight().window_id(window) or 0) if skylight.skylight().available else 0
        return self.__dict__.get("_panel_ids", {}).get(wid, wid)

    def _is_ghost_window(self, window, rows_by_id: dict[int, dict[str, Any]] | None = None) -> bool:
        """Whether an AX window corresponds to an invisible or tiny dummy window-server surface."""
        if self._attr(window, "AXModal") is True or self._panel_element(window):
            return False
        if rows_by_id is not None:
            wid = self._ax_window_id(window)
            row = rows_by_id.get(wid) if wid else None
            if row is not None and not processes.is_real_window_row(row):
                return True
        frame = self._frame(window)
        if frame is not None and (frame[2] < 80 or frame[3] < 60):
            return True
        return False

    def _window_rows_by_id(self) -> dict[int, dict[str, Any]]:
        try:
            rows = self._window_rows()
        except Exception:
            return {}
        return {
            wid: row
            for row in rows
            if (wid := int(row.get("kCGWindowNumber", 0) or 0)) > 0
        }

    @staticmethod
    def _root_pid(ax, root, app=None) -> int:
        get_pid = getattr(ax, "AXUIElementGetPid", None)
        if callable(get_pid):
            error, root_pid = get_pid(root, None)
            if not error and root_pid:
                return int(root_pid)
        return int(app.processIdentifier()) if app is not None else 0

    def _candidate_windows(self, app, root) -> list[tuple[Any, int]]:
        """Candidate ``(ax_window, owner_pid)`` pairs across ``app`` and its helper processes.

        Filters invisible (``alpha <= 0``), non-layer-0, and tiny dummy windows
        when real windows are present, and orders visible on-screen windows first.
        """
        _, ax, cg, _ = frameworks._frameworks()
        root_pid = self._root_pid(ax, root, app)
        assoc = getattr(self, "associated_pids", None)
        pids = tuple(assoc(app if app is not None else root_pid)) if callable(assoc) and (app is not None or root_pid) else (root_pid,)
        if not pids:
            return [(w, root_pid) for w in self._windows(root)]
        rows_by_id = self._window_rows_by_id()
        try:
            onscreen_ids = {
                int(r.get("kCGWindowNumber", 0) or 0)
                for r in cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or []
            }
        except Exception:
            onscreen_ids = set()
        raw_candidates: list[tuple[Any, int]] = []
        seen_ids: set[int] = set()
        for pid in pids:
            target_root = root if pid == root_pid else ax.AXUIElementCreateApplication(pid)
            if pid != root_pid and not self._answers(pid):
                continue  # a helper that is silent must not use up the time to read the app itself
            for win in self._windows(target_root):
                wid = self._ax_window_id(win)
                if wid and wid in seen_ids:
                    continue
                if wid:
                    seen_ids.add(wid)
                raw_candidates.append((win, pid))
        if not raw_candidates:
            return []
        if len(raw_candidates) <= 1:
            return raw_candidates
        non_ghost = [(w, p) for w, p in raw_candidates if not self._is_ghost_window(w, rows_by_id)]
        candidates = non_ghost if non_ghost else raw_candidates
        # Keep existing order within each tier: on-screen real layer-0 first, then others.
        def sort_key(item: tuple[Any, int]) -> tuple[int, int]:
            win, pid = item
            wid = self._ax_window_id(win)
            row = rows_by_id.get(wid) if wid else None
            is_onscreen = wid in onscreen_ids or bool(row and row.get("kCGWindowIsOnscreen"))
            is_standard = str(self._attr(win, "AXSubrole") or "") == "AXStandardWindow"
            return (0 if is_onscreen else 1, 0 if is_standard else 1)

        if len(candidates) > 1:
            candidates.sort(key=sort_key)
        return candidates

    def _pick_window_with_owner(
        self,
        root,
        which,
        *,
        app=None,
        window_id=None,
        prefer_id: int = 0,
        candidates: list[tuple[Any, int]] | None = None,
    ) -> tuple[Any | None, int]:
        """Pick a window and return ``(ax_window, owner_pid)`` across ``app`` and its helper processes."""
        _, ax, _, _ = frameworks._frameworks()
        root_pid = self._root_pid(ax, root, app)
        if candidates is None:
            candidates = self._candidate_windows(app, root)
        windows = [w for w, _ in candidates]
        owner_of = {id(w): p for w, p in candidates}

        def answer(win):
            return (win, owner_of.get(id(win), root_pid)) if win is not None else (None, root_pid)

        if window_id not in (None, "", 0):
            try:
                wanted = int(window_id)
            except (TypeError, ValueError) as exc:
                raise ComputerUseError("window_id must be an integer from list_windows") from exc
            for window, pid in candidates:
                if self._ax_window_id(window) == wanted:
                    return window, pid
            raise ComputerUseError(f"window_id {wanted} is not an open window of this app; call list_windows")
        if which in (None, "") and prefer_id:
            for window, pid in candidates:
                if self._ax_window_id(window) == prefer_id:
                    return window, pid
        if which not in (None, ""):
            if isinstance(which, int) or (isinstance(which, str) and which.strip().isdigit()):
                index = int(which)
                if 0 <= index < len(candidates):
                    return candidates[index]
                raise ComputerUseError(f"window {index} does not exist; the app has {len(candidates)} window(s)")
            needle = str(which).strip().lower()
            matching = [(w, p) for w, p in candidates if needle in str(self._attr(w, "AXTitle") or "").lower()]
            if len(matching) == 1:
                return matching[0]
            if matching:
                named = ", ".join(f'{self._ax_window_id(w)} "{self._attr(w, "AXTitle") or ""}"' for w, _ in matching[:8])
                raise ComputerUseError(f"{len(matching)} windows have {which!r} in their title: {named}; "
                                       "name one by its window_id as title")
            titles = [t for w, _ in candidates if (t := str(self._attr(w, "AXTitle") or ""))]
            detail = "; its windows are " + ", ".join(f'"{t}"' for t in titles[:8]) if titles else ""
            if root_pid and self.__dict__.get("_live_panels", {}).get(root_pid):
                detail += ("; the system file dialog is on screen but Accessibility does not reach it now: "
                           "call open_file(app, path) to open a file")
            raise ComputerUseError(f"no window title contains {which!r}{detail}")
        for name in ("AXFocusedWindow", "AXMainWindow"):
            window = self._attr(root, name)
            if window is not None and window in windows:
                return answer(window)
        return candidates[0] if candidates else (None, root_pid)

    def _pick_window(self, root, which, *, window_id=None, prefer_id: int = 0):
        """The window ``which`` (title or index) or ``window_id`` names; else the one
        the model last read (``prefer_id``) while it is open; else the focused one."""
        window, _owner_pid = self._pick_window_with_owner(root, which, window_id=window_id, prefer_id=prefer_id)
        return window

    def _window_key(self, window) -> Any:
        return self._ax_window_id(window) or ("title", str(self._attr(window, "AXTitle") or ""))

    def _new_front_window(self, root, previous: WindowState):
        """The app's focused window when it opened since the model's last read.

        A step that brings up a dialog or a document leaves the model holding
        the window under it; the next read follows the new one instead.
        """
        if not previous.window_keys:
            return None
        windows = self._windows(root)
        for name in ("AXFocusedWindow", "AXMainWindow"):
            window = self._attr(root, name)
            if window is not None and window in windows:
                if self._window_key(window) not in previous.window_keys:
                    return window
                break
        # A dialog can open without taking the focus: a background app's
        # out-of-process file dialog leaves its document window focused.
        for window in windows:
            if self._window_key(window) not in previous.window_keys and (
                    str(self._attr(window, "AXSubrole") or "") in _DIALOG_SUBROLES
                    or self._file_panel(window, previous.pid)):
                return window
        return None

    def _panel_element(self, element, pid: int | None = None) -> bool:
        """Whether ``element`` is itself the system Open or Save dialog."""
        if str(self._attr(element, "AXIdentifier") or "") in _FILE_PANELS:
            return True
        panels_by_pid = self.__dict__.get("_live_panels", {})
        if not panels_by_pid:
            return False
        if pid is None and frameworks._Frameworks._loaded is not None:
            try:
                _, ax, _, _ = frameworks._frameworks_cached()
                code, elem_pid = ax.AXUIElementGetPid(element, None)
                if code == 0 and elem_pid and not self._is_panel_service(int(elem_pid)):
                    pid = int(elem_pid)
            except Exception:
                _log.debug("resolving panel element pid failed", exc_info=True)
        if pid is not None:
            live = list(panels_by_pid.get(int(pid)) or ())
        else:
            live = [p for panels in list(panels_by_pid.values()) for p in panels]
        if not live:
            return False
        wid = self._ax_window_id(element)
        if wid and any(wid == hid for hid, _ in live):
            return True
        frame = self._frame(element)
        return frame is not None and any(_same_frame(frame, bounds) for _, bounds in live)

    def _file_panel(self, window, pid: int | None = None) -> bool:
        """Whether ``window`` is the system Open or Save dialog, or holds one as a sheet or child window."""
        return self._panel_in(window, pid) is not None

    def _panel_in(self, window, pid: int | None = None):
        """The file dialog ``window`` is or holds (as a sheet or child window), else None."""
        if window is None:
            return None
        if self._panel_element(window, pid):
            return window
        for child in self._attr(window, "AXChildren") or []:
            if self._attr(child, "AXRole") in ("AXSheet", "AXWindow") and self._panel_element(child, pid):
                return child
        return None

    def _open_panel(self, pid: int):
        """The app's open file dialog, True when one is on screen that Accessibility does not reach, else None."""
        _, ax, _, _ = frameworks._frameworks()
        for window in self._windows(ax.AXUIElementCreateApplication(pid)):
            panel = self._panel_in(window, pid)
            if panel is not None:
                return panel
        return True if self.__dict__.get("_live_panels", {}).get(pid) else None

    def _has_file_panel(self, pid: int) -> bool:
        """Whether ``pid`` currently shows a system file dialog (sheet, modal window, or out-of-process panel)."""
        _, ax, _, _ = frameworks._frameworks()
        root = ax.AXUIElementCreateApplication(pid)
        return bool(
            self._file_panel(self._attr(root, "AXFocusedWindow"), pid)
            or any(self._panel_element(w, pid) for w in self._windows(root))
            or self.__dict__.get("_live_panels", {}).get(pid)
        )

    def _refuse_file_panel(self, app, pid: int) -> None:
        """Keys posted to the app are dropped while its file dialog is open; say so instead of sending them.

        That is a dialog in or over the focused window, or one standing as a
        window of its own (app-modal); a sheet on another document window
        leaves keys to the focused one alone. Skipped while the window is
        intentionally in the foreground for a single keyboard step.
        """
        in_foreground = getattr(self, "_in_foreground_delivery", None)
        if callable(in_foreground) and in_foreground(pid):
            return
        if self._has_file_panel(pid):
            raise ComputerUseError(
                f"{app.localizedName()} has the system file dialog open, and macOS does not deliver keys sent in "
                "the background to it, nor to the window under it. To open a file, call open_file(app, path) with "
                "its absolute path: it cancels the dialog first. Otherwise read the dialog (get_state with "
                "window=<its title>), click its items and buttons, and set_value its name field.")

    def _window_id(self, window, pid: int, frame) -> int:
        """The window server's id for an Accessibility window."""
        wid = self._ax_window_id(window)
        if wid:
            return wid
        if frame is None:
            return 0
        x, y, width, height = frame
        match = 0
        for row in self._window_rows():
            if int(row.get("kCGWindowOwnerPID", -1)) != pid or row.get("kCGWindowLayer") != 0:
                continue
            bounds = row.get("kCGWindowBounds") or {}
            if (abs(float(bounds.get("X", 0)) - x) < 3 and abs(float(bounds.get("Y", 0)) - y) < 3
                    and abs(float(bounds.get("Width", 0)) - width) < 3 and abs(float(bounds.get("Height", 0)) - height) < 3):
                if match:
                    return 0  # Multiple windows of this process share the same bounds.
                match = int(row.get("kCGWindowNumber", 0))
                if match <= 0:
                    return 0
        return match

    def _title_buttons(self, window) -> list[int] | None:
        """Where the window's close, minimize and zoom buttons sit, relative to the window."""
        origin = self._frame(window)
        frames = [self._frame(button) for button in (self._attr(window, name) for name in
                  ("AXCloseButton", "AXMinimizeButton", "AXZoomButton")) if button is not None]
        frames = [f for f in frames if f is not None and f[2] > 0 and f[3] > 0]
        if origin is None or not frames:
            return None
        left, top = min(f[0] for f in frames), min(f[1] for f in frames)
        right, bottom = max(f[0] + f[2] for f in frames), max(f[1] + f[3] for f in frames)
        return [round(left - origin[0]), round(top - origin[1]), round(right - left), round(bottom - top)]

    def _do_open_file(self, app, pid, state, args) -> str:
        """Open a document in the app the way Finder's Open With does, leaving the app in the background."""
        raw = str(args.get("path") or "").strip()
        if not raw:
            raise ComputerUseError("path is required: the absolute path of the file to open")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise ComputerUseError(f"path must be absolute, not {raw!r}")
        if not path.exists():
            raise ComputerUseError(f"{path} does not exist")
        name = str(app.localizedName() or "the app")
        if (path.suffix.lower() in _LAUNCHING_SUFFIXES or (path.is_file() and os.access(path, os.X_OK))
                or str(app.bundleIdentifier() or "").lower() in _SHELL_BUNDLES):
            raise ComputerUseError(f"open_file opens documents only; opening {path.name} in {name} could run it.")
        cancelled = self._cancel_file_panel(pid, name)
        appkit = frameworks._appkit()
        config = appkit.NSWorkspaceOpenConfiguration.configuration()
        config.setActivates_(False)
        finished, errors = threading.Event(), []

        def done(_running, error):
            errors.append(error)
            finished.set()

        appkit.NSWorkspace.sharedWorkspace().openURLs_withApplicationAtURL_configuration_completionHandler_(
            [appkit.NSURL.fileURLWithPath_(str(path))], app.bundleURL(), config, done)
        deadline = time.monotonic() + OPEN_TIMEOUT
        while not finished.wait(0.1):
            _check_cancelled()
            if time.monotonic() > deadline:
                raise ComputerUseError(f"{name} did not confirm opening {path} within {OPEN_TIMEOUT:g} seconds")
        if errors and errors[0] is not None:
            raise ComputerUseError(f"{name} could not open {path}: {errors[0].localizedDescription()}")
        title = self._document_window(pid, path)
        return (("cancelled the file dialog and " if cancelled else "") + f"opened {path} in {name} in the background"
                + (f'; its window is "{title}"' if title else ""))

    def _cancel_file_panel(self, pid: int, name: str, seconds: float = 3.0) -> bool:
        """Close the app's open file dialog with its Cancel button; False when none is open.

        A modal dialog holds back the request to open a document until it
        closes, so ``open_file`` cancels it first.
        """
        panel = self._open_panel(pid)
        if panel is None:
            return False
        if panel is True:
            raise ComputerUseError(
                f"{name} has the system file dialog on screen, but Accessibility does not reach it to press Cancel. "
                "Read it with get_state(window=<its title>) and click its Cancel button, then call open_file again.")
        button = self._attr(panel, "AXCancelButton") or self._cancel_button(panel)
        if button is None or self._perform(button, "AXPress") != 0:
            raise ComputerUseError(f"{name} has the system file dialog open and its Cancel button could not be "
                                   "pressed. Click Cancel in the dialog, then call open_file again.")
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            time.sleep(0.15)
            if self._open_panel(pid) is None:
                return True
        raise ComputerUseError(f"{name}'s file dialog did not close after Cancel was pressed.")

    def _cancel_button(self, panel, budget: int = 400):
        """A button of ``panel`` titled Cancel, searched breadth first."""
        queue = list(self._attr(panel, "AXChildren") or [])
        while queue and budget > 0:
            budget -= 1
            element = queue.pop(0)
            if (self._attr(element, "AXRole") == "AXButton"
                    and str(self._attr(element, "AXTitle") or "").strip().lower() in _CANCEL_TITLES):
                return element
            queue.extend(self._attr(element, "AXChildren") or [])
        return None

    def _document_window(self, pid: int, path: Path, seconds: float = 5.0) -> str:
        """The title of the window showing ``path``, once the app has one."""
        _, ax, _, _ = frameworks._frameworks()
        root = ax.AXUIElementCreateApplication(pid)
        url = str(frameworks._appkit().NSURL.fileURLWithPath_(str(path)).absoluteString())
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for window in self._windows(root):
                title = str(self._attr(window, "AXTitle") or "")
                if str(self._attr(window, "AXDocument") or "") == url or path.name in title:
                    return title
            time.sleep(0.15)
        return ""

    def list_windows(self, query: str) -> str:
        _unlocked()
        frameworks._frameworks()
        app = self.resolve_app(query, launch=False)
        self._await_answer(app)
        with self._reading(app):
            return self._window_list(app)

    def _window_list(self, app) -> str:
        _, ax, cg, _ = frameworks._frameworks()
        pid = int(app.processIdentifier())
        root = ax.AXUIElementCreateApplication(pid)
        focused = self._attr(root, "AXFocusedWindow")
        main = self._attr(root, "AXMainWindow")
        candidates = self._candidate_windows(app, root)
        owner_pids = {owner_pid for _, owner_pid in candidates} | {pid}
        onscreen = {int(r.get("kCGWindowNumber", 0)) for r in cg.CGWindowListCopyWindowInfo(
            cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or []
            if int(r.get("kCGWindowOwnerPID", -1)) in owner_pids}
        lines = [f"Windows of {app.localizedName()} (pid {pid})" + (", app hidden" if app.isHidden() else "") + ":"]
        for position, (window, owner_pid) in enumerate(candidates):
            frame = self._frame(window)
            wid = self._window_id(window, owner_pid, frame)
            notes = []
            if owner_pid != pid:
                notes.append(f"helper pid {owner_pid}")
            if window == main:
                notes.append("main")
            if window == focused:
                notes.append("focused")
            if self._attr(window, "AXMinimized"):
                notes.append("minimized")
            elif wid and wid not in onscreen and not app.isHidden():
                notes.append("on another Space")
            # A minimized window reports a subrole of its Dock tile, not its own.
            subrole = "" if self._attr(window, "AXMinimized") else str(self._attr(window, "AXSubrole") or "")
            if subrole and subrole != "AXStandardWindow":
                notes.append(role_name("AXWindow", subrole).split("(", 1)[-1].rstrip(")"))
            title = str(self._attr(window, "AXTitle") or "") or "(untitled)"
            bounds = f"{int(frame[2])}x{int(frame[3])} at ({int(frame[0])}, {int(frame[1])})" if frame else "no frame"
            lines.append(f"- {position}: \"{title}\" window_id {wid or '?'}, {bounds}"
                         + (f" [{', '.join(notes)}]" if notes else ""))
        if not candidates:
            lines.append("- none open")
        return "\n".join(lines)

    def _do_show_window(self, app, pid, state, args) -> str:
        """Bring a minimized window, or the windows of a hidden app, back without activating the app."""
        _, ax, _, _ = frameworks._frameworks()
        root = ax.AXUIElementCreateApplication(int(app.processIdentifier()))
        window, owner_pid = self._pick_window_with_owner(
            root, args.get("window"), app=app, window_id=args.get("window_id"),
            prefer_id=state.window_id if state else 0)
        if window is None:
            raise ComputerUseError(f"{app.localizedName()} has no open window")
        done = []
        if app.isHidden():
            app.unhide()
            done.append("unhid the app")
        if self._attr(window, "AXMinimized"):
            self._set(window, "AXMinimized", False)
            done.append("restored the window from the Dock")
        if not done:
            frame = self._frame(window)
            wid = self._window_id(window, owner_pid, frame)
            if wid and wid not in self._onscreen_ids(owner_pid):
                return Report(
                    "the window is on another Space and stays there: macOS lets only the Dock move windows between "
                    "Spaces. Screenshots, clicks and element actions reach it as it is; keys do not, so type_text "
                    "and paste insert into the focused field and press_key fails.")
            return Report("the window is already showing")
        time.sleep(0.4)
        return "; ".join(done) + " (the app stays in the background)"

    def _onscreen_ids(self, pid: int) -> set[int]:
        _, _, cg, _ = frameworks._frameworks()
        return {int(r.get("kCGWindowNumber", 0)) for r in cg.CGWindowListCopyWindowInfo(
            cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or []
            if int(r.get("kCGWindowOwnerPID", -1)) == pid}
