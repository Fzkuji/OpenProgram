"""This computer's own windows and screen, through the platform backends in ``desktop/``.

It is offered for the connection method ``local``. It yields the target
``window`` where a backend exists (macOS, Linux on X11,
Windows): application windows read as a screenshot plus
an element tree, and operated by element or by pixel of the last
screenshot, in the background where the platform allows. While
``computer_use.whole_screen`` is on, it also yields the target ``screen``
from ``providers/screen/local.py``. Both run in this process, so there is no client to
share between them.

Approval is per application (``window <application>``); listing applications
asks nothing. A call holds this computer shared and its application alone,
except for steps the platform can only deliver with the real pointer or in
the foreground, which hold the whole computer.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import logging
import platform
import time
from typing import Any, Callable

_log = logging.getLogger(__name__)

from openprogram.host.machines import Machine
from openprogram.runtime.agent.tool_execution import ToolReturn

from ... import errors, trace
from ...routing import locks, registry
from ...actions import vocabulary
from ...contract import Approval, Call, Described, Provider, Row, Steps
from ...desktop.cross_platform.pictures import Picture
from ...desktop.cross_platform.tree import NO_CHANGES
from .. import unchanged
from ..screen import local as local_screen
from .platforms import _LINES, _NOTES, _backends, _base, normalized_app
from . import agents
from .agents import _Turn, _turn
from .answers import _Partial, _Run, _application, _clip_text, _coded, _failed, _images, _line, _named, _ran_out
from . import platforms


# Steps that act on the application, after which its new state is read.
ACTING = frozenset({
    "click", "type_text", "press_key", "set_value", "scroll", "drag", "perform_secondary_action", "select_text",
    "paste", "focus", "copy", "menu", "show_window", "hover", "wait", "open_file",
})
# Steps that read or record and return their own answer; each takes a call of its own.
_ALONE = frozenset({"find", "zoom", "start_audio_recording", "stop_audio_recording"})
_VISUAL_POINTER_ACTIONS = frozenset({"click", "hover", "scroll", "drag"})
_VISUAL_STEP_KEYS = frozenset({"target_description", "to_target_description", "ground_visual"})

_EXTRAS_EVERYWHERE = tuple(name for name in vocabulary.FAMILIES["window"].extras if name != "open_file")

_CAPABILITIES = frozenset({"pixels", "tree", "windows", "pointer", "hover", "keyboard", "background", "launch",
                           "audio"})


# How long a rule name is kept: one permission decision asks for it several times, some on the event loop.
_RULE_SECONDS = 5.0
# the application as the model named it -> (when it was read, the name rules give it and its further names)
_rule_names: dict[str, tuple[float, tuple[str, ...]]] = {}
_MAX_RULE_NAMES = 256

_BROWSER_APPS = frozenset(registry.BROWSER_APPS)
_EXTRA_BROWSER_NAMES = frozenset({
    "google-chrome-stable", "microsoft-edge-stable", "firefox-bin", "firefox-esr",
    "vivaldi-bin", "vivaldi-stable",
})
_OWN_APP_NAMES = frozenset({"openprogram", "openprogram dev", "ai.openprogram.desktop"})


def _app_candidates(*values: str) -> set[str]:
    """Normalized names, bundle ids and .app/.exe stems for matching browsers or refused apps."""
    found: set[str] = set()
    for raw in values:
        text = str(raw or "").strip()
        if not text:
            continue
        low = text.lower()
        found.add(low)
        found.add(normalized_app(text))
        if "/" in text or "\\" in text:
            tail = text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
            found.add(tail)
            for suffix in (".app", ".exe"):
                if tail.endswith(suffix):
                    found.add(tail[:-len(suffix)])
        else:
            for suffix in (".app", ".exe"):
                if low.endswith(suffix):
                    found.add(low[:-len(suffix)])
    return {item for item in found if item}


def _allow_any_app_enabled() -> bool:
    from openprogram.state.user import config as user_config
    try:
        settings = user_config.read_config_value("computer_use")
    except Exception:
        return True
    if not isinstance(settings, dict) or settings.get("allow_any_app") is None:
        return True
    return settings.get("allow_any_app") is True


def any_app_waived(*names: str) -> bool:
    """Whether ``computer_use.allow_any_app`` lets this application be operated without a question.

    A browser holds the user's sign-ins and is asked about in any case, and a
    refused application is never operated.
    """
    return _allow_any_app_enabled() and not _is_browser_app(*names) and not _is_refused_app(*names)


def _is_browser_app(*values: str) -> bool:
    candidates = _app_candidates(*values)
    for item in candidates:
        if item in _EXTRA_BROWSER_NAMES or registry.browser_name(item) in _BROWSER_APPS:
            return True
    try:
        from openprogram.programs._host import services
        svc = services.lookup("browser")
        catalog = getattr(getattr(svc, "extension", None), "catalog", None)
        browsers = getattr(catalog, "BROWSERS", ())
    except Exception:
        browsers = ()
    for browser in browsers:
        names = {browser.name.lower(), browser.label.lower(),
                 *(b.lower() for b in browser.bundles), *(p.lower() for p in browser.programs)}
        if candidates & names:
            return True
    return False


def _is_refused_app(*values: str) -> bool:
    candidates = _app_candidates(*values)
    try:
        guard = _base().RefusedApps(_OWN_APP_NAMES)
        return guard.hits(*candidates)
    except Exception:
        return False


class AppProvider(Provider):
    """Application windows of this computer, by element tree, through the platform backend."""

    family = "window"
    state_scope = "agent"

    def __init__(self, machine: Machine, conversation: str = "", system: str | None = None) -> None:
        self.machine = machine.id
        self.conversation = conversation
        self.system = system or platform.system()
        self.instance = machine.instance(conversation)
        self.capabilities = _CAPABILITIES | (frozenset({"clipboard"}) if self.system != "Linux" else frozenset())
        self._locked_exclusive: bool | None = None

    # -- what the model reads -------------------------------------------------

    def describe(self) -> Described:
        return Described(_LINES.get(self.system, _LINES["Linux"]), local_screen.needs(platforms._missing_grants(self.system)))

    def note(self) -> str:
        return _NOTES.get(self.system, _NOTES["Linux"])

    def extra_actions(self) -> tuple[str, ...]:
        if self.system == "Darwin":
            return (*_EXTRAS_EVERYWHERE, "open_file")
        return _EXTRAS_EVERYWHERE

    def opening(self, subject: dict) -> Steps:
        return [("get_state", {})] if _named(subject) else [("list_apps", {})]

    # -- operating ------------------------------------------------------------

    def _computer(self):
        return _backends().backend()

    def _claim(self, call: Call) -> Callable[[dict], tuple[str, str] | None]:
        def claim(window: dict) -> tuple[str, str] | None:
            from ...routing import registry
            return registry.claim(window, call.conversation)
        return claim

    def _key(self, computer, app: str) -> str:
        """The application however the model named it: the backend's identity for it, else the name."""
        key = ""
        resolve = getattr(computer, "app_key", None)
        if resolve is not None:
            try:
                key = str(resolve(app) or "")
            except Exception:
                key = ""
        return key.lower() or normalized_app(app)

    def _rule_name(self, app: str) -> str:
        """The application as rules name it: its own display name however the model named it (a bundle id, a
        path, a pid), else the name given. The backend's ``app_name`` matches exactly and does no slow or
        launching work, so approval, the saved rule and every later call get the same name."""
        return self._names(app)[0]

    def _names(self, app: str) -> tuple[str, ...]:
        """The name rules give the application, then its further names (the backend's ``app_names``), which deny
        and ask rules hold for as well."""
        given = normalized_app(app)
        now = time.monotonic()
        kept = _rule_names.get(given)
        if kept is not None and now - kept[0] < _RULE_SECONDS:
            return kept[1]
        name, further = "", ()
        try:
            computer = self._computer()
            resolve = getattr(computer, "app_name", None)
            name = str(resolve(str(app).strip()) or "") if resolve is not None else ""
            every = getattr(computer, "app_names", None)
            further = tuple(every(str(app).strip())) if every is not None else ()
        except Exception:
            _log.debug("the names of %r could not be read", app, exc_info=True)
        first = normalized_app(name) or given
        out = tuple(dict.fromkeys((first, *(also for also in map(normalized_app, further) if also))))
        if len(_rule_names) >= _MAX_RULE_NAMES:
            _rule_names.clear()
        _rule_names[given] = (now, out)
        return out

    @contextmanager
    def _kept(self, app: str):
        """The user's front application stays in front while the step runs; one that comes forward by itself
        (as it starts, or opens a window) hands the front straight back."""
        from openprogram.host._platform import front
        with front.kept(front.named(app) if app else None):
            yield

    @staticmethod
    def _note_window(call: Call, observation, *, whole: bool = True) -> None:
        """Publish only the identity reported by this read, never another cached window."""
        if observation is None:
            return
        try:
            wid, pid, app_name = observation.window_id, observation.pid, observation.app
            if (type(wid) is not int or wid <= 0 or type(pid) is not int or pid <= 0
                    or not isinstance(app_name, str) or not app_name.strip()):
                return
            from openprogram.host.resources.native_window import note_operated_window
            payload = {"window": {"window_id": wid, "pid": pid, "app_name": app_name,
                                  "window_title": observation.window_title}}
            if whole and isinstance(observation.image, bytes) and observation.image:
                payload["frame"] = observation.image
            note_operated_window(payload, session_id=call.conversation)
        except Exception:
            _log.debug("failed to record operated native window", exc_info=True)

    def list(self, kind: str, subject: dict, args: dict, call: Call) -> ToolReturn:
        base = _base()
        try:
            computer = self._computer()
            if kind == "apps":
                return ToolReturn(text=computer.list_apps())
            if kind == "windows":
                app = _named(subject) or _named(args)
                if not app:
                    raise errors.BadArgument("list_windows needs app: the application whose windows to list.")
                return ToolReturn(text=computer.list_windows(app))
        except base.ComputerUseError as exc:
            return _failed(exc)
        raise errors.NotSupported(f"{self.address()} has nothing to list as {kind}; it lists apps and windows.")

    def get_state(self, subject: dict, options: dict, call: Call) -> ToolReturn:
        app = _named(subject)
        if not app:
            raise errors.BadArgument("get_state needs app: the application to read (list_apps lists them).")
        include = str(options.get("include") or "all").lower()
        if include == "all" and not call.images:
            include = "tree"
        full = bool(options.get("full"))
        window, window_id = subject.get("window"), subject.get("window_id")
        base = _base()
        try:
            computer = self._computer()
            with self._kept(app), _turn(self._key(computer, app), app, call.agent) as turn:
                try:
                    observation = computer.get_state(call.agent, app, window=window, window_id=window_id, full=full,
                                                     as_diff=not full, include=include, claim=self._claim(call))
                except base.NotAnswering as exc:
                    # The busy screenshot only identifies the front window of the app.
                    if window not in (None, "") or window_id not in (None, "", 0):
                        raise
                    shot = getattr(computer, "busy_screenshot", None) if (include != "tree" and call.images) else None
                    observation = shot(call.agent, app, exc) if callable(shot) else None
                    if observation is None:
                        raise
                    trace.recovered("busy_screenshot")
                    self._note_window(call, observation)
                    return ToolReturn(text=observation.text, images=_images(observation, call))
                self._note_window(call, observation)
                self._look(computer, app, [], call, observation, whole=full or include == "screenshot")
                return ToolReturn(text=turn.state(observation.text), images=_images(observation, call))
        except base.ComputerUseError as exc:
            return _failed(exc)

    def act(self, subject: dict, steps: Steps, call: Call) -> ToolReturn:
        app = _application(subject, steps)
        if len(steps) == 1 and steps[0][0] in _ALONE:
            return self._alone(app, steps[0][0], steps[0][1], call)
        # The shape of the call as sent: [find, get_state] is two steps, and find cannot run among several.
        batch = len(steps) > 1
        state_options: dict = {}
        if len(steps) > 1 and steps[-1][0] == "get_state":
            state_options = dict(steps[-1][1])
            steps = steps[:-1]
        for number, (action, _step) in enumerate(steps, 1):
            if action not in ACTING:
                if not batch:
                    raise errors.NotSupported(f"{action} is not a step of {self.address()}.")
                raise errors.BadArgument(f"step {number}: {action} cannot run among several steps; steps are "
                                         f"{', '.join(sorted(ACTING))}, and a last get_state.")
        if not app:
            raise errors.BadArgument(f"{steps[0][0]} needs app: the application to operate "
                                     "(list_apps lists them).")
        base = _base()
        try:
            computer = self._computer()
            refusal = unchanged.refusal((call.agent, self._key(computer, app)), steps)
            if refusal is not None:
                return refusal
            with self._kept(app), _turn(self._key(computer, app), app, call.agent) as turn:
                return self._steps(computer, app, subject, steps, call, turn, state_options)
        except base.ComputerUseError as exc:
            return _failed(exc)
        finally:
            self._locked_exclusive = None

    def _alone(self, app: str, action: str, step: dict, call: Call) -> ToolReturn:
        if not app:
            raise errors.BadArgument(f"{action} needs app: the application (list_apps lists them).")
        base = _base()
        try:
            computer = self._computer()
            if action == "find":
                return self._find(computer, app, step, call)
            if action == "zoom":
                observation = computer.zoom(call.agent, app, step.get("x"), step.get("y"), step.get("width"),
                                            step.get("height"))
                self._note_window(call, observation, whole=False)
                return ToolReturn(text=observation.text, images=_images(observation, call))
            if action == "start_audio_recording":
                text = computer.start_audio(call.agent, app, step.get("max_duration"))
                return ToolReturn(text=text)
            clip = computer.stop_audio(call.agent, app)
            # Models that accept audio input hear the recording itself; others get the text.
            return ToolReturn(
                text=_clip_text(
                    clip,
                    transcribe=step.get("transcribe") is not False,
                    language=str(step.get("language") or "auto").strip() or "auto",
                ),
                audio=[] if clip.silent else [clip.data],
            )
        except base.ComputerUseError as exc:
            return _failed(exc)

    def _steps(self, computer, app: str, subject: dict, steps: Steps, call: Call, turn: _Turn,
               state_options: dict) -> ToolReturn:
        """The acting steps of one call, in order, then the state they left."""
        base = _base()
        batch = len(steps) > 1
        include = str(state_options.get("include") or ("all" if call.images else "tree")).lower()
        if include == "all" and not call.images:
            include = "tree"
        run = _Run(full=bool(state_options.get("full")))
        done: list[str] = []
        changed, failure, untouched, silent = False, None, False, False
        for number, (action, step) in enumerate(steps, 1):
            run.seen = None
            try:
                call.check()
                if number > 1 and not call.goes_on(action):
                    break
            except errors.Timeout:
                raise _ran_out(done, changed, number, action, "before") from None
            try:
                use_fg = (
                    not batch
                    and self.system == "Darwin"
                    and self._locked_exclusive is not False
                    and callable(getattr(computer, "needs_foreground", None))
                    and callable(getattr(computer, "act_in_foreground", None))
                    and computer.needs_foreground(call.agent, app, action, step)
                )
                summary = self._step(computer, app, subject, action, step, call, run, foreground=use_fg)
            except errors.OutcomeUnknown as exc:
                trace.fail_error(exc)
                return ToolReturn(text=exc.text(), is_error=True)
            except errors.Timeout:
                # Only wait(text) checks the deadline inside a step, and it sends nothing.
                raise _ran_out(done, changed, number, action, "during") from None
            except _Partial as part:
                # Part of the step acted: it is done as far as it went, never to be repeated.
                where = f"step {number} ({action}): " if batch else ""
                coded = _coded(part.exc)
                failure = (f"{coded.code}: " if coded is not None else "Error: ") + \
                    f"{where}the rest of the step failed: {part.exc}"
                done.append(f"{number}. {part.done}" if batch else part.done)
                changed = turn.acted = True
                silent = isinstance(part.exc, base.NotAnswering)
                break
            except base.StaleElement as exc:
                # Nothing of this step was sent. Read afresh rather than replay against another control.
                return self._gone(computer, app, subject, number, action, exc, done, changed, call, turn)
            except base.ComputerUseError as exc:
                where = f"step {number} ({action}): " if batch else ""
                coded = _coded(exc)
                failure = coded.code + ": " + where + str(exc) if coded is not None else f"Error: {where}{exc}"
                # Nothing reached the app: the failing step stopped before input and no step before it acted.
                untouched = isinstance(exc, base.NotDispatched) and not changed
                # A step that failed after its input may have been sent counts as acting.
                turn.acted = turn.acted or not isinstance(exc, base.NotDispatched)
                silent = isinstance(exc, base.NotAnswering)
                break
            changed = changed or not isinstance(summary, base.Report)
            turn.acted = turn.acted or changed
            done.append(f"{number}. {summary}" if batch else str(summary))
        if not changed:
            if failure:
                tally = [f"{len(done)} of {len(steps)} steps done."] if batch else []
                return ToolReturn(text="\n".join([*done, failure, *tally]), is_error=True,
                                  json_data={"action_dispatched": False} if untouched else None)
            return ToolReturn(text="\n".join(done))
        head = ("Done:\n" + "\n".join(done)) if batch else f"Done: {done[0]}."
        if failure:
            head += f"\n{failure} The steps after it did not run."
        if batch:
            head += f"\n{len(done)} of {len(steps)} steps done."
        if silent:
            # The app stopped answering between two steps: the error says so, and there is no state to read.
            return ToolReturn(text=head, is_error=True)
        try:
            if run.seen is not None and not failure and include != "screenshot":
                observation = run.seen
                if include == "all" and observation.image is None:
                    observation = computer.get_state(call.agent, app, include="screenshot",
                                                     claim=self._claim(call)).with_tree(observation)
            else:
                if failure or steps[len(done) - 1][0] != "wait":
                    # After a wait the time the caller named has passed already.
                    computer.settle(call.agent, app)
                observation = computer.get_state(call.agent, app, as_diff=not run.full, full=run.full,
                                                 include=include, claim=self._claim(call))
        except base.NotAnswering as exc:
            # The steps went out and the app is still carrying them out, so there is no state to return yet.
            unknown = errors.OutcomeUnknown(
                f"{exc.app} has not answered since ({exc.seconds:.0f} s): it is still carrying the last step out, "
                "so its state could not be read. Do not repeat the step; wait (action wait), then read it with "
                "get_state.")
            return ToolReturn(text=f"{head}\n\n{unknown.text()}", is_error=True)
        except base.ComputerUseError as exc:
            # The steps went out; what they left cannot be read (the app quit, the screen locked). They stay done.
            return ToolReturn(text=f"{head}\n\nIts state could not be read afterwards: {_line(exc)}",
                              is_error=bool(failure))
        self._note_window(call, observation)
        said = self._look(computer, app, steps[:len(done)], call, observation, whole=run.full)
        if said:
            head += f"\n{said}"
        return ToolReturn(text=turn.state(f"{head}\n\n{observation.text}"), images=_images(observation, call),
                          is_error=bool(failure))

    def _look(self, computer, app: str, steps: Steps, call: Call, observation, *, whole: bool) -> str:
        """What the result says when the steps changed nothing; ``whole`` when the state lists no changes."""
        image = observation.image
        return unchanged.look((call.agent, self._key(computer, app)), steps, Picture(image) if image else None,
                              window=observation.window_id,
                              tree_same=None if whole else NO_CHANGES in observation.text)

    def _gone(self, computer, app: str, subject: dict, number: int, action: str, exc: Exception, done: list[str],
              changed: bool, call: Call, turn: _Turn) -> ToolReturn:
        """``ELEMENT_GONE:`` with the current state, so the next step can pick the element afresh."""
        base = _base()
        gone = errors.ElementGone(f"{exc} Step {number} ({action}) and the steps after it did not run; the "
                                  "current state follows.")
        progress = "\n".join(done)
        try:
            observation = computer.get_state(call.agent, app, full=True, as_diff=False,
                                             include="all" if call.images else "tree", claim=self._claim(call))
        except base.ComputerUseError as failure:
            return ToolReturn(text=(f"{progress}\n" if progress else "") + f"{gone.text()}\nThe state could not be "
                                   f"read: {_line(failure)}", is_error=True,
                              json_data={"action_dispatched": changed})
        self._note_window(call, observation)
        text = (f"{progress}\n" if progress else "") + f"{gone.text()}\n\n{observation.text}"
        return ToolReturn(text=turn.state(text), images=_images(observation, call), is_error=True,
                          json_data={"status": "observation_required", "action_dispatched": changed,
                                     "next_step": number})

    def _window_state_for_agent(self, computer, agent: str, app: str):
        """Return the cached WindowState for ``(agent, app)``, or None if unavailable."""
        states = getattr(computer, "_states", None)
        if not isinstance(states, dict) or not states:
            return None
        resolve_app = getattr(computer, "resolve_app", None)
        if callable(resolve_app):
            try:
                app_obj = resolve_app(app, launch=False)
                pid = int(app_obj.processIdentifier())
                found = states.get((agent, pid))
                if found is not None:
                    return found
            except Exception:
                _log.debug("resolving cached window state by pid failed for %r", app, exc_info=True)
        matches = [val for key, val in states.items() if isinstance(key, tuple) and key and key[0] == agent]
        if len(matches) == 1:
            return matches[0]
        wanted = normalized_app(app)
        for candidate in matches:
            if normalized_app(str(getattr(candidate, "window_title", "") or "")) == wanted:
                return candidate
        return matches[-1] if matches else None

    def _unique_ax_element(self, computer, agent: str, app: str, description: str) -> int | None:
        """Return a unique exact AX element index when the tree is populated and unambiguous."""
        needle = " ".join(str(description or "").split()).lower()
        if not needle:
            return None
        state = self._window_state_for_agent(computer, agent, app)
        if state is None or getattr(state, "sparse", False):
            return None
        nodes = getattr(state, "nodes", None) or []
        if not nodes:
            return None
        matches: list[int] = []
        for node in nodes:
            fields = (
                getattr(node, "label", "") or "",
                getattr(node, "value", "") or "",
                getattr(node, "placeholder", "") or "",
            )
            if any(" ".join(str(f).split()).lower() == needle for f in fields if f):
                idx = getattr(node, "index", None)
                if idx is not None:
                    matches.append(idx)
                    if len(matches) > 1:
                        return None
        return matches[0] if len(matches) == 1 else None

    def _capture_for_grounding(self, computer, app: str, subject: dict, call: Call):
        """Capture a window screenshot and its DPI-aware coordinate metadata."""
        from ... import vision_grounding

        base = _base()
        observation = computer.get_state(
            call.agent,
            app,
            window=subject.get("window"),
            window_id=subject.get("window_id"),
            include="screenshot",
            claim=self._claim(call),
        )
        self._note_window(call, observation)
        if not observation.image:
            raise base.NotDispatched(
                "Vision grounding requires a screenshot of the window, but none could be captured "
                "(the window may be minimized or Screen Recording permission may be missing)."
            )
        state = self._window_state_for_agent(computer, call.agent, app)
        size = getattr(state, "size", None) if state is not None else None
        origin = getattr(state, "origin", (0.0, 0.0)) if state is not None else (0.0, 0.0)
        scale = float(getattr(state, "scale", 1.0) or 1.0) if state is not None else 1.0
        dpi_scale = float(getattr(state, "dpi_scale", 0.0) or 0.0) if state is not None else 0.0
        logical_w = float(size[0]) if isinstance(size, (tuple, list)) and len(size) == 2 and size[0] > 0 else None
        logical_h = float(size[1]) if isinstance(size, (tuple, list)) and len(size) == 2 and size[1] > 0 else None
        if dpi_scale <= 0:
            backing_fn = getattr(computer, "_backing_scale", None)
            if callable(backing_fn) and logical_w and logical_h:
                try:
                    dpi_scale = float(backing_fn((origin[0], origin[1], logical_w, logical_h)))
                except Exception:
                    dpi_scale = max(1.0, scale)
            else:
                dpi_scale = max(1.0, scale)
        meta = vision_grounding.ScreenshotMeta.from_image(
            observation.image,
            logical_width=logical_w,
            logical_height=logical_h,
            origin=(float(origin[0]), float(origin[1])),
            dpi_scale=dpi_scale,
            capture_scale=scale,
        )
        return observation.image, meta

    def _find(self, computer, app: str, step: dict, call: Call) -> ToolReturn:
        base = _base()
        query_text = str(step.get("text") or "").strip()
        query_role = str(step.get("role") or "").strip()
        target_desc = str(step.get("target_description") or "").strip()
        ground_visual = bool(step.get("ground_visual"))

        if ground_visual:
            desc = target_desc or query_text
            if not desc:
                raise base.BadArgument("find with ground_visual=True requires target_description or text")
            from ... import vision_grounding

            image, meta = self._capture_for_grounding(computer, app, {}, call)
            try:
                res = vision_grounding.ground_visual(image, desc, meta=meta, context_hint=f"app={app} action=find")
            except vision_grounding.GroundingError as exc:
                raise base.NotDispatched(str(exc)) from None
            return ToolReturn(
                text=f"1 visual match:\n{res.format_match(desc)}\nAct with x={res.x}, y={res.y}.",
                json_data={"vision_grounding": res.to_dict()},
            )

        lookup_text = query_text or target_desc
        prefix = ""
        try:
            text = computer.find(call.agent, app, lookup_text, query_role)
        except base.NotDispatched as exc:
            if (isinstance(exc, (base.BadArgument, base.PermissionMissing, base.NotAnswering))
                    or "get_state" not in str(exc).lower()):
                raise
            observation = computer.get_state(call.agent, app, full=True, as_diff=False, include="tree",
                                             claim=self._claim(call), launch=False)
            trace.recovered("auto_read")
            text = computer.find(call.agent, app, lookup_text, query_role)
            prefix = observation.text + "\n\n"
        self._note_window(call, getattr(text, "window", None))

        no_ax_match = "no element of the last tree matches" in str(text).lower()
        if no_ax_match and lookup_text:
            from ... import vision_grounding

            if target_desc or vision_grounding.auto_fallback_enabled():
                try:
                    image, meta = self._capture_for_grounding(computer, app, {}, call)
                    res = vision_grounding.ground_visual(
                        image,
                        target_desc or lookup_text,
                        meta=meta,
                        context_hint=f"app={app} action=find",
                    )
                    return ToolReturn(
                        text=(
                            f"{prefix}no element of the last tree matches, but vision grounding located it:\n"
                            f"{res.format_match(target_desc or lookup_text)}\n"
                            f"Act with x={res.x}, y={res.y}."
                        ),
                        json_data={"vision_grounding": res.to_dict()},
                    )
                except vision_grounding.GroundingError as exc:
                    if target_desc:
                        raise base.NotDispatched(str(exc)) from None
        return ToolReturn(text=prefix + text)

    def _step(self, computer, app: str, subject: dict, action: str, step: dict, call: Call, run: _Run, *,
              foreground: bool = False):
        """One step, with what the backend lacks built from what it has."""
        base = _base()
        args = {**step, "app": app}
        if action == "wait" and str(step.get("text") or "").strip():
            return self._wait_for(computer, app, step, call, run)
        if action == "type_text" and (step.get("clear") or step.get("submit")):
            return self._type(computer, app, args, call)
        if action == "show_window":
            args.setdefault("window", subject.get("window"))
            args.setdefault("window_id", subject.get("window_id"))

        ground_notes: list[str] = []
        target_desc = str(step.get("target_description") or "").strip()
        to_target_desc = str(step.get("to_target_description") or "").strip()
        ground_visual = bool(step.get("ground_visual"))
        fallback_target_after_ax = False

        if action in _VISUAL_POINTER_ACTIONS and (ground_visual or target_desc or to_target_desc):
            if ground_visual and not target_desc and not to_target_desc:
                raise base.BadArgument("ground_visual=True requires target_description")
            from ... import vision_grounding

            captured: tuple[bytes, Any] | None = None

            def _ensure_capture():
                nonlocal captured
                if captured is None:
                    captured = self._capture_for_grounding(computer, app, subject, call)
                return captured

            need_start = bool(target_desc) and (
                ground_visual or (args.get("element") is None and (args.get("x") is None or args.get("y") is None))
            )
            if not need_start and target_desc and args.get("element") is not None and not ground_visual:
                fallback_target_after_ax = True

            if need_start:
                ax_idx = None if ground_visual else self._unique_ax_element(computer, call.agent, app, target_desc)
                if ax_idx is not None:
                    args["element"] = ax_idx
                else:
                    image, meta = _ensure_capture()
                    try:
                        res = vision_grounding.ground_visual(
                            image, target_desc, meta=meta, context_hint=f"app={app} action={action}"
                        )
                    except vision_grounding.GroundingError as exc:
                        raise base.NotDispatched(str(exc)) from None
                    args.pop("element", None)
                    args["x"], args["y"] = res.x, res.y
                    ground_notes.append(res.format_match(target_desc))

            need_end = action == "drag" and bool(to_target_desc) and (
                ground_visual
                or (args.get("to_element") is None and (args.get("to_x") is None or args.get("to_y") is None))
            )
            if need_end:
                to_ax = None if ground_visual else self._unique_ax_element(computer, call.agent, app, to_target_desc)
                if to_ax is not None:
                    args["to_element"] = to_ax
                else:
                    image, meta = _ensure_capture()
                    try:
                        to_res = vision_grounding.ground_visual(
                            image, to_target_desc, meta=meta, context_hint=f"app={app} action=drag destination"
                        )
                    except vision_grounding.GroundingError as exc:
                        raise base.NotDispatched(str(exc)) from None
                    args.pop("to_element", None)
                    args["to_x"], args["to_y"] = to_res.x, to_res.y
                    ground_notes.append(f"destination: {to_res.format_match(to_target_desc)}")

        cleaned = {key: value for key, value in args.items() if key not in ("clear", "submit", *_VISUAL_STEP_KEYS)}
        try:
            summary = (
                computer.act_in_foreground(call.agent, action, cleaned)
                if foreground
                else computer.act(call.agent, action, cleaned)
            )
        except (base.BadArgument, base.PermissionMissing, base.NotAnswering):
            raise
        except (base.StaleElement, base.NotDispatched):
            if not fallback_target_after_ax:
                raise
            from ... import vision_grounding

            image, meta = self._capture_for_grounding(computer, app, subject, call)
            try:
                res = vision_grounding.ground_visual(
                    image, target_desc, meta=meta, context_hint=f"app={app} action={action}"
                )
            except vision_grounding.GroundingError as exc:
                raise base.NotDispatched(str(exc)) from None
            cleaned.pop("element", None)
            cleaned["x"], cleaned["y"] = res.x, res.y
            ground_notes.append(res.format_match(target_desc))
            summary = (
                computer.act_in_foreground(call.agent, action, cleaned)
                if foreground
                else computer.act(call.agent, action, cleaned)
            )
        if ground_notes and not isinstance(summary, base.Report):
            return f"{summary} [{'; '.join(ground_notes)}]"
        return summary

    def _type(self, computer, app: str, args: dict, call: Call) -> str:
        """type_text with clear (the field emptied first) and submit (Return pressed after)."""
        base = _base()
        text = str(args.get("text") or "")
        element = args.get("element")
        parts: list[str] = []

        def then(action: str, step: dict) -> str:
            # A later part that fails still follows parts that acted, and the call must say those went in.
            try:
                return computer.act(call.agent, action, {"app": app, **step})
            except base.StaleElement:
                raise
            except base.ComputerUseError as exc:
                if not parts:
                    raise
                raise _Partial("; ".join(parts), exc) from exc

        if args.get("clear"):
            cleared = False
            if element is not None:
                try:
                    then("set_value", {"element": element, "value": ""})
                    cleared = True
                except (base.StaleElement, base.NotAnswering):
                    raise
                except base.ComputerUseError:
                    # A field without a settable value is emptied with the keyboard instead.
                    cleared = False
            if not cleared:
                select_all = "super+a" if self.system == "Darwin" else "ctrl+a"
                then("press_key", {"key": select_all, **({"element": element} if element is not None else {})})
                then("press_key", {"key": "BackSpace"})
            parts.append("cleared the field")
        if text:
            typed = then("type_text", {"text": text, **({"element": element} if element is not None else {})})
            parts.append(str(typed))
        if args.get("submit"):
            then("press_key", {"key": "Return"})
            parts.append("pressed Return")
        if not parts:
            raise base.BadArgument("text is required")
        return "; ".join(parts)

    def _wait_for(self, computer, app: str, step: dict, call: Call, run: _Run) -> str:
        """wait(text): until the window shows ``text``, up to ``seconds`` (10 when not given), reading included.

        The first look gets a second at least, however short the wait; a further one starts only while half the
        time of the last one is left, as a look cut shorter would show less of the window than that one.
        """
        base = _base()
        seconds = base.seconds_arg(step.get("seconds") if step.get("seconds") not in (None, "") else
                                   base.MAX_HOLD_SECONDS)
        wanted = " ".join(str(step["text"]).split()).lower()
        deadline = time.monotonic() + seconds
        # Each look replaces the tree the next diff is taken against, so the state after the steps is read whole.
        run.full = True
        while True:
            call.check()
            began = time.monotonic()
            try:
                with base.read_limit(max(1.0, deadline - began)):
                    run.seen = self._look_for(wanted, computer, app, call)
            except base.NotAnswering:
                if deadline - time.monotonic() < 1.0:
                    raise
                time.sleep(0.5)
                continue
            if wanted in " ".join(run.seen.text.split()).lower():
                return f"waited until {step['text']!r} showed"
            now = time.monotonic()
            spare = deadline - now - (now - began) / 2
            if spare <= 0:
                return f"waited {seconds:g}s; {step['text']!r} did not show"
            time.sleep(min(0.5, spare))

    def _look_for(self, wanted: str, computer, app: str, call: Call):
        """One look of wait(text): the window's tree, with the text of its screenshot where the tree holds little."""
        base = _base()
        observation = computer.get_state(call.agent, app, full=True, as_diff=False, include="tree",
                                         claim=self._claim(call))
        self._note_window(call, observation)
        if observation.sparse and wanted not in " ".join(observation.text.split()).lower():
            # A window with little tree lists the text of its screenshot, read only with a screenshot; on
            # any other window a screenshot adds no text, so it is not taken.
            try:
                shot = computer.get_state(call.agent, app, include="screenshot", claim=self._claim(call))
                self._note_window(call, shot)
                return shot.with_tree(observation)
            except base.ComputerUseError:
                pass  # no screenshot now (a minimized window, a missing grant, no time); the next look tries again
        return observation

    # -- permission -----------------------------------------------------------

    def _any_app_allowed(self, app: str, name: str = "") -> bool:
        """Whether ``computer_use.allow_any_app`` waives per-application prompting for ``app``."""
        if self.machine != "local" or self.family != "window":
            return False
        if not _allow_any_app_enabled():
            return False
        from openprogram.runtime.agent.turns.request import get_turn_request
        from openprogram.runtime.permissions import identity
        request = get_turn_request()
        if request is None:
            return False
        if getattr(request, "authority_tier", None) != "owner":
            return False
        if identity.unattended(request) or identity.outside_text(request):
            return False
        try:
            key = self._key(self._computer(), app)
        except Exception:
            key = ""
        return any_app_waived(app, name, key)

    def approval(self, subject: dict, steps: Steps) -> Approval | None:
        if steps and all(action == "list_apps" for action, _ in steps):
            return None
        app = _application(subject, steps, strict=False)
        name, *others = self._names(app) if app else ("",)
        asked = Approval(f"computer_use controls {name or 'an application'}", f"window {name}" if name else None,
                         tuple(f"window {other}" for other in others) if name else ())
        if name and self._any_app_allowed(app, name):
            return Approval(shown=None, rule=asked.rule, also=asked.also)
        return asked

    def authority(self, steps: Steps, code: bool) -> str:
        return "process.exec"

    def system_access(self, subject: dict, steps: Steps, code: bool) -> str | None:
        if not code and steps and all(action == "list_apps" for action, _ in steps):
            return None
        return "computer_use:desktop"

    def lock(self, subject: dict, steps: Steps) -> locks.Locks:
        self._locked_exclusive = False
        if steps and all(action in vocabulary.LISTS for action, _ in steps):
            return locks.Locks()
        machine = locks.machine_key(self.instance)
        if any(self._needs_machine(action, step) for action, step in steps):
            self._locked_exclusive = True
            return locks.Locks(exclusive=(machine,))
        app = _application(subject, steps, strict=False)
        if self.system == "Darwin" and app and self._needs_macos_foreground(app, steps):
            self._locked_exclusive = True
            return locks.Locks(exclusive=(machine,))
        exclusive: list[str] = []
        if app:
            try:
                key = self._key(self._computer(), app)
            except Exception:
                key = normalized_app(app)
            exclusive.append(locks.application_key(self.instance, key))
        if self.system == "Darwin" and any(action in ("paste", "copy") for action, _ in steps):
            exclusive.append(f"{self.machine}:clipboard")
        return locks.Locks(shared=(machine,), exclusive=tuple(exclusive))

    def _needs_macos_foreground(self, app: str, steps: Steps) -> bool:
        """Whether a single macOS step will briefly use foreground delivery (decided before taking locks)."""
        acting = steps[:-1] if len(steps) > 1 and steps[-1][0] == "get_state" else steps
        if len(acting) != 1:
            return False
        action, step = acting[0]
        try:
            computer = self._computer()
        except Exception:
            _log.debug("cannot inspect macOS backend for foreground lock decision", exc_info=True)
            return False
        check = getattr(computer, "needs_foreground", None)
        if not callable(check):
            return False
        try:
            return bool(check(self.conversation, app, action, step))
        except Exception:
            _log.debug("foreground lock check failed; staying in background mode", exc_info=True)
            return False

    def _needs_machine(self, action: str, step: dict) -> bool:
        """Whether this platform may deliver the step with the real pointer or in the foreground.

        macOS posts every step to the application's process. Elsewhere the
        driver picks foreground delivery while the step runs, from what it
        meets there, so the lock, taken before, holds the machine for every
        action that has such a path. On X11, a click, scroll, key or text
        that AT-SPI cannot carry out goes through XTEST with the window in
        front; hover and drag always do. On Windows, windows that take only
        real input (Store apps, Chromium) get clicks, drags, keys and text
        through SendInput, shortcuts read the real keyboard state, paste
        outside an edit control sends ctrl+V, and focus can bring the window
        to the front (UI Automation's SetFocus activates it) before it gives
        the front back; scroll and hover are posted messages everywhere.
        """
        if self.system == "Darwin":
            return False
        if self.system == "Linux":
            return action in ("click", "scroll", "press_key", "type_text", "hover", "drag")
        return action in ("click", "drag", "press_key", "type_text", "paste", "focus")

    # -- showing --------------------------------------------------------------

    def resource(self, subject: dict) -> Row | None:
        app = _named(subject)
        if not app:
            return None
        return Row("desktop", app, str(subject.get("window") or ""))

    def close(self, call: Call) -> None:
        """Drop the window states, watched window and active audio stream this agent kept."""
        try:
            computer = self._computer()
        except Exception:
            return
        release_agent = getattr(computer, "release_agent", None)
        if callable(release_agent):
            release_agent(call.agent)
        held = getattr(computer, "_states", None)
        if isinstance(held, dict):
            # Other agents' reads write this dict while this agent ends: under the driver's lock where it has
            # one, and from a copy of its keys, which CPython takes without letting another thread in.
            with getattr(computer, "_lock", None) or nullcontext():
                for key in [key for key in list(held) if isinstance(key, tuple) and key and key[0] == call.agent]:
                    held.pop(key, None)
        agents.forget(call.agent)
        unchanged.forget(call.agent)


def providers(machine: Machine, conversation: str) -> list[Provider]:
    """This computer's application windows (``window``) where a backend exists."""
    return [AppProvider(machine, conversation)] if platforms.supported() else []


def screen_providers(machine: Machine, conversation: str) -> list[Provider]:
    """This computer's whole screen (``screen``), only while the owner has it on."""
    return local_screen.providers(machine, conversation) if registry.whole_screen() else []


registry.offer("local", providers)
registry.offer("local", screen_providers)


__all__ = ["ACTING", "AppProvider", "any_app_waived", "providers", "screen_providers"]
