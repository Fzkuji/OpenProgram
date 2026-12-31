"""``act`` and ``look``: how the voice model operates the screen or single windows, and sees them.

A call carries up to eight lines, which run one after another without the model. The first line that fails, an
interruption or a changed window stops the rest, and the result says how many ran.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import math
import time
from typing import TYPE_CHECKING, Any

from . import computer_status, host, mac_apps, pointing
from .commands import APP_ACTIONS, MUTATING, Command, Rejected, to_frame_pixels
from .executor import ExecResult
from .frames import Frame, FrameSource, pictures_differ
from .window_watch import Watch

if TYPE_CHECKING:
    from .realtime import LiveEvent, RealtimeLiveSession

MAX_LINES = 8
_PAGE_READS = frozenset({"tabs", "read", "find", "more"})
# The page's text that comes back with a step in it.
_PAGE_CHARS = 2000
_POINTED = ("click", "double", "move", "drag", "scroll")


def tools(mode: str) -> list[dict[str, Any]]:
    """The two tools of an operating mode. Windows are named one by one only in the background on a Mac."""
    mac = host.system() == "darwin"
    windows = mac and mode == "background"
    act = (
        f"Operate the computer. Up to {MAX_LINES} lines run in order without you, so send every step you already know in "
        "one call. The first line that fails stops the rest. The result says how many ran, and a new picture follows.\n"
        'TARGET is "visible label or short description", #ID, or X Y in the latest picture.\n'
        "click TARGET [right|middle] [xN] | double TARGET | drag TARGET TARGET | move X Y | scroll X Y DX DY (DY > 0 is "
        'down) | type "text" | press KEY or cmd+shift+s | hold KEY|mouse | release KEY|mouse|all | wait MS\n'
        'open "App"' + (' (in the background) | show "App" (in front) | quit|restart "App" | force_quit|force_restart '
                        '"App" (only if asked for)' if mac else "")
        + (' | dock_menu "App" | dock_select "App" "Item"' if mac and mode == "drive" else "") + "\n"
        'Built-in browser: page open|go "URL" | page tabs | page read [TAB] | page more | page find "text" | '
        'page click REF | page type REF "text" [submit] | page press KEY | page scroll up|down | '
        "page back|forward|reload | page close TAB"
    )
    fields: dict[str, Any] = {"lines": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_LINES}}
    see = "See the screen as it is now."
    options: dict[str, Any] = {}
    if windows:
        act += (
            "\nWith app the lines work in its window, even a covered one, while the user goes on elsewhere. Call act once "
            "for each app to work in several at a time. With the refs of look read also: click REF | "
            'fill REF "text" | copy_into FILE FOLDER | move_into FILE FOLDER'
        )
        fields.update(app={"type": "string"}, window={"type": "integer"})
        see += (
            " With apps: see their windows, even covered ones, and follow them until you look at the screen again. read "
            "adds controls and files with refs. notify wakes you when they next change."
        )
        options = {"apps": {"type": "array", "items": {"type": "string"}}, "window": {"type": "integer"},
                   "read": {"type": "boolean"}, "notify": {"type": "boolean"},
                   "seconds": {"type": "number", "description": "How long to follow, if the user named a time."}}
    return [
        {"type": "function", "name": "act", "description": act,
         "parameters": {"type": "object", "required": ["lines"], "properties": fields}},
        {"type": "function", "name": "look", "description": see,
         "parameters": {"type": "object", "properties": options}},
    ]


def shown_line(cmd: Command | pointing.Named) -> str:
    """The line as the user sees it. What is typed stays out of the history and the log."""
    if isinstance(cmd, pointing.Named):
        return cmd.line
    if "type" in (cmd.verb, cmd.args.get("op")):
        return "page type" if cmd.verb == "page" else "type"
    return cmd.raw


@dataclass
class _Batch:
    """What the lines of one call have in common."""

    source: FrameSource | None
    generation: int
    connection: int
    mode: str
    epoch: int
    # The picture the model planned on, and the one an earlier line led to on purpose.
    planned: Frame | None = None
    opened: bool = False
    # The contacts of the lines that ran, in pixels of ``planned``; None before the first.
    touched: list[list[tuple[float, float]]] | None = None
    # The line before can have opened a window, which takes the keys of the next one.
    unsettled: bool = False
    pages: list[str] = field(default_factory=list)


class Actions:
    def __init__(self, session: RealtimeLiveSession) -> None:
        self.rt = session

    def surface(self, call: LiveEvent) -> str:
        """The app whose window a call works in; "" for everything else, which has the session to itself."""
        app = call.arguments.get("app")
        if call.name != "act" or not isinstance(app, str) or not app.strip():
            return ""
        return next((f"pid:{w.pid}" for w in self.rt._windows.watches.items.values() if w.matches_app(app.strip())),
                    app.strip().casefold())

    async def act(self, args: dict[str, Any], source: FrameSource | None) -> dict[str, Any]:
        rt, lines = self.rt, args.get("lines")
        if rt.executor.mode == "dry-run":
            return {"ok": False, "ran": 0, "error": "Guide mode operates nothing"}
        if (not isinstance(lines, list) or not 0 < len(lines) <= MAX_LINES
                or any(not isinstance(line, str) or not line.strip() or "\n" in line for line in lines)):
            return {"ok": False, "ran": 0, "error": f"give 1 to {MAX_LINES} lines, each one step"}
        lines = [line.strip() for line in lines]
        # A model can fill a field it does not use with an empty value.
        app, window = args.get("app") or None, args.get("window") or None
        if app is None and window is None:
            return await self._on_screen(lines, source)
        if not isinstance(app, str) or not app.strip() or type(window or 0) is not int:
            return {"ok": False, "ran": 0, "error": "name the app, and its window by number"}
        return await self._in_window(app.strip(), window, lines, source)

    # -- the screen -------------------------------------------------------------

    async def _on_screen(self, lines: list[str], source: FrameSource | None) -> dict[str, Any]:
        rt, ex = self.rt, self.rt.executor
        commands = []
        for number, line in enumerate(lines, 1):
            cmd = pointing.parse_input(line)
            error = cmd.reason if isinstance(cmd, Rejected) else ""
            if cmd is None or isinstance(cmd, Command) and (
                    cmd.verb not in (*MUTATING, *APP_ACTIONS, "wait")
                    or any(isinstance(v, float) and not math.isfinite(v) for v in cmd.args.values())):
                error = "not a step"
            if error:
                return {"ok": False, "ran": 0, "line": number, "error": f"{error}. Nothing sent."}
            commands.append(cmd)
        batch = _Batch(source, rt._windows.generation, rt._conn_gen, ex.mode, ex._epoch)
        ran, out = 0, {}
        rt._emit("command.executing", active=True, command=shown_line(commands[0]))
        try:
            for cmd in commands:
                out = await self._step(cmd, batch, last=ran + 1 == len(commands))
                if not out["ok"]:
                    break
                ran += 1
        finally:
            rt._emit("command.executing", active=False, command=shown_line(commands[0]))
        if batch.pages:
            out["page"] = "\n\n".join(batch.pages)
        if not out["ok"]:
            out["line"] = ran + 1
            if ran and not out.get("view_sent") and not self._interrupted(batch):
                out["view_sent"] = await rt._fresh_view(batch.generation, batch.connection)
        elif batch.generation == rt._windows.generation:
            rt._end_request(forget=False)
            rt._dealt_with()
        return {**out, "ran": ran}

    def _interrupted(self, batch: _Batch) -> bool:
        rt, ex = self.rt, self.rt.executor
        return ex.mode != batch.mode or ex._epoch != batch.epoch or rt._interrupted(batch.generation, batch.connection)

    def _done(self, cmd: Command, res: ExecResult | None, *, ok: bool, error: str | None = None, line: str = "",
              verb: str = "", **data: Any) -> None:
        self.rt._emit("command.executed", command=line or shown_line(cmd), verb=verb or cmd.verb,
                      via=res.via if res else "none", ok=ok, error=error, **data)

    async def _relocate(self, latest: Frame) -> dict[str, Any]:
        rt = self.rt
        sent = bool(rt._loops and await rt._show_screen(latest.seq))
        where = rt._last_screen if sent and rt._last_screen else latest
        return {"ok": False, "dispatched": False, "view_sent": sent, "error": (
            f"View changed on {where.surface}. Nothing sent. Locate the target in the current picture.")}

    async def _step(self, cmd: Command | pointing.Named, batch: _Batch, *, last: bool) -> dict[str, Any]:
        """Run one line. A dispatch receipt is distinct from an observed result."""
        rt, ex = self.rt, self.rt.executor
        if batch.touched is not None and self._interrupted(batch):
            return {"ok": False, "error": "interrupted"}
        if isinstance(cmd, Command) and cmd.verb == "page":
            return await self._page(cmd, batch, last)
        if isinstance(cmd, Command) and cmd.verb in ("open", *APP_ACTIONS):
            return await self._app(cmd, batch, last)
        if isinstance(cmd, Command) and cmd.verb == "wait":
            await ex.execute(cmd, None)
            batch.touched = batch.touched or []  # what is waited for is not in the picture of before
            if self._interrupted(batch):
                return {"ok": False, "error": "interrupted"}
            sent = last and await rt._fresh_view(batch.generation, batch.connection, settle=False)
            return {"ok": True, "view_sent": sent}
        if rt._windows.watches or rt._window_view:
            if isinstance(cmd, pointing.Named) or cmd.verb != "release":
                return {"ok": False, "error": "The pictures show single windows. Name the app, or look at the screen first."}
        line, locator, scrolls = shown_line(cmd), "", isinstance(cmd, Command) and cmd.verb == "scroll" and last
        # A before/after observation belongs to this line, even while the first frame is in flight.
        before = await rt._picture() if scrolls else None
        named, changed = isinstance(cmd, pointing.Named), batch.touched is not None
        aims = named or cmd.verb in _POINTED and "ref" not in cmd.args
        current = rt._last_screen or rt.ring.newest()
        if batch.planned is None and current and aims:
            seen = batch.source if batch.source and batch.source.geometry else current.source
            batch.planned = current if seen.seq == current.seq else rt.ring.at(seen.seq)
            if not batch.planned or not seen.geometry == batch.planned.geometry == current.geometry:
                return await self._relocate(current)
        frame = batch.planned if aims else current
        if named:
            located = await self._locate(cmd, batch)
            if isinstance(located, dict):
                return located
            frame, cmd, locator = located
        if self._interrupted(batch):
            return {"ok": False, "dispatched": False, "error": "interrupted before dispatch"}
        if aims and "ref" not in cmd.args:
            aimed = await self._aim(cmd, frame, batch, check=bool(named or changed))
            if isinstance(aimed, dict):
                return aimed
            frame = aimed
        keys = cmd.verb in ("type", "press")
        if keys and batch.unsettled and ex.follows_windows:
            await rt._settled()  # the picture finds a window that has opened, and the keys do not go to the old one
        if keys and not ex.bind_direct_keys(cmd):
            if frame is None or not await asyncio.to_thread(ex.bind_visible_keys, cmd, frame):
                return {"ok": False, "error": "click the field, open the app or name the app first"}
        if rt._job_runs() and rt._app_available is None:
            return {"ok": False, "error": "task in progress: no coordinator is available for this input"}
        if self._interrupted(batch):
            return {"ok": False, "dispatched": False, "error": "interrupted before dispatch"}
        res = await ex.execute(cmd, frame)
        if res.ok:
            if cmd.verb == "release" and cmd.args["key"] == "all":
                batch.epoch += 1  # it ends every step that was begun before, this call goes on
            contacts = pointing.input_pixels(cmd, frame, ex.space) if frame else []
            batch.touched = [*(batch.touched or ()), *([contacts] if contacts else ())]
            batch.unsettled = cmd.verb in ("click", "double") or cmd.verb == "press" and len(cmd.args["keys"]) > 1
            if not self._interrupted(batch):
                # A disconnect can happen while waiting for the post-input picture.
                rt._pending_input = cmd.verb
        if self._interrupted(batch):
            # The executor can have completed a dispatch just as the user interrupted. Preserve its receipt, but never
            # send another action into the new turn.
            return {"ok": res.ok and last, "view_sent": False, **(
                {"status": "dispatched before interruption, inspect before continuing"} if res.ok else {}),
                **({} if res.ok and last else {"error": res.error or "interrupted"})}
        if not res.ok or not last:
            self._done(cmd, res, ok=res.ok, error=res.error, line=line, cursor=res.cursor, picture_seq=0)
            return {"ok": res.ok, **({"error": res.error} if res.error else {})}
        return await self._observe(cmd, res, batch, frame, before, line, locator)

    async def _locate(self, cmd: pointing.Named, batch: _Batch) -> dict[str, Any] | tuple[Frame, Command, str]:
        """The picture, the command with its position, and what found it."""
        rt, frame = self.rt, batch.planned
        space, find = rt.executor.space, rt._windows.locator.locate

        def valid() -> bool:
            return not self._interrupted(batch)

        if batch.touched is None:
            if frame is None:
                return {"ok": False, "error": "no screen picture yet, look first"}
            found = await find(cmd, frame, rt.elements, space, valid=valid)
        else:
            # The lines above changed the screen, and what they opened may still be on its way.
            for local in (True, False):
                frame = await self.rt._settled()
                if frame is None or not valid():
                    return {"ok": False, "dispatched": False, "error": "interrupted" if frame else "no picture of the screen"}
                if not batch.opened and batch.planned and frame.geometry != batch.planned.geometry:
                    return await self._relocate(frame)
                if rt.elements is not None:
                    await rt.elements.aget_prompt_elements(frame)
                found = await find(cmd, frame, rt.elements, space, local=local, valid=valid)
                if not isinstance(found, Rejected):
                    break
        if isinstance(found, Rejected):
            if valid():
                # A lookup failure is evidence of no dispatch. Do not store the user description or image.
                self._done(cmd, None, ok=False, error=found.reason, line="locate target", verb="locate", picture_seq=0)
            return {"ok": False, "dispatched": False, "error": found.reason}
        return frame, found.command, found.locator

    async def _aim(self, cmd: Command, frame: Frame | None, batch: _Batch, *, check: bool) -> dict[str, Any] | Frame | None:
        """The picture whose contact points are still those the model saw, or why the line is not sent."""
        rt, space = self.rt, self.rt.executor.space
        held = cmd.verb in ("click", "double", "drag")
        latest = None
        if rt._look is not None and frame and held and (
                check or time.monotonic() - frame.ts > rt._exec_frame_interval_s):
            latest = await rt._picture()
            if not latest or self._interrupted(batch):
                return {"ok": False, "error": "No current picture to check the target. Nothing sent."}
        latest = latest or rt.ring.newest()
        if rt._loops and rt._last_screen is None:
            return {"ok": False, "error": "no picture delivered yet, look first"}
        frame = frame or latest
        if frame is None:
            return None if cmd.verb == "scroll" else {"ok": False, "error": "no screen picture yet, look first"}
        if latest and latest.geometry != frame.geometry:
            return await self._relocate(latest)
        for suffix in ("1", "2") if cmd.verb == "drag" else ("",):
            x, y = to_frame_pixels(cmd.args["x" + suffix], cmd.args["y" + suffix], frame.width, frame.height, space)
            if not (0 <= x < frame.width and 0 <= y < frame.height):
                return {"ok": False, "error": "point outside the current picture, look again"}
        if not latest or not held:
            return frame
        touched = batch.touched or () if frame is batch.planned else ()
        if frame is not latest and await asyncio.to_thread(pointing.target_changed, frame, latest, cmd, space, touched):
            return await self._relocate(latest)
        current = rt.ring.newest()
        # A third picture may have arrived while the worker was comparing the first two.
        if (batch.touched is None and current and current.seq > latest.seq
                and (current.geometry != latest.geometry or current.jpeg != latest.jpeg)):
            return await self._relocate(current)
        return latest  # Measure the outcome from the last check, not from before inference.

    async def _observe(self, cmd: Command, res: ExecResult, batch: _Batch, frame: Frame | None, before: Frame | None,
                       line: str, locator: str) -> dict[str, Any]:
        """The new picture after the last line, and what it shows at the contact points."""
        rt, ex = self.rt, self.rt.executor
        if cmd.verb == "scroll":
            after, error = await self.rt._settled(), None
            if before is None or after is None:
                error = "the screen cannot be seen, so nobody knows whether it scrolled"
            elif not await asyncio.to_thread(pictures_differ, before.jpeg, after.jpeg):
                error = "nothing changed on the screen"
            sent = bool(after and rt._loops and not self._interrupted(batch) and await rt._show_screen(after.seq))
            self._done(cmd, res, ok=not error, error=error, line=line, cursor=res.cursor)
            return {"ok": not error, "view_sent": sent, **({"error": error} if error else {})}
        sent = await rt._fresh_view(batch.generation, batch.connection, settle=cmd.verb not in ("hold", "release"))
        if cmd.verb not in ("click", "double", "drag"):
            self._done(cmd, res, ok=True, line=line, cursor=res.cursor)
            return {"ok": True, "view_sent": sent, "status": (
                "input dispatched, verify the effect in the new picture" if sent else
                "input dispatched, effect unknown. Look before reporting completion.")}
        after = rt._last_screen if sent else None
        evidence = await asyncio.to_thread(pointing.outcome, frame, after, cmd, rt.elements, ex.space, res.cursor)
        if cmd.verb == "drag":
            evidence = pointing.drag_evidence(evidence, res.observed.get("destination_state"))
            if frame is not None:
                evidence["input_pixels"] = pointing.input_pixels(cmd, frame, ex.space)
        if self._interrupted(batch):
            return {"ok": True, "view_sent": False, "status": "Interrupted. Inspect before continuing."}
        note = evidence.get("status", "")
        if locator:
            evidence["locator"] = locator
            note = f"{note} Target location: {locator}."
        self._done(cmd, res, ok=True, line=line, cursor=res.cursor, picture_seq=after.seq if after else 0, result=note)
        return {"ok": True, "view_sent": sent, **evidence}

    async def _page(self, cmd: Command, batch: _Batch, last: bool) -> dict[str, Any]:
        rt, ex, op = self.rt, self.rt.executor, cmd.args["op"]
        reads = op in _PAGE_READS
        if op in ("click", "type", "press") and not (ex.pages and ex.pages._tab):
            return {"ok": False, "error": "read a tab first and use only its own references"}
        if not reads and rt._job_runs() and rt._app_available is None:
            return {"ok": False, "error": "task in progress: no coordinator is available for this input"}
        if self._interrupted(batch):
            return {"ok": False, "dispatched": False, "error": "interrupted before dispatch"}
        res = await ex.execute(cmd, None)
        text = res.observed.get("page", "")
        if reads:
            if (batch.generation != rt._windows.generation or batch.connection != rt._conn_gen or rt._reconnecting
                    or rt._closed or rt.killswitch.tripped or ex._should_stop()):
                return {"ok": False, "error": "interrupted"}
            self._done(cmd, res, ok=res.ok, error=res.error, verb="page_read")
            # Pages already paginates. Truncating a part here would skip text on the next page more.
            batch.pages.append(text)
            return {"ok": res.ok, **({"error": res.error} if res.error else {})}
        batch.touched = batch.touched or []
        if self._interrupted(batch):
            return {"ok": res.ok and last, "view_sent": False, **(
                {"status": "dispatched before interruption, inspect before continuing"} if res.ok and last
                else {"error": res.error or "interrupted"})}
        if res.ok:
            rt._pending_input = f"page {op}"
        self._done(cmd, res, ok=res.ok, error=res.error, verb="page_type" if op == "type" else "page", cursor=res.cursor)
        if not res.ok:
            return {"ok": False, "error": res.error}
        if not last:
            return {"ok": True}
        batch.pages.extend(filter(None, [text[:_PAGE_CHARS]]))
        sent = False if text else await rt._fresh_view(batch.generation, batch.connection)
        return {"ok": True, "status": "dispatched, verify with page read", "view_sent": sent}

    async def _app(self, cmd: Command, batch: _Batch, last: bool) -> dict[str, Any]:
        """Open, show, quit or restart an application."""
        rt, ex, show = self.rt, self.rt.executor, bool(cmd.args.get("foreground"))
        verb = "show" if show else cmd.verb
        if (show or cmd.verb != "open") and host.system() != "darwin":
            return {"ok": False, "error": f"{verb} is unavailable on this platform"}
        if rt._job_runs() and rt._app_available is None and cmd.verb == "open":
            return {"ok": False, "error": "task in progress: no coordinator is available for this input"}
        if self._interrupted(batch):
            return {"ok": False, "dispatched": False, "error": "interrupted before dispatch"}
        if cmd.verb == "open":
            res = await ex.execute(cmd, batch.planned)
            seen = res.observed
            error = res.error
            if show and res.ok and not (seen.get("active") and seen.get("visible")):
                error = "could not verify a visible foreground window"
            state = "visible in foreground" if show else computer_status.window_state(seen) if "active" in seen else ""
            row = {"ok": res.ok and not error, **{key: seen[key] for key in (
                "app", "active", "visible", "current_desktop_window", "unoccluded_for_paint", "blank_capture") if key in seen}}
        else:
            args = {"action": cmd.verb, **cmd.args}
            row = await mac_apps.perform(ex, args, lambda: self._interrupted(batch))
            res, error, state = ExecResult(ok=row["ok"], via="system"), row.get("error"), row.get("status", "")
            ex.task_over()
        if self._interrupted(batch):
            return {"ok": False, "error": error or "interrupted; check the window before retrying"}
        self._done(cmd, res, ok=row["ok"], error=error, verb=verb if cmd.verb == "open" else "app_action", result=state)
        if not row["ok"]:
            return {**row, "error": error or "application command failed"}
        rt._pending_input = verb
        batch.touched, batch.opened = batch.touched or [], True
        sent = last and await rt._fresh_view(batch.generation, batch.connection)
        return {**row, "view_sent": sent, **({"status": state} if state else {})}

    # -- single windows -----------------------------------------------------------

    def _stopped(self, reading: bool):
        rt, ex = self.rt, self.rt.executor
        generation, connection, mode = rt._windows.generation, rt._conn_gen, ex.mode
        return lambda: (rt._interrupted(generation, connection) or ex.mode != mode
                        or not reading and rt._job_runs() and rt._app_available is None)

    async def _in_window(self, app: str, window: int | None, lines: list[str], source: FrameSource | None) -> dict[str, Any]:
        rt, windows = self.rt, self.rt._windows
        steps = []
        for number, line in enumerate(lines, 1):
            try:
                steps.append(windows.parse(line))
            except ValueError as exc:
                return {"ok": False, "ran": 0, "line": number, "error": f"{exc}. Nothing sent."}
        if rt._job_runs() and rt._app_available is None:
            return {"ok": False, "ran": 0, "error": "task in progress: look at windows, or change that task"}
        generation, stopped = windows.generation, self._stopped(False)
        command = " · ".join([app, *(shown_line(step["_input"]) if step["op"] == "input" else
                                     "click" if step["op"] == "press" else step["op"] for step in steps)])
        verb = steps[-1]["_input"].verb if steps[-1]["op"] == "input" else steps[-1]["op"]
        rt._emit("command.executing", active=True, command=command)
        try:
            out = await windows.act(app, window, steps, stopped, source=source, deliver_watch=self._deliver(stopped))
            before, ran = out.pop("_before", None), out["ran"]
            if not out["ok"]:
                out.pop("status", None)
                out["line"] = ran + 1
            if ran and not stopped():
                rt._pending_input = f"window {verb}"
                for watch in windows.watches.items.values():
                    if watch.window == out["window"] and not watch.busy:
                        watch.reset_view()
            if not stopped():
                await rt._window_picture(pending=True)
                after = next((w.delivered for w in windows.watches.items.values() if w.window == out.get("window")), None)
                out["view_sent"] = after is not None
                if ran and out["ok"]:
                    out.update(await self._window_evidence(out, before, after))
        finally:
            rt._emit("command.executing", active=False, command=command)
        seen = out.get("destination_state") or out.get("effect", "")
        rt._emit("command.executed", command=command, verb="window", via="ax", ok=out["ok"], error=out.get("error"),
                 result=seen + (f" ({out['locator']})" if seen and out.get("locator") else ""))
        self._answered(generation)
        return out

    async def _window_evidence(self, out: dict[str, Any], before: Frame | None, after: Frame | None) -> dict[str, Any]:
        if out.get("control_changed"):
            return {"effect": "control_changed", "status": "Check control_after against the goal."}
        if "verified" in out or out.get("status", "").startswith("filled"):
            return {}
        points = out.get("input_pixels")
        info = await asyncio.to_thread(pointing.window_outcome, before, after, points)
        return pointing.drag_evidence(info, out.get("destination_state")) if points and len(points) == 2 else info

    def _answered(self, generation: int) -> None:
        rt = self.rt
        if not rt._speaking() and generation == rt._windows.generation:
            rt._end_request(forget=False)
            rt._dealt_with()

    def _deliver(self, stopped):
        async def deliver(watch: Watch) -> None:
            if not stopped():
                await self.rt._window_picture(only=watch)

        return deliver

    async def look(self, args: dict[str, Any]) -> dict[str, Any]:
        rt, windows, ex = self.rt, self.rt._windows, self.rt.executor
        apps = args.get("apps")
        if not apps:
            if ex.mode == "dry-run":
                return {"ok": False, "error": "Guide mode gets each new picture by itself"}
            windows.watches.clear()
            ex.task_over()
            sent = await rt._fresh_view(windows.generation, rt._conn_gen, settle=False)
            return {"ok": sent, "view_sent": sent, **({} if sent else {"error": "no new screen picture available"})}
        if (not isinstance(apps, list) or any(not isinstance(a, str) or not a.strip() for a in apps)
                or args.get("window") and len(apps) != 1):
            return {"ok": False, "error": "give app names, and a window number only with one app"}
        extra = {"window": args["window"]} if args.get("window") else {}
        follow = {**extra, **({"seconds": args["seconds"]} if args.get("seconds") else {})}
        steps = [{"op": "watch", "app": app, **follow} for app in apps]
        if args.get("read"):
            steps += [{"op": "read", "app": app, **extra} for app in apps]
        generation, stopped = windows.generation, self._stopped(True)
        command = "look · " + " · ".join(app[:50] for app in apps)
        rt._emit("command.executing", active=True, command=command)
        try:
            result = await windows.run(steps, stopped, deliver_watch=self._deliver(stopped))
            rows = result.get("results", [])
            if not stopped():
                watches = {w.window: w for w in windows.watches.items.values()}
                for row in rows[:len(apps)]:
                    watch = watches.get(row.get("window"))
                    row["view_sent"] = bool(watch and watch.delivered)
                    if not row["view_sent"] and (blank := windows.watches.blank_error(row.get("window", 0))):
                        row.update(ok=False, error=blank, status=blank)
                        result.update(ok=False, error=result.get("error", blank))
                    if row["ok"] and not row["view_sent"]:
                        row["status"] = "no picture yet"
                    if watch and args.get("notify") is True:
                        watch.notify = True
                for row, more in zip(rows, rows[len(apps):]):
                    row.update({key: more[key] for key in more if key not in ("ok", "app", "window")}
                               if more["ok"] else {"read_error": more["error"]})
                result["results"] = rows[:len(apps)]
        finally:
            rt._emit("command.executing", active=False, command=command)
        rt._emit("command.executed", command=command, verb="window", via="ax", ok=result["ok"], error=result.get("error"))
        self._answered(generation)
        return result


def drawing(line: str) -> str:
    """A line of ``show`` in the shared language: a mark goes by itself, and the rest stays until it is removed."""
    verb, _, rest = line.strip().partition(" ")
    return f"annotate {rest}" if verb.lower() == "mark" else f"overlay {line.strip()}"


SHOW = {
    "type": "function", "name": "show",
    "description": (
        "Draw on the screen for the user. One drawing per line; the same ID changes it in place, smoothly.\n"
        'mark X Y|#ID [W H] "label" (goes away by itself) | text ID center|X Y "words" | '
        'card ID center|X Y W H "body" [title="..."] | circle ID X Y R ["label"] | box ID X Y W H ["label"] | '
        'arrow ID X1 Y1 X2 Y2 ["label"] | pin ID X Y ["label"] | update ID key=value ... | remove ID | clear\n'
        "circle, box and pin take #ID of an element instead of a position. Keys: x y w h r x2 y2 size scale color bg "
        "opacity weight title text (inside) label (above)."
    ),
    "parameters": {"type": "object", "required": ["lines"], "properties": {
        "lines": {"type": "array", "items": {"type": "string"}, "minItems": 1}}},
}

