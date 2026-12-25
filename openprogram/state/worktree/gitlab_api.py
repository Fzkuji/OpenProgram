"""Requests to the API of the GitLab server a folder's repository is on.

:func:`call` sends one with the first sign-in there is:

1. a token entered in OpenProgram, kept in the credential store
   (:func:`keep_token`). The request goes out from this computer, also for a
   folder on another machine;
2. the GitLab CLI (``glab``) that is signed in to the server, on the machine
   that has the folder (``glab api``);
3. none, which reads public projects.

A refusal is a :class:`FolderGitError` whose ``code`` names what a person can
do something about and whose ``host`` is the server, so that every client says
it in its own language and offers the next step:

``gl_signed_out``     there is no sign-in and the server wants one
``gl_token_refused``  the token expired, was revoked or is wrong
``gl_scope``          the token may read only, or not this
``gl_forbidden``      the account may not do it
``gl_no_repository``  the project does not exist, or the account may not see it
``gl_offline``        no answer
``gl_untrusted``      the server's certificate is not trusted
``gl_no_server``      what answers at the address is not GitLab's API
``gl_rate_limited``   too many requests

GitLab answers 404 for a private project the account may not see, and for one
nobody may see without a sign-in; the second is ``gl_signed_out``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Mapping, NamedTuple, Optional
from urllib.parse import quote, urlencode, urlsplit

from openprogram.state.facts import host as host_facts
from openprogram.state.user import config as user_config
from openprogram.state.worktree import folder_git, git_hosts
from openprogram.state.worktree.folder_git import FolderGitError
from openprogram.state.worktree.git_hosts import GitHost, GitLabServer

READ_TIMEOUT = 30.0
WRITE_TIMEOUT = 60.0
#: A row of the credential store: no sandbox gets the secrets of this workspace.
_VAULT = ("workspace", "git-hosting")
_KEPT_S = 60.0
_MAX_KEPT = 200
_GLAB_PLACES = tuple(
    str(Path(os.environ[name], *rest)) for name, rest in (
        ("ProgramFiles", ("glab", "glab.exe")), ("ProgramFiles(x86)", ("glab", "glab.exe")),
        ("LOCALAPPDATA", ("Programs", "glab", "glab.exe")),
    ) if os.environ.get(name)
) if sys.platform == "win32" else ("/opt/homebrew/bin/glab", "/usr/local/bin/glab")

_lock = threading.Lock()
_kept: dict[tuple[str, ...], tuple[float, Any]] = {}


class GitLabRefusal(FolderGitError):
    """A refusal of the server or on the way to it; ``status`` is the one of the answer, 0 without one."""

    status = 0


class Answer(NamedTuple):
    status: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8", "replace")) if self.body.strip() else None


class SignIn(NamedTuple):
    """What a request is sent with."""

    kind: str          # "token", "glab" or "" for none
    secret: str = ""   # the token, or the path of ``glab``

    @property
    def key(self) -> str:
        """Tells sign-ins apart in what is kept for a minute, without the token."""
        return f"{self.kind}:{hashlib.sha256(self.secret.encode()).hexdigest()[:16]}"


# -- sign-in ---------------------------------------------------------------------------


def accounts() -> dict[str, dict[str, Any]]:
    """The servers a token is kept for, by address, with what is known of it: ``user``,
    ``scopes``, ``expires_at`` and ``added_at``. The token itself is in the credential store."""
    stored = user_config.read_config_value("gitlab")
    rows = stored.get("accounts") if isinstance(stored, dict) else None
    return {address: row for address, row in rows.items() if isinstance(row, dict)} if isinstance(rows, dict) else {}


def _account_row(address: str, row: dict[str, Any] | None) -> None:
    def write(config: dict) -> None:
        section = config.get("gitlab") if isinstance(config.get("gitlab"), dict) else {}
        rows = dict(section["accounts"]) if isinstance(section.get("accounts"), dict) else {}
        rows.pop(address, None)
        if row is not None:
            rows[address] = row
        config["gitlab"] = {**section, "accounts": rows}

    user_config.update_config(write)


def keep_token(server: GitLabServer, token: str, about: Mapping[str, Any]) -> None:
    """Keep the token of ``server``, in place of an earlier one."""
    from openprogram.state.secrets.vault import get_secret_vault

    get_secret_vault().set_secret(*_VAULT, git_hosts.secret_name(server), token, env_name="GITLAB_TOKEN",
                                  description=f"GitLab access token for {server.address}")
    _account_row(server.address, {**about, "added_at": int(time.time())})
    forget_answers()


def forget_token(server: GitLabServer) -> bool:
    """Remove the token of ``server``; whether there was one."""
    from openprogram.state.secrets.vault import get_secret_vault

    if server.address not in accounts():
        return False
    get_secret_vault().delete_secret(*_VAULT, git_hosts.secret_name(server))
    _account_row(server.address, None)
    forget_answers()
    return True


def stored_token(server: GitLabServer) -> str:
    """The token kept for ``server``, or "". The store is opened only where the settings name one."""
    if server.address not in accounts():
        return ""
    from openprogram.state.secrets.envelope import EnvelopeDecryptionError
    from openprogram.state.secrets.vault import get_secret_vault

    try:
        return get_secret_vault().get_secret_value(*_VAULT, git_hosts.secret_name(server)) or ""
    except EnvelopeDecryptionError:
        return ""  # brought from another computer without its key: a new sign-in replaces it


def which_glab() -> Optional[str]:
    """The GitLab CLI where the folder is, or None."""
    if folder_git.machine_name():
        return folder_git._program_there("glab")
    return shutil.which("glab") or next((place for place in _GLAB_PLACES if os.path.isfile(place)), None)


def _glab_knows(server: GitLabServer) -> bool:
    known = git_hosts.glab_hosts()
    return server.host in known or (urlsplit(server.address).hostname or "") in known


def sign_in_for(server: GitLabServer) -> SignIn:
    token = stored_token(server)
    if token:
        return SignIn("token", token)
    glab = which_glab()
    # The settings of ``glab`` on another machine are not here to look at; it says itself when it is not signed in.
    if glab and (folder_git.machine_name() or _glab_knows(server)):
        return SignIn("glab", glab)
    return SignIn("")


def asks_keychain(server: Optional[GitLabServer]) -> bool:
    """Whether ``glab`` would look for its token in macOS' keychain: it has no token
    of the server in its settings, and none was entered here."""
    if sys.platform != "darwin" or server is None or folder_git.machine_name():
        return False
    if server.address in accounts() or not which_glab() or not _glab_knows(server):
        return False
    known = git_hosts.glab_config()
    row = known.get(server.host) or known.get(urlsplit(server.address).hostname or "") or {}
    return not (row.get("token") or os.environ.get("GITLAB_TOKEN"))


def _certificate(server: GitLabServer) -> Optional[str]:
    """The file with the certificate ``server`` is signed with: the one it was added
    with, else the one Git or ``glab`` on this computer uses for it."""
    own = git_hosts.certificate_path(server)
    if own.is_file():
        return str(own)
    if server.address == git_hosts.GITLAB_COM:
        return None
    row = git_hosts.glab_config().get(server.host) or {}
    named = kept(("certificate", server.address), lambda: _git_certificate(server)) or row.get("ca_cert")
    return str(named) if named and Path(str(named)).is_file() else None


def _git_certificate(server: GitLabServer) -> str:
    try:
        said = folder_git.run_with_deadline(
            ["git", "config", "--global", "--type=path", "--get-urlmatch", "http.sslCAInfo", server.address],
            text=True, encoding="utf-8", errors="replace", timeout=10, env=folder_git._env())
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return said.stdout.strip() if said.returncode == 0 else ""


# -- what is kept for a minute -----------------------------------------------------------


def kept(key: tuple[str, ...], read: Any) -> Any:
    """``read()``, or what it gave less than a minute ago."""
    now = time.monotonic()
    with _lock:
        entry = _kept.get(key)
    if entry is not None and now < entry[0]:
        return entry[1]
    found = read()
    with _lock:
        if len(_kept) >= _MAX_KEPT:
            _kept.clear()
        _kept[key] = (now + _KEPT_S, found)
    return found


def forget_answers() -> None:
    """After a sign-in, a sign-out or another server, nothing read before holds."""
    with _lock:
        _kept.clear()
    with folder_git._cache_lock:
        folder_git._pr_cache.clear()


# -- requests --------------------------------------------------------------------------


def _said(data: Any) -> str:
    """GitLab's own words in the body of a refusal."""
    if not isinstance(data, dict):
        return ""
    found = data.get("error_description") or data.get("message") or data.get("error") or ""
    if isinstance(found, dict):
        rows = [f"{name}: {', '.join(map(str, why)) if isinstance(why, list) else why}" for name, why in found.items()]
        return "; ".join(rows)
    return "; ".join(map(str, found)) if isinstance(found, list) else str(found)


def refusal(place: GitHost, code: str | None, message: str, *, sign_in: str = "", detail: str | None = None,
            command: str | None = None, status: int = 0) -> GitLabRefusal:
    problem = GitLabRefusal(message[:2000], code=code, detail=detail, command=command,
                            host={**place.view(), "sign_in": sign_in})
    problem.status = status
    return problem


def _login_command(server: GitLabServer) -> str:
    return "glab auth login" + ("" if server.host == "gitlab.com" else f" --hostname {server.host}")


def signed_out(place: GitHost, said: str = "", status: int = 0) -> GitLabRefusal:
    assert place.server is not None
    return refusal(place, "gl_signed_out", said or f"no sign-in for {place.server.host}", status=status,
                   command=_login_command(place.server) if which_glab() else None)


def refused(place: GitHost, sign_in: SignIn, answer: Answer) -> GitLabRefusal:
    assert place.server is not None
    try:
        data = answer.json()
    except ValueError:
        data = None
    said, status = _said(data) or f"HTTP {answer.status}", answer.status
    reason = str(data.get("error") or "") if isinstance(data, dict) else ""

    def named(code: str | None, command: str | None = None) -> GitLabRefusal:
        return refusal(place, code, said, sign_in=sign_in.kind, command=command, status=status)

    if status == 429 or (status == 403 and "retry later" in said.lower()):
        return named("gl_rate_limited")
    if status >= 500:
        return named("gl_offline")
    if 300 <= status < 400:
        # The API sends nobody on; an old address, or the page of another sign-in before the server, does.
        said = f"{place.server.address} sends requests on to {answer.headers.get('location') or 'another address'}"
        return named("gl_no_server")
    if reason == "insufficient_scope" or "insufficient_scope" in answer.headers.get("www-authenticate", ""):
        return named("gl_scope")
    if status == 401:
        if not sign_in.kind:
            return signed_out(place, said, status)
        return named("gl_token_refused", _login_command(place.server) if sign_in.kind == "glab" else None)
    if status == 403:
        return named("gl_forbidden")
    if status == 404 and not sign_in.kind:
        return signed_out(place, said, status)
    if status == 404 and "project" in said.lower():
        return named("gl_no_repository")
    return named(None)


def _through_glab(place: GitHost, glab: str, method: str, path: str, body: bytes | None, timeout: float) -> Answer:
    assert place.server is not None
    argv = [glab, "api", path, "--hostname", place.server.host, "-X", method, "--include"]
    if body is not None:
        argv += ["-H", "Content-Type: application/json", "--input", "-"]
    try:
        proc = folder_git._run(argv, timeout, data=None if body is None else body.decode("utf-8"))
    except subprocess.TimeoutExpired as exc:
        raise refusal(place, "gl_offline", f"{place.server.host} did not answer in time", sign_in="glab") from exc
    except OSError as exc:
        raise refusal(place, None, str(exc), sign_in="glab") from exc
    head, _, rest = _HEAD_END.sub("\0", proc.stdout, count=1).partition("\0")
    lines = head.splitlines()
    found = re.match(r"HTTP/[\d.]+ (?:HTTP/[\d.]+ )?(\d{3})", lines[0]) if lines else None
    if found:
        headers = {name.strip().lower(): value.strip() for name, sep, value in (line.partition(":") for line in lines[1:]) if sep}
        return Answer(int(found.group(1)), headers, rest.encode("utf-8"))
    said = (proc.stderr or proc.stdout).strip() or "glab api failed"
    if re.search(r"x509|certificate", said, re.I):
        raise refusal(place, "gl_untrusted", said, sign_in="glab")
    if re.search(r"dial tcp|no such host|timeout|connection refused|network is unreachable|TLS handshake|EOF", said, re.I):
        raise refusal(place, "gl_offline", said, sign_in="glab")
    if re.search(r"glab auth login|not (?:been )?authenticated|no token|unauthenticated", said, re.I):
        raise signed_out(place, said)
    raise refusal(place, None, said, sign_in="glab")


_HEAD_END = re.compile(r"\r?\n\r?\n")


def send(place: GitHost, sign_in: SignIn, method: str, path: str, *, query: Mapping[str, Any] | None = None,
         body: Any = None, timeout: float | None = None) -> Answer:
    """The server's answer to one request, whatever its status. ``path`` is one of the API, or ``graphql``."""
    server = place.server
    if server is None:
        raise FolderGitError("the repository is not on a GitLab server")
    wanted = {name: str(value).lower() if isinstance(value, bool) else str(value)
              for name, value in (query or {}).items() if value is not None}
    path = f"{path}?{urlencode(wanted)}" if wanted else path
    data = None if body is None else json.dumps(body).encode("utf-8")
    limit = timeout or (READ_TIMEOUT if method == "GET" else WRITE_TIMEOUT)
    if sign_in.kind == "glab":
        return _through_glab(place, sign_in.secret, method, path, data, limit)
    url = f"{server.address}/api/graphql" if path == "graphql" else f"{server.api}/{path}"
    headers = {"Accept": "application/json", **({"Content-Type": "application/json"} if data is not None else {}),
               **({"Authorization": f"Bearer {sign_in.secret}"} if sign_in.kind == "token" else {})}
    try:
        return Answer(*host_facts.git_host_request(
            method, url, headers, data, certificate=_certificate(server), timeout=limit))
    except ssl.SSLError as exc:
        raise refusal(place, "gl_untrusted", str(exc), sign_in=sign_in.kind) from exc
    except ConnectionError as exc:
        raise refusal(place, "gl_offline", f"{server.host} did not answer" + (f": {exc}" if str(exc) else ""),
                      sign_in=sign_in.kind) from exc


def answer_of(place: GitHost, method: str, path: str, **options: Any) -> Answer:
    """The answer to a request that was accepted; the refusal is raised."""
    assert place.server is not None
    sign_in = sign_in_for(place.server)
    if method != "GET" and path != "graphql" and not sign_in.kind:
        raise signed_out(place)
    answer = send(place, sign_in, method, path, **options)
    if answer.status >= 300:
        raise refused(place, sign_in, answer)
    return answer


def call(place: GitHost, method: str, path: str, **options: Any) -> Any:
    """The data in the answer to a request."""
    return _data(place, answer_of(place, method, path, **options))


def _data(place: GitHost, answer: Answer) -> Any:
    try:
        return answer.json()
    except ValueError as exc:
        # A web server that has no such API sends its page, and one behind another sign-in the page of that.
        raise refusal(place, "gl_no_server", f"{place.server.address if place.server else ''} gave no answer of GitLab's API") from exc


def page_of(place: GitHost, path: str, page: int, size: int, **query: Any) -> tuple[list[dict[str, Any]], int | None, int]:
    """One page of a list: its rows, the number of the next page, and how many rows
    all pages have (-1 where GitLab does not count them, as above ten thousand)."""
    answer = answer_of(place, "GET", path, query={**query, "per_page": size, "page": page})
    found = _data(place, answer)
    following, total = answer.headers.get("x-next-page", ""), answer.headers.get("x-total", "")
    return ([row for row in found if isinstance(row, dict)] if isinstance(found, list) else [],
            int(following) if following.isdigit() else None, int(total) if total.isdigit() else -1)


def pages(place: GitHost, path: str, *, most: int = 10, **query: Any) -> list[dict[str, Any]]:
    """The rows of the first ``most`` pages of a list, a hundred on each."""
    rows: list[dict[str, Any]] = []
    page: int | None = 1
    while page and page <= most:
        found, page, _total = page_of(place, path, page, 100, **query)
        rows += found
    return rows


def graphql(place: GitHost, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """The data GraphQL gives, or nothing where the server has no such field: every caller goes on without it."""
    try:
        found = call(place, "POST", "graphql", body={"query": query, "variables": variables}, timeout=READ_TIMEOUT)
    except FolderGitError:
        return {}
    data = found.get("data") if isinstance(found, dict) and not found.get("errors") else None
    return data if isinstance(data, dict) else {}


def project_path(project: object) -> str:
    """The path of a project in the API, by its number or by its full name."""
    return f"projects/{quote(str(project), safe='')}"


def _key(place: GitHost, what: str) -> tuple[str, ...]:
    assert place.server is not None
    return (what, folder_git.machine_name(), place.server.address, sign_in_for(place.server).key)


def me(place: GitHost) -> dict[str, Any]:
    """The signed-in account, or an empty one without a sign-in."""
    assert place.server is not None
    if not sign_in_for(place.server).kind:
        return {}
    return kept(_key(place, "me"), lambda: call(place, "GET", "user") or {})


def project(place: GitHost, name: object = None) -> dict[str, Any]:
    """The project of ``place``, or the one named."""
    wanted = str(name or place.project)
    return kept((*_key(place, "project"), wanted), lambda: call(place, "GET", project_path(wanted)) or {})


__all__ = [
    "Answer", "GitLabRefusal", "SignIn", "accounts", "answer_of", "asks_keychain", "call", "forget_answers", "forget_token", "graphql",
    "keep_token", "kept", "me", "page_of", "pages", "project", "project_path", "refusal", "refused", "send", "sign_in_for", "signed_out",
    "stored_token", "which_glab",
]
