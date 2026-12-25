"""``openprogram computers`` — the same setup on your paired computers, and conversations that move between them.

A running worker does the work, so that open pages follow and new MCP
servers start at once; without one it is done here. Pairing itself is
Settings → Devices, or ``openprogram machines``.
"""
from __future__ import annotations

import sys
import time
from typing import Any

from openprogram.interfaces.cli.commands._output import emit_error, emit_json

_TIMEOUT = 1900.0
_KINDS = {"settings": "Settings", "skills": "Skills", "commands": "Commands", "mcp": "MCP servers",
          "instructions": "Instructions", "models": "Model services", "keys": "Keys"}
_NOTICES = {
    "keys_off": "{name} does not give out its keys. Allow it there: openprogram config set own_computers.give_keys true",
    "not_mine_there": "Keys are left out: this computer is not among your devices on {name}. Say there in Settings > Devices that it is yours.",
    "not_encrypted": "Keys are left out: {name} is reached without encryption.",
    "unreadable_here": "{kind}: the file on this computer is damaged, so nothing of it is changed on either one.",
    "unreadable_there": "{kind}: the file on {name} is damaged, so nothing of it is changed on either one.",
}
_STAGES = {"packing": "collecting", "sending": "transferring", "arriving": "putting in place", "leaving": "finishing"}


class _Refused(Exception):
    pass


class _Worker:
    """The running worker, over its own routes."""

    def __init__(self, endpoint: Any) -> None:
        self._endpoint = endpoint

    def ask(self, method: str, path: str = "", body: Any = None) -> dict[str, Any]:
        from openprogram.interfaces.cli.commands.conversations.sessions import _worker_http

        code, answer = _worker_http(self._endpoint, method, f"/api/own-computers{path}", body, timeout=_TIMEOUT)
        if code != 200 or not isinstance(answer, dict):
            raise _Refused((answer.get("error") if isinstance(answer, dict) else "") or f"the worker answered {code}")
        return answer

    def wait(self, move: dict[str, Any], show: Any) -> dict[str, Any]:
        while move["state"] == "running":
            show(move)
            time.sleep(0.5)
            move = next(found for found in self.ask("GET")["moves"] if found["id"] == move["id"])
        return move


class _Here:
    """No worker runs: this process does it."""

    def ask(self, method: str, path: str = "", body: Any = None) -> dict[str, Any]:
        from openprogram.operations.own_computers import computer, moves, sharing
        from openprogram.operations.own_computers.computer import Away
        from openprogram.operations.own_computers.conversation import NoSuchConversation
        from openprogram.operations.own_computers.departures import CannotGo
        from openprogram.operations.own_computers.project_files import NotPlaced

        body = body or {}
        _, part, ident, what = (path + "///").split("/")[:4]
        try:
            if part == "machines" and what == "compare":
                return sharing.compare(ident, body.get("kinds"))
            if part == "machines" and what == "sync":
                outcome = sharing.same_now(ident, kinds=body.get("kinds"), choices=body.get("choices"))
                if "on" in body:
                    sharing.set_on(ident, body["on"])
                return outcome
            if part == "machines":
                sharing.set_on(ident, body["on"])
            elif part == "runs":
                return sharing.undo(ident)
            elif part == "moves" and ident == "plan":
                return moves.plan(body["session_id"], body["machine_id"], body["way"])
            elif part == "moves" and not ident:
                return moves.start(body["session_id"], body["machine_id"], body["way"], body.get("choice"))
            elif part == "moves":
                return moves.cancel(ident) if what == "cancel" else moves.carry(ident)
            elif part == "stay":
                from openprogram.operations.own_computers import conversation, departures
                conversation.fields(body["session_id"])
                departures.go_on_here(body["session_id"])
                return {"session_id": body["session_id"]}
            return {"computers": sharing.overview(), "not_asked": computer.not_asked(), "runs": sharing.history(), "moves": moves.recent()}
        except (Away, CannotGo, NotPlaced) as exc:
            raise _Refused(exc.message) from exc
        except NoSuchConversation as exc:
            raise _Refused(f"no such conversation: {exc}") from exc
        except LookupError as exc:
            raise _Refused(f"no longer there: {exc}") from exc

    def wait(self, move: dict[str, Any], show: Any) -> dict[str, Any]:
        from openprogram.operations.own_computers import moves

        show(move)
        return moves.carry(move["id"])


def _service() -> Any:
    from openprogram.interfaces.cli.commands.conversations.sessions import _try_worker_endpoint
    endpoint = _try_worker_endpoint()
    return _Here() if endpoint is None else _Worker(endpoint)


def _whose(computers: list[dict[str, str]]) -> str:
    names = " and ".join(computer["name"] for computer in computers)
    return (f"nobody has said yet whether {names} {'is' if len(computers) == 1 else 'are'} yours; answer that in Settings > Devices, "
            "or pair again if nothing is asked there")


def _computer(state: dict[str, Any], named: str | None) -> dict[str, Any]:
    computers = state["computers"]
    if not computers:
        if state["not_asked"]:
            raise _Refused(_whose(state["not_asked"]))
        raise _Refused("no other computer of yours is paired; pair one in Settings > Devices")
    if named is None:
        if len(computers) == 1:
            return computers[0]
        raise _Refused("name one of: " + ", ".join(computer["name"] for computer in computers))
    found = [computer for computer in computers if named.casefold() in (computer["id"].casefold(), computer["name"].casefold())]
    if len(found) != 1:
        raise _Refused(f"no paired computer {named!r}; there are: " + ", ".join(computer["name"] for computer in computers))
    return found[0]


def _ago(at: Any) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(at or 0)))


def _kinds(text: str | None) -> list[str] | None:
    if text is None:
        return None
    kinds = [part.strip() for part in text.split(",") if part.strip()]
    unknown = [kind for kind in kinds if kind not in _KINDS]
    if unknown or not kinds:
        raise _Refused(f"--share takes some of {', '.join(_KINDS)}")
    return kinds


def _agreed(args: Any, question: str) -> bool:
    if args.yes:
        return True
    if args.json or not sys.stdin.isatty():
        raise _Refused("nothing was changed; add --yes to go ahead")
    print(f"\n{question} [y/N] ", end="", flush=True)
    answer = sys.stdin.readline()
    if not answer:
        # Windows calls its null device a terminal; nobody is there to answer.
        raise _Refused("nothing was changed; add --yes to go ahead")
    if answer.strip().lower() in ("y", "yes"):
        return True
    print("Nothing was changed.")
    return False


def _list(service: Any, args: Any) -> int:
    state = service.ask("GET")
    if args.json:
        emit_json(state)
        return 0
    if state["not_asked"]:
        said = _whose(state["not_asked"])
        print(f"{said[0].upper()}{said[1:]}.")
    elif not state["computers"]:
        print("No other computer of yours is paired. Pair one in Settings > Devices.")
    for computer in state["computers"]:
        last = computer["last"] or {}
        said = ("off" if not computer["on"] else last.get("message") if last.get("error") else
                f"same setup, checked {_ago(last.get('worked_at'))}" if last.get("worked_at") else "not compared yet")
        print(f"{computer['name']}  ({computer['id']})\n  {said}")
        if computer["on"]:
            print("  shares " + ", ".join(_KINDS[kind].lower() for kind in computer["kinds"]))
        if computer["waiting"]:
            print(f"  {computer['waiting']} wait for your choice: openprogram computers compare {computer['id']}")
    for run in state["runs"][:5]:
        direction = f"changed here by {run['name']}: {run['fetched']}" if run["from_there"] else (
            f"{run['name']}: {run['sent']} sent, {run['fetched']} received")
        print(f"{run['id']}  {_ago(run['at'])}  {direction}{'  undone' if run['undone'] else ''}")
    for move in state["moves"][:5]:
        print(f"{move['id']}  {move['title'] or move['session_id']} "
              f"{'to' if move['way'] == 'there' else 'from'} {move['name']}: {move['state']}"
              + (f", {move['message']}" if move.get("message") else ""))
    return 0


_SIGNS = {"send": "->", "fetch": "<-", "choose": "??", "stay": "  "}


def _print_comparison(found: dict[str, Any], choices: dict[str, str]) -> None:
    name, kind = found["name"], ""
    for notice in found["notices"]:
        what, _, part = notice.partition(":")
        print(_NOTICES.get(what, notice).format(name=name, kind=_KINDS.get(part, part)))
    for row in found["rows"]:
        if row["kind"] != kind:
            kind = row["kind"]
            print(f"\n{_KINDS[kind]}")
        removed = (row["action"] == "send" and not row["on_here"]) or (row["action"] == "fetch" and not row["on_there"])
        said = row["reason_text"] if row["action"] == "stay" else {
            "send": f"removed on {name}" if removed else f"goes to {name}",
            "fetch": "removed here" if removed else "comes here", "choose": "different on both"}[row["action"]]
        if choices.get(row["id"]):
            said += f"; {choices[row['id']]}"
        without = f" (without {', '.join(row['secrets'])})" if row["secrets"] else ""
        print(f" {_SIGNS[row['action']]} {row['label']}: {said}{without}\n      {row['id']}")
    print(f"\n{found['same']} the same.")


def _choices(args: Any, found: dict[str, Any]) -> dict[str, str]:
    known = {row["id"]: row for row in found["rows"]}
    chosen = {ident: args.all for ident, row in known.items() if row["action"] == "choose"} if args.all else {}
    for pair in args.choose or ():
        ident, _, value = pair.rpartition("=")
        if ident not in known or value not in ("here", "there", "apart"):
            raise _Refused(f"--choose takes ID=here, ID=there or ID=apart with an id of the list: {pair}")
        chosen[ident] = value
    return chosen


def _share(service: Any, args: Any) -> int:
    """compare, share and sync: what differs, and with agreement the change."""
    computer = _computer(service.ask("GET"), args.computer)
    body: dict[str, Any] = {}
    kinds = _kinds(getattr(args, "share", None))
    if kinds is not None:
        body["kinds"] = kinds
    verb = args.computers_verb
    if verb != "sync":
        found = service.ask("POST", f"/machines/{computer['id']}/compare", body)
        body["choices"] = _choices(args, found)
        if verb == "compare":
            if args.json:
                emit_json(found)
            else:
                _print_comparison(found, body["choices"])
            return 0
        if not args.json:
            _print_comparison(found, body["choices"])
        if not _agreed(args, f"Make this computer and {computer['name']} the same, and keep them so?"):
            return 1
        body["on"] = True
    done = service.ask("POST", f"/machines/{computer['id']}/sync", body)
    if args.json:
        emit_json(done)
        return 1 if done["refused"] else 0
    fresh = done.get("worked_at") == done.get("at")
    print(f"{done.get('sent', 0) if fresh else 0} sent, {done.get('fetched', 0) if fresh else 0} received.")
    for row in done["refused"]:
        print(f"  not written: {row['label']}: {row['message'] or row['reason']}", file=sys.stderr)
    if done["waiting"] or done["removals"]:
        print(f"{len(done['waiting']) + done['removals']} wait for your choice: openprogram computers share {computer['id']}")
    if done.get("run") and fresh:
        print(f"`openprogram computers undo {done['run']}` takes it back.")
    return 1 if done["refused"] else 0


def _undo(service: Any, args: Any) -> int:
    runs = [run for run in service.ask("GET")["runs"] if not run["undone"] and args.run in (None, run["id"])]
    if not runs:
        raise _Refused("there is no such run to undo")
    run = runs[0]
    if not args.json:
        print(f"{run['id']}  {_ago(run['at'])}  {run['name']}: " + ", ".join(str(item["label"]) for item in run["items"][:8]))
    if not _agreed(args, "Put back what it replaced? Those items then stay different on the two computers."):
        return 1
    back = service.ask("POST", f"/runs/{run['id']}/undo")
    if args.json:
        emit_json(back)
        return 0
    print(f"{back['undone']} put back." + (f" Changed since, and kept: {', '.join(back['kept'])}" if back["kept"] else ""))
    return 0


def _choice(args: Any, plan: dict[str, Any]) -> dict[str, Any]:
    if args.folder and args.project in (None, "new"):
        return {"how": "new", "path": args.folder}
    if args.project is None:
        return plan["choices"][0]
    found = next((choice for choice in plan["choices"] if choice["how"] == args.project), None)
    if found is None:
        raise _Refused(f"--project can be {', '.join(choice['how'] for choice in plan['choices'])} here")
    return found


def _where(choice: dict[str, Any]) -> str:
    return {"forward": f"into the project at {choice.get('path')}", "worktree": f"in a worktree beside {choice.get('path')}",
            "new": f"in the new folder {choice.get('path')}", "none": "the conversation alone"}[choice["how"]]


def _move(service: Any, args: Any) -> int:
    computer = _computer(service.ask("GET"), args.computer)
    asked = {"session_id": args.session, "machine_id": computer["id"], "way": "there" if args.computers_verb == "move" else "here"}
    plan = service.ask("POST", "/moves/plan", asked)
    if plan["refused"]:
        raise _Refused(plan["refused"]["message"])
    choice = dict(_choice(args, plan))
    offered = [row["path"] for row in plan.get("ignored_files") or ()]
    if args.ignored:
        unknown = [name for name in args.ignored if name not in offered]
        if unknown or choice["how"] == "none":
            raise _Refused(f"{', '.join(unknown or args.ignored)} cannot go along; " + (
                f"these files that Git ignores can: {', '.join(offered)}" if offered and choice["how"] != "none"
                else "no files do here" if choice["how"] == "none"
                else "there is none to take, or the connection is not encrypted"))
        choice["ignored"] = args.ignored
    if not args.json:
        target = computer["name"] if asked["way"] == "there" else "this computer"
        print(f"{plan['title'] or args.session}\n  to {target}, {_where(choice)}")
        for note in plan["notes"]:
            print(f"  {note['text']}")
        if args.ignored:
            print(f"  All the same these go along: {', '.join(args.ignored)}")
        elif offered and choice["how"] != "none":
            print(f"  --ignored NAME takes one along: {', '.join(offered)}")
    if not _agreed(args, "Move it? The copy it came from is archived."):
        return 1
    return _follow(service, args, service.ask("POST", "/moves", {**asked, "choice": choice}))


def _follow(service: Any, args: Any, move: dict[str, Any]) -> int:
    said: list[str] = []

    def show(now: dict[str, Any]) -> None:
        stage = _STAGES.get(now["stage"], "")
        if not args.json and stage and stage not in said:
            said.append(stage)
            print(f"  {stage}…", flush=True)
    try:
        move = service.wait(move, show)
    except KeyboardInterrupt:
        if isinstance(service, _Worker):
            raise _Refused(f"it goes on in the worker; `openprogram computers cancel {move['id']}` stops it") from None
        raise _Refused(f"interrupted; `openprogram computers again {move['id']}` goes on, "
                       f"`openprogram computers cancel {move['id']}` gives it up") from None
    if args.json:
        emit_json(move)
        return 0 if move["state"] == "done" else 1
    if move["state"] != "done":
        raise _Refused(f"{move.get('message') or move['state']}. `openprogram computers again {move['id']}` goes on, "
                       f"`openprogram computers cancel {move['id']}` gives it up.")
    print(f"It is the conversation {move['new_session_id']} {'on ' + move['name'] if move['way'] == 'there' else 'here'}.")
    if move.get("archived") is False:
        print("  The project's files were changed where it came from before the move was complete. The changes did not go along, "
              "so the conversation is on both computers now." if move.get("files_changed") else
              "  It went on where it was meanwhile, so it is on both computers now.")
    project = move.get("project") or {}
    if project.get("folder"):
        print(f"  project folder: {project['folder']}")
    if (project.get("ignored") or {}).get("kept"):
        print(f"  there already, and kept: {', '.join(project['ignored']['kept'])}")
    return 0


def dispatch(args: Any) -> int:
    """Run ``openprogram computers <verb>``; the exit code."""
    from openprogram.interfaces.cli.commands.conversations.session_receipts import WorkerError

    verb = args.computers_verb or "list"
    args.json = getattr(args, "json", False)
    try:
        service = _service()
        if verb == "list":
            return _list(service, args)
        if verb in ("compare", "share", "sync"):
            return _share(service, args)
        if verb == "off":
            computer = _computer(service.ask("GET"), args.computer)
            service.ask("PATCH", f"/machines/{computer['id']}", {"on": False})
            print(f"Off for {computer['name']}. What was shared stays on both.")
            return 0
        if verb == "undo":
            return _undo(service, args)
        if verb in ("move", "fetch"):
            return _move(service, args)
        if verb == "stay":
            service.ask("POST", "/stay", {"session_id": args.session})
            print("The copy here is used again. The one on the other computer stays.")
            return 0
        move = service.ask("POST", f"/moves/{args.move}/{verb}")
        if verb == "again":
            return _follow(service, args, move)
        print("Cancelled.")
        return 0
    except (_Refused, WorkerError) as exc:
        return emit_error(str(exc), as_json=args.json)


__all__ = ["dispatch"]
