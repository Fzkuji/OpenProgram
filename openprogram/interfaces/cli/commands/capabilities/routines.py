"""``openprogram routines`` handlers: list, show, run, schedule, undo, share and remove saved routines.

The store is ``openprogram.extensions.skills.routines``; ``/routine``
(``programs/tools/jobs/routine_command.py``) offers the same verbs in a
conversation, where ``/routine save`` also writes a new one.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json


def _list(args) -> int:
    from openprogram.extensions.skills import routines
    from openprogram.programs.tools.jobs.routine_command import EMPTY, EMPTY_ZH

    found = routines.saved_routines()
    if args.json:
        tasks = routines.planned_tasks(found)
        emit_json([routines.as_dict(item, tasks=tasks) for item in found])
    else:
        print(routines.titles(found) if found else tr(EMPTY, EMPTY_ZH))
    return 0


def _show(args) -> int:
    from openprogram.extensions.skills import routines
    from openprogram.programs.tools.jobs.routine_command import summary

    saved = routines.found(args.name)
    if args.json:
        emit_json(routines.as_dict(saved, whole=True))
    else:
        print(summary(saved, command="openprogram routines"))
    return 0


def _run(args) -> int:
    from openprogram.extensions.skills import routines
    from openprogram.interfaces.cli.chat import run_cli_chat
    from openprogram.interfaces.cli.print_mode.print_turn import parse_model
    from openprogram.programs.tools.jobs.routine_command import pairs

    options = {}
    if args.model:
        try:
            options["model"] = "/".join(parse_model(args.model))
        except ValueError as exc:
            return emit_error(str(exc), code=2)
    message = routines.run_request(routines.found(args.name), pairs(args.inputs))
    # A turn like that of --print: the Worker's when it runs, this program's otherwise.
    run_cli_chat(oneshot=message, tui=False, **options)
    return 0


def _schedule(args) -> int:
    from openprogram.extensions.skills import routines
    from openprogram.programs.tools.jobs.routine_command import scheduled

    print(scheduled(routines.found(args.name), [args.cron, *args.inputs] if args.cron else [],
                    command="openprogram routines"))
    return 0


def _export(args) -> int:
    from openprogram.extensions.skills import routines
    from openprogram.programs.tools.jobs.routine_command import target_file, write_file

    saved = routines.found(args.name)
    if args.file == "-":
        sys.stdout.write(routines.file_text(saved))
        return 0
    path = target_file(args.file or "", saved, os.getcwd())
    write_file(saved, path)
    print(tr(f"Wrote {path}. Its schedule is not in it.", f"已写入 {path}。文件中不包含定时。"))
    if found := routines.secrets_in(saved.text):
        print(tr(f"It holds what looks like a secret ({', '.join(found)}).",
                 f"其中有疑似密钥或密码的内容（{'、'.join(found)}）。"), file=sys.stderr)
    return 0


def _import(args) -> int:
    from openprogram.extensions.skills import routines
    from openprogram.programs.tools.jobs.routine_command import example, preview, read_shared

    path = Path(args.file).expanduser()
    text = read_shared(path)
    if args.save:
        saved = routines.import_file(text, file=path.name, title=args.name or "", replace_saved=args.replace)
        print(tr(f"Saved {saved.routine.title}. Run it: ", f"已保存 {saved.routine.title}。运行：")
              + example(saved, command="openprogram routines"))
        return 0
    print(preview(text, path.name) + tr("--save.", "--save"))
    return 0


def _undo(args) -> int:
    from openprogram.extensions.skills import routines
    from openprogram.programs.tools.jobs.routine_command import undone

    print(undone(routines.restore(args.name), command="openprogram routines"))
    return 0


def _remove(args) -> int:
    from openprogram.extensions.skills import routines

    gone = routines.remove(args.name)
    print(tr(f"Removed {gone.routine.title}{' and its schedule' if gone.task_id else ''}.",
             f"已移除 {gone.routine.title}{'及其定时' if gone.task_id else ''}。"))
    return 0


_VERBS = {"list": _list, "show": _show, "run": _run, "schedule": _schedule, "export": _export, "import": _import, "undo": _undo,
          "remove": _remove}


def run(args) -> int:
    from openprogram.extensions.skills.routines import RoutineError

    verb = _VERBS.get(getattr(args, "routines_verb", None) or "")
    if verb is None:
        args._cmd_parser.print_commands()
        return 2
    try:
        return verb(args)
    except (RoutineError, OSError) as exc:
        return emit_error(said(exc), as_json=bool(getattr(args, "json", False)))


__all__ = ["run"]
