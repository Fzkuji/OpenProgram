"""``/pull-requests``: the open pull requests of the conversation's repository.

The list, one pull request with its checks and review comments, and the
switches that are OpenProgram's own: the automatic repair of failed checks,
which needs a conversation to run in, ready or draft, and closed or open. It serves the
terminal interface and the chat channels; the web interface has a window for
the same (``websocket_actions/pull_requests.py``). It acts with the owner's
sign-in at GitHub, so nobody else runs it: an API key uses the actions of that
window, which ask for its scopes. Writing a comment and
merging from a terminal are ``gh pr comment`` and ``gh pr merge``.
"""
from __future__ import annotations

from typing import Any

from openprogram.state.worktree.folder_git import FolderGitError

USAGE = ("Usage: /pull-requests [all|mine|review|closed] [WORDS] | /pull-requests NUMBER | "
         "/pull-requests NUMBER repair on|off | /pull-requests NUMBER ready|draft|close|reopen")
_NEXT_STEP = {
    "gh_missing": "Install it from https://cli.github.com, then sign in with: gh auth login",
    "gh_signed_out": "Sign in with: gh auth login",
    "gh_sso": "Authorize the GitHub CLI for the organization: gh auth refresh",
    "gh_offline": "GitHub did not answer. Check the network and try again.",
    "gh_rate_limited": "GitHub's limit of requests is reached. Try again later.",
    "gh_no_default": "Choose the repository with: gh repo set-default",
    "git_timeout": "Git did not answer. When the folder is on another computer, check that it can be reached.",
    "gh_no_repository": "No remote of this folder is a GitHub repository your account can open.",
}
_MAX_FAILED = 10
_MAX_THREADS = 10


def _folder(session_id: str, cwd: str = "") -> tuple[str | None, str]:
    """The conversation's folder, and the machine that keeps it when that is
    not this computer (an SSH host, a WSL distribution)."""
    from openprogram.host import runtime_facts
    from openprogram.state.store.project import project_store
    from openprogram.state.store.project.current import current_folder, current_project

    if not session_id:
        return cwd or None, ""
    project = current_project(session_id)
    if project is not None and not project_store.folder_is_here(project):
        return project.path, project.machine_id
    folder = runtime_facts.session_workdir(session_id) or current_folder(session_id)
    return str(folder or cwd) or None, ""


def _checks(summary: dict[str, Any] | None) -> str:
    if not summary:
        return "no checks"
    return ", ".join(f"{count} {word}" for count, word in (
        (summary["failed_count"], "failing"), (summary["pending"], "running"), (summary["passed"], "passed")) if count)


def _repair(state: dict[str, Any]) -> str:
    tried = f"{state['attempts']} of {state['max_attempts']} attempts"
    if state["on"]:
        where = f" in \"{state['session_title']}\"" if state["session_title"] else ""
        problem = f"; the last check failed: {state['problem']['error'].splitlines()[0]}" if state["problem"] else ""
        return f"Automatic repair: on{where}, {tried}{problem}."
    reason = {
        "attempts": f"ended, checks still failed after {tried}",
        "conversation_deleted": "ended, its conversation was deleted",
        "no_chat": "ended, its conversation has no message to continue",
        "folder_missing": "ended, the folder it was switched on in is gone",
    }.get(state["ended"] or "", "off")
    return f"Automatic repair: {reason}."


def _list(folder: str, which: str, words: str) -> str:
    from openprogram.operations import pull_request_repair
    from openprogram.state.worktree import pull_requests

    found = pull_requests.list_open(folder, which=which, words=words)
    rows = found["pulls"]
    if not rows:
        return {"all": f"No open pull requests in {found['repository']}.",
                "mine": f"You have no open pull requests in {found['repository']}.",
                "review": f"No pull request in {found['repository']} waits for your review.",
                "closed": f"No closed pull requests in {found['repository']}."}[which] + (
            f' (title contains "{words}")' if words else "")
    repairs = pull_request_repair.of_repository(rows[0]["url"])
    lines = [f"{found['total']} {'closed' if which == 'closed' else 'open'} pull requests in {found['repository']}"
             + (f", the {len(rows)} last changed:" if found["total"] > len(rows) else ":")]
    for row in rows:
        marks = ["merged" if row["state"] == "MERGED" else "", _checks(row["checks"]), "draft" if row["is_draft"] else "",
                 {"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested"}.get(row["review_decision"] or "", ""),
                 "repair on" if (repairs.get(row["number"]) or {}).get("on") else ""]
        lines.append(f"#{row['number']}  {row['title']}  ({row['author']}, {row['branch']}; {', '.join(filter(None, marks))})")
    lines.append("Open one with /pull-requests NUMBER.")
    return "\n".join(lines)


def _one(folder: str, number: int) -> str:
    from openprogram.operations import pull_request_repair
    from openprogram.state.worktree import pull_requests

    pull = pull_requests.read(folder, number)
    count = {outcome: sum(row["outcome"] == outcome for row in pull["checks"]) for outcome in ("failed", "pending", "passed")}
    failed = [row for row in pull["checks"] if row["outcome"] == "failed"]
    unresolved = [row for row in pull["threads"] if not row["resolved"]]
    lines = [
        f"#{number} {pull['title']}{' (draft)' if pull['is_draft'] else ''}", pull["url"],
        f"{pull['author']} wants to merge {pull['branch']} into {pull['base']}: "
        f"+{pull['additions']} -{pull['deletions']} in {pull['files']} files. State: {pull['state'].lower()}.",
        "Checks: " + _checks({"failed_count": count["failed"], "pending": count["pending"], "passed": count["passed"]}
                             if pull["checks"] else None),
        *(f"  failing: {row['name']}" + (f"  {row['url']}" if row["url"] else "") for row in failed[:_MAX_FAILED]),
        f"Review comments: {len(unresolved)} unresolved",
        *(f"  {row['path']}" + (f":{row['line']}" if row["line"] else "")
          + (f"  {' '.join(row['comments'][0]['body'].split())[:120]}" if row["comments"] else "")
          for row in unresolved[:_MAX_THREADS]),
        _repair(pull_request_repair.status(pull["url"], number)),
    ]
    if pull["state"] == "OPEN":
        lines.append(f"Switch the repair with /pull-requests {number} repair on|off. "
                     f"Comment or merge with gh pr comment {number}, gh pr merge {number}.")
    return "\n".join(lines)


def run(raw_args: str, *, session_id: str = "", cwd: str = "") -> str:
    """The reply to ``/pull-requests <raw_args>``; ``cwd`` is the folder of a
    terminal whose conversation has none."""
    from openprogram.host.machines import git_folders

    folder, machine_id = _folder(session_id, cwd)
    if folder is None:
        return "This conversation has no project folder."
    with git_folders.where_folder_is(machine_id):
        return _reply((raw_args or "").split(), folder, session_id)


def _reply(words: list[str], folder: str, session_id: str) -> str:
    from openprogram.operations import pull_request_repair
    from openprogram.state.worktree import pull_requests

    head = words[0].lstrip("#") if words else ""
    try:
        if not head.isdecimal():
            which = words.pop(0) if head in {"all", "mine", "review", "closed"} else "all"
            if words[:1] in (["help"], ["--help"], ["-h"]):
                return USAGE
            return _list(folder, which, " ".join(words))
        number, rest = int(head), [word.lower() for word in words[1:]]
        if not rest:
            return _one(folder, number)
        if rest in (["repair", "on"], ["repair", "off"]):
            return _repair(pull_request_repair.switch(folder, number, on=rest[1] == "on", session_id=session_id))
        if rest in (["ready"], ["draft"]):
            pull_requests.set_draft(folder, number, draft=rest == ["draft"])
            return f"#{number} is " + ("a draft now." if rest == ["draft"] else "ready for review.")
        if rest in (["close"], ["reopen"]):
            pull_requests.set_open(folder, number, to_open=rest == ["reopen"])
            return (f"#{number} is open again." if rest == ["reopen"]
                    else f"#{number} is closed. Its branch stays; reopen it with /pull-requests {number} reopen.")
    except FolderGitError as exc:
        if exc.code == "pull_not_found":
            return f"This repository has no pull request #{head}."
        step = f"Allow it with: {exc.command}" if exc.command else _NEXT_STEP.get(exc.code or "")
        return f"{exc}\n{step}" if step else str(exc)
    return USAGE


def pull_requests_command(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    given = session_ctx or {}
    if given.get("scoped"):
        return {"text": "Only the owner of this computer can use its sign-in at GitHub."}
    return {"text": run(raw_args, session_id=str(given.get("session_id") or ""), cwd=str(given.get("cwd") or ""))}


__all__ = ["USAGE", "pull_requests_command", "run"]
