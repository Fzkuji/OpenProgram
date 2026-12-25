"""Which service hosts the repository of a folder, and the GitLab servers it can be.

* :func:`of_folder` — the :class:`GitHost` of a checkout's ``origin``: GitHub,
  GitLab, one whose pull requests are not supported (Bitbucket, Azure DevOps),
  or a server nobody has named yet.
* :func:`servers`, :func:`add_server`, :func:`remove_server` — the GitLab
  servers of the setting ``gitlab.servers``. gitlab.com, a host whose name
  begins with ``gitlab`` and the hosts ``glab`` is signed in to need no entry.

An entry has the web address of the server, with the folder GitLab is installed
in when that is not the top of the host, and the other host names remotes use
for it. The certificate of a server that signs its own is a file of the state
directory (:func:`certificate_path`); it is public, the token is not
(:mod:`.gitlab_api`).
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, NamedTuple, Optional
from urllib.parse import quote, unquote, urlsplit

from openprogram.host._platform.language import tr
from openprogram.state.user import config as user_config
from openprogram.state.worktree import folder_git
from openprogram.state.worktree.folder_git import FolderGitError

GITLAB_COM = "https://gitlab.com"
_BUILT_IN_SSH = ("altssh.gitlab.com",)
MAX_SERVERS = 50

GITHUB, GITLAB, BITBUCKET, AZURE = "github", "gitlab", "bitbucket", "azure"
#: What the services are called; they are the same in every language.
NAMES = {GITHUB: "GitHub", GITLAB: "GitLab", BITBUCKET: "Bitbucket", AZURE: "Azure DevOps"}

_HOST = re.compile(r"[a-z0-9_](?:[a-z0-9_.-]*[a-z0-9_])?(?::\d{1,5})?|\[[0-9a-f:.]+\](?::\d{1,5})?", re.I)
_REMOTE_ROW = re.compile(r"^(\S+)\t(.+?) \((fetch|push)\)")
#: ``user@host:path``, with no slash before the colon; one letter is a drive of Windows.
_SCP = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]{2,}|\[[^\]]+\]):(?!//)(.+)$")


class GitLabServer(NamedTuple):
    """A GitLab server by its web address, ``https://host[:port][/folder]``."""

    address: str
    #: Other hosts remotes name for it: mostly one for SSH, or a former name or port.
    ssh_hosts: tuple[str, ...] = ()

    @property
    def host(self) -> str:
        """The host with its port, as ``glab`` names it."""
        return urlsplit(self.address).netloc

    @property
    def api(self) -> str:
        return f"{self.address}/api/v4"


@dataclass(frozen=True)
class GitHost:
    """Where the ``origin`` of a checkout is."""

    #: One of :data:`NAMES`, "" for a server nobody has named, None for a repository on a disk or without a remote.
    kind: Optional[str]
    #: The host in the remote's address.
    host: str = ""
    #: The repository on it, such as ``group/subgroup/project``.
    project: str = ""
    #: Its page in a browser.
    page: str = ""
    server: Optional[GitLabServer] = None

    @property
    def name(self) -> str:
        return NAMES.get(self.kind or "", self.host)

    def branch_page(self, branch: object) -> str:
        """The page of ``branch`` in a browser, or of the repository without one."""
        if not self.page or not isinstance(branch, str) or not branch:
            return self.page
        name = quote(branch, safe="/")
        if self.kind == GITLAB:
            return f"{self.page}/-/tree/{name}"
        if self.kind == AZURE:
            return f"{self.page}?version=GB{quote(branch, safe='')}"
        if self.kind == BITBUCKET:
            return (f"{self.page}/branch/{name}" if self.host == "bitbucket.org"
                    else f"{self.page}/browse?at={quote(f'refs/heads/{branch}', safe='')}")
        return f"{self.page}/tree/{name}"

    def view(self, branch: object = None) -> dict[str, Any]:
        """What the clients are told of it; ``address`` is the GitLab server's, which a sign-in names."""
        return {"kind": self.kind or "", "name": self.name, "host": self.host, "url": self.branch_page(branch),
                **({"address": self.server.address} if self.server else {})}


NOWHERE = GitHost(None)


def _address(value: object) -> str:
    """``value`` as the web address of a server, or ValueError."""
    text = value.strip() if isinstance(value, str) else ""
    if text and "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
    except ValueError:
        parts = urlsplit("")
    if parts.scheme == "http":
        raise ValueError(tr("the address must begin with https://, because the token is sent to it",
                            "地址必须以 https:// 开头，因为令牌会发送到这个地址"))
    if parts.scheme != "https" or not _HOST.fullmatch(parts.netloc) or parts.query or parts.fragment:
        raise ValueError(tr("enter the web address of the server, such as https://gitlab.example.com",
                            "请输入服务器的网页地址，例如 https://gitlab.example.com"))
    path = re.sub(r"/(?:api/v4|users/sign_in)?/*$", "", parts.path)
    if path and not re.fullmatch(r"(?:/[\w.~-]+)+", path):
        raise ValueError(tr("enter the web address of the server, such as https://gitlab.example.com",
                            "请输入服务器的网页地址，例如 https://gitlab.example.com"))
    return f"https://{parts.netloc.lower().removesuffix(':443')}{path}"


def _entry(value: object) -> dict[str, Any]:
    if isinstance(value, str):
        value = {"address": value}
    if not isinstance(value, dict) or set(value) - {"address", "ssh_hosts"}:
        raise ValueError('a server is written as {"address": "https://gitlab.example.com", "ssh_hosts": []}')
    names = value.get("ssh_hosts") or []
    if not isinstance(names, list) or len(names) > 20 or not all(isinstance(name, str) for name in names):
        raise ValueError("ssh_hosts is a list of host names")
    names = [name.strip().lower() for name in names if name.strip()]
    if any(not _HOST.fullmatch(name) for name in names):
        raise ValueError("ssh_hosts is a list of host names, without a user or a path")
    return {"address": _address(value.get("address")), "ssh_hosts": sorted(set(names))}


def normalized_servers(value: object) -> list[dict[str, Any]]:
    """The stored form of ``gitlab.servers``; ValueError says what is wrong with it."""
    if not isinstance(value, list) or len(value) > MAX_SERVERS:
        raise ValueError(f"a list of at most {MAX_SERVERS} GitLab servers is required")
    rows = [_entry(row) for row in value]
    if len({row["address"] for row in rows}) != len(rows):
        raise ValueError("a GitLab server is listed twice")
    return rows


def servers() -> list[GitLabServer]:
    """gitlab.com and the servers of the setting. An entry that cannot be read is left out."""
    stored = user_config.read_config_value("gitlab")
    rows = stored.get("servers") if isinstance(stored, dict) else None
    found: dict[str, GitLabServer] = {GITLAB_COM: GitLabServer(GITLAB_COM, _BUILT_IN_SSH)}
    for row in rows if isinstance(rows, list) else ():
        try:
            entry = _entry(row)
        except ValueError:
            continue
        known = found.get(entry["address"])
        names = tuple(dict.fromkeys((*(known.ssh_hosts if known else ()), *entry["ssh_hosts"])))
        found[entry["address"]] = GitLabServer(entry["address"], names)
    return list(found.values())


def server_at(address: object) -> GitLabServer:
    """The server of this address, one of the setting or not."""
    wanted = _address(address)
    return next((server for server in servers() if server.address == wanted), GitLabServer(wanted))


def _change(change) -> None:
    def write(config: dict) -> None:
        section = config.get("gitlab") if isinstance(config.get("gitlab"), dict) else {}
        rows = section.get("servers") if isinstance(section.get("servers"), list) else []
        config["gitlab"] = {**section, "servers": normalized_servers(change(rows))}

    user_config.update_config(write)


def add_server(address: object, *, ssh_hosts: object = None) -> GitLabServer:
    """Add a server or, when it is there, the further host names remotes use for it."""
    entry = _entry({"address": address, "ssh_hosts": ssh_hosts or []})
    host = urlsplit(entry["address"]).hostname
    entry["ssh_hosts"] = [name for name in entry["ssh_hosts"] if name != host]

    def change(rows: list) -> list:
        kept = [_entry(row) for row in rows]
        for row in kept:
            if row["address"] == entry["address"]:
                row["ssh_hosts"] = sorted({*row["ssh_hosts"], *entry["ssh_hosts"]})
                return kept
        return [*kept, entry]

    if entry["address"] != GITLAB_COM or entry["ssh_hosts"]:
        _change(change)
    return server_at(entry["address"])


def remove_server(address: object) -> bool:
    """Take a server out of the setting; whether it was in it."""
    wanted, found = _address(address), []

    def change(rows: list) -> list:
        kept = []
        for row in rows:
            (found if _entry(row)["address"] == wanted else kept).append(row)
        return kept

    _change(change)
    return bool(found)


def certificate_path(server: GitLabServer) -> Path:
    """Where the certificate of a server that signs its own is kept."""
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "forge" / "certificates" / f"{secret_name(server)}.pem"


def secret_name(server: GitLabServer) -> str:
    """The server as a name of files and of the entries of the credential store. The digest
    keeps apart addresses that differ only in characters a name cannot have."""
    readable = re.sub(r"[^a-z0-9.-]", "_", server.address.removeprefix("https://"))[:100]
    return f"gitlab_{readable}_{hashlib.sha256(server.address.encode()).hexdigest()[:8]}"


def glab_config() -> dict[str, dict[str, Any]]:
    """What ``glab`` on this computer has written down of each host."""
    import yaml

    home, given = Path.home(), os.environ.get("GLAB_CONFIG_DIR")
    folders = [Path(given)] if given else [
        *([Path(os.environ["XDG_CONFIG_HOME"], "glab-cli")] if os.environ.get("XDG_CONFIG_HOME") else []),
        *([home / "Library" / "Application Support" / "glab-cli"] if sys.platform == "darwin" else []),
        *([Path(os.environ["LOCALAPPDATA"], "glab-cli")] if os.environ.get("LOCALAPPDATA") else []),
        home / ".config" / "glab-cli",
    ]
    for folder in folders:
        try:
            read = yaml.safe_load((folder / "config.yml").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        hosts = read.get("hosts") if isinstance(read, dict) else None
        if isinstance(hosts, dict):
            return {str(host).lower(): kept if isinstance(kept, dict) else {} for host, kept in hosts.items()}
    return {}


def glab_hosts() -> set[str]:
    """The hosts ``glab`` is signed in to. Its settings name gitlab.com from the first
    start on, so for that one only a token or an account counts."""
    named = any(os.environ.get(name) for name in ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN"))
    return {host for host, row in glab_config().items()
            if host != "gitlab.com" or named or any(row.get(name) for name in ("token", "user", "is_oauth2", "job_token"))}


class Remote(NamedTuple):
    """The address of a remote, taken apart."""

    scheme: str  # "ssh", "https" or "http"
    host: str    # with the port for https, without it for SSH
    path: str    # without the slash before it and ``.git`` behind it


def parse_remote(url: str) -> Optional[Remote]:
    """``url`` when it is one of a server, None for a folder."""
    text = url.strip()
    if "://" in text:
        try:
            parts = urlsplit(text)
        except ValueError:  # such as a bracket that is not closed
            return None
        scheme = parts.scheme.lower().removeprefix("git+")
        if scheme not in {"ssh", "https", "http", "git"} or not parts.hostname:
            return None
        host, path = parts.hostname.lower(), parts.path
        if scheme in {"https", "http"}:
            host = parts.netloc.rpartition("@")[2].lower().removesuffix(":443" if scheme == "https" else ":80")
        scheme = "ssh" if scheme == "git" else scheme
    else:
        found = _SCP.match(text)
        if not found:
            return None
        scheme, host, path = "ssh", found.group(1).lower(), found.group(2)
    path = unquote(path).strip("/")
    path = path.removesuffix(".git").rstrip("/")
    return Remote(scheme, host, path) if path else None


def _gitlab(remote: Remote, server: GitLabServer) -> GitHost:
    path, folder = remote.path, urlsplit(server.address).path.strip("/")
    if folder and remote.scheme != "ssh":
        path = path.removeprefix(f"{folder}/")
    return GitHost(GITLAB, remote.host, path, f"{server.address}/{path}", server)


def _matching(remote: Remote) -> Optional[GitLabServer]:
    """The server of the setting ``remote`` is on; of two on one host the one whose folder the path begins with."""
    found = []
    name = re.sub(r":\d+$", "", remote.host)
    for server in servers():
        parts = urlsplit(server.address)
        if remote.scheme == "ssh":
            if remote.host == (parts.hostname or "") or remote.host in server.ssh_hosts:
                found.append(server)
        elif remote.host in server.ssh_hosts or name in server.ssh_hosts:
            found.append(server)  # another name of the server; its API is asked at the server's own address
        elif remote.host == server.host and f"{remote.path}/".startswith(f"{parts.path.strip('/')}/".lstrip("/")):
            found.append(server)
    return max(found, key=lambda server: len(server.address), default=None)


def _azure(remote: Remote) -> Optional[GitHost]:
    parts = remote.path.split("/")
    if remote.scheme == "ssh" and remote.host in {"ssh.dev.azure.com", "vs-ssh.visualstudio.com"} and len(parts) == 4:
        organization, project, name = parts[1:]
        address = f"dev.azure.com/{quote(organization)}"
    elif "_git" in parts[:-1]:
        name = parts[-1]
        address, project = f"{remote.host}/{quote('/'.join(parts[:-3]))}".rstrip("/"), "/".join(parts[-3:-2])
    else:
        return None
    page = "/".join(filter(None, (f"https://{address}", quote(project), "_git", quote(name))))
    return GitHost(AZURE, remote.host, remote.path, page)


def _bitbucket(remote: Remote) -> Optional[GitHost]:
    if remote.host in {"bitbucket.org", "altssh.bitbucket.org"}:
        return GitHost(BITBUCKET, "bitbucket.org", remote.path, f"https://bitbucket.org/{quote(remote.path)}")
    own = remote.path.removeprefix("scm/").split("/")
    if len(own) == 2 and (remote.path.startswith("scm/") or remote.host.startswith("bitbucket")):
        # A server of its own: its pages have another form than its remotes.
        group = f"users/{own[0][1:]}" if own[0].startswith("~") else f"projects/{own[0].upper()}"
        return GitHost(BITBUCKET, remote.host, remote.path, f"https://{remote.host}/{group}/repos/{quote(own[1])}")
    return None


def host_of(url: str) -> GitHost:
    """The service the remote address ``url`` is on."""
    remote = parse_remote(url)
    if remote is None:
        return NOWHERE
    if remote.host in {"github.com", "ssh.github.com", "www.github.com"} or remote.host.endswith(".ghe.com"):
        host = "github.com" if remote.host.endswith("github.com") else remote.host
        return GitHost(GITHUB, host, remote.path, f"https://{host}/{quote(remote.path)}")
    server = _matching(remote)
    if server is not None:
        return _gitlab(remote, server)
    if remote.host.startswith("gitlab"):
        return _gitlab(remote, GitLabServer(f"https://{remote.host}"))
    known = _azure(remote) or _bitbucket(remote)
    if known is not None:
        return known
    if folder_git.machine_name() == "" and remote.host in glab_config():
        return _gitlab(remote, GitLabServer(f"https://{remote.host}"))
    return GitHost("", remote.host, remote.path, f"https://{remote.host}/{quote(remote.path)}")


def remotes(folder: str) -> dict[str, str]:
    """The remotes of the checkout with the addresses git reads from."""
    code, out, _err = folder_git._read(folder, "remote", "-v")
    rows = (_REMOTE_ROW.match(line) for line in out.splitlines()) if code == 0 else ()
    return {row.group(1): row.group(2) for row in rows if row and row.group(3) == "fetch"}


def of_remotes(found: Mapping[str, str]) -> GitHost:
    """The service of ``origin``, or of the only remote when that has another name."""
    url = found.get("origin") or (next(iter(found.values())) if len(found) == 1 else "")
    return host_of(url) if url else NOWHERE


def of_folder(path: object) -> GitHost:
    """The service that hosts the repository of ``path``; NOWHERE for a folder git cannot say it of."""
    try:
        folder = folder_git._folder(path)
    except FolderGitError:
        return NOWHERE
    return of_remotes(remotes(folder))


def is_supported(place: GitHost) -> bool:
    return place.kind not in {BITBUCKET, AZURE}


def unsupported(place: GitHost, branch: object = None) -> FolderGitError:
    """The refusal for a service whose pull requests cannot be read here, with the page that has them."""
    return FolderGitError(f"pull requests on {place.name} are not supported here", code="host_unsupported",
                          host=place.view(branch))


def explained(place: GitHost, refusal: FolderGitError) -> FolderGitError:
    """``refusal`` of ``gh``, or for a server that nobody has named that this is why."""
    if place.kind != "" or refusal.code not in {"gh_missing", "gh_signed_out", "gh_no_repository"}:
        return refusal
    return FolderGitError(f"it is not known what service {place.host} runs", code="host_unknown",
                          detail=str(refusal), host=place.view())


__all__ = [
    "AZURE", "BITBUCKET", "GITHUB", "GITLAB", "GITLAB_COM", "GitHost", "GitLabServer", "NAMES", "NOWHERE", "Remote",
    "add_server", "certificate_path", "explained", "glab_config", "glab_hosts", "host_of", "is_supported", "normalized_servers", "of_folder",
    "of_remotes", "parse_remote", "remotes", "remove_server", "secret_name", "server_at", "servers", "unsupported",
]
