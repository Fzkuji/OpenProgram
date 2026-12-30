"""Rich ``@`` context mentions: ``@symbol``, ``@git`` / ``@diff`` / ``@staged``, and ``@agent``.

Provides:

* fast read-only autocomplete lookups used by the server HTTP endpoints
  (``/api/symbol-search``, ``/api/git-mentions``, ``/api/agent-mentions``),
  always executed off the event loop;
* safe, bounded prompt-time context resolution attached to the turn's
  ``turn_context`` metadata (never mutating the system prompt or global
  agent registry, preserving provider prompt prefix caches across turns).

Security boundaries enforced on every lookup and resolution:

* workspace root containment (no ``..`` or symlink escape);
* host sandbox ``validate_read_path`` plus non-relaxable ``DEFAULT_DENY_READ``
  floor (never reading secrets such as ``.env``, SSH/AWS/auth credentials);
* strict ``git`` argument validation (rejecting leading ``-``, ``:`` pathspec
  reads, control characters, and reflog syntax), ``--`` option terminator,
  ``stdin=DEVNULL``, ``GIT_OPTIONAL_LOCKS=0``, and denied-file diff filtering;
* hard line and character caps so large symbols or diffs never blow up context.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Literal, Sequence

_log = logging.getLogger(__name__)

# Bounded context limits
MAX_RICH_MENTIONS = 12
MAX_TOTAL_CONTEXT_CHARS = 24_000
MAX_SYMBOL_LINES = 80
MAX_SYMBOL_CHARS = 4_000
MAX_SYMBOL_FILE_BYTES = 1_000_000
MAX_GIT_LINES = 250
MAX_GIT_CHARS = 10_000
MAX_GIT_LOG_COMMITS = 15
MAX_GIT_REFS_LIST = 10
MAX_AGENT_DESC_CHARS = 400
MAX_AGENT_TOOLS_SHOWN = 20
GIT_TIMEOUT_S = 5.0

# Matches Web paste-store delimiters so pasted code is never scanned for mentions.
_PASTE_OPEN = "\ue000"
_PASTE_CLOSE = "\ue001"

# Strict git ref / revision range pattern:
# - Must start with ASCII alphanumeric (impossible to parse as a git flag `-...`).
# - No `:` (blocks `HEAD:.env` file extraction bypasses).
# - No whitespace, control chars, shell metacharacters, or `@{` reflog syntax.
_GIT_REF_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/^~-]{0,127}$")
# Require start-of-string or whitespace before `@` so every mention parsed here is
# also matched by Web's `MENTION_TOKEN` (used by `new-chat-link.ts` sanitization),
# while stopping unquoted tokens before CJK punctuation (e.g. `@diff，顺便问`).
_MENTION_TOKEN_RE = re.compile(
    r'(^|\s)@(?:"([^"\n]+)"|([^\s@"，。；：！？、（）［］【】《》「」『』]+))'
)
_SYMBOL_KIND_PRIORITY = {
    "class": 0,
    "interface": 0,
    "struct": 0,
    "trait": 0,
    "enum": 0,
    "function": 1,
    "method": 2,
    "type": 3,
}

# Fast substring pre-check so ordinary turns pay zero regex or import cost.
_FAST_MARKERS = (
    "@symbol:",
    "@sym:",
    "@diff",
    "@staged",
    "@git:",
    "@agent:",
    '@"symbol:',
    '@"sym:',
    '@"git:',
    '@"agent:',
)

MentionKind = Literal["symbol", "git", "agent"]


@dataclass(frozen=True)
class ParsedRichMention:
    """One parsed rich ``@`` mention extracted from a user message."""

    kind: MentionKind
    raw: str
    value: str


def may_contain_rich_mentions(text: str) -> bool:
    """O(N) fast-path check before running full parsing or lazy imports."""
    if not text or "@" not in text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _FAST_MARKERS)


def _quiet_ranges(text: str) -> list[tuple[int, int]]:
    """Ranges never scanned for mentions: paste blocks, fenced code, inline code."""
    ranges: list[tuple[int, int]] = []

    def _add_delimited(open_tok: str, close_tok: str, *, line_start: bool) -> None:
        idx = 0
        n = len(text)
        while idx < n:
            start = text.find(open_tok, idx)
            while line_start and start > 0 and text[start - 1] != "\n":
                start = text.find(open_tok, start + 1)
            if start < 0:
                return
            end = text.find(close_tok, start + len(open_tok))
            while line_start and end > 0 and text[end - 1] != "\n":
                end = text.find(close_tok, end + 1)
            if end < 0:
                ranges.append((start, n))
                return
            ranges.append((start, end + len(close_tok)))
            idx = end + len(close_tok)

    _add_delimited(_PASTE_OPEN, _PASTE_CLOSE, line_start=False)
    _add_delimited("```", "```", line_start=True)

    # Inline backtick spans (e.g. `` `@diff` `` from untrusted new-chat links).
    idx = 0
    n = len(text)
    while idx < n:
        tick = text.find("`", idx)
        if tick < 0:
            break
        if any(a <= tick < b for a, b in ranges):
            idx = tick + 1
            continue
        run_end = tick
        while run_end < n and text[run_end] == "`":
            run_end += 1
        delim = text[tick:run_end]
        close = text.find(delim, run_end)
        if close < 0:
            idx = run_end
            continue
        ranges.append((tick, close + len(delim)))
        idx = close + len(delim)

    return ranges


def _in_quiet(ranges: Sequence[tuple[int, int]], pos: int) -> bool:
    return any(start <= pos < end for start, end in ranges)


def _strip_dot_slash(path: str) -> str:
    """Normalize separators and remove leading ``./`` without stripping dotfile dots (e.g. ``.env``)."""
    out = str(path or "").strip().replace("\\", "/")
    while out.startswith("./"):
        out = out[2:]
    return out


def _strip_trailing_punct(token: str, *, strip_dot: bool) -> str:
    chars = (".。," if strip_dot else "。,") + ";:!?，；：！？、）］】》」』"
    return token.rstrip(chars)


def parse_rich_mentions(text: str, *, limit: int = MAX_RICH_MENTIONS) -> list[ParsedRichMention]:
    """Extract unique rich ``@`` mentions from *text*, skipping code/paste ranges."""
    if not may_contain_rich_mentions(text):
        return []
    quiet = _quiet_ranges(text)
    found: list[ParsedRichMention] = []
    seen: set[tuple[str, str]] = set()
    max_items = max(1, int(limit))

    for match in _MENTION_TOKEN_RE.finditer(text):
        at_pos = match.start() + len(match.group(1))
        if _in_quiet(quiet, at_pos):
            continue
        quoted = match.group(2)
        bare = match.group(3)
        raw_body = quoted if quoted is not None else (bare or "")
        is_quoted = quoted is not None
        if not raw_body:
            continue

        lower = raw_body.lower()
        parsed: ParsedRichMention | None = None

        if lower.startswith("symbol:") or lower.startswith("sym:"):
            prefix_len = 7 if lower.startswith("symbol:") else 4
            prefix_text = raw_body[:prefix_len]
            val = raw_body[prefix_len:]
            if not is_quoted:
                val = _strip_trailing_punct(val, strip_dot=False)
            val = val.strip()
            if val:
                parsed = ParsedRichMention("symbol", f"@{prefix_text}{val}", val)
        elif lower.startswith("git:"):
            prefix_text = raw_body[:4]
            val = raw_body[4:]
            if not is_quoted:
                val = _strip_trailing_punct(val, strip_dot=False)
            val = val.strip()
            if val:
                parsed = ParsedRichMention("git", f"@{prefix_text}{val}", val)
        elif lower.startswith("agent:"):
            prefix_text = raw_body[:6]
            val = raw_body[6:]
            if not is_quoted:
                val = _strip_trailing_punct(val, strip_dot=True)
            val = val.strip()
            if val:
                parsed = ParsedRichMention("agent", f"@{prefix_text}{val}", val)
        elif not is_quoted:
            clean = _strip_trailing_punct(lower, strip_dot=True)
            if clean == "diff":
                parsed = ParsedRichMention("git", "@diff", "diff")
            elif clean == "staged":
                parsed = ParsedRichMention("git", "@staged", "staged")

        if parsed is None:
            continue
        dedup_key = (parsed.kind, parsed.value.casefold() if parsed.kind == "agent" else parsed.value)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        found.append(parsed)
        if len(found) >= max_items:
            break

    return found


# ---------------------------------------------------------------------------
# Path containment & sandbox read policy
# ---------------------------------------------------------------------------


def _default_deny_policy():
    from openprogram.host.sandbox import SandboxPolicy
    from openprogram.state.sandbox.settings import DEFAULT_DENY_READ

    return SandboxPolicy(deny_read=DEFAULT_DENY_READ)


def is_path_read_allowed(
    candidate: Path,
    root: Path,
    *,
    raw_candidate: Path | None = None,
    sandbox_policy: Any = None,
    allow_missing: bool = False,
) -> bool:
    """Enforce workspace root containment + ``validate_read_path`` + ``DEFAULT_DENY_READ``."""
    from openprogram.host import sandbox

    try:
        resolved_root = Path(root).resolve()
        resolved = Path(candidate).resolve()
    except (OSError, RuntimeError, ValueError):
        return False

    try:
        if not resolved.is_relative_to(resolved_root):
            return False
    except ValueError:
        return False

    if not allow_missing:
        try:
            if not resolved.is_file():
                return False
        except OSError:
            return False

    check_paths = [str(resolved)]
    if raw_candidate is not None:
        raw_str = os.path.abspath(os.fspath(raw_candidate))
        if raw_str not in check_paths:
            check_paths.append(raw_str)

    floor_policy = _default_deny_policy()
    active_policy = sandbox_policy if sandbox_policy is not None else sandbox.resolve_policy()

    for target in check_paths:
        if sandbox.validate_read_path(target) is not None:
            return False
        if sandbox.read_is_denied(target, floor_policy):
            return False
        if active_policy is not None and sandbox.read_is_denied(target, active_policy):
            return False
    return True


def _root_read_allowed(root: Path, *, sandbox_policy: Any = None) -> bool:
    from openprogram.host import sandbox

    try:
        resolved = Path(root).resolve()
        if not resolved.is_dir():
            return False
    except OSError:
        return False
    if sandbox.validate_read_path(str(resolved)) is not None:
        return False
    if sandbox.read_is_denied(str(resolved), _default_deny_policy()):
        return False
    active = sandbox_policy if sandbox_policy is not None else sandbox.resolve_policy()
    if active is not None and sandbox.read_is_denied(str(resolved), active):
        return False
    return True


# ---------------------------------------------------------------------------
# @symbol search & bounded snippet resolution
# ---------------------------------------------------------------------------


def _repo_index_ready(root: Path) -> tuple[bool, bool]:
    """Return ``(ready, warming)`` for ``root`` without opening or building cold SQLite."""
    from openprogram.state.code_index_warmup import (
        is_repo_index_warming,
        repo_index_db_path,
    )
    from openprogram.state.relational import configured_relational_dialect

    if is_repo_index_warming(root):
        return False, True
    if configured_relational_dialect() == "postgres":
        return True, False
    db_file = repo_index_db_path(root)
    try:
        if db_file.is_file() and db_file.stat().st_size > 0:
            return True, False
    except OSError:
        return False, False
    return False, False


def _split_symbol_spec(spec: str) -> tuple[str, str]:
    """Split ``file#qualname`` or ``file:qualname`` into ``(file_hint, symbol_query)``."""
    clean = str(spec or "").strip()
    if not clean:
        return "", ""
    if "#" in clean:
        file_part, sym_part = clean.split("#", 1)
        return _strip_dot_slash(file_part), sym_part.strip()
    if ":" in clean and "::" not in clean:
        left, right = clean.rsplit(":", 1)
        left_norm = _strip_dot_slash(left)
        if ("/" in left_norm or "." in left_norm) and right.strip():
            return left_norm, right.strip()
    return "", clean


def _file_matches_hint(relpath: str, file_hint: str) -> bool:
    if not file_hint:
        return True
    rel = _strip_dot_slash(relpath)
    hint = _strip_dot_slash(file_hint)
    return rel == hint or rel.endswith("/" + hint) or hint.lower() in rel.lower()


def _symbol_sort_key(item: dict[str, Any], needle_lower: str) -> tuple[int, int, int, int, str, int]:
    name = str(item.get("name") or "")
    qual = str(item.get("qualname") or name)
    name_low = name.lower()
    qual_low = qual.lower()
    if not needle_lower:
        match_tier = 1
    elif name_low == needle_lower or qual_low == needle_lower:
        match_tier = 0
    elif name_low.startswith(needle_lower) or qual_low.startswith(needle_lower):
        match_tier = 1
    else:
        match_tier = 2
    kind_rank = _SYMBOL_KIND_PRIORITY.get(str(item.get("kind") or "").lower(), 4)
    rel = str(item.get("relpath") or item.get("file") or "")
    return (match_tier, kind_rank, rel.count("/"), len(name), rel, int(item.get("line") or 0))


def search_symbol_mentions(
    root: str | Path,
    query: str = "",
    *,
    kind: str | None = None,
    limit: int = 12,
    sandbox_policy: Any = None,
    schedule_warmup: bool = True,
) -> dict[str, Any]:
    """Read-only symbol autocomplete backed by warm ``RepoCodeIndex``.

    Never blocks on cold repositories: if the index is not yet warm on disk,
    schedules non-blocking background warmup (when eligible and permitted) and
    returns an empty result with ``warm=False``.
    """
    resolved = Path(root).expanduser().resolve()
    capped_limit = max(1, min(int(limit), 50))
    if not _root_read_allowed(resolved, sandbox_policy=sandbox_policy):
        return {"root": str(resolved), "symbols": [], "warm": False, "warming": False}

    ready, warming = _repo_index_ready(resolved)
    if not ready:
        scheduled = False
        if schedule_warmup and not warming:
            from openprogram.state.code_index_warmup import schedule_repo_index_warmup

            scheduled = schedule_repo_index_warmup(resolved)
        return {
            "root": str(resolved),
            "symbols": [],
            "warm": False,
            "warming": bool(warming or scheduled),
        }

    from openprogram.state.code_index import get_pooled_repo_index

    file_hint, sym_query = _split_symbol_spec(query)
    idx = get_pooled_repo_index(resolved, refresh=False)
    fetch_limit = min(max(capped_limit * 6, 60), 250)
    raw_hits = idx.search_symbols(sym_query, kind=kind or None, limit=fetch_limit)

    needle_lower = sym_query.lower()
    ranked = sorted(raw_hits, key=lambda item: _symbol_sort_key(item, needle_lower))

    symbols: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for hit in ranked:
        rel = str(hit.get("relpath") or "").strip().replace("\\", "/")
        if not rel or (file_hint and not _file_matches_hint(rel, file_hint)):
            continue
        raw_p = resolved / rel
        try:
            abs_p = raw_p.resolve()
        except OSError:
            continue
        if not is_path_read_allowed(abs_p, resolved, raw_candidate=raw_p, sandbox_policy=sandbox_policy):
            continue
        line = int(hit.get("line") or 0)
        end_line = int(hit.get("end_line") or line)
        qualname = str(hit.get("qualname") or hit.get("name") or "")
        dedup = (rel, qualname, line)
        if dedup in seen:
            continue
        seen.add(dedup)
        symbols.append({
            "name": str(hit.get("name") or qualname),
            "qualname": qualname,
            "kind": str(hit.get("kind") or "symbol"),
            "file": rel,
            "line": line,
            "end_line": end_line,
            "signature": str(hit.get("signature") or ""),
        })
        if len(symbols) >= capped_limit:
            break

    return {"root": str(resolved), "symbols": symbols, "warm": True, "warming": False}


def _read_bounded_lines(
    abs_path: Path,
    start_line: int,
    end_line: int,
    *,
    max_lines: int = MAX_SYMBOL_LINES,
    max_chars: int = MAX_SYMBOL_CHARS,
) -> tuple[str, int, int, bool] | None:
    """Read bounded text lines ``[start_line..end_line]`` (1-based inclusive)."""
    from openprogram.state.files.text_encoding import holds_text, shown_text

    try:
        st = abs_path.stat()
    except OSError:
        return None
    if st.st_size > MAX_SYMBOL_FILE_BYTES:
        return None
    try:
        raw = abs_path.read_bytes()
    except OSError:
        return None
    if not holds_text(raw):
        return None

    text = shown_text(raw)[0]
    all_lines = text.splitlines()
    if not all_lines:
        return None
    s = max(1, min(int(start_line), len(all_lines)))
    e = max(s, min(int(end_line) if end_line else s, len(all_lines)))
    truncated = False
    if (e - s + 1) > max_lines:
        e = s + max_lines - 1
        truncated = True

    rendered: list[str] = []
    used = 0
    actual_end = s
    for line_no in range(s, e + 1):
        formatted = f"{line_no}: {all_lines[line_no - 1]}"
        add = len(formatted) + (1 if rendered else 0)
        if rendered and used + add > max_chars:
            truncated = True
            break
        if not rendered and len(formatted) > max_chars:
            formatted = formatted[: max(32, max_chars - 3)] + "..."
            truncated = True
        rendered.append(formatted)
        used += len(formatted) + 1
        actual_end = line_no

    body = "\n".join(rendered)
    if truncated:
        body += f"\n... [truncated; file has lines {s}-{end_line}]"
    return body, s, actual_end, truncated


def resolve_symbol_mention(
    spec: str,
    root: str | Path,
    *,
    sandbox_policy: Any = None,
    can_read_file: Any = None,
    schedule_warmup: bool = True,
) -> dict[str, Any] | None:
    """Resolve ``@symbol:<spec>`` into a safe, bounded source snippet."""
    from openprogram.state.safeguards.taint_ledger import contains_secret_material

    resolved = Path(root).expanduser().resolve()
    if not _root_read_allowed(resolved, sandbox_policy=sandbox_policy):
        return None

    file_hint, sym_name = _split_symbol_spec(spec)
    if not sym_name:
        return None

    ready, warming = _repo_index_ready(resolved)
    hit: dict[str, Any] | None = None

    if ready:
        from openprogram.state.code_index import get_pooled_repo_index

        idx = get_pooled_repo_index(resolved, refresh=False)
        candidates = idx.search_symbols(sym_name, limit=100)
        sym_low = sym_name.lower()

        def _pick_key(item: dict[str, Any]) -> tuple[int, int, int, str, int]:
            rel = str(item.get("relpath") or "").replace("\\", "/")
            exact_file = 0 if (file_hint and rel == file_hint) else 1
            name = str(item.get("name") or "").lower()
            qual = str(item.get("qualname") or "").lower()
            if qual == sym_low or name == sym_low:
                exact_sym = 0
            elif qual.endswith("." + sym_low):
                exact_sym = 1
            elif qual.startswith(sym_low) or name.startswith(sym_low):
                exact_sym = 2
            else:
                exact_sym = 3
            return (exact_file, exact_sym, rel.count("/"), rel, int(item.get("line") or 0))

        filtered = [c for c in candidates if _file_matches_hint(str(c.get("relpath") or ""), file_hint)]
        filtered.sort(key=_pick_key)
        for cand in filtered:
            rel = str(cand.get("relpath") or "").replace("\\", "/")
            raw_p = resolved / rel
            try:
                abs_p = raw_p.resolve()
            except OSError:
                continue
            if not is_path_read_allowed(abs_p, resolved, raw_candidate=raw_p, sandbox_policy=sandbox_policy):
                continue
            if callable(can_read_file) and not can_read_file(abs_p, rel):
                continue
            current = idx.as_it_is_now(cand)
            if current is not None:
                hit = {
                    "name": str(current.get("name") or sym_name),
                    "qualname": str(current.get("qualname") or current.get("name") or sym_name),
                    "kind": str(current.get("kind") or "symbol"),
                    "file": rel,
                    "line": int(current.get("line") or 1),
                    "end_line": int(current.get("end_line") or current.get("line") or 1),
                    "signature": str(current.get("signature") or ""),
                    "_abs": abs_p,
                }
                break
    elif schedule_warmup and not warming:
        from openprogram.state.code_index_warmup import schedule_repo_index_warmup

        schedule_repo_index_warmup(resolved)

    # Direct file fallback when user explicitly named `file#symbol` and index isn't warm yet.
    if hit is None and file_hint:
        raw_p = resolved / file_hint
        try:
            abs_p = raw_p.resolve()
        except OSError:
            abs_p = None
        if abs_p is not None and is_path_read_allowed(
            abs_p, resolved, raw_candidate=raw_p, sandbox_policy=sandbox_policy
        ):
            if not callable(can_read_file) or can_read_file(abs_p, file_hint):
                from openprogram.state.code_index import find_symbol_span

                span = find_symbol_span(abs_p, sym_name)
                if span is not None:
                    rel = abs_p.relative_to(resolved).as_posix()
                    hit = {
                        "name": sym_name.rsplit(".", 1)[-1],
                        "qualname": sym_name,
                        "kind": "symbol",
                        "file": rel,
                        "line": int(span[0]),
                        "end_line": int(span[1]),
                        "signature": "",
                        "_abs": abs_p,
                    }

    if hit is None:
        return None

    abs_p = hit.pop("_abs")
    snippet_info = _read_bounded_lines(abs_p, hit["line"], hit["end_line"])
    if snippet_info is None:
        return None
    snippet, start_line, end_line, truncated = snippet_info
    if contains_secret_material(snippet) or contains_secret_material(hit["file"]):
        return None

    return {
        **hit,
        "line": start_line,
        "end_line": end_line,
        "truncated": truncated,
        "snippet": snippet,
    }


# ---------------------------------------------------------------------------
# @git / @diff / @staged lookup & safe bounded execution
# ---------------------------------------------------------------------------


def is_valid_git_ref(ref: str) -> bool:
    """Validate a user-supplied git ref or revision range against flag/pathspec injection."""
    clean = str(ref or "").strip()
    if not clean or len(clean) > 160:
        return False
    if clean.startswith("-") or ":" in clean or "@{" in clean or "\x00" in clean:
        return False
    if "//" in clean or "...." in clean or clean.endswith("/") or clean.endswith(".lock"):
        return False

    for sep in ("...", ".."):
        if sep in clean:
            parts = clean.split(sep)
            if len(parts) != 2 or not parts[0] or not parts[1]:
                return False
            return all(_valid_single_ref(part) for part in parts)

    return _valid_single_ref(clean)


def _valid_single_ref(part: str) -> bool:
    if not _GIT_REF_SEGMENT_RE.fullmatch(part):
        return False
    if ".." in part or part.endswith(".") or part.endswith("/") or part.endswith(".lock"):
        return False
    return True


def _run_git(root: Path, args: Sequence[str], *, timeout: float = GIT_TIMEOUT_S) -> tuple[int, str]:
    """Run read-only git safely with ``stdin=DEVNULL``, ``GIT_OPTIONAL_LOCKS=0``,
    and diff prefix/fsmonitor configs forced to canonical defaults."""
    from openprogram.host._platform.process_ownership import run_with_deadline
    from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS

    argv = [
        "git",
        "--no-pager",
        *LONG_PATH_OPTIONS,
        "-c",
        "core.fsmonitor=false",
        "-c",
        "diff.mnemonicPrefix=false",
        "-c",
        "diff.noprefix=false",
        *args,
    ]
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = run_with_deadline(
            argv,
            cwd=str(root),
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    stdout = proc.stdout if isinstance(proc.stdout, (bytes, bytearray)) else b""
    return int(proc.returncode), stdout.decode("utf-8", errors="replace")


def _is_git_repo(root: Path) -> bool:
    rc, out = _run_git(root, ["rev-parse", "--is-inside-work-tree"], timeout=2.0)
    return rc == 0 and out.strip().lower() == "true"


def _git_toplevel(root: Path) -> Path:
    rc, out = _run_git(root, ["rev-parse", "--show-toplevel"], timeout=2.0)
    if rc == 0 and out.strip():
        try:
            top = Path(out.strip()).resolve()
            if top.is_dir():
                return top
        except OSError:
            pass
    return root


_GIT_C_ESCAPES: dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": ord("\\"),
    '"': ord('"'),
}


def _decode_git_c_quoted(raw: str) -> str | None:
    """Decode a Git C-quoted path (with surrounding quotes stripped) into UTF-8 text."""
    buf = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            nxt = raw[i + 1]
            if nxt in _GIT_C_ESCAPES:
                buf.append(_GIT_C_ESCAPES[nxt])
                i += 2
                continue
            if i + 3 < n and all("0" <= raw[j] <= "7" for j in range(i + 1, i + 4)):
                val = int(raw[i + 1 : i + 4], 8)
                if val > 255:
                    return None
                buf.append(val)
                i += 4
                continue
            buf.extend(nxt.encode("utf-8"))
            i += 2
            continue
        buf.extend(ch.encode("utf-8"))
        i += 1
    return buf.decode("utf-8", errors="replace")


def _consume_git_path_token(s: str) -> tuple[str, str] | None:
    """Consume one quoted or unquoted path token from *s*, returning ``(decoded, remainder)``."""
    s = s.lstrip()
    if not s:
        return None
    if s[0] == '"':
        i = 1
        n = len(s)
        while i < n:
            if s[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if s[i] == '"':
                decoded = _decode_git_c_quoted(s[1:i])
                if decoded is None:
                    return None
                return decoded, s[i + 1 :]
            i += 1
        return None
    sp = s.find(" ")
    if sp < 0:
        return s, ""
    return s[:sp], s[sp + 1 :]


def _strip_ab_prefix(raw: str, prefix: str) -> str | None:
    if raw.startswith(prefix):
        return raw[len(prefix) :]
    return None


def _parse_diff_git_header(header: str) -> tuple[str, str] | None:
    """Extract ``(a_path, b_path)`` from a ``diff --git`` header (quoted or unquoted).

    Handles C-escaped quoted paths (octal UTF-8, ``\\t``, ``\\n``, etc.) and
    unquoted paths containing spaces or embedded ``" b/"`` substrings.
    """
    if not header.startswith("diff --git "):
        return None
    rest = header[len("diff --git ") :]
    if not rest:
        return None

    # Quoted path on either or both sides.
    if rest.startswith('"') or ' "' in rest:
        first = _consume_git_path_token(rest)
        if first is None:
            return None
        second = _consume_git_path_token(first[1])
        if second is None or second[1].strip():
            return None
        a_path = _strip_ab_prefix(first[0], "a/")
        b_path = _strip_ab_prefix(second[0], "b/")
        if a_path is None or b_path is None:
            return None
        return a_path, b_path

    if not rest.startswith("a/"):
        return None

    # Fast exact symmetric match for unquoted non-renamed paths (handles embedded " b/"):
    # `a/<p> b/<p>` has total length 2*len(<p>) + 5, split right at the middle space.
    n = len(rest)
    if (n - 1) % 2 == 0:
        mid = (n - 1) // 2
        if (
            rest[mid] == " "
            and rest[mid + 1 :].startswith("b/")
            and rest[2:mid] == rest[mid + 3 :]
        ):
            p = rest[2:mid]
            return (p, p) if p else None

    # Renamed unquoted path: if there is exactly one ` b/` boundary, use it.
    splits: list[int] = []
    pos = rest.find(" b/", 2)
    while pos >= 0:
        splits.append(pos)
        pos = rest.find(" b/", pos + 1)
    if len(splits) == 1:
        at = splits[0]
        a_p = rest[2:at]
        b_p = rest[at + 3 :]
        return (a_p, b_p) if a_p and b_p else None
    return None


def _extract_diff_section_paths(sec: Sequence[str]) -> list[str] | None:
    """Extract all workspace-relative paths referenced by a diff section's headers.

    Inspects both ``diff --git`` and pre-hunk metadata lines (``rename from``,
    ``rename to``, ``copy from``, ``copy to``, ``---``, ``+++``) so renamed
    files containing ``" b/"`` are resolved unambiguously and checked strictly.
    Returns ``None`` on malformed/unparseable headers (caller fails closed).
    """
    if not sec:
        return None
    header = sec[0]
    paths: list[str] = []

    def _add(p: str) -> None:
        if p and p != "/dev/null" and p not in paths:
            paths.append(p)

    def _decode_meta_path(raw: str, strip_prefix: str = "") -> str | None:
        val = raw.rstrip("\r\n")
        if not val or val.strip() == "/dev/null":
            return "/dev/null"
        if val.startswith('"'):
            parsed_tok = _consume_git_path_token(val)
            if parsed_tok is None:
                return None
            val = parsed_tok[0]
        if strip_prefix and val.startswith(strip_prefix):
            val = val[len(strip_prefix) :]
        return val

    # Inspect metadata header lines before the first hunk (`@@ `).
    meta_paths: list[str] = []
    for line in sec[1:]:
        if line.startswith("@@ ") or line.startswith("Binary files "):
            break
        for prefix, ab in (
            ("rename from ", ""),
            ("rename to ", ""),
            ("copy from ", ""),
            ("copy to ", ""),
            ("--- ", "a/"),
            ("+++ ", "b/"),
        ):
            if line.startswith(prefix):
                raw_val = line[len(prefix) :]
                if prefix in ("--- ", "+++ ") and "\t" in raw_val and not raw_val.startswith('"'):
                    raw_val = raw_val.split("\t", 1)[0]
                dec = _decode_meta_path(raw_val, strip_prefix=ab)
                if dec is None:
                    return None
                if dec != "/dev/null":
                    meta_paths.append(dec)
                break

    parsed = _parse_diff_git_header(header)
    if parsed is not None:
        _add(parsed[0])
        _add(parsed[1])
        for mp in meta_paths:
            _add(mp)
        return paths if paths else None

    # Fallback for ambiguous renamed unquoted `diff --git a/... b/...` when
    # `rename from`/`rename to` or `---`/`+++` gave exact paths.
    if header.startswith("diff --git ") and meta_paths:
        for mp in meta_paths:
            _add(mp)
        return paths if paths else None

    return None


def _redact_secret_lines(text: str, *, preserve_sha: bool = False) -> str:
    """Redact any line containing detected secret material."""
    from openprogram.state.safeguards.taint_ledger import contains_secret_material

    if not text:
        return ""
    out: list[str] = []
    for line in text.splitlines():
        if contains_secret_material(line):
            if preserve_sha:
                sha, sep, _rest = line.partition(" ")
                if sep and re.fullmatch(r"[0-9a-fA-F]{4,40}", sha):
                    out.append(f"{sha} [redacted: potential secret material detected]")
                    continue
            out.append("[redacted: potential secret material detected]")
        else:
            out.append(line)
    joined = "\n".join(out)
    if contains_secret_material(joined):
        return "[redacted: potential secret material detected]"
    return joined


def _filter_diff_sections(
    diff_text: str,
    repo_root: Path,
    workspace_root: Path,
    *,
    sandbox_policy: Any = None,
    can_read_file: Any = None,
) -> str:
    """Filter diff sections against workspace containment, read policy, and secrets.

    * Sections targeting paths outside ``workspace_root`` are silently omitted
      so monorepo subdirs never leak sibling project filenames.
    * Sections targeting denied files inside ``workspace_root`` (``DEFAULT_DENY_READ``,
      ``validate_read_path``, or per-turn read rules) are redacted.
    * Combined/merge headers (``diff --cc``, ``diff --combined``) or unreadable
      ``diff --`` headers fail closed without leaking content.
    """
    from openprogram.state.safeguards.taint_ledger import contains_secret_material

    if not diff_text:
        return ""

    resolved_workspace = Path(workspace_root).resolve()
    sections: list[list[str]] = []
    current: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("diff --"):
            if current:
                sections.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        sections.append(current)

    kept: list[str] = []
    for sec in sections:
        header = sec[0] if sec else ""
        if header.startswith("diff --git "):
            parsed_paths = _extract_diff_section_paths(sec)
            if parsed_paths is None:
                kept.append("[redacted: unreadable diff header]")
                continue
            outside_workspace = False
            denied = False
            for rel in parsed_paths:
                norm_rel = _strip_dot_slash(rel)
                raw_p = repo_root / norm_rel
                try:
                    abs_p = raw_p.resolve()
                except OSError:
                    denied = True
                    break
                try:
                    if not abs_p.is_relative_to(resolved_workspace):
                        outside_workspace = True
                        break
                except ValueError:
                    outside_workspace = True
                    break
                if not is_path_read_allowed(
                    abs_p,
                    resolved_workspace,
                    raw_candidate=raw_p,
                    sandbox_policy=sandbox_policy,
                    allow_missing=True,
                ):
                    denied = True
                    break
                if callable(can_read_file) and not can_read_file(abs_p, norm_rel):
                    denied = True
                    break
            if outside_workspace:
                # Never echo headers or paths belonging to sibling dirs outside workspace_root.
                continue
            if denied:
                safe_hdr = "[redacted: path denied by read policy]" if contains_secret_material(header) else f"{header}\n[redacted: path denied by read policy]"
                kept.append(safe_hdr)
                continue
        elif header.startswith("diff --"):
            # Combined diffs (`diff --cc`, `diff --combined`) or unknown diff formats:
            # fail closed and never leak raw patch lines.
            continue

        joined = "\n".join(sec)
        if contains_secret_material(joined):
            safe_hdr = "[redacted: potential secret material detected]" if contains_secret_material(header) else f"{header}\n[redacted: potential secret material detected]"
            kept.append(safe_hdr)
            continue
        kept.append(joined)
    return "\n".join(kept)


def _truncate_text(text: str, *, max_lines: int = MAX_GIT_LINES, max_chars: int = MAX_GIT_CHARS) -> tuple[str, bool]:
    """Bound text to ``max_lines`` and ``max_chars`` with an explicit notice when cut."""
    if not text:
        return "", False
    lines = text.splitlines()
    total_lines = len(lines)
    total_chars = len(text)
    truncated = False

    out_lines: list[str] = []
    used = 0
    for line in lines:
        if len(out_lines) >= max_lines:
            truncated = True
            break
        add = len(line) + (1 if out_lines else 0)
        if out_lines and used + add > max_chars:
            truncated = True
            break
        if not out_lines and len(line) > max_chars:
            out_lines.append(line[: max(32, max_chars - 3)] + "...")
            truncated = True
            break
        out_lines.append(line)
        used += add

    result = "\n".join(out_lines)
    if truncated:
        result += (
            f"\n... [truncated: showing {len(out_lines)}/{total_lines} lines, "
            f"{len(result)}/{total_chars} chars]"
        )
    return result, truncated


def list_git_mentions(
    root: str | Path,
    query: str = "",
    *,
    limit: int = 12,
    sandbox_policy: Any = None,
) -> dict[str, Any]:
    """List ``@diff``, ``@staged``, ``@git:log``, and recent branches/commits for autocomplete."""
    resolved = Path(root).expanduser().resolve()
    capped = max(1, min(int(limit), 30))
    if not _root_read_allowed(resolved, sandbox_policy=sandbox_policy):
        return {"root": str(resolved), "is_git": False, "items": []}
    if not _is_git_repo(resolved):
        return {"root": str(resolved), "is_git": False, "items": []}

    q = str(query or "").strip().lower()
    items: list[dict[str, Any]] = [
        {
            "ref": "diff",
            "token": "@diff",
            "label": "Working diff",
            "description": "Working-tree uncommitted changes",
            "git_kind": "diff",
        },
        {
            "ref": "staged",
            "token": "@staged",
            "label": "Staged diff",
            "description": "Index / staged changes ready to commit",
            "git_kind": "staged",
        },
        {
            "ref": "log",
            "token": "@git:log",
            "label": "Recent commits",
            "description": f"Last {MAX_GIT_LOG_COMMITS} commits on current branch",
            "git_kind": "log",
        },
    ]

    # Branches
    from openprogram.state.safeguards.taint_ledger import contains_secret_material

    rc_br, out_br = _run_git(
        resolved,
        ["for-each-ref", "--sort=-committerdate", "--format=%(refname:short)\t%(subject)", "--count=8", "refs/heads"],
        timeout=2.0,
    )
    seen_refs = {"diff", "staged", "log"}
    if rc_br == 0:
        for line in out_br.splitlines():
            branch, _, subj = line.partition("\t")
            branch = branch.strip()
            if not branch or branch in seen_refs or not is_valid_git_ref(branch) or contains_secret_material(branch):
                continue
            seen_refs.add(branch)
            clean_subj = "[redacted]" if contains_secret_material(subj) else (subj.strip()[:80] or "Branch diff / commit")
            items.append({
                "ref": branch,
                "token": f"@git:{branch}",
                "label": branch,
                "description": clean_subj,
                "git_kind": "ref",
            })

    # Recent commits (scoped to workspace root)
    rc_log, out_log = _run_git(
        resolved,
        ["log", f"-n{MAX_GIT_REFS_LIST}", "--format=%h\t%s", "--", "."],
        timeout=2.0,
    )
    if rc_log == 0:
        for line in out_log.splitlines():
            sha, _, subj = line.partition("\t")
            sha = sha.strip()
            if not sha or sha in seen_refs or not is_valid_git_ref(sha):
                continue
            seen_refs.add(sha)
            clean_subj = "[redacted]" if contains_secret_material(subj) else (subj.strip()[:80] or "Commit")
            items.append({
                "ref": sha,
                "token": f"@git:{sha}",
                "label": sha,
                "description": clean_subj,
                "git_kind": "ref",
            })

    if q:
        items = [
            item
            for item in items
            if q in item["ref"].lower()
            or q in item["token"].lower()
            or q in item["label"].lower()
            or q in item["description"].lower()
        ]
    return {"root": str(resolved), "is_git": True, "items": items[:capped]}


def resolve_git_mention(
    target: str,
    root: str | Path,
    *,
    sandbox_policy: Any = None,
    can_read_file: Any = None,
    max_lines: int = MAX_GIT_LINES,
    max_chars: int = MAX_GIT_CHARS,
) -> dict[str, Any] | None:
    """Resolve ``diff``, ``staged``, ``log``, or ``<ref>`` into safe bounded git context."""
    resolved = Path(root).expanduser().resolve()
    if not _root_read_allowed(resolved, sandbox_policy=sandbox_policy):
        return None
    if not _is_git_repo(resolved):
        return None

    repo_root = _git_toplevel(resolved)
    clean = str(target or "").strip()
    lower = clean.lower()

    _SAFE_DIFF_FLAGS = (
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
    )

    if lower == "diff":
        rc, raw = _run_git(resolved, ["diff", *_SAFE_DIFF_FLAGS, "--", "."])
        if rc != 0:
            return None
        filtered = _filter_diff_sections(
            raw, repo_root, resolved, sandbox_policy=sandbox_policy, can_read_file=can_read_file
        )
        if not filtered.strip():
            return {"ref": "diff", "content": "(no unstaged working-tree changes)", "truncated": False}
        body, truncated = _truncate_text(filtered, max_lines=max_lines, max_chars=max_chars)
        return {"ref": "diff", "content": body, "truncated": truncated}

    if lower == "staged":
        rc, raw = _run_git(resolved, ["diff", "--cached", *_SAFE_DIFF_FLAGS, "--", "."])
        if rc != 0:
            return None
        filtered = _filter_diff_sections(
            raw, repo_root, resolved, sandbox_policy=sandbox_policy, can_read_file=can_read_file
        )
        if not filtered.strip():
            return {"ref": "staged", "content": "(no staged changes)", "truncated": False}
        body, truncated = _truncate_text(filtered, max_lines=max_lines, max_chars=max_chars)
        return {"ref": "staged", "content": body, "truncated": truncated}

    if lower == "log":
        rc, raw = _run_git(
            resolved,
            ["log", f"-n{MAX_GIT_LOG_COMMITS}", "--oneline", "--no-decorate", "--", "."],
        )
        if rc != 0:
            return None
        if not raw.strip():
            return {"ref": "log", "content": "(no commits)", "truncated": False}
        sanitized_log = _redact_secret_lines(raw.strip(), preserve_sha=True)
        body, truncated = _truncate_text(sanitized_log, max_lines=max_lines, max_chars=max_chars)
        return {"ref": "log", "content": body, "truncated": truncated}

    # Arbitrary ref or revision range: strict validation against option/pathspec injection.
    if not is_valid_git_ref(clean):
        return None

    if ".." in clean:
        rc, raw = _run_git(resolved, ["diff", *_SAFE_DIFF_FLAGS, clean, "--", "."])
        if rc != 0:
            return None
        filtered = _filter_diff_sections(
            raw, repo_root, resolved, sandbox_policy=sandbox_policy, can_read_file=can_read_file
        )
        if not filtered.strip():
            return {"ref": clean, "content": f"(no diff for range {clean})", "truncated": False}
        body, truncated = _truncate_text(filtered, max_lines=max_lines, max_chars=max_chars)
        return {"ref": clean, "content": body, "truncated": truncated}

    # Verify ref resolves to a commit before inspecting it.
    rc_v, _ = _run_git(resolved, ["rev-parse", "--verify", "--quiet", f"{clean}^{{commit}}"], timeout=2.0)
    if rc_v != 0:
        return None

    rc_d, raw_diff = _run_git(resolved, ["diff", *_SAFE_DIFF_FLAGS, clean, "--", "."])
    if rc_d == 0 and raw_diff.strip():
        filtered = _filter_diff_sections(
            raw_diff, repo_root, resolved, sandbox_policy=sandbox_policy, can_read_file=can_read_file
        )
        if filtered.strip():
            body, truncated = _truncate_text(filtered, max_lines=max_lines, max_chars=max_chars)
            return {"ref": clean, "content": body, "truncated": truncated}

    # Fetch commit metadata and patch separately so:
    # 1. merge commits use `-m --first-parent` (standard `diff --git` sections, never `diff --cc`);
    # 2. commit messages containing literal `diff --git ` can never spoof patch section splitting;
    # 3. `-- .` scopes both header and patch to `workspace_root` (no sibling subdir leaks);
    # 4. metadata headers are scrubbed for secrets without leaking denied filenames via `--stat`.
    rc_h, raw_header = _run_git(
        resolved,
        ["show", "--no-patch", "-m", "--first-parent", "--format=medium", "--no-color", clean, "--", "."],
    )
    if rc_h != 0:
        return None
    rc_p, raw_patch = _run_git(
        resolved,
        ["show", "--format=", "--patch", "-m", "--first-parent", *_SAFE_DIFF_FLAGS, clean, "--", "."],
    )
    if rc_p != 0:
        return None
    safe_header = _redact_secret_lines(raw_header.strip(), preserve_sha=False)
    filtered_patch = _filter_diff_sections(
        raw_patch, repo_root, resolved, sandbox_policy=sandbox_policy, can_read_file=can_read_file
    )
    combined = f"{safe_header}\n\n{filtered_patch}".strip() if filtered_patch.strip() else safe_header
    if not combined:
        return {"ref": clean, "content": f"(no changes in workspace for {clean})", "truncated": False}
    body, truncated = _truncate_text(combined, max_lines=max_lines, max_chars=max_chars)
    return {"ref": clean, "content": body, "truncated": truncated}


# ---------------------------------------------------------------------------
# @agent autocomplete & read-only delegation hint resolution
# ---------------------------------------------------------------------------


def _available_agents():
    """Return delegatable saved + markdown-imported + built-in specialist specs without mutating registry."""
    from openprogram.runtime.agent_registry import delegation
    from openprogram.runtime.agent_registry.builtin_agents import (
        BUILTIN_IDS,
        SPECIALIST_PRESETS,
        specialist_preset_spec,
    )

    specs = [spec for spec in delegation.delegatable() if delegation.delegation_enabled(spec)]
    by_id = {spec.id: spec for spec in specs}
    for preset_id, preset in SPECIALIST_PRESETS.items():
        if preset_id not in by_id:
            spec = specialist_preset_spec(preset)
            specs.append(spec)
            by_id[preset_id] = spec
    return specs, set(BUILTIN_IDS)


def list_agent_mentions(query: str = "", *, limit: int = 12) -> list[dict[str, Any]]:
    """Read-only autocomplete list of built-in (``explorer``, ``verifier``) and user agents."""
    from openprogram.runtime.agent_registry import delegation
    from openprogram.runtime.agent_registry.builtin_agents import SPECIALIST_PRESET_IDS

    specs, builtin_ids = _available_agents()
    q = str(query or "").strip().casefold()
    capped = max(1, min(int(limit), 50))

    def _matches(spec) -> bool:
        if not q:
            return True
        return (
            q in spec.id.casefold()
            or q in (spec.name or "").casefold()
            or q in (spec.description or "").casefold()
        )

    def _rank(spec) -> tuple[int, int, str]:
        id_low = spec.id.casefold()
        name_low = (spec.name or "").casefold()
        if q:
            if id_low == q or name_low == q:
                match_tier = 0
            elif id_low.startswith(q) or name_low.startswith(q):
                match_tier = 1
            else:
                match_tier = 2
        else:
            match_tier = 0
        if spec.id in SPECIALIST_PRESET_IDS:
            group_tier = 0
        elif spec.id not in builtin_ids:
            group_tier = 1
        else:
            group_tier = 2
        return (match_tier, group_tier, spec.id)

    matched = sorted((s for s in specs if _matches(s)), key=_rank)[:capped]
    out: list[dict[str, Any]] = []
    for spec in matched:
        is_md = spec.id.startswith("md:")
        is_builtin = spec.id in builtin_ids
        out.append({
            "id": spec.id,
            "name": spec.name or spec.id,
            "description": " ".join(str(spec.description or "").split())[:MAX_AGENT_DESC_CHARS],
            "builtin": is_builtin,
            "read_only": not delegation.writes_files(spec),
            "source": "markdown" if is_md else ("builtin" if is_builtin else "user"),
        })
    return out


def resolve_agent_mention(ref: str) -> dict[str, Any] | None:
    """Resolve ``@agent:<ref>`` without mutating the global agent registry."""
    from openprogram.runtime.agent_registry import delegation
    from openprogram.runtime.agent_registry.builtin_agents import (
        BUILTIN_IDS,
        SPECIALIST_PRESET_IDS,
        specialist_preset,
        specialist_preset_spec,
    )

    needle = str(ref or "").strip()
    if not needle:
        return None
    specs, _ = _available_agents()
    spec = delegation.find(needle, specs=specs)
    if spec is None:
        preset = specialist_preset(needle)
        if preset is not None:
            spec = specialist_preset_spec(preset)
    if spec is None or not delegation.delegation_enabled(spec):
        return None

    tools_cfg = spec.tools or {}
    mode = str(tools_cfg.get("mode") or "automatic")
    allowed = [str(t) for t in (tools_cfg.get("allowed") or ())][:MAX_AGENT_TOOLS_SHOWN]
    read_only = not delegation.writes_files(spec)
    is_preset = spec.id in SPECIALIST_PRESET_IDS
    desc = " ".join(str(spec.description or "").split())[:MAX_AGENT_DESC_CHARS]
    invocation = f'agent(preset="{spec.id}", ...)' if is_preset else f'agent(agent="{spec.id}", ...)'
    lines = [
        f"User explicitly mentioned Agent `{spec.name}` (id=`{spec.id}`).",
    ]
    if desc:
        lines.append(f"Role: {desc}")
    if read_only:
        lines.append("Scope: read-only specialist (does not edit files).")
    if mode == "selected" and allowed:
        lines.append(f"Tools: {', '.join(allowed)}")
    lines.append(
        f"Delegation hint: delegate the requested work to this agent via `{invocation}` "
        "when sub-agent delegation is available, or follow its specialist focus directly."
    )
    return {
        "id": spec.id,
        "name": spec.name or spec.id,
        "description": desc,
        "builtin": spec.id in BUILTIN_IDS,
        "read_only": read_only,
        "preset": spec.id if is_preset else "",
        "hint": "\n".join(lines),
    }


# ---------------------------------------------------------------------------
# Turn-time context assembly (stored in turn_context attachment, cache-safe)
# ---------------------------------------------------------------------------


def _esc_attr(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _safe_body(text: str) -> str:
    """Prevent embedded closing XML tags from breaking out of the wrapper."""
    out = str(text)
    for tag in ("mentioned-context", "symbol-mention", "git-mention", "agent-mention"):
        out = out.replace(f"</{tag}>", f"&lt;/{tag}&gt;")
    return out


def _turn_workspace_root(req: Any, session: dict[str, Any]) -> Path | None:
    """Resolve the turn's authorized workspace directory (same rules as code prefetch)."""
    from openprogram.runtime.conversation.session_settings.workdir import project_workdir_for
    from openprogram.runtime.conversation.turn_runtime.turn_context import worktree_for_turn
    from openprogram.state.store.project.project_store import DEFAULT_PROJECT_ID, project_for_session
    from openprogram.state.worktree.context import current_worktree_path

    project_id = session.get("project_id")
    if not project_id or project_id == DEFAULT_PROJECT_ID:
        return None
    project = project_for_session(req.session_id)
    if project is None or project.id != project_id:
        return None
    directory = project_workdir_for(req.session_id)
    if directory is None:
        return None
    tree = worktree_for_turn(req)
    if tree is not None and tree.parent_session != req.session_id:
        return None
    root = Path(tree.worktree_path if tree else directory).resolve()
    bound = current_worktree_path()
    if bound is not None and Path(bound).resolve() != root:
        return None
    return root if root.is_dir() else None


def _turn_reader_gate(req: Any, root: Path):
    """Return ``(can_read_file, allowed)`` matching ``_prefetch_code_context`` read permissions."""
    from openprogram.models.providers.types import ToolCall
    from openprogram.runtime.conversation.model_tools import (
        apply_turn_tool_filters,
        load_agent_profile,
        resolve_tools,
    )
    from openprogram.runtime.tool_calls import limits

    profile = req.profile_snapshot if req.profile_snapshot is not None else load_agent_profile(req.agent_id)
    tools = resolve_tools(profile, req.tools_override, source=req.source)
    tools = apply_turn_tool_filters(tools, req, source=req.source)
    reader = next((tool for tool in tools or () if tool.name == "read"), None)
    call = ToolCall(id="rich-mention-read", name="read")
    if reader is None or not limits.leaves_read_uncounted(reader, call):
        return None, False
    probe = {"file_path": str(root)}
    if (
        not limits.reads_only(reader, probe)
        or limits.wants_approval(reader, probe)
        or limits.refused_unasked(reader, req, call.id, probe) is not None
    ):
        return None, False

    def _can_read(abs_p: Path, rel: str) -> bool:
        args = {"file_path": str(abs_p)}
        if (
            not limits.reads_only(reader, args)
            or limits.wants_approval(reader, args)
            or limits.refused_unasked(reader, req, call.id, args) is not None
            or limits.refused_unasked(reader, req, call.id, {"file_path": rel}) is not None
        ):
            return False
        return True

    return _can_read, True


def resolve_rich_mentions(
    text: str,
    *,
    req: Any,
    session: dict[str, Any],
    db: Any,
    max_total_chars: int = MAX_TOTAL_CONTEXT_CHARS,
) -> str:
    """Resolve rich ``@`` mentions in *text* into a bounded ``<mentioned-context>`` block.

    Stored once on the turn's user node in ``turn_context`` so replay sends
    identical bytes and provider prompt prefix caches stay intact.
    """
    mentions = parse_rich_mentions(text)
    if not mentions:
        return ""

    from openprogram.state.authority import normalize_authority

    if normalize_authority(req).get("authority_tier") != "owner":
        return ""

    needs_workspace = any(m.kind in ("symbol", "git") for m in mentions)
    root: Path | None = None
    sandbox_policy: Any = None
    can_read_file: Any = None
    read_allowed = False

    if needs_workspace:
        root = _turn_workspace_root(req, session)
        if root is not None:
            from openprogram.host import sandbox
            from openprogram.runtime.conversation.turn_runtime.turn_context import sandbox_override_for_turn

            override = sandbox_override_for_turn(req, db)
            sandbox_policy = sandbox.resolve_policy(session_enabled=override) or sandbox.SandboxPolicy()
            can_read_file, read_allowed = _turn_reader_gate(req, root)

    blocks: list[str] = []
    used_chars = len("<mentioned-context>\n\n</mentioned-context>")
    budget = max(512, int(max_total_chars))

    for mention in mentions:
        block = ""
        if mention.kind == "symbol":
            if root is None or not read_allowed:
                continue
            resolved = resolve_symbol_mention(
                mention.value,
                root,
                sandbox_policy=sandbox_policy,
                can_read_file=can_read_file,
                schedule_warmup=True,
            )
            if resolved is None:
                continue
            sig_attr = f' signature="{_esc_attr(resolved["signature"])}"' if resolved.get("signature") else ""
            block = (
                f'<symbol-mention ref="{_esc_attr(mention.value)}" '
                f'name="{_esc_attr(resolved["qualname"])}" '
                f'kind="{_esc_attr(resolved["kind"])}" '
                f'file="{_esc_attr(resolved["file"])}" '
                f'lines="{resolved["line"]}-{resolved["end_line"]}"{sig_attr}>\n'
                f'{_safe_body(resolved["snippet"])}\n'
                "</symbol-mention>"
            )
        elif mention.kind == "git":
            if root is None or not read_allowed:
                continue
            resolved = resolve_git_mention(
                mention.value,
                root,
                sandbox_policy=sandbox_policy,
                can_read_file=can_read_file,
            )
            if resolved is None:
                continue
            block = (
                f'<git-mention ref="{_esc_attr(resolved["ref"])}">\n'
                f'{_safe_body(resolved["content"])}\n'
                "</git-mention>"
            )
        elif mention.kind == "agent":
            resolved = resolve_agent_mention(mention.value)
            if resolved is None:
                continue
            preset_attr = f' preset="{_esc_attr(resolved["preset"])}"' if resolved.get("preset") else ""
            block = (
                f'<agent-mention id="{_esc_attr(resolved["id"])}" '
                f'name="{_esc_attr(resolved["name"])}" '
                f'read_only="{str(bool(resolved["read_only"])).lower()}"{preset_attr}>\n'
                f'{_safe_body(resolved["hint"])}\n'
                "</agent-mention>"
            )

        if not block:
            continue
        remaining = budget - used_chars
        if remaining <= 64:
            break
        if len(block) > remaining:
            if blocks:
                break
            block = block[: max(64, remaining - 24)] + "\n... [truncated]"
        blocks.append(block)
        used_chars += len(block) + 2

    if not blocks:
        return ""
    return "<mentioned-context>\n" + "\n\n".join(blocks) + "\n</mentioned-context>"


__all__ = [
    "MAX_GIT_CHARS",
    "MAX_GIT_LINES",
    "MAX_RICH_MENTIONS",
    "MAX_SYMBOL_CHARS",
    "MAX_SYMBOL_LINES",
    "MAX_TOTAL_CONTEXT_CHARS",
    "ParsedRichMention",
    "is_path_read_allowed",
    "is_valid_git_ref",
    "list_agent_mentions",
    "list_git_mentions",
    "may_contain_rich_mentions",
    "parse_rich_mentions",
    "resolve_agent_mention",
    "resolve_git_mention",
    "resolve_rich_mentions",
    "resolve_symbol_mention",
    "search_symbol_mentions",
]
