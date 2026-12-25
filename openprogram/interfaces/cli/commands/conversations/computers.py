"""``openprogram computers`` — the same setup on your paired computers, and conversations that move between them.

A running worker does the work, so that open pages follow and new MCP
servers start at once; without one it is done here. Pairing itself is
Settings → Devices, or ``openprogram machines``.
"""
from __future__ import annotations

import sys
import time
from typing import Any

from openprogram.host._platform.language import read, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json

_TIMEOUT = 1900.0
_KINDS = {"settings": ("Settings", "设置"), "skills": ("Skills", "技能"), "commands": ("Commands", "命令"),
          "mcp": ("MCP servers", "MCP 服务器"), "instructions": ("Instructions", "指令"),
          "models": ("Model services", "模型服务"), "keys": ("Keys", "密钥")}
_NOTICES = {
    "keys_off": ("{name} does not give out its keys. Allow it there: openprogram config set own_computers.give_keys true",
                 "{name} 未允许复制密钥。请在那台电脑上允许：openprogram config set own_computers.give_keys true"),
    "not_mine_there": ("Keys are left out: this computer is not among your devices on {name}. Say there in Settings > Devices that it is yours.",
                       "不包含密钥：在 {name} 上，这台电脑不在你的设备中。请在那台电脑的“设置 > 设备”中确认它是你的。"),
    "not_encrypted": ("Keys are left out: {name} is reached without encryption.", "不包含密钥：与 {name} 的连接没有加密。"),
    "unreadable_here": ("{kind}: the file on this computer is damaged, so nothing of it is changed on either one.",
                        "{kind}：这台电脑上的文件已损坏，因此两台电脑上都不改动它。"),
    "unreadable_there": ("{kind}: the file on {name} is damaged, so nothing of it is changed on either one.",
                         "{kind}：{name} 上的文件已损坏，因此两台电脑上都不改动它。"),
}
_STAGES = {"packing": ("collecting", "正在整理"), "sending": ("transferring", "正在传输"),
           "arriving": ("putting in place", "正在写入"), "leaving": ("finishing", "正在完成")}
#: The states of a move in Chinese; in English the state is its own word.
_MOVE_STATES_ZH = {"running": "正在移动", "done": "已完成", "failed": "失败", "cancelled": "已取消", "interrupted": "已中断"}


class _Refused(Exception):
    pass


class _Worker:
    """The running worker, over its own routes."""

    def __init__(self, endpoint: Any) -> None:
        self._endpoint = endpoint

    def ask(self, method: str, path: str = "", body: Any = None) -> dict[str, Any]:
        from openprogram.interfaces.cli import worker_client
        from openprogram.interfaces.cli.commands.conversations.sessions import _worker_http

        code, answer = _worker_http(self._endpoint, method, f"/api/own-computers{path}", body, timeout=_TIMEOUT)
        if code != 200 or not isinstance(answer, dict):
            raise _Refused(tr((answer.get("error") if isinstance(answer, dict) else "") or f"the worker answered {code}",
                              worker_client.problem(answer, f"Worker 返回了 {code}")))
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
        from openprogram.operations.own_computers.words import in_chinese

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
            chinese = in_chinese(getattr(exc, "reason", "") or exc.code, getattr(exc, "name", ""))
            raise _Refused(tr(exc.message, chinese or exc.message)) from exc
        except NoSuchConversation as exc:
            raise _Refused(tr(f"no such conversation: {exc}", f"没有这个对话：{exc}")) from exc
        except LookupError as exc:
            raise _Refused(tr(f"no longer there: {exc}", f"已不存在：{exc}")) from exc

    def wait(self, move: dict[str, Any], show: Any) -> dict[str, Any]:
        from openprogram.operations.own_computers import moves

        show(move)
        return moves.carry(move["id"])


def _service() -> Any:
    from openprogram.interfaces.cli.commands.conversations.sessions import _try_worker_endpoint
    endpoint = _try_worker_endpoint()
    return _Here() if endpoint is None else _Worker(endpoint)


def _whose(computers: list[dict[str, str]]) -> str:
    names = tr(" and ", "、").join(computer["name"] for computer in computers)
    return tr(f"nobody has said yet whether {names} {'is' if len(computers) == 1 else 'are'} yours; answer that in Settings > Devices, "
              "or pair again if nothing is asked there",
              f"尚未确认 {names} 是不是你的；请在“设置 > 设备”中回答，如果那里没有提问，请重新配对")


def _computer(state: dict[str, Any], named: str | None) -> dict[str, Any]:
    computers = state["computers"]
    if not computers:
        if state["not_asked"]:
            raise _Refused(_whose(state["not_asked"]))
        raise _Refused(tr("no other computer of yours is paired; pair one in Settings > Devices",
                          "还没有配对你的其他电脑；请在“设置 > 设备”中配对"))
    names = tr(", ", "、").join(computer["name"] for computer in computers)
    if named is None:
        if len(computers) == 1:
            return computers[0]
        raise _Refused(tr("name one of: ", "请指定其中一台：") + names)
    found = [computer for computer in computers if named.casefold() in (computer["id"].casefold(), computer["name"].casefold())]
    if len(found) != 1:
        raise _Refused(tr(f"no paired computer {named!r}; there are: ", f"没有已配对的电脑 {named!r}；现有：") + names)
    return found[0]


def _ago(at: Any) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(at or 0)))


def _kinds(text: str | None) -> list[str] | None:
    if text is None:
        return None
    kinds = [part.strip() for part in text.split(",") if part.strip()]
    unknown = [kind for kind in kinds if kind not in _KINDS]
    if unknown or not kinds:
        raise _Refused(tr(f"--share takes some of {', '.join(_KINDS)}", f"--share 的可选值：{', '.join(_KINDS)}"))
    return kinds


def _agreed(args: Any, question: str) -> bool:
    if args.yes:
        return True
    if args.json or not sys.stdin.isatty():
        raise _Refused(tr("nothing was changed; add --yes to go ahead", "没有任何改动；要继续请加 --yes"))
    print(f"\n{question} [y/N] ", end="", flush=True)
    answer = sys.stdin.readline()
    if not answer:
        # Windows calls its null device a terminal; nobody is there to answer.
        raise _Refused(tr("nothing was changed; add --yes to go ahead", "没有任何改动；要继续请加 --yes"))
    if answer.strip().lower() in ("y", "yes"):
        return True
    print(tr("Nothing was changed.", "没有任何改动。"))
    return False


def _list(service: Any, args: Any) -> int:
    state = service.ask("GET")
    if args.json:
        emit_json(state)
        return 0
    if state["not_asked"]:
        said = _whose(state["not_asked"])
        print(tr(f"{said[0].upper()}{said[1:]}.", f"{said}。"))
    elif not state["computers"]:
        print(tr("No other computer of yours is paired. Pair one in Settings > Devices.",
                 "还没有配对你的其他电脑。请在“设置 > 设备”中配对。"))
    for computer in state["computers"]:
        last = computer["last"] or {}
        checked = _ago(last.get("worked_at"))
        said = (tr("off", "未共享") if not computer["on"] else read(last, "message") if last.get("error") else
                tr(f"same setup, checked {checked}", f"配置相同，检查时间 {checked}") if last.get("worked_at")
                else tr("not compared yet", "尚未比较"))
        print(f"{computer['name']}  ({computer['id']})\n  {said}")
        if computer["on"]:
            print(tr("  shares " + ", ".join(_KINDS[kind][0].lower() for kind in computer["kinds"]),
                     "  共享：" + "、".join(_KINDS[kind][1] for kind in computer["kinds"])))
        if computer["waiting"]:
            print(tr(f"  {computer['waiting']} wait for your choice: openprogram computers compare {computer['id']}",
                     f"  {computer['waiting']} 项等待选择：openprogram computers compare {computer['id']}"))
    for run in state["runs"][:5]:
        direction = tr(f"changed here by {run['name']}: {run['fetched']}", f"由 {run['name']} 更新：{run['fetched']} 项") if run["from_there"] else (
            tr(f"{run['name']}: {run['sent']} sent, {run['fetched']} received",
               f"{run['name']}：发送 {run['sent']} 项，接收 {run['fetched']} 项"))
        print(f"{run['id']}  {_ago(run['at'])}  {direction}{tr('  undone', '  已撤销') if run['undone'] else ''}")
    for move in state["moves"][:5]:
        there, title = move["way"] == "there", move["title"] or move["session_id"]
        print(tr(f"{move['id']}  {title} {'to' if there else 'from'} {move['name']}: {move['state']}",
                 f"{move['id']}  {title} {'移到' if there else '移自'} {move['name']}：{_MOVE_STATES_ZH.get(move['state'], move['state'])}")
              + (tr(", ", "，") + read(move, "message") if move.get("message") else ""))
    return 0


_SIGNS = {"send": "->", "fetch": "<-", "choose": "??", "stay": "  "}


def _print_comparison(found: dict[str, Any], choices: dict[str, str]) -> None:
    name, kind = found["name"], ""
    for notice in found["notices"]:
        what, _, part = notice.partition(":")
        print(tr(*_NOTICES.get(what, (notice, notice))).format(name=name, kind=tr(*_KINDS.get(part, (part, part)))))
    for row in found["rows"]:
        if row["kind"] != kind:
            kind = row["kind"]
            print(f"\n{tr(*_KINDS[kind])}")
        removed = (row["action"] == "send" and not row["on_here"]) or (row["action"] == "fetch" and not row["on_there"])
        said = read(row, "reason_text") if row["action"] == "stay" else {
            "send": tr(f"removed on {name}", f"从 {name} 移除") if removed else tr(f"goes to {name}", f"发送到 {name}"),
            "fetch": tr("removed here", "从这台电脑移除") if removed else tr("comes here", "接收到这台电脑"),
            "choose": tr("different on both", "两台不同")}[row["action"]]
        if choices.get(row["id"]):
            said += tr("; ", "；") + choices[row["id"]]
        without = tr(f" (without {', '.join(row['secrets'])})", f"（不含 {'、'.join(row['secrets'])}）") if row["secrets"] else ""
        print(f" {_SIGNS[row['action']]} {read(row, 'label')}{tr(': ', '：')}{said}{without}\n      {row['id']}")
    print(tr(f"\n{found['same']} the same.", f"\n{found['same']} 项相同。"))


def _choices(args: Any, found: dict[str, Any]) -> dict[str, str]:
    known = {row["id"]: row for row in found["rows"]}
    chosen = {ident: args.all for ident, row in known.items() if row["action"] == "choose"} if args.all else {}
    for pair in args.choose or ():
        ident, _, value = pair.rpartition("=")
        if ident not in known or value not in ("here", "there", "apart"):
            raise _Refused(tr(f"--choose takes ID=here, ID=there or ID=apart with an id of the list: {pair}",
                              f"--choose 接受 ID=here、ID=there 或 ID=apart，ID 取自列表：{pair}"))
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
        if not _agreed(args, tr(f"Make this computer and {computer['name']} the same, and keep them so?",
                                f"让这台电脑与 {computer['name']} 使用相同配置，并保持同步？")):
            return 1
        body["on"] = True
    done = service.ask("POST", f"/machines/{computer['id']}/sync", body)
    if args.json:
        emit_json(done)
        return 1 if done["refused"] else 0
    fresh = done.get("worked_at") == done.get("at")
    sent, fetched = (done.get("sent", 0), done.get("fetched", 0)) if fresh else (0, 0)
    print(tr(f"{sent} sent, {fetched} received.", f"发送 {sent} 项，接收 {fetched} 项。"))
    for row in done["refused"]:
        label, why = read(row, "label"), read(row, "message") or row["reason"]
        print(tr(f"  not written: {label}: {why}", f"  未写入：{label}：{why}"), file=sys.stderr)
    if done["waiting"] or done["removals"]:
        waiting = len(done["waiting"]) + done["removals"]
        print(tr(f"{waiting} wait for your choice: openprogram computers share {computer['id']}",
                 f"{waiting} 项等待选择：openprogram computers share {computer['id']}"))
    if done.get("run") and fresh:
        print(tr(f"`openprogram computers undo {done['run']}` takes it back.", f"撤销：`openprogram computers undo {done['run']}`"))
    return 1 if done["refused"] else 0


def _undo(service: Any, args: Any) -> int:
    runs = [run for run in service.ask("GET")["runs"] if not run["undone"] and args.run in (None, run["id"])]
    if not runs:
        raise _Refused(tr("there is no such run to undo", "没有可以撤销的这次改动"))
    run = runs[0]
    if not args.json:
        print(f"{run['id']}  {_ago(run['at'])}  {run['name']}" + tr(": ", "：")
              + tr(", ", "、").join(str(read(item, "label")) for item in run["items"][:8]))
    if not _agreed(args, tr("Put back what it replaced? Those items then stay different on the two computers.",
                            "恢复这次改动所替换的内容？之后这些项目在两台电脑上保持不同。")):
        return 1
    back = service.ask("POST", f"/runs/{run['id']}/undo")
    if args.json:
        emit_json(back)
        return 0
    print(tr(f"{back['undone']} put back.", f"已恢复 {back['undone']} 项。")
          + (tr(f" Changed since, and kept: {', '.join(back['kept'])}", f"之后有改动、因此保留：{'、'.join(back['kept'])}")
             if back["kept"] else ""))
    return 0


def _choice(args: Any, plan: dict[str, Any]) -> dict[str, Any]:
    if args.folder and args.project in (None, "new"):
        return {"how": "new", "path": args.folder}
    if args.project is None:
        return plan["choices"][0]
    found = next((choice for choice in plan["choices"] if choice["how"] == args.project), None)
    if found is None:
        offered = ", ".join(choice["how"] for choice in plan["choices"])
        raise _Refused(tr(f"--project can be {offered} here", f"--project 在这里的可选值：{offered}"))
    return found


def _where(choice: dict[str, Any]) -> str:
    path = choice.get("path")
    return {"forward": tr(f"into the project at {path}", f"放入 {path} 的项目"),
            "worktree": tr(f"in a worktree beside {path}", f"放在 {path} 旁的 worktree 中"),
            "new": tr(f"in the new folder {path}", f"放入新文件夹 {path}"),
            "none": tr("the conversation alone", "仅移动对话")}[choice["how"]]


def _move(service: Any, args: Any) -> int:
    computer = _computer(service.ask("GET"), args.computer)
    asked = {"session_id": args.session, "machine_id": computer["id"], "way": "there" if args.computers_verb == "move" else "here"}
    plan = service.ask("POST", "/moves/plan", asked)
    if plan["refused"]:
        raise _Refused(read(plan["refused"], "message"))
    choice = dict(_choice(args, plan))
    offered = [row["path"] for row in plan.get("ignored_files") or ()]
    if args.ignored:
        unknown = [name for name in args.ignored if name not in offered]
        if unknown or choice["how"] == "none":
            comma = tr(", ", "、")
            raise _Refused(tr(f"{comma.join(unknown or args.ignored)} cannot go along; ",
                              f"{comma.join(unknown or args.ignored)} 不能一起移动；") + (
                tr("no files do here", "这里不移动任何文件") if choice["how"] == "none"
                else tr(f"these files that Git ignores can: {comma.join(offered)}", f"可以一起移动的 Git 忽略文件：{comma.join(offered)}")
                if offered
                else tr("there is none to take, or the connection is not encrypted", "没有可以移动的文件，或连接没有加密")))
        choice["ignored"] = args.ignored
    if not args.json:
        target = computer["name"] if asked["way"] == "there" else tr("this computer", "这台电脑")
        print(f"{plan['title'] or args.session}\n" + tr(f"  to {target}, {_where(choice)}", f"  移到 {target}，{_where(choice)}"))
        for note in plan["notes"]:
            print(f"  {read(note, 'text')}")
        if args.ignored:
            print(tr(f"  All the same these go along: {', '.join(args.ignored)}", f"  仍会一起移动：{'、'.join(args.ignored)}"))
        elif offered and choice["how"] != "none":
            print(tr(f"  --ignored NAME takes one along: {', '.join(offered)}",
                     f"  用 --ignored 文件名 可以一起移动：{'、'.join(offered)}"))
    if not _agreed(args, tr("Move it? The copy it came from is archived.", "移动它吗？原来的那一份会归档。")):
        return 1
    return _follow(service, args, service.ask("POST", "/moves", {**asked, "choice": choice}))


def _follow(service: Any, args: Any, move: dict[str, Any]) -> int:
    said: list[str] = []

    def show(now: dict[str, Any]) -> None:
        stage = tr(*_STAGES.get(now["stage"], ("", "")))
        if not args.json and stage and stage not in said:
            said.append(stage)
            print(f"  {stage}…", flush=True)
    try:
        move = service.wait(move, show)
    except KeyboardInterrupt:
        if isinstance(service, _Worker):
            raise _Refused(tr(f"it goes on in the worker; `openprogram computers cancel {move['id']}` stops it",
                              f"移动会在 Worker 中继续；停止：`openprogram computers cancel {move['id']}`")) from None
        raise _Refused(tr(f"interrupted; `openprogram computers again {move['id']}` goes on, "
                          f"`openprogram computers cancel {move['id']}` gives it up",
                          f"已中断；继续：`openprogram computers again {move['id']}`，"
                          f"取消移动：`openprogram computers cancel {move['id']}`")) from None
    if args.json:
        emit_json(move)
        return 0 if move["state"] == "done" else 1
    if move["state"] != "done":
        why = str(read(move, "message") or _MOVE_STATES_ZH.get(move["state"], move["state"])).rstrip("。")
        raise _Refused(tr(f"{move.get('message') or move['state']}. `openprogram computers again {move['id']}` goes on, "
                          f"`openprogram computers cancel {move['id']}` gives it up.",
                          f"{why}。继续：`openprogram computers again {move['id']}`，"
                          f"取消移动：`openprogram computers cancel {move['id']}`。"))
    there = move["way"] == "there"
    print(tr(f"It is the conversation {move['new_session_id']} {'on ' + move['name'] if there else 'here'}.",
             f"它现在是{' ' + move['name'] + ' ' if there else '这台电脑'}上的对话 {move['new_session_id']}。"))
    if move.get("archived") is False:
        print(tr("  The project's files were changed where it came from before the move was complete. The changes did not go along, "
                 "so the conversation is on both computers now.",
                 "  移动完成之前，原来那台电脑上的项目文件有改动。这些改动没有一起移动，因此两台电脑上各有一份对话。")
              if move.get("files_changed") else
              tr("  It went on where it was meanwhile, so it is on both computers now.",
                 "  期间原对话又有新消息，因此两台电脑上各有一份。"))
    project = move.get("project") or {}
    if project.get("folder"):
        print(tr(f"  project folder: {project['folder']}", f"  项目文件夹：{project['folder']}"))
    if (project.get("ignored") or {}).get("kept"):
        print(tr(f"  there already, and kept: {', '.join(project['ignored']['kept'])}",
                 f"  那里已有、因此保留：{'、'.join(project['ignored']['kept'])}"))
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
            print(tr(f"Off for {computer['name']}. What was shared stays on both.",
                     f"已对 {computer['name']} 关闭。已共享的内容保留在两台电脑上。"))
            return 0
        if verb == "undo":
            return _undo(service, args)
        if verb in ("move", "fetch"):
            return _move(service, args)
        if verb == "stay":
            service.ask("POST", "/stay", {"session_id": args.session})
            print(tr("The copy here is used again. The one on the other computer stays.",
                     "重新使用这里的副本。另一台电脑上的那一份保留。"))
            return 0
        move = service.ask("POST", f"/moves/{args.move}/{verb}")
        if verb == "again":
            return _follow(service, args, move)
        print(tr("Cancelled.", "已取消。"))
        return 0
    except (_Refused, WorkerError) as exc:
        return emit_error(str(exc), as_json=args.json)


__all__ = ["dispatch"]
