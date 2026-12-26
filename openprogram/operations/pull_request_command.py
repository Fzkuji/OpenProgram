"""``/pull-requests``: the open pull requests of the conversation's repository.

The list, one pull request with its checks and review comments, and the
switches that are OpenProgram's own: the automatic repair of failed checks,
which needs a conversation to run in, ready or draft, closed or open, and a comment. It serves the
terminal interface and the chat channels; the web interface has a window for
the same (``websocket_actions/pull_requests.py``). It acts with the owner's
sign-in at GitHub, so nobody else runs it: an API key uses the actions of that
window, which ask for its scopes. Merging wants the commit the person has seen: that
is ``gh pr merge``, the window, or ``/pr`` in the terminal interface.

In a folder whose ``origin`` is on a GitLab server they are its merge
requests, written ``!12``, with GitLab's words (:class:`_Words`).
"""
from __future__ import annotations

from typing import Any, Mapping, NamedTuple

from openprogram.host._platform.language import tr
from openprogram.state.worktree.folder_git import FolderGitError

USAGE = ("Usage: /pull-requests [all|mine|review|closed] [WORDS] | /pull-requests NUMBER | "
         "/pull-requests NUMBER repair on|off | /pull-requests NUMBER ready|draft|close|reopen | "
         "/pull-requests NUMBER comment TEXT")
USAGE_ZH = ("用法：/pull-requests [all|mine|review|closed] [文字] | /pull-requests 编号 | "
            "/pull-requests 编号 repair on|off | /pull-requests 编号 ready|draft|close|reopen | "
            "/pull-requests 编号 comment 文字")
_NEXT_STEP = {
    "gh_missing": "Install it from https://cli.github.com, then sign in with: gh auth login",
    "gh_signed_out": "Sign in with: gh auth login",
    "gh_sso": "Authorize the GitHub CLI for the organization: gh auth refresh",
    "gh_offline": "GitHub did not answer. Check the network and try again.",
    "gh_rate_limited": "GitHub's limit of requests is reached. Try again later.",
    "gh_no_default": "Choose the repository with: gh repo set-default",
    "git_timeout": "Git did not answer. When the folder is on another computer, check that it can be reached.",
    "gh_no_repository": "No remote of this folder is a GitHub repository your account can open.",
    "gl_signed_out": "Sign in with an access token: openprogram gitlab sign-in {address}",
    "gl_token_refused": "The token expired or was revoked. Enter a new one: openprogram gitlab sign-in {address}",
    "gl_scope": "The token has too few rights. Enter one with the scope api: openprogram gitlab sign-in {address}",
    "gl_forbidden": "Your GitLab account may not do this. Ask a maintainer of the project.",
    "gl_no_repository": "The project does not exist, or your account cannot open it.",
    "gl_offline": "{host} did not answer. Check the network and try again.",
    "gl_untrusted": "The certificate of {host} is not trusted. Add the one it is signed with: "
                    "openprogram gitlab add {address} --certificate FILE",
    "gl_no_server": "Correct the server's address with: openprogram gitlab add ADDRESS",
    "gl_rate_limited": "The server's limit of requests is reached. Try again later.",
    "host_unknown": "If {host} is a GitLab server, add it with: openprogram gitlab add {host}",
    "host_unsupported": "Open them in the browser: {url}",
}
_NEXT_STEP_ZH = {
    "gh_missing": "从 https://cli.github.com 安装，然后登录：gh auth login",
    "gh_signed_out": "登录：gh auth login",
    "gh_sso": "为该组织授权 GitHub CLI：gh auth refresh",
    "gh_offline": "请检查网络，然后重试。",
    "gh_rate_limited": "请稍后重试。",
    "gh_no_default": "选择仓库：gh repo set-default",
    "git_timeout": "如果文件夹在另一台电脑上，请检查能否连接到它。",
    "gh_no_repository": "它的远端不在 GitHub 上，或你的账号无权访问该仓库。",
    "gl_signed_out": "用访问令牌登录：openprogram gitlab sign-in {address}",
    "gl_token_refused": "令牌已过期或被撤销。输入新的令牌：openprogram gitlab sign-in {address}",
    "gl_scope": "请输入带有 api 范围的令牌：openprogram gitlab sign-in {address}",
    "gl_forbidden": "请联系项目维护者。",
    "gl_offline": "请检查网络，然后重试。",
    "gl_untrusted": "添加签发它的证书：openprogram gitlab add {address} --certificate 文件",
    "gl_no_server": "更正服务器地址：openprogram gitlab add 地址",
    "gl_rate_limited": "请稍后重试。",
    "host_unknown": "如果 {host} 是 GitLab 服务器，请添加它：openprogram gitlab add {host}",
    "host_unsupported": "请在浏览器中打开：{url}",
}


class _Words(NamedTuple):
    """What a service calls a pull request."""

    service: str
    one: str
    many: str
    mark: str
    zh: str


_GITHUB = _Words("GitHub", "pull request", "pull requests", "#", "拉取请求")
_GITLAB = _Words("GitLab", "merge request", "merge requests", "!", "合并请求")


def _words(host: Mapping[str, Any] | None) -> _Words:
    return _GITLAB if (host or {}).get("kind") == "gitlab" else _GITHUB


_STATE_ZH = {"OPEN": "打开", "CLOSED": "已关闭", "MERGED": "已合并"}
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
        return tr("no checks", "没有检查")
    return tr(", ", "，").join(tr(f"{count} {word}", f"{count} 项{zh}") for count, word, zh in (
        (summary["failed_count"], "failing", "未通过"), (summary["pending"], "running", "运行中"),
        (summary["passed"], "passed", "已通过")) if count)


def _repair(state: dict[str, Any]) -> str:
    tried = tr(f"{state['attempts']} of {state['max_attempts']} attempts", f"已尝试 {state['attempts']} / {state['max_attempts']} 次")
    if state["on"]:
        title, problem = state["session_title"], ""
        if state["problem"]:
            from openprogram.state.worktree.problem_words import problem_text

            kept = state["problem"]
            said = problem_text(FolderGitError(kept["error"], code=kept.get("code"), host=kept.get("host"))).splitlines()[0]
            problem = tr(f"; the last check failed: {said}", f"；上次查询失败：{said}")
        return tr(f"Automatic repair: on{f' in {chr(34)}{title}{chr(34)}' if title else ''}, {tried}{problem}.",
                  f"自动修复：已开启{f'（对话“{title}”）' if title else ''}，{tried}{problem}。")
    reason = {
        "attempts": tr(f"ended, checks still failed after {tried}", f"已结束，{tried}后检查仍未通过"),
        "conversation_deleted": tr("ended, its conversation was deleted", "已结束，它的对话已被删除"),
        "no_chat": tr("ended, its conversation has no message to continue", "已结束，它的对话没有可以继续的消息"),
        "folder_missing": tr("ended, the folder it was switched on in is gone", "已结束，开启它时的文件夹已不存在"),
    }.get(state["ended"] or "", tr("off", "已关闭"))
    return tr(f"Automatic repair: {reason}.", f"自动修复：{reason}。")


def _list(folder: str, which: str, words: str) -> str:
    from openprogram.operations import pull_request_repair
    from openprogram.state.worktree import pull_requests

    found = pull_requests.list_open(folder, which=which, words=words)
    rows, say = found["pulls"], _words(found.get("host"))
    if not rows:
        place = found["repository"]
        return tr(*{"all": (f"No open {say.many} in {place}.", f"{place} 中没有打开的{say.zh}。"),
                    "mine": (f"You have no open {say.many} in {place}.", f"你在 {place} 中没有打开的{say.zh}。"),
                    "review": (f"No {say.one} in {place} waits for your review.", f"{place} 中没有等待你审阅的{say.zh}。"),
                    "closed": (f"No closed {say.many} in {place}.", f"{place} 中没有已关闭的{say.zh}。")}[which]) + (
            tr(f' (title contains "{words}")', f"（标题包含“{words}”）") if words else "")
    repairs = pull_request_repair.of_repository(rows[0]["url"])
    total = len(rows) if found["total"] is None else found["total"]
    more = found["after"] is not None or total > len(rows)
    beyond = more and total <= len(rows)
    lines = [tr(f"{f'More than {total}' if beyond else total} {'closed' if which == 'closed' else 'open'} "
                f"{say.many} in {found['repository']}" + (f", the {len(rows)} last changed:" if more else ":"),
                f"{found['repository']} 中有{'超过 ' if beyond else ' '}{total} 个{'已关闭' if which == 'closed' else '打开'}的{say.zh}"
                + (f"，最近更改的 {len(rows)} 个：" if more else "："))]
    for row in rows:
        marks = [tr("merged", "已合并") if row["state"] == "MERGED" else "", _checks(row["checks"]),
                 tr("draft", "草稿") if row["is_draft"] else "",
                 {"APPROVED": tr("approved", "已批准"), "CHANGES_REQUESTED": tr("changes requested", "要求修改")}.get(
                     row["review_decision"] or "", ""),
                 tr("repair on", "自动修复已开启") if (repairs.get(row["number"]) or {}).get("on") else ""]
        lines.append(f"{say.mark}{row['number']}  {row['title']}  ({row['author']}, {row['branch']}; {', '.join(filter(None, marks))})")
    lines.append(tr("Open one with /pull-requests NUMBER.", "用 /pull-requests 编号 查看其中一个。"))
    return "\n".join(lines)


def _one(folder: str, number: int) -> str:
    from openprogram.operations import pull_request_repair
    from openprogram.state.worktree import pull_requests

    pull = pull_requests.read(folder, number)
    count = {outcome: sum(row["outcome"] == outcome for row in pull["checks"]) for outcome in ("failed", "pending", "passed")}
    failed, say = [row for row in pull["checks"] if row["outcome"] == "failed"], _words(pull.get("host"))
    unresolved = [row for row in pull["threads"] if not row["resolved"]]
    lines = [
        f"{say.mark}{number} {pull['title']}{tr(' (draft)', '（草稿）') if pull['is_draft'] else ''}", pull["url"],
        tr(f"{pull['author']} wants to merge {pull['branch']} into {pull['base']}: "
           + (f"+{pull['additions']} -{pull['deletions']} in " if pull["additions"] is not None else "")
           + f"{pull['files']} files. State: {pull['state'].lower()}.",
           f"{pull['author']} 要把 {pull['branch']} 合并到 {pull['base']}：{pull['files']} 个文件"
           + (f"，+{pull['additions']} -{pull['deletions']}" if pull["additions"] is not None else "")
           + f"。状态：{_STATE_ZH.get(pull['state'], pull['state'].lower())}。"),
        tr("Checks: ", "检查：") + _checks({"failed_count": count["failed"], "pending": count["pending"], "passed": count["passed"]}
                             if pull["checks"] else None),
        *(tr("  failing: ", "  未通过：") + row["name"] + (f"  {row['url']}" if row["url"] else "") for row in failed[:_MAX_FAILED]),
        tr(f"Review comments: {len(unresolved)} unresolved", f"审阅评论：{len(unresolved)} 条未解决"),
        *(f"  {row['path'] or tr('on the whole', '针对整体')}" + (f":{row['line']}" if row["line"] else "")
          + (f"  {' '.join(row['comments'][0]['body'].split())[:120]}" if row["comments"] else "")
          for row in unresolved[:_MAX_THREADS]),
        _repair(pull_request_repair.status(pull["url"], number)),
    ]
    if pull["state"] == "OPEN":
        lines.append(tr(f"Switch the repair with /pull-requests {number} repair on|off. "
                        f"Comment with /pull-requests {number} comment TEXT. "
                        + ("Merge in the window of the git menu, or with /pr in the terminal." if say is _GITLAB
                           else f"Merge with gh pr merge {number}."),
                        f"用 /pull-requests {number} repair on|off 开关自动修复，用 /pull-requests {number} comment 文字 发表评论。"
                        + ("在 Git 菜单的窗口中合并，或在终端界面中用 /pr 合并。" if say is _GITLAB
                           else f"用 gh pr merge {number} 合并。")))
    return "\n".join(lines)


def run(raw_args: str, *, session_id: str = "", cwd: str = "") -> str:
    """The reply to ``/pull-requests <raw_args>``; ``cwd`` is the folder of a
    terminal whose conversation has none."""
    from openprogram.host.machines import git_folders

    folder, machine_id = _folder(session_id, cwd)
    if folder is None:
        return tr("This conversation has no project folder.", "这个对话没有项目文件夹。")
    with git_folders.where_folder_is(machine_id):
        return _reply(raw_args or "", folder, session_id)


def _reply(raw_args: str, folder: str, session_id: str) -> str:
    from openprogram.operations import pull_request_repair
    from openprogram.state.worktree import git_hosts, pull_requests
    from openprogram.state.worktree.problem_words import problem_text

    words = raw_args.split()
    head = words[0].lstrip("#!") if words else ""
    mark = "#"
    try:
        if not head.isdecimal():
            which = words.pop(0) if head in {"all", "mine", "review", "closed"} else "all"
            if words[:1] in (["help"], ["--help"], ["-h"]):
                return tr(USAGE, USAGE_ZH)
            return _list(folder, which, " ".join(words))
        number, rest = int(head), [word.lower() for word in words[1:]]
        mark = _words(git_hosts.of_folder(folder).view()).mark
        if not rest:
            return _one(folder, number)
        if rest in (["repair", "on"], ["repair", "off"]):
            return _repair(pull_request_repair.switch(folder, number, on=rest[1] == "on", session_id=session_id))
        if rest in (["ready"], ["draft"]):
            pull_requests.set_draft(folder, number, draft=rest == ["draft"])
            return (tr(f"{mark}{number} is a draft now.", f"{mark}{number} 现在是草稿。") if rest == ["draft"]
                    else tr(f"{mark}{number} is ready for review.", f"{mark}{number} 已可以审阅。"))
        if rest[:1] == ["comment"] and len(rest) > 1:
            # What follows the word is the comment as it was written, with its lines.
            made = pull_requests.comment(folder, number, raw_args.split(None, 2)[2])
            return tr(f"The comment is on {mark}{number}.", f"已在 {mark}{number} 发表评论。") + (f" {made['url']}" if made["url"] else "")
        if rest in (["close"], ["reopen"]):
            pull_requests.set_open(folder, number, to_open=rest == ["reopen"])
            return (tr(f"{mark}{number} is open again.", f"已重新打开 {mark}{number}。") if rest == ["reopen"] else
                    tr(f"{mark}{number} is closed. Its branch stays; reopen it with /pull-requests {number} reopen.",
                       f"已关闭 {mark}{number}，它的分支保留。用 /pull-requests {number} reopen 重新打开。"))
    except FolderGitError as exc:
        if exc.code == "pull_not_found":
            say = _words(exc.host)
            return tr(f"This repository has no {say.one} {say.mark}{head}.", f"这个仓库没有{say.zh} {say.mark}{head}。")
        code = exc.code or ""
        step = tr(_NEXT_STEP.get(code, ""), _NEXT_STEP_ZH.get(code, "")).format_map({"host": "", "address": "", "url": "", **(exc.host or {})})
        if exc.command:
            lead = tr("Or sign in with: ", "或登录：") if code == "gl_signed_out" else tr("Allow it with: ", "允许它：")
            step = "\n".join(filter(None, (step, f"{lead}{exc.command}")))
        return f"{problem_text(exc)}\n{step}" if step else problem_text(exc)
    return tr(USAGE, USAGE_ZH)


def pull_requests_command(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    given = session_ctx or {}
    if given.get("scoped"):
        return {"text": tr("Only the owner of this computer can use its sign-in at GitHub or GitLab.",
                           "只有这台电脑的所有者可以使用它的 GitHub 或 GitLab 登录。")}
    return {"text": run(raw_args, session_id=str(given.get("session_id") or ""), cwd=str(given.get("cwd") or ""))}


__all__ = ["USAGE", "pull_requests_command", "run"]
