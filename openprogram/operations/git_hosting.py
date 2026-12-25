"""The GitLab servers whose merge requests the App shows, and the sign-in at each.

What Settings > General > Git hosting, the merge request window and
``openprogram gitlab`` do:

* :func:`overview` — the servers with their sign-in, without asking them;
* :func:`add`, :func:`remove` — a server of one's own, with the certificate it
  is signed with. It is asked whether it is GitLab before it is kept;
* :func:`sign_in`, :func:`sign_out` — an access token. It is tried before it is
  kept in the credential store, and never shown again;
* :func:`check` — whether the sign-in works now;
* :func:`token_page` — where a server makes a token.

A refusal is a :class:`FolderGitError` with a code of
:mod:`openprogram.state.worktree.gitlab_api`, ``address`` for an address that
is none, or ``certificate`` for a file that holds none.
"""
from __future__ import annotations

import ssl
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from openprogram.state.worktree import git_hosts, gitlab_api
from openprogram.host._platform.language import tr
from openprogram.state.worktree.folder_git import FolderGitError
from openprogram.state.worktree.git_hosts import GitHost, GitLabServer

#: Reading and changing merge requests, and pushing over https.
SCOPES = ("api",)
_MAX_CERTIFICATE = 256 * 1024


def _place(server: GitLabServer) -> GitHost:
    return GitHost(git_hosts.GITLAB, server.host, "", server.address, server)


def _server(address: object) -> GitLabServer:
    try:
        return git_hosts.server_at(address)
    except ValueError as exc:
        raise FolderGitError(str(exc), code="address") from exc


def token_page(server: GitLabServer) -> str:
    """The page of ``server`` that makes an access token, with name and scopes filled in."""
    return f"{server.address}/-/user_settings/personal_access_tokens?" + urlencode(
        {"name": "OpenProgram", "scopes": ",".join(SCOPES)})


def _certificate(server: GitLabServer) -> dict[str, Any] | None:
    path = git_hosts.certificate_path(server)
    if not path.is_file():
        return None
    from cryptography import x509

    try:
        found = x509.load_pem_x509_certificate(path.read_bytes())
    except (OSError, ValueError):
        return {"subject": "", "expires": None}
    return {"subject": found.subject.rfc4514_string(), "expires": int(found.not_valid_after_utc.timestamp())}


def _row(server: GitLabServer, accounts: dict[str, Any], own: set[str], in_glab: set[str]) -> dict[str, Any]:
    # A backup restored without its credentials has the account and no token.
    account = accounts.get(server.address) if gitlab_api.stored_token(server) else None
    return {
        "address": server.address, "host": server.host, "ssh_hosts": list(server.ssh_hosts) if server.address in own else [],
        "own": server.address in own, "certificate": _certificate(server),
        "account": {name: account.get(name) for name in ("user", "scopes", "expires_at", "added_at", "can_write")} if account else None,
        "glab": server.host in in_glab or (urlsplit(server.address).hostname or "") in in_glab,
        "token_page": token_page(server),
    }


def overview() -> dict[str, Any]:
    """gitlab.com first, then the servers of the settings and those ``glab`` or a token is for."""
    accounts = gitlab_api.accounts()
    glab = gitlab_api.which_glab()
    in_glab = git_hosts.glab_hosts() if glab else set()
    listed = {server.address: server for server in git_hosts.servers()}
    own = set(listed) - {git_hosts.GITLAB_COM}
    for address in (*accounts, *(f"https://{host}" for host in sorted(in_glab))):
        if address not in listed and not any(server.host == address.removeprefix("https://") for server in listed.values()):
            try:
                listed[address] = git_hosts.server_at(address)
            except ValueError:
                continue
    return {"servers": [_row(server, accounts, own, in_glab) for server in listed.values()], "glab_installed": glab is not None}


def _ask_whether_gitlab(server: GitLabServer) -> None:
    """A GitLab server answers this in JSON, also with "401 Unauthorized"."""
    answer = gitlab_api.send(_place(server), gitlab_api.SignIn(""), "GET", "version", timeout=15.0)
    if 300 <= answer.status < 400:
        raise gitlab_api.refused(_place(server), gitlab_api.SignIn(""), answer)
    try:
        data = answer.json()
    except ValueError:
        data = None
    if answer.status not in {200, 401, 403, 429} or not isinstance(data, dict):
        raise gitlab_api.refusal(_place(server), "gl_no_server", f"{server.address} gave no answer of GitLab's API")


def _checked_certificate(text: object) -> bytes:
    data = text.strip().encode("utf-8") + b"\n" if isinstance(text, str) else b""
    if len(data) > _MAX_CERTIFICATE:
        raise FolderGitError(tr("the certificate is too long", "证书过长"), code="certificate")
    try:
        ssl.create_default_context().load_verify_locations(cadata=data.decode("ascii"))
    except (ssl.SSLError, ValueError) as exc:
        raise FolderGitError(tr("a certificate in PEM form is required: it begins with -----BEGIN CERTIFICATE-----",
                                "需要 PEM 格式的证书：它以 -----BEGIN CERTIFICATE----- 开头"),
                             code="certificate") from exc
    if b"PRIVATE KEY" in data:
        raise FolderGitError(tr("this file also holds a private key; give the certificate alone", "这个文件还包含私钥，请只提供证书"), code="certificate")
    return data


def add(address: object, *, ssh_hosts: object = None, certificate: object = None, unchecked: bool = False) -> GitLabServer:
    """Add a server, or change its further names and its certificate. ``unchecked``
    keeps one that does not answer now, such as behind a VPN that is off."""
    server = _server(address)
    pem = _checked_certificate(certificate) if certificate else None
    path = git_hosts.certificate_path(server)
    before = path.read_bytes() if path.is_file() else None
    if pem is not None:
        _write(path, pem)
    try:
        _ask_whether_gitlab(server)
    except FolderGitError as exc:
        if not (unchecked and exc.code == "gl_offline"):
            if pem is not None:
                _write(path, before)
            raise
    try:
        added = git_hosts.add_server(server.address, ssh_hosts=ssh_hosts)
    except ValueError as exc:
        if pem is not None:
            _write(path, before)
        raise FolderGitError(str(exc), code="address") from exc
    gitlab_api.forget_answers()
    return added


def _write(path: Path, data: bytes | None) -> None:
    from openprogram.state.files.private import _private_atomic_write
    from openprogram.state.paths import get_state_dir

    if data is None:
        path.unlink(missing_ok=True)
    else:
        _private_atomic_write(path, lambda file: file.write(data), root=get_state_dir())


def remove(address: object) -> bool:
    """Take a server out, with its token and its certificate; whether there was anything of it."""
    server = _server(address)
    had_token = gitlab_api.forget_token(server)
    path = git_hosts.certificate_path(server)
    had_certificate = path.is_file()
    _write(path, None)
    listed = git_hosts.remove_server(server.address)
    gitlab_api.forget_answers()
    return had_token or had_certificate or listed


def _account(server: GitLabServer, sign_in: gitlab_api.SignIn) -> dict[str, Any]:
    place = _place(server)

    def read(path: str) -> dict[str, Any]:
        answer = gitlab_api.send(place, sign_in, "GET", path, timeout=20.0)
        if answer.status >= 300:
            raise gitlab_api.refused(place, sign_in, answer)
        try:
            found = answer.json()
        except ValueError:
            found = None
        if not isinstance(found, dict):
            raise gitlab_api.refusal(place, "gl_no_server", f"{server.address} gave no answer of GitLab's API")
        return found

    user = read("user")
    try:
        about = read("personal_access_tokens/self")
    except FolderGitError:
        about = {}  # another kind of token, or GitLab before 15.5: it works all the same
    scopes = [str(scope) for scope in about.get("scopes") or ()]
    return {"user": str(user.get("username") or ""), "scopes": scopes, "expires_at": about.get("expires_at"),
            "can_write": "api" in scopes if scopes else None}


def sign_in(address: object, token: object) -> dict[str, Any]:
    """Keep ``token`` for the server once it has accepted it; what is known of the account."""
    server = _server(address)
    given = token.strip() if isinstance(token, str) else ""
    if not given or len(given) > 4000 or any(not 32 < ord(char) < 127 for char in given):
        raise FolderGitError(tr("an access token is required", "需要访问令牌"), code="token")
    about = _account(server, gitlab_api.SignIn("token", given))
    if server.address != git_hosts.GITLAB_COM:
        git_hosts.add_server(server.address)
    gitlab_api.keep_token(server, given, about)
    return about


def sign_out(address: object) -> bool:
    """Remove the token kept here; whether there was one. The server keeps it until it is revoked there."""
    return gitlab_api.forget_token(_server(address))


def check(address: object) -> dict[str, Any]:
    """Ask the server with the sign-in that would be used now. Raises what it refused."""
    server = _server(address)
    used = gitlab_api.sign_in_for(server)
    if not used.kind:
        _ask_whether_gitlab(server)
        return {"sign_in": "", "user": ""}
    return {"sign_in": used.kind, **_account(server, used)}


__all__ = ["SCOPES", "add", "check", "overview", "remove", "sign_in", "sign_out", "token_page"]
