"""Routines: work that was done once, written down so that it can be repeated.

A routine is a Skill of the user below ``routines/<slug>/SKILL.md``. Its body
has a fixed set of sections, so that a form, a command and the agent change
the same file:

* the title and one line about what it does;
* ``## Inputs``: what differs from run to run, each with an optional default;
* ``## Steps``: what is done, in order. ``{name}`` stands for an input;
* ``## Checks``: how to see that a run worked;
* ``## Corrections from the user``: rules that win over the steps;
* ``## Running it``: the same few sentences in every routine, for a reader
  that knows nothing else about routines.

Any other section a person adds is kept. :func:`parse` and :func:`render` are
each other's inverse for such a body; ``Routine.unread`` holds the lines of a
file that this form cannot show, and a change of the parts is then refused in
favour of a change of the text.

A schedule is one Scheduler task, named by the front matter key
``routine-task``. The task's text holds the inputs of the scheduled runs.
The file that is shared is the SKILL.md without the schedule.

A change of the text keeps the text before it, so that the last change can be
taken back (:func:`restore`). It lies below ``routines/.previous/``, outside
the routine's own folder, whose files the agent is told about.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

from openprogram.host._platform.filesystem import deep_directory, remove_tree, replace_file
from openprogram.host._platform.locking import advisory_lock
from openprogram.host._platform.language import tr
from openprogram.state.files.frontmatter import dump_frontmatter, parse_frontmatter

from . import loader

ROOT = "routines"
#: How the name of a shared routine's file ends.
FILE_SUFFIX = ".routine.md"
#: The longest file an import reads.
MAX_FILE_BYTES = 256 * 1024
#: The most inputs, steps, checks and corrections, each, that are saved.
MAX_ITEMS = 200

INPUTS_HEADING = "## Inputs"
STEPS_HEADING = "## Steps"
CHECKS_HEADING = "## Checks"
CORRECTIONS_HEADING = "## Corrections from the user"
RUNNING_HEADING = "## Running it"

_PRECEDENCE = "Where a correction and a step disagree, follow the correction."
_RUNNING = (
    "Take each input from the request, and its default where the request names none. An input with neither is asked "
    "for before the first step; when nobody is there to answer, as in a scheduled run, stop and say which one is "
    "missing.",
    "Do the steps in order. A step can hold a list of actions for computer_use, given as its `actions` with "
    "type=\"browser\": it stops at the first element that is not on the page and returns the page as it is.",
    "When a step no longer fits, say which step it is and what is there instead, reach the same result another way "
    "and go on with the next step. Stop and ask where that would mean guessing at something that cannot be undone.",
    "At the end go through the checks and say for each one whether it holds. When a step was done differently and "
    "the new way will hold next time, offer to update this routine with save_routine.",
)

#: The front matter keys that belong to this computer and leave a shared file.
_SCHEDULE_KEYS = ("routine-task", "routine-schedule")
#: What a shared file's front matter brings along. Other keys act where no form
#: shows them: ``aliases`` answers for another skill's name, ``allowed-tools``
#: changes a turn's tools.
_SHARED_KEYS = ("version", "author", "license", "category")
_PREVIOUS = ".previous"
#: Names Windows keeps for devices; a folder of such a name cannot be opened by every program there.
_DEVICE_NAMES = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)")
_DESCRIPTION_PREFIX = "Saved routine. "

_INPUT_LINE = re.compile(r"^- `([^`]+)`(?: \(default `([^`]*)`\))?:?\s*(.*)$")
_STEP_LINE = re.compile(r"^(\d+)\. (.*)$")
_INPUT_NAME = re.compile(r"[^\W\d][\w-]{0,39}", re.UNICODE)


class RoutineError(ValueError):
    """What a person or an agent is told when a routine cannot be read, saved or run.

    ``zh`` is the same for the pages in Chinese.
    """

    def __init__(self, message: str, code: str = "invalid", zh: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.zh = zh or message


@dataclass
class Input:
    """What differs from run to run. Without a default a run has to name it."""

    name: str
    description: str = ""
    default: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "description": self.description, "default": self.default}


@dataclass
class Routine:
    title: str
    description: str = ""
    inputs: list[Input] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)
    #: Sections a person added, as written.
    other: str = ""
    #: Lines of the file that have no place in the fields above.
    unread: list[str] = field(default_factory=list)

    @property
    def slug(self) -> str:
        return slug(self.title)

    @property
    def name(self) -> str:
        return skill_name(self.title)


# --- names ------------------------------------------------------------------

def slug(name: str) -> str:
    """The routine's directory name: lowercase words joined by hyphens."""
    text = re.sub(r"[^\w]+", "-", unicodedata.normalize("NFC", name or "").strip().lower(), flags=re.UNICODE)
    text = text.strip("-_")[:64].strip("-_")
    return f"{text}-routine" if _DEVICE_NAMES.fullmatch(text) else text


def skill_name(name: str) -> str:
    return f"{ROOT}/{slug(name)}"


def _leaf(name: str) -> str:
    """The directory name in what a person or an agent calls a routine.

    A folder that somebody made by hand can have a name :func:`slug` would change.
    """
    text = one_line(name).removeprefix("/").removeprefix(f"{ROOT}/").rstrip("/")
    leaf = slug(text)
    if text != leaf and re.fullmatch(r"\w[\w .-]*", text) and not _file(leaf).is_file() and _file(text).is_file():
        return text
    return leaf


def folder(leaf: str) -> Path:
    return loader.user_dir() / ROOT / leaf


def routine_path(name: str) -> Path:
    return folder(slug(name)) / "SKILL.md"


def _file(leaf: str) -> Path:
    """The routine's file, past MAX_PATH too."""
    return deep_directory(loader.user_dir()) / ROOT / leaf / "SKILL.md"


# --- the text ---------------------------------------------------------------

def one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def _clean(items: Any) -> list[str]:
    if isinstance(items, str):
        items = [items]
    return [str(item).strip() for item in (items or []) if str(item or "").strip()]


def _indent(marker: str, text: str) -> str:
    """A list item: its first line after ``marker``, the others indented under it."""
    first, *rest = text.splitlines() or [""]
    return "\n".join([marker + first, *(" " * len(marker) + line if line.strip() else "" for line in rest)])


def _input_line(item: Input) -> str:
    default = f" (default `{item.default}`)" if item.default else ""
    return f"- `{item.name}`{default}: {item.description}".rstrip()


def _running() -> list[str]:
    return ["", RUNNING_HEADING, "", *(f"- {line}" for line in _RUNNING)]


def render(routine: Routine) -> str:
    """The body of the routine's SKILL.md."""
    lines = [f"# {routine.title}", "", routine.description]
    if routine.inputs:
        lines += ["", INPUTS_HEADING, "", *(_input_line(item) for item in routine.inputs)]
    lines += ["", STEPS_HEADING, ""]
    lines += [_indent(f"{number}. ", step) for number, step in enumerate(routine.steps, 1)]
    if routine.checks:
        lines += ["", CHECKS_HEADING, "", *(_indent("- ", item) for item in routine.checks)]
    if routine.corrections:
        lines += ["", CORRECTIONS_HEADING, "", *(_indent("- ", item) for item in routine.corrections), "", _PRECEDENCE]
    if routine.other.strip():
        lines += ["", routine.other.strip("\n")]
    lines += _running()
    return "\n".join(lines) + "\n"


def _items(lines: list[str], marker: re.Pattern[str] | None, unread: list[str]) -> list[str]:
    """The items of a section: ``marker`` for numbered ones, ``- `` otherwise."""
    found: list[list[str]] = []
    width = 2
    for line in lines:
        match = marker.match(line) if marker else None
        if match:
            width = len(match.group(1)) + 2
            found.append([match.group(2)])
        elif marker is None and line.startswith("- "):
            found.append([line[2:]])
        elif not line.strip():
            if found:
                found[-1].append("")
        elif found and line[:1] == " ":
            # A file written by hand can indent by fewer spaces.
            found[-1].append(line[min(len(line) - len(line.lstrip(" ")), width):])
        else:
            unread.append(line.strip())
    return [text for item in found if (text := "\n".join(item).strip())]


def parse(body: str, *, title: str = "") -> Routine:
    """The routine a SKILL.md body describes; ``title`` names one that has no heading."""
    head: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    fence = ""
    for line in body.replace("\r\n", "\n").split("\n"):
        # What belongs to a list item is indented, a fence in it too: one that is
        # left open there ends with the item.
        mark = re.match(r"(`{3,}|~{3,})", line)
        if mark and (not fence or line.startswith(fence)):
            fence = "" if fence else mark.group(1)
        if not fence and line.startswith("## "):
            sections.append((line.strip(), []))
        else:
            (sections[-1][1] if sections else head).append(line.rstrip())

    routine = Routine(title=title)
    about = []
    for line in head:
        if line.startswith("# ") and not about and routine.title == title:
            routine.title = one_line(line[2:]) or title
        elif line.strip():
            about.append(line.strip())
    routine.description = one_line(" ".join(about))

    other: list[str] = []
    seen: set[str] = set()
    for heading, lines in sections:
        first, unread = heading not in seen, routine.unread
        seen.add(heading)
        if heading == INPUTS_HEADING and first:
            for line in lines:
                match = _INPUT_LINE.match(line)
                if match:
                    routine.inputs.append(Input(match.group(1).strip(), match.group(3).strip(), match.group(2) or ""))
                elif line.strip():
                    unread.append(line.strip())
        elif heading == STEPS_HEADING and first:
            routine.steps = _items(lines, _STEP_LINE, unread)
        elif heading == CHECKS_HEADING and first:
            routine.checks = _items(lines, None, unread)
        elif heading == CORRECTIONS_HEADING and first:
            routine.corrections = _items([line for line in lines if line.strip() != _PRECEDENCE], None, unread)
        elif heading == RUNNING_HEADING and first:
            # The same in every routine: written anew from this version's text.
            continue
        else:
            other += ["", heading, *lines]
    routine.other = "\n".join(other).strip("\n")
    return routine


def _input(raw: Any) -> Input:
    if isinstance(raw, Input):
        raw = raw.to_dict()
    if isinstance(raw, str):
        raw = {"name": raw}
    if not isinstance(raw, Mapping):
        raise RoutineError("An input has a name, a description and an optional default.",
                           zh="输入包含名称、说明和可选的默认值。")
    name = re.sub(r"\s+", "_", str(raw.get("name") or "").strip())
    if not _INPUT_NAME.fullmatch(name):
        raise RoutineError(f"{raw.get('name') or ''!r} is no name for an input: use letters, digits, _ and -, at most "
                           "40, beginning with a letter.",
                           zh=f"{raw.get('name') or ''!r} 不能作为输入的名称：只用文字、数字、_ 和 -，最多 40 个字符，以文字开头。")
    default = raw.get("default")
    default = "" if default is None else one_line(default).replace("`", "'")
    return Input(name, one_line(raw.get("description")), default)


def checked(routine: Routine) -> Routine:
    """``routine`` with every part cleaned, or the :class:`RoutineError` that says what is missing."""
    title = one_line(routine.title)
    if not slug(title):
        raise RoutineError("The name must contain letters or digits.", zh="名称必须包含文字或数字。")
    # A line that begins with # would be read back as a heading.
    description = one_line(routine.description).lstrip("# ")
    if not description:
        raise RoutineError("Say in one line what the routine does.", zh="请用一行说明这个 routine 做什么。")
    steps = _clean(routine.steps)
    if not steps:
        raise RoutineError("A routine needs at least one step.", zh="Routine 至少需要一个步骤。")
    inputs = [_input(item) for item in routine.inputs or []]
    names = [item.name.casefold() for item in inputs]
    double = next((name for name in names if names.count(name) > 1), "")
    if double:
        raise RoutineError(f"Two inputs are called {double}.", zh=f"有两个输入都叫 {double}。")
    found = replace(routine, title=title, description=description, steps=steps, inputs=inputs,
                    checks=_clean(routine.checks), corrections=_clean(routine.corrections))
    if max(map(len, (found.inputs, found.steps, found.checks, found.corrections))) > MAX_ITEMS:
        raise RoutineError(f"A routine has at most {MAX_ITEMS} inputs, steps, checks and corrections each.",
                           zh=f"每个 routine 的输入、步骤、检查和修正各最多 {MAX_ITEMS} 条。")
    return found


# --- the files --------------------------------------------------------------

@dataclass
class Saved:
    """A routine on this computer: its parts, the whole text and what the text's file says besides."""

    leaf: str
    routine: Routine
    front: dict[str, Any]
    text: str

    @property
    def name(self) -> str:
        return f"{ROOT}/{self.leaf}"

    @property
    def path(self) -> Path:
        return folder(self.leaf) / "SKILL.md"

    @property
    def sha256(self) -> str:
        return loader.text_sha256(self.text)

    @property
    def task_id(self) -> str:
        return str(self.front.get("routine-task") or "")


def _described(text: str, leaf: str) -> tuple[Routine, dict[str, Any]]:
    front, body = parse_frontmatter(text.removeprefix("\ufeff").replace("\r\n", "\n"))
    routine = parse(body, title=leaf)
    if not routine.description:
        routine.description = one_line(str(front.get("description") or "")).removeprefix(_DESCRIPTION_PREFIX)
    return routine, front


def load(name: str) -> Saved | None:
    """The saved routine of this name, or None."""
    leaf = _leaf(name)
    if not leaf:
        return None
    try:
        text = loader.skill_text(_file(leaf))
    except (OSError, UnicodeError):
        return None
    routine, front = _described(text, leaf)
    return Saved(leaf, routine, front, text)


def named(name: str) -> Saved | None:
    """:func:`load`, or the one routine whose title this is: a renamed routine keeps its folder."""
    saved = load(name)
    if saved is None and (title := one_line(name).casefold()):
        same = [item for item in saved_routines() if item.routine.title.casefold() == title]
        saved = same[0] if len(same) == 1 else None
    return saved


def found(name: str) -> Saved:
    """:func:`named`, or the :class:`RoutineError` that names the ones there are."""
    saved = named(name)
    if saved is None:
        names = [item.leaf for item in saved_routines()]
        there = f" Routines: {', '.join(names)}." if names else " No routine is saved yet."
        raise RoutineError(f"There is no routine {one_line(name)!r}.{there}", "not_found",
                           zh=f"没有名为 {one_line(name)!r} 的 routine，它可能已被删除。")
    return saved


def saved_routines() -> list[Saved]:
    """Every routine of the user, by title."""
    root = deep_directory(loader.user_dir()) / ROOT
    try:
        leaves = [entry.name for entry in os.scandir(root) if entry.is_dir()]
    except OSError:
        return []
    items = []
    for leaf in leaves:
        try:
            text = loader.skill_text(root / leaf / "SKILL.md")
        except (OSError, UnicodeError):
            continue
        routine, front = _described(text, leaf)
        items.append(Saved(leaf, routine, front, text))
    return sorted(items, key=lambda item: item.routine.title.casefold())


def _lock():
    root = deep_directory(loader.user_dir()) / ROOT
    root.mkdir(parents=True, exist_ok=True)
    return advisory_lock(root / ".lock")


def _previous(leaf: str) -> Path:
    return deep_directory(loader.user_dir()) / ROOT / _PREVIOUS / f"{leaf}.md"


def _write(leaf: str, text: str) -> None:
    _write_file(_file(leaf), text)


def _write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".SKILL.", suffix=".tmp", dir=path.parent)
    try:
        with open(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        replace_file(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _replace(before: Saved, text: str) -> None:
    """Write a routine's changed text and keep the one before it for :func:`restore`."""
    if text != before.text:
        _write_file(_previous(before.leaf), before.text)
        _write(before.leaf, text)


def _front(routine: Routine, leaf: str, front: Mapping[str, Any]) -> dict[str, Any]:
    kept = {key: value for key, value in front.items() if key not in ("name", "description")}
    return {"name": f"{ROOT}/{leaf}", "description": _DESCRIPTION_PREFIX + routine.description, **kept}


def _changed() -> RoutineError:
    return RoutineError("The routine changed since you opened it.", "changed", zh="打开之后这个 routine 已被修改。")


def save(
    routine: Routine,
    *,
    leaf: str = "",
    front: Mapping[str, Any] | None = None,
    sha256: str | None = None,
    new: bool = False,
) -> Saved:
    """Write ``routine`` and return it as saved.

    ``leaf`` keeps the file of a routine whose title changed. ``sha256`` is
    that of the text the change was made to: a file that has another text by
    now is left as it is. ``new`` refuses a name that is taken. ``front``
    replaces the front matter's own keys, the schedule among them; without it
    they stay.
    """
    routine = checked(routine)
    leaf = _leaf(leaf) if leaf else routine.slug
    with _lock():
        before = load(leaf)
        if new and before is not None:
            raise RoutineError(f"A routine is called {before.routine.title!r} already.", "exists",
                               zh=f"已经有名为 {before.routine.title!r} 的 routine。")
        if sha256 is not None and (before is None or before.sha256 != sha256):
            raise _changed()
        keys = (before.front if before else {}) if front is None else front
        text = dump_frontmatter(_front(routine, leaf, keys), "\n" + render(routine))
        if before is None:
            _write(leaf, text)
        else:
            _replace(before, text)
    return found(leaf)


def save_text(name: str, text: str, *, sha256: str | None = None) -> Saved:
    """Replace a routine's whole text, as a person wrote it; the schedule stays."""
    with _lock():
        before = found(name)
        if sha256 is not None and before.sha256 != sha256:
            raise _changed()
        routine, front = _described(text, before.leaf)
        routine = checked(routine)
        keys = {**front, **{key: before.front[key] for key in _SCHEDULE_KEYS if key in before.front}}
        _, body = parse_frontmatter(text.removeprefix("\ufeff").replace("\r\n", "\n"))
        _replace(before, dump_frontmatter(_front(routine, before.leaf, keys), "\n" + body.lstrip("\n")))
    return found(before.leaf)


def has_previous(leaf: str) -> bool:
    """Whether the last change of the routine can be taken back."""
    return _previous(leaf).is_file()


def restore(name: str) -> Saved:
    """Bring back the text before the last change; the schedule stays. Doing it again returns the change."""
    saved = found(name)
    try:
        text = loader.skill_text(_previous(saved.leaf))
    except (OSError, UnicodeError):
        raise RoutineError(f"{saved.routine.title} was not changed since it was saved.", "unchanged",
                           zh=f"{saved.routine.title} 保存之后没有修改过。") from None
    return save_text(saved.leaf, text)


def remove(name: str) -> Saved:
    """Delete a routine and its schedule; returns what it was."""
    saved = found(name)
    unschedule(saved, by="a routine that was deleted", rewrite=False)
    with _lock():
        remove_tree(_file(saved.leaf).parent)
        _previous(saved.leaf).unlink(missing_ok=True)
    return saved


# --- running ----------------------------------------------------------------

def inputs_for(saved: Saved, given: Mapping[str, Any] | None) -> dict[str, str]:
    """The inputs of a run by their names, or the :class:`RoutineError` that says what is wrong with them."""
    known = {item.name.casefold(): item for item in saved.routine.inputs}
    values: dict[str, str] = {}
    for key, value in (given or {}).items():
        item = known.get(str(key).casefold())
        if item is None:
            names = ", ".join(entry.name for entry in saved.routine.inputs) or "none"
            raise RoutineError(f"{saved.routine.title} has no input {key}. Its inputs: {names}.", "input",
                               zh=f"{saved.routine.title} 没有名为 {key} 的输入。")
        text = str(value if value is not None else "").strip()
        if text:
            values[item.name] = text
    missing = [item.name for item in saved.routine.inputs if not item.default and item.name not in values]
    if missing:
        raise RoutineError(f"{saved.routine.title} needs {', '.join(missing)}.", "missing_input",
                           zh=f"{saved.routine.title} 需要填写 {'、'.join(missing)}。")
    return values


def run_message(name: str, values: Mapping[str, str] | None = None) -> str:
    """What a conversation is asked to repeat a routine."""
    text = (f"Run the saved routine `{name}`: load it with the skill tool, then follow its "
            "steps, checks and corrections.")
    if values:
        text += "\n\nInputs:\n" + "\n".join(
            _indent("- ", f"{key}: {value}") for key, value in values.items())
    return text


def _switched_on(saved: Saved) -> None:
    if saved.name in loader.disabled_names():
        raise RoutineError(f"{saved.routine.title} is switched off on the Skills page; switch it on first.", "off",
                           zh=f"{saved.routine.title} 已在 Skills 页关闭，请先开启。")


def run_request(saved: Saved, given: Mapping[str, Any] | None = None) -> str:
    """:func:`run_message` for the inputs a person or a command gave, checked."""
    _switched_on(saved)
    return run_message(saved.name, inputs_for(saved, given))


def inputs_of_message(text: str) -> dict[str, str]:
    """The inputs :func:`run_message` wrote into a text."""
    _, marker, rest = str(text or "").partition("\n\nInputs:\n")
    values: dict[str, str] = {}
    key = ""
    for line in rest.split("\n") if marker else ():
        match = re.match(r"^- ([^:]+): (.*)$", line)
        if match:
            key = match.group(1)
            values[key] = match.group(2)
        elif key and line.startswith("  "):
            values[key] += "\n" + line[2:]
    return values


# --- the schedule -----------------------------------------------------------

def next_run(cron: str) -> dt.datetime | None:
    """When a cron expression fires next, in local time."""
    from openprogram.runtime.scheduler.cron_expression import _next_match

    upcoming = _next_match(one_line(cron), dt.datetime.now())
    return upcoming.astimezone() if upcoming else None


def planned_tasks(items: Iterable[Saved]) -> dict[str, dict[str, Any]]:
    """The scheduled tasks by id, read once for a list of routines; nothing is read when none has one."""
    if not any(item.task_id for item in items):
        return {}
    from openprogram.runtime.scheduler import service

    return {str(task.get("id")): task for task in service.list_tasks()}


def schedule_of(saved: Saved, tasks: Mapping[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """The routine's scheduled task, or None when it has none or the task was deleted."""
    task = (planned_tasks([saved]) if tasks is None else tasks).get(saved.task_id) if saved.task_id else None
    if task is None:
        return None
    cron = str(task.get("cron") or "")
    upcoming = next_run(cron) if cron and task.get("enabled", True) else None
    inputs = inputs_of_message(task.get("prompt") or task.get("reminder") or "")
    return {
        "task_id": str(task["id"]),
        "cron": cron,
        "enabled": bool(task.get("enabled", True)),
        "inputs": inputs,
        # An input the routine got after it was scheduled, which no scheduled run has a value for.
        "missing": [item.name for item in saved.routine.inputs if not item.default and item.name not in inputs],
        # A reminder wakes the conversation it was set in; a prompt task runs in one of its own.
        "in_conversation": "reminder" in task,
        "next": upcoming.isoformat() if upcoming else None,
    }


def schedule(
    saved: Saved,
    cron: str,
    inputs: Mapping[str, Any] | None = None,
    *,
    enabled: bool = True,
    wake: bool = False,
    authority: dict[str, Any] | None = None,
) -> tuple[Saved, dict[str, Any]]:
    """Run the routine again and again on ``cron``, with ``inputs``.

    The task a routine has is changed. A new one is a reminder that wakes the
    conversation it is set in (``wake``), or a task whose runs have a
    conversation of their own.
    """
    from openprogram.runtime.scheduler import service

    if enabled:
        _switched_on(saved)
    try:
        values = inputs_for(saved, inputs)
    except RoutineError as exc:
        if exc.code != "missing_input":
            raise
        raise RoutineError(f"{exc} Nobody is asked in a scheduled run: give it a value here or a default in the "
                           "routine.", exc.code,
                           zh=f"{exc.zh}定时运行时没有人可以询问：请在这里填写，或在 routine 里设置默认值。") from None
    message = run_message(saved.name, values)
    title = f"Routine: {saved.routine.title}"[:200]
    old = service.get_task(saved.task_id) if saved.task_id else None
    try:
        if old is not None:
            kind = "reminder" if "reminder" in old else "prompt"
            task = service.update_task(
                saved.task_id, {"cron": one_line(cron), kind: message, "title": title, "enabled": bool(enabled)},
                authority=authority)
        elif wake:
            task = service.create_task(title=title, task_type="recurring", reminder=message, wake=True,
                                       cron=one_line(cron), enabled=bool(enabled), authority=authority)
        else:
            task = service.create_task(title=title, task_type="recurring", prompt=message, cron=one_line(cron),
                                       enabled=bool(enabled), cwd=str(Path.home()), authority=authority)
    except ValueError as exc:
        raise RoutineError(str(exc), "schedule", zh=f"无法按这个时间运行，请检查 Cron 表达式：{exc}") from exc
    try:
        with _lock():
            current = found(saved.leaf)
            front = {**current.front, "routine-task": str(task["id"]), "routine-schedule": str(task.get("cron") or cron)}
            _write(saved.leaf, dump_frontmatter(front, parse_frontmatter(current.text)[1]))
    except (OSError, RoutineError):
        if old is None:
            service.delete_task(str(task["id"]), by="a routine that could not be saved")
        raise
    return found(saved.leaf), task


def unschedule(saved: Saved, *, by: str = "its routine", rewrite: bool = True) -> bool:
    """Delete the routine's task; whether there was one."""
    from openprogram.runtime.scheduler import service

    gone = bool(saved.task_id) and service.delete_task(saved.task_id, by=by)
    if rewrite and any(key in saved.front for key in _SCHEDULE_KEYS):
        with _lock():
            current = found(saved.leaf)
            front = {key: value for key, value in current.front.items() if key not in _SCHEDULE_KEYS}
            _write(saved.leaf, dump_frontmatter(front, parse_frontmatter(current.text)[1]))
    return gone


def end_schedule(name: str) -> None:
    """Delete the schedule and the previous text of a routine whose files are about to be removed another way."""
    saved = load(name)
    if saved is not None:
        unschedule(saved, by="a routine that was deleted", rewrite=False)
        _previous(saved.leaf).unlink(missing_ok=True)


# --- sharing ----------------------------------------------------------------

def file_name(saved: Saved) -> str:
    return saved.leaf + FILE_SUFFIX


def file_text(saved: Saved) -> str:
    """The routine as one file for somebody else: everything but this computer's schedule."""
    front = {key: value for key, value in saved.front.items() if key not in _SCHEDULE_KEYS}
    return dump_frontmatter(front, parse_frontmatter(saved.text.removeprefix("\ufeff"))[1])


def secrets_in(text: str) -> list[str]:
    """What in a routine looks like a key, a token or a password, named without its value."""
    from openprogram.state.secrets.shapes import find_secrets

    return list(dict.fromkeys(str(secret.name or secret.kind) for secret in find_secrets(text)))


def without_hidden(text: str) -> tuple[str, int]:
    """``text`` without the characters a person does not see and a model reads, and how many there were.

    Control characters, direction and tag characters and those of private use;
    the joiners stay, which Persian, Indic scripts and emoji are written with.
    """
    text = text.replace("\r\n", "\n").removeprefix("\ufeff")
    kept = "".join(c for c in text if c in "\n\t\u200c\u200d" or unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cs"))
    return kept, len(text) - len(kept)


def read_file(text: str, *, file: str = "") -> tuple[Routine, dict[str, Any]]:
    """The routine in a shared file, checked and not saved yet, with the front matter keys it keeps here.

    ``file`` is the file's name, for a text without a title. ``Routine.unread``
    has the lines that are not saved, because no part of a routine holds them.
    What a person who read the file could not see is not in it (:func:`without_hidden`).
    """
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        raise RoutineError(f"The file is larger than {MAX_FILE_BYTES // 1024} KB, which no routine is.", "file",
                           zh=f"文件超过 {MAX_FILE_BYTES // 1024} KB，不是 routine 文件。")
    text, _hidden = without_hidden(text)
    leaf = re.sub(r"(?i)(\.routine)?\.(md|markdown|txt)$", "", Path(file).name)
    routine, front = _described(text, leaf if leaf.casefold() != "skill" else "")
    if not routine.steps:
        raise RoutineError(f"The file holds no routine: it has no section {STEPS_HEADING!r} with numbered steps.",
                           "file", zh=f"文件里没有 routine：缺少包含编号步骤的 {STEPS_HEADING!r} 一节。")
    if not routine.title:
        routine.title = str(front.get("name") or "").rpartition("/")[2]
    return checked(routine), {key: front[key] for key in _SHARED_KEYS if key in front}


def import_file(text: str, *, file: str = "", title: str = "", replace_saved: bool = False) -> Saved:
    """Save the routine of a shared file; one of the same name stays unless ``replace_saved``."""
    routine, front = read_file(text, file=file)
    if title.strip():
        routine.title = one_line(title)
    before = load(routine.slug)
    if before is not None and replace_saved:
        front.update({key: before.front[key] for key in _SCHEDULE_KEYS if key in before.front})
    return save(routine, front=front, new=not replace_saved)


def as_dict(
    saved: Saved, *, whole: bool = False, tasks: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A routine as the interfaces show it; ``whole`` adds the parts and the text."""
    routine = saved.routine
    view: dict[str, Any] = {
        "slug": saved.leaf,
        "name": saved.name,
        "title": routine.title,
        "description": routine.description,
        "inputs": [item.to_dict() for item in routine.inputs],
        "step_count": len(routine.steps),
        "path": str(saved.path),
        "schedule": schedule_of(saved, tasks),
        "enabled": saved.name not in loader.disabled_names(),
    }
    if whole:
        view.update(steps=list(routine.steps), checks=list(routine.checks), corrections=list(routine.corrections),
                    other=routine.other, unread=list(routine.unread), text=saved.text, sha256=saved.sha256,
                    file=file_name(saved), secrets=secrets_in(saved.text), previous=has_previous(saved.leaf))
    return view


def titles(items: Iterable[Saved]) -> str:
    """The routines as lines of text: name, inputs, schedule and what each does."""
    items, lines = list(items), []
    tasks = planned_tasks(items)
    for item in items:
        inputs = " ".join(f"{entry.name}={entry.default!r}" if entry.default else f"{entry.name}=…"
                          for entry in item.routine.inputs)
        task = schedule_of(item, tasks)
        when = f"  [{task['cron']}{'' if task['enabled'] else tr(', paused', '，已暂停')}]" if task else ""
        lines.append(f"{item.leaf}{f' ({inputs})' if inputs else ''}{when}  {item.routine.description}")
    return "\n".join(lines)


__all__ = [
    "CHECKS_HEADING", "CORRECTIONS_HEADING", "FILE_SUFFIX", "INPUTS_HEADING", "Input", "MAX_FILE_BYTES",
    "RUNNING_HEADING", "Routine", "RoutineError", "STEPS_HEADING", "Saved", "as_dict", "end_schedule", "file_name", "file_text",
    "found", "has_previous", "import_file", "inputs_for", "inputs_of_message", "load", "named", "next_run", "parse", "planned_tasks", "read_file",
    "remove", "render", "restore", "routine_path", "run_message", "run_request", "save", "save_text", "saved_routines", "schedule", "schedule_of",
    "secrets_in", "skill_name", "slug", "titles", "unschedule", "without_hidden",
]
