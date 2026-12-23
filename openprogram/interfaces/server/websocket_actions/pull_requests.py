"""Pull request WS actions — the pull request window of a folder's git menu.

Every request names a folder (``path``), and a pull request by ``number``
except the list; every reply echoes them with ``request_id`` and ``action``,
by which the web matches it, and has ``ok``. A refusal has ``error``, in the
words of ``gh`` where it was the one to refuse.

    git_pull_requests           → {"pulls": [...]}
    git_pull_request            → {"pull": {...}, "repair": {...}}
    git_pull_request_comment    {"body", "thread"?}       → {"url"}
    git_pull_request_thread     {"thread", "resolved"}    → {"resolved"}
    git_pull_request_merge      {"method", "head", "when_ready"?, "cancel"?} → {"state"}
    git_pull_request_repair     {"on", "session_id"}      → {"repair": {...}}

The window asks only when the person opens it or acts in it, so ``gh`` may
read its sign-in from macOS' keychain here. The logic is in
:mod:`openprogram.state.worktree.pull_requests` and
:mod:`openprogram.operations.pull_request_repair`.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from .git_reads import run_git, shared_git_read


async def _answer(ws, cmd: dict, call: Callable[[], dict[str, Any]], *, shared: bool = False) -> None:
    from openprogram.state.worktree.folder_git import FolderGitError

    action, path, number = cmd.get("action"), cmd.get("path"), cmd.get("number")
    place = f"{path}\x00github"
    try:
        if shared:
            found = await shared_git_read((str(action), str(path), str(number)), place, call)
        else:
            found = await run_git(place, call)
        data = {"ok": True, **found}
    except FolderGitError as exc:
        data = {"ok": False, **exc.as_dict()}
    await ws.send_text(json.dumps({"type": action, "data": {
        "request_id": cmd.get("request_id"), "action": action, "path": path, "number": number, **data,
    }}, default=str))


async def handle_git_pull_requests(ws, cmd: dict) -> None:
    from openprogram.state.worktree import pull_requests

    await _answer(ws, cmd, lambda: {"pulls": pull_requests.list_open(cmd.get("path"))}, shared=True)


async def handle_git_pull_request(ws, cmd: dict) -> None:
    from openprogram.operations import pull_request_repair
    from openprogram.state.worktree import pull_requests

    def read() -> dict[str, Any]:
        pull = pull_requests.read(cmd.get("path"), cmd.get("number"))
        return {"pull": pull, "repair": pull_request_repair.status(pull["url"], pull["number"])}

    await _answer(ws, cmd, read, shared=True)


async def handle_git_pull_request_comment(ws, cmd: dict) -> None:
    from openprogram.state.worktree import pull_requests

    path, number, thread, body = cmd.get("path"), cmd.get("number"), cmd.get("thread"), cmd.get("body")
    await _answer(ws, cmd, lambda: pull_requests.comment(path, number, body) if thread is None
                  else pull_requests.reply(path, number, thread, body))


async def handle_git_pull_request_thread(ws, cmd: dict) -> None:
    from openprogram.state.worktree import pull_requests

    await _answer(ws, cmd, lambda: pull_requests.resolve(
        cmd.get("path"), cmd.get("number"), cmd.get("thread"), resolved=cmd.get("resolved") is True))


async def handle_git_pull_request_merge(ws, cmd: dict) -> None:
    from openprogram.state.worktree import pull_requests

    await _answer(ws, cmd, lambda: pull_requests.merge(
        cmd.get("path"), cmd.get("number"), method=cmd.get("method"), head=cmd.get("head"),
        when_ready=cmd.get("when_ready") is True, cancel=cmd.get("cancel") is True))


async def handle_git_pull_request_repair(ws, cmd: dict) -> None:
    from openprogram.operations import pull_request_repair

    await _answer(ws, cmd, lambda: {"repair": pull_request_repair.switch(
        cmd.get("path"), cmd.get("number"), on=cmd.get("on") is True, session_id=cmd.get("session_id"))})


ACTIONS = {
    "git_pull_requests": handle_git_pull_requests,
    "git_pull_request": handle_git_pull_request,
    "git_pull_request_comment": handle_git_pull_request_comment,
    "git_pull_request_thread": handle_git_pull_request_thread,
    "git_pull_request_merge": handle_git_pull_request_merge,
    "git_pull_request_repair": handle_git_pull_request_repair,
}
