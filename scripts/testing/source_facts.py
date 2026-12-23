"""What each Python file of the repository imports and which repository paths it names.

The test selector (``scripts/testing/affected_tests.py``) and the layer
contracts (``tests/contracts/repository``) all start from this. Parsing the
package takes about ten seconds of processor time and eight contracts each did
it for themselves, in every gate. Here a file is parsed once: its facts are
kept in the temporary folder under a hash of its path and content, so they are
shared by processes and worktrees and never outlive the content they describe.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import tempfile
from typing import Iterable, Iterator

ROOT = Path(__file__).resolve().parents[2]

#: Folders a path in a string is taken to start from, seen from the repository root.
TOP_FOLDERS = ("openprogram", "apps", "scripts", "docs", "tests", "website", ".github")
#: A path in a string, also inside a longer text such as a shell command.
_NAMED_PATH = re.compile(rf"(?<![\w@./-])/?(?:\./)?((?:{'|'.join(map(re.escape, TOP_FOLDERS))})/[\w@.\-+()\[\]/]*)")
_NAMED_MODULE = re.compile(r"(openprogram|tests|scripts)(\.[A-Za-z_]\w*)+")
#: A name imported from elsewhere that by convention holds the repository root.
_ROOT_NAMES = re.compile(r"_?(ROOT|REPO|REPO_ROOT|PROJECT_ROOT|REPOSITORY|REPOSITORY_ROOT)")
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


@dataclass(frozen=True)
class Import:
    """One import statement, or a call of ``import_module`` / ``__import__``.

    ``module`` is absolute and empty for ``import a, b``, whose modules are
    ``names``. ``relative`` tells a ``from .x import y`` as it is written;
    ``loads`` is false inside a function, where loading the module does not
    import it. ``call`` is the function's name for an import by a call.
    """

    line: int
    module: str
    names: tuple[str, ...]
    relative: bool
    loads: bool
    call: str = ""

    def modules(self) -> Iterator[str]:
        """Every dotted name this may import: ``from a import b`` names ``a`` and ``a.b``."""
        if self.module:
            yield self.module
        for name in self.names:
            yield f"{self.module}.{name}" if self.module or self.relative else name


@dataclass(frozen=True)
class Facts:
    imports: tuple[Import, ...] = ()
    dotted: tuple[str, ...] = ()  # strings such as "openprogram.x.y", as monkeypatch takes them
    paths: tuple[str, ...] = ()  # repository paths named in strings and in ``ROOT / "a" / "b"``


def module_name(path: str) -> str:
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


class _Paths(ast.NodeVisitor):
    """The repository paths a file names.

    ``ROOT / "apps" / "web"`` is followed from ``Path(__file__)`` through the
    module's own names. Where the start is not known, the parts count from the
    repository root when the first of them is one of its folders.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self.names: dict[str, str] = {}
        self.used: set[str] = set()
        self.found: set[str] = set()

    def value(self, node: ast.AST) -> str | None:
        """The repository path ``node`` stands for; the root is the empty string."""
        if isinstance(node, ast.Name):
            if node.id == "__file__":
                return self.path
            if node.id in self.names:
                self.used.add(node.id)
                return self.names[node.id]
            return "" if _ROOT_NAMES.fullmatch(node.id) else None
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            return self._up(self.value(node.value), 1)
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents" \
                and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
            return self._up(self.value(node.value.value), node.slice.value + 1)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self._join(self.value(node.left), [node.right])
        if isinstance(node, ast.Call):
            return self._call(node)
        return None

    def _call(self, node: ast.Call) -> str | None:
        called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if called in {"Path", "abspath", "realpath", "dirname", "str"} and len(node.args) == 1:
            only = node.args[0]
            if isinstance(only, ast.Constant):  # tests run from the repository root
                path = posixpath.normpath(only.value) if isinstance(only.value, str) and only.value else ".."
                return "" if path == "." else None if path.startswith(("..", "/")) else path
            return self._up(self.value(only), 1) if called == "dirname" else self.value(only)
        if isinstance(node.func, ast.Attribute):
            if called in {"resolve", "absolute"} and not node.args:
                return self.value(node.func.value)
            if called == "joinpath":
                return self._join(self.value(node.func.value), node.args)
            if called == "join" and node.args:
                return self._join(self.value(node.args[0]), node.args[1:])
        return None

    @staticmethod
    def _up(path: str | None, levels: int) -> str | None:
        parts = path.split("/") if path else []
        return "/".join(parts[:-levels]) if path is not None and len(parts) >= levels else None

    @staticmethod
    def _join(base: str | None, parts: list[ast.expr]) -> str | None:
        joined = base
        for part in parts:
            text = part.value if isinstance(part, ast.Constant) else None
            if isinstance(part, ast.JoinedStr) and part.values and isinstance(part.values[0], ast.Constant):
                text = str(part.values[0].value)
                text = text[:text.rfind("/") + 1]  # the folder, when only the name varies
            if not isinstance(text, str) or not text or text.startswith("/"):
                return joined
            if joined is None:
                if text.split("/", 1)[0] not in TOP_FOLDERS:
                    return None
                joined = ""
            joined = posixpath.normpath(f"{joined}/{text}" if joined else text)
            if joined.startswith(".."):
                return None
            if isinstance(part, ast.JoinedStr):
                return joined
        return joined

    def visit_Assign(self, node: ast.Assign) -> None:
        self._assigned(node.targets, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._assigned([node.target], node.value)

    def _assigned(self, targets: list[ast.expr], value: ast.expr | None) -> None:
        path = self.value(value) if value is not None else None
        if path is not None and len(targets) == 1 and isinstance(targets[0], ast.Name):
            # What it names is counted where the name is used, unless only as
            # the start of a longer path.
            self.names[targets[0].id] = path
        elif value is not None:
            self.visit(value)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load) and self.names.get(node.id):
            self.used.add(node.id)
            self.found.add(self.names[node.id])

    def finish(self) -> set[str]:
        """All of them; a name nothing here uses is one that others import."""
        return self.found | {path for name, path in self.names.items() if path and name not in self.used}

    def _chain(self, node: ast.expr) -> None:
        path = self.value(node)
        if path:
            self.found.add(path)
            return
        self.generic_visit(node)

    visit_BinOp = visit_Call = visit_Subscript = visit_Attribute = _chain

    def visit_Expr(self, node: ast.Expr) -> None:
        if not isinstance(node.value, ast.Constant):  # a docstring reads nothing
            self.visit(node.value)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and "/" in node.value:
            self.found.update(found.rstrip("/.") for found in _NAMED_PATH.findall(node.value))


def read_facts(path: str, source: str) -> Facts:
    """The facts of one file; raises SyntaxError when it is no Python."""
    tree = ast.parse(source, filename=path)
    module = module_name(path)
    package = (module if path.endswith("__init__.py") else module.rpartition(".")[0]).split(".")
    imports: list[Import] = []
    dotted: set[str] = set()
    pending: list[tuple[ast.AST, bool]] = [(tree, True)]
    while pending:
        node, loads = pending.pop()
        if isinstance(node, ast.Import):
            imports.append(Import(node.lineno, "", tuple(a.name for a in node.names), False, loads))
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - (node.level - 1)] if node.level else []
            name = ".".join([*filter(None, base), *([node.module] if node.module else [])])
            imports.append(Import(node.lineno, name, tuple(a.name for a in node.names), bool(node.level), loads))
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            called = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if called in {"import_module", "__import__"} and isinstance(node.args[0].value, str):
                imports.append(Import(node.lineno, node.args[0].value, (), False, loads, called))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 300:
            if _NAMED_MODULE.fullmatch(value := node.value.strip()):
                dotted.add(value)
        inside = loads and not isinstance(node, _FUNCTIONS)
        pending.extend((child, inside) for child in ast.iter_child_nodes(node))
    paths = _Paths(path)
    paths.visit(tree)
    return Facts(tuple(sorted(imports, key=lambda one: one.line)), tuple(sorted(dotted)), tuple(sorted(paths.finish())))


# ------------------------------------------------------------------ the store

_known: dict[str, Facts] = {}


def _store() -> Path:
    # Another reader of files needs another file: its answers differ.
    reader = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"openprogram-source-facts-{reader}.json"


def _loaded(store: Path) -> dict[str, list]:
    try:
        kept = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return kept if isinstance(kept, dict) else {}


def _unpacked(kept: list) -> Facts:
    imports, dotted, paths = kept
    return Facts(tuple(Import(line, module, tuple(names), relative, loads, call)
                       for line, module, names, relative, loads, call in imports), tuple(dotted), tuple(paths))


def _packed(facts: Facts) -> list:
    return [[[one.line, one.module, one.names, one.relative, one.loads, one.call] for one in facts.imports],
            facts.dotted, facts.paths]


def facts_of(root: Path, paths: Iterable[str]) -> dict[str, Facts]:
    """The facts of every file of ``paths`` (relative to ``root``) that can be read and parsed."""
    hashes: dict[str, str] = {}
    sources: dict[str, bytes] = {}
    for path in paths:
        try:
            sources[path] = (root / path).read_bytes()
        except OSError:
            continue
        hashes[path] = hashlib.sha1(path.encode() + b"\0" + sources[path], usedforsecurity=False).hexdigest()
    if any(key not in _known for key in hashes.values()):
        store = _store()
        kept = _loaded(store)
        read = 0
        for path, key in hashes.items():
            if key in _known:
                continue
            if key in kept:
                _known[key] = _unpacked(kept[key])
                continue
            try:
                facts = read_facts(path, sources[path].decode("utf-8"))
            except (SyntaxError, UnicodeDecodeError, ValueError):
                continue
            _known[key] = facts
            kept[key] = _packed(facts)
            read += 1
        # A few files are read again as fast as the store is written.
        if read > 20:
            _write(store, kept if len(kept) < 3 * len(hashes) + 10_000 else {key: kept[key] for key in hashes.values() if key in kept})
    return {path: _known[key] for path, key in hashes.items() if key in _known}


def _write(store: Path, kept: dict[str, list]) -> None:
    partial = store.with_name(f"{store.name}.{os.getpid()}")
    try:
        partial.write_text(json.dumps(kept, separators=(",", ":")), encoding="utf-8")
        partial.replace(store)
    except OSError:
        partial.unlink(missing_ok=True)


def package_modules(root: Path = ROOT, package: str = "openprogram") -> dict[str, Facts]:
    """The facts of every module of ``package`` as it is on disk, by its path from ``root``."""
    folders = (folder for folder in sorted((root / package).rglob("*.py")) if "__pycache__" not in folder.parts)
    return facts_of(root, [path.relative_to(root).as_posix() for path in folders])
