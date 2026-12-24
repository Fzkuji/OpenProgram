"""grep function — ripgrep-powered content search (falls back to Python re where rg cannot run)."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
from collections.abc import Callable, Generator, Iterable, Iterator
from functools import cache
from itertools import chain, islice
from typing import BinaryIO

from openprogram.host._platform.filesystem import (
    deep_directory, exceeds_max_path, filesystem_path, is_directory_link, past_max_path, plain_path,
    resolved_path,
)
from openprogram.host._platform.ripgrep import ripgrep
from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles
from openprogram.state.files.text_encoding import (
    UndecodableText, code_page, decoded, file_text, reads_simplified_chinese, same_page, wide_encoding,
)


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
_MAX_NAMED_LARGE_FILES = 20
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


_RG_TIMEOUT_SECONDS = 60
_DEFAULT_HEAD_LIMIT = 500
_MAX_ENCODING_CHECK_BYTES = 64 * 1024 * 1024
#: rg's names for the East Asian code pages; it calls a single-byte one ``windows-1252``.
_RG_CODE_PAGES = {"cp932": "shift_jis", "cp936": "gbk", "cp949": "euc-kr", "cp950": "big5"}
#: What in a regex can match a character outside ASCII: ``.``, a class such as ``\w``, a negated set.
_CROSSES_NON_ASCII_RE = re.compile(r"\.|\\[a-zA-Z]|\[\^")
#: For rg: bytes that are no UTF-8, a character cut short or one that starts in its middle.
_NOT_UTF8 = (
    r"(?-u)[\xC0\xC1\xF5-\xFF]|(?:^|[\x00-\x7F])[\x80-\xBF]|[\xC2-\xF4](?:[^\x80-\xBF]|$)"
    r"|[\xE0-\xF4][\x80-\xBF](?:[^\x80-\xBF]|$)|[\xF0-\xF4][\x80-\xBF]{2}(?:[^\x80-\xBF]|$)"
    r"|[\xC2-\xDF][\x80-\xBF]{2}|[\xE0-\xEF][\x80-\xBF]{3}|[\xF0-\xF4][\x80-\xBF]{4}"
)
_RG_CONTEXT_LINE_RE = re.compile(rb"\d+-")
# rg says this about a binary file on a line without the NUL that ends a path.
_RG_BINARY_NOTE_RE = re.compile(
    rb": (?:binary file matches|WARNING: stopped searching binary file after match) \(found .*\)$")


def _normalize_rg_glob(glob_pat: str) -> str:
    neg = glob_pat.startswith("!")
    body = (glob_pat[1:] if neg else glob_pat).replace("\\", "/")
    while body.startswith("./"):
        body = body[2:]
    body = body.lstrip("/")
    return f"!{body}" if neg else body


def _rg_records(stream: BinaryIO, end: bytes) -> Iterator[bytes]:
    """The records of rg's output as they arrive, so a search can stop early."""
    rest = b""
    while chunk := stream.read1(65536):
        *records, rest = (rest + chunk).split(end)
        yield from records
    if rest:
        yield rest


def _split_rg_record(record: bytes, output_mode: str) -> tuple[bytes, bytes] | None:
    """``(path, what follows it on the line)``, or ``None`` for a path that goes on."""
    if output_mode == "files_with_matches":
        return record, b""
    path, nul, rest = record.partition(b"\0")
    if nul:
        context = output_mode == "content" and _RG_CONTEXT_LINE_RE.match(rest)
        return path, (b"-" if context else b":") + rest
    note = _RG_BINARY_NOTE_RE.search(record)
    if note is not None:
        return record[:note.start()], record[note.start():]
    if output_mode == "count" and record.isdigit():
        return b"", record  # On one file, ``-c`` prints the number alone.
    return None


def _rg_lines(
    records: Iterable[bytes], output_mode: str, base_dir: str = "",
    denied: Callable[[str], bool] | None = None,
    encoding_of: Callable[[str], str | None] = lambda path: None, wanted: Callable[[str], bool] | None = None,
) -> Iterator[str]:
    """The result lines for the records of ``rg --null``.

    ``--null`` marks where a path ends, so one that itself looks like
    ``name:12:`` is still read whole. Relative paths are joined to
    ``base_dir``. Files the read policy denies are left out: rg runs
    in-process here (no OS sandbox wraps it), so the policy has no other seam.
    So are those not ``wanted``. ``encoding_of`` says what the lines of a file
    are decoded with, ``None`` for UTF-8.
    """
    held = b""  # The start of a path that contains a line break.
    started = separator = False
    last: bytes | None = None
    shown, hidden = "", False
    for record in records:
        if record == b"--" and not held:
            separator = started  # Printed only between two groups that are.
            continue
        found = _split_rg_record(held + record, output_mode)
        if found is None:
            held += record + b"\n"
            continue
        held = b""
        raw, rest = found
        if raw != last:
            last = raw
            path = os.path.normpath(os.path.join(base_dir, raw.decode("utf-8", "surrogateescape"))) if raw else ""
            hidden = bool(raw and denied is not None and denied(past_max_path(path))
                          or wanted is not None and not wanted(path))
            shown = path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        if hidden:
            continue
        if separator:
            yield "--"
        started, separator = True, False
        rest = rest.removesuffix(b"\r")
        yield shown + rest.decode("utf-8" if rest.isascii() else encoding_of(path) or "utf-8", "replace")


def _legacy_encoding(path: str) -> str | None:
    """The encoding of a file that is neither UTF-8 nor has a byte order mark, where it is known."""
    native = filesystem_path(path)
    try:
        if os.path.getsize(native) > _MAX_ENCODING_CHECK_BYTES:
            return None
        with open(native, "rb") as stream:
            file = file_text(stream.read())
    except (OSError, UndecodableText):
        return None
    return None if file.mark or file.encoding == "utf-8" else file.encoding


def _rg_encodings(pattern: str, fixed_strings: bool) -> list[tuple[str, str]]:
    """The legacy encodings whose files need a search of their own, each with rg's name for it:
    the system's code page, and GB18030 where its texts are recognized without being that page.

    rg reads every file as UTF-8, where a character of the code page is some
    invalid bytes: nothing in a pattern matches them. A pattern that matches
    ASCII alone finds the same lines either way.
    """
    page = code_page()
    if page is None or pattern.isascii() and (fixed_strings or not _CROSSES_NON_ASCII_RE.search(pattern)):
        return []
    known = _RG_CODE_PAGES.get(page) or (f"windows-{page[2:]}" if re.fullmatch(r"cp(125\d|874)", page) else None)
    encodings = [(page, known)] if known else []
    if page != "cp936" and reads_simplified_chinese():
        encodings.append(("gb18030", "gb18030"))
    return encodings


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


def _page(rows: Iterable[str], *, offset: int, head_limit: int | None) -> str:
    """The asked lines of ``rows``, read no further than needed to know whether more follow."""
    start = max(0, int(offset))
    cap = _DEFAULT_HEAD_LIMIT if head_limit is None else max(1, int(head_limit))
    paged = list(islice(rows, start, start + cap + 1))
    if not paged:
        return "No matches"
    if len(paged) <= cap:
        return "\n".join(paged)
    # The first page takes files in the order rg's threads finish them, so
    # only a later page, which is sorted, can say where the next one starts.
    onward = f", or continue with offset={start + cap}" if start else ""
    note = f"[More results follow these {cap} lines; narrow pattern, path, glob or file_type{onward}.]"
    return "\n".join([*paged[:cap], note])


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
    program = [ripgrep() or "rg", "--no-heading", "--color=never", "--null"]
    filters = ["-t", file_type] if file_type else []
    cmd = list(program)
    if case_insensitive:
        cmd.append("-i")
    if fixed_strings:
        cmd.append("-F")
    if multiline:
        cmd.extend(["-U", "--multiline-dotall"])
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
            filters.extend(["--glob", norm_glob])
    is_dir = os.path.isdir(filesystem_path(path))
    cmd.extend(filters)
    if offset > 0:
        cmd.extend(["--sort", "path"])  # Pages of a search must follow one order.
    from ._read_denier import read_denier

    denied = read_denier()
    legacy = cache(lambda found: _legacy_encoding(found or path))
    problems: list[tuple[int | None, str]] = []

    target, folder = ("." if is_dir else path), (path if is_dir else None)

    def search(options: list[str], wanted: Callable[[str], bool] | None = None) -> Generator[str, None, None]:
        return _rg_search(
            [*cmd, *options, "--", pattern, target], folder, output_mode,
            lambda records: _rg_lines(records, output_mode, path if is_dir else "", denied,
                                      lambda found: None if options else legacy(found), wanted),
            problems,
        )

    # Each file is shown by one run alone: the one for its encoding, else the first.
    encodings = _rg_encodings(pattern, fixed_strings)
    # rg tells the files that are not UTF-8 faster than reading each file it finds.
    not_utf8 = frozenset(_rg_search(
        [*program, *filters, "-l", "--", _NOT_UTF8, target], folder, "files_with_matches",
        lambda records: _rg_lines(records, "files_with_matches", path if is_dir else ""), [],
    )) if encodings else frozenset()
    if not not_utf8:
        encodings = []
    run_of = cache(lambda found: next(
        (label for own, label in encodings if (found or os.path.normpath(path)) in not_utf8
         and (known := legacy(found)) and same_page(known, own)), None))
    searches = [search([], (lambda found: run_of(found) is None) if encodings else None)]
    searches += [search(["--encoding", label], lambda found, label=label: run_of(found) == label)
                 for _own, label in encodings]
    try:
        out = _page(chain.from_iterable(searches), offset=offset, head_limit=head_limit)
    finally:
        for rows in searches:
            rows.close()  # The page may be full; what rg still finds is not needed.
    if not problems:
        return out
    code, said = problems[0]
    if code == 2 and out != "No matches":
        # rg also ends with 2 when it read every file but one, which another
        # program has locked or the account may not open.
        return f"{out}\n[Some files could not be searched, the first: {said.partition(chr(10))[0].strip()}]"
    return f"Error: {said}" if code is None else f"Error: rg exited {code}: {said}"


def _rg_search(
    cmd: list[str], cwd: str | None, output_mode: str,
    lines: Callable[[Iterator[bytes]], Iterator[str]], problems: list[tuple[int | None, str]],
) -> Generator[str, None, None]:
    """The result lines of one run of rg, which ends when they are read no further.

    ``problems`` gets the exit code, ``None`` for a timeout, and what rg said.
    """
    timed_out = threading.Event()
    with (
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
        ) as proc,
    ):
        def stop() -> None:
            timed_out.set()
            proc.kill()

        # A search without matches prints nothing, so no read would time out.
        timer = threading.Timer(_RG_TIMEOUT_SECONDS, stop)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None
            yield from lines(_rg_records(proc.stdout, b"\0" if output_mode == "files_with_matches" else b"\n"))
            proc.wait()
        finally:
            timer.cancel()
            timer.join()
            proc.kill()
        if timed_out.is_set():
            problems.append((None, f"rg timed out after {_RG_TIMEOUT_SECONDS}s; "
                                   "narrow `path` or add `glob`/`file_type`."))
        elif proc.returncode not in (0, 1):
            errors.seek(0)
            problems.append((proc.returncode, errors.read().decode("utf-8", "replace").strip()))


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

    from ._ignore_files import IgnoreFiles
    from ._read_denier import read_denier
    denied = read_denier()

    if os.path.isfile(filesystem_path(path)):
        bname = os.path.basename(path)
        keep = _matches_file_type(bname, file_type) and (
            glob_matcher is None or glob_matcher(bname, bname)
        )
        candidates = [path] if keep else []
    else:
        candidates = []
        root_real = resolved_path(path)
        # The prefix a deep walk needs on Windows is not part of the answer.
        walked = str(deep_directory(path)) if os.name == "nt" else path
        ignore_files = IgnoreFiles(walked)
        named = glob_matcher is not None and not (glob or "").startswith("!")
        for root, dirs, files in os.walk(walked):
            followed, kept = ignore_files.keep(root, dirs, files)
            if not named:  # rg searches an ignored file that ``glob`` names, in a folder that is not ignored.
                files = kept
            dirs[:] = [
                d for d in followed
                if d not in _SKIP_DIRS and not is_directory_link(os.path.join(root, d))
            ]
            rel_dir = os.path.relpath(root, walked)
            for f in files:
                fp = os.path.join(root, f)
                rel_posix = f if rel_dir == "." else f"{rel_dir.replace(os.sep, '/')}/{f}"
                if glob_matcher is not None and not glob_matcher(rel_posix, f):
                    continue
                if not _matches_file_type(f, file_type):
                    continue
                if os.path.islink(fp):
                    try:
                        if os.path.commonpath([root_real, resolved_path(fp)]) != root_real:
                            continue
                    except ValueError:
                        continue
                candidates.append(plain_path(fp))
    if denied is not None:
        candidates = [fp for fp in candidates if not denied(past_max_path(fp))]

    b_ctx = max(0, int(before_context if before_context is not None else (context_lines or 0)))
    a_ctx = max(0, int(after_context if after_context is not None else (context_lines or 0)))

    too_large: list[str] = []
    wanted = max(0, int(offset)) + (_DEFAULT_HEAD_LIMIT if head_limit is None else max(1, int(head_limit)))
    for fp in candidates:
        if len(content_lines if output_mode == "content" else files_with_matches) > wanted:
            break  # Enough for the page, and to say that more follow.
        try:
            native = filesystem_path(fp)
            with open(native, "rb") as bf:
                head = bf.read(4096)
                wide = wide_encoding(head)
                if b"\0" in head and wide is None:
                    continue
                if os.path.getsize(native) > _MAX_FALLBACK_FILE_BYTES:
                    too_large.append(fp)
                    continue
                raw = head + bf.read()
            text = file_text(raw).text
        except UndecodableText:
            text = decoded(raw)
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
    else:
        rows = content_lines if output_mode == "content" else files_with_matches
    out = _page(rows, offset=offset, head_limit=head_limit)
    if too_large:
        more = len(too_large) - _MAX_NAMED_LARGE_FILES
        named_files = ", ".join(too_large[:_MAX_NAMED_LARGE_FILES]) + (f" and {more} more" if more > 0 else "")
        out += f"\n[Not searched, larger than {_MAX_FALLBACK_FILE_BYTES // 1024 ** 2} MB: {named_files}]"
    return out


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
    if not os.path.exists(filesystem_path(root)):
        return f"Error: path not found: {root}"
    from openprogram.host.sandbox import validate_read_path
    violation = validate_read_path(past_max_path(root))
    if violation:
        from openprogram.runtime.permissions import refusal
        raise refusal.sandbox("grep", violation)
    options = dict(
        file_type=file_type, context_lines=context_lines, before_context=before_context,
        after_context=after_context, multiline=multiline, fixed_strings=fixed_strings,
        head_limit=head_limit, offset=offset,
    )
    out = None
    # Windows starts no program in a folder whose path needs the prefix.
    if ripgrep() and not (exceeds_max_path(root) and os.path.isdir(filesystem_path(root))):
        try:
            out = _run_rg(pattern, root, glob, output_mode, case_insensitive, **options)
        except OSError:  # The system does not start this program, as when a policy blocks it.
            out = None
    if out is None:
        out = _run_python_fallback(pattern, root, glob, output_mode, case_insensitive, **options)
    return f"{outside_warning}\n{out}" if outside_warning else out


# Only this implementation reads without effect: a replacement under the same
# name is not let through as an inspection (``permissions.recovery``).
tool_profiles.register(grep.name, tool_profiles.ToolProfile(
    inspects=lambda tool: getattr(tool, "execute", None) is grep.execute,
))
