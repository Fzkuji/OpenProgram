"""``openprogram research``: a question researched in depth, and its report.

The turns are those of ``--print`` with ``/research``: on the running Worker,
otherwise in this process. The report is read from the conversation's record
afterwards, so it goes to standard output or into a file alone; what the
agent says and does goes to standard error.
"""
from __future__ import annotations

import contextlib
import sys
import uuid
from pathlib import Path
from urllib.parse import quote

from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json


def _parts():
    from openprogram.host import runtime_facts

    runtime_facts.load_programs()
    from openprogram.programs.tools.knowledge.research import command, control, export, state

    return command, control, export, state


def _change(session_id: str, item: dict, action: str, values: dict) -> dict:
    """Change the research where its turn runs: on the Worker, or here when there is none."""
    from openprogram.interfaces.cli import worker_client
    from openprogram.interfaces.cli.print_mode.worker_turn import resolve_worker

    _, control, _, state = _parts()
    endpoint = resolve_worker()
    if endpoint is None:
        if action == "limits":
            return control.set_limits(session_id, item["id"], values)
        if action == "finish":
            return control.finish(session_id, item["id"])[0]
        return control.cancel(session_id, item["id"])
    path = f"/api/sessions/{quote(session_id, safe='')}/research/{item['id']}"
    status, answer = worker_client.request(endpoint, "POST", path, {"action": action, **values})
    if status != 200:
        raise state.ResearchError(str((answer or {}).get("error") or f"The Worker answered with {status}."))
    return state.require(session_id, item["id"])


def _checked_output(name: str | None, form: str | None) -> tuple[Path | None, str]:
    """Where the report goes, checked before a research that takes long begins."""
    _, _, export, state = _parts()
    path = Path(name).expanduser().resolve() if name else None
    form = form or (path.suffix.lstrip(".").lower() if path else "md")
    if form not in export.FORMATS:
        raise state.ResearchError(f"--output ends in one of {', '.join('.' + one for one in export.FORMATS)}, or give --format.")
    if path is None and form in ("pdf", "docx"):
        raise state.ResearchError(f"A {form} report needs --output FILE.")
    if form == "pdf":
        from openprogram.host.resources.page_pdf import NoBrowser, browser_program

        if not browser_program():
            raise NoBrowser()
    if path is not None and path.exists():
        raise state.ResearchError(f"{path} exists already. Name another file.")
    if path is not None and not path.parent.is_dir():
        raise state.ResearchError(f"{path.parent} is not a folder.")
    return path, form


def _give(session_id: str, item: dict, output: Path | None, form: str) -> None:
    """The report on standard output, or in its file."""
    from openprogram.interfaces.cli.chat import _write_stdout_utf8

    _, control, export, state = _parts()
    report = control.read_report(session_id, item["id"])
    if report is None:
        raise state.ResearchError("This research has no report yet.")
    try:
        content = export.export(report, form, report.get("language") or "en")
    except (OSError, RuntimeError) as exc:
        raise state.ResearchError(f"{exc} The report is kept: openprogram research --session {session_id} --output FILE.docx "
                                  "(or .md, .html) writes it.") from exc
    if output is None:
        _write_stdout_utf8(content.decode("utf-8").rstrip("\n"))
        return
    output.write_bytes(content)
    terminal.say("done", f"The report is in {output}", stream=sys.stderr)


def _send(session_id: str, text: str, *, new: bool, args) -> int:
    """One turn, as ``--print`` runs it; its exit code. The reply is shown on standard error."""
    from openprogram.interfaces.cli.chat import _run_oneshot

    options = {"model": args.model} if args.model else {}
    if args.effort:
        options["effort"] = args.effort
    if new:
        options["new_session_id"] = session_id
    try:
        with contextlib.redirect_stdout(sys.stderr):
            _run_oneshot(None if new else session_id, text, new_session=new, **options)
    except SystemExit as stopped:
        return stopped.code if isinstance(stopped.code, int) else int(stopped.code is not None)
    return 0


def _show(session_id: str, item: dict | None, as_json: bool, *, ended: bool = False) -> int:
    command, _, _, state = _parts()
    if as_json:
        emit_json({"session_id": session_id, "research": state.summary(item) if item else None})
    else:
        print(command.status_text(item), file=sys.stderr if ended else sys.stdout)
        if item and item["status"] in ("planned", "stopped"):
            terminal.say("idle", "Go on with it:", hint=f"openprogram research --session {session_id} --start", stream=sys.stderr)
    return int(item is None)


def dispatch_research(args, parser) -> int:
    as_json = args.json
    if args.model:
        from openprogram.interfaces.cli.print_mode.print_turn import parse_model

        try:
            args.model = "/".join(parse_model(args.model))
        except ValueError as exc:
            return emit_error(str(exc), as_json=as_json, code=2)
    *_, state = _parts()
    try:
        return _run(args, parser)
    except (state.ResearchError, OSError, RuntimeError) as exc:
        return emit_error(str(exc), as_json=as_json)


def _run(args, parser) -> int:
    from openprogram.interfaces.cli.print_mode.print_input import PromptInputError, resolve_prompt

    _, control, _, state = _parts()
    as_json, session_id = args.json, args.session
    limits = {key: value for key, value in (("minutes", args.minutes), ("cost_usd", args.cost), ("sources", args.sources))
              if value is not None}
    state.checked_limits(limits)
    output, form = _checked_output(args.output, args.format)

    if args.question is not None:
        if args.start or args.finish or args.cancel:
            return emit_error("--start, --finish and --cancel are for the research of --session, without a question.", as_json=as_json, code=2)
        try:
            question = resolve_prompt(args.question)
        except PromptInputError as exc:
            return emit_error(str(exc).replace("--print needs a prompt", "research needs a question"), as_json=as_json, code=2)
        words = ["/research", "--plan" if args.plan else "--now",
                 *(f"--{name}={limits[key]:g}" for name, key in (("minutes", "minutes"), ("cost", "cost_usd"), ("sources", "sources"))
                   if key in limits), "--question", question]
        new = not session_id
        session_id = session_id or f"local_{uuid.uuid4().hex[:10]}"
        terminal.say("idle", f"Conversation {session_id}. If this command is stopped, go on with:",
                     hint=f"openprogram research --session {session_id} --start", stream=sys.stderr)
        code = _send(session_id, " ".join(words), new=new, args=args)
    elif not session_id:
        parser.print_help()
        return 2
    else:
        item = control.current(session_id)
        if item is None:
            return emit_error(f"Conversation {session_id} has no research.", as_json=as_json)
        if limits:
            item = _change(session_id, item, "limits", limits)
        if args.cancel:
            return _show(session_id, _change(session_id, item, "cancel", {}), as_json)
        if args.finish and item["status"] in state.WORKING:
            # Its turn runs elsewhere and writes the report now.
            return _show(session_id, _change(session_id, item, "finish", {}), as_json)
        if not (args.start or args.finish):
            if (args.output or args.format) and not as_json:
                _give(session_id, item, output, form)
                return 0
            return _show(session_id, item, as_json)
        code = _send(session_id, "/research start" if args.start else "/research finish", new=False, args=args)

    item = control.current(session_id)
    if code and item and item["status"] in ("planning", *state.WORKING) and not item.get("execution_id"):
        item = state.stop(session_id, item["id"], "not_started", None)
    if item is None or item["status"] != "done":
        shown = _show(session_id, item, as_json, ended=True)
        return code or (0 if item and item["status"] == "planned" and args.plan else 1) or shown
    if output is not None or not as_json:
        _give(session_id, item, output, form)
    if as_json:
        _show(session_id, item, True)
    return code


__all__ = ["dispatch_research"]
