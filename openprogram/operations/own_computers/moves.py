"""Moving a conversation to a paired computer, or from there to this one.

This computer holds the credential, so it carries both ways: it asks what
would happen (:func:`plan`), and then packs or lets pack, brings the files
over in parts, lets the receiving side make the conversation, and marks the
one that was left. Each step can be done again, so a move that broke off
goes on where it was. Until the receiving side has made the conversation a
move can be cancelled, and then nothing of it is left on either computer.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from openprogram.host.machines import canonical_id, here

from . import arrivals, conversation, departures, kept, project_files
from .computer import Away, Computer, is_encrypted
from .departures import CannotGo
from .words import in_chinese

_log = logging.getLogger(__name__)

#: Which way: to the paired computer, or from there to this one.
THERE, HERE = "there", "here"
FORWARD, WORKTREE, NEW, NONE = "forward", "worktree", "new", "none"
RUNNING, DONE, FAILED, CANCELLED, INTERRUPTED = "running", "done", "failed", "cancelled", "interrupted"
#: Packing or placing a large project takes the other computer a while.
_WORK_SECONDS = 1800.0
_KEPT_SECONDS = 30 * 86400.0
#: Another try after the connection broke, within one run of a move.
_TRIES = 4
#: So long after it was noted a move of this process may still be about to begin.
_BEGINS_SECONDS = 5.0
_carrying: dict[str, threading.Event] = {}
_lock = threading.Lock()


class _Cancelled(Exception):
    pass


# --- what would happen -----------------------------------------------------------------------

def _note(code: str, text: str, text_zh: str) -> dict[str, str]:
    return {"code": code, "text": text, "text_zh": text_zh}


def _notes(leaves: Mapping[str, Any], arrives: Mapping[str, Any], name: str, open_way: bool) -> list[dict[str, str]]:
    """What stays, or is different there, in words."""
    project, found = leaves["project"], []
    kind = project.get("kind")
    if kind == "elsewhere":
        found.append(_note("elsewhere", f"The project {project.get('project')} is on another machine that only {leaves['computer']} reaches; it stays.",
                           f"项目 {project.get('project')} 在只有 {leaves['computer']} 能连接的另一台机器上，不会移动。"))
    elif kind == "missing":
        found.append(_note("missing", f"The project folder {project.get('folder')} is not there, so no files go along.",
                           f"项目文件夹 {project.get('folder')} 不存在，因此没有文件随会话移动。"))
    elif kind == "no_git" or arrives.get("places") and arrives["places"].get("refused") == "no_git":
        found.append(_note("no_git", "Git is not installed on both computers, so the project's files stay.",
                           "并非两台电脑都安装了 Git，因此项目文件不会移动。"))
    elif kind in ("git", "plain") and project.get("too_large"):
        found.append(_note("too_large", "The project's files that are in no commit are larger than 4 GB, or too many, so its files stay. Let Git ignore what need not go along.",
                           "项目中未提交的文件超过 4 GB 或数量过多，因此项目文件不会移动。请让 Git 忽略不需要移动的文件。"))
    elif kind == "git":
        if project.get("ignored"):
            names = ", ".join(project["ignored"][:5]) + (" …" if project["ignored_count"] > 5 else "")
            found.append(_note("ignored", f"Files that Git ignores stay: {names}", f"Git 忽略的文件不会移动：{names}"))
        if project.get("busy"):
            found.append(_note("busy", "A merge or rebase is not finished. Its files go along as they are, the operation itself does not.",
                               "有未完成的合并或变基。文件会按现状移动，该操作本身不会。"))
        if project.get("lfs"):
            found.append(_note("lfs", "Large files kept by Git LFS stay; fetch them there with “git lfs pull”.",
                               "由 Git LFS 保存的大文件不会移动；请在那台电脑上运行 git lfs pull 获取。"))
        if project.get("submodules"):
            found.append(_note("submodules", "The files of Git submodules stay; fetch them there with “git submodule update --init”.",
                               "Git 子模块中的文件不会移动；请在那台电脑上运行 git submodule update --init 获取。"))
        if project.get("stashes"):
            found.append(_note("stashes", "Git stashes stay.", "Git 贮藏（stash）不会移动。"))
        if project.get("shallow"):
            found.append(_note("shallow", "This is a shortened clone, so the files go along without the history.",
                               "这是一个浅克隆，因此只移动文件，不移动历史。"))
    elif kind == "plain":
        found.append(_note("plain", "The folder has no Git history. All of its files are copied, as one commit.",
                           "该文件夹没有 Git 历史。其中的所有文件会作为一次提交复制过去。"))
    if project.get("nested") and not project.get("too_large"):
        names = ", ".join(project["nested"][:5]) + (" …" if len(project["nested"]) > 5 else "")
        found.append(_note("nested", f"Git repositories inside the folder stay: {names}", f"文件夹中的其他 Git 仓库不会移动：{names}"))
    if leaves.get("background"):
        found.append(_note("background", f"{leaves['background']} background task(s) still run and stay on {leaves['computer']}.",
                           f"仍有 {leaves['background']} 个后台任务在运行，它们留在 {leaves['computer']} 上。"))
    if leaves.get("scheduled"):
        there = arrives.get("computer") or name
        found.append(_note("scheduled", f"{leaves['scheduled']} scheduled task(s) or reminder(s) of this conversation stay on {leaves['computer']}, where it is archived, so they no longer work in it. Set them again on {there}.",
                           f"此会话的 {leaves['scheduled']} 个定时任务或提醒留在 {leaves['computer']} 上；会话在那里归档后，它们不会再在会话中运行。请在 {there} 上重新设置。"))
    if leaves.get("workdirs"):
        found.append(_note("workdirs", "The further folders of the conversation stay; add them again there.",
                           "会话的其他工作文件夹不会移动；请在那台电脑上重新添加。"))
    used, lacking = leaves.get("uses") or {}, arrives.get("lacking") or ()
    to = arrives.get("computer") or name
    if "harness" in lacking:
        found.append(_note("harness", f"{used.get('harness')} is not set up on {to}; it goes on with the model chosen there.",
                           f"{to} 上没有设置 {used.get('harness')}；会话将使用那台电脑上选择的模型继续。"))
    if "model" in lacking:
        model = "/".join(part for part in (used.get("provider"), used.get("model")) if part)
        found.append(_note("model", f"{model} is not set up on {to}; it goes on with the model chosen there.",
                           f"{to} 上没有设置 {model}；会话将使用那台电脑上选择的模型继续。"))
    if "agent" in lacking:
        found.append(_note("agent", f"The agent {used.get('agent')} is not on {to}; it goes on with the main agent.",
                           f"{to} 上没有 Agent {used.get('agent')}；会话将使用主 Agent 继续。"))
    if open_way:
        found.append(_note("open_way", "The two are connected without encryption in this network. Switch on Anywhere in Settings > Devices on the other computer for an encrypted connection.",
                           "两台电脑在本网络中的连接没有加密。要使用加密连接，请在另一台电脑的“设置 > 设备”中打开“任何地方”。"))
    return found


def _choices(leaves: Mapping[str, Any], places: Optional[Mapping[str, Any]], forward: bool) -> list[dict[str, Any]]:
    """Where the project can go, the first one suggested."""
    found = []
    if places and not places.get("refused"):
        there = places.get("here")
        if there:
            if forward:
                found.append({"how": FORWARD, "project_id": there["project_id"], "name": there["name"], "path": there["path"],
                              **({"tree": there["tree"]} if there.get("tree") else {})})
            if not there.get("tree"):
                found.append({"how": WORKTREE, "project_id": there["project_id"], "name": there["name"], "path": there["path"],
                              "changes": there["changes"]})
        found.append({"how": NEW, "path": places.get("new") or "", "name": leaves["project"].get("name") or ""})
    found.append({"how": NONE})
    return found


def _open_way(other: Computer) -> bool:
    """Whether others in the network could read what goes to it, by the address that answered."""
    return not is_encrypted(other.route)


def _look(other: Computer, session_id: str, way: str) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """What the leaving side has, what the arriving side says to it, and whether its project only has to go forward."""
    if way == THERE:
        leaves = departures.describe(session_id)
        arrives = other.ask("POST", "/arrivals/look", leaves)
        place = (arrives.get("places") or {}).get("here")
        return leaves, arrives, bool(place) and project_files.can_go_forward(leaves["project"]["folder"], leaves["project"], place)
    leaves = other.ask("POST", "/departures/look", {"session_id": session_id})
    arrives = arrivals.look(leaves)
    place = (arrives.get("places") or {}).get("here")
    return leaves, arrives, bool(place) and bool(other.ask(
        "POST", "/departures/look", {"session_id": session_id, "place": place})["forward"])


def plan(session_id: str, machine_id: str, way: str = THERE) -> dict[str, Any]:
    """What a move would take along, where its project could go, and what stays. Nothing is written."""
    other = Computer(machine_id)
    leaves, arrives, forward = _look(other, session_id, way)
    project = leaves["project"]
    return {
        "session_id": session_id, "machine_id": machine_id, "way": way, "title": leaves["title"], "name": other.name,
        "size": leaves["size"],
        "refused": leaves["refused"] and {**leaves["refused"], "message_zh": in_chinese(leaves["refused"]["code"], leaves["computer"])},
        "project": {key: project.get(key) for key in ("kind", "project", "folder", "branch", "changed", "untracked", "files", "bytes")},
        # Such files often hold keys, so they go only where nobody else can read them.
        "ignored_files": [] if project.get("too_large") or not other.can_encrypt else project.get("ignored_files") or [],
        "choices": _choices(leaves, arrives.get("places"), forward),
        "notes": _notes(leaves, arrives, other.name, _open_way(other)),
    }


# --- moving ------------------------------------------------------------------------------------------

def _save(move: dict[str, Any], **facts: Any) -> None:
    move.update(facts, at=time.time())
    kept.save_move(move)


def start(session_id: str, machine_id: str, way: str, choice: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """Note a move that was agreed to. :func:`carry` does it."""
    if way not in (THERE, HERE):
        raise ValueError(way)
    for move in recent():
        if move["session_id"] != session_id or move["state"] in (DONE, CANCELLED):
            continue
        if canonical_id(move["machine_id"]) == canonical_id(machine_id) and (move["state"] == RUNNING or move.get("arrived")):
            return move     # a second click, or one that is there and only has to be marked here
        if move["state"] == RUNNING:
            raise CannotGo("moving", f"It is on its way to {move['name']}. Wait for that, or cancel it in Settings > Devices.")
        cancel(move["id"])      # an earlier try, or trying it again later would make a second copy
    other = Computer(machine_id)
    ignored = [str(name) for name in choice.get("ignored") or ()] if choice else []
    chosen = {key: str(choice[key]) for key in ("how", "project_id", "path", "tree") if choice.get(key)} if choice else {}
    if chosen.get("how") not in (FORWARD, WORKTREE, NEW):
        chosen = {}
    elif ignored:
        if not other.can_encrypt:
            raise CannotGo("not_encrypted", f"Files that Git ignores go along only over an encrypted connection. Switch on Anywhere on {other.name}.")
        chosen["ignored"] = ignored
    leaves = departures.describe(session_id) if way == THERE else other.ask("POST", "/departures/look", {"session_id": session_id})
    if leaves["refused"]:
        raise CannotGo(leaves["refused"]["code"], leaves["refused"]["message"])
    kept.forget_old("moves", _KEPT_SECONDS)
    move = {"id": kept.new_id(), "session_id": session_id, "machine_id": machine_id, "name": other.name, "way": way,
            "title": leaves["title"], "choice": chosen or None, "state": RUNNING, "stage": "packing", "done": 0, "total": 0,
            "process": os.getpid(), "began": time.time()}
    _save(move)
    return move


def _take_on(move_id: str) -> tuple[dict[str, Any], Optional[threading.Event]]:
    """The move, and what stops it; None when it is over or on its way already."""
    move = kept.move(move_id)
    if move is None:
        raise LookupError(move_id)
    with _lock:
        if move_id in _carrying or move["state"] in (DONE, CANCELLED):
            return move, None
        # Noted before anybody is answered, who would still find how the last try ended.
        _save(move, state=RUNNING, process=os.getpid(), error=None, message=None, message_zh=None)
        stop = _carrying[move_id] = threading.Event()
    return move, stop


def carry(move_id: str) -> dict[str, Any]:
    """Do a move, or go on with one that broke off; returns when it is over, however it ended."""
    move, stop = _take_on(move_id)
    return move if stop is None else _carry_out(move, stop)


def _carry_out(move: dict[str, Any], stop: threading.Event) -> dict[str, Any]:
    def failed(code: str, message: str) -> dict[str, Any]:
        return {"state": FAILED, "error": code, "message": message, "message_zh": in_chinese(code, move["name"])}

    try:
        ended = _carry(move, stop)
    except _Cancelled:
        try:
            ended = _give_up(move)
        except CannotGo as exc:
            ended = failed(exc.code, exc.message)
    except (Away, CannotGo, project_files.NotPlaced) as exc:
        ended = failed(exc.reason if isinstance(exc, Away) and exc.code == "refused" and exc.reason else exc.code, exc.message)
    except conversation.NoSuchConversation:
        ended = failed("gone", "The conversation is no longer there.")
    except Exception as exc:  # noqa: BLE001 - said to the person, who can try again
        _log.warning("moving %s failed", move["session_id"], exc_info=True)
        ended = failed("failed", f"{type(exc).__name__}: {exc}")
    except BaseException:
        with _lock:
            _carrying.pop(move["id"], None)
        raise
    with _lock:
        # In one step, or somebody who asks in between finds a move that runs and that nobody carries.
        _carrying.pop(move["id"], None)
        _save(move, **ended)
    return move


def in_background(move_id: str) -> None:
    move, stop = _take_on(move_id)
    if stop is not None:
        threading.Thread(target=_carry_out, args=(move, stop), name="own-computers-move", daemon=True).start()


def _carry(move: dict[str, Any], stop: threading.Event) -> dict[str, Any]:
    """Do what is left of it; what to note at the end."""
    other, move_id, session_id, choice = Computer(move["machine_id"]), move["id"], move["session_id"], move["choice"]
    going = move["way"] == THERE
    ignored = list((choice or {}).get("ignored") or ())
    secret = {"encrypted": True} if ignored else {}

    def step(stage: str, **facts: Any) -> None:
        if stop.is_set():
            raise _Cancelled
        _save(move, stage=stage, **facts)

    if not move.get("arrived"):
        step("packing")
        leaves, arrives, _forward = _look(other, session_id, move["way"])
        known = (arrives.get("places") or {}).get("known") or [] if choice and choice["how"] != NEW else []
        if choice and choice["how"] == NEW and not choice.get("path"):
            choice["path"] = (arrives.get("places") or {}).get("new") or ""
        asked = {"session_id": session_id, "known": known, "with_project": bool(choice), "ignored": ignored}
        if going:
            offer = departures.prepare(move_id, **asked)
        else:
            offer = other.ask("POST", f"/departures/{move_id}", asked, seconds=_WORK_SECONDS, **secret)
        sizes = {name: int(file["size"]) for name, file in offer["files"].items()}
        step("sending", total=sum(sizes.values()))
        if going:
            have = other.ask("POST", "/arrivals", {"offer": offer, "choice": choice, "computer": here.own_name()})["have"]
        else:
            have = arrivals.begin(offer, choice, other.name)
        for name, size in sizes.items():
            at = int(have.get(name) or 0)
            while at < size:
                step("sending", done=sum(sizes[before] for before in sizes if before < name) + at)
                at = _again(stop, lambda at=at, name=name: (_send if going else _fetch)(other, move_id, name, at, secret))
        step("arriving", done=move["total"], finishing=True)
        if going:
            try:
                # Asked again it answers the same, and a computer that started again meanwhile goes on.
                arrived = _again(stop, lambda: other.ask("POST", f"/arrivals/{move_id}/finish", {}, seconds=_WORK_SECONDS))
            except Away as exc:
                if exc.code not in ("offline", "no_answer"):
                    _save(move, finishing=False)
                raise
        else:
            arrived = arrivals.finish(move_id)
        # From here on it is there: the rest only marks the one that was left. An earlier try may have brought the
        # files as they were then: with others here now, both conversations stay.
        tree = (offer.get("packed") or {}).get("tree")
        _note_arrived(move, arrived, changed=bool(tree and arrived.get("tree") and arrived["tree"] != tree))
    to = move["new_session_id"]
    last = -1 if move.get("files_changed") else int(move["arrived"].get("last") or -1)
    if going:
        left = departures.left(move_id, session_id, to=to, computer=other.name, machine_id=move["machine_id"], last_there=last)
        departures.answers.conversations_changed([to], machine_id=move["machine_id"])
    else:
        # It is here, so there is nothing to stop any more.
        left = _again(threading.Event(), lambda: other.ask("POST", f"/departures/{move_id}/left", {
            "session_id": session_id, "to": to, "computer": here.own_name(), "last_there": last}))
    return {"state": DONE, "stage": "done", "archived": bool(left.get("archived"))}


def _note_arrived(move: dict[str, Any], arrived: Mapping[str, Any], *, changed: bool = False) -> None:
    _save(move, arrived=arrived, new_session_id=arrived["session_id"], project=arrived.get("project"), stage="leaving",
          files_changed=changed)


def arrived_here(move_id: str, arrived: Mapping[str, Any]) -> None:
    """A conversation this computer was fetching is complete after all: mark the one it came from."""
    move = kept.move(move_id)
    if move is not None and move["way"] == HERE and move["state"] not in (DONE, CANCELLED) and not move.get("arrived"):
        _note_arrived(move, arrived)
        in_background(move_id)


def _again(stop: threading.Event, ask: Any) -> Any:
    """``ask`` once more, a little later, when the connection broke."""
    for tried in range(1, _TRIES + 1):
        try:
            return ask()
        except Away as exc:
            if exc.code not in ("no_answer", "offline") or tried == _TRIES:
                raise
            if stop.wait(2.0 ** tried):
                raise _Cancelled from exc
    raise AssertionError


def _send(other: Computer, move_id: str, name: str, at: int, options: Mapping[str, Any]) -> int:
    return int(other.ask("PUT", f"/arrivals/{move_id}/files/{name}?at={at}", data=departures.read_part(move_id, name, at),
                         seconds=300.0, **options)["size"])


def _fetch(other: Computer, move_id: str, name: str, at: int, options: Mapping[str, Any]) -> int:
    return arrivals.write_part(move_id, name, at, other.ask("GET", f"/departures/{move_id}/files/{name}?at={at}",
                                                            seconds=300.0, **options))


def _give_up(move: dict[str, Any]) -> dict[str, Any]:
    """Remove what was packed and brought over, on both computers; what to note then. Raises when the conversation is
    there already."""
    going, arrived = move["way"] == THERE, None
    if not going:
        arrived = arrivals.drop(move["id"])
    try:
        said = Computer(move["machine_id"]).ask("DELETE", f"/{'arrivals' if going else 'departures'}/{move['id']}")
        arrived = said.get("arrived") if going else arrived
    except Away as exc:
        if going and move.get("finishing") and exc.code in ("offline", "no_answer"):
            # It was asked to make the conversation and the answer was lost.
            raise CannotGo("unknown", f"{move['name']} cannot be reached, so it is not known whether the conversation is "
                           "there already. Cancel it when that computer is on.") from exc
        # It removes by itself what nobody asked for in a week.
    if arrived:
        _save(move, state=FAILED, error="arrived", message=_ARRIVED, message_zh=in_chinese("arrived"), arrived=arrived,
              new_session_id=arrived["session_id"], project=arrived.get("project"))
        raise CannotGo("arrived", _ARRIVED)
    if going:
        departures.drop(move["id"])
    return {"state": CANCELLED}


_ARRIVED = "The conversation is on the other computer already. Try again, so that this one is marked."


def cancel(move_id: str) -> dict[str, Any]:
    """Stop a move before the conversation is on the other side, or put one away that failed."""
    with _lock:
        move = kept.move(move_id)
        if move is None:
            raise LookupError(move_id)
        stop = _carrying.get(move_id)
        if stop is not None and not move.get("arrived"):
            stop.set()
            return move
    if move["state"] in (DONE, CANCELLED):
        return move
    if move.get("arrived"):
        raise CannotGo("arrived", _ARRIVED)
    _save(move, **_give_up(move))
    return move


def recent() -> list[dict[str, Any]]:
    """The moves of the last weeks, the newest first. One that no process carries any more says so."""
    from openprogram.host._platform.processes import process_alive

    found = []
    with _lock:
        known, carried = kept.moves(), set(_carrying)
    for move in known:
        if move.get("state") == RUNNING and move["id"] not in carried:
            own = move.get("process") in (None, os.getpid())
            if time.time() - float(move.get("at") or 0) > _BEGINS_SECONDS if own else not process_alive(int(move["process"])):
                move["state"] = INTERRUPTED
        found.append(move)
    return found


def of(session_ids: Iterable[str]) -> list[dict[str, Any]]:
    wanted = set(session_ids)
    return [move for move in recent() if move["session_id"] in wanted or move.get("new_session_id") in wanted]


__all__ = ["HERE", "NONE", "THERE", "arrived_here", "cancel", "carry", "in_background", "of", "plan", "recent", "start"]
