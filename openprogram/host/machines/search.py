"""Finding files and text on a machine that keeps its own files, through its shell.

The rules are those of ``state.files.search_scope``. The machine's ripgrep
applies them where it has one, else its Git inside a repository; a folder
outside every repository is read with ``find`` and ``grep``. What the program
found is matched here, so every machine reads a pattern the same way.
"""
from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Callable, Iterator
from typing import NamedTuple

from openprogram.host.machines.remote import RemoteFS
from openprogram.state.files.search_scope import SKIPPED_FOLDERS, VERSION_CONTROL, normalized_glob
from openprogram.state.files.text_encoding import NOT_UTF_8

_NO_FOLDER = 21
_NEEDS_RIPGREP = 22
_STOPPED_EARLY = 141  # ``head`` had its lines and closed the pipe.
_MAX_FILTERED_LINES = 50_000
_GIT_CONTEXT_LINE = re.compile(r"(.+?)([:-])\d+\2")
_IN_REPOSITORY = "git rev-parse --is-inside-work-tree >/dev/null 2>&1"


# Git Bash on a paired Windows computer starts a ripgrep that writes ``\`` between the parts of a path.
_SEPARATOR = 'slash=; case "$(uname -s)" in (MINGW*|MSYS*) slash="--path-separator //";; esac; '


class RemoteFile(NamedTuple):
    path: str  # From the searched folder, with ``/``.
    size: int
    mtime: float


class RemoteSearchError(OSError):
    """The machine answered that it cannot search."""


def _q(text: str) -> str:
    return shlex.quote(text)


def _names(names: frozenset[str]) -> str:
    return " -o ".join(f"-name {_q(name)}" for name in sorted(names))


def _skipped(include_ignored: bool, pattern: str) -> frozenset[str]:
    """The folders left out: not those that the glob ``pattern`` names."""
    return (VERSION_CONTROL if include_ignored else SKIPPED_FOLDERS) - set(normalized_glob(pattern).split("/"))


def _rg_options(include_ignored: bool, skipped: frozenset[str]) -> list[str]:
    options = ["--no-config", "--color=never", "--hidden"]
    if include_ignored:
        options.append("--no-ignore")
    for name in sorted(skipped):
        options += ["--glob", f"!{name}"]
    return options


def files(fs: RemoteFS, root: str, *, include_ignored: bool = False, limit: int | None = None,
          pattern: str = "") -> list[RemoteFile]:
    """The files a search of the folder ``root`` covers, at most ``limit`` of them.

    ``pattern`` is the glob they are wanted for; the caller matches it.

    ``FileNotFoundError`` when it is no folder, ``ConnectionError`` when the machine cannot be reached.
    """
    skipped = _skipped(include_ignored, pattern)
    rg = f"rg $slash {shlex.join(['--files', *_rg_options(include_ignored, skipped), '.'])}"
    git = "false" if include_ignored else _IN_REPOSITORY
    listing = (
        f"if command -v rg >/dev/null 2>&1; then {rg}; "
        f"elif {git}; then git -c core.quotePath=false ls-files --cached --others --exclude-standard; "
        f"else find . \\( {_names(skipped)} \\) -prune -o -type f -print; fi 2>/dev/null"
    )
    if limit is not None:
        listing = f"{{ {listing}; }} | head -n {int(limit)}"
    # ``xargs`` reads names between zero bytes on every system, lines only on some.
    command = (
        f"cd -- {_q(root)} 2>/dev/null || exit {_NO_FOLDER}; {_SEPARATOR}"
        "if stat -c %Y / >/dev/null 2>&1; then set -- -c '%Y\t%s\t%n'; else set -- -f '%m\t%z\t%N'; fi; "
        f"{{ {listing}; }} | tr '\\n' '\\0' | xargs -0 stat \"$@\" 2>/dev/null; exit 0"
    )
    code, out, err = fs.shell(command, timeout=120)
    if code == _NO_FOLDER:
        raise FileNotFoundError(f"not a directory: {root}")
    if code != 0:
        raise RemoteSearchError(err.strip() or f"the listing ended with {code}")
    found: dict[str, RemoteFile] = {}
    for line in out.splitlines():
        mtime, _, rest = line.partition("\t")
        size, _, path = rest.partition("\t")
        path = path.removeprefix("./")
        if path and size.isdigit() and skipped.isdisjoint(path.split("/")):
            try:
                found[path] = RemoteFile(path, int(size), float(mtime))
            except ValueError:
                continue
    return list(found.values())


def not_utf_8(
    fs: RemoteFS, root: str, *, names: list[str] | None = None, include_ignored: bool = False, glob: str = "",
) -> list[str] | None:
    """The files of the folder ``root`` with bytes that are not UTF-8, from ``root`` and with ``/``.

    ``None`` when ``root`` is no folder. A machine that has neither ripgrep nor a ``grep``
    with ``-P``, such as macOS, names none.
    """
    skipped = _skipped(include_ignored, glob)
    rg = ["rg", *_rg_options(include_ignored, skipped), "-l", "-e", NOT_UTF_8, "."]
    globs = [written for name in names or [] for written in _expanded(name)]
    for name in globs:
        rg += ["--type-add", f"asked:{name}"]
    if globs:
        rg += ["-t", "asked"]
    # In the C locale ``grep`` compares bytes, which the ``(?-u:`` of ripgrep asks for.
    by_byte = shlex.join(["grep", "-l", "-I", "-P", "-e", NOT_UTF_8.replace("(?-u:", "(?:")])
    skip = " ".join(f"--exclude-dir={_q(name)}" for name in sorted(skipped))
    include = " ".join(f"--include={_q(name)}" for name in globs)
    git_paths = shlex.join([f":(glob)**/{name}" for name in globs] or ["."])
    code, out, _err = fs.shell(
        f"cd -- {_q(root)} 2>/dev/null || exit {_NO_FOLDER}; {_SEPARATOR}"
        f"if command -v rg >/dev/null 2>&1; then rg $slash {shlex.join(rg[1:])}; "
        f"elif {'false' if include_ignored else _IN_REPOSITORY}; then "
        f"git ls-files -z --cached --others --exclude-standard -- {git_paths} | LC_ALL=C xargs -0 {by_byte} /dev/null; "
        f"else LC_ALL=C {by_byte} -r {skip} {include} .; fi 2>/dev/null", timeout=120)
    if code == _NO_FOLDER:
        return None
    found = (line.removeprefix("./") for line in out.splitlines())
    return [path for path in found if path and skipped.isdisjoint(path.split("/"))]


def _expanded(glob: str) -> list[str]:
    """``glob`` with ``{a,b}`` written out, which Git and ``grep`` do not read."""
    match = re.search(r"\{([^{}]*)\}", glob)
    if match is None:
        return [glob]
    return [name for part in match[1].split(",")
            for name in _expanded(glob[:match.start()] + part + glob[match.end():])]


def grep(
    fs: RemoteFS, pattern: str, root: str, output_mode: str, options: list[str], *,
    names: list[str] | None = None, wanted: Callable[[str], bool] | None = None,
    fixed_strings: bool = False, multiline: bool = False, include_ignored: bool = False, max_lines: int = 500,
    glob: str = "", path_end: str = "",
) -> Iterator[str]:
    """The result lines of a search of the folder or file ``root``, each beginning with an absolute path.

    ``options`` are ones that ripgrep, ``git grep`` and ``grep`` share, such as
    ``-i`` and ``-C``. ``names`` are globs for file names that limit what is
    read; ``wanted`` decides for each path from ``root``. ``glob`` is the whole
    pattern the search was asked for. ``path_end`` is written after each path.
    """
    mode = {"files_with_matches": ["-l"], "count": ["-c"]}.get(output_mode, ["-n"])
    shared = [*mode, *options]
    skipped = _skipped(include_ignored, glob)
    rg = [*_rg_options(include_ignored, skipped), "--no-heading", "-H", "--null", *shared]
    if output_mode == "content":
        rg += ["--max-columns", "500", "--max-columns-preview"]
    if fixed_strings:
        rg.append("-F")
    if multiline:
        rg += ["-U", "--multiline-dotall"]
    globs = [written for name in names or [] for written in _expanded(name)]
    for name in globs:
        rg += ["--type-add", f"asked:{name}"]
    if globs:
        rg += ["-t", "asked"]
    git = ["git", "grep", "--no-color", "--untracked", "-I", "-H", *shared]
    if not {"-A", "-B", "-C"}.intersection(options):
        git.append("-z")  # With it a line of context looks like a match.
    git_paths = [f":(glob)**/{name}" for name in globs] or ["."]
    git_paths += [f":(exclude,glob)**/{name}/**" for name in sorted(skipped)]
    plain = ["grep", "-I", "-H", "--null", *shared]
    inside = ["-r", *(f"--exclude-dir={name}" for name in sorted(skipped)), *(f"--include={name}" for name in globs)]
    # Perl's syntax knows ``\d`` and ``\w`` as ripgrep does; the grep of macOS reads them in its own.
    syntax = "-F" if fixed_strings else '"$syntax"'
    search = (
        f"{_SEPARATOR}syntax=-E; if printf 1 | grep -P '\\d' >/dev/null 2>&1; then syntax=-P; fi; "
        f"if command -v rg >/dev/null 2>&1; then rg $slash {shlex.join([*rg, '-e', pattern, '--'])} \"$1\"; "
        + (f"else exit {_NEEDS_RIPGREP}; fi" if multiline else
           f"elif [ ! -d \"$1\" ]; then {shlex.join(plain)} {syntax} {shlex.join(['-e', pattern, '--'])} \"$1\"; "
           f"elif {'false' if include_ignored else _IN_REPOSITORY}; then "
           # Git has its own reader of Perl's syntax, also where the ``grep`` beside it has none, as on macOS.
           "git grep -q -P -e x -- :/.openprogram-none >/dev/null 2>&1; [ $? -gt 1 ] || [ \"$syntax\" = -F ] || syntax=-P; "
           f"{shlex.join(git)} {syntax} {shlex.join(['-e', pattern, '--', *git_paths])}; "
           f"else {shlex.join([*plain, *inside])} {syntax} {shlex.join(['-e', pattern, '--'])} \"$1\"; fi")
    )
    lines = max_lines if wanted is None else _MAX_FILTERED_LINES
    # The exit code goes round ``head`` over a descriptor of its own.
    end = "tr '\\0' '\\n' |" if output_mode == "files_with_matches" else ""
    command = (
        f"if [ -d {_q(root)} ]; then cd -- {_q(root)} && set -- .; "
        f"else [ -e {_q(root)} ] && set -- {_q(root)}; fi || exit {_NO_FOLDER}; "
        f"exec 4>&1; rc=$({{ {{ ( {search} ) 3>&-; echo $? >&3; }} | {end} head -n {int(lines)} >&4; }} 3>&1); exit $rc"
    )
    code, out, err = fs.shell(command, timeout=120)
    if code == _NO_FOLDER:
        raise FileNotFoundError(f"path not found: {root}")
    if code == _NEEDS_RIPGREP and multiline:
        raise RemoteSearchError("a multiline search needs ripgrep (rg) on that machine")
    if code not in (0, 1, _STOPPED_EARLY) and not out:
        raise RemoteSearchError(err.strip() or f"the search ended with {code}")
    return _absolute(out, root, output_mode, wanted, path_end)


def _absolute(
    out: str, root: str, output_mode: str, wanted: Callable[[str], bool] | None, path_end: str = "",
) -> Iterator[str]:
    started = separator = False
    for line in out.split("\n"):
        if line == "--":
            separator = started  # Printed only between two groups that are.
            continue
        path, nul, rest = line.partition("\0")
        if output_mode == "count" and not nul:  # The grep of macOS writes no zero byte before a count.
            path, nul, rest = line.rpartition(":")
        if output_mode == "content":
            if not nul and (written := _GIT_CONTEXT_LINE.match(line)):
                path, rest = written[1], line[written.end(1) + 1:]
            rest = rest.replace("\0", ":", 1)
            nul = rest
        if not path or not (nul or output_mode == "files_with_matches"):
            continue
        relative = path.removeprefix("./")  # The absolute path when ``root`` is a file.
        if wanted is not None and relative != root and not wanted(relative) or output_mode == "count" and rest.strip() == "0":
            continue
        if separator:
            yield "--"
        started, separator = True, False
        context = output_mode == "content" and re.match(r"\d+-", rest)
        mark = "" if output_mode == "files_with_matches" else "-" if context else ":"
        yield f"{root if relative == root else posixpath.join(root, relative)}{path_end}{mark}{rest.removesuffix(chr(13))}"


__all__ = ["RemoteFile", "RemoteSearchError", "files", "grep", "not_utf_8"]
