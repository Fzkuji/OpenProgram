"""The commands of a folder: what a person set, and which process ran each one last.

``<state>/project-commands.json``::

    {"version": 1,
     "folders": {"<folder>": {"path": "...", "prepare": "npm ci", "prepare_new": true,
                              "buttons": [{"name": "Test", "command": "npm test", "folder": ""}], "hidden": ["lint"]}},
     "runs": {"<folder>": {"path": "...", "last": {"Test": {"id": "...", "session_id": "..."}}}}}

What was set belongs to the folder in the main checkout, so every worktree of a
repository has the same commands. The runs belong to the folder they ran in.
``host.project_commands`` finds and runs the commands.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from openprogram.state.store.project.folder_trust import main_place
from openprogram.state.store.project.kept_document import KeptDocument

FILE = "project-commands.json"
MAX_BUTTONS = 40
MAX_NAME = 60
MAX_COMMAND = 4000
#: Folders whose runs are kept, the last used ones.
MAX_RUN_FOLDERS = 300

_document = KeptDocument(FILE, "folders", "runs")


def _key(folder: str | os.PathLike) -> str:
    return os.path.normcase(str(Path(folder).expanduser().resolve()))


def _place(folder: str | os.PathLike) -> Path:
    return main_place(Path(folder).expanduser().resolve())


def get(folder: str | os.PathLike) -> dict[str, Any]:
    """``prepare`` (``None``: nothing was said, ``""``: this folder needs none), ``prepare_new``, ``buttons``
    and ``hidden`` of ``folder``."""
    kept = _document.read()["folders"].get(_key(_place(folder)))
    kept = kept if isinstance(kept, dict) else {}
    prepare = kept.get("prepare")
    return {"prepare": prepare if isinstance(prepare, str) else None, "prepare_new": kept.get("prepare_new") is True,
            "buttons": [dict(item) for item in kept.get("buttons") or () if isinstance(item, dict)],
            "hidden": [str(name) for name in kept.get("hidden") or ()]}


def _text(value: Any, what: str, longest: int, *, lines: bool = False) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise ValueError(f"{what} is missing")
    if len(text) > longest:
        raise ValueError(f"{what} is longer than {longest} characters")
    if "\0" in text or (not lines and len(text.splitlines()) > 1):
        raise ValueError(f"{what} is not one line")
    return text


def _inside(value: Any) -> str:
    """The folder below the project a command starts in, ``""`` for the project's own."""
    text = str(value or "").strip().replace("\\", "/").strip("/")
    if not text or text == ".":
        return ""
    if ":" in text or ".." in text.split("/"):
        raise ValueError("the folder of a command is inside the project")
    return text


def set_folder(folder: str | os.PathLike, **changes: Any) -> dict[str, Any]:
    """Change ``prepare`` (``None`` forgets it), ``prepare_new`` or ``hidden``; the result is as :func:`get` says."""
    unknown = set(changes) - {"prepare", "prepare_new", "hidden"}
    if unknown:
        raise ValueError(f"unknown: {', '.join(sorted(unknown))}")
    if isinstance(changes.get("prepare"), str) and changes["prepare"].strip():
        changes["prepare"] = _text(changes["prepare"], "the command", MAX_COMMAND, lines=True)
    if "hidden" in changes:
        changes["hidden"] = sorted({str(name)[:MAX_NAME] for name in changes["hidden"]})[:200]
    place = _place(folder)
    with _document.changing() as (document, _there):
        kept = document["folders"].setdefault(_key(place), {})
        kept["path"] = str(place)
        for name, value in changes.items():
            if name == "prepare_new":
                kept[name] = value is True
            elif value is None:
                kept.pop(name, None)
            else:
                kept[name] = value
    announce()
    return get(folder)


def set_button(folder: str | os.PathLike, name: Any, command: Any, *, below: Any = "", replaces: str = "") -> dict[str, Any]:
    """Add a command, or put it in the place of the one called ``replaces``."""
    if str(name or "").strip().startswith("@"):
        raise ValueError("a name does not begin with @")
    row = {"name": _text(name, "the name", MAX_NAME), "command": _text(command, "the command", MAX_COMMAND, lines=True),
           "folder": _inside(below)}
    place = _place(folder)
    with _document.changing() as (document, _there):
        kept = document["folders"].setdefault(_key(place), {})
        kept["path"] = str(place)
        buttons = [dict(item) for item in kept.get("buttons") or () if isinstance(item, dict)]
        names = [item.get("name") for item in buttons]
        if row["name"] in names and row["name"] != replaces:
            raise ValueError(f"there is a command called {row['name']} already")
        if replaces in names:
            buttons[names.index(replaces)] = row
        elif len(buttons) >= MAX_BUTTONS:
            raise ValueError(f"a project has at most {MAX_BUTTONS} commands of its own")
        else:
            buttons.append(row)
        kept["buttons"] = buttons
        # An offered command that was edited under another name does not stand beside it.
        hidden = {str(item) for item in kept.get("hidden") or ()} - {row["name"]}
        if replaces and replaces not in names and replaces != row["name"]:
            hidden.add(replaces)
        kept["hidden"] = sorted(hidden)
    announce()
    return get(folder)


def remove_button(folder: str | os.PathLike, name: str) -> dict[str, Any]:
    """Take away the person's command ``name``; one the project's files offer is hidden."""
    place = _place(folder)
    with _document.changing() as (document, _there):
        kept = document["folders"].setdefault(_key(place), {})
        kept["path"] = str(place)
        buttons = [item for item in kept.get("buttons") or () if isinstance(item, dict)]
        left = [item for item in buttons if item.get("name") != name]
        if len(left) == len(buttons):
            kept["hidden"] = sorted({*map(str, kept.get("hidden") or ()), name[:MAX_NAME]})[:200]
        kept["buttons"] = left
    announce()
    return get(folder)


def runs(folder: str | os.PathLike) -> dict[str, dict[str, str]]:
    """The last process of each command in ``folder``: ``{name: {"id", "session_id"}}``."""
    kept = _document.read()["runs"].get(_key(folder))
    last = kept.get("last") if isinstance(kept, dict) else None
    return {str(name): dict(row) for name, row in last.items() if isinstance(row, dict)} if isinstance(last, dict) else {}


def runs_below(folder: str | os.PathLike) -> list[str]:
    """The ids of the last processes in ``folder`` and the folders in it."""
    top = _key(folder)
    return [str(row["id"]) for key, kept in _document.read()["runs"].items()
            if (key == top or key.startswith(top.rstrip(os.sep) + os.sep)) and isinstance(kept, dict)
            for row in (kept.get("last") or {}).values() if isinstance(row, dict) and row.get("id")]


def last_below(folder: str | os.PathLike, name: str) -> dict[str, str] | None:
    """The process that ran the command ``name`` last in a folder inside ``folder``."""
    top = _key(folder).rstrip(os.sep) + os.sep
    # The folder used last stands last.
    return next((dict(row) for key, kept in reversed(_document.read()["runs"].items())
                 if key.startswith(top) and isinstance(kept, dict)
                 and isinstance(row := (kept.get("last") or {}).get(name), dict)), None)


def ran(folder: str | os.PathLike, name: str, process_id: str, session_id: str) -> None:
    """``process_id`` is now the last run of the command ``name`` in ``folder``."""
    place = Path(folder).expanduser().resolve()
    with _document.changing() as (document, _there):
        table = document["runs"]
        kept = table.pop(_key(place), None) or {}
        last = dict(kept.get("last") or {})
        last[name] = {"id": process_id, "session_id": session_id}
        # Written last, so the folders used longest ago stand first.
        table[_key(place)] = {"path": str(place), "last": last}
        for key in list(table)[:-MAX_RUN_FOLDERS]:
            del table[key]
    announce()


def forget_runs(folder: str | os.PathLike) -> None:
    """``folder`` is removed: its runs, and those of the folders in it, are not listed any more."""
    top = _key(folder)
    if not _document.read()["runs"]:
        return
    with _document.changing() as (document, _there):
        for key in [key for key in document["runs"] if key == top or key.startswith(top.rstrip(os.sep) + os.sep)]:
            del document["runs"][key]


def moved(old: str | os.PathLike, new: str | os.PathLike) -> None:
    """A project's folder is at another place now; its commands go with it."""
    was = os.path.normcase(str(Path(old).expanduser().absolute()))
    if was not in _document.read()["folders"]:
        return
    place = _place(new)
    with _document.changing() as (document, _there):
        kept = document["folders"].pop(was, None)
        if kept is not None:
            document["folders"].setdefault(_key(place), {**kept, "path": str(place)})
    announce()


#: Announced when what was set changes, or a command is started.
TOPIC = "project_commands"


def announce() -> None:
    from openprogram.host._platform import changes

    changes.publish(TOPIC)
    changes.signal(TOPIC)


__all__ = ["FILE", "TOPIC", "announce", "forget_runs", "get", "moved", "ran", "remove_button", "runs", "runs_below", "set_button",
           "set_folder"]
