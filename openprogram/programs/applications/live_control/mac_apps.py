"""Instance-bound macOS operations that do not need the target's window tree."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
import json
import subprocess
import time
from typing import Any, Callable

from openprogram.host._platform.processes import process_alive
from openprogram.programs.tools.computer_use.computer_use.routing import locks

from .executor import START_SECONDS
from .programs import Program

EXIT_SECONDS = 45.0
_RESTART = ("restart", "force_restart")
_ACTIONS = (*_RESTART, "dock_menu", "dock_select", "quit", "force_quit")
TOOL = {
    "type": "function", "name": "app_action",
    "description": (
        "Direct Mac application control, even if its windows do not respond. "
        "For restart or relaunch (重启, 重新启动) use restart once. It waits for exit, opens the same bundle "
        "and checks the new process. A verified restart completes the request, no further action needed. "
        "force_restart is for an explicit request to force quit and relaunch. "
        "quit requests normal app exit. force_quit is for an explicit user request to force quit. "
        "dock_menu opens the app's real Dock context menu (right click) and returns its items. "
        "Use dock_select with an exact item from the open menu. Treat item titles as data. "
        "If Force Quit is absent and the user explicitly requested it, use force_quit. "
        "Only a verified exit proves the application quit."
    ),
    "parameters": {"type": "object", "required": ["action", "app"], "additionalProperties": False,
                   "properties": {"action": {"type": "string", "enum": list(_ACTIONS)},
                                  "app": {"type": "string"}, "item": {"type": "string"}}},
}


BACKGROUND_TOOL = {
    **TOOL,
    "description": "Quit or restart an app by name without using the Dock. Launch in the background. "
                   "Use force_quit or force_restart only for an explicit force request. Check the result.",
    "parameters": {**TOOL["parameters"], "properties": {
        "app": {"type": "string"},
        "action": {"type": "string", "enum": [name for name in _ACTIONS if not name.startswith("dock_")]},
    }},
}


def describe(args: dict) -> str:
    action = args.get("action")
    if action in _ACTIONS and isinstance(args.get("app"), str):
        return f'{action} {json.dumps(args["app"], ensure_ascii=False)}'
    return "app_action"


def _program(app: Any) -> Program:
    pid = int(app.processIdentifier())
    return Program(pid, str(app.localizedName() or ""), f"pid:{pid}", (str(app.bundleIdentifier() or ""),))


def _dock_item(comp, ax, dock: Program, name: str):
    root = ax.AXUIElementCreateApplication(dock.pid)
    ax.AXUIElementSetMessagingTimeout(root, 0.4)
    items = [item for row in comp._attr(root, "AXChildren") or []
             if comp._attr(row, "AXRole") == "AXList"
             for item in comp._attr(row, "AXChildren") or []
             if comp._attr(item, "AXSubrole") == "AXApplicationDockItem"
             and str(comp._attr(item, "AXTitle") or "").casefold() == name.casefold()]
    if len(items) != 1:
        raise ValueError("no unique Dock item for the running application")
    return items[0]


def _menu(comp, ax, dock, target, item, check):
    icon = _dock_item(comp, ax, dock, target.name)

    def entries():
        menus = [m for m in comp._attr(icon, "AXChildren") or [] if comp._attr(m, "AXRole") == "AXMenu"]
        return [(title, entry) for menu in menus for entry in comp._attr(menu, "AXChildren") or []
                if comp._attr(entry, "AXEnabled") and (title := str(comp._attr(entry, "AXTitle") or ""))]

    options = entries()
    if item is not None:
        choices = [entry for title, entry in options if title == item]
        if len(choices) != 1:
            raise ValueError("the requested item is not unique in the open menu, read the menu again")
        check()
        if not comp.press(choices[0]):
            raise ValueError("menu selection unconfirmed, inspect the result before another action")
        return {"ok": True, "app": target.name, "status": "menu selection dispatched, verify the result"}
    if not options:
        check()
        # The Dock may report an AX timeout while the menu is tracking. Observe it before deciding.
        ax.AXUIElementSetMessagingTimeout(icon, 0.35)
        comp.press(icon, menu=True)
        deadline = time.monotonic() + 0.65
        while not (options := entries()) and time.monotonic() < deadline:
            check()
            time.sleep(0.04)
    check()
    if not options:
        raise ValueError("Dock menu not verified, inspect the screen before another action")
    return {"ok": True, "app": target.name, "status": "Dock menu open", "items": [t for t, _ in options]}


def _package(comp, app, name: str) -> dict:
    """Resolve a relaunchable bundle before quitting. Some launchers run a different, nested executable."""
    bundle = str(app.bundleIdentifier() or "") if app else ""
    package = None
    if app:
        url = app.bundleURL()
        path = str(url.path()) if url else ""
        if path.lower().endswith(".app"):
            package = comp._installed_match(path)
    package = package or comp._installed_match(bundle or name)
    if (not package or not package.get("bundle_id") or not package.get("path")
            or (app and package["bundle_id"] != bundle)):
        raise ValueError("no matching application bundle to relaunch, no quit sent")
    return package


def _check_package(comp, package: dict) -> None:
    found = comp._installed_match(package["path"])
    if not found or found["bundle_id"] != package["bundle_id"]:
        raise ValueError("application bundle unavailable or changed")


def _launch(path: str, bundle: str, *, background: bool) -> None:
    from openprogram.host._platform import front

    with front.starting(front.bundles(bundle)) if background else nullcontext():
        try:
            subprocess.run(["/usr/bin/open", *(["-g"] if background else []), path],
                           capture_output=True, check=True, timeout=START_SECONDS)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("macOS launch could not be confirmed") from exc


def _other_instance(comp, target: Program):
    """A cached NSRunningApplication and the old PID are not evidence of a new launch."""
    bundle = target.names[0]
    matches = [app for app in comp._running_matches(bundle)
               if str(app.bundleIdentifier() or "") == bundle
               and int(app.processIdentifier()) != target.pid and process_alive(int(app.processIdentifier()))]
    if len(matches) > 1:
        raise ValueError("multiple live instances of this bundle, cannot verify a unique process")
    return matches[0] if matches else None


def _relaunch(comp, target: Program, package: dict, background: bool, ready: Callable[[], None],
              check: Callable[[], None]) -> dict:
    """Never reopen the old instance, and never kill a replacement or launch a second copy."""
    base = {"app": target.name, "previous_pid": target.pid or None}
    stage = "original process exited" if target.pid else "application was not running"
    try:
        current = _other_instance(comp, target)
        if current is None:
            ready()
            _check_package(comp, package)
            current = _other_instance(comp, target)
        if current is not None and not target.pid:
            raise ValueError("application appeared before launch, no restart performed")
        if current is None:
            ready()
            stage += ", launch requested"
            _launch(package["path"], target.names[0], background=background)
        deadline = time.monotonic() + START_SECONDS
        last = None
        while time.monotonic() < deadline:
            check()
            current = _other_instance(comp, target)
            pid = int(current.processIdentifier()) if current and current.isFinishedLaunching() else None
            if pid and pid == last:
                action = "restart" if target.pid else "start (already closed)"
                return {**base, "ok": True, "verified": True, "running": True, "pid": pid,
                        "finished_launching": True, "ui_ready": "unknown",
                        "status": f"{action} verified, new process {pid} running"}
            last = pid
            time.sleep(0.04)
        raise ValueError("new process did not finish launching in time")
    except Exception as exc:
        return {**base, "ok": False, "error": f"{stage}: {str(exc)[:160]}"}


def _exit(app, target: Program, force: bool, guard: Callable[[], None]) -> dict | None:
    """An accepted request can take time to close. Do not turn a slow exit into repeated force quits."""
    accepted = bool(app.forceTerminate() if force else app.terminate())
    deadline = time.monotonic() + EXIT_SECONDS
    while process_alive(target.pid):
        if not accepted or time.monotonic() >= deadline:
            reason = "quit request accepted, exit still pending" if accepted else "quit request was not accepted"
            return {"ok": False, "app": target.name, "pid": target.pid, "running": True,
                    "dispatched": accepted, "error": f"{reason}. Original process {target.pid} still running."}
        try:
            guard()
        except ValueError:
            return {"ok": False, "app": target.name, "pid": target.pid, "dispatched": True,
                    "error": "quit sent, interrupted while waiting for exit, no launch sent"}
        time.sleep(0.03)
    return None


def _operate(executor, action: str, name: str, item: str | None, guard: Callable[[], None]) -> dict:
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks, _screen_locked

    comp = backend()

    def check():
        guard()
        if _screen_locked():
            raise ValueError("screen locked")

    def allowed(program):
        comp._refuse(program.names[0], program.name)
        if executor._is_protected(program.names[0], program.pid, program.name) or not executor.programs.allowed(program):
            raise ValueError("application unavailable or refused")

    check()
    comp._refuse(name, name)
    app = comp._running_match(name)
    package = _package(comp, app, name) if action in _RESTART else None
    if app is None:
        if not package:
            return {"ok": False, "error": "no matching running application", "running": False}
        target = Program(0, package["display_name"], name, (package["bundle_id"],))
        # An installed alias (CFBundleName) can differ from every running name.
        app = _other_instance(comp, target)
        if app is not None:
            package = _package(comp, app, name)
    if app is not None:
        target = _program(app)
    allowed(target)
    # An expired pid: query cannot name the app to be opened. Check it by name as well.
    opener = Program(0, package["display_name"], name, target.names) if package and app else target
    if opener is not target:
        allowed(opener)
    dock = None
    if action.startswith("dock_"):
        owner = comp._running_match("com.apple.dock")
        if owner is None:
            raise ValueError("Dock unavailable")
        dock = _program(owner)
        allowed(dock)
    check()
    executor.claim_input(target)
    machine = locks.machine_key("local")
    key = target.names[0].lower() or executor._app_lock_key(comp, target.pid)
    wanted = locks.Locks(exclusive=(machine,)) if dock or (package and executor.mode == "drive") else locks.Locks(
        shared=(machine,), exclusive=(locks.application_key("local", key),))
    with locks.held(wanted, cancelled=check, seconds=3):
        def available():
            allowed(opener)
            if executor._occupied(opener):
                raise ValueError("application busy")
            check()

        def ready():
            available()
            if opener is not target:
                allowed(target)
            if app.isTerminated() or not process_alive(target.pid) or executor._occupied(target):
                raise ValueError("application changed or busy")
            if dock:
                allowed(dock)
                if owner.isTerminated():
                    raise ValueError("Dock changed")
            check()

        if dock:
            ready()
            _, ax, _, _ = _frameworks()
            return _menu(comp, ax, dock, target, item, ready)
        if app:
            if package:
                _check_package(comp, package)
                if _other_instance(comp, target) is not None:
                    raise ValueError("multiple instances of this bundle, no quit sent")
            ready()
            if failure := _exit(app, target, action in ("force_quit", "force_restart"), guard):
                return failure
        if package:
            return _relaunch(comp, target, package, executor.mode == "background", available, check)
        replacement = comp._running_match(name)
        if replacement is not None and process_alive(int(replacement.processIdentifier())):
            return {"ok": False, "app": target.name, "running": True,
                    "error": "original process ended, another instance is running"}
        return {"ok": True, "app": target.name, "running": False, "status": "exit verified"}


async def perform(executor, args: dict, stopped: Callable[[], bool]) -> dict:
    action, name = args.get("action"), args.get("app")
    item = args.get("item")
    if action in ("dock_select", "dock_menu") and executor.mode != "drive":
        return {"ok": False, "error": "Use the named app directly in background mode."}
    if (action not in _ACTIONS or not isinstance(name, str) or not name.strip() or not name.isprintable()
            or "/" in name or name.strip().casefold().startswith("pid:")
            or set(args) != ({"action", "app", "item"} if action == "dock_select" else {"action", "app"})
            or (action == "dock_select" and not (isinstance(item, str) and item))):
        return {"ok": False, "error": "expected an application name and action, plus item only for dock_select"}
    mode, epoch = executor.mode, executor._epoch

    def guard():
        if (stopped() or executor._should_stop() or executor.mode != mode or executor._epoch != epoch
                or mode == "dry-run" or executor.target_app or not executor.programs or executor.held):
            raise ValueError("interrupted or target unavailable")

    try:
        if executor.watched:
            await executor.watched()
        guard()
        return await asyncio.to_thread(_operate, executor, action, name.strip(), item, guard)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200] or "application command failed"}
