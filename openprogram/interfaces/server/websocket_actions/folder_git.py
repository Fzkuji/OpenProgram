"""Folder Git WS actions — the composer's per-folder git pills.

Wire format (every reply echoes ``path``; the two reads also echo
``request_id`` and ``action``, by which the web matches them)::

    in   {"action": "git_folder_status", "path": "/abs",
          "include_branches"?: bool, "include_pr"?: bool}
    out  {"type": "git_folder_status", "data": {"path", "status"}}

Without ``include_branches`` the status is the pill's summary: no
worktrees, default branch, remote or ``gh``. ``include_pr`` adds a network
request to it; only a page from before ``git_folder_pull_request`` asks so.

    in   {"action": "git_folder_pull_request", "path": "/abs", "branch": "name", "asked"?: true}
    out  {"type": "git_folder_pull_request",
          "data": {"path", "branch", "pr": {...} | null, "asks_keychain"?: true, "problem"?: {"error", "code"?}}}

``pr`` is a merge request where the folder's ``origin`` is on a GitLab server, which
``status.host`` names. ``problem`` is why GitHub or GitLab was not asked or did not answer; ``pr`` then says
nothing. ``pr.repair`` is the state of its automatic repair, where that is on or ended
without success. ``asked`` says that the person asked for it. Without it nothing is looked up
where ``gh`` would take its token from macOS' keychain (``asks_keychain``).

    in   {"action": "git_switch_branch", "path": "/abs",
          "branch": "name", "create"?: bool, "carry"?: bool}
    out  {"type": "git_switch_branch_result",
          "data": {"path", "ok", "status"?, "error"?, "code"?, "files"?, "detail"?}}

``code`` / ``files`` / ``detail`` come from ``FolderGitError`` (see there);
every refusal frame may carry them.

    in   {"action": "git_create_worktree", "path": "/abs", "branch": "name"}
    out  {"type": "git_worktree_created",
          "data": {"path", "ok", "worktree"?: <status of the folder to open in it>, "error"?}}

    in   {"action": "git_create_pr", "path": "/abs", "base"?: "main",
          "title"?: str, "body"?: str, "draft"?: bool}
    out  {"type": "git_pr_created",
          "data": {"path", "ok", "url"?, "number"?, "existing"?, "error"?}}

Without ``title`` the title and text come from the commits.

Every request may carry ``machine_id``: the folder is then one on that machine,
read and changed by the git and the ``gh`` there when the machine keeps its own
files (an SSH host, a WSL distribution). ``verified`` is for this computer's folders.

The logic lives in :mod:`openprogram.state.worktree.folder_git`; this module
only moves it off the event loop (:mod:`.git_reads`) and frames the replies.
"""
from __future__ import annotations

import json
import os
from typing import Any

from .git_reads import run_git, shared_git_read


async def _reply(ws, frame_type: str, data: dict[str, Any]) -> None:
    await ws.send_text(json.dumps({"type": frame_type, "data": data}, default=str))


def _machine_id(cmd: dict) -> str:
    machine_id = str(cmd.get("machine_id") or "").strip()
    return "" if machine_id == "local" else machine_id


def _there(cmd: dict, call):
    """``call`` with git run where the request's folder is."""
    machine_id = _machine_id(cmd)
    if not machine_id:
        return call

    def run():
        from openprogram.host.machines.git_folders import where_folder_is

        with where_folder_is(machine_id):
            return call()

    return run


async def handle_git_folder_status(ws, cmd: dict) -> None:
    from openprogram.state.worktree import folder_git

    path = cmd.get("path")
    branches = bool(cmd.get("include_branches"))
    pr = bool(cmd.get("include_pr"))
    machine_id = _machine_id(cmd)
    status = await shared_git_read(
        ("status", machine_id, str(path), branches, pr), f"{machine_id}\x00{path}" if machine_id else str(path),
        _there(cmd, lambda: folder_git.folder_status(
            path, include_branches=branches, include_pr=pr and not folder_git.gh_asks_keychain(),
            summary=not (branches or pr),
        )))
    await _reply(ws, "git_folder_status", {"path": path, "status": status, **_echo(cmd)})


async def handle_git_folder_pull_request(ws, cmd: dict) -> None:
    from openprogram.state.worktree import folder_git, git_hosts

    path, branch = cmd.get("path"), cmd.get("branch")
    asked = cmd.get("asked") is True

    def read() -> dict[str, Any]:
        # A menu that opened is not the person asking for what gh or glab keeps in their keychain.
        if not asked and folder_git.asks_keychain(git_hosts.of_folder(path)):
            return {"pr": None, "asks_keychain": True}
        try:
            pr = folder_git.open_pull_request(path, branch)
        except folder_git.FolderGitError as exc:
            return {"pr": None, "problem": exc.as_dict()}
        if pr and pr.get("number"):
            from openprogram.operations import pull_request_repair
            repair = pull_request_repair.status(pr["url"], pr["number"])
            if repair["status"] != "off":
                pr = {**pr, "repair": repair}
        return {"pr": pr}

    found = await shared_git_read(("pull_request", _machine_id(cmd), str(path), str(branch), asked), f"{path}\x00github",
                                  _there(cmd, read))
    await _reply(ws, "git_folder_pull_request", {"path": path, "branch": branch, **found, **_echo(cmd)})


def _echo(cmd: dict) -> dict[str, Any]:
    return {"request_id": cmd.get("request_id"), "action": cmd.get("action")}


async def _mutation(ws, cmd: dict, frame_type: str, call, *, network: bool = False) -> None:
    from openprogram.state.worktree.folder_git import FolderGitError

    path = cmd.get("path")
    try:
        # A lane of its own: a switch does not wait for the folder's status
        # reads, nor either of them for a push.
        result = await run_git(f"{path}\x00{'github' if network else 'change'}", _there(cmd, call))
    except FolderGitError as exc:
        await _reply(ws, frame_type, {"path": path, "ok": False, **exc.as_dict()})
        return
    await _reply(ws, frame_type, {"path": path, "ok": True, **result})


async def handle_git_switch_branch(ws, cmd: dict) -> None:
    from openprogram.state.worktree import folder_git

    await _mutation(ws, cmd, "git_switch_branch_result", lambda: {
        "status": folder_git.switch_branch(
            cmd.get("path"), cmd.get("branch"),
            create=bool(cmd.get("create")), carry=bool(cmd.get("carry")),
        ),
    })


async def handle_git_create_worktree(ws, cmd: dict) -> None:
    from openprogram.state.worktree import folder_git

    def create() -> dict[str, Any]:
        made = folder_git.create_worktree(cmd.get("path"), cmd.get("branch"))
        if not _machine_id(cmd):
            from openprogram.interfaces.server.routes.project_folder import prepare_worktree

            # The window shows the run in the commands of the folder that opens.
            prepare_worktree("", made["path"])
        return {"worktree": made}

    await _mutation(ws, cmd, "git_worktree_created", create)


def _ws_authority(ws: Any) -> dict[str, Any] | None:
    scope = getattr(ws, "scope", None)
    if not isinstance(scope, dict):
        return None
    req_state = scope.get("state")
    if not isinstance(req_state, dict):
        return None
    auth = req_state.get("authority")
    return auth if isinstance(auth, dict) else None


def _worktree_allowed_for_authority(wt: Any, auth: dict[str, Any] | None) -> bool:
    if not auth:
        return True
    bound_session = auth.get("session_id")
    if isinstance(bound_session, str) and bound_session:
        wt_session = getattr(wt, "parent_session", None)
        if wt_session != bound_session:
            return False
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    if auth.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        wt_session = getattr(wt, "parent_session", None)
        if not wt_session:
            return False
    return True


def _create_pull_request(cmd: dict) -> dict[str, Any]:
    from openprogram.state.worktree import folder_git, pull_requests

    if cmd.get("title") is None:
        return folder_git.create_pull_request(cmd.get("path"), base=cmd.get("base"))
    return pull_requests.create(cmd.get("path"), title=cmd.get("title"), body=cmd.get("body"),
                                base=cmd.get("base"), draft=cmd.get("draft") is True)


async def handle_git_create_pr(ws, cmd: dict) -> None:
    from openprogram.runtime.verification.gates import (
        open_verified_worktree_pr,
        verify_repo_for_pr,
    )
    from openprogram.state.worktree import folder_git
    from openprogram.state.worktree.folder_git import FolderGitError
    from openprogram.state.worktree.manager import get_manager

    path = cmd.get("path")
    verified = (
        bool(cmd.get("verified"))
        or os.environ.get("OPENPROGRAM_VERIFIED_PR_GATE", "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    if verified and _machine_id(cmd):
        # The gates run the project's checks in a folder of this computer.
        await _reply(ws, "git_pr_created", {
            "path": path, "ok": False, "code": "verification_failed",
            "error": "the checks before a pull request run only for folders on this computer"})
        return
    if verified:
        worktree_id = cmd.get("worktree_id")
        if isinstance(worktree_id, str) and worktree_id.strip():
            mgr = get_manager()
            wt = await run_git(f"{path}\x00github", mgr.get_worktree, worktree_id.strip())
            if wt is not None and not _worktree_allowed_for_authority(wt, _ws_authority(ws)):
                await _reply(
                    ws,
                    "git_pr_created",
                    {
                        "path": path,
                        "ok": False,
                        "code": "forbidden",
                        "error": "worktree does not belong to caller",
                    },
                )
                return
            try:
                res = await run_git(
                    f"{path}\x00github",
                    open_verified_worktree_pr,
                    mgr,
                    worktree_id.strip(),
                    title=str(cmd.get("title") or "Verified PR"),
                    body=str(cmd.get("body") or ""),
                    base_branch=cmd.get("base"),
                    draft=bool(cmd.get("draft")),
                )
            except Exception as exc:
                await _reply(
                    ws,
                    "git_pr_created",
                    {
                        "path": path,
                        "ok": False,
                        "code": "verification_failed",
                        "error": str(exc),
                    },
                )
                return
            if not res.get("opened"):
                await _reply(
                    ws,
                    "git_pr_created",
                    {
                        "path": path,
                        "ok": False,
                        "code": "verification_failed",
                        "error": "PR verification gates failed",
                        "verification": res.get("gate") or {},
                    },
                )
                return
            await _reply(
                ws,
                "git_pr_created",
                {
                    "path": path,
                    "ok": True,
                    "url": res.get("pr_url"),
                    "verification": res.get("gate") or {"passed": True},
                    **res,
                },
            )
            return

        if isinstance(path, str) and path.strip():
            try:
                repo_root = await run_git(f"{path}\x00github", folder_git._require_repo, path)
            except FolderGitError as exc:
                await _reply(ws, "git_pr_created", {"path": path, "ok": False, **exc.as_dict()})
                return
            preflight = await run_git(
                f"{path}\x00github",
                verify_repo_for_pr,
                repo_root,
                base_branch=cmd.get("base") if isinstance(cmd.get("base"), str) else None,
            )
            if not preflight.get("passed"):
                await _reply(
                    ws,
                    "git_pr_created",
                    {
                        "path": path,
                        "ok": False,
                        "code": "verification_failed",
                        "error": "PR verification gates failed",
                        "verification": preflight,
                    },
                )
                return
            await _mutation(ws, cmd, "git_pr_created", lambda: {
                **_create_pull_request(cmd),
                "verification": preflight,
            }, network=True)
            return

    await _mutation(ws, cmd, "git_pr_created", lambda: _create_pull_request(cmd), network=True)


ACTIONS = {
    "git_folder_status": handle_git_folder_status,
    "git_folder_pull_request": handle_git_folder_pull_request,
    "git_switch_branch": handle_git_switch_branch,
    "git_create_worktree": handle_git_create_worktree,
    "git_create_pr": handle_git_create_pr,
}
