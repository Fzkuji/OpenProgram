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

from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

_HINTS = {
    "gl_token_refused": "Make a new token on the server, then run openprogram gitlab sign-in {address}",
    "gl_untrusted": "openprogram gitlab add {address} --certificate FILE, with the certificate the server is signed with",
    "gl_offline": "Check the network or the VPN",
    "gl_no_server": "Give the address the browser shows for GitLab, with its folder when it has one",
    "gl_signed_out": "openprogram gitlab sign-in {address}",
}


def _signed_in(row: dict[str, Any]) -> str:
    account = row["account"]
    if account:
        about = [f"expires {account['expires_at']}" if account["expires_at"] else "",
                 "may only read" if account["can_write"] is False else ""]
        return f"token of {account['user']}" + "".join(f", {part}" for part in about if part)
    return "GitLab CLI (glab)" if row["glab"] else "none: public projects only"


def _list(as_json: bool) -> int:
    from openprogram.operations import git_hosting

    view = git_hosting.overview()
    if as_json:
        emit_json(view)
        return 0
    print(format_table(["Server", "Sign-in", "Certificate"], [
        [row["address"], _signed_in(row), (row["certificate"] or {}).get("subject", "") or "-"] for row in view["servers"]]))
    return 0


def _token(address: str, from_stdin: bool) -> str:
    if from_stdin or not sys.stdin.isatty():
        return sys.stdin.read().strip()
    import getpass

    from openprogram.operations import git_hosting
    from openprogram.state.worktree import git_hosts

    print("Make an access token with the scope api on this page:")
    print(f"  {git_hosting.token_page(git_hosts.server_at(address))}")
    return getpass.getpass("Token (not shown): ").strip()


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
                f"Added {server.address}. Sign in with: openprogram gitlab sign-in {server.address}")
    if verb == "remove":
        gone = git_hosting.remove(args.address)
        return {"removed": gone}, "Removed, with its token and certificate." if gone else "Nothing was kept for this server."
    if verb == "sign-in":
        account = git_hosting.sign_in(args.address, _token(args.address, args.stdin))
        note = "" if account["can_write"] is not False else " This token may only read: creating and merging need the scope api."
        return account, f"Signed in as {account['user']}.{note}"
    if verb == "sign-out":
        gone = git_hosting.sign_out(args.address)
        return {"removed": gone}, ("Removed the token from this computer. Revoke it on the server when nothing else uses it."
                                   if gone else "No token is kept for this server.")
    found = git_hosting.check(args.address)
    return found, (f"Works: signed in as {found['user']} with " + ("a token." if found["sign_in"] == "token" else "the GitLab CLI.")
                   if found["sign_in"] else "The server answers. Without a sign-in only public projects can be read.")


def cmd_gitlab(args: Any) -> int:
    from openprogram.state.worktree.folder_git import FolderGitError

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
        return emit_error(f"{args.certificate} could not be read: {error.strerror or error}", as_json=as_json)
    except ValueError as error:
        problem = error if isinstance(error, FolderGitError) else FolderGitError(str(error))
        address = (problem.host or {}).get("address") or getattr(args, "address", "")
        hint = _HINTS.get(problem.code or "", "").format(address=address)
        if verb == "add" and problem.code == "gl_offline":
            hint += f". openprogram gitlab add {address} --unchecked adds it all the same"
        return emit_error(str(problem), as_json=as_json, hint=hint)
    except KeyboardInterrupt:
        print()
        return 130
    if as_json:
        emit_json(data)
    else:
        print(said)
    return 0


__all__ = ["cmd_gitlab"]
