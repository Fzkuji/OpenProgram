"""Derived session Overview facts: Outputs, Subagents, and Sources.

Wire format::

    in:  {"action": "get_session_artifacts", "session_id": "...", "request_id"?: "..."}
    out: {"type": "session_artifacts", "data": {
          "session_id": "...",
          "request_id": "...",
          "action": "get_session_artifacts",
          "outputs": [{"path", "name", "tool", "updated_at"}],
          "subagents": [{"id", "label", "status", "branch_id", "head_msg_id", "session_id", "updated_at"}],
          "sources": [{"kind": "file"|"url", "target", "label", "tool", "updated_at"}],
          "project_id": "..." | null,
          "project_path": "..." | null}}

Everything is derived from persisted tool calls, attach nodes, and branches
in the session store — no extra persistent storage is added.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Iterable
from urllib.parse import urlparse

from openprogram.state.store.session.reading.parts import (
    arguments_of,
    attach_of,
    calls_of,
    parsed_once,
)

from .load import _session_io

# Tool name sets mirrored from send_file._EDIT_TOOLS and research.ledger.{FILE,PAGE}_TOOLS
# to avoid importing openprogram.programs.tools (heavy feature package) during startup.
_EDIT_TOOLS = frozenset({"write", "write_file", "edit", "edit_file", "apply_patch"})
FILE_TOOLS = frozenset({"read", "read_file", "view_file", "pdf"})
PAGE_TOOLS = frozenset({"web_fetch", "webfetch", "read_url_content", "fetch", "fetch_url"})

_PATH_KEYS = ("file_path", "path", "target_file", "filename")
_URL_KEYS = ("url", "uri")
_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s+(.+?)\s*$", re.MULTILINE)
_SEARCH_SEP_RE = re.compile(r"\s+[—–-]\s+(?=https?://)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
_BARE_URL_RE = re.compile(r"https?://[^\s<>()\"'\]]+")
_TRAILING_PUNCT = ".,;:!?"
_CHUNK = 64
_MAX_OUTPUTS = 200
_MAX_SOURCES = 200
_MAX_SUBAGENTS = 100
_SEARCH_TOOLS = frozenset({"web_search", "websearch", "search_web"})


def _normalize_path(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    return text.replace("\\", "/")


def _basename(path: str) -> str:
    normalized = path.replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1] if "/" in normalized else normalized or path


def _safe_url(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip().rstrip(_TRAILING_PUNCT)
    if not text:
        return ""
    try:
        parsed = urlparse(text)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return text


def _domain(url: str) -> str:
    try:
        host = urlparse(url).netloc
        return host[4:] if host.startswith("www.") else host or url
    except ValueError:
        return url


def _row_timestamp(row: dict[str, Any]) -> float:
    for key in ("updated_at", "completed_at", "created_at", "started_at", "timestamp"):
        val = row.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
    return 0.0


def _extract_file_paths(tool_name: str, raw_input: Any) -> list[str]:
    args = arguments_of(raw_input)
    found: list[str] = []
    for key in _PATH_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            norm = _normalize_path(val)
            if norm and norm not in found:
                found.append(norm)
    if tool_name == "apply_patch":
        patch_text = args.get("patch") or args.get("input") or (raw_input if isinstance(raw_input, str) else "")
        if isinstance(patch_text, str):
            for match in _PATCH_FILE_RE.finditer(patch_text):
                norm = _normalize_path(match.group(1))
                if norm and norm not in found:
                    found.append(norm)
    return found


def _extract_search_urls(raw_output: Any) -> list[tuple[str, str]]:
    """Return ``(url, label)`` pairs extracted from a ``web_search`` output."""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(raw_url: Any, title: Any = None) -> None:
        url = _safe_url(raw_url)
        if not url or url in seen:
            return
        seen.add(url)
        label = title.strip() if isinstance(title, str) and title.strip() else _domain(url)
        pairs.append((url, label))

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if "url" in value or "link" in value or "href" in value:
                add(value.get("url") or value.get("link") or value.get("href"), value.get("title") or value.get("name"))
            for key in ("results", "items", "sources", "pages", "data"):
                nested = value.get(key)
                if isinstance(nested, list):
                    walk(nested)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    if isinstance(raw_output, (dict, list)):
        walk(raw_output)
        return pairs

    text = raw_output if isinstance(raw_output, str) else ""
    stripped = text.strip()
    if not stripped:
        return pairs

    if stripped.startswith(("{", "[")):
        try:
            walk(json.loads(stripped))
            if pairs:
                return pairs
        except (TypeError, ValueError):
            pass

    for line in stripped.splitlines():
        item = line.strip()
        if not item:
            continue
        sep = _SEARCH_SEP_RE.search(item)
        if sep:
            title = item[:sep.start()].strip()
            add(item[sep.end():].strip(), title)
            continue
        if item.startswith(("http://", "https://")):
            add(item)
            continue
        for match in _MD_LINK_RE.finditer(item):
            add(match.group(2), match.group(1))
        for match in _BARE_URL_RE.finditer(item):
            add(match.group(0))
    return pairs


def extract_session_artifacts(
    rows: Iterable[dict[str, Any]],
    *,
    branches: Iterable[dict[str, Any]] = (),
    project_id: str | None = None,
    project_path: str | None = None,
) -> dict[str, Any]:
    """Derive deduplicated Outputs, Subagents, and Sources from session rows.

    Expects ``rows`` in chronological order (oldest first); outputs and sources
    are returned newest first.
    """
    outputs_by_path: dict[str, dict[str, Any]] = {}
    sources_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    subagents_by_id: dict[str, dict[str, Any]] = {}

    row_list = list(rows)
    seq = 0
    with parsed_once():
        for row in row_list:
            if not isinstance(row, dict):
                continue
            ts = _row_timestamp(row)

            # Sub-agent / attach cards stored on the branch
            attach = attach_of(row)
            if attach:
                sub_session = attach.get("session_id")
                sub_head = attach.get("head_id")
                sub_id = str(
                    attach.get("execution_id")
                    or attach.get("job_id")
                    or sub_head
                    or sub_session
                    or row.get("id")
                    or ""
                ).strip()
                if sub_id:
                    status = str(attach.get("result_status") or attach.get("status") or "completed")
                    label = str(
                        attach.get("label")
                        or (attach.get("prompt") or "")[:80]
                        or sub_id
                    ).strip()
                    subagents_by_id[sub_id] = {
                        "id": sub_id,
                        "label": label,
                        "status": status,
                        "branch_id": attach.get("branch_id") or None,
                        "head_msg_id": sub_head or None,
                        "session_id": sub_session or None,
                        "updated_at": ts,
                        "_seq": seq,
                    }
                    seq += 1

            for call in calls_of(row):
                name = (call.name or "").strip().lower()
                if not name:
                    continue
                if name in _EDIT_TOOLS:
                    for path in _extract_file_paths(name, call.seen_input):
                        outputs_by_path[path] = {
                            "path": path,
                            "name": _basename(path),
                            "tool": name,
                            "updated_at": ts,
                            "_seq": seq,
                        }
                        seq += 1
                elif name in FILE_TOOLS:
                    for path in _extract_file_paths(name, call.seen_input):
                        key = ("file", path)
                        sources_by_key[key] = {
                            "kind": "file",
                            "target": path,
                            "label": _basename(path),
                            "tool": name,
                            "updated_at": ts,
                            "_seq": seq,
                        }
                        seq += 1
                elif name in PAGE_TOOLS:
                    args = arguments_of(call.seen_input)
                    for url_key in _URL_KEYS:
                        url = _safe_url(args.get(url_key))
                        if url:
                            key = ("url", url)
                            sources_by_key[key] = {
                                "kind": "url",
                                "target": url,
                                "label": _domain(url),
                                "tool": name,
                                "updated_at": ts,
                                "_seq": seq,
                            }
                            seq += 1
                            break
                elif name in _SEARCH_TOOLS:
                    for url, label in _extract_search_urls(call.seen_output):
                        key = ("url", url)
                        prev = sources_by_key.get(key)
                        if prev is not None and label == _domain(url) and prev["label"] != _domain(url):
                            label = prev["label"]
                        sources_by_key[key] = {
                            "kind": "url",
                            "target": url,
                            "label": label,
                            "tool": name,
                            "updated_at": ts,
                            "_seq": seq,
                        }
                        seq += 1

    for branch in branches:
        if not isinstance(branch, dict):
            continue
        if branch.get("scheduled_task") and not branch.get("active"):
            continue
        is_sub = bool(branch.get("sub_agent"))
        branch_id = branch.get("branch_id") or None
        head_id = branch.get("head_msg_id") or None
        sub_id = str(branch_id or head_id or "").strip()
        if not sub_id or not is_sub:
            continue
        status = "active" if branch.get("active") else str(branch.get("status") or "completed")
        label = str(branch.get("name") or sub_id).strip()
        existing = subagents_by_id.get(sub_id)
        if existing is None:
            subagents_by_id[sub_id] = {
                "id": sub_id,
                "label": label,
                "status": status,
                "branch_id": branch_id,
                "head_msg_id": head_id,
                "session_id": None,
                "updated_at": float(branch.get("updated_at") or 0),
                "_seq": seq,
            }
            seq += 1
        else:
            existing["branch_id"] = existing.get("branch_id") or branch_id
            existing["head_msg_id"] = existing.get("head_msg_id") or head_id
            if branch.get("active"):
                existing["status"] = "active"

    def _ordered(items: Iterable[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        sorted_items = sorted(
            items,
            key=lambda item: (item.get("_seq", 0), item.get("updated_at") or 0),
            reverse=True,
        )[:limit]
        return [{k: v for k, v in item.items() if k != "_seq"} for item in sorted_items]

    return {
        "outputs": _ordered(outputs_by_path.values(), _MAX_OUTPUTS),
        "subagents": _ordered(subagents_by_id.values(), _MAX_SUBAGENTS),
        "sources": _ordered(sources_by_key.values(), _MAX_SOURCES),
        "project_id": project_id,
        "project_path": project_path,
    }


def session_artifacts(db, session_id: str) -> dict[str, Any]:
    """Read persisted branch rows and derive session Overview artifacts."""
    ids = db.get_branch_ids(session_id)
    rows: list[dict[str, Any]] = []
    for start in range(0, len(ids), _CHUNK):
        rows.extend(db.get_messages_by_id(session_id, ids[start:start + _CHUNK]))
    branches: list[dict[str, Any]] = []
    if hasattr(db, "list_branches"):
        try:
            branches = list(db.list_branches(session_id) or ())
        except Exception:
            branches = []
    project_id: str | None = None
    project_path: str | None = None
    try:
        from openprogram.state.store.project import project_store as _projects
        project = _projects.project_for_session(session_id)
        if project is not None:
            project_id = project.id
            project_path = project.path or os.path.expanduser("~")
    except Exception:
        project_id, project_path = None, None
    return extract_session_artifacts(
        rows,
        branches=branches,
        project_id=project_id,
        project_path=project_path,
    )


def _session_artifacts_sync(session_id: str) -> dict[str, Any]:
    from openprogram.runtime.context.session_database import default_db
    return session_artifacts(default_db(), session_id)


async def handle_get_session_artifacts(ws, cmd: dict) -> None:
    """Answer with ``session_artifacts`` for one conversation."""
    from openprogram.interfaces.server.ws_errors import OperationError

    session_id = cmd.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise OperationError("invalid_request", scope="session")
    data = await _session_io(_session_artifacts_sync, session_id)
    await ws.send_text(json.dumps({
        "type": "session_artifacts",
        "data": {
            **data,
            "session_id": session_id,
            "request_id": cmd.get("request_id"),
            "action": "get_session_artifacts",
        },
    }, ensure_ascii=False, default=str))
