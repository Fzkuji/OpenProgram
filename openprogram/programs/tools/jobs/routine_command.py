"""``/routine``: save the work of a conversation as a routine, list, run, show, schedule, undo, share and remove routines.

The same command in every client with a message box, the terminal and the
chat channels among them. ``save`` and ``run`` become a model turn; the
others answer at once. The Skills page has the same on its Routines tab, and
``openprogram routines`` on the command line
(``interfaces/cli/commands/capabilities/routines.py``).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

USAGE = """\
/routine                          the saved routines
/routine save [notes]             save the work of this conversation as a routine
/routine run NAME [input=value …]
/routine show NAME
/routine schedule NAME "CRON" [input=value …]   for example "0 9 * * 1"; off ends it
/routine undo NAME                take the last change of a routine back
/routine export NAME [FILE]
/routine import FILE [--save]     show a shared routine; --save keeps it
/routine remove NAME"""

EMPTY = ("No routine is saved yet. After a piece of work in a conversation, /routine save writes down its inputs, steps "
         "and checks, so that it can be run again with other inputs.")

SAVE = """\
Save the work done in this conversation as a routine, so that it can be repeated with other inputs{notes}.

1. Take the last complete piece of work here. If nothing was done that could be repeated, say so and stop.
2. Find what will differ from run to run (a client, a date, a file) and make each an input, with this time's value as its default where a repetition may use it again. If a choice would change the routine and I have not settled it, ask me first.
3. Write the steps as they were actually done in the end, without the detours, each one concrete enough to repeat without this conversation. Add the checks that show a run worked, and the corrections I made.
4. Call save_routine (without that tool, write the same to a Markdown file with the sections ## Inputs, ## Steps as a numbered list and ## Checks, and tell me its path: Skills > Routines imports it), with a name no routine about other work has. Never put a password, code or key into it. Write the routine and your answer in the language of this conversation, not of this request.
5. Tell me in a few lines what its inputs, steps and checks are and what you assumed, so that I can correct them."""


def save_message(notes: str = "") -> str:
    """What a conversation is asked to write a routine down."""
    text = " ".join(str(notes or "").split())
    return SAVE.format(notes=f" ({text})" if text else "")


def pairs(words: list[str]) -> dict[str, str]:
    """``input=value`` words as a mapping, or the :class:`RoutineError` that names the wrong one."""
    from openprogram.extensions.skills.routines import RoutineError

    values = {}
    for word in words:
        key, equals, value = word.partition("=")
        if not equals or not key:
            raise RoutineError(f"{word!r} is not input=value. Put a value with spaces in quotes: input=\"two words\".")
        values[key] = value
    return values


def example(saved: Any, *, command: str = "/routine") -> str:
    """The run command of a routine with a place for every input."""
    words = [f'{item.name}="{item.default}"' if item.default else f"{item.name}=…" for item in saved.routine.inputs]
    return " ".join([command, "run", saved.leaf, *words])


def body_of(routine: Any) -> str:
    """A routine as text for a person: its body without the sentences every routine ends with."""
    from openprogram.extensions.skills import routines

    return routines.render(routine).partition(f"\n{routines.RUNNING_HEADING}\n")[0].rstrip()


def summary(saved: Any, *, command: str = "/routine") -> str:
    """:func:`body_of`, how to run the routine, its schedule and its file."""
    from openprogram.extensions.skills import routines

    lines = [body_of(saved.routine), "", f"Run it: {example(saved, command=command)}"]
    if task := routines.schedule_of(saved):
        values = ", ".join(f"{key}={value}" for key, value in task["inputs"].items())
        lines.append(f"Scheduled: {task['cron']}{f' with {values}' if values else ''}"
                     f"{'' if task['enabled'] else ' (paused)'}")
    if found := routines.secrets_in(saved.text):
        lines.append(f"It holds what looks like a secret ({', '.join(found)}). Take it out before you share the file.")
    lines.append(f"File: {saved.path}")
    return "\n".join(lines)


def _folder(session_id: str) -> str:
    from openprogram.host import runtime_facts

    return (runtime_facts.session_workdir(session_id) if session_id else None) or os.getcwd()


def target_file(where: str, saved: Any, base: str) -> Path:
    """The file an export writes: ``where``, a folder it names, or the folder ``base``."""
    from openprogram.extensions.skills import routines

    path = Path(base, os.path.expanduser(where)) if where else Path(base)
    return path / routines.file_name(saved) if path.is_dir() else path


def write_file(saved: Any, path: Path) -> None:
    """Write the shared form of a routine; a file that is there stays."""
    from openprogram.extensions.skills import routines

    try:
        with open(path, "x", encoding="utf-8", newline="") as handle:
            handle.write(routines.file_text(saved))
    except FileExistsError:
        raise routines.RoutineError(f"{path} is there already; name another file.", "exists") from None


def read_shared(path: Path) -> str:
    """The text of a shared routine's file, or the :class:`RoutineError` that says why it is none."""
    from openprogram.extensions.skills import routines
    from openprogram.state.files.text_encoding import read_text

    try:
        if path.stat().st_size > routines.MAX_FILE_BYTES:
            raise routines.RoutineError(
                f"{path} is larger than {routines.MAX_FILE_BYTES // 1024} KB, which no routine is.", "file")
        return read_text(path)
    except (OSError, UnicodeError) as exc:
        raise routines.RoutineError(f"{path} cannot be read: {exc}", "file") from exc


def scheduled(saved: Any, words: list[str], *, command: str = "/routine") -> str:
    """Set, show (no ``words``) or end (``off``) a routine's schedule; says what holds then."""
    from openprogram.extensions.skills import routines

    if [word.lower() for word in words] == ["off"]:
        gone = routines.unschedule(saved, by="/routine schedule")
        return f"{saved.routine.title} is no longer scheduled." if gone else f"{saved.routine.title} has no schedule."
    if not words:
        task = routines.schedule_of(saved)
        if task is None:
            return f'{saved.routine.title} has no schedule. Set one: {command} schedule {saved.leaf} "0 9 * * 1"'
        return f"{saved.routine.title} runs on `{task['cron']}`{'' if task['enabled'] else ' (paused)'}."
    _, task = routines.schedule(saved, words[0], pairs(words[1:]))
    when = routines.next_run(str(task["cron"]))
    upcoming = f" Next run: {when:%a %Y-%m-%d %H:%M %Z}." if when else ""
    return (f"{saved.routine.title} runs on `{task['cron']}`, each time in a conversation of its own.{upcoming} "
            f"Pause or change it on Tasks > Scheduled; {command} schedule {saved.leaf} off ends it.")


def preview(text: str, file: str) -> str:
    """The routine in a shared file, for the person who decides about it, with what of the file is not saved."""
    from openprogram.extensions.skills import routines

    routine, _front = routines.read_file(text, file=file)
    parts = [body_of(routine)]
    if routine.unread:
        more = f" and {len(routine.unread) - 5} more" if len(routine.unread) > 5 else ""
        parts.append(f"These lines have no place in a routine and are not saved: {'; '.join(routine.unread[:5])}{more}.")
    if hidden := routines.without_hidden(text)[1]:
        parts.append(f"The file has {hidden} characters that are not visible. They are taken out.")
    return "\n\n".join([*parts, "Not saved yet. The agent does what a routine says, so read it first; then keep it with "])


def undone(saved: Any, *, command: str = "/routine") -> str:
    return (f"{saved.routine.title} is as it was before its last change. {command} undo {saved.leaf} again returns the "
            "change.")


def _import(words: list[str], base: str) -> str:
    from openprogram.extensions.skills import routines

    keep = "--save" in words
    names = [word for word in words if word != "--save"]
    if len(names) != 1:
        return USAGE
    path = Path(base, os.path.expanduser(names[0]))
    text = read_shared(path)
    if keep:
        saved = routines.import_file(text, file=path.name)
        return f"Saved {saved.routine.title}. Run it: {example(saved)}"
    return f"{preview(text, path.name)}/routine import \"{names[0]}\" --save"


def routine_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    from openprogram.extensions.skills import routines
    from openprogram.runtime.commands.template import split_words

    context = session_ctx or {}
    session_id = str(context.get("session_id") or "")
    verb, _, rest = str(raw_args or "").strip().partition(" ")
    verb = verb.lower()
    if verb == "save":
        return {"send_text": save_message(rest)}
    owners = "Only the owner of this computer can see and change its routines."
    if context.get("scoped") and verb != "run":
        return {"text": owners}
    try:
        words = split_words(rest)
        if verb in ("", "list"):
            found = routines.saved_routines()
            return {"text": f"{routines.titles(found)}\n\n{USAGE}" if found else f"{EMPTY}\n\n{USAGE}"}
        if verb == "import":
            return {"text": _import(words, _folder(session_id))}
        if verb not in ("run", "show", "schedule", "undo", "export", "remove") or not words:
            return {"text": USAGE}
        if context.get("scoped") and routines.named(words[0]) is None:
            # Which routines there are is the owner's to say.
            return {"text": f"There is no routine {routines.one_line(words[0])!r}."}
        saved = routines.found(words[0])
        if verb == "run":
            try:
                return {"send_text": routines.run_request(saved, pairs(words[1:]))}
            except routines.RoutineError as exc:
                return {"text": f"{exc}\n\n{example(saved)}"}
        if verb == "show":
            return {"text": summary(saved)}
        if verb == "schedule":
            return {"text": scheduled(saved, words[1:])}
        if verb == "undo":
            return {"text": undone(routines.restore(saved.leaf))}
        if verb == "export":
            path = target_file(words[1] if len(words) > 1 else "", saved, _folder(session_id))
            write_file(saved, path)
            found = routines.secrets_in(saved.text)
            warning = f" It holds what looks like a secret ({', '.join(found)})." if found else ""
            return {"text": f"Wrote {path}.{warning} Its schedule is not in it."}
        gone = routines.remove(saved.leaf)
        return {"text": f"Removed {gone.routine.title}{' and its schedule' if gone.task_id else ''}."}
    except (routines.RoutineError, OSError, ValueError) as exc:
        return {"text": str(exc)}


__all__ = ["EMPTY", "SAVE", "USAGE", "body_of", "example", "pairs", "read_shared", "routine_handler", "save_message",
           "preview", "scheduled", "summary", "target_file", "undone", "write_file"]
