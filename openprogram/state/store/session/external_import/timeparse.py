"""Small helpers both parsers share."""
from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Optional

TITLE_MAX = 80

_FILES_PREAMBLE_RE = re.compile(
    r"\A\s*#\s*Files\s+(?:mentioned|pasted)\s+by\s+the\s+user:\s*[\s\S]*?(?:^|\s)##\s*My\s+request:\s*",
    re.MULTILINE,
)
_FILES_PREAMBLE_HEADER_RE = re.compile(
    r"\A\s*#\s*Files\s+(?:mentioned|pasted)\s+by\s+the\s+user:",
)
# Leading Antigravity/IDE file-reference list lines, e.g.:
# ``- [项目根目录](/C:/Users/foo/proj) C:\Users\foo\proj``
# ``- [main.tex](/Users/foo/main.tex)``
_LEADING_MD_FILE_REF_RE = re.compile(
    r"^\s*(?:[-*]\s+)?\[[^\]\n]+\]\((?:file://|/|[A-Za-z]:[/\\]|~[/\\]|\.\.?[/\\])[^)\n]+\)"
    r"(?:\s+(?:(?:[A-Za-z]:[/\\]|/|~[/\\]|\.\.?[/\\]|[^\s]*[/\\])[^\n]*|[^\s]+\.[A-Za-z0-9]{1,8}))?\s*$"
)
# Leading Antigravity ``@[/path/to/file]`` or ``@[C:\path\to\file]`` mention tokens.
_LEADING_AT_PATH_RE = re.compile(
    r"^(?:@\[(?:file://|/|[A-Za-z]:[/\\]|~[/\\]|\.\.?[/\\])[^\]\n]+\][\s,;:]*)+"
)


def strip_title_file_scaffolding(text: str) -> str:
    """Strip leading file-reference scaffolding so fallback titles show the user's request.

    Leaves ordinary prose intact, and returns ``""`` only when nothing remains (callers then
    fall back to the original text).
    """
    raw = (text or "").strip()
    if not raw or raw[0] not in "#-*[@":
        return raw
    stripped = _FILES_PREAMBLE_RE.sub("", raw, count=1).strip()
    if stripped == raw and _FILES_PREAMBLE_HEADER_RE.match(raw):
        return ""
    while stripped:
        before = stripped
        lines = stripped.splitlines()
        idx = 0
        while idx < len(lines):
            line = lines[idx].strip()
            if not line or _LEADING_MD_FILE_REF_RE.match(line):
                idx += 1
                continue
            break
        if idx > 0:
            stripped = "\n".join(lines[idx:]).strip()
        stripped = _LEADING_AT_PATH_RE.sub("", stripped).strip()
        if stripped == before:
            break
    return stripped


def parse_timestamp(value: Any) -> Optional[float]:
    """Epoch seconds from an ISO-8601 string or an epoch number."""
    if isinstance(value, (int, float)):
        return float(value) / (1000 if value > 1e12 else 1)
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fallback_title(first_user_text: str) -> str:
    # Credentials go before the cut: a key cut short no longer matches
    # its shape and would survive into the title.
    from .sanitize import remove_secret_values
    redacted = remove_secret_values(first_user_text or "")
    cleaned = strip_title_file_scaffolding(redacted) or redacted
    line = " ".join(cleaned.split())
    if len(line) <= TITLE_MAX:
        return line
    return line[:TITLE_MAX - 1].rstrip() + "…"


_TAIL_BYTES = 256 * 1024


def last_message_time(path, kinds: tuple[str, ...]) -> Optional[float]:
    """Timestamp of the newest record of ``kinds``, read from the file's tail.

    File mtime is not the conversation's recency: both agents append
    bookkeeping records (prompt caches, latches) when a transcript is
    merely reopened.
    """
    import json
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - _TAIL_BYTES))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if not any(f'"{k}"' in line for k in kinds):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("type") in kinds:
            ts = parse_timestamp(record.get("timestamp"))
            if ts:
                return ts
    return None
