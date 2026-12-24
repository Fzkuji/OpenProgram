"""What happened in a GitHub or GitLab repository, asked at intervals.

No public address is needed, since nothing calls this computer. GitHub is
asked through the GitHub CLI when it is installed and signed in, with a token
added for tasks, or without a sign-in for a public repository, which GitHub
allows 60 times an hour. A GitLab server is asked the way the merge request
window asks it (:mod:`openprogram.state.worktree.gitlab_api`): below its folder,
with its certificate, and with a token added for tasks, the one entered for the
server, or the sign-in of the GitLab CLI.
"""
from __future__ import annotations

from dataclasses import replace
import datetime as dt
import json
import re
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from . import EventError, Item, Reading, SourceError, cut, fits, one_line

CONSUMER = "runtime.event_source.repository"
_PAGE = 30
_TEXT = 3000
_KEEP = 400
_NAME = re.compile(r"[A-Za-z0-9_.\-]+(/[A-Za-z0-9_.\-]+)+\Z")

_WRONG = "event.repository must be owner/name on GitHub, or the address of a project on GitLab"
_WRONG_ZH = "仓库应为 GitHub 上的 owner/name，或 GitLab 项目的地址"

_WORDS = {
    "issue": ("New issue", "新议题"), "pull_request": ("New pull request", "新拉取请求"),
    "comment": ("New comment", "新评论"), "release": ("New release", "新发行版"),
    "push": ("New commit", "新提交"), "failed_run": ("Failed run", "失败的运行"),
}


def normalized(value: str) -> str:
    """``owner/name`` for GitHub, or ``https://gitlab.example.com/group/name``."""
    value = value.strip().rstrip("/").removesuffix(".git")
    if value.startswith("git@") and ":" in value:
        host, _, path = value[len("git@"):].partition(":")
        value = f"https://{host}/{path}"
    if "://" not in value and value.lower().startswith(("github.com/", "gitlab.com/", "www.github.com/")):
        value = "https://" + value
    if "://" not in value:
        if not _NAME.fullmatch(value) or value.count("/") != 1:
            raise EventError(_WRONG, _WRONG_ZH)
        return value
    parts = urlsplit(value)
    path = parts.path.strip("/").partition("/-/")[0]
    host = (parts.hostname or "").removeprefix("www.")
    if parts.scheme not in ("http", "https") or not host or not _NAME.fullmatch(path):
        raise EventError(_WRONG, _WRONG_ZH)
    if host == "github.com":
        return "/".join(path.split("/")[:2])
    address = f"{parts.scheme}://{host}{f':{parts.port}' if parts.port else ''}/{path}"
    from openprogram.state.worktree import git_hosts

    if not git_hosts.is_supported(git_hosts.host_of(address)):
        raise EventError(f"Repositories on {git_hosts.host_of(address).name} are not supported; GitHub and GitLab are",
                         f"不支持 {git_hosts.host_of(address).name} 上的仓库；支持 GitHub 和 GitLab")
    return address


def _place(event: dict[str, Any]) -> Any:
    """The project on its GitLab server, which can be in a folder of the host."""
    from openprogram.state.worktree import git_hosts

    found = git_hosts.host_of(event["repository"])
    if found.kind == git_hosts.GITLAB:
        return found
    parts = urlsplit(event["repository"])
    return git_hosts.GitHost(git_hosts.GITLAB, parts.netloc, parts.path.strip("/"), event["repository"],
                             git_hosts.GitLabServer(f"https://{parts.netloc}"))


def _on_github(event: dict[str, Any]) -> bool:
    return "://" not in event["repository"]


def _token(event: dict[str, Any]) -> str:
    """The token the task names, or the one added for its server."""
    from openprogram.state import event_accounts

    server = "https://github.com" if _on_github(event) else "{0.scheme}://{0.netloc}".format(urlsplit(event["repository"]))
    place = _place(event) if event["repository"].startswith("https://") else None
    # A token added for the host serves a GitLab in a folder of it; one for the folder nothing beside it.
    servers = {server, place.server.address} if place and place.host == urlsplit(event["repository"]).netloc else {server}
    if event.get("account"):
        account = event_accounts.with_secret(event["account"])
        if account is None or account.get("kind") != "repository":
            raise SourceError("The access token of this task was removed. Choose another one.",
                              "此任务使用的访问令牌已被移除，请另选一个。")
        if str(account["host"]).rstrip("/") not in servers:
            raise SourceError(f"The chosen token is for {account['host']}, not for {server}.",
                              f"所选令牌用于 {account['host']}，不用于 {server}。")
        return str(account["secret"])
    row = next((row for row in event_accounts.accounts("repository") if str(row.get("host")).rstrip("/") in servers), None)
    account = event_accounts.with_secret(row["id"]) if row else None
    if account is None and place is not None:
        # The sign-in of the merge request window. It is sent to the address it was entered for and to no other.
        from openprogram.state.worktree import gitlab_api

        return gitlab_api.stored_token(place.server)
    return str(account["secret"]) if account else ""


def _refused(code: int, server: str, signed_in: bool) -> SourceError:
    if code in (301, 302, 307, 308):
        return SourceError(f"The repository has moved on {server}. Enter its new name.", f"仓库在 {server} 上已迁移，请填写新的名称。")
    if code in (403, 429) and not signed_in:
        return SourceError(f"{server} allows only a few requests without a sign-in. Add an access token.",
                           f"{server} 对未登录的请求有次数限制，请添加访问令牌。")
    if code in (401, 403):
        return SourceError(f"{server} refused the request (HTTP {code}). The token may have expired or lack a permission.",
                           f"{server} 拒绝了请求（HTTP {code}）。令牌可能已过期或缺少权限。")
    if code == 404:
        return SourceError(f"{server} has no such repository, or it is private and this sign-in cannot see it.",
                           f"{server} 上没有这个仓库，或它是私有仓库而当前登录无权查看。")
    return SourceError(f"{server} answered with HTTP {code}.", f"{server} 返回 HTTP {code}。")


def _http(address: str, headers: dict[str, str], server: str, signed_in: bool) -> Any:
    import httpx

    from openprogram.host.security.safe_http import safe_client
    from openprogram.host.security.url_policy import URLPolicyError

    try:
        with safe_client(CONSUMER) as client:
            answer = client.get(address, headers={"User-Agent": "OpenProgram", **headers}, timeout=30.0)
        if answer.status_code >= 300:
            raise _refused(answer.status_code, server, signed_in)
        return answer.json()
    except httpx.HTTPError as exc:
        raise SourceError(f"{server} could not be reached.", f"无法连接到 {server}。") from exc
    except (URLPolicyError, ValueError) as exc:
        raise SourceError(f"{server} gave no usable answer.", f"{server} 没有返回可用的内容。") from exc


def _ask_gitlab(place: Any, token: str, path: str, query: dict[str, Any]) -> Any:
    """The answer of the server of ``place``, whose certificate and sign-in are those of the merge request window."""
    from openprogram.state.worktree import folder_git, gitlab_api

    at = place.server.host
    try:
        if token:
            sign_in = gitlab_api.SignIn("token", token)
        # On macOS glab may keep its sign-in in the keychain, which nothing in the background opens.
        elif gitlab_api.asks_keychain(place.server):
            sign_in = gitlab_api.SignIn("")
        else:
            sign_in = gitlab_api.sign_in_for(place.server)
        answer = gitlab_api.send(place, sign_in, "GET", path, query=query, timeout=30.0)
        if answer.status >= 300:
            raise _refused(answer.status, at, bool(sign_in.kind))
        return answer.json()
    except folder_git.FolderGitError as exc:
        if exc.code == "gl_untrusted":
            raise SourceError(f"The certificate of {at} is not trusted. Add it under Settings > General > Git hosting.",
                              f"不信任 {at} 的证书。请在“设置 > 通用 > Git 托管服务”中添加它。") from exc
        raise SourceError(f"{at} could not be reached.", f"无法连接到 {at}。") from exc
    except ValueError as exc:
        raise SourceError(f"{at} gave no usable answer.", f"{at} 没有返回可用的内容。") from exc


def user_of(host: str, token: str) -> str:
    """Whose token it is, asked of the server at ``host``; :class:`SourceError` when it cannot be used."""
    from openprogram.state.worktree import git_hosts

    host = host.rstrip("/")
    if urlsplit(host).hostname == "github.com":
        return _name(_http("https://api.github.com/user", {"Authorization": f"Bearer {token}"}, "GitHub", True))
    if not host.startswith("https://"):
        return _name(_http(f"{host}/api/v4/user", {"Authorization": f"Bearer {token}"}, urlsplit(host).netloc, True))
    place = git_hosts.GitHost(git_hosts.GITLAB, urlsplit(host).netloc, "", host, git_hosts.GitLabServer(host))
    return _name(_ask_gitlab(place, token, "user", {}))


def _gh(path: str) -> Any:
    """The answer of ``gh api``, or ``None`` when the CLI cannot be used unattended."""
    from openprogram.state.worktree import folder_git, pull_requests

    try:
        # On macOS gh may keep its sign-in in the keychain, which nothing in the background opens.
        if folder_git._which_gh() is None or folder_git.gh_asks_keychain():
            return None
        return json.loads(pull_requests._gh(".", "api", path, "--hostname", "github.com"))
    except folder_git.FolderGitError as exc:
        if exc.code in ("gh_signed_out", "gh_missing", "gh_sso"):
            return None
        if exc.code == "gh_offline":
            raise SourceError("GitHub could not be reached.", "无法连接到 GitHub。") from exc
        if exc.code == "gh_rate_limited":
            raise SourceError("GitHub's limit of requests is reached; the next check tries again.",
                              "已达到 GitHub 的请求次数上限，下次检查会重试。") from exc
        if "404" in str(exc):
            raise _refused(404, "GitHub", True) from exc
        raise SourceError(f"GitHub refused the request: {one_line(exc, 200)}", f"GitHub 拒绝了请求：{one_line(exc, 200)}") from exc
    except ValueError as exc:
        raise SourceError("GitHub gave no usable answer.", "GitHub 没有返回可用的内容。") from exc


class _Asked:
    """One look at a repository: which server, with which sign-in."""

    def __init__(self, event: dict[str, Any]) -> None:
        self.github = _on_github(event)
        self.token = _token(event)
        #: The page of a list that is asked for, and how many entries the last answer had.
        self.page, self.rows = 1, 0
        repository = event["repository"]
        self.place = _place(event) if repository.startswith("https://") else None
        if self.github:
            self.server, self.root = "GitHub", f"repos/{repository}"
        elif self.place is not None:
            self.server, self.root = self.place.server.host, f"projects/{quote(self.place.project, safe='')}"
        else:
            parts = urlsplit(repository)
            self.server = parts.netloc
            self.root = f"{parts.scheme}://{parts.netloc}/api/v4/projects/{quote(parts.path.strip('/'), safe='')}"

    def get(self, path: str, **query: Any) -> list[dict[str, Any]]:
        query = {key: value for key, value in {**query, "page": self.page if self.page > 1 else None}.items() if value}
        address = f"{self.root}/{path}?{urlencode(query)}"
        if self.github:
            answer = None if self.token else _gh(address)
            if answer is None:
                headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
                if self.token:
                    headers["Authorization"] = f"Bearer {self.token}"
                answer = _http(f"https://api.github.com/{address}", headers, "GitHub", bool(self.token))
        elif self.place is not None:
            answer = _ask_gitlab(self.place, self.token, f"{self.root}/{path}", query)
        else:
            answer = _http(address, {"Authorization": f"Bearer {self.token}"} if self.token else {},
                           self.server, bool(self.token))
        rows = answer.get("workflow_runs") if isinstance(answer, dict) else answer
        if not isinstance(rows, list):
            raise SourceError(f"{self.server} gave no usable answer.", f"{self.server} 没有返回可用的内容。")
        self.rows = len(rows)
        return [row for row in rows if isinstance(row, dict)]


def _name(person: Any) -> str:
    person = person if isinstance(person, dict) else {}
    return str(person.get("login") or person.get("username") or person.get("name") or "")


def _when(value: Any) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _entry(name: str, key: Any, title: str, who: str, address: Any, at: Any, body: Any) -> Item:
    said = _WORDS[name][0]
    lines = [f"{said}: {title}", f"By: {who}" if who else "", f"Address: {address}" if address else "",
             f"Time: {at}" if at else ""]
    return Item(key=f"{name}:{key}", title=one_line(f"{said}: {title}"), at=_when(at), by=who,
                text=cut("\n".join(filter(None, lines)) + (f"\n\n{body}" if body else ""), _TEXT))


def _github(asked: _Asked, event: dict[str, Any], name: str) -> list[Item]:
    if name == "issue":
        rows = [row for row in asked.get("issues", state="all", sort="created", direction="desc", per_page=_PAGE)
                if "pull_request" not in row]
        return [_entry(name, row.get("number"), f"#{row.get('number')} {row.get('title')}", _name(row.get("user")),
                       row.get("html_url"), row.get("created_at"), row.get("body")) for row in rows]
    if name == "pull_request":
        return [_entry(name, row.get("number"), f"#{row.get('number')} {row.get('title')}", _name(row.get("user")),
                       row.get("html_url"), row.get("created_at"), row.get("body"))
                for row in asked.get("pulls", state="all", sort="created", direction="desc", per_page=_PAGE)]
    if name == "comment":
        rows = asked.get("issues/comments", sort="created", direction="desc", per_page=_PAGE)
        return [_entry(name, row.get("id"), f"{one_line(row.get('body'), 80)}", _name(row.get("user")),
                       row.get("html_url"), row.get("created_at"), row.get("body")) for row in rows]
    if name == "release":
        return [_entry(name, row.get("id"), str(row.get("name") or row.get("tag_name")), _name(row.get("author")),
                       row.get("html_url"), row.get("published_at"), row.get("body"))
                for row in asked.get("releases", per_page=_PAGE) if not row.get("draft")]
    if name == "push":
        return [_entry(name, row.get("sha"), one_line((row.get("commit") or {}).get("message"), 100),
                       _name(row.get("author")) or str(((row.get("commit") or {}).get("author") or {}).get("name") or ""),
                       row.get("html_url"), ((row.get("commit") or {}).get("committer") or {}).get("date"),
                       (row.get("commit") or {}).get("message"))
                for row in asked.get("commits", sha=event.get("branch"), per_page=_PAGE)]
    return [_entry(name, f"{row.get('id')}.{row.get('run_attempt')}", f"{row.get('name')} on {row.get('head_branch')}",
                   _name(row.get("actor")), row.get("html_url"), row.get("updated_at"), row.get("display_title"))
            for row in asked.get("actions/runs", status="failure", branch=event.get("branch"), per_page=_PAGE)]


def _gitlab(asked: _Asked, event: dict[str, Any], name: str) -> list[Item]:
    if name in ("issue", "pull_request"):
        path, mark = ("issues", "#") if name == "issue" else ("merge_requests", "!")
        return [_entry(name, row.get("iid"), f"{mark}{row.get('iid')} {row.get('title')}", _name(row.get("author")),
                       row.get("web_url"), row.get("created_at"), row.get("description"))
                for row in asked.get(path, scope="all", order_by="created_at", sort="desc", per_page=_PAGE)]
    if name == "comment":
        return [_entry(name, row.get("id"), f"{one_line((row.get('note') or {}).get('body'), 80)}",
                       _name(row.get("author")), "", row.get("created_at"),
                       f"On: {row.get('target_title') or ''}\n{(row.get('note') or {}).get('body') or ''}")
                for row in asked.get("events", action="commented", sort="desc", per_page=_PAGE)]
    if name == "release":
        return [_entry(name, row.get("tag_name"), str(row.get("name") or row.get("tag_name")), _name(row.get("author")),
                       (row.get("_links") or {}).get("self"), row.get("released_at"), row.get("description"))
                for row in asked.get("releases", per_page=_PAGE)]
    if name == "push":
        return [_entry(name, row.get("id"), str(row.get("title") or ""), str(row.get("author_name") or ""),
                       row.get("web_url"), row.get("committed_date"), row.get("message"))
                for row in asked.get("repository/commits", ref_name=event.get("branch"), per_page=_PAGE)]
    return [_entry(name, row.get("id"), f"pipeline {row.get('id')} on {row.get('ref')}", "", row.get("web_url"),
                   row.get("updated_at"), "")
            for row in asked.get("pipelines", status="failed", ref=event.get("branch"), per_page=_PAGE)]


def _read(event: dict[str, Any], seen: dict[str, Any] | None = None) -> dict[str, tuple[list[Item], bool]]:
    """The newest entries of each kind, and whether the server's list goes on after them.

    When none of a full page was known, the page after it is read too."""
    asked = _Asked(event)
    read = _github if asked.github else _gitlab
    found = {}
    for name in event["events"]:
        asked.page = 1
        items = read(asked, event, name)
        known, keys = (seen or {}).get(name), {item.key for item in items}
        if asked.rows >= _PAGE and items and isinstance(known, list) and not keys & set(known):
            asked.page = 2
            items += [item for item in read(asked, event, name) if item.key not in keys]
        found[name] = (items, asked.rows >= _PAGE)
    return found


def _new(items: list[Item], known: list[str], full: bool) -> list[Item]:
    """The entries that were not there before, newest first.

    A full page ends where the server's list goes on. When an entry above is deleted or a failed run succeeds,
    an older one moves up onto the page: what is below the last known entry is not new."""
    held = set(known)
    last = max((at for at, item in enumerate(items) if item.key in held), default=len(items)) if full else len(items)
    return [item for item in items[:last] if item.key not in held]


def _sort(event: dict[str, Any], reading: Reading, item: Item) -> None:
    if fits(event.get("contains") or "", item.text):
        reading.items.append(item)
    else:
        reading.passed_over.append((item.title, f"the text does not have {event['contains']}",
                                    f"内容中没有 {event['contains']}"))


def check(event: dict[str, Any], seen: Any, now: float) -> Reading:
    kept = seen if isinstance(seen, dict) else {}
    found = _read(event, kept)
    reading = Reading(seen={})
    first: list[str] = []
    for name, (items, full) in found.items():
        known = kept.get(name)
        if not isinstance(known, list):
            first.append(name)
            reading.seen[name] = [item.key for item in items]
            continue
        new = _new(items, known, full)
        reading.seen[name] = [*(item.key for item in items if item.key not in set(known)), *known][:_KEEP]
        for item in reversed(new):
            # A commit carries the time it was made, which can be long before it was pushed.
            _sort(event, reading, replace(item, at=None) if name == "push" else item)
    if first and not kept:
        reading.note = (f"Watching {event['repository']} from now on.", f"从现在起监控 {event['repository']}。")
    return reading


def newest(event: dict[str, Any], now: float) -> Reading:
    reading = Reading()
    items = [item for found, _full in _read(event).values() for item in found]
    for item in sorted(items, key=lambda item: item.at or 0.0, reverse=True)[:_PAGE]:
        _sort(event, reading, item)
    del reading.items[5:], reading.passed_over[5:]
    if not items:
        reading.note = ("The repository has none of these yet.", "该仓库中还没有这类内容。")
    return reading


__all__ = ["CONSUMER", "check", "newest", "normalized"]
