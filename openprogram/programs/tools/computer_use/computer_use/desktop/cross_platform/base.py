"""What every computer_use backend shares: its result types, its errors and
the small argument helpers, so the tool reads the same on each platform."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
import time
from typing import Iterator

from . import audio
from .tree import Node

MAX_TEXT_CHARS = 5000
MAX_COPY_CHARS = 20_000
MAX_HOLD_SECONDS = 10.0
HOVER_SECONDS = 0.8  # long enough for tooltips and hover menus to open
# A window whose tree has fewer elements than this shows little beyond its
# frame and title bar; its screenshot is read with OCR as well.
OCR_SPARSE_NODES = 12
KEEP_RECORDINGS = 20

INCLUDE = ("all", "tree", "screenshot")
TREE_NOT_READ = "Tree not read (include=screenshot); element indices are those of the last tree."


class ComputerUseError(RuntimeError):
    """An action that cannot run; the message is shown to the model."""


class NotDispatched(ComputerUseError):
    """An action stopped before any input reached the app: its target was not found or not reachable.

    The app is as it was, so the operation's outcome is known: nothing
    happened. Other errors may come after input was posted.
    """


class StaleElement(NotDispatched):
    """A previously observed control vanished; return a fresh observation."""


class BadArgument(NotDispatched):
    """A step whose arguments cannot be carried out as written: a missing or malformed value, a point outside
    the screenshot. Nothing was sent."""


class PermissionMissing(NotDispatched):
    """An operating-system grant the step needs is missing; the message names it and where to grant it."""


class NotAnswering(NotDispatched):
    """The application answered nothing for a while: it is busy, so nothing more was sent to it.

    An app that is carrying out a long step, or one that has stopped
    responding, leaves every request waiting. Its windows read as missing
    and a step sent now would run whenever it comes back.
    """

    def __init__(self, app: str, seconds: float) -> None:
        self.app, self.seconds = app, seconds
        super().__init__(
            f"{app} has not answered for {seconds:.0f} s: it is busy (still carrying out its last step, or not "
            "responding). Nothing was sent, and its windows are still open. Wait (action wait), then try again.")


class ReadOutOfTime(Exception):
    """The time set by ``read_limit`` is up."""


# When the read under way must be over (``time.monotonic``), or None outside ``read_limit``.
_read_until: ContextVar[float | None] = ContextVar("window_read_until", default=None)


@contextmanager
def read_limit(seconds: float):
    """The reads made here take at most ``seconds`` together, less when a limit around this one ends sooner."""
    until, outer = time.monotonic() + seconds, _read_until.get()
    token = _read_until.set(until if outer is None else min(until, outer))
    try:
        yield
    finally:
        _read_until.reset(token)


def read_time_left() -> float | None:
    """Seconds left to the read under way, or None when nothing limits it."""
    until = _read_until.get()
    return None if until is None else until - time.monotonic()


class Report(str):
    """An action result that read something and changed nothing, so no new state follows it."""

    # A window search reports text but can still identify the exact window it read.
    window: Observation | None = None

    @classmethod
    def for_window(cls, text: str, app: str, state) -> Report:
        report = cls(text)
        report.window = Observation.from_window(text, None, app, state)
        return report


@dataclass
class Observation:
    text: str
    image: bytes | None
    app: str
    # The tree shows little of the window, so only a read with a screenshot lists its text.
    sparse: bool = False
    window_id: int = 0
    pid: int = 0
    window_title: str = ""

    @classmethod
    def from_window(cls, text: str, image: bytes | None, app: str, state) -> Observation:
        """Copy the identity while the backend still holds its window lock."""
        return cls(text=text, image=image, app=app, window_id=state.window_id,
                   pid=state.pid, window_title=state.window_title)

    def with_tree(self, seen: Observation) -> Observation:
        """This screenshot with the tree of ``seen``, a read of the same window just before it."""
        head, mark, tree = seen.text.partition("Accessibility tree:")
        cut = [line for line in head.splitlines() if line.startswith("The tree was cut")]
        body = "\n".join([*cut, "", mark + tree] if cut else [mark + tree]) if mark else seen.text
        return replace(self, text=self.text.replace(TREE_NOT_READ, body))


@dataclass
class AudioClip:
    """A finished recording: the WAV on disk and what it holds."""
    app: str
    path: Path
    data: bytes
    seconds: float
    peak: float

    @property
    def silent(self) -> bool:
        return self.peak < audio.SILENCE_PEAK


# Set where the person was asked about each program, OpenProgram included (Live Control).
_own_windows: ContextVar[bool] = ContextVar("own_windows_operable", default=False)


@contextmanager
def own_windows_operable():
    """OpenProgram's own windows are an application like another for the calls made here."""
    token = _own_windows.set(True)
    try:
        yield
    finally:
        _own_windows.reset(token)


def own_windows_allowed() -> bool:
    """Whether a call made now may operate OpenProgram's own windows: in Bypass, which shows no approval cards, and
    in Live Control, in its own steps and in the turn that works for it."""
    from openprogram.runtime.agent.turns.request import get_turn_request
    return (_own_windows.get() or getattr(get_turn_request(), "permission_mode", None) == "bypass"
            or _for_live_control())


def _for_live_control() -> bool:
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions.identity import LIVE_CONTROL
    return getattr(get_turn_request(), "automation", None) == LIVE_CONTROL


def refused_names() -> set[str]:
    """The applications the owner has explicitly listed in ``computer_use.refused_apps``."""
    from openprogram.state.user.config import read_config
    listed = (read_config().get("computer_use") or {}).get("refused_apps")
    return {str(item).strip().lower() for item in listed} if isinstance(listed, list) else set()


class RefusedApps:
    """Which applications this call may not touch.

    The owner lists any in ``computer_use.refused_apps``. OpenProgram's own
    windows (``own``) are refused in a mode that shows approval cards, where
    the Agent could answer its own card (``own_windows_allowed``).
    """

    def __init__(self, own: frozenset[str], always: frozenset[str] = frozenset()) -> None:
        from openprogram.runtime.agent.turns.request import get_turn_request
        self.listed = refused_names()
        self.always = always
        self.own = own
        self.mode = getattr(get_turn_request(), "permission_mode", None)

    def _own(self, keys: set[str]) -> bool:
        if own_windows_allowed():
            return False
        if keys & self.own:
            return True
        if "ai.openprogram.desktop" in self.own:
            return any(key.startswith("ai.openprogram.") for key in keys)
        return False

    def hits(self, *names: str) -> bool:
        keys = {str(name).lower() for name in names if name}
        return bool(keys & self.always) or bool(keys & self.listed) or self._own(keys)

    def refuse(self, label: str, *names: str) -> None:
        """Raise the standard refusal if any of ``names`` is off limits."""
        from openprogram.runtime.permissions import refusal
        keys = {str(name).lower() for name in names if name}
        if keys & self.always or keys & self.listed:
            raise refusal.computer_use_refused_app(label)
        if self._own(keys):
            raise refusal.computer_use_own_window(self.mode or "this mode")


def claimed(claim, window: dict) -> tuple[str, str] | None:
    """The target that operates this window's content itself, with what it says of it, or None.

    ``claim`` is what the caller passed for this read (``registry.claim``
    over the targets set up now: how a call names the target, and what it says); ``window`` describes the window: ``app``,
    ``bundle``, ``pid``, ``title``, ``window_id`` and, where the platform
    reports it, ``url``.
    """
    if claim is None:
        return None
    try:
        found = claim(window)
    except Exception:
        return None
    return found if found else None


def claim_line(found: tuple[str, str]) -> str:
    """What a read says of content it left out because another target operates it."""
    target, said = found
    return (f"Its content ({said}) is left out of this tree; the window's own controls stay here. "
            f"Call computer_use({target}) for that content.")


def check_cancelled() -> None:
    try:
        from openprogram.runtime.conversation.run_control import check_cancelled as check
    except ImportError:
        return
    check()


def save_recording(app: str, data: bytes) -> Path:
    """Write a recording under the state directory, keeping the newest KEEP_RECORDINGS."""
    from openprogram.state.paths import get_state_dir

    folder = get_state_dir() / "computer-use" / "audio"
    folder.mkdir(parents=True, exist_ok=True)
    stem = "".join(c if c.isalnum() else "-" for c in app).strip("-").lower() or "app"
    path = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{stem}.wav"
    suffix = 1
    while path.exists():
        suffix += 1
        path = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{stem}-{suffix}.wav"
    path.write_bytes(data)
    for old in sorted(folder.glob("*.wav"), key=lambda p: p.stat().st_mtime)[:-KEEP_RECORDINGS]:
        old.unlink(missing_ok=True)
    return path


def window_node_count(nodes: list[Node]) -> int:
    """Elements of the window itself: the first walk, up to the next top-level node."""
    return next((i for i, node in enumerate(nodes[1:], 1) if node.depth == 0), len(nodes))


def seconds_arg(value, name: str = "seconds") -> float:
    try:
        seconds = float(value or 0)
    except (TypeError, ValueError) as exc:
        raise BadArgument(f"{name} must be a number of seconds") from exc
    if not 0 <= seconds <= MAX_HOLD_SECONDS:
        raise BadArgument(f"{name} must be between 0 and {MAX_HOLD_SECONDS:g} seconds")
    return seconds


def waited(args: dict) -> str:
    """Let time pass, then report what changed (a download, an animation, a reply). Called outside the driver's
    lock, which every session shares, whatever app it works in."""
    rest = seconds_arg(args.get("seconds")) or 1.0
    deadline = time.monotonic() + rest
    while time.monotonic() < deadline:
        check_cancelled()
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    return f"waited {rest:g}s"


def glide(start: tuple[float, float], end: tuple[float, float], seconds: float) -> Iterator[tuple[float, float]]:
    """Points on the way, placed by the time that has passed: a slow step makes the next one longer, not the way."""
    began = time.monotonic()
    while (done := (time.monotonic() - began) / seconds if seconds > 0 else 1.0) < 1.0:
        yield start[0] + (end[0] - start[0]) * done, start[1] + (end[1] - start[1]) * done
        time.sleep(0.008)
    yield end


def menu_key(title: str) -> str:
    """Menu titles compare case-insensitively and without a trailing ellipsis."""
    title = " ".join(str(title).split()).lower()
    for tail in ("…", "..."):
        if title.endswith(tail):
            title = title[: -len(tail)].rstrip()
    return title


def click_words(button: str, count: int) -> str:
    verb = {"left": "clicked", "right": "right-clicked", "middle": "middle-clicked"}[button]
    if count == 1:
        return verb
    if button == "left":
        return {2: "double-clicked", 3: "triple-clicked"}[count]
    return f"{verb} {count} times"


def find_text(value: str, text: str, prefix: str = "", suffix: str = "") -> int | None:
    """Index of the first ``text`` in ``value`` preceded by ``prefix`` and followed by ``suffix``."""
    start = value.find(text)
    while start != -1:
        before = value[max(0, start - len(prefix)):start]
        after = value[start + len(text):start + len(text) + len(suffix)]
        if (not prefix or before == prefix) and (not suffix or after == suffix):
            return start
        start = value.find(text, start + 1)
    return None


def scroll_args(args: dict) -> tuple[str, float, float]:
    """``(direction, pages, pixels)`` of a scroll step, checked."""
    direction = str(args.get("direction") or "down").lower()
    direction = {"u": "up", "d": "down", "l": "left", "r": "right"}.get(direction, direction)
    if direction not in ("up", "down", "left", "right"):
        raise BadArgument("direction must be up, down, left or right")
    try:
        pages = float(args.get("pages") or 1)
    except (TypeError, ValueError) as exc:
        raise BadArgument("pages must be a number between 0 and 20") from exc
    if not 0 < pages <= 20:
        raise BadArgument("pages must be between 0 and 20")
    try:
        pixels = float(args.get("pixels") or 0)
    except (TypeError, ValueError) as exc:
        raise BadArgument("pixels must be a number") from exc
    if not 0 <= pixels <= 20_000:
        raise BadArgument("pixels must be between 0 and 20000")
    return direction, pages, pixels


def click_args(args: dict) -> tuple[str, int]:
    """``(button, count)`` of a click step, checked."""
    button = str(args.get("mouse_button") or "left").lower()
    button = {"l": "left", "r": "right", "m": "middle"}.get(button, button)
    if button not in ("left", "right", "middle"):
        raise BadArgument("mouse_button must be left, right or middle")
    try:
        count = int(args.get("click_count") or 1)
    except (TypeError, ValueError) as exc:
        raise BadArgument("click_count must be 1, 2 or 3") from exc
    if not 1 <= count <= 3:
        raise BadArgument("click_count must be 1, 2 or 3")
    return button, count


def menu_path(args: dict) -> list[str]:
    path = args.get("menu_path")
    if isinstance(path, str):
        path = [part for part in (p.strip() for p in path.replace("›", ">").split(">")) if part]
    return [str(p) for p in (path or [])]
