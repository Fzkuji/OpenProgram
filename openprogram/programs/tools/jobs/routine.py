"""save_routine — turn work done in this conversation into a routine.

A routine is an ordinary Skill, written to the user's skill directory under
``routines/<slug>/SKILL.md`` (``extensions/skills/routines.py``): the inputs
that differ from run to run, the steps the agent actually took, the checks
that show a run worked and the corrections the user made. With a cron schedule
it is also a Scheduler reminder that wakes this conversation with "Run the
saved routine ...", so the agent loads the Skill with the ``skill`` tool and
does the work again. Saving under the same name again rewrites that Skill and
moves its schedule. ``routine_command.py`` has the ``/routine`` command.
"""
from __future__ import annotations

from typing import Any

from openprogram.programs._host.runtime import function

NAME = "save_routine"

DESCRIPTION = (
    "Save work you just did in this conversation as a routine, so it can be done the same "
    "way again: when the user says \"do this every Monday\", \"save this as a routine\" or "
    "\"from now on do it like this\". It writes a Skill (`routines/<name>`) holding the "
    "`inputs` that will differ from run to run (written as {name} in the steps, with the value "
    "of this time as the default where repeating it makes sense), the steps you actually took, "
    "concrete enough to repeat without this conversation (sources, tools, file paths, output "
    "format), the `checks` that show a run worked, and the user's corrections. Never write a "
    "password, code or key into it, and never save under the name of a routine that is about other work. With `cron` it also schedules a "
    "run: at those times a turn starts in this conversation, you load the skill with the "
    "skill tool and follow it. When the user corrects how a routine was done, during a run "
    "or later, call this again with the same name, the full current steps, and the "
    "correction added to `corrections`; that updates the same Skill and keeps its schedule. "
    "Cancel a schedule with the scheduler tool."
)

PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "description": "Short name of the routine, e.g. \"weekly report\". The same name updates it.",
        },
        "description": {
            "type": "string",
            "description": "One line: what the routine does and when to use it.",
        },
        "steps": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "The steps, in order, as you actually did them; each one concrete enough to repeat. A step on web "
                "pages can end with the computer_use `actions` that do it, as a JSON list naming elements by role "
                "and name."
            ),
        },
        "inputs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "One word, e.g. \"client\"; {client} in the steps."},
                    "description": {"type": "string"},
                    "default": {"type": "string", "description": "Used when a run names none; without it a run asks."},
                },
                "required": ["name", "description"],
            },
            "description": "What differs from run to run. Leave it out to keep the saved inputs; [] for none.",
        },
        "checks": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "How to see that a run worked, e.g. \"the file has one row for each client\". Leave it out to keep "
                "the saved checks."
            ),
        },
        "corrections": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Every correction the user made to how this is done, as rules. Leave it out to "
                "keep the saved corrections; pass the full list to change them."
            ),
        },
        "cron": {
            "type": "string",
            "description": (
                "Run it on a five-field cron expression in local time, e.g. \"0 9 * * 1\" for "
                "Mondays at 9:00. Leave it out to keep the current schedule, or for no schedule."
            ),
        },
    },
    "required": ["name", "description", "steps"],
}


def save_routine(
    name: str,
    description: str,
    steps: list[str],
    inputs: list[dict[str, Any]] | None = None,
    checks: list[str] | None = None,
    corrections: list[str] | None = None,
    cron: str | None = None,
) -> str:
    """Write the routine's Skill and, with ``cron``, schedule its runs."""
    from openprogram.extensions.skills import routines

    title = routines.one_line(name)
    before = routines.named(title) if title else None
    kept = before.routine if before else routines.Routine(title="")
    if kept.unread:
        # A change of the parts would drop them.
        return (f"Error: {before.path} has lines no field of a routine holds ({'; '.join(kept.unread[:3])}). "
                "Edit that file instead, or put these lines into a step, a check or a section of their own first.")
    leaf = before.leaf if before else routines.slug(title.removeprefix(f"{routines.ROOT}/"))
    if title in (leaf, f"{routines.ROOT}/{leaf}"):
        # Called by the name of its skill: the title a person gave it stays.
        title = kept.title or leaf
    routine = routines.Routine(
        title=title,
        description=description,
        inputs=kept.inputs if inputs is None else inputs if isinstance(inputs, list) else [inputs],
        steps=steps if isinstance(steps, list) else [steps],
        checks=kept.checks if checks is None else checks,
        corrections=kept.corrections if corrections is None else corrections,
        other=kept.other,
    )
    authority = None
    try:
        routines.checked(routine)
        if cron:
            # Asked before anything is written: a refused schedule leaves no routine behind.
            from openprogram.runtime.scheduler import store as task_store

            if not task_store._valid_cron(routines.one_line(cron)):
                return f"Error: {cron!r} is not a five-field cron expression."
            authority, error = task_store._authorize("create")
            if error:
                return error
        saved = routines.save(routine, leaf=leaf)
    except routines.RoutineError as exc:
        return f"Error: {exc}"
    except OSError as exc:
        return f"Error: could not write {routines.routine_path(leaf)}: {exc}"
    routine = saved.routine
    verb = "Updated" if before else "Saved"
    parts = [f"{len(routine.steps)} steps", f"{len(routine.inputs)} inputs", f"{len(routine.checks)} checks",
             f"{len(routine.corrections)} corrections"]
    reply = [f"{verb} routine `{saved.name}` at {saved.path} ({', '.join(parts)})."]
    if before and saved.text != before.text:
        reply.append(f"It was there before ({routines.one_line(kept.description)}); /routine undo {saved.leaf} brings the "
                     "text before this change back.")
    if cron:
        try:
            saved, task = _schedule(saved, cron, authority)
        except (routines.RoutineError, OSError) as exc:
            return " ".join([*reply, f"It is not scheduled: {exc}"])
        when = routines.next_run(str(task["cron"]))
        upcoming = f", next {when:%a %Y-%m-%d %H:%M %Z}" if when else ""
        reply.append(f"It runs on `{task['cron']}` (local time){upcoming}: a turn starts in this "
                     f"conversation. Scheduler task `{task['id']}`; cancel with scheduler delete id={task['id']}.")
    elif (planned := routines.schedule_of(saved)) is not None:
        reply.append(f"Its schedule is unchanged: `{planned['cron']}` (scheduler task `{planned['task_id']}`).")
    else:
        reply.append(f"No schedule; the user can run it by asking for it by name or with /routine run {saved.leaf}.")
    if found := routines.secrets_in(saved.text):
        reply.append(f"It holds what looks like a secret ({', '.join(found)}): take it out and save again.")
    return " ".join(reply)


def _schedule(saved, cron: str, authority: dict[str, Any] | None):
    """Create the routine's waking reminder, or move the one it has with its inputs."""
    from openprogram.extensions.skills import routines

    planned = routines.schedule_of(saved)
    known = {item.name for item in saved.routine.inputs}
    values = {key: value for key, value in (planned or {}).get("inputs", {}).items() if key in known}
    return routines.schedule(saved, cron, values, wake=True, authority=authority)


function(name=NAME, description=DESCRIPTION, parameters=PARAMETERS, toolset=["core"])(save_routine)


__all__ = ["NAME", "DESCRIPTION", "PARAMETERS", "save_routine"]
