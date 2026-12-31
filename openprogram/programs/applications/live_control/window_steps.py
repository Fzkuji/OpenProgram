"""Short, window-bound Accessibility operations for a Mac voice session."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass
import logging
import math
import re
import secrets
import threading
import time
from typing import Any, Awaitable, Callable

from openprogram.programs.tools.computer_use.computer_use.routing import locks

_log = logging.getLogger(__name__)

from . import file_items, host, pointing, vision
from .commands import Command, Rejected
from .executor import _chord_string
from .frames import Frame, FrameSource
from .programs import Program
from .window_watch import Watch, Watches, same_geometry

# How long an application gets to draw what a line did before a target is looked up.
SETTLE_S = 0.12
_INPUT = frozenset({"click", "double", "move", "drag", "scroll", "type", "press", "wait"})
_loading = threading.Lock()
_REF = re.compile(r"[0-9a-f]{8,16}")


@dataclass(frozen=True)
class Target:
    pid: int
    window: int
    element: Any
    node: Any
    expires: float


def _action(node: Any) -> str:
    if "disabled" in node.flags:
        return ""
    if node.role in ("AXTextField", "AXSecureTextField", "AXSearchField", "AXTextArea", "AXComboBox"):
        return "fill" if "settable" in node.flags and not node.value else ""
    return "press" if "AXPress" in node.actions else ""


def _accessibility() -> Any:
    """The Accessibility framework, its lazy PyObjC symbols loaded by one thread before workers race on their first tree."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks

    with _loading:
        _, ax, _, _ = _frameworks()
        for name in ("AXValueGetType", "AXUIElementCopyMultipleAttributeValues", "AXUIElementCopyAttributeValue",
                     "AXUIElementCopyActionNames", "AXUIElementIsAttributeSettable", "AXUIElementCreateApplication",
                     "AXUIElementSetMessagingTimeout", "AXUIElementPerformAction", "AXUIElementSetAttributeValue"):
            getattr(ax, name, None)
    return ax


class WindowSteps:
    """References and input are scoped to the selected application and window."""

    def __init__(self, executor: Any, locator_model: Callable[[], str] | None = None) -> None:
        self.locator = vision.Locator(locator_model)
        self.executor = executor
        self.refs: OrderedDict[str, Target | file_items.Reference] = OrderedDict()
        self.generation = 0
        self.watches = Watches()
        self.available: Callable[[frozenset[str]], bool] | None = None
        self._worker_lock = threading.Lock()
        self._in_flight_workers: dict[tuple[int, int], set[threading.Event]] = {}

    def _has_in_flight(self, key: tuple[int, int]) -> bool:
        with self._worker_lock:
            return bool(self._in_flight_workers.get(key))

    def interrupt(self) -> None:
        self.generation += 1
        self.locator.interrupt()
        self.refs = OrderedDict((k, v) for k, v in self.refs.items() if isinstance(v, Target))
        self.watches.clear()

    async def next_picture(self, stopped: Callable[[], bool], watch: Watch | None = None):
        ex, epoch, generation = self.executor, self.executor._epoch, self.generation

        def interrupted() -> bool:
            return (stopped() or generation != self.generation or epoch != ex._epoch or ex.mode != "background"
                    or ex._should_stop() or bool(ex.target_app) or not ex.programs)

        return await self.watches.next_picture(self._operate, interrupted, watch)

    def _unavailable(self) -> dict[str, Any] | None:
        ex = self.executor
        if host.system() != "darwin" or ex.mode != "background" or ex.target_app or not ex.programs:
            return {"ok": False, "error": "requires unrestricted window selection in Mac background mode"}
        return None

    async def run(self, steps: list[dict[str, Any]], stopped: Callable[[], bool], *,
                  deliver_watch: Callable[[Watch], Awaitable[None]] | None = None) -> dict[str, Any]:
        """Read and follow windows, those of different applications at the same time."""
        ex = self.executor
        if unavailable := self._unavailable():
            return unavailable
        generation, epoch = self.generation, ex._epoch
        if ex.watched:
            await ex.watched()

        def check() -> None:
            if (generation != self.generation or epoch != ex._epoch or ex.mode != "background"
                    or ex._should_stop() or stopped()):
                raise ValueError("interrupted")

        async def one(step: dict[str, Any]) -> dict[str, Any]:
            try:
                check()
                seconds = step.get("seconds", 1)
                if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
                    raise ValueError("watch duration must be a positive number of seconds")
                result = await self._dispatch(step, None, check)
                if watch := result.pop("_watch", None):
                    if deliver_watch is not None:
                        self.watches.add(watch)
                        try:
                            await deliver_watch(watch)
                            check()
                        except BaseException:
                            if self.watches.items.get(watch.key) is watch:
                                self.watches.items.pop(watch.key).close()
                            raise
                        if watch.delivered is not None:
                            result["status"] = "watching"
                    else:
                        check()
                        self.watches.add(watch)
                return result
            except TimeoutError:
                return {"ok": False, "error": "window timed out; inspect before retrying"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)[:200] or "window unavailable"}

        results: list[dict[str, Any]] = [{} for _ in steps]
        groups: dict[str, list[int]] = {}
        for index, step in enumerate(steps):
            groups.setdefault(step["app"].strip().casefold(), []).append(index)

        async def run_group(group: list[int]) -> None:
            for index in group:
                results[index] = await one(steps[index])

        await asyncio.gather(*map(run_group, groups.values()))
        for result in results:
            if stopped() or self.generation != generation or ex._epoch != epoch:
                for row in results:
                    row.pop("_refs", None)
                return {"ok": False, "error": "interrupted"}
            for key, target in result.pop("_refs", {}).items():
                self.refs[key] = target
        while len(self.refs) > 256:
            self.refs.popitem(last=False)
        failures = [row["error"] for row in results if not row["ok"]]
        if failures:
            return {"ok": False, "error": failures[0], "results": results}
        return {"ok": True, "results": results}

    async def _dispatch(self, step: dict, target: Target | Watch | file_items.Transfer | None,
                        check: Callable[[], None]) -> dict:
        if isinstance(target, file_items.Transfer):
            # Once the OS accepts a copy it can outlive a short UI timeout. Do not report a false failure.
            return await asyncio.to_thread(self._operate, step, target, check)
        deadline = time.monotonic() + 4

        def active() -> None:
            check()
            if time.monotonic() >= deadline:
                raise ValueError("window timed out")
            if isinstance(target, Watch) and not self.watches.current(target):
                raise ValueError("watch ended")

        if isinstance(target, Watch):
            worker_done = threading.Event()
            key = target.key
            with self._worker_lock:
                self._in_flight_workers.setdefault(key, set()).add(worker_done)

            def _tracked_operate() -> dict:
                try:
                    return self._operate(step, target, active)
                finally:
                    with self._worker_lock:
                        worker_done.set()
                        workers = self._in_flight_workers.get(key)
                        if workers is not None:
                            workers.discard(worker_done)
                            if not workers:
                                self._in_flight_workers.pop(key, None)
                                target.busy = False

            result = await asyncio.wait_for(asyncio.to_thread(_tracked_operate), timeout=4)
        else:
            result = await asyncio.wait_for(asyncio.to_thread(self._operate, step, target, active), timeout=4)
        check()
        return result

    @staticmethod
    def parse(line: str) -> dict[str, Any]:
        """One line of a window as a step: with a reference of the last read, or as input."""
        words = pointing.words(line)
        verb, args = words[0].lower() if words else "", words[1:]
        if verb == "click" and len(args) == 1 and _REF.fullmatch(args[0]) and '"' not in line:
            return {"op": "press", "ref": args[0]}
        if verb == "fill" and len(args) == 2:
            return {"op": "fill", "ref": args[0], "text": args[1]}
        if verb in ("copy_into", "move_into") and len(args) == 2:
            return {"op": verb, "ref": args[0], "folder_ref": args[1]}
        cmd = pointing.parse_input(line)
        if isinstance(cmd, Rejected):
            raise ValueError(cmd.reason)
        if cmd is None or cmd.verb not in _INPUT or isinstance(cmd, Command) and "ref" in cmd.args:
            raise ValueError(f"{verb or 'this line'} does not work in a window; leave out app for it")
        return {"op": "input", "_input": cmd}

    async def _follow(self, app: str, window: int | None, check: Callable[[], None],
                      deliver_watch: Callable[[Watch], Awaitable[None]]) -> Watch:
        """The followed window of the app. One that is not followed yet is from now on."""
        known = [w for w in self.watches.items.values()
                 if w.matches_app(app) and window in (None, w.window) and self.watches.current(w)]
        if len(known) > 1:
            raise ValueError("several windows of this app are followed, give the window number: "
                             + ", ".join(str(w.window) for w in known))
        if not known:
            step = {"app": app, "op": "watch", **({"window": window} if window is not None else {})}
            watch = (await self._dispatch(step, None, check))["_watch"]
            self.watches.add(watch)
            known = [watch]
        if known[0].delivered is None:
            await deliver_watch(known[0])
            check()
        if known[0].delivered is None:
            raise ValueError(self.watches.blank_error(known[0].window) or "no picture of this window")
        return known[0]

    async def act(self, app: str, window: int | None, steps: list[dict[str, Any]], stopped: Callable[[], bool], *,
                  deliver_watch: Callable[[Watch], Awaitable[None]], source: FrameSource | None = None) -> dict[str, Any]:
        """Run the lines of one window in order until one fails. ``ran`` counts those that were carried out."""
        ex = self.executor
        if unavailable := self._unavailable():
            return {**unavailable, "ran": 0}
        generation, epoch = self.generation, ex._epoch
        shown = dict(source.windows if source else self.watches.sources())
        if ex.watched:
            await ex.watched()

        def check() -> None:
            if (generation != self.generation or epoch != ex._epoch or ex.mode != "background"
                    or ex._should_stop() or stopped()):
                raise ValueError("interrupted")

        out: dict[str, Any] = {"ok": True, "app": app, "ran": 0}
        watch = None
        try:
            check()
            watch = await self._follow(app, window, check, deliver_watch)
            out.update(app=watch.app, window=watch.window)
            if watch.busy or self._has_in_flight(watch.key):
                raise ValueError("an earlier input to this window has not ended, inspect the window; nothing sent")
            try:
                planned = watch.picture(shown.get(watch.window))
            except ValueError:
                planned = None
            out["_before"] = planned or watch.delivered
            watch.reset_view()
            touched: list[list[tuple[float, float]]] | None = None
            for step in steps:
                watch.busy = True  # the worker of the line before has ended it
                for key in ("control_after", "control_changed", "input_pixels", "destination_state", "locator"):
                    out.pop(key, None)
                result = await self._line(step, watch, planned, touched, check)
                touched = [*(touched or ()), *([points] if (points := result.get("input_pixels")) else ())]
                out.update({k: v for k, v in result.items() if k not in ("ok", "app", "window", "_refs")})
                out["ran"] += 1
        except TimeoutError:
            out.update(ok=False, error="window timed out; inspect before retrying")
        except Exception as exc:
            out.update(ok=False, error=str(exc)[:200] or "window unavailable")
        finally:
            if watch is not None:
                watch.reset_view()
                if not self._has_in_flight(watch.key):
                    watch.busy = False
        return out

    async def _line(self, step: dict[str, Any], watch: Watch, planned: Frame | None,
                    touched: list | None, check: Callable[[], None]) -> dict[str, Any]:
        def valid() -> bool:
            check()
            return self.watches.current(watch)

        if not valid():
            raise ValueError("watch ended")
        base = {**step, "app": f"pid:{watch.pid}", "window": watch.window}
        if step["op"] in ("copy_into", "move_into"):
            return await self._dispatch(base, file_items.Transfer.select(self.refs, base), check)
        if step["op"] != "input":
            target = self.refs.pop(step["ref"], None)
            if not isinstance(target, Target) or step["op"] != _action(target.node) or target.window != watch.window:
                raise ValueError("read this window again")
            return await self._dispatch(base, target, check)
        cmd, picture, locator = step["_input"], planned, ""
        if cmd.verb == "wait":
            until = time.monotonic() + cmd.args["ms"] / 1000
            while valid():
                if (left := until - time.monotonic()) <= 0:
                    return {}
                await asyncio.sleep(min(0.05, left))
            raise ValueError("watch ended")
        if isinstance(cmd, pointing.Named):
            if cmd.verb == "click" and not cmd.options and not cmd.terms[0][0]:
                # Prefer a unique, live AX button. Only a proven absence permits an image search.
                press = {"app": base["app"], "window": watch.window, "op": "press", "label": cmd.terms[0][1]}
                result = await self._dispatch(press, watch, check)
                if not result.get("_missing"):
                    return {**result, "locator": "accessibility"}
            if touched is not None or picture is None:
                # The picture the model saw is from before the lines above.
                for local in (True, False):
                    await asyncio.sleep(SETTLE_S)
                    picture = (await self._dispatch({"app": base["app"], "window": watch.window}, watch, check))["_frame"]
                    located = await self.locator.locate(cmd, picture, local=local, valid=valid)
                    if not isinstance(located, Rejected):
                        break
            else:
                located = await self.locator.locate(cmd, picture, valid=valid)
            if isinstance(located, Rejected):
                raise ValueError(located.reason)
            cmd, locator, touched = located.command, located.locator, None
        elif cmd.verb in ("click", "double", "move", "drag", "scroll") and picture is None:
            raise ValueError("window picture changed, inspect the latest picture; nothing sent")
        result = await self._dispatch({**base, "_input": cmd, "_picture": picture, "_touched": touched or ()}, watch, check)
        if points := pointing.input_pixels(cmd, picture, "pixels") if picture else ():
            result["input_pixels"] = points
        return {**result, **({"locator": locator} if locator else {})}

    def _operate(self, step: dict[str, Any], target: Target | Watch | file_items.Transfer | None,
                 check: Callable[[], None]) -> dict[str, Any]:
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _screen_locked

        check()
        if _screen_locked():
            raise ValueError("screen locked")
        comp, ex = backend(), self.executor
        # Multiple running instances can have the same display name. A watch already selected the process.
        app = comp.resolve_app(f"pid:{target.pid}" if isinstance(target, Watch) else step["app"], launch=False)
        pid, name, bundle = int(app.processIdentifier()), str(app.localizedName() or ""), str(app.bundleIdentifier() or "")
        if isinstance(target, Target) and target.pid != pid:
            assoc = getattr(comp, "associated_pids", None)
            raw_pids = assoc(app) if callable(assoc) else None
            allowed_pids = (
                {int(p) for p in raw_pids}
                if isinstance(raw_pids, (list, tuple, set)) and raw_pids
                else {pid}
            )
            if target.pid not in allowed_pids:
                raise ValueError("application changed")
            if (_screen_locked() or app.isTerminated() or ex._is_protected(bundle, pid, name)
                    or not ex.programs.allowed(Program(pid, name, f"pid:{pid}", (bundle,)))):
                raise ValueError("application unavailable or refused")
            app = comp.resolve_app(f"pid:{target.pid}", launch=False)
            pid, name, bundle = int(app.processIdentifier()), str(app.localizedName() or ""), str(app.bundleIdentifier() or "")
        if target and (target.pid != pid or isinstance(target, Watch) and (target.bundle != bundle or target.app != name)):
            raise ValueError("application changed")
        program = Program(pid, name, f"pid:{pid}", (bundle,))
        key = locks.application_key("local", ex._app_lock_key(comp, pid))
        command = step.get("_input") if isinstance(target, Watch) and step.get("op") == "input" else None
        exclusive = (key, "local:clipboard") if command and ex._uses_clipboard(command, set()) else (key,)
        wanted = locks.Locks(shared=(locks.machine_key("local"),), exclusive=exclusive)

        def allowed() -> None:
            check()
            if (_screen_locked() or app.isTerminated() or ex._is_protected(bundle, pid, name)
                    or not ex.programs.allowed(program)):
                raise ValueError("application unavailable or refused")
            check()

        def take_input() -> None:
            allowed()
            if isinstance(target, Watch) and not self.watches.current(target):
                raise ValueError("watch ended")
            ex.claim_input(program)
            if self.available is not None and not self.available(program.aliases):
                raise ValueError("application in use by another task")
            check()

        # A picture reads no input state and must not wait behind a held mouse button.
        capture = isinstance(target, Watch) and command is None and step.get("op") != "press"
        if capture and target.element is not None:
            # Recheck this window directly. Enumerating every Space for every frame can
            # otherwise take longer than an entire gesture in a different application.
            return {"_frame": target.capture(comp, target.element, allowed)}
        with nullcontext() if capture else locks.held(wanted, cancelled=check, seconds=2):
            allowed()
            ax = _accessibility()
            root = ax.AXUIElementCreateApplication(pid)
            ax.AXUIElementSetMessagingTimeout(root, 0.4)
            windows: dict[int, Any] = {}
            win_owners: dict[int, int] = {}
            if isinstance(target, (Watch, Target)):
                windows = {wid: win for win in comp._windows(root) if (wid := comp._ax_window_id(win))}
                win_owners = {wid: pid for wid in windows}
            else:
                assoc = getattr(comp, "associated_pids", None)
                raw_pids = assoc(app) if callable(assoc) else None
                pids = (
                    tuple(int(p) for p in raw_pids)
                    if isinstance(raw_pids, (list, tuple, set)) and raw_pids
                    else (pid,)
                )
                if len(pids) == 1:
                    windows = {wid: win for win in comp._windows(root) if (wid := comp._ax_window_id(win))}
                    win_owners = {wid: pid for wid in windows}
                else:
                    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import processes as mac_procs

                    raw_rows_fn = getattr(comp, "_window_rows", None)
                    raw_rows = raw_rows_fn() if callable(raw_rows_fn) else None
                    rows_by_id = (
                        {int(r.get("kCGWindowNumber", 0) or 0): r for r in raw_rows}
                        if isinstance(raw_rows, (list, tuple))
                        else {}
                    )
                    all_wins: dict[int, Any] = {}
                    all_owners: dict[int, int] = {}
                    for cur_pid in pids:
                        cur_root = root if cur_pid == pid else ax.AXUIElementCreateApplication(cur_pid)
                        if cur_pid != pid:
                            ax.AXUIElementSetMessagingTimeout(cur_root, 0.4)
                        for win in comp._windows(cur_root):
                            w_id = comp._ax_window_id(win)
                            if w_id and w_id not in all_wins:
                                all_wins[w_id] = win
                                all_owners[w_id] = cur_pid
                    real_wins = {
                        w_id: win for w_id, win in all_wins.items()
                        if w_id not in rows_by_id or mac_procs.is_real_window_row(rows_by_id[w_id])
                    }
                    windows = real_wins or all_wins
                    win_owners = {w_id: all_owners[w_id] for w_id in windows}
            wid = step.get("window", target.window if target else next(iter(windows), None))
            if type(wid) is not int or wid not in windows or (target and target.window != wid):
                raise ValueError("window unavailable")
            win = windows[wid]
            owner_pid = win_owners.get(wid, pid)
            owner_name, owner_bundle = name, bundle
            if owner_pid != pid:
                try:
                    owner_app = comp.resolve_app(f"pid:{owner_pid}", launch=False)
                    owner_name = str(owner_app.localizedName() or "")
                    owner_bundle = str(owner_app.bundleIdentifier() or "")
                except Exception as exc:
                    _log.debug("failed to resolve helper owner app pid=%s", owner_pid, exc_info=True)
                    raise ValueError("window owner unavailable") from exc
                if not owner_name and not owner_bundle:
                    raise ValueError("window owner unavailable")
            aliases = (name, bundle, f"pid:{pid}") if owner_pid != pid else ()
            if isinstance(target, file_items.Transfer):
                return {"app": owner_name, "window": wid, **target.apply(
                    comp, app, win, move=step["op"] == "move_into", allowed=take_input, check=check)}
            if isinstance(target, Watch) and step.get("op") != "press":
                if command:
                    frame = step["_picture"]
                    if command.verb in ("click", "double", "drag"):
                        # A background app can repaint without moving or changing its window number.
                        current = target.capture(comp, win, allowed)
                        if not same_geometry(frame, current) or pointing.target_changed(
                                frame, current, command, "pixels", step.get("_touched", ())):
                            raise ValueError("window target changed, inspect the new picture; nothing sent")
                    return self._input(comp, win, target, frame, command, take_input, ex._emit_cue,
                                       recheck=allowed, check=check)
                return {"_frame": target.capture(comp, win, allowed)}
            if step.get("op") == "watch":
                from .macos_capture import hidden_from_capture, read_refused_apps

                if hidden_from_capture(bundle, name, refused=read_refused_apps()) or (
                    owner_pid != pid and hidden_from_capture(owner_bundle, owner_name, refused=read_refused_apps())
                ):
                    raise ValueError("application unavailable for capture")
                allowed()
                return {"ok": True, "app": name, "window": wid, "status": "watch requested",
                        "_watch": Watch(owner_pid, wid, owner_name, owner_bundle,
                                        time.monotonic() + step.get("seconds", float("inf")),
                                        element=win, aliases=aliases)}
            if isinstance(target, Target):
                return {"app": owner_name, "window": wid, **self._apply(comp, win, target, step, take_input)}
            nodes: list[Any] = []
            handles: list[Any] = []
            complete = comp._walk([(win, 0)], nodes, handles, [160])
            allowed()
            if step.get("op") == "press":
                matches = [(node, handle) for node, handle in zip(nodes, handles)
                           if _action(node) == "press" and node.label.casefold() == step["label"].strip().casefold()]
                if complete and len(matches) == 1:
                    node, handle = matches[0]
                    button = Target(owner_pid, wid, handle, node, time.monotonic() + 45)
                    return {"app": owner_name, "window": wid, **self._apply(comp, win, button, step, take_input)}
                if matches:
                    raise ValueError("no unique accessible control, inspect the current window")
                return {"_missing": True}
            objects, refs = file_items.listing(comp, app, win, wid, nodes, handles)
            allowed()
            lines = []
            for node, element in zip(nodes, handles):
                action = _action(node)
                if not action and not (node.label or node.value):
                    continue
                prefix = ""
                if action:
                    ref = secrets.token_hex(4)
                    refs[ref] = Target(owner_pid, wid, element, node, time.monotonic() + 45)
                    prefix = f"{'click' if action == 'press' else action} {ref} "
                lines.append(prefix + node.body()[:180])
                if len(lines) >= 60:
                    complete = False
                    break
            return {"ok": True, "app": name, "window": wid, "complete": complete, "controls": lines,
                    **({"file_items": objects} if objects else {}),
                    "windows": [{"id": i, "title": str(comp._attr(w, "AXTitle") or "")[:80]}
                                for i, w in list(windows.items())[:10]], "_refs": refs}

    @staticmethod
    def _input(comp: Any, win: Any, target: Watch, frame: Frame, cmd: Command, allowed: Callable[[], None],
               cue: Callable | None = None, *, recheck: Callable[[], None] | None = None,
               check: Callable[[], None] = lambda: None) -> dict:
        """Use the same PID-targeted input primitives as LiveExecutor, without changing the desktop selection."""
        pid, wid = target.key
        args = cmd.args

        def point(suffix: str = "") -> tuple[float, float]:
            x, y = args["x" + suffix], args["y" + suffix]
            if not (0 <= x < frame.width and 0 <= y < frame.height):
                raise ValueError("point outside the watched window")
            return frame.to_screen_point(x, y)

        keyboard = cmd.verb in ("type", "press")
        if blocker := comp.background_blocker(pid, window_id=wid, needs_keyboard=keyboard):
            raise ValueError(str(blocker))
        if cmd.verb == "drag":
            start, end = point("1"), point("2")
        elif not keyboard:
            cursor = point()
        if not keyboard and tuple(comp._frame(win) or ()) != frame.screen_area:
            raise ValueError("window moved or resized, inspect again")
        if comp._ax_window_id(win) != wid:
            raise ValueError("window changed")
        if cmd.verb == "drag":
            allowed()
            if cue:
                cue(target.app, start, cmd.verb, wid)
            drop = file_items.observe_drag(comp, pid, wid, start, end)
            last_checked = 0.0

            def still_valid() -> None:
                nonlocal last_checked
                check()
                now = time.monotonic()
                if now - last_checked < 0.075:
                    return
                (recheck or allowed)()
                target.check_window(comp, win)
                if tuple(comp._frame(win) or ()) != frame.screen_area:
                    raise ValueError("window changed during drag")
                last_checked = now

            still_valid()
            comp.drag_points(pid, wid, start, end, check=still_valid)
            if cue:
                cue(target.app, end, cmd.verb, wid)
            destination = drop.observed() if drop else None
            return {"ok": True, "app": target.app, "window": wid, **pointing.drag_evidence({}, destination)}
        allowed()
        if not keyboard and cue is not None:
            cue(target.app, cursor, cmd.verb, wid)
        if cmd.verb == "type":
            comp.type_into(pid, args["text"], window_id=wid)
        elif cmd.verb == "press":
            comp.press_in(pid, _chord_string(args["keys"]), window_id=wid)
        elif cmd.verb == "move":
            comp.move_point(pid, wid, cursor)
        elif cmd.verb == "scroll":
            dx, dy = args["dx"], args["dy"]
            if abs(dy) >= abs(dx):
                direction, amount = ("down" if dy > 0 else "up"), abs(dy)
            else:
                direction, amount = ("right" if dx > 0 else "left"), abs(dx)
            comp.scroll_point(pid, wid, cursor, direction, amount, scale=frame.scale)
        else:
            comp.click_point(pid, wid, cursor, button=args.get("button", "left"),
                             count=2 if cmd.verb == "double" else args.get("count", 1))
        return {"ok": True, "app": target.app, "window": wid, "status": "input dispatched, verify the result"}

    @staticmethod
    def _apply(comp: Any, win: Any, target: Target, step: dict[str, Any],
               allowed: Callable[[], None]) -> dict[str, Any]:
        element = target.element
        current = comp.inspect_element(element)
        if (not current or current[0].role != target.node.role or current[0].subrole != target.node.subrole
                or current[0].label != target.node.label or current[0].value != target.node.value
                or current[0].flags != target.node.flags
                or comp._attr(element, "AXWindow") != win or time.monotonic() > target.expires
                or _action(current[0]) != step["op"]):
            raise ValueError("control changed; read again")
        allowed()
        if step["op"] == "press":
            if comp._perform(element, "AXPress") != 0:
                raise ValueError("press unconfirmed; inspect before retrying")
            result = {"ok": True, "status": "press dispatched, inspect the result before continuing"}
            # The same control often reflects the effect. Never turn a lost readback into a second press.
            try:
                time.sleep(0.08)
                allowed()
                updated = comp.inspect_element(element)
                if updated and comp._attr(element, "AXWindow") == win:
                    result["control_after"] = updated[0].body()[:180]
                    result["control_changed"] = updated[0].body() != target.node.body()
            except Exception:
                result["status"] = "press dispatched, read the window to verify"
            return result
        text = step.get("text")
        if not isinstance(text, str) or not 0 < len(text) <= 2000:
            raise ValueError("expected 1-2000 characters")
        if comp._attr(element, "AXValue") != "":
            raise ValueError("field is no longer empty")
        allowed()
        if comp._set(element, "AXValue", text) != 0 or comp._attr(element, "AXValue") != text:
            raise ValueError("fill unconfirmed; inspect before retrying")
        return {"ok": True, "status": "filled and verified"}
