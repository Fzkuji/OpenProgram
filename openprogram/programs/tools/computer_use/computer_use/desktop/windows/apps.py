"""Applications: the running and installed ones, found by name, launched, and refused."""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import PureWindowsPath
import subprocess
import time
from typing import Any

from ..cross_platform.base import (ALWAYS_REFUSED_BUNDLES, NotDispatched, ComputerUseError, RefusedApps,
    check_cancelled)
from ..cross_platform.protected_bundles import WINDOWS_CREDENTIAL_PROGRAMS
from .win32 import App, LAUNCH_SECONDS, OWN_APPS
from . import start_menu, win32

# How long a launched program's own window is waited for before the window of another program counts as it.
HANDED_OVER_SECONDS = 2.0


def _rules() -> RefusedApps:
    return RefusedApps(OWN_APPS, ALWAYS_REFUSED_BUNDLES | WINDOWS_CREDENTIAL_PROGRAMS)


class Apps:
    """Finding, launching and describing applications."""

    # The application a launched Start menu entry opened, by the entry's id. Its process can have another name.
    _shown_by: dict[str, App]

    def _apps_by_pid(self) -> dict[int, list[int]]:
        out: dict[int, list[int]] = {}
        tops = win32._top_windows()
        for hwnd in tops:
            out.setdefault(win32._window_pid(hwnd), []).append(hwnd)
        try:
            embedded = win32._embedded_windows(tops)
        except Exception:  # noqa: BLE001 - embedded windows are extra; the top-level list stands
            embedded = []
        for hwnd in embedded:
            out.setdefault(win32._window_pid(hwnd), []).append(hwnd)
        return out

    def _installed(self) -> list[dict[str, str]]:
        """The Start menu's applications, desktop and Store alike."""
        return start_menu.entries()

    def _running(self, installed: list[dict[str, str]] | None = None) -> list[App]:
        """The applications with a window, named from the Start menu, or from ``installed`` as it was last read."""
        apps = []
        own = os.getpid()
        installed = self._installed() if installed is None else installed
        for pid in self._apps_by_pid():
            if pid == own:
                continue
            exe = win32._exe(pid)
            row = start_menu.entry_of(installed, pid, exe) or {}
            program = win32._program(pid, exe)
            apps.append(App(pid=pid, name=row.get("name") or program or str(pid), exe=exe,
                            app_id=row.get("app_id", ""), also=(program,)))
        return sorted(apps, key=lambda a: a.name.lower())

    @staticmethod
    def _keys(app: App | dict) -> tuple[str, ...]:
        if isinstance(app, App):
            return (PureWindowsPath(app.exe).stem, app.name, app.app_id, *app.also)
        return (str(app.get("name", "")), str(app.get("app_id", "")), *start_menu.programs(app))

    @classmethod
    def _refused(cls, app: App | dict) -> bool:
        return _rules().hits(*cls._keys(app))

    def _running_match(self, query: str) -> App | None:
        return next(iter(self._running_matches(query, self._running(), self._installed())), None)

    def _running_matches(self, query: str, running: list[App], installed: list[dict[str, str]]) -> list[App]:
        """The running applications ``query`` can mean, the one it operates first: those it names in full; without
        one, and when it names no installed application in full either, those it is part of the name of."""
        wanted = str(query or "").strip().lower()
        if not wanted:
            return []
        shown = self._shown(wanted, running, installed)
        if shown is not None:
            return [shown]
        full = [app for app in running if wanted in (
            app.name.lower(), PureWindowsPath(app.exe).stem.lower(), PureWindowsPath(app.exe).name.lower(),
            app.app_id.lower(), str(app.pid), app.exe.lower())]
        if full or start_menu.named(installed, wanted):
            return full
        return [app for app in running if wanted in app.name.lower() or wanted in PureWindowsPath(app.exe).stem.lower()]

    def _shown(self, wanted: str, running: list[App], installed: list[dict[str, str]]) -> App | None:
        """The application the Start menu entry ``wanted`` names opened earlier, while it is open."""
        shown_by = getattr(self, "_shown_by", None)
        if not shown_by:
            return None
        row = next(iter(start_menu.named(installed, wanted)), None)
        shown = shown_by.get(row["app_id"].lower()) if row else None
        if shown is None or not any((app.pid, app.exe) == (shown.pid, shown.exe) for app in running):
            return None
        return shown if not shown.window or shown.window in self._apps_by_pid().get(shown.pid, []) else None

    def _installed_match(self, query: str) -> dict[str, str] | None:
        wanted = str(query or "").strip().lower()
        rows = self._installed()
        if not wanted:
            return None
        return next(iter(start_menu.named(rows, wanted)), None) or next(
            (row for row in rows if wanted in row["name"].lower()), None)

    def app_key(self, query: str) -> str:
        """One key for an application however it is named; "" when it is not running."""
        app = self._running_match(query) if isinstance(query, str) and query.strip() else None
        return f"{app.ident or app.pid}".lower() if app is not None else ""

    def resolve_app(self, query: str, *, launch: bool = True) -> App:
        app = self._running_match(query)
        from openprogram.host._platform import front

        if app is None and launch:
            # An application that starts may take the front; the guard is told which process is the new one.
            with front.starting():
                app = self._launch(query)
                if app is not None:
                    front.note(app.pid)
        if app is None:
            why = start_menu.problem() if launch else ""
            raise NotDispatched(f"{query!r} is not running; list_apps shows the running and installed apps"
                                + (f". {why}" if why else ""))
        _rules().refuse(app.name, *self._keys(app))
        front.note(app.pid)
        return app

    def _launch(self, query: str) -> App | None:
        row = self._installed_match(query)
        if row is None:
            return None
        _rules().refuse(row["name"], *self._keys(row))
        app = self._start(row)
        self._shown_by[row["app_id"].lower()] = app
        return app

    def _start(self, row: dict[str, str]) -> App:
        """Start a Start menu entry and wait for the application whose window it opens."""
        before = self._apps_by_pid()
        launched, alone_since = time.time(), {}
        hosts = start_menu.window_hosts(row)
        # Starting through the shell's AppsFolder works for Store and desktop apps alike.
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{row['app_id']}"])
        deadline = time.monotonic() + LAUNCH_SECONDS
        while time.monotonic() < deadline:
            check_cancelled()
            time.sleep(0.4)
            windows = self._apps_by_pid()
            new = {pid: [hwnd for hwnd in hwnds if hwnd not in before.get(pid, [])] for pid, hwnds in windows.items()}
            opened = [app for app in self._running() if new.get(app.pid)]
            for app in opened:
                if app.app_id == row["app_id"] or app.exe and app.exe.lower() == row.get("program", "").lower():
                    return app
            # A launcher hands its window to a program of another name (Git Bash to mintty). That program started
            # with it, has no Start menu entry of its own, and stands alone.
            handed = [app for app in opened if not app.app_id and win32._started(app.pid) >= launched - 1]
            # Or the window opens in a program that shows windows for others and may be running: only that window
            # is the entry's application.
            handed += [replace(app, name=row["name"], also=(*app.also, *start_menu.programs(row)), window=new[app.pid][0])
                       for app in opened if app not in handed and len(new[app.pid]) == 1
                       and PureWindowsPath(app.exe).stem.lower() in hosts]
            if len(handed) == 1:
                since = alone_since.setdefault(handed[0].pid, time.monotonic())
                if time.monotonic() - since >= HANDED_OVER_SECONDS:
                    return handed[0]
        raise ComputerUseError(f"{row['name']} was launched but no window of it appeared within "
                               f"{LAUNCH_SECONDS:g} seconds")

    def list_apps(self) -> str:
        running = self._running()
        by_pid = self._apps_by_pid()
        lines = ["Running applications:"]
        for app in running:
            count = len(by_pid.get(app.pid, []))
            state = [f"{count} window" + ("" if count == 1 else "s")]
            if self._refused(app):
                state.append("not controllable")
            lines.append(f"- {app.name} ({app.ident}, pid {app.pid}; {', '.join(state)})")
        if len(lines) == 1:
            lines.append("- none with a window")
        names = {name.lower() for app in running for name in (app.name, app.app_id)}
        installed = [row for row in self._installed()
                     if not {row["name"].lower(), row["app_id"].lower()} & names and not self._refused(row)]
        if installed:
            lines += ["", "Installed, not running (get_state launches them):"]
            lines += [f"- {row['name']} ({row['app_id']})" for row in installed]
        elif start_menu.problem():
            lines += ["", start_menu.problem()]
        return "\n".join(lines)

    def app_name(self, query: str) -> str:
        """The name rules give the application ``query`` names: its program's file name for a pid, an executable
        path, or the Start menu name or id of an application that starts a program; "" for anything else, which
        rules take as written. This runs in every permission decision, so it takes the Start menu as last read."""
        wanted = str(query or "").strip()
        if not wanted:
            return ""
        if wanted.isdigit():
            return win32._program(int(wanted), win32._exe(int(wanted)))
        if wanted.lower().endswith(".exe") or "\\" in wanted or "/" in wanted:
            return PureWindowsPath(wanted).stem
        return start_menu.program_of(start_menu.known(), wanted)

    def app_names(self, query: str) -> tuple[str, ...]:
        """Every name of the application ``query`` names, for the rules that hold whichever one the model uses: of
        the running ones it can mean, and of those in the Start menu, one of which it would start."""
        wanted = str(query or "").strip()
        own = self.app_name(wanted)
        installed = start_menu.known()
        running = self._running_matches(wanted, self._running(installed), installed)
        keys = (own, win32._app_model_id(int(wanted))) if wanted.isdigit() else (own, wanted)
        return tuple(dict.fromkeys(name for name in (
            *(name for app in running for name in self._keys(app)),
            *(name for key in keys for name in (key, *start_menu.names_of(installed, key)))) if name))

    def app_info(self, query: str) -> dict[str, Any]:
        info: dict[str, Any] = {"query": query, "name": query, "bundle_id": "", "icon": "",
                                "installed": False, "running": False, "refused": False}
        if not isinstance(query, str) or not query.strip():
            return info
        app = self._running_match(query)
        # A running app takes its row by its own app id only: the query, or its name, may match another
        # installed app's name in part, and the name shown must be that of the app the call drives.
        if app is not None:
            row = next((r for r in self._installed() if r["app_id"].lower() == app.app_id.lower()),
                       None) if app.app_id else None
        else:
            row = self._installed_match(query)
        if app is None and row is None:
            return info
        info.update(installed=row is not None, running=app is not None,
                    name=(row or {}).get("name") or (app.name if app else query),
                    bundle_id=(app.ident if app else row["app_id"]))
        info["refused"] = self._refused(app) if app else self._refused(row)
        return info

    def running_apps(self) -> list[dict[str, Any]]:
        return [{"query": app.ident, "name": app.name, "bundle_id": app.ident, "icon": "", "installed": bool(app.app_id),
                 "running": True, "refused": False} for app in self._running() if not self._refused(app)]
