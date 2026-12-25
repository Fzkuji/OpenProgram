"""Pull request WS actions — the pull request window of a folder's git menu.

Every request names a folder (``path``, with ``machine_id`` for one on another machine, whose
``gh`` is then the one that asks GitHub), and a pull request by ``number``
except the list and what a new one starts with. A folder whose ``origin`` is on a GitLab server
is answered with its merge requests in the same form, and ``host`` in the answer says so. Every reply echoes them with
``request_id`` and ``action``, by which the web matches it, and has ``ok``. A
refusal has ``error``, in the words of ``gh`` where it was the one to refuse,
and a ``code`` of :mod:`openprogram.state.worktree.github_problems` or
:mod:`openprogram.state.worktree.gitlab_api` where a person can do something
about it, with the ``host`` that refused.

    git_pull_requests           {"which"?, "words"?, "after"?} → {"pulls", "total", "after", "repository"}
    git_pull_request            {"threads"?}          → {"pull": {...}, "repair": {...}}
    git_pull_request_changes    {"page"?}             → {"files", "total", "next", "head"}
    git_pull_request_prepare    {"base"?}             → {"draft": {...}}
    git_pull_request_comment    {"body", "thread"?}   → {"url"}
    git_pull_request_thread     {"thread", "resolved"} → {"resolved"}
    git_pull_request_review     {"verdict", "head", "body"?, "lines"?} → {"review", "sent"?, "problem"?}
    git_pull_request_edit       {"title", "body", "before"} → {"changed"}
    git_pull_request_state      {"open"}              → {"state"}
    git_pull_request_ready      {"draft"}             → {"is_draft"}
    git_pull_request_update     {"head"}              → {"updated"}
    git_pull_request_merge      {"method", "head", "when_ready"?, "cancel"?, "queue"?} → {"state"}
    git_pull_request_repair     {"on", "session_id"}  → {"repair": {...}}

GitLab takes the comments of a review one by one: ``sent`` is how many on lines it has, and ``problem``
why the rest was not taken. ``verdict`` ``unapprove`` takes an approval back there.
A row of the list has ``repair`` where the automatic repair is on or ended
without success. ``git_create_pr`` (:mod:`.folder_git`) creates one.

The window asks only when the person opens it or acts in it, so ``gh`` may
read its sign-in from macOS' keychain here. The logic is in
:mod:`openprogram.state.worktree.pull_requests` and
:mod:`openprogram.operations.pull_request_repair`.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from .folder_git import _machine_id
from .git_reads import run_git, shared_git_read


async def _answer(ws, cmd: dict, call: Callable[[Any, Any], dict[str, Any]], *,
                  shared: tuple[str, ...] | None = None) -> None:
    """Reply with ``call(pull_requests, pull_request_repair)``, the two
    modules of the logic. It runs in a thread, and so does their import."""
    action, path, number = cmd.get("action"), cmd.get("path"), cmd.get("number")
    machine_id = _machine_id(cmd)
    place = f"{path}\x00github"

    def answer() -> dict[str, Any]:
        from openprogram.host.machines.git_folders import where_folder_is
        from openprogram.operations import pull_request_repair
        from openprogram.state.worktree import pull_requests
        from openprogram.state.worktree.folder_git import FolderGitError

        try:
            with where_folder_is(machine_id):
                return {"ok": True, **call(pull_requests, pull_request_repair)}
        except FolderGitError as exc:
            return {"ok": False, **exc.as_dict()}

    if shared is not None:
        data = await shared_git_read((str(action), machine_id, str(path), str(number), *shared), place, answer)
    else:
        data = await run_git(place, answer)
    await ws.send_text(json.dumps({"type": action, "data": {
        "request_id": cmd.get("request_id"), "action": action, "path": path, "number": number, **data,
    }}, default=str))


async def handle_git_pull_requests(ws, cmd: dict) -> None:
    which, words, after = cmd.get("which") or "all", cmd.get("words") or "", cmd.get("after")

    def read(pulls, repair) -> dict[str, Any]:
        found = pulls.list_open(cmd.get("path"), which=which, words=words, after=after)
        rows = found["pulls"]
        repairs = repair.of_repository(rows[0]["url"]) if rows else {}
        return {**found, "pulls": [{**row, "repair": repairs.get(row["number"])} for row in rows]}

    await _answer(ws, cmd, read, shared=(str(which), str(words), str(after)))


async def handle_git_pull_request(ws, cmd: dict) -> None:
    def read(pulls, repair) -> dict[str, Any]:
        pull = pulls.read(cmd.get("path"), cmd.get("number"), threads=cmd.get("threads"))
        return {"pull": pull, "repair": repair.status(pull["url"], pull["number"])}

    await _answer(ws, cmd, read, shared=(str(cmd.get("threads")),))


async def handle_git_pull_request_changes(ws, cmd: dict) -> None:
    page = cmd.get("page")
    await _answer(ws, cmd, lambda pulls, _repair: pulls.changes(cmd.get("path"), cmd.get("number"), page=page),
                  shared=(str(page),))


async def handle_git_pull_request_prepare(ws, cmd: dict) -> None:
    base = cmd.get("base")
    await _answer(ws, cmd, lambda pulls, _repair: {"draft": pulls.prepare(cmd.get("path"), base=base)},
                  shared=(str(base),))


async def handle_git_pull_request_review(ws, cmd: dict) -> None:
    await _answer(ws, cmd, lambda pulls, _repair: pulls.review(
        cmd.get("path"), cmd.get("number"), verdict=cmd.get("verdict"), head=cmd.get("head"), body=cmd.get("body"),
        lines=cmd.get("lines")))


async def handle_git_pull_request_edit(ws, cmd: dict) -> None:
    await _answer(ws, cmd, lambda pulls, _repair: pulls.edit(
        cmd.get("path"), cmd.get("number"), title=cmd.get("title"), body=cmd.get("body"), before=cmd.get("before")))


async def handle_git_pull_request_state(ws, cmd: dict) -> None:
    await _answer(ws, cmd, lambda pulls, _repair: pulls.set_open(
        cmd.get("path"), cmd.get("number"), to_open=cmd.get("open")))


async def handle_git_pull_request_ready(ws, cmd: dict) -> None:
    await _answer(ws, cmd, lambda pulls, _repair: pulls.set_draft(
        cmd.get("path"), cmd.get("number"), draft=cmd.get("draft") is True))


async def handle_git_pull_request_update(ws, cmd: dict) -> None:
    await _answer(ws, cmd, lambda pulls, _repair: pulls.update_branch(
        cmd.get("path"), cmd.get("number"), head=cmd.get("head")))


async def handle_git_pull_request_comment(ws, cmd: dict) -> None:
    path, number, thread, body = cmd.get("path"), cmd.get("number"), cmd.get("thread"), cmd.get("body")
    await _answer(ws, cmd, lambda pulls, _repair: pulls.comment(path, number, body) if thread is None
                  else pulls.reply(path, number, thread, body))


async def handle_git_pull_request_thread(ws, cmd: dict) -> None:
    await _answer(ws, cmd, lambda pulls, _repair: pulls.resolve(
        cmd.get("path"), cmd.get("number"), cmd.get("thread"), resolved=cmd.get("resolved") is True))


async def handle_git_pull_request_merge(ws, cmd: dict) -> None:
    await _answer(ws, cmd, lambda pulls, _repair: pulls.merge(
        cmd.get("path"), cmd.get("number"), method=cmd.get("method"), head=cmd.get("head"),
        when_ready=cmd.get("when_ready") is True, cancel=cmd.get("cancel") is True,
        queue=cmd.get("queue") is True))


async def handle_git_pull_request_repair(ws, cmd: dict) -> None:
    await _answer(ws, cmd, lambda _pulls, repair: {"repair": repair.switch(
        cmd.get("path"), cmd.get("number"), on=cmd.get("on") is True, session_id=cmd.get("session_id"))})


ACTIONS = {
    "git_pull_requests": handle_git_pull_requests,
    "git_pull_request": handle_git_pull_request,
    "git_pull_request_changes": handle_git_pull_request_changes,
    "git_pull_request_prepare": handle_git_pull_request_prepare,
    "git_pull_request_edit": handle_git_pull_request_edit,
    "git_pull_request_state": handle_git_pull_request_state,
    "git_pull_request_review": handle_git_pull_request_review,
    "git_pull_request_ready": handle_git_pull_request_ready,
    "git_pull_request_update": handle_git_pull_request_update,
    "git_pull_request_comment": handle_git_pull_request_comment,
    "git_pull_request_thread": handle_git_pull_request_thread,
    "git_pull_request_merge": handle_git_pull_request_merge,
    "git_pull_request_repair": handle_git_pull_request_repair,
}
