"""Backend adapter and bounded formatters for the deferred PR/MR agent tools.

Imported lazily on first tool invocation so loading ``openprogram.programs.tools``
incurs zero extra startup modules. Reuses OpenProgram's existing GitHub and
GitLab backend (:mod:`openprogram.state.worktree.pull_requests`,
:mod:`openprogram.state.worktree.merge_requests`, :mod:`openprogram.state.worktree.git_hosts`,
:mod:`openprogram.state.worktree.folder_git`) and secret scrubbing (:func:`_scrubbed`) with zero
unclassified raw HTTP calls.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import re
from typing import Any, Mapping
from urllib.parse import unquote, urlsplit

from openprogram.host._platform.filesystem import drive_path
from openprogram.runtime.execution.trajectory import redact_secrets
from openprogram.runtime.permissions import refusal
from openprogram.state.worktree import folder_git, git_hosts, pull_requests
from openprogram.state.worktree.folder_git import FolderGitError
from openprogram.state.worktree.git_hosts import GitHost
from openprogram.state.worktree.problem_words import problem_text

_log = logging.getLogger(__name__)

_MAX_LIST_CHARS = 16_000
_MAX_READ_CHARS = 24_000
_MAX_CHECKS_CHARS = 16_000
_MAX_BODY_CHARS = 4_000
_MAX_COMMENT_CHARS = 800
_MAX_COMMENTS_SHOWN = 20
_MAX_THREAD_COMMENT_CHARS = 600
_MAX_THREAD_DIFF_CHARS = 400
_MAX_CHECKS_SHOWN = 100
_MIN_DIFF_CHARS = 1_000
_MAX_DIFF_CHARS = 60_000

_GH_PR_URL_RE = re.compile(r"^(https?://[^/\s]+/[^/\s]+/[^/\s]+)/pull/(\d+)(?:[/?#].*)?$", re.I)
_GL_MR_URL_RE = re.compile(r"^(https?://[^/\s]+/\S+?)/-/merge_requests/(\d+)(?:[/?#].*)?$", re.I)
_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
_SLUG_SEG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")
_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_IPV6_HOST_RE = re.compile(r"^\[[0-9A-Fa-f:.]+\](?::(\d{1,5}))?$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass(frozen=True)
class _Target:
    kind: str  # "local" | "remote_github" | "remote_gitlab"
    root: str
    host: str = ""
    owner: str = ""
    name: str = ""
    place: GitHost | None = None
    inferred_number: int | None = None

    @property
    def is_gitlab(self) -> bool:
        if self.kind == "remote_gitlab":
            return True
        if self.place is not None:
            return self.place.kind == git_hosts.GITLAB
        return False

    @property
    def repo_slug(self) -> str:
        if self.kind == "remote_github":
            return f"{self.owner}/{self.name}"
        if self.place is not None and self.place.project:
            return self.place.project
        return ""


def _default_workdir() -> str:
    """Resolve the active worktree, active session workdir, default workdir, or cwd."""
    from openprogram.state.worktree.context import current_worktree_path

    wt = current_worktree_path()
    if wt and os.path.isdir(wt):
        return wt
    try:
        from openprogram.host import runtime_facts

        sid = runtime_facts.current_session_id()
        if sid:
            wd = runtime_facts.session_workdir(sid)
            if wd and os.path.isdir(wd):
                return str(wd)
    except Exception:
        _log.debug("active session workdir lookup skipped", exc_info=True)
    try:
        from openprogram.state.paths import get_default_workdir

        default_dir = get_default_workdir()
        if default_dir and os.path.isdir(default_dir):
            return str(default_dir)
    except Exception:
        _log.debug("default workdir lookup skipped", exc_info=True)
    return os.getcwd()


def _looks_like_local_path(raw: str) -> bool:
    if raw.startswith(("/", "./", "../", "~")) or _WINDOWS_DRIVE_RE.match(raw):
        return True
    expanded = os.path.expanduser(raw)
    if os.path.isdir(expanded):
        return True
    try:
        from openprogram.state.worktree.path_resolve import resolve_path

        resolved, _warn = resolve_path(expanded)
        if os.path.isdir(resolved):
            return True
    except Exception:
        _log.debug("local repo path resolution skipped", exc_info=True)
    return False


def _check_local_read_access(path: str, tool_name: str) -> None:
    """Enforce active sandbox ``deny_read`` policy on local repository paths."""
    from openprogram.host.sandbox import validate_read_path

    violation = validate_read_path(path)
    if violation:
        raise refusal.sandbox(tool_name, violation)


def _validate_host(host: str) -> str:
    """Validate a Git hostname (plus optional numeric port); reject flags and bogus hosts."""
    text = str(host or "").strip().lower()
    if (
        not text
        or text.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 for ch in text)
        or any(ch in text for ch in "/?#@\\")
    ):
        raise FolderGitError(f"invalid Git host: {host!r}")

    m_ipv6 = _IPV6_HOST_RE.fullmatch(text)
    if m_ipv6:
        port_s = m_ipv6.group(1)
        if port_s is not None and not (1 <= int(port_s) <= 65535):
            raise FolderGitError(f"invalid port in Git host: {host!r}")
        return text

    if text.count(":") > 1:
        raise FolderGitError(f"invalid Git host: {host!r}")
    host_part, sep, port_s = text.partition(":")
    if sep:
        if not port_s.isdigit() or not (1 <= int(port_s) <= 65535):
            raise FolderGitError(f"invalid port in Git host: {host!r}")
    if not host_part or (host_part != "localhost" and "." not in host_part):
        raise FolderGitError(f"invalid Git host: {host!r}")
    labels = host_part.split(".")
    if any(not _HOST_LABEL_RE.fullmatch(label) for label in labels):
        raise FolderGitError(f"invalid Git host: {host!r}")
    return text


def _validate_slug_segments(segments: list[str], *, is_gitlab: bool, raw: str) -> list[str]:
    """Validate GitHub owner/repo or GitLab namespace/project path segments."""
    if is_gitlab:
        if len(segments) < 2:
            raise FolderGitError(f"invalid GitLab project path: {raw!r}")
    elif len(segments) != 2:
        raise FolderGitError(f"invalid GitHub repository slug: {raw!r}")

    for seg in segments:
        if (
            not seg
            or seg in {".", ".."}
            or ".." in seg
            or seg.startswith(("-", "."))
            or seg.endswith(".")
            or not _SLUG_SEG_RE.fullmatch(seg)
        ):
            raise FolderGitError(f"invalid repository path segment {seg!r} in {raw!r}")
        if is_gitlab and seg.lower().endswith((".git", ".atom")):
            raise FolderGitError(f"invalid GitLab path segment {seg!r} in {raw!r}")
    return segments


def _try_local_repo(path: str) -> str | None:
    from openprogram.host.sandbox import validate_read_path

    if validate_read_path(path):
        return None
    try:
        root = folder_git._require_repo(path)
    except FolderGitError:
        return None
    if validate_read_path(root):
        return None
    return root


def _resolve_target(repo: str = "", *, tool_name: str = "pr") -> _Target:
    """Resolve local checkout or explicit remote GitHub/GitLab repository target."""
    raw = str(repo or "").strip()
    fallback_cwd = _default_workdir()

    if not raw:
        _check_local_read_access(fallback_cwd, tool_name)
        root = folder_git._require_repo(fallback_cwd)
        _check_local_read_access(root, tool_name)
        place = git_hosts.of_folder(root)
        return _Target(kind="local", root=root, place=place)

    if _looks_like_local_path(raw):
        from openprogram.state.worktree.path_resolve import resolve_path

        expanded = drive_path(os.path.expanduser(raw))
        resolved, _warn = resolve_path(expanded)
        _check_local_read_access(resolved, tool_name)
        root = folder_git._require_repo(resolved)
        _check_local_read_access(root, tool_name)
        place = git_hosts.of_folder(root)
        return _Target(kind="local", root=root, place=place)

    inferred_num: int | None = None
    repo_spec = raw.removesuffix(".git").rstrip("/")

    # Extract PR/MR number if the caller pasted a full PR or MR URL.
    m_gh = _GH_PR_URL_RE.match(repo_spec)
    m_gl = _GL_MR_URL_RE.match(repo_spec)
    if m_gl:
        repo_spec, inferred_num = m_gl.group(1), int(m_gl.group(2))
    elif m_gh:
        repo_spec, inferred_num = m_gh.group(1), int(m_gh.group(2))

    # URL form: https://github.com/owner/repo or https://gitlab.example.com/group/project
    if "://" in repo_spec:
        try:
            url_parts = urlsplit(repo_spec)
        except ValueError as exc:
            raise FolderGitError(f"invalid repository URL: {raw!r}") from exc
        if url_parts.scheme.lower() not in {"http", "https"}:
            raise FolderGitError(f"unsupported repository URL scheme: {raw!r}")
        if url_parts.username or url_parts.password or url_parts.query or url_parts.fragment:
            raise FolderGitError(f"invalid repository URL (credentials, query, or fragment not allowed): {raw!r}")
        validated_host = _validate_host(url_parts.netloc)

        raw_path_segs = url_parts.path.strip("/").split("/") if url_parts.path.strip("/") else []
        decoded_path_segs = unquote(url_parts.path).strip("/").split("/") if unquote(url_parts.path).strip("/") else []
        if not raw_path_segs or not decoded_path_segs:
            raise FolderGitError(f"repository URL is missing owner/repo path: {raw!r}")
        for seg_list in (raw_path_segs, decoded_path_segs):
            for seg in seg_list:
                if not seg or seg in {".", ".."} or ".." in seg or seg.startswith(("-", ".")):
                    raise FolderGitError(f"invalid repository URL path segment {seg!r}: {raw!r}")

        place = git_hosts.host_of(repo_spec)
        if not place.host or not place.project:
            raise FolderGitError(f"invalid repository URL: {raw!r}")
        _validate_host(place.host)
        if not git_hosts.is_supported(place):
            raise git_hosts.unsupported(place)

        local_root = _try_local_repo(fallback_cwd)
        local_place = git_hosts.of_folder(local_root) if local_root is not None else git_hosts.NOWHERE
        if (
            local_root is not None
            and local_place.kind == place.kind
            and local_place.host.casefold() == place.host.casefold()
            and local_place.project.casefold() == place.project.casefold()
        ):
            return _Target(kind="local", root=local_root, place=local_place, inferred_number=inferred_num)
        if place.kind == git_hosts.GITLAB:
            _validate_slug_segments([p for p in place.project.split("/") if p], is_gitlab=True, raw=raw)
            return _Target(kind="remote_gitlab", root=fallback_cwd, place=place, inferred_number=inferred_num)
        same_local_github_host = (
            place.kind == ""
            and local_root is not None
            and local_place.kind != git_hosts.GITLAB
            and bool(local_place.host)
            and local_place.host.casefold() == validated_host.casefold()
        )
        if place.kind != git_hosts.GITHUB and not same_local_github_host:
            raise FolderGitError(
                f"unsupported or unconfigured Git host {place.host!r}: "
                "use github.com, *.ghe.com, gitlab.com, or configure the server in gitlab.servers"
            )
        parts = _validate_slug_segments([p for p in place.project.split("/") if p], is_gitlab=False, raw=raw)
        return _Target(
            kind="remote_github",
            root=fallback_cwd,
            host=place.host,
            owner=parts[0],
            name=parts[1],
            place=place,
            inferred_number=inferred_num,
        )

    # Host-prefixed form without scheme: github.com/owner/repo or gitlab.com/group/proj
    first_seg = repo_spec.split("/", 1)[0]
    if "." in first_seg and repo_spec.count("/") >= 2 and not first_seg.startswith(("-", ".")) and ".." not in first_seg:
        _validate_host(first_seg)
        return _resolve_target(f"https://{repo_spec}", tool_name=tool_name)

    # Bare slug: owner/repo (GitHub or matching local GitLab) or group/subgroup/project (GitLab)
    if _SLUG_RE.fullmatch(repo_spec):
        segments = repo_spec.split("/")
        _validate_slug_segments(segments, is_gitlab=(len(segments) > 2), raw=raw)
        local_root = _try_local_repo(fallback_cwd)
        local_place = git_hosts.of_folder(local_root) if local_root is not None else git_hosts.NOWHERE
        if (
            local_root is not None
            and local_place.project
            and local_place.project.casefold() == repo_spec.casefold()
        ):
            return _Target(kind="local", root=local_root, place=local_place, inferred_number=inferred_num)

        if len(segments) == 2:
            if local_place.kind == git_hosts.GITLAB and local_place.server is not None:
                place = git_hosts.host_of(f"{local_place.server.address}/{repo_spec}")
                return _Target(kind="remote_gitlab", root=fallback_cwd, place=place, inferred_number=inferred_num)
            place = git_hosts.host_of(f"https://github.com/{repo_spec}")
            return _Target(
                kind="remote_github",
                root=fallback_cwd,
                host="github.com",
                owner=segments[0],
                name=segments[1],
                place=place,
                inferred_number=inferred_num,
            )

        # Nested namespace (3+ segments): GitLab group/subgroup/project
        base_addr = (
            local_place.server.address
            if local_place.kind == git_hosts.GITLAB and local_place.server is not None
            else git_hosts.GITLAB_COM
        )
        place = git_hosts.host_of(f"{base_addr}/{repo_spec}")
        return _Target(kind="remote_gitlab", root=fallback_cwd, place=place, inferred_number=inferred_num)

    raise FolderGitError(
        f"could not resolve repo {raw!r}: pass a local repository directory, "
        "'owner/repo', 'group/subgroup/project', or a GitHub/GitLab URL"
    )


def _resolve_number(target: _Target, number: int | None, *, allow_auto: bool) -> int:
    if number is not None:
        return pull_requests._number(number)
    if target.inferred_number is not None:
        return pull_requests._number(target.inferred_number)
    if not allow_auto:
        raise FolderGitError("a pull/merge request number is required")
    if target.kind != "local":
        raise FolderGitError(
            "pass `number` explicitly when targeting a remote repository (or pass a PR/MR URL in `repo`)"
        )
    status = folder_git.folder_status(target.root, summary=True)
    branch = status.get("branch")
    if not isinstance(branch, str) or not branch:
        raise FolderGitError("cannot auto-detect PR/MR on detached HEAD; pass `number` explicitly")
    found = folder_git.open_pull_request(target.root, branch)
    if not found or not found.get("number"):
        raise FolderGitError(
            f"no open pull/merge request found for branch {branch!r}; pass `number` or run `pr_list`"
        )
    return pull_requests._number(int(found["number"]))


def _gh_repo_arg(target: _Target) -> str:
    _validate_slug_segments([target.owner, target.name], is_gitlab=False, raw=f"{target.owner}/{target.name}")
    if target.host and target.host.casefold() != "github.com":
        host = _validate_host(target.host)
        return f"{host}/{target.owner}/{target.name}"
    return f"{target.owner}/{target.name}"


# ---------------------------------------------------------------------------
# Backend dispatch (local GitHub/GitLab, remote GitHub, remote GitLab)
# ---------------------------------------------------------------------------

def _backend_list(target: _Target, *, which: str, query: str, cursor: str | None) -> dict[str, Any]:
    if target.kind == "local":
        return pull_requests.list_open(target.root, which=which, words=query, after=cursor)
    if target.kind == "remote_gitlab":
        from openprogram.state.worktree import merge_requests

        assert target.place is not None
        return merge_requests.list_open(target.place, target.root, which=which, words=query, after=cursor)

    if which not in pull_requests._WHICH:
        raise FolderGitError("choose which pull requests: all, mine, review or closed")
    title = " ".join(re.sub(r"[\"\\]", " ", query).split())[:200] if isinstance(query, str) else ""
    page = {"first": pull_requests._PAGE, "after": cursor or None}
    if which == "all" and not title:
        answer = pull_requests._graphql(
            target.root,
            target.host,
            pull_requests._LIST_QUERY,
            {"owner": target.owner, "name": target.name, **page},
        )
        found = (answer.get("repository") or {}).get("found") or {}
    else:
        terms = [
            f"repo:{target.owner}/{target.name}",
            "is:pr",
            pull_requests._WHICH[which],
            f'in:title "{title}"' if title else "",
            "sort:updated-desc",
        ]
        found = (
            pull_requests._graphql(
                target.root,
                target.host,
                pull_requests._SEARCH_QUERY,
                {"q": " ".join(filter(None, terms)), **page},
            ).get("found")
            or {}
        )
    info = found.get("pageInfo") or {}
    rows = [row for row in found.get("nodes") or () if isinstance(row, dict) and row.get("number")]
    checks = pull_requests._checks(
        target.root,
        (target.host, target.owner, target.name),
        {row["number"]: row for row in rows},
    )
    return {
        "repository": f"{target.owner}/{target.name}",
        "total": int(found.get("total") or 0),
        "after": info.get("endCursor") if info.get("hasNextPage") else None,
        "pulls": [
            {
                "number": row.get("number"),
                "title": row.get("title") or "",
                "url": row.get("url"),
                "author": pull_requests._login(row.get("author")),
                "branch": row.get("headRefName"),
                "base": row.get("baseRefName"),
                "in_origin": not row.get("isCrossRepository"),
                "state": str(row.get("state") or "OPEN").upper(),
                "is_draft": bool(row.get("isDraft")),
                "review_decision": row.get("reviewDecision") or None,
                "updated_at": row.get("updatedAt"),
                "checks": folder_git._checks_summary(checks[row["number"]]),
            }
            for row in rows
        ],
    }


def _backend_read(target: _Target, number: int, *, threads: int) -> dict[str, Any]:
    if target.kind == "local":
        return pull_requests.read(target.root, number, threads=threads)
    if target.kind == "remote_gitlab":
        from openprogram.state.worktree import merge_requests

        assert target.place is not None
        return merge_requests.read(target.place, target.root, number, threads=threads)

    repo_arg = _gh_repo_arg(target)
    data = pull_requests._gh_json(
        target.root,
        "pr",
        "view",
        str(number),
        "--repo",
        repo_arg,
        "--json",
        "number,url,title,body,state,isDraft,author,headRefName,headRefOid,baseRefName,isCrossRepository,"
        "mergeable,mergeStateStatus,reviewDecision,additions,deletions,changedFiles,autoMergeRequest,"
        "comments,reviews,statusCheckRollup",
    )
    place = pull_requests.repository_of(data.get("url"))
    repository, found, total = pull_requests._threads(target.root, place, number, threads)
    pull = repository.get("pullRequest") or {}
    required = {
        str(row.get("name") or row.get("context"))
        for row in pull_requests._checks(target.root, place, {number: pull})[number]
        if row.get("isRequired")
    }
    checks = [
        {**row, "required": row["name"] in required}
        for row in folder_git.check_rows(data.get("statusCheckRollup"))
    ]
    return {
        "number": number,
        "url": data.get("url"),
        "title": data.get("title") or "",
        "body": pull_requests._text(data.get("body")),
        "state": str(data.get("state") or "").upper(),
        "is_draft": bool(data.get("isDraft")),
        "author": pull_requests._login(data.get("author")),
        "branch": data.get("headRefName"),
        "base": data.get("baseRefName"),
        "head": data.get("headRefOid") or "",
        "fork": bool(data.get("isCrossRepository")),
        "mergeable": data.get("mergeable"),
        "merge_state": data.get("mergeStateStatus"),
        "review_decision": data.get("reviewDecision") or None,
        "additions": data.get("additions"),
        "deletions": data.get("deletions"),
        "files": data.get("changedFiles"),
        "checks": checks,
        "comments": pull_requests._conversation(data),
        "threads": found,
        "threads_left_out": max(0, total - len(found)),
    }


def _backend_changes(target: _Target, number: int, *, page: int) -> dict[str, Any]:
    if target.kind == "local":
        return pull_requests.changes(target.root, number, page=page)
    if target.kind == "remote_gitlab":
        from openprogram.state.worktree import merge_requests

        assert target.place is not None
        return merge_requests.changes(target.place, target.root, number, page=page)

    at = max(1, int(page))
    repo_arg = _gh_repo_arg(target)
    data = pull_requests._gh_json(
        target.root, "pr", "view", str(number), "--repo", repo_arg, "--json", "url,headRefOid,changedFiles"
    )
    host, owner, name = pull_requests.repository_of(data.get("url"))
    rows = pull_requests._gh_json(
        target.root,
        "api",
        "--hostname",
        host,
        f"repos/{owner}/{name}/pulls/{number}/files?per_page={pull_requests._FILES_PAGE}&page={at}",
    )
    found = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    total = int(data.get("changedFiles") or 0)
    return {
        "head": data.get("headRefOid") or "",
        "total": total,
        "next": at + 1 if len(found) == pull_requests._FILES_PAGE and at * pull_requests._FILES_PAGE < total else None,
        "files": [
            {
                "path": str(row.get("filename") or ""),
                "old_path": row.get("previous_filename") or None,
                "op": pull_requests._FILE_STATUS.get(str(row.get("status")), "modify"),
                "added": int(row.get("additions") or 0),
                "removed": int(row.get("deletions") or 0),
                "diff": patch if isinstance(patch := row.get("patch"), str) and len(patch) <= pull_requests._MAX_PATCH else None,
            }
            for row in found
        ],
    }


def _backend_checks(target: _Target, number: int) -> dict[str, Any]:
    if target.kind == "local":
        return pull_requests.read_checks(target.root, number)
    if target.kind == "remote_gitlab":
        from openprogram.state.worktree import merge_requests

        assert target.place is not None
        return merge_requests.read_checks(target.place, target.root, number)

    repo_arg = _gh_repo_arg(target)
    data = pull_requests._gh_json(
        target.root,
        "pr",
        "view",
        str(number),
        "--repo",
        repo_arg,
        "--json",
        "number,url,title,state,headRefName,headRefOid,baseRefName,isCrossRepository,statusCheckRollup",
    )
    return {
        "number": data.get("number"),
        "url": data.get("url"),
        "title": data.get("title") or "",
        "state": str(data.get("state") or "").upper(),
        "branch": data.get("headRefName"),
        "head": data.get("headRefOid") or "",
        "base": data.get("baseRefName"),
        "fork": bool(data.get("isCrossRepository")),
        "root": target.root,
        "checks": folder_git.check_rows(data.get("statusCheckRollup")),
    }


def _backend_review(
    target: _Target,
    number: int,
    *,
    verdict: str,
    head: str,
    body: str,
    lines: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    if target.kind == "local":
        return pull_requests.review(target.root, number, verdict=verdict, head=head, body=body, lines=lines)
    if target.kind == "remote_gitlab":
        from openprogram.state.worktree import merge_requests

        assert target.place is not None
        if verdict == "unapprove":
            return merge_requests.unapprove(target.place, target.root, number)
        if verdict not in pull_requests._VERDICTS:
            raise FolderGitError("choose a verdict: approve, request_changes, comment or unapprove")
        text = body.strip() if isinstance(body, str) else ""
        threads = pull_requests._line_comments(lines)
        if not text and (verdict == "request_changes" or (verdict == "comment" and not threads)):
            raise FolderGitError("the review needs a text")
        commit = pull_requests._head(head)
        return merge_requests.review(
            target.place, target.root, number, verdict=verdict, head=commit, body=text, threads=threads
        )

    if verdict not in pull_requests._VERDICTS:
        raise FolderGitError("choose a verdict: approve, request_changes or comment")
    text = body.strip() if isinstance(body, str) else ""
    threads = pull_requests._line_comments(lines)
    if not text and (verdict == "request_changes" or (verdict == "comment" and not threads)):
        raise FolderGitError("the review needs a text")
    commit = pull_requests._head(head)
    repo_arg = _gh_repo_arg(target)
    ident = pull_requests._gh_json(
        target.root, "pr", "view", str(number), "--repo", repo_arg, "--json", "id,url"
    )
    host = pull_requests.repository_of(ident.get("url"))[0]
    pull_id = str(ident.get("id") or "")
    data = pull_requests._graphql(
        target.root,
        host,
        pull_requests._REVIEW,
        {
            "pull": pull_id,
            "commit": commit,
            "event": pull_requests._VERDICTS[verdict],
            "body": text or None,
            "threads": threads,
        },
        timeout=pull_requests._WRITE_TIMEOUT,
    )
    written = (data.get("addPullRequestReview") or {}).get("pullRequestReview") or {}
    return {"review": str(written.get("state") or "")}


def _backend_reply_and_resolve(
    target: _Target,
    number: int,
    *,
    thread_id: str,
    body: str,
    resolve: bool | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    reply_res: dict[str, Any] | None = None
    resolve_res: dict[str, Any] | None = None
    if target.kind == "local":
        if body:
            reply_res = pull_requests.reply(target.root, number, thread_id, body)
        if resolve is not None:
            resolve_res = pull_requests.resolve(target.root, number, thread_id, resolved=bool(resolve))
        return reply_res, resolve_res

    if target.kind == "remote_gitlab":
        from openprogram.state.worktree import merge_requests

        assert target.place is not None
        if body:
            reply_res = merge_requests.reply(target.place, target.root, number, thread_id, body)
        if resolve is not None:
            resolve_res = merge_requests.resolve(
                target.place, target.root, number, thread_id, resolved=bool(resolve)
            )
        return reply_res, resolve_res

    # Remote GitHub: verify thread belongs to this PR before mutating.
    _repo, found_threads, _total = pull_requests._threads(
        target.root, (target.host, target.owner, target.name), number, pull_requests._MAX_THREADS
    )
    if all(row.get("id") != thread_id for row in found_threads):
        raise FolderGitError("this pull request has no such review thread")
    if body:
        data = pull_requests._graphql(
            target.root,
            target.host,
            pull_requests._REPLY,
            {"thread": thread_id, "body": body},
            timeout=pull_requests._WRITE_TIMEOUT,
        )
        written = (data.get("addPullRequestReviewThreadReply") or {}).get("comment") or {}
        reply_res = {"url": written.get("url")}
    if resolve is not None:
        mut = "resolveReviewThread" if resolve else "unresolveReviewThread"
        data = pull_requests._graphql(
            target.root,
            target.host,
            pull_requests._RESOLVE % mut,
            {"thread": thread_id},
            timeout=pull_requests._WRITE_TIMEOUT,
        )
        resolve_res = {"resolved": bool(((data.get(mut) or {}).get("thread") or {}).get("isResolved"))}
    return reply_res, resolve_res


# ---------------------------------------------------------------------------
# Formatting helpers (bounded + scrubbed)
# ---------------------------------------------------------------------------

def _forge_meta(payload: Mapping[str, Any], target: _Target) -> tuple[str, str, str]:
    host = payload.get("host") if isinstance(payload.get("host"), Mapping) else None
    is_gl = (host or {}).get("kind") == git_hosts.GITLAB or target.is_gitlab
    if is_gl:
        return "GitLab", "MR", "!"
    return "GitHub", "PR", "#"


def _scrubbed(text: str, *, max_chars: int) -> str:
    """Scrub tokens/credentials from CI logs and forge comments via regex + DLP."""
    cleaned = str(redact_secrets(text))
    try:
        from openprogram.state.safeguards import dlp as _dlp_mod

        if getattr(_dlp_mod, "_DEFAULT_DLP_ENGINE", None) is not None:
            dec = _dlp_mod.get_dlp_engine().inspect_text(
                cleaned, direction="tool_output", tool_name="forge", workspace_id="default")
            if dec.sanitized_text:
                cleaned = dec.sanitized_text
    except Exception:
        _log.debug("optional DLP forge scrub skipped", exc_info=True)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "\n...[truncated]"
    return cleaned


def _clean_text(text: Any, *, max_chars: int) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    return _scrubbed(raw, max_chars=max_chars)


def _format_error(exc: Exception) -> str:
    if isinstance(exc, FolderGitError):
        msg = problem_text(exc).strip() or str(exc)
        code = f" [{exc.code}]" if exc.code else ""
        return f"Error{code}: {msg}"
    return f"Error: {type(exc).__name__}: {exc}"


def _format_checks_brief(summary: Mapping[str, Any] | None) -> str:
    if not summary:
        return "no checks"
    parts: list[str] = []
    if summary.get("failed_count"):
        parts.append(f"{summary['failed_count']} failed")
    if summary.get("pending"):
        parts.append(f"{summary['pending']} pending")
    if summary.get("passed"):
        parts.append(f"{summary['passed']} passed")
    return ", ".join(parts) if parts else "no checks"


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

def pr_list_impl(
    *,
    which: str = "all",
    query: str = "",
    repo: str = "",
    limit: int = 20,
    cursor: str = "",
) -> str:
    try:
        target = _resolve_target(repo, tool_name="pr_list")
        data = _backend_list(
            target,
            which=str(which or "all").strip().lower(),
            query=str(query or ""),
            cursor=str(cursor or "").strip() or None,
        )
    except refusal.Refused:
        raise
    except Exception as exc:
        return _format_error(exc)

    forge, noun, mark = _forge_meta(data, target)
    repo_name = str(data.get("repository") or target.repo_slug or target.root)
    pulls = list(data.get("pulls") or ())
    cap = max(1, min(50, int(limit or 20)))
    shown = pulls[:cap]
    if not shown:
        q_note = f" matching {query!r}" if str(query or "").strip() else ""
        return f"No {which} {noun}s found in {repo_name} ({forge}){q_note}."

    total = data.get("total")
    total_str = f" of {total}" if isinstance(total, int) and total >= len(shown) else ""
    lines = [f"{forge} {noun}s in {repo_name} ({which}; showing {len(shown)}{total_str}):"]
    for row in shown:
        num = row.get("number")
        state = str(row.get("state") or "OPEN").upper()
        draft = " [DRAFT]" if row.get("is_draft") else ""
        title = _clean_text(row.get("title"), max_chars=180)
        author = str(row.get("author") or "?")
        branch = str(row.get("branch") or "?")
        base = str(row.get("base") or "?")
        checks = _format_checks_brief(row.get("checks"))
        review = row.get("review_decision")
        review_str = f" | review: {review}" if review else ""
        url = str(row.get("url") or "")
        lines.append(
            f"- {mark}{num} [{state}]{draft} {title}\n"
            f"  @{author} | {branch} -> {base} | checks: {checks}{review_str}"
            + (f" | {url}" if url else "")
        )

    after = data.get("after")
    if after or len(pulls) > len(shown):
        hint = f"next cursor: {after}" if after else f"{len(pulls) - len(shown)} more in page (raise limit)"
        lines.append(f"More results available ({hint}).")

    out = "\n".join(lines)
    if len(out) > _MAX_LIST_CHARS:
        out = out[:_MAX_LIST_CHARS] + "\n... [output truncated]"
    return out


def pr_read_impl(
    *,
    number: int | None = None,
    repo: str = "",
    include_comments: bool = True,
    include_threads: bool = True,
    max_threads: int = 30,
) -> str:
    try:
        target = _resolve_target(repo, tool_name="pr_read")
        num = _resolve_number(target, number, allow_auto=True)
        thread_cap = max(1, min(100, int(max_threads or 30)))
        data = _backend_read(target, num, threads=thread_cap if include_threads else 1)
    except refusal.Refused:
        raise
    except Exception as exc:
        return _format_error(exc)

    forge, noun, mark = _forge_meta(data, target)
    state = str(data.get("state") or "OPEN").upper()
    draft = " [DRAFT]" if data.get("is_draft") else ""
    title = _clean_text(data.get("title"), max_chars=240)
    lines: list[str] = [
        f"{forge} {noun} {mark}{data.get('number', num)} [{state}]{draft}: {title}",
        f"URL: {data.get('url') or '(none)'}",
        f"Author: @{data.get('author') or '?'} | Branch: {data.get('branch') or '?'} -> {data.get('base') or '?'}",
        f"Head: {data.get('head') or '(unknown)'}",
    ]

    meta_bits: list[str] = []
    if data.get("mergeable"):
        ms = f"/{data['merge_state']}" if data.get("merge_state") else ""
        meta_bits.append(f"mergeable: {data['mergeable']}{ms}")
    if data.get("blocker"):
        meta_bits.append(f"blocker: {data['blocker']}")
    if data.get("review_decision"):
        meta_bits.append(f"review: {data['review_decision']}")
    if data.get("files") is not None:
        adds = data.get("additions")
        dels = data.get("deletions")
        stat_str = f"{data['files']} files"
        if adds is not None and dels is not None:
            stat_str += f" (+{adds}/-{dels})"
        meta_bits.append(stat_str)
    if meta_bits:
        lines.append("Status: " + " | ".join(meta_bits))

    checks = list(data.get("checks") or ())
    if checks:
        failed = [c for c in checks if c.get("outcome") == "failed"]
        pending = [c for c in checks if c.get("outcome") == "pending"]
        passed = [c for c in checks if c.get("outcome") == "passed"]
        lines.append(
            f"Checks: {len(passed)} passed, {len(pending)} pending, {len(failed)} failed (total {len(checks)})"
        )
        for chk in (failed + pending)[:15]:
            req_tag = " [required]" if chk.get("required") else ""
            chk_name = _clean_text(chk.get("name"), max_chars=200) or "check"
            concl_clean = _clean_text(chk.get("conclusion"), max_chars=80)
            concl = f" ({concl_clean})" if concl_clean else ""
            lines.append(f"  - [{chk.get('outcome')}] {chk_name}{concl}{req_tag}")

    body = _clean_text(data.get("body"), max_chars=_MAX_BODY_CHARS)
    if body:
        lines.extend(["", "## Description", body])

    if include_comments:
        comments = list(data.get("comments") or ())
        if comments:
            shown_c = comments[-_MAX_COMMENTS_SHOWN:]
            omitted_c = len(comments) - len(shown_c)
            hdr = f"## Conversation ({len(comments)} item{'s' if len(comments) != 1 else ''}"
            hdr += f", showing latest {len(shown_c)})" if omitted_c else ")"
            lines.extend(["", hdr])
            for item in shown_c:
                who = str(item.get("author") or "?")
                at = str(item.get("at") or "")
                rev = f" [{item['review']}]" if item.get("review") else ""
                cbody = _clean_text(item.get("body"), max_chars=_MAX_COMMENT_CHARS)
                lines.append(f"- @{who}{rev}" + (f" ({at})" if at else "") + (f": {cbody}" if cbody else ""))

    if include_threads:
        threads = list(data.get("threads") or ())
        left_out = int(data.get("threads_left_out") or 0)
        if threads:
            shown_t = threads[:thread_cap]
            total_t = len(threads) + left_out
            lines.extend(["", f"## Review Threads ({len(shown_t)} of {total_t})"])
            for thread in shown_t:
                tid = str(thread.get("id") or "?")
                loc = str(thread.get("path") or "(general)")
                if thread.get("line"):
                    loc += f":{thread['line']}"
                flags: list[str] = []
                flags.append("resolved" if thread.get("resolved") else "unresolved")
                if thread.get("outdated"):
                    flags.append("outdated")
                lines.append(f"- thread_id={tid} | {loc} [{', '.join(flags)}]")
                hunk = _clean_text(thread.get("diff"), max_chars=_MAX_THREAD_DIFF_CHARS)
                if hunk:
                    for hline in hunk.splitlines()[:6]:
                        lines.append(f"    | {hline}")
                for note in list(thread.get("comments") or ())[:10]:
                    who = str(note.get("author") or "?")
                    nbody = _clean_text(note.get("body"), max_chars=_MAX_THREAD_COMMENT_CHARS)
                    lines.append(f"    @{who}: {nbody}")
                if thread.get("comments_left_out"):
                    lines.append(f"    ... ({thread['comments_left_out']} more comments in thread)")

    out = "\n".join(lines)
    if len(out) > _MAX_READ_CHARS:
        out = out[:_MAX_READ_CHARS] + "\n... [output truncated; narrow with include_comments=false or max_threads]"
    return out


def pr_diff_impl(
    *,
    number: int | None = None,
    repo: str = "",
    path: str = "",
    page: int = 1,
    max_chars: int = 24_000,
) -> str:
    try:
        target = _resolve_target(repo, tool_name="pr_diff")
        num = _resolve_number(target, number, allow_auto=True)
        page_num = max(1, int(page or 1))
        data = _backend_changes(target, num, page=page_num)
    except refusal.Refused:
        raise
    except Exception as exc:
        return _format_error(exc)

    budget = max(_MIN_DIFF_CHARS, min(_MAX_DIFF_CHARS, int(max_chars or 24_000)))
    forge, noun, mark = _forge_meta(data, target)
    files = list(data.get("files") or ())
    total = int(data.get("total") or len(files))
    next_page = data.get("next")
    path_filter = str(path or "").strip().casefold()

    if path_filter:
        matched = [
            f
            for f in files
            if path_filter in str(f.get("path") or "").casefold()
            or path_filter in str(f.get("old_path") or "").casefold()
        ]
    else:
        matched = files

    header_lines = [
        f"{forge} {noun} {mark}{num} diff (head={data.get('head') or '?'}, "
        f"page {page_num}, {len(matched)}/{total} file(s)"
        + (f", filter={path!r}" if path_filter else "")
        + (f", next_page={next_page}" if next_page else "")
        + "):"
    ]
    if not matched:
        if path_filter:
            return header_lines[0] + f"\nNo changed files on page {page_num} matched {path!r}."
        return header_lines[0] + "\nNo changed files found."

    manifest: list[str] = ["Files:"]
    for f in matched:
        op = str(f.get("op") or "modify")
        fpath = str(f.get("path") or "?")
        old = f.get("old_path")
        label = f"{old} -> {fpath}" if old and old != fpath else fpath
        manifest.append(f"  - [{op}] {label} (+{f.get('added', 0)}/-{f.get('removed', 0)})")

    preamble = "\n".join([*header_lines, *manifest])
    if len(preamble) >= budget:
        return preamble[:budget] + "\n... [file list truncated; narrow with `path` or `page`]"

    out_parts = [preamble]
    used = len(preamble)
    omitted_files: list[str] = []

    for f in matched:
        fpath = str(f.get("path") or "?")
        op = str(f.get("op") or "modify")
        raw_diff = f.get("diff")
        if raw_diff is None:
            block = f"\n--- {fpath} [{op}] ---\n(no textual diff available: binary, rename-only, or too large)"
        else:
            scrubbed = _scrubbed(str(raw_diff), max_chars=budget)
            block = f"\n--- {fpath} [{op}] (+{f.get('added', 0)}/-{f.get('removed', 0)}) ---\n{scrubbed}"

        if used + len(block) > budget:
            remaining = budget - used
            if remaining > 240 and not omitted_files:
                out_parts.append(block[:remaining] + "\n... [diff truncated at max_chars]")
                used = budget
            omitted_files.append(fpath)
            continue
        out_parts.append(block)
        used += len(block)

    if omitted_files:
        preview_names = ", ".join(omitted_files[:10])
        more = f" (+{len(omitted_files) - 10} more)" if len(omitted_files) > 10 else ""
        out_parts.append(
            f"\n... truncated at {budget} chars; omitted/partial files: {preview_names}{more}. "
            "Call `pr_diff` with `path=\"<file>\"` to inspect specific files."
        )
    if next_page:
        out_parts.append(f"\nMore files exist on page {next_page}: call `pr_diff(number={num}, page={next_page})`.")
    return "\n".join(out_parts)


def pr_checks_impl(
    *,
    number: int | None = None,
    repo: str = "",
    failed_only: bool = False,
) -> str:
    try:
        target = _resolve_target(repo, tool_name="pr_checks")
        num = _resolve_number(target, number, allow_auto=True)
        data = _backend_checks(target, num)
    except refusal.Refused:
        raise
    except Exception as exc:
        return _format_error(exc)

    forge, noun, mark = _forge_meta(data, target)
    checks = list(data.get("checks") or ())
    failed = [c for c in checks if c.get("outcome") == "failed"]
    pending = [c for c in checks if c.get("outcome") == "pending"]
    passed = [c for c in checks if c.get("outcome") == "passed"]

    lines = [
        f"{forge} {noun} {mark}{data.get('number', num)} [{data.get('state') or 'OPEN'}]: "
        f"{_clean_text(data.get('title'), max_chars=180)}",
        f"Branch: {data.get('branch') or '?'} -> {data.get('base') or '?'} | Head: {data.get('head') or '?'}",
        f"Summary: {len(passed)} passed, {len(pending)} pending, {len(failed)} failed (total {len(checks)})",
    ]
    if not checks:
        lines.append("No CI checks or pipeline jobs reported.")
        return "\n".join(lines)

    ordered = (failed + pending) if failed_only else (failed + pending + passed)
    if failed_only and not ordered:
        lines.append("No failing or pending checks.")
        return "\n".join(lines)

    shown = ordered[:_MAX_CHECKS_SHOWN]
    for chk in shown:
        outcome = str(chk.get("outcome") or "pending").upper()
        name = _clean_text(chk.get("name"), max_chars=200) or "check"
        concl_clean = _clean_text(chk.get("conclusion"), max_chars=80)
        concl = f" ({concl_clean})" if concl_clean else ""
        req_tag = " [required]" if chk.get("required") else ""
        url_clean = _clean_text(chk.get("url"), max_chars=500)
        url = f" — {url_clean}" if url_clean else ""
        lines.append(f"- [{outcome}] {name}{concl}{req_tag}{url}")
    if len(ordered) > len(shown):
        lines.append(f"... {len(ordered) - len(shown)} more checks not shown")
    out = "\n".join(lines)
    if len(out) > _MAX_CHECKS_CHARS:
        out = out[:_MAX_CHECKS_CHARS] + "\n... [output truncated]"
    return out


def pr_review_impl(
    *,
    number: int,
    verdict: str = "comment",
    body: str = "",
    head: str = "",
    comments: list[dict[str, Any]] | None = None,
    repo: str = "",
) -> str:
    try:
        target = _resolve_target(repo, tool_name="pr_review")
        num = _resolve_number(target, number, allow_auto=False)
        clean_verdict = str(verdict or "comment").strip().lower()
        commit_head = str(head or "").strip()
        if not commit_head and clean_verdict != "unapprove":
            checks_info = _backend_checks(target, num)
            commit_head = str(checks_info.get("head") or "").strip()
            if not commit_head:
                raise FolderGitError("could not determine head commit SHA; pass `head` explicitly")
        result = _backend_review(
            target,
            num,
            verdict=clean_verdict,
            head=commit_head,
            body=str(body or ""),
            lines=comments,
        )
    except refusal.Refused:
        raise
    except Exception as exc:
        return _format_error(exc)

    forge, noun, mark = _forge_meta(result, target)
    review_state = str(result.get("review") or clean_verdict.upper())
    sent = result.get("sent")
    parts = [f"Submitted {forge} {noun} review on {mark}{num}: verdict={clean_verdict}, state={review_state}"]
    if commit_head:
        parts.append(f"head={commit_head[:12]}")
    if comments:
        count = sent if isinstance(sent, int) else len(comments)
        parts.append(f"inline_comments={count}")
    if isinstance(result.get("problem"), Mapping):
        prob = result["problem"]
        parts.append(f"partial_warning={prob.get('error') or prob}")
    return " | ".join(parts)


def pr_reply_thread_impl(
    *,
    number: int,
    thread_id: str,
    body: str = "",
    resolve: bool | None = None,
    repo: str = "",
) -> str:
    clean_thread = str(thread_id or "").strip()
    clean_body = str(body or "").strip()
    if not clean_thread:
        return "Error: `thread_id` is required."
    if not clean_body and resolve is None:
        return "Error: provide `body` to post a reply, or `resolve=true`/`false` to update thread resolution."

    try:
        target = _resolve_target(repo, tool_name="pr_reply_thread")
        num = _resolve_number(target, number, allow_auto=False)
        reply_res, resolve_res = _backend_reply_and_resolve(
            target,
            num,
            thread_id=clean_thread,
            body=clean_body,
            resolve=resolve,
        )
    except refusal.Refused:
        raise
    except Exception as exc:
        return _format_error(exc)

    forge, noun, mark = _forge_meta({}, target)
    parts: list[str] = []
    if reply_res is not None:
        url = reply_res.get("url")
        parts.append(f"Replied to thread {clean_thread} on {forge} {noun} {mark}{num}" + (f" ({url})" if url else ""))
    if resolve_res is not None:
        state_word = "resolved" if resolve_res.get("resolved") else "reopened"
        parts.append(f"Thread {clean_thread} {state_word}")
    return "; ".join(parts) if parts else f"Updated thread {clean_thread} on {mark}{num}"


__all__ = [
    "pr_checks_impl",
    "pr_diff_impl",
    "pr_list_impl",
    "pr_read_impl",
    "pr_reply_thread_impl",
    "pr_review_impl",
]
