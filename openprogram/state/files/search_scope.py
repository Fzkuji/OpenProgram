"""Which files a search of a folder covers, the same with ripgrep and without it.

``glob`` and ``grep``, the file search of the web page and of the terminal
interface, and a search for a paired computer ask here:

- What an ignore file leaves out is not covered (``ignore_files``), unless the
  caller asks for ignored files.
- Hidden files are covered: ``.github`` and ``.env.example`` belong to a project
  like any other file. Only in the home folder and the root of a drive are they
  left out, where they hold the data of programs.
- The folders in ``SKIPPED_FOLDERS`` are not entered, whether an ignore file
  names them or not. ``build``, ``dist`` and ``target`` are not among them: many
  projects keep sources under these names, and the others name them in an ignore file.
- Links are not followed.

A pattern without ``/`` is one for names at any depth, one with ``/`` for the
path from the searched folder.
"""
from __future__ import annotations

import contextlib
import os
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator

from openprogram.host._platform.filesystem import (
    deep_directory, exceeds_max_path, is_directory_link, plain_path,
)
from openprogram.host._platform.ripgrep import ripgrep
from openprogram.state.files.ignore_files import IgnoreFiles, glob_pattern

#: Data of version control, installed packages and caches.
VERSION_CONTROL = frozenset({".git", ".hg", ".svn", ".jj"})
SKIPPED_FOLDERS = VERSION_CONTROL | {
    "node_modules", ".venv", "venv", "__pycache__", ".next", ".cache", ".tox",
    ".mypy_cache", ".pytest_cache", ".ruff_cache",
}
#: What the ``file_type`` of a search stands for.
FILE_TYPE_ENDINGS: dict[str, tuple[str, ...]] = {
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
_LIST_SECONDS = 30
_WALK_SECONDS = 60  # Reading each folder and its ignore files takes several times as long.


class SearchTimeout(Exception):
    """The folder was not listed in time. ``found`` are the files ripgrep had named until then."""

    def __init__(self, found: list[str] | None = None) -> None:
        super().__init__("the folder was not listed in time")
        self.found = found or []


def is_home_or_drive_root(folder: str) -> bool:
    """Whether ``folder`` is the home folder or the root of a drive, which hold everything."""
    try:
        real = os.path.realpath(folder)
    except OSError:
        return False
    stripped = real.rstrip("/\\")
    if not stripped or os.path.dirname(real) == real:
        return True
    home = os.path.expanduser("~")
    if not home or home == "~":
        return False
    return os.path.normcase(stripped) in {
        os.path.normcase(path.rstrip("/\\")) for path in (os.path.abspath(home), os.path.realpath(home))}


def normalized_glob(pattern: str) -> str:
    """A glob with ``/`` between its parts, without ``./`` or ``/`` around it."""
    text = pattern.replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.strip("/")


def matcher(pattern: str) -> Callable[[str], bool] | None:
    """Whether a glob matches a path with ``/`` between its parts; ``None`` for one whose ``[`` or ``{`` is not closed.

    A leading ``!`` turns the answer round. An empty glob matches every path.
    """
    text = pattern.strip()
    excludes = text.startswith("!")
    glob = normalized_glob(text.removeprefix("!"))
    if not glob:
        return lambda path: True
    names = glob_pattern(glob)
    if names is None:
        return None
    by_path = "/" in glob
    return lambda path: (names.fullmatch(path if by_path else path.rpartition("/")[2]) is None) is excludes


def file_type_endings(file_type: str) -> tuple[str, ...]:
    """The endings of the file names that ``file_type`` stands for."""
    name = file_type.strip().lower().lstrip(".")
    return FILE_TYPE_ENDINGS.get(name, (f".{name}",))


def rg_file_type(file_type: str) -> list[str]:
    """The options that make ripgrep read only files with these endings, in either case."""
    globs = ("*" + "".join(f"[{char}{char.upper()}]" if char.isalpha() else char for char in ending)
             for ending in file_type_endings(file_type))
    return [*(option for glob in globs for option in ("--type-add", f"asked:{glob}")), "-t", "asked"]


class SearchScope:
    """The files under the folder ``root`` that a search covers.

    ``pattern`` narrows them to the paths a glob matches, or with a leading
    ``!`` to those it does not match.
    """

    def __init__(self, root: str, pattern: str | None = None, *, include_ignored: bool = False) -> None:
        self.root = root
        self.include_ignored = include_ignored
        self.hidden = include_ignored or not is_home_or_drive_root(root)
        text = (pattern or "").strip()
        self.excludes = text.startswith("!")
        self.pattern = normalized_glob(text.removeprefix("!"))
        self._matches = matcher(pattern or "")
        self._by_path = "/" in self.pattern
        # Nothing deeper can match when each part of the pattern stands for one folder.
        self._depth = (self.pattern.count("/") + 1
                       if self._by_path and not self.excludes and "**" not in self.pattern else None)
        # ``node_modules/left-pad/**`` asks for the folder by name.
        self.skipped = (VERSION_CONTROL if include_ignored else SKIPPED_FOLDERS) - (
            set() if self.excludes else set(self.pattern.split("/")))

    @property
    def valid(self) -> bool:
        """Whether every ``[`` and ``{`` of the pattern is closed."""
        return self._matches is not None

    def _shows(self, path: str) -> bool:
        """Whether no part of ``path`` is hidden, where hidden files are not covered."""
        return self.hidden or not any(part.startswith(".") for part in path.split("/"))

    def covers(self, relative: str) -> bool:
        """The part of the rules that ripgrep does not apply itself, for a file it found."""
        relative = relative.replace(os.sep, "/").removeprefix("./")
        return self.valid and self._matches(relative) and self._shows(relative)

    @contextlib.contextmanager
    def rg_options(self) -> Iterator[list[str]]:
        """The options that make ripgrep, run in ``root``, cover these files; ``covers`` decides the rest.

        ``--glob`` with a positive pattern would bring back ignored files that
        match. An ignore file named by ``--ignore-file`` comes after all the
        others, so it narrows the search without that.
        """
        options = ["--no-config", "--color=never"]
        if self.hidden:
            options.append("--hidden")
        if self.include_ignored:
            options.append("--no-ignore")
        for name in sorted(self.skipped):
            options += ["--glob", f"!{name}"]
        if self._depth is not None:
            options += ["--max-depth", str(self._depth)]
        if self.excludes and self.pattern:
            options += ["--glob", f"!{self.pattern}"]
        # The line that keeps every folder open would also open the hidden ones, and
        # ripgrep reads ``**`` inside braces in its own way.
        if (self.excludes or not self.pattern or not self.valid or not self.hidden
                or "{" in self.pattern and "**" in self.pattern):
            yield options
            return
        descriptor, path = tempfile.mkstemp(prefix="openprogram-search-", suffix=".ignore")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
                file.write(f"*\n!*/\n!{'/' if self._by_path else ''}{self.pattern}\n")
            yield [*options, "--ignore-file", path]
        finally:
            with contextlib.suppress(OSError):
                os.unlink(path)

    def rg_files(self, program: str | None, seconds: float = _LIST_SECONDS) -> list[str] | None:
        """The covered files as ripgrep lists them, relative with ``/``; ``None`` where it cannot run.

        ``SearchTimeout`` when that takes longer than ``seconds``.
        """
        # Windows starts no program in a folder whose path needs the prefix.
        if not program or exceeds_max_path(self.root):
            return None
        if not self.valid:
            return []
        try:
            with self.rg_options() as options:
                done = subprocess.run([program, "--files", "--null", *options, "--", "."], cwd=self.root,
                                      stdin=subprocess.DEVNULL, capture_output=True, timeout=seconds)
        except subprocess.TimeoutExpired as late:
            # The last name may have been cut off.
            raise SearchTimeout(self._covered((late.stdout or b"").rpartition(b"\0")[0])) from None
        except OSError:
            return None
        # rg also ends with 2 when it listed every folder but one that this account may not open.
        if done.returncode not in (0, 1) and not done.stdout:
            return None
        return self._covered(done.stdout)

    def _covered(self, listed: bytes) -> list[str]:
        names = listed.decode("utf-8", "surrogateescape").split("\0")
        relative = (name.replace(os.sep, "/").removeprefix("./") for name in names if name)
        return [name for name in relative if self.covers(name)]

    def walk(self, seconds: float = _WALK_SECONDS, check: Callable[[], None] = lambda: None) -> Iterator[str]:
        """The covered files as Python's own walk finds them, relative with ``/``, in the order of their paths.

        ``SearchTimeout`` when it is not done after ``seconds``. ``check`` is called in every folder;
        it ends the walk by what it raises.
        """
        if not self.valid:
            return
        until = time.monotonic() + seconds
        # Files past 260 characters below the root count on Windows too.
        walked = str(deep_directory(self.root)) if os.name == "nt" else self.root
        ignore_files = None if self.include_ignored else IgnoreFiles(walked)
        for folder, directories, files in os.walk(walked):
            check()
            if time.monotonic() > until:
                raise SearchTimeout
            if ignore_files is not None:
                directories[:], files = ignore_files.keep(folder, directories, files)
            directories[:] = sorted(
                name for name in directories
                if name not in self.skipped and self._not_hidden(folder, name)
                # ``os.walk`` would enter a junction.
                and not is_directory_link(os.path.join(folder, name)))
            inner = os.path.relpath(folder, walked).replace(os.sep, "/")
            if self._depth is not None and (0 if inner == "." else inner.count("/") + 1) + 1 >= self._depth:
                directories[:] = []
            for name in sorted(files):
                relative = name if inner == "." else f"{inner}/{name}"
                if (name not in self.skipped and self._matches(relative) and self._not_hidden(folder, name)
                        and not os.path.islink(os.path.join(folder, name))):
                    yield relative

    def _not_hidden(self, folder: str, name: str) -> bool:
        if self.hidden:
            return True
        if name.startswith("."):
            return False
        if os.name != "nt":
            return True
        try:
            attributes = os.lstat(os.path.join(folder, name)).st_file_attributes
        except OSError:
            return False
        return not attributes & stat.FILE_ATTRIBUTE_HIDDEN

    def files(self) -> Iterable[str]:
        """The covered files, relative with ``/``: from ripgrep, else from a walk."""
        listed = self.rg_files(ripgrep())
        return self.walk() if listed is None else listed

    def absolute(self, relative: str) -> str:
        return os.path.normpath(plain_path(os.path.join(self.root, relative)))


__all__ = [
    "FILE_TYPE_ENDINGS", "SKIPPED_FOLDERS", "VERSION_CONTROL", "SearchScope", "SearchTimeout", "file_type_endings",
    "is_home_or_drive_root", "matcher", "normalized_glob", "rg_file_type",
]
