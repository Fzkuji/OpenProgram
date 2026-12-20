"""grep function — ripgrep-powered content search (falls back to Python re if rg missing)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess

from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles


_DESCRIPTION = (
    "Search file contents for a regular expression or fixed string. Uses ripgrep when "
    "available, falls back to a pruned Python regex walker otherwise.\n"
    "\n"
    "- Pattern is a standard regex (or literal substring with `fixed_strings=true`).\n"
    "- `path` defaults to cwd; absolute paths recommended.\n"
    "- Output modes: `files_with_matches` (default), `content`, `count`.\n"
    "- Supports `file_type`, `context_lines`/`before_context`/`after_context`, "
    "`multiline`, `head_limit`, and `offset` pagination.\n"
    "- Use `glob` for pure filename matching."
)

_SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "target",
    ".next",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
})
_MAX_FALLBACK_FILE_BYTES = 2 * 1024 * 1024
_FILE_TYPE_EXTS: dict[str, tuple[str, ...]] = {
    "py": (".py", ".pyi"),
    "python": (".py", ".pyi"),
    "ts": (".ts", ".tsx", ".mts", ".cts"),
    "tsx": (".tsx",),
    "js": (".js", ".jsx", ".mjs", ".cjs"),
    "jsx": (".jsx",),
    "rust": (".rs",),
    "rs": (".rs",),
    "go": (".go",),
    "java": (".java",),
    "kotlin": (".kt", ".kts"),
    "swift": (".swift",),
    "c": (".c", ".h"),
    "cpp": (".cc", ".cpp", ".cxx", ".hpp", ".hh", ".h"),
    "cs": (".cs",),
    "rb": (".rb",),
    "php": (".php",),
    "sh": (".sh", ".bash", ".zsh"),
    "yaml": (".yml", ".yaml"),
    "json": (".json", ".jsonl"),
    "toml": (".toml",),
    "md": (".md", ".mdx"),
    "markdown": (".md", ".mdx"),
    "html": (".html", ".htm"),
    "css": (".css", ".scss", ".less"),
    "sql": (".sql",),
}


_RG_CONTENT_SEP_RE = re.compile(r"([:-])(\d+)\1")
_RG_COUNT_SEP_RE = re.compile(r":(\d+)$")


def _normalize_rg_glob(glob_pat: str) -> str:
    neg = glob_pat.startswith("!")
    body = (glob_pat[1:] if neg else glob_pat).replace("\\", "/")
    while body.startswith("./"):
        body = body[2:]
    body = body.lstrip("/")
    return f"!{body}" if neg else body


def _restore_rg_dir_lines(raw_stdout: str, base_dir: str, output_mode: str) -> str:
    """Resolve relative paths emitted by `rg` running with `cwd=base_dir` back to absolute paths."""
    if not raw_stdout:
        return ""
    restored: list[str] = []
    for line in raw_stdout.split("\n"):
        if not line or line == "--":
            restored.append(line)
            continue
        trimmed = line[2:] if line.startswith(("./", ".\\")) else line
        if os.path.isabs(trimmed):
            restored.append(line)
            continue
        if output_mode == "files_with_matches":
            restored.append(os.path.normpath(os.path.join(base_dir, trimmed)))
            continue
        if output_mode == "count":
            m = _RG_COUNT_SEP_RE.search(trimmed)
            if m is not None:
                rel_file = trimmed[: m.start()]
                full = os.path.normpath(os.path.join(base_dir, rel_file))
                restored.append(f"{full}{trimmed[m.start():]}")
            else:
                restored.append(os.path.normpath(os.path.join(base_dir, trimmed)))
            continue
        # Content mode (`path:line:text` or `path-line-text`): prefer an existing file boundary.
        chosen_idx: int | None = None
        first_idx: int | None = None
        for m in _RG_CONTENT_SEP_RE.finditer(trimmed):
            if first_idx is None:
                first_idx = m.start()
            candidate = os.path.join(base_dir, trimmed[: m.start()])
            if os.path.exists(candidate) and not os.path.isdir(candidate):
                chosen_idx = m.start()
                break
        split_at = chosen_idx if chosen_idx is not None else first_idx
        if split_at is not None:
            full = os.path.normpath(os.path.join(base_dir, trimmed[:split_at]))
            restored.append(f"{full}{trimmed[split_at:]}")
        else:
            restored.append(line)
    return "\n".join(restored)


def _compile_fallback_glob(glob_pat: str | None):
    """Compile a basename or relative-path glob matcher (with optional `!` negation)."""
    if not glob_pat:
        return None
    neg = glob_pat.startswith("!")
    pat = (glob_pat[1:] if neg else glob_pat).replace("\\", "/").strip()
    while pat.startswith("./"):
        pat = pat[2:]
    pat = pat.lstrip("/")
    if not pat:
        return None
    from ._remote import _glob_regex

    has_slash = "/" in pat
    rx = _glob_regex(pat)

    def _matches(rel_posix: str, basename: str) -> bool:
        target = rel_posix if has_slash else basename
        matched = bool(rx.match(target))
        return (not matched) if neg else matched

    return _matches


def _paginate_lines(lines: list[str], *, offset: int, head_limit: int | None) -> list[str]:
    start = max(0, int(offset))
    cap = 500 if head_limit is None else max(1, int(head_limit))
    return lines[start : start + cap]


def _run_rg(
    pattern: str,
    path: str,
    glob: str | None,
    output_mode: str,
    case_insensitive: bool,
    *,
    file_type: str | None = None,
    context_lines: int | None = None,
    before_context: int | None = None,
    after_context: int | None = None,
    multiline: bool = False,
    fixed_strings: bool = False,
    head_limit: int | None = None,
    offset: int = 0,
) -> str:
    cmd = ["rg", "--no-heading", "--color=never"]
    if case_insensitive:
        cmd.append("-i")
    if fixed_strings:
        cmd.append("-F")
    if multiline:
        cmd.extend(["-U", "--multiline-dotall"])
    if file_type:
        cmd.extend(["-t", file_type])
    if output_mode == "files_with_matches":
        cmd.append("-l")
    elif output_mode == "count":
        cmd.append("-c")
    else:
        cmd.extend(["-n", "-H", "--max-columns", "500", "--max-columns-preview"])
        if before_context is not None:
            cmd.extend(["-B", str(max(0, int(before_context)))])
        if after_context is not None:
            cmd.extend(["-A", str(max(0, int(after_context)))])
        if context_lines is not None and before_context is None and after_context is None:
            cmd.extend(["-C", str(max(0, int(context_lines)))])
    if glob:
        norm_glob = _normalize_rg_glob(glob)
        if norm_glob and norm_glob != "!":
            cmd.extend(["--glob", norm_glob])
    is_dir = os.path.isdir(path)
    cmd.extend(["--", pattern, "." if is_dir else path])
    try:
        proc = subprocess.run(
            cmd,
            cwd=path if is_dir else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return "Error: rg timed out after 60s; narrow `path` or add `glob`/`file_type`."
    if proc.returncode not in (0, 1):
        return f"Error: rg exited {proc.returncode}: {proc.stderr.strip()}"
    raw_out = proc.stdout.rstrip("\n")
    if is_dir and raw_out:
        raw_out = _restore_rg_dir_lines(raw_out, path, output_mode)
    out = _drop_denied_lines(raw_out)
    if not out:
        return "No matches"
    paged = _paginate_lines(out.split("\n"), offset=offset, head_limit=head_limit)
    return "\n".join(paged) if paged else "No matches"


def _line_path(line: str) -> str:
    """The file path an rg output line starts with.

    ``-l`` emits bare path, ``-c`` emits ``path:count``, ``-n -H`` emits
    ``path:line:text``, and ``-A/-B/-C`` context lines emit ``path-line-text``.
    A path may itself contain colons or dashes, so walk delimiter positions
    from right to left and return the longest prefix that is an existing file.
    """
    if os.path.exists(line):
        return line
    for sep in (":", "-"):
        idx = len(line)
        while True:
            idx = line.rfind(sep, 0, idx)
            if idx < 0:
                break
            head = line[:idx]
            if os.path.exists(head):
                return head
    return line


def _drop_denied_lines(out: str) -> str:
    """Remove result lines naming a deny-read path. rg runs in-process
    here (no OS sandbox wraps it), so the policy has no other seam."""
    from ._read_denier import read_denier
    denied = read_denier()
    if denied is None or not out:
        return out
    kept: list[str] = []
    for line in out.split("\n"):
        if line == "--":
            if kept and kept[-1] != "--":
                kept.append(line)
            continue
        if not denied(_line_path(line)):
            kept.append(line)
    while kept and kept[-1] == "--":
        kept.pop()
    return "\n".join(kept)


def _matches_file_type(filename: str, file_type: str | None) -> bool:
    if not file_type:
        return True
    ft = file_type.strip().lower().lstrip(".")
    exts = _FILE_TYPE_EXTS.get(ft)
    if exts is None:
        return filename.lower().endswith(f".{ft}")
    low = filename.lower()
    return any(low.endswith(ext) for ext in exts)


def _run_python_fallback(
    pattern: str,
    path: str,
    glob: str | None,
    output_mode: str,
    case_insensitive: bool,
    *,
    file_type: str | None = None,
    context_lines: int | None = None,
    before_context: int | None = None,
    after_context: int | None = None,
    multiline: bool = False,
    fixed_strings: bool = False,
    head_limit: int | None = None,
    offset: int = 0,
) -> str:
    flags = re.IGNORECASE if case_insensitive else 0
    if multiline:
        flags |= re.MULTILINE | re.DOTALL
    pat = re.escape(pattern) if fixed_strings else pattern
    try:
        regex = re.compile(pat, flags)
    except re.error as e:
        return f"Error: invalid regex: {e}"

    glob_matcher = _compile_fallback_glob(glob)

    files_with_matches: list[str] = []
    content_lines: list[str] = []
    counts: dict[str, int] = {}

    from ._read_denier import read_denier
    denied = read_denier()

    if os.path.isfile(path):
        bname = os.path.basename(path)
        keep = _matches_file_type(bname, file_type) and (
            glob_matcher is None or glob_matcher(bname, bname)
        )
        candidates = [path] if keep else []
    else:
        candidates = []
        root_real = os.path.realpath(path)
        for root, dirs, files in os.walk(path):
            dirs[:] = [
                d for d in dirs
                if d not in _SKIP_DIRS and not os.path.islink(os.path.join(root, d))
            ]
            rel_dir = os.path.relpath(root, path)
            for f in files:
                fp = os.path.join(root, f)
                rel_posix = f if rel_dir == "." else f"{rel_dir.replace(os.sep, '/')}/{f}"
                if glob_matcher is not None and not glob_matcher(rel_posix, f):
                    continue
                if not _matches_file_type(f, file_type):
                    continue
                if os.path.islink(fp):
                    try:
                        if os.path.commonpath([root_real, os.path.realpath(fp)]) != root_real:
                            continue
                    except ValueError:
                        continue
                candidates.append(fp)
    if denied is not None:
        candidates = [fp for fp in candidates if not denied(fp)]

    b_ctx = max(0, int(before_context if before_context is not None else (context_lines or 0)))
    a_ctx = max(0, int(after_context if after_context is not None else (context_lines or 0)))

    for fp in candidates:
        try:
            if os.path.getsize(fp) > _MAX_FALLBACK_FILE_BYTES:
                continue
            with open(fp, "rb") as bf:
                head = bf.read(4096)
                if b"\0" in head:
                    continue
                raw = head + bf.read()
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            continue

        file_lines = text.splitlines()
        if multiline:
            matched_line_nums: set[int] = set()
            for m in regex.finditer(text):
                start_ln = text.count("\n", 0, m.start()) + 1
                end_ln = text.count("\n", 0, max(m.start(), m.end() - 1)) + 1
                for ln in range(start_ln, end_ln + 1):
                    matched_line_nums.add(ln)
            n = len(matched_line_nums)
        else:
            matched_line_nums = {
                i for i, line in enumerate(file_lines, 1) if regex.search(line)
            }
            n = len(matched_line_nums)

        if not n:
            continue
        files_with_matches.append(fp)
        counts[fp] = n
        if output_mode == "content":
            shown_lines: set[int] = set(matched_line_nums)
            for ln in matched_line_nums:
                lo = max(1, ln - b_ctx)
                hi = min(len(file_lines), ln + a_ctx)
                for ctx_ln in range(lo, hi + 1):
                    shown_lines.add(ctx_ln)
            for ln in sorted(shown_lines):
                delim = ":" if ln in matched_line_nums else "-"
                txt = file_lines[ln - 1]
                if len(txt) > 500:
                    txt = txt[:500] + "…"
                content_lines.append(f"{fp}{delim}{ln}{delim}{txt}")

    if output_mode == "count":
        rows = [f"{fp}:{n}" for fp, n in counts.items()]
        paged = _paginate_lines(rows, offset=offset, head_limit=head_limit)
        return "\n".join(paged) if paged else "No matches"
    if output_mode == "content":
        paged = _paginate_lines(content_lines, offset=offset, head_limit=head_limit)
        return "\n".join(paged) if paged else "No matches"
    paged = _paginate_lines(files_with_matches, offset=offset, head_limit=head_limit)
    return "\n".join(paged) if paged else "No matches"


@function(
    name="grep",
    accept_edits_safe=True,   # acceptEdits 档下自动放行（只读）
    description=_DESCRIPTION,
    max_result_weight=5_000,    # about Claude Code's 20,000-character grep cap
    toolset=["core", "research"],
    path_params={"path": "read"},
)
def grep(
    pattern: str,
    path: str | None = None,
    glob: str | None = None,
    output_mode: str = "files_with_matches",
    case_insensitive: bool = False,
    file_type: str | None = None,
    context_lines: int | None = None,
    before_context: int | None = None,
    after_context: int | None = None,
    multiline: bool = False,
    fixed_strings: bool = False,
    head_limit: int | None = None,
    offset: int = 0,
) -> str:
    """Search file contents for a regex or literal string.

    Args:
        pattern: Regex pattern (or literal text when fixed_strings=true).
        path: Directory or file to search. Defaults to cwd.
        glob: Optional glob filter (e.g. "*.py").
        output_mode: Output format: "files_with_matches", "content", or "count".
        case_insensitive: Case-insensitive match. Default false.
        file_type: Ripgrep file type filter (e.g. "py", "ts", "rust").
        context_lines: Lines of context before and after each match (content mode).
        before_context: Lines of context before each match (content mode).
        after_context: Lines of context after each match (content mode).
        multiline: Enable cross-line regex matching (`.` matches newlines).
        fixed_strings: Treat `pattern` as a literal string rather than regex.
        head_limit: Maximum result lines to return (default 500).
        offset: Number of leading result lines to skip before head_limit.
    """
    from ._remote import is_mesh_uri, mesh_grep, remote_target
    _remote_fs = remote_target()
    if _remote_fs is not None:
        from . import _remote
        return _remote.grep(
            _remote_fs,
            pattern,
            path,
            glob,
            output_mode,
            case_insensitive,
            file_type=file_type,
            context_lines=context_lines,
            before_context=before_context,
            after_context=after_context,
            multiline=multiline,
            fixed_strings=fixed_strings,
            head_limit=head_limit,
            offset=offset,
        )
    if is_mesh_uri(path):
        assert path is not None
        if multiline:
            return "Error: multiline search is not yet supported on mesh:// paths."
        eff_ctx = context_lines
        if eff_ctx is None and any(x is not None for x in (before_context, after_context)):
            eff_ctx = max(int(before_context or 0), int(after_context or 0))
        return mesh_grep(
            pattern,
            path,
            glob,
            output_mode,
            case_insensitive,
            file_type=file_type,
            fixed_strings=fixed_strings,
            context_lines=int(eff_ctx or 0),
            head_limit=head_limit,
            offset=offset,
        )
    from openprogram.state.worktree.path_resolve import resolve_root
    root, outside_warning = resolve_root(path)
    if not os.path.exists(root):
        return f"Error: path not found: {root}"
    from openprogram.host.sandbox import validate_read_path
    violation = validate_read_path(root)
    if violation:
        from openprogram.runtime.permissions import refusal
        raise refusal.sandbox("grep", violation)
    if shutil.which("rg"):
        out = _run_rg(
            pattern,
            root,
            glob,
            output_mode,
            case_insensitive,
            file_type=file_type,
            context_lines=context_lines,
            before_context=before_context,
            after_context=after_context,
            multiline=multiline,
            fixed_strings=fixed_strings,
            head_limit=head_limit,
            offset=offset,
        )
    else:
        out = _run_python_fallback(
            pattern,
            root,
            glob,
            output_mode,
            case_insensitive,
            file_type=file_type,
            context_lines=context_lines,
            before_context=before_context,
            after_context=after_context,
            multiline=multiline,
            fixed_strings=fixed_strings,
            head_limit=head_limit,
            offset=offset,
        )
    return f"{outside_warning}\n{out}" if outside_warning else out


# Only this implementation reads without effect: a replacement under the same
# name is not let through as an inspection (``permissions.recovery``).
tool_profiles.register(grep.name, tool_profiles.ToolProfile(
    inspects=lambda tool: getattr(tool, "execute", None) is grep.execute,
))
