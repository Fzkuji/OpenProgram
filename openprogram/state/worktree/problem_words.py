"""A refusal of Git, GitHub or a GitLab server for a person, by its code.

In English it is what the program that refused said. In Chinese it is the
sentence for the code, as in the web page
(``apps/web/lib/git/github-problems.ts``); a refusal without a code keeps the
words of the program.
"""
from __future__ import annotations

from openprogram.host._platform.language import tr
from openprogram.state.worktree.folder_git import FolderGitError

_ZH = {
    "gh_missing": "没有安装 GitHub CLI（gh）。",
    "gh_signed_out": "GitHub CLI 没有登录。",
    "gh_sso": "该组织要求单点登录（SSO）。",
    "gh_offline": "GitHub 没有响应。",
    "gh_rate_limited": "已达到 GitHub 的请求次数上限。",
    "gh_no_default": "此文件夹对应多个 GitHub 仓库。",
    "gh_no_repository": "没有找到此文件夹对应的 GitHub 仓库。",
    "gh_forbidden": "你的 GitHub 账号没有执行此操作的权限。",
    "git_signed_out": "Git 没有推送到此仓库的登录信息。",
    "git_timeout": "Git 没有及时响应。",
    "head_moved": "有新的提交，没有做任何更改。",
    "conflicts": "此分支与基础分支有冲突。",
    "behind": "需要先用基础分支更新此分支。",
    "rules_unmet": "还不满足基础分支的规则。",
    "auto_merge_off": "这里不能自动合并。",
    "push_rejected": "服务器上的分支有本地没有的提交。",
    "push_protected": "仓库规则拒绝推送到此分支。",
    "dubious_ownership": "Git 拒绝打开此仓库：它属于另一个用户。",
    "folder_missing": "此文件夹已不存在。",
    "not_a_repository": "此文件夹不在 Git 仓库中。",
    "no_branch": "此文件夹停在单个提交上，请先切换到一个分支。",
    "no_remote": "此仓库没有 origin 远端。",
    "no_commits": "此分支没有基础分支之外的提交。",
    "conversation_missing": "自动修复需要一个对话。请先发送一条消息，再开启它。",
    "pull_not_open": "它已不是打开状态。",
    "text_moved": "标题或说明在此期间已被改动。",
    "gl_signed_out": "没有登录 {host}。",
    "gl_token_refused": "{host} 不再接受当前的登录信息。",
    "gl_scope": "访问令牌没有执行此操作的权限。",
    "gl_forbidden": "你的 GitLab 账号没有执行此操作的权限。",
    "gl_may_not_approve": "你的 GitLab 账号不能批准此合并请求。",
    "gl_no_repository": "在此服务器上没有找到该项目，或你的账号无权访问。",
    "gl_offline": "{host} 没有响应。",
    "gl_untrusted": "这台电脑不信任 {host} 的证书。",
    "gl_no_server": "在 {address} 没有找到 GitLab。",
    "gl_rate_limited": "已达到 {host} 的请求次数上限。",
    "gl_rebasing": "此分支已在变基中。",
    "gl_no_change_requests": "此 GitLab 服务器不支持“要求修改”。",
    "pull_exists": "此分支已有另一个打开的合并请求。",
    "host_unsupported": "不支持 {name} 上的拉取请求。",
    "host_unknown": "不知道 {host} 运行的是什么服务。",
}


def problem_text(error: FolderGitError) -> str:
    """The refusal in the reader's language."""
    sentence = _ZH.get(error.code or "")
    if sentence is None:
        return str(error)
    host = error.host or {}
    named = {"host": host.get("host") or "GitLab", "address": host.get("address") or host.get("host") or "", "name": host.get("name") or ""}
    return tr(str(error), sentence.format(**named))


__all__ = ["problem_text"]
