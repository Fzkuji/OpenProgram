"""``openprogram gitlab`` — GitLab servers, the sign-in at each, and the log of a CI job.

A token is read from a hidden prompt or from standard input, never from an
argument, which a shell keeps in its history. ``log`` prints what a job wrote,
with the sign-in the merge request window uses, so that an agent that repairs
failed checks can read it without ``glab``.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

_HINTS = {
    "gl_token_refused": "Make a new token on the server, then run openprogram gitlab sign-in {address}",
    "gl_untrusted": "openprogram gitlab add {address} --certificate FILE, with the certificate the server is signed with",
    "gl_offline": "Check the network or the VPN",
    "gl_no_server": "Give the address the browser shows for GitLab, with its folder when it has one",
    "gl_signed_out": "openprogram gitlab sign-in {address}",
}
_HINTS_ZH = {
    "gl_token_refused": "在服务器上创建新的令牌，然后运行 openprogram gitlab sign-in {address}",
    "gl_untrusted": "openprogram gitlab add {address} --certificate 文件，使用签发服务器证书的那个证书",
    "gl_offline": "请检查网络或 VPN",
    "gl_no_server": "请输入浏览器中显示的 GitLab 地址，包括它的子路径",
    "gl_signed_out": "openprogram gitlab sign-in {address}",
}


def _signed_in(row: dict[str, Any]) -> str:
    account = row["account"]
    if account:
        about = [tr(f"expires {account['expires_at']}", f"{account['expires_at']} 过期") if account["expires_at"] else "",
                 tr("may only read", "只能读取") if account["can_write"] is False else ""]
        return tr(f"token of {account['user']}", f"{account['user']} 的令牌") + "".join(tr(f", {part}", f"，{part}") for part in about if part)
    return "GitLab CLI (glab)" if row["glab"] else tr("none: public projects only", "未登录：只能读取公开项目")


def _list(as_json: bool) -> int:
    from openprogram.operations import git_hosting

    view = git_hosting.overview()
    if as_json:
        emit_json(view)
        return 0
    print(format_table([tr("Server", "服务器"), tr("Sign-in", "登录"), tr("Certificate", "证书")], [
        [row["address"], _signed_in(row), (row["certificate"] or {}).get("subject", "") or "-"] for row in view["servers"]]))
    return 0


def _token(address: str, from_stdin: bool) -> str:
    if from_stdin or not sys.stdin.isatty():
        return sys.stdin.read().strip()
    import getpass

    from openprogram.operations import git_hosting
    from openprogram.state.worktree import git_hosts

    print(tr("Make an access token with the scope api on this page:", "在这个页面创建带有 api 范围的访问令牌："))
    print(f"  {git_hosting.token_page(git_hosts.server_at(address))}")
    return getpass.getpass(tr("Token (not shown): ", "令牌（不显示）：")).strip()


def _certificate(path: str) -> str:
    """The certificate of a file as text; Windows exports it in the binary form (DER)."""
    data = Path(path).expanduser().read_bytes()
    if data[:1] == b"\x30":
        import ssl

        return ssl.DER_cert_to_PEM_cert(data)
    return data.decode("utf-8", "replace")


def _run(args: Any, verb: str) -> tuple[Any, str]:
    """The JSON answer and the text of a verb."""
    from openprogram.operations import git_hosting

    if verb == "add":
        certificate = _certificate(args.certificate) if args.certificate else None
        server = git_hosting.add(args.address, ssh_hosts=args.ssh_host, certificate=certificate, unchecked=args.unchecked)
        return ({"address": server.address, "ssh_hosts": list(server.ssh_hosts)},
                tr(f"Added {server.address}. Sign in with: openprogram gitlab sign-in {server.address}",
                   f"已添加 {server.address}。登录：openprogram gitlab sign-in {server.address}"))
    if verb == "remove":
        gone = git_hosting.remove(args.address)
        return {"removed": gone}, (tr("Removed, with its token and certificate.", "已移除，包括它的令牌和证书。") if gone else
                                   tr("Nothing was kept for this server.", "没有保存过这个服务器的信息。"))
    if verb == "sign-in":
        account = git_hosting.sign_in(args.address, _token(args.address, args.stdin))
        note = "" if account["can_write"] is not False else tr(
            " This token may only read: creating and merging need the scope api.", "这个令牌只能读取：创建和合并需要 api 范围。")
        return account, tr(f"Signed in as {account['user']}.{note}", f"已以 {account['user']} 的身份登录。{note}")
    if verb == "sign-out":
        gone = git_hosting.sign_out(args.address)
        return {"removed": gone}, (
            tr("Removed the token from this computer. Revoke it on the server when nothing else uses it.",
               "已从这台电脑移除令牌。如果没有其他程序使用它，请在服务器上撤销。")
            if gone else tr("No token is kept for this server.", "没有保存这个服务器的令牌。"))
    found = git_hosting.check(args.address)
    by_token = found["sign_in"] == "token"
    return found, (tr(f"Works: signed in as {found['user']} with " + ("a token." if by_token else "the GitLab CLI."),
                      f"连接正常：已通过{'令牌' if by_token else ' GitLab CLI '}以 {found['user']} 的身份登录。")
                   if found["sign_in"] else tr("The server answers. Without a sign-in only public projects can be read.",
                                               "服务器有响应。未登录时只能读取公开项目。"))


def cmd_gitlab(args: Any) -> int:
    from openprogram.state.worktree.folder_git import FolderGitError
    from openprogram.state.worktree.problem_words import problem_text

    verb = getattr(args, "gitlab_verb", None) or "list"
    as_json = bool(getattr(args, "json", False))
    try:
        if verb == "list":
            return _list(as_json)
        if verb == "log":
            from openprogram.state.worktree.merge_requests import job_log

            print(job_log(args.url))
            return 0
        data, said = _run(args, verb)
    except OSError as error:
        return emit_error(tr(f"{args.certificate} could not be read: {error.strerror or error}",
                             f"无法读取 {args.certificate}：{error.strerror or error}"), as_json=as_json)
    except ValueError as error:
        problem = error if isinstance(error, FolderGitError) else FolderGitError(str(error))
        address = (problem.host or {}).get("address") or getattr(args, "address", "")
        code = problem.code or ""
        hint = tr(_HINTS.get(code, ""), _HINTS_ZH.get(code, "")).format(address=address)
        if verb == "add" and problem.code == "gl_offline":
            hint += tr(f". openprogram gitlab add {address} --unchecked adds it all the same",
                       f"。openprogram gitlab add {address} --unchecked 不经检查直接添加")
        return emit_error(problem_text(problem), as_json=as_json, hint=hint)
    except KeyboardInterrupt:
        print()
        return 130
    if as_json:
        emit_json(data)
    else:
        print(said)
    return 0


__all__ = ["cmd_gitlab"]
