"""The files a page consists of, found by reading it.

A page is an HTML file. What it names is read in turn: the ``src``, ``href``,
``srcset`` and ``poster`` of its markup, ``url()`` and ``@import`` of its
styles, the imports of its scripts, and every quoted name in a script that is a
file beside the page (``fetch("data.json")``). A page that puts names together
while it runs needs its whole folder, which the owner can choose.

Nothing outside the project (``root``) is taken, nor a hidden file or one whose
name marks a secret (:class:`openprogram.state.attachments.WorkdirRoot`).
"""
from __future__ import annotations

import codecs
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from openprogram.operations.sharing.records import ShareError
from openprogram.state.attachments import WorkdirRoot

PAGE_TYPES = (".html", ".htm")
_SCRIPTS = (".js", ".mjs", ".cjs")
#: Read for the names in it up to this size; a larger one is taken without being read.
_MAX_READ = 8 * 1024 * 1024
MAX_FILES = 2_000
MAX_BYTES = 200 * 1024 * 1024
_SKIPPED = frozenset({"node_modules", "__pycache__", "venv"})

_MARKUP = re.compile(r"""(?i)(\s(?:src|href|poster|data-src|xlink:href)\s*=\s*)("[^"]*"|'[^']*'|[^\s"'>]+)""")
_SRCSET = re.compile(r"""(?i)(\ssrcset\s*=\s*)("[^"]*"|'[^']*')""")
_STYLE = re.compile(r"""(?i)(url\(\s*)("[^"]*"|'[^']*'|[^\s"')]+)|(@import\s+)("[^"]*"|'[^']*')""")
_QUOTED = re.compile(r"""["'`]([^"'`\s<>{}$|*?]{1,300}\.[A-Za-z0-9]{1,8})(?:[?#][^"'`\s]*)?["'`]""")
_ELSEWHERE = re.compile(r"(?i)^(?:[a-z][a-z0-9+.-]*:|//|#|\?|$)")


class PageRoot(WorkdirRoot):
    """The folder a page may take files from. A web project's own ``library`` folder is no system folder."""

    _APP_DATA = frozenset()


@dataclass
class Found:
    #: The folder the copy starts at: the page's own, or one above it when the page names a file there.
    base: Path
    files: list[Path] = field(default_factory=list)
    #: What the markup and the styles name and the project does not have.
    missing: list[str] = field(default_factory=list)


def named_openly(name: str) -> bool:
    """Whether a file's name alone neither hides it nor marks a secret."""
    return PageRoot(os.curdir).admits(Path(name))


def bare(value: str) -> str:
    return value[1:-1] if len(value) > 1 and value[0] in "\"'" and value[-1] == value[0] else value


def is_local(name: str) -> bool:
    return not _ELSEWHERE.match(name)


def _named(text: str, kind: str) -> Iterator[tuple[str, bool]]:
    """The names in a file, each with whether it is certain to be one."""
    if kind == "style":
        for match in _STYLE.finditer(text):
            yield bare(match[2] or match[4]), True
        return
    if kind == "page":
        for match in _MARKUP.finditer(text):
            yield bare(match[2]), True
        for match in _SRCSET.finditer(text):
            for candidate in bare(match[2]).split(","):
                if candidate.split():
                    yield candidate.split()[0], True
        yield from _named(text, "style")
    for match in _QUOTED.finditer(text):
        yield match[1], False


def _kind(path: Path) -> str:
    suffix = path.suffix.lower()
    return "page" if suffix in PAGE_TYPES else "style" if suffix == ".css" else "script" if suffix in _SCRIPTS else ""


#: How a UTF-16 text begins, as Windows' own programs write it.
UTF16_MARKS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)


def read_text(path: Path) -> tuple[str, str]:
    """The text of a file and the encoding that writes it back: Latin-1, which keeps every byte, for any other."""
    raw = path.read_bytes()
    for encoding in (("utf-16",) if raw.startswith(UTF16_MARKS) else ("utf-8",)):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1"), "latin-1"


class _Alone(PageRoot):
    """One file, and nothing beside it."""

    def admits(self, target: Path) -> bool:
        return target == self


def find(page: Path, root: Path, *, whole_folder: bool = False, alone: bool = False) -> Found:
    """The files of ``page``, inside ``root``; ``whole_folder`` takes everything beside it too, ``alone`` nothing."""
    root, page = root.resolve(), page.resolve()
    allowed = _Alone(page) if alone else PageRoot(root)
    if page.suffix.lower() not in PAGE_TYPES:
        raise ShareError("not_a_page", "Only an HTML page can be shared by a link.")
    if not page.is_file():
        raise ShareError("no_page", "The page is not there any more.", 404)
    if not allowed.admits(page):
        raise ShareError("not_shareable", "A hidden file, or one whose name marks a secret, is not shared.", 403)
    taken: dict[Path, None] = {}
    size = 0

    def take(path: Path) -> bool:
        nonlocal size
        if path in taken:
            return False
        taken[path] = None
        size += path.stat().st_size
        if len(taken) > MAX_FILES or size > MAX_BYTES:
            raise ShareError("too_large", f"This page has more than {MAX_FILES} files or {MAX_BYTES >> 20} MB. "
                                          "Share a folder with only what the page needs.")
        return True

    take(page)
    if whole_folder:
        for path in _below(page.parent, allowed):
            take(path)
    missing: list[str] = []
    waiting = [path for path in taken if _kind(path)]
    while waiting:
        source = waiting.pop()
        kind = _kind(source)
        if source.stat().st_size > _MAX_READ:
            continue
        for name, certain in _named(read_text(source)[0], kind):
            if not is_local(name):
                continue
            found = _file(name, source, page, kind, allowed)
            if found is None:
                if certain and name not in missing and Path(unquote(name)).suffix:
                    missing.append(name)
            elif take(found) and _kind(found):
                waiting.append(found)
    base = Path(os.path.commonpath([path.parent for path in taken]))
    return Found(base, list(taken), missing)


def _below(folder: Path, allowed: PageRoot) -> Iterator[Path]:
    for at, folders, names in os.walk(folder):
        folders[:] = sorted(name for name in folders if not name.startswith(".") and name.lower() not in _SKIPPED)
        for name in sorted(names):
            path = Path(at, name).resolve()
            if path.is_file() and allowed.admits(path):
                yield path


def _file(name: str, source: Path, page: Path, kind: str, allowed: PageRoot) -> Path | None:
    clean = unquote(re.split(r"[?#]", name, maxsplit=1)[0])
    if not clean or "\0" in clean:
        return None
    if clean.startswith("/"):
        folders = [page.parent]
        clean = clean.lstrip("/")
    else:
        # A script's import counts from the script, its fetch from the page.
        folders = [source.parent, page.parent] if kind == "script" else [source.parent]
    for folder in folders:
        try:
            target = (folder / clean).resolve()
            if target.is_dir():
                target = target / "index.html"
            if target.is_file() and allowed.admits(target):
                return target
        except (OSError, ValueError):
            continue
    return None


def rooted_names(text: str, path: Path, page: Path, copied: set[Path]) -> str:
    """``/assets/app.js`` as a name relative to the file. A link has no root of its
    own, so what a build tool names from the root of its site is named from the file instead."""

    def relative(name: str) -> str:
        plain, mark, rest = re.match(r"([^?#]*)([?#]?)(.*)", name, re.S).groups()  # type: ignore[union-attr]
        if not plain.startswith("/") or plain.startswith("//"):
            return name
        target = (page.parent / unquote(plain).lstrip("/")).resolve()
        if target.is_dir():
            target = target / "index.html"
        if target not in copied:
            return name
        kept = os.path.relpath(page.parent / plain.lstrip("/"), path.parent).replace(os.sep, "/")
        return kept + mark + rest

    def value(quoted: str) -> str:
        inner = bare(quoted)
        changed = relative(inner)
        return quoted if changed == inner else quoted.replace(inner, changed, 1)

    def srcset(match: re.Match[str]) -> str:
        parts = [part.strip().split(None, 1) for part in bare(match[2]).split(",") if part.strip()]
        quote = match[2][0]
        return match[1] + quote + ", ".join(" ".join([relative(part[0]), *part[1:]]) for part in parts) + quote

    if _kind(path) == "page":
        text = _MARKUP.sub(lambda match: match[1] + value(match[2]), text)
        text = _SRCSET.sub(srcset, text)
    if _kind(path) in ("page", "style"):
        text = _STYLE.sub(lambda match: (match[1] or match[3]) + value(match[2] or match[4]), text)
    return text


__all__ = ["MAX_BYTES", "MAX_FILES", "PAGE_TYPES", "UTF16_MARKS", "Found", "PageRoot", "find", "is_local", "named_openly", "read_text",
           "rooted_names"]
