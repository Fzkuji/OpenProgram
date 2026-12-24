"""grep function — ripgrep-powered content search (falls back to Python re where rg cannot run)."""

from __future__ import annotations

import codecs
import contextvars
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import nullcontext
from functools import cache
from itertools import chain, islice
from typing import BinaryIO, NamedTuple

from openprogram.host._platform.filesystem import exceeds_max_path, filesystem_path, past_max_path, plain_path
from openprogram.host._platform.ripgrep import ripgrep
from openprogram.host.cancellation import check_cancelled
from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles
from openprogram.state.files.search_scope import SearchScope, SearchTimeout
from openprogram.state.files.text_encoding import (
    NOT_UTF_8, UndecodableText, code_page, decoded, file_text, wide_encoding,
)


_DESCRIPTION = (
    "Search file contents for a regular expression or fixed string. Uses ripgrep when "
    "available, falls back to a pruned Python regex walker otherwise.\n"
    "\n"
    "- Pattern is a standard regex (or literal substring with `fixed_strings=true`).\n"
    "- `path` defaults to cwd; absolute paths recommended.\n"
    "- Searches the files `glob` lists, without ignored ones unless `include_ignored=true` "
    "or `path` names the file.\n"
    "- Output modes: `files_with_matches` (default), `content`, `count`.\n"
    "- Supports `file_type`, `context_lines`/`before_context`/`after_context`, "
    "`multiline`, `head_limit`, and `offset` pagination.\n"
    "- Use `glob` for pure filename matching."
)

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


_SEARCH_SECONDS = 60
_CANCEL_POLL_SECONDS = 0.2
_DEFAULT_HEAD_LIMIT = 500
_MAX_ENCODING_CHECK_BYTES = 64 * 1024 * 1024
_MAX_ARGUMENT_CHARACTERS = 20_000  # Windows takes 32,767 in one command line.
#: rg's names for the encodings Python calls otherwise. Others it knows by Python's name, or not at all.
_RG_ENCODINGS = {
    "cp932": "shift_jis", "shift_jis": "shift_jis", "euc_jp": "euc-jp", "iso2022_jp": "iso-2022-jp",
    "gbk": "gb18030", "cp936": "gb18030", "gb2312": "gb18030", "gb18030": "gb18030",
    "iso8859-1": "windows-1252", "iso8859-9": "windows-1254", "cp949": "euc-kr", "euc_kr": "euc-kr", "cp950": "big5", "big5": "big5",
    "koi8-r": "koi8-r", "koi8-u": "koi8-u", "cp866": "ibm866", "cp874": "windows-874", "mac-roman": "macintosh",
    **{f"cp{page}": f"windows-{page}" for page in range(1250, 1259)},
    **{f"iso8859-{part}": f"iso-8859-{part}" for part in (*range(2, 9), 10, 13, 14, 15, 16)},
}
#: What in a regex can match a character outside ASCII: ``.``, a class such as ``\w``, a negated set.
_CROSSES_NON_ASCII_RE = re.compile(r"\.|\\[a-zA-Z]|\[\^")
_RG_CONTEXT_LINE_RE = re.compile(rb"\d+-")
_FILE_PROBLEM_RE = re.compile(r"\(os error \d+\)$")
#: How the notes begin that say why files were left out.
_STOPPED = "The search stopped after"
_UNREADABLE = "Some files could not be searched"
_TOO_LARGE = "Not searched, larger than"
# rg says this about a binary file on a line without the NUL that ends a path.
_RG_BINARY_NOTE_RE = re.compile(
    rb": (?:binary file matches|WARNING: stopped searching binary file after match) \(found .*\)$")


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
    denied: Callable[[str], bool] | None = None, wanted: Callable[[str], bool] | None = None,
    text_of: Callable[[str, bytes], str] = lambda path, line: line.decode("utf-8", "replace"), path_end: str = "",
) -> Iterator[str]:
    """The result lines for the records of ``rg --null``.

    ``--null`` marks where a path ends, so one that itself looks like
    ``name:12:`` is still read whole. Relative paths are joined to
    ``base_dir``. Files the read policy denies are left out: rg runs
    in-process here (no OS sandbox wraps it), so the policy has no other seam.
    So are those not ``wanted``. ``text_of`` decodes a line of a file.
    ``path_end`` is written after each path.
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
        yield shown + path_end + (rest.decode("ascii") if rest.isascii() else text_of(path, rest))


class _LegacyText(NamedTuple):
    """A file whose text is neither UTF-8 nor has a byte order mark."""
    encoding: str | None  # Python's name for it; ``None`` for a file with lines in two.
    rg_encoding: str | None  # rg's name, where it has one.
    text: str

    def line(self, line: bytes) -> str:
        return decoded(line) if self.encoding is None else line.decode(self.encoding, "replace")


def _legacy_text(path: str) -> _LegacyText | None:
    """The text of a file in another encoding than UTF-8, where that is known."""
    native = filesystem_path(path)
    try:
        if os.path.getsize(native) > _MAX_ENCODING_CHECK_BYTES:
            return None
        with open(native, "rb") as stream:
            data = stream.read()
    except OSError:
        return None
    return legacy_text_of(data)


def legacy_text_of(data: bytes) -> _LegacyText | None:
    """``data`` as text in another encoding than UTF-8, where that is known."""
    try:
        file = file_text(data)
    except UndecodableText as problem:
        # Lines in UTF-8 beside lines in the system's code page.
        return _LegacyText(None, None, decoded(data)) if problem.mixed else None
    if file.mark or file.encoding == "utf-8":
        return None
    name = codecs.lookup(file.encoding).name
    return _LegacyText(file.encoding, _RG_ENCODINGS.get(code_page() or "" if name == "mbcs" else name), file.text)


def _file_type_options(program: str, file_type: str) -> list[str]:
    """rg's options for ``file_type``: the endings of ``_FILE_TYPE_EXTS``, rg's own type, else the name as an ending."""
    name = file_type.strip().lower().lstrip(".")
    if name not in _FILE_TYPE_EXTS and name in _rg_types(program):
        return ["-t", name]
    globs = ("*" + "".join(f"[{char}{char.upper()}]" if char.isalpha() else char for char in ending)
             for ending in file_type_endings(file_type))
    return [*(option for glob in globs for option in ("--type-add", f"asked:{glob}")), "-t", "asked"]


@cache
def _rg_types(program: str) -> frozenset[str]:
    try:
        done = subprocess.run([program, "--no-config", "--type-list"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return frozenset()
    return frozenset(line.partition(":")[0] for line in done.stdout.decode("utf-8", "replace").splitlines())


def with_ignored_hint(answer: str) -> str:
    """``answer``, which says how to search ignored files too when nothing was found."""
    if answer != "No matches":
        return answer
    return "No matches (ignored files are left out; `include_ignored=true` searches them)"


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
    include_ignored: bool = False,
    path_end: str = "",
    limited: bool = True,
) -> str:
    """The answer of one search with rg. ``path_end`` is written after each path; without ``limited``
    the read policy of commands and tools does not apply, as for the user's own search."""
    program = ripgrep() or "rg"
    cmd = ["--null", "--no-heading", "-H"]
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
        cmd.extend(["-n", "--max-columns", "500", "--max-columns-preview"])
        if before_context is not None:
            cmd.extend(["-B", str(max(0, int(before_context)))])
        if after_context is not None:
            cmd.extend(["-A", str(max(0, int(after_context)))])
        if context_lines is not None and before_context is None and after_context is None:
            cmd.extend(["-C", str(max(0, int(context_lines)))])
    if offset > 0:
        cmd.extend(["--sort", "path"])  # Pages of a search must follow one order.
    from ._read_denier import read_denier

    denied = read_denier() if limited else None
    legacy = cache(_legacy_text)
    problems: list[tuple[int | None, str]] = []
    # A file that is named is searched whatever ``glob`` and ``file_type`` say.
    folder = path if os.path.isdir(filesystem_path(path)) else None
    scope = SearchScope(folder, glob, include_ignored=include_ignored) if folder else None
    if scope is not None and not scope.valid:
        return f"Error: invalid glob pattern {glob!r}: a `[` or `{{` is not closed"
    # rg reads every file as UTF-8, where a character of another encoding is
    # some invalid bytes: nothing in a pattern matches them. A pattern that
    # matches ASCII alone finds the same lines either way.
    crosses = not pattern.isascii() or not fixed_strings and _CROSSES_NON_ASCII_RE.search(pattern) is not None

    def covered(found: str) -> bool:
        return scope is None or scope.covers(os.path.relpath(found, folder))

    def line_text(found: str, line: bytes) -> str:
        text = legacy(found or path)
        return line.decode("utf-8", "replace") if text is None else text.line(line)

    def search(options: list[str], where: list[str], mode: str = output_mode, **reading) -> Generator[str, None, None]:
        shown_as, source = reading.pop("shown_as", None), reading.pop("source", None)
        return _rg_search(
            [program, "--no-config", "--color=never", *options, "--", *where], folder, mode,
            lambda records: _rg_lines(
                records if shown_as is None else _with_path(records, shown_as), mode, folder or "", denied, path_end=path_end if mode == output_mode else "", **reading),
            problems, source)

    def legacy_rows() -> Generator[str, None, None]:
        """The matches in files of other encodings: rg reads each in its own, or gets the decoded text."""
        if folder is None:
            files = [path]
        else:
            finding = search(["--null", "-l", *selected], [NOT_UTF_8, "."], "files_with_matches", wanted=covered)
            try:
                files = sorted(finding)
            finally:
                finding.close()
        by_encoding: dict[str, list[str]] = {}
        single: list[str] = []
        for found in files:
            if (text := legacy(found)) is None:
                continue
            if text.rg_encoding is None or exceeds_max_path(found):
                single.append(found)
            else:
                by_encoding.setdefault(text.rg_encoding, []).append(found)
        for encoding, names in sorted(by_encoding.items()):
            for batch in _batches(names):
                yield from search([*cmd, "--encoding", encoding], [pattern, *batch])
        for found in single:
            with tempfile.TemporaryFile() as source:
                source.write(legacy(found).text.encode("utf-8", "replace"))
                source.seek(0)
                yield from search(cmd, [pattern, "-"], shown_as=found, source=source)

    with nullcontext([]) if scope is None else scope.rg_options() as covering:
        selected = [*covering, *(_file_type_options(program, file_type) if file_type and folder else [])]
        searches = [search(
            [*cmd, *selected], [pattern, "." if folder else path],
            wanted=lambda found: covered(found) and (not crosses or legacy(found or path) is None), text_of=line_text)]
        if crosses:
            searches.append(legacy_rows())
        try:
            out = _page(chain.from_iterable(searches), offset=offset, head_limit=head_limit)
        finally:
            for rows in searches:
                rows.close()  # The page may be full; what rg still finds is not needed.
    if not problems:
        return out
    code, said = problems[0]
    if code is None and out != "No matches":
        return f"{out}\n[{said} These are the lines found until then.]"
    if code == 2 and (out != "No matches" or all(map(_FILE_PROBLEM_RE.search, said.splitlines()))):
        # rg also ends with 2 when it read every file but one, which another
        # program has locked or the account may not open.
        return f"{out}\n[{_UNREADABLE}, the first: {said.partition(chr(10))[0].strip()}]"
    return f"Error: {said}" if code is None else f"Error: rg exited {code}: {said}"


def _batches(names: list[str]) -> Iterator[list[str]]:
    """``names`` in runs that each fit into one command line."""
    batch: list[str] = []
    room = _MAX_ARGUMENT_CHARACTERS
    for name in names:
        room -= len(name) + 3
        if batch and room < 0:
            yield batch
            batch, room = [], _MAX_ARGUMENT_CHARACTERS - len(name) - 3
        batch.append(name)
    if batch:
        yield batch


def _with_path(records: Iterator[bytes], path: str) -> Iterator[bytes]:
    """The records of a search of standard input, with ``path`` as the name of the file."""
    name = path.encode("utf-8", "surrogateescape")
    for record in records:
        yield name + record.removeprefix(b"<stdin>") if record.startswith(b"<stdin>") else record


def _rg_search(
    cmd: list[str], cwd: str | None, output_mode: str,
    lines: Callable[[Iterator[bytes]], Iterator[str]], problems: list[tuple[int | None, str]],
    source: BinaryIO | None = None,
) -> Generator[str, None, None]:
    """The result lines of one run of rg, which ends when they are read no further.

    ``problems`` gets the exit code, ``None`` for a timeout, and what rg said.
    """
    timed_out, ended = threading.Event(), threading.Event()
    with (
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(
            cmd, cwd=cwd, stdin=source or subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
        ) as proc,
    ):
        def watch() -> None:
            until = time.monotonic() + _SEARCH_SECONDS
            while not ended.wait(_CANCEL_POLL_SECONDS):
                if time.monotonic() > until:
                    timed_out.set()
                    return proc.kill()
                try:
                    check_cancelled()
                except BaseException:  # noqa: BLE001 - whatever it raises, it is the stop
                    return proc.kill()

        # A search without matches prints nothing, so no read would time out or see a stop.
        watcher = threading.Thread(
            target=contextvars.copy_context().run, args=(watch,), name="rg-watch", daemon=True)
        watcher.start()
        try:
            assert proc.stdout is not None
            yield from lines(_rg_records(proc.stdout, b"\0" if output_mode == "files_with_matches" else b"\n"))
            proc.wait()
        finally:
            ended.set()
            watcher.join()
            proc.kill()
        check_cancelled()
        if timed_out.is_set():
            problems.append((None, f"{_STOPPED} {_SEARCH_SECONDS} seconds; "
                                   "narrow `path` or add `glob`/`file_type`."))
        elif proc.returncode not in (0, 1):
            errors.seek(0)
            problems.append((proc.returncode, errors.read().decode("utf-8", "replace").strip()))


def file_type_endings(file_type: str) -> tuple[str, ...]:
    """The endings of the file names that ``file_type`` stands for."""
    name = file_type.strip().lower().lstrip(".")
    return _FILE_TYPE_EXTS.get(name, (f".{name}",))


def _matches_file_type(filename: str, file_type: str | None) -> bool:
    return not file_type or filename.lower().endswith(file_type_endings(file_type))


def rows_of_text(
    name: str, text: str, regex: re.Pattern[str], output_mode: str, *,
    before: int = 0, after: int = 0, multiline: bool = False,
) -> list[str]:
    """The result lines for one file, whose ``text`` is searched here."""
    # Lines end where they do for rg: ``splitlines`` also ends one at a form feed.
    lines = [line.removesuffix("\r") for line in text.split("\n")]
    if len(lines) > 1 and not lines[-1]:
        lines.pop()
    if multiline:
        matching = {number for found in regex.finditer(text) for number in range(
            text.count("\n", 0, found.start()) + 1,
            text.count("\n", 0, max(found.start(), found.end() - 1)) + 2)}
    else:
        matching = {number for number, line in enumerate(lines, 1) if regex.search(line)}
    if not matching:
        return []
    if output_mode != "content":
        return [f"{name}:{len(matching)}" if output_mode == "count" else name]
    shown = {near for number in matching
             for near in range(max(1, number - before), min(len(lines), number + after) + 1)}
    rows = []
    for number in sorted(shown | matching):
        mark = ":" if number in matching else "-"
        line = lines[number - 1] if number <= len(lines) else ""
        rows.append(f"{name}{mark}{number}{mark}{line if len(line) <= 500 else line[:500] + '…'}")
    return rows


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
    include_ignored: bool = False,
    path_end: str = "",
    limited: bool = True,
) -> str:
    flags = re.IGNORECASE if case_insensitive else 0
    if multiline:
        flags |= re.MULTILINE | re.DOTALL
    pat = re.escape(pattern) if fixed_strings else pattern
    try:
        regex = re.compile(pat, flags)
    except re.error as e:
        return f"Error: invalid regex: {e}"

    rows: list[str] = []

    from ._read_denier import read_denier
    denied = read_denier() if limited else None
    until = time.monotonic() + _SEARCH_SECONDS

    # A file that is named is searched whatever ``glob`` and ``file_type`` say.
    candidates: Iterable[str] = [path]
    if os.path.isdir(filesystem_path(path)):
        scope = SearchScope(path, glob, include_ignored=include_ignored)
        if not scope.valid:
            return f"Error: invalid glob pattern {glob!r}: a `[` or `{{` is not closed"
        candidates = (scope.absolute(name) for name in scope.walk(_SEARCH_SECONDS, check_cancelled)
                      if _matches_file_type(name.rpartition("/")[2], file_type))
    if denied is not None:
        candidates = (fp for fp in candidates if not denied(past_max_path(fp)))

    b_ctx = max(0, int(before_context if before_context is not None else (context_lines or 0)))
    a_ctx = max(0, int(after_context if after_context is not None else (context_lines or 0)))

    too_large: list[str] = []
    stopped = False
    wanted = max(0, int(offset)) + (_DEFAULT_HEAD_LIMIT if head_limit is None else max(1, int(head_limit)))
    listed = iter(candidates)
    while True:
        try:
            fp = next(listed, None)
        except SearchTimeout:
            stopped = True
            break
        if fp is None or len(rows) > wanted:
            break  # Enough for the page, and to say that more follow.
        check_cancelled()
        if time.monotonic() > until:
            stopped = True
            break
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

        rows += rows_of_text(fp + path_end, text, regex, output_mode, before=b_ctx, after=a_ctx, multiline=multiline)

    out = _page(rows, offset=offset, head_limit=head_limit)
    if too_large:
        more = len(too_large) - _MAX_NAMED_LARGE_FILES
        named_files = ", ".join(too_large[:_MAX_NAMED_LARGE_FILES]) + (f" and {more} more" if more > 0 else "")
        out += f"\n[{_TOO_LARGE} {_MAX_FALLBACK_FILE_BYTES // 1024 ** 2} MB: {named_files}]"
    if stopped:
        out += (f"\n[{_STOPPED} {_SEARCH_SECONDS} seconds, before it had read every file; "
                "narrow `path` or add `glob`/`file_type`.]")
    return out


def _search(pattern: str, root: str, glob: str | None, output_mode: str, case_insensitive: bool, **options) -> str:
    """A search of this computer's files with ripgrep, else with the walk."""
    # Windows starts no program in a folder whose path needs the prefix.
    if ripgrep() and not (exceeds_max_path(root) and os.path.isdir(filesystem_path(root))):
        try:
            return _run_rg(pattern, root, glob, output_mode, case_insensitive, **options)
        except OSError:  # The system does not start this program, as when a policy blocks it.
            pass
    return _run_python_fallback(pattern, root, glob, output_mode, case_insensitive, **options)


class MatchingLine(NamedTuple):
    path: str  # From the searched folder, with ``/``.
    number: int
    text: str


class SearchFailed(Exception):
    """A search that gave no answer; the message says why."""


def matching_lines(
    root: str, pattern: str, *, fs=None, fixed_strings: bool = True, case_insensitive: bool = True,
    include_ignored: bool = False, limit: int = 2000,
) -> tuple[list[MatchingLine], bool, tuple[str, ...]]:
    """The lines of the files under ``root`` that match, for the user's own search: at most ``limit``
    of them, whether there are more, and why files were left out, if any were: ``TIMEOUT``,
    ``UNREADABLE`` or ``TOO_LARGE``.

    ``fs`` is the machine that keeps the folder, when that is not this computer.
    """
    options = dict(fixed_strings=fixed_strings, include_ignored=include_ignored)
    if fs is not None:
        from ._remote import matching_rows

        try:
            out = "\n".join(matching_rows(
                fs, pattern, root, "content", ["-i"] if case_insensitive else [], max_lines=limit + 1,
                path_end="\0", **options))
        except OSError as problem:
            raise SearchFailed(str(problem)) from problem
    else:
        root = plain_path(root)
        out = _search(pattern, root, None, "content", case_insensitive, head_limit=limit + 1, path_end="\0",
                      limited=False, **options)
    found: list[MatchingLine] = []
    left_out: list[str] = []
    for row in out.split("\n"):
        path, ended, rest = row.partition("\0")
        number, _, text = rest[1:].partition(":")
        if ended and number.isdigit():
            path = path[len(root):].replace(os.sep if fs is None else "/", "/").lstrip("/")
            found.append(MatchingLine(path, int(number), text))
        elif not ended:
            row = row.removeprefix("Error: ").removeprefix("[")
            left_out += [why for note, why in (
                (_STOPPED, "TIMEOUT"), (_UNREADABLE, "UNREADABLE"), (_TOO_LARGE, "TOO_LARGE"),
            ) if row.startswith(note)]
    if not found and not left_out and out.startswith("Error: "):
        raise SearchFailed(out.removeprefix("Error: "))
    return found[:limit], len(found) > limit, tuple(left_out)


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
    include_ignored: bool = False,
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
        include_ignored: Also search ignored files, installed packages and caches. Default false.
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
            include_ignored=include_ignored,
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
            include_ignored=include_ignored,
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
        head_limit=head_limit, offset=offset, include_ignored=include_ignored,
    )
    out = _search(pattern, root, glob, output_mode, case_insensitive, **options)
    if offset <= 0 and not include_ignored and os.path.isdir(filesystem_path(root)):
        out = with_ignored_hint(out)
    return f"{outside_warning}\n{out}" if outside_warning else out


# Only this implementation reads without effect: a replacement under the same
# name is not let through as an inspection (``permissions.recovery``).
tool_profiles.register(grep.name, tool_profiles.ToolProfile(
    inspects=lambda tool: getattr(tool, "execute", None) is grep.execute,
))
