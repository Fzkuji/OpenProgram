"""The functions of a Python file, its other statements, and what differs between two versions.

``executed_code.py`` records which functions and lines a test file executed and
asks here what a change means for them. A *unit* is a function or method with
everything defined inside it. Its lines are counted from its own first line, so
a record stays valid while other parts of the file move.
"""
from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass, field
import difflib
from functools import lru_cache
import hashlib
import re
from typing import Iterable, Iterator

_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_DEFINITIONS, ast.ClassDef)


@dataclass(frozen=True)
class Unit:
    name: str  # "function" or "Class.method"; a second definition of a name is "name#2"
    first: int  # line of the first decorator
    last: int
    digest: str  # of its text
    node: ast.AST = field(compare=False, repr=False)
    owner: str = ""  # the class it is defined in

    @property
    def plain(self) -> str:
        return self.name.rpartition(".")[2].partition("#")[0]


@dataclass(frozen=True)
class Statement:
    """A statement of the module, or of the body of a class, that is no function."""

    first: int
    last: int
    binds: tuple[str, ...]  # names it gives a value; none for a call that registers something
    owner: str  # the class, or empty for the module
    text: str  # normalized, to compare two versions
    node: ast.AST = field(compare=False, repr=False)


class Source:
    """One version of a file. Raises SyntaxError when it is no Python."""

    def __init__(self, text: str) -> None:
        self.lines = text.splitlines()
        self.tree = ast.parse(text)
        self.units: dict[str, Unit] = {}
        self.statements: list[Statement] = []
        self.classes: dict[str, ast.ClassDef] = {}
        self._read(self.tree.body, "")
        self._at: dict[int, Unit] = {}
        for unit in self.units.values():
            for line in range(unit.first, unit.last + 1):
                self._at[line] = unit

    def _read(self, body: Iterable[ast.stmt], owner: str) -> None:
        for node in body:
            if isinstance(node, _DEFINITIONS):
                first = min([node.lineno, *(one.lineno for one in node.decorator_list)])
                name = base = f"{owner}.{node.name}" if owner else node.name
                again = 1
                while name in self.units:
                    again += 1
                    name = f"{base}#{again}"
                text = "\n".join(self.lines[first - 1:node.end_lineno])
                self.units[name] = Unit(name, first, node.end_lineno or first, digest(text), node, owner)
            elif isinstance(node, ast.ClassDef):
                name = f"{owner}.{node.name}" if owner else node.name
                self.classes[name] = node
                first = min([node.lineno, *(one.lineno for one in node.decorator_list)])
                head = [*node.decorator_list, *node.bases, *node.keywords]
                self.statements.append(Statement(first, max(node.lineno, node.body[0].lineno - 1), (node.name,), owner,
                                                 "class " + " ".join(map(ast.dump, head)), node))
                self._read(node.body, name)
            elif isinstance(node, (ast.If, ast.Try, ast.With)) and any(
                    isinstance(inside, _SCOPES) for inside in _statements(node)):
                # A definition under a condition is one all the same; the condition itself is a statement.
                parts = _parts(node)
                self.statements.append(Statement(node.lineno, node.body[0].lineno - 1, (), owner, _header(node), node))
                for part in parts:
                    self._read(part, owner)
            else:
                self.statements.append(Statement(
                    node.lineno, node.end_lineno or node.lineno, tuple(sorted(set(_bound(node)))), owner,
                    ast.dump(node), node))

    def unit_at(self, line: int) -> Unit | None:
        return self._at.get(line)

    def statement_at(self, line: int) -> Statement | None:
        return next((one for one in self.statements if one.first <= line <= one.last), None)

    def spans(self, unit: Unit) -> list[tuple[int, int]]:
        """The lines of each statement in a unit; of one with a body, only its header."""
        return _spans(unit)


def digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "surrogatepass"), usedforsecurity=False).hexdigest()[:16]


# A broad change visits thousands of files. Keep only recent syntax trees
# between comparisons. The active comparison already owns its changed files.
@lru_cache(maxsize=128)
def parsed(text: str) -> Source | None:
    try:
        return Source(text)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _parts(node: ast.AST) -> list[list[ast.stmt]]:
    parts = [getattr(node, name, None) or [] for name in ("body", "orelse", "finalbody")]
    return [part for part in [*parts, *(handler.body for handler in getattr(node, "handlers", ()))] if part]


def _header(node: ast.AST) -> str:
    kinds = [ast.dump(handler.type) if handler.type else "" for handler in getattr(node, "handlers", ())]
    test = getattr(node, "test", None)
    return f"{type(node).__name__} {ast.dump(test) if test else ''} {kinds}"


def _bound(node: ast.AST) -> Iterator[str]:
    """The names a statement gives a value, outside of functions."""
    pending = [node]
    while pending:
        one = pending.pop()
        if isinstance(one, _SCOPES):
            yield one.name
            continue
        if isinstance(one, ast.Lambda):
            continue
        if isinstance(one, ast.Name) and isinstance(one.ctx, (ast.Store, ast.Del)):
            yield one.id
        elif isinstance(one, (ast.Attribute, ast.Subscript)) and isinstance(one.ctx, (ast.Store, ast.Del)):
            root = one.value
            while isinstance(root, (ast.Attribute, ast.Subscript)):
                root = root.value
            if isinstance(root, ast.Name):
                yield root.id
        elif isinstance(one, (ast.Import, ast.ImportFrom)):
            for name in one.names:
                yield (name.asname or name.name).partition(".")[0]
        pending.extend(ast.iter_child_nodes(one))


def _statements(root: ast.AST) -> Iterator[ast.AST]:
    """Visit statement suites in ast.walk order without walking expressions.

    The relative order of imports matters for Uses.modules. Keep handlers
    before the else and finally suites, just as they are in a Try node.
    """
    pending = [root]
    for node in pending:
        yield node
        for name in ("body", "handlers", "orelse", "finalbody", "cases"):
            children = getattr(node, name, None)
            if children:
                pending.extend(children)


@lru_cache(maxsize=4096)
def _spans(unit: Unit) -> list[tuple[int, int]]:
    found: list[tuple[int, int]] = []
    for node in _statements(unit.node):
        if isinstance(node, ast.ExceptHandler):
            found.append((node.lineno, max(node.lineno, node.body[0].lineno - 1)))
        elif isinstance(node, ast.match_case):
            found.append((node.pattern.lineno, max(node.pattern.lineno, node.body[0].lineno - 1)))
        elif isinstance(node, ast.stmt):
            first = min([node.lineno, *(one.lineno for one in getattr(node, "decorator_list", ()))])
            body = getattr(node, "body", None)
            last = body[0].lineno - 1 if isinstance(body, list) and body else node.end_lineno or first
            found.append((first, max(first, last)))
    return sorted(found)


# --------------------------------------------------------------- two versions


@dataclass
class Change:
    """What differs between two versions of one file."""

    #: Unit -> lines counted from its first one, of which a test has to have executed one; None: any.
    units: dict[str, frozenset[int] | None] = field(default_factory=dict)
    #: Names of the module whose value differs, a class for something in its body.
    names: set[str] = field(default_factory=set)
    #: ``(class, method or attribute)`` that came, went or differs in its definition.
    members: set[tuple[str, str]] = field(default_factory=set)
    #: A statement that gives no name a value differs: a registration, a condition.
    whole: bool = False

    def __bool__(self) -> bool:
        return bool(self.units or self.names or self.members or self.whole)


def difference(old: Source | None, new: Source | None) -> Change:
    change = Change()
    if old is None or new is None:
        there = old or new
        if there is not None:
            change.units = {name: None for name in there.units}
            change.names = {name for one in there.statements if not one.owner for name in one.binds}
            change.names |= {unit.name for unit in there.units.values() if not unit.owner}
        change.whole = old is not None
        return change
    had = _names_of(old)
    for name in old.units.keys() | new.units.keys():
        before, after = old.units.get(name), new.units.get(name)
        if before and after:
            if before.digest != after.digest:
                _compare(change, old, new, before, after)
            continue
        if before:
            change.units[name] = None
        elif not after.owner and after.plain not in had:
            # Nothing used it so far; a decorator may have put it somewhere.
            change.whole = change.whole or bool(after.node.decorator_list)
            continue
        _defined_anew(change, before or after)
    _compare_statements(change, old, new)
    # What unchanged code uses was there before. A new name matters through the code that is changed to use it.
    change.names &= had
    return change


def _names_of(source: Source) -> set[str]:
    """The names a module has, and those Python gives it."""
    return {name for one in source.statements if not one.owner for name in one.binds} | {
        unit.plain for unit in source.units.values() if not unit.owner} | set(dir(builtins))


def _defined_anew(change: Change, unit: Unit) -> None:
    if unit.owner:
        change.members.add((unit.owner, unit.plain))
    else:
        change.names.add(unit.plain)


def _signature(node: ast.AST) -> str:
    return " ".join([type(node).__name__, *map(ast.dump, node.decorator_list), ast.dump(node.args)])


def _documentation(node: ast.AST) -> str | None:
    return ast.get_docstring(node, clean=False)


def _same_tree(left, right) -> bool:
    """Compare parsed ASTs without rendering the two entire functions.

    Source locations are attributes, not fields. Check types before values
    because equal Python values such as True and 1 have different syntax.
    """
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, ast.AST):
        for field in left._fields:
            if not _same_tree(getattr(left, field), getattr(right, field)):
                return False
        return True
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_tree(a, b) for a, b in zip(left, right))
    return left == right


def _bindings_and_structure(node: ast.AST) -> tuple[set[str], set[str], set[str]]:
    """Names stored and loaded, and changes that can affect distant lines."""
    stored, loaded, shape = set(), set(), set()
    pending = [node]
    while pending:
        one = pending.pop()
        if isinstance(one, ast.Name):
            (loaded if isinstance(one.ctx, ast.Load) else stored).add(one.id)
            continue
        if isinstance(one, ast.Constant):
            continue
        if isinstance(one, (ast.Import, ast.ImportFrom)):
            for name in one.names:
                stored.add((name.asname or name.name).partition(".")[0])
            continue
        if isinstance(one, ast.Try):
            shape.add(_header(one) + str(bool(one.finalbody)))
        elif isinstance(one, (ast.With, ast.AsyncWith)):
            shape.add(" ".join(ast.dump(item) for item in one.items))
        elif isinstance(one, (ast.Global, ast.Nonlocal)):
            shape.add(ast.dump(one))
        elif isinstance(one, (ast.Yield, ast.YieldFrom)):
            shape.add("yield")
        pending.extend(ast.iter_child_nodes(one))
    return stored, loaded, shape


def _compare(change: Change, old: Source, new: Source, before: Unit, after: Unit) -> None:
    if _same_tree(before.node, after.node):
        return  # a comment or the layout
    decorated = before.node.decorator_list or after.node.decorator_list
    # A decorator can make a description from the text; without one nothing here reads it.
    if (_signature(before.node) != _signature(after.node)
            or decorated and _documentation(before.node) != _documentation(after.node)):
        change.units[before.name] = None
        if decorated or before.owner:
            _defined_anew(change, before)
        return
    was, read_before, shape_before = _bindings_and_structure(before.node)
    now, read_after, shape_after = _bindings_and_structure(after.node)
    # A name that becomes local to the function, or stops being it, means something else in every statement.
    if shape_before != shape_after or (now - was) & read_before or (was - now) & read_after:
        change.units[before.name] = None
        return
    change.units[before.name] = _changed_lines(old, new, before, after)


def _changed_lines(old: Source, new: Source, before: Unit, after: Unit) -> frozenset[int] | None:
    """The statements of the old version that differ or stand beside something new, as lines from its first."""
    spans = _spans(before)
    if len(spans) < 2:
        return None
    of_line: dict[int, tuple[int, int]] = {}
    for first, last in spans:  # sorted: the innermost statement of a line comes last
        for line in range(first, last + 1):
            of_line[line] = (first, last)
    a = [line.rstrip() for line in old.lines[before.first - 1:before.last]]
    b = [line.rstrip() for line in new.lines[after.first - 1:after.last]]
    touched: set[tuple[int, int]] = set()

    def beside(line: int, step: int) -> None:
        while before.first < line <= before.last:
            if line in of_line:
                touched.add(of_line[line])
                return
            line += step

    for kind, a_first, a_last, b_first, b_last in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if kind == "equal":
            continue
        for line in range(before.first + a_first, before.first + a_last):
            if line in of_line:
                touched.add(of_line[line])
        if b_last - b_first > a_last - a_first and any(
                line.strip() and not line.strip().startswith("#") for line in b[b_first:b_last]):
            beside(before.first + a_first - 1, -1)
            beside(before.first + a_last, 1)
    if not touched or any(first <= before.first for first, _last in touched):
        return None
    return frozenset(line - before.first for first, last in touched for line in range(first, last + 1))


def _without_effect(node: ast.AST) -> bool:
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
        return True
    if isinstance(node, ast.ImportFrom) and node.module == "__future__":
        return True
    test = getattr(node, "test", None)
    return isinstance(node, ast.If) and getattr(test, "id", getattr(test, "attr", "")) == "TYPE_CHECKING"


def _compare_statements(change: Change, old: Source, new: Source) -> None:
    def listed(source: Source) -> dict[tuple[str, str], list[Statement]]:
        found: dict[tuple[str, str], list[Statement]] = {}
        for one in source.statements:
            if not _without_effect(one.node) and one.binds != ("__all__",):
                found.setdefault((one.owner, one.text + " ".join(one.binds)), []).append(one)
        return found

    before, after = listed(old), listed(new)
    for key in before.keys() | after.keys():
        if len(before.get(key, ())) == len(after.get(key, ())):
            continue
        for one in [*before.get(key, ()), *after.get(key, ())]:
            if one.owner:
                change.members.update((one.owner, name) for name in one.binds)
                if not one.binds:
                    change.names.add(one.owner.partition(".")[0])
            elif isinstance(one.node, (ast.Import, ast.ImportFrom)):
                # Of a list of imported names only those that came, went or have another source.
                change.names.update(_imported(one.node))
            elif one.binds:
                change.names.update(one.binds)
            else:
                change.whole = True
    _drop_same_imports(change, old, new)


def _imported(node: ast.Import | ast.ImportFrom) -> dict[str, str]:
    start = f"{'.' * node.level}{node.module or ''}:" if isinstance(node, ast.ImportFrom) else ""
    return {(one.asname or one.name).partition(".")[0]: start + one.name for one in node.names}


def _drop_same_imports(change: Change, old: Source, new: Source) -> None:
    def imports(source: Source) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for one in source.statements:
            if not one.owner and isinstance(one.node, (ast.Import, ast.ImportFrom)):
                for name, target in _imported(one.node).items():
                    found.setdefault(name, set()).add(target)
        return found

    def others(source: Source) -> set[str]:
        return {name for one in source.statements if not one.owner and not isinstance(one.node, (ast.Import, ast.ImportFrom))
                for name in one.binds}

    before, after = imports(old), imports(new)
    bound = others(old) | others(new) | {unit.plain for source in (old, new) for unit in source.units.values()}
    change.names -= {name for name in before.keys() & after.keys() if before[name] == after[name] and name not in bound}


# ------------------------------------------------------------------- mentions

_DOTTED = re.compile(r"[A-Za-z_]\w*(?:[.:][A-Za-z_]\w*)*")


def _last(name: str) -> str:
    return re.split(r"[.:]", name)[-1]


def _used(nodes: Iterable[ast.AST]) -> Iterator[tuple[str, int]]:
    """How code uses names, with the line. What only says a type is left out.

    ``name`` for a name of the file itself, ``base.name`` for an attribute, also
    in a string such as ``"openprogram.module.name"``, ``.name`` for an attribute
    of anything, a keyword or a string, and ``<module:name`` for an import.
    """
    pending = list(nodes)
    while pending:
        one = pending.pop()
        if isinstance(one, ast.Name):
            yield one.id, one.lineno
            continue
        if isinstance(one, ast.Constant):
            if isinstance(one.value, str) and len(one.value) < 300 and _DOTTED.fullmatch(one.value):
                *base, name = re.split(r"[.:]", one.value)
                if base:
                    yield f"{base[-1]}.{name}", one.lineno
                else:
                    yield name, one.lineno
                    yield f".{name}", one.lineno
            continue
        if isinstance(one, ast.Attribute):
            yield f".{one.attr}", one.lineno
            if base := getattr(one.value, "id", getattr(one.value, "attr", "")):
                yield f"{base}.{one.attr}", one.lineno
        elif isinstance(one, ast.keyword) and one.arg:
            yield f".{one.arg}", one.lineno
        elif isinstance(one, ast.ImportFrom):
            for name in one.names:
                yield f"<{_last(one.module or '')}:{name.name}", one.lineno
            continue
        for name, value in ast.iter_fields(one):
            if name in ("annotation", "returns"):
                continue
            if isinstance(value, ast.AST):
                pending.append(value)
            elif isinstance(value, list):
                pending.extend(inside for inside in value if isinstance(inside, ast.AST))


@dataclass
class Uses:
    """What a file makes of the names it uses, in a form that can be kept (``executed_code.py`` does)."""

    #: Use, as ``_used`` gives it -> [lines of each function by its name, or None for its head; names
    #: of the module made from it, a class for one of its members; whether a statement without a name uses it].
    words: dict[str, list]
    modules: dict[str, list[str]]  # last part of a module's name -> what the file calls it
    units: dict[str, str]  # function -> hash of its text
    classes: list[str]

    def of(self, keys: Iterable[str]) -> tuple[dict[str, frozenset[int] | None], set[str], bool]:
        units: dict[str, frozenset[int] | None] = {}
        names: set[str] = set()
        whole = False
        for found in filter(None, map(self.words.get, keys)):
            for unit, lines in found[0].items():
                before = units.get(unit, frozenset())
                units[unit] = None if lines is None or before is None else before | frozenset(lines)
            names.update(found[1])
            whole = whole or found[2]
        return units, names, whole

    def of_own(self, name: str) -> tuple[dict[str, frozenset[int] | None], set[str], bool]:
        """Uses of a name in the module that has it."""
        return self.of([name])

    def of_module(self, module: str, name: str) -> tuple[dict[str, frozenset[int] | None], set[str], bool]:
        """Uses of a name of another module, of which ``module`` is the last part."""
        units, names, whole = self.of([f"<{module}:{name}", f"<:{name}", f"{module}.{name}",
                                       *(f"{called}.{name}" for called in self.modules.get(module, ()))])
        if f"<{module}:*" in self.words:
            names.add(name)
        return units, names, whole

    def of_member(self, name: str) -> tuple[dict[str, frozenset[int] | None], set[str], bool]:
        return self.of([f".{name}"])


def uses(source: Source) -> Uses:
    words: dict[str, list] = {}

    def of(word: str) -> list:
        return words.setdefault(word, [{}, [], False])

    def made(word: str, names: Iterable[str]) -> None:
        kept = of(word)[1]
        kept.extend(name for name in names if name not in kept)

    for unit in source.units.values():
        node = unit.node
        for word, _line in _used([*node.decorator_list, *node.args.defaults, *filter(None, node.args.kw_defaults)]):
            of(word)[0][unit.name] = None
            if node.decorator_list:
                made(word, [unit.owner.partition(".")[0] or unit.plain])
        statement = {line: span for span in _spans(unit) if span[0] > unit.first for line in range(span[0], span[1] + 1)}
        for word, line in _used(node.body):
            places = of(word)[0]
            if places.get(unit.name, ()) is not None:
                first, last = statement.get(line, (line, line))
                lines = places.setdefault(unit.name, [])
                lines.extend(one for one in range(first - unit.first, last - unit.first + 1) if one not in lines)
    for one in source.statements:
        node = one.node
        if _without_effect(node) or one.binds == ("__all__",):
            continue
        if isinstance(node, ast.ClassDef):
            within = [*node.decorator_list, *node.bases, *node.keywords]
        elif isinstance(node, (ast.If, ast.Try, ast.With)) and any(isinstance(inside, _SCOPES) for inside in _statements(node)):
            within = [node.test] if isinstance(node, ast.If) else []
        else:
            within = [node]
        if not one.owner and isinstance(node, ast.ImportFrom):
            for name in node.names:
                made(f"<{_last(node.module or '')}:{name.name}", [name.asname or name.name])
            continue
        for word in {word for word, _line in _used(within)}:
            if one.owner:
                made(word, [one.owner.partition(".")[0]])
            elif one.binds:
                made(word, one.binds)
            else:
                of(word)[2] = True
    modules: dict[str, list[str]] = {}
    for node in _statements(source.tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name in node.names:
                called = modules.setdefault(_last(name.name), [])
                if (as_name := _last(name.asname or name.name)) not in called:
                    called.append(as_name)
    return Uses(words, modules, {name: unit.digest for name, unit in source.units.items()}, list(source.classes))
