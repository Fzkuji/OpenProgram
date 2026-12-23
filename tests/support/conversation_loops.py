"""Which functions read message content while going over many conversations.

Read from the source, importing nothing. A loop goes over conversations when
what it iterates comes from a listing (``SessionStore.list_sessions``,
``iter_session_dirs``, a project's ``session_ids``, or a function that returns
one of those), also when it was passed on as an argument. Its body reaches a
read when it calls it, or calls a function that does, however deep. A call is followed when the name says which function it is: one of the same
module or class, a nested one, or one imported from the package. A method of
another object is not, so the names of the reads themselves are matched on any
object.
"""
from __future__ import annotations

import ast
import gc
import re
from functools import lru_cache
from pathlib import Path
from typing import Iterator, Optional

LISTINGS = frozenset({"list_sessions", "iter_session_dirs", "session_ids", "conversation_ids"})
_PASS_ON = frozenset({"list", "sorted", "tuple", "set", "dict", "frozenset", "reversed", "enumerate", "zip", "iter"})
_VIEWS = frozenset({"items", "keys", "values", "copy"})
_FILLS = frozenset({"append", "add", "extend", "update", "insert", "setdefault"})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_LEAVES = (ast.expr_context, ast.operator, ast.cmpop, ast.unaryop, ast.boolop, ast.Constant)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)


class Module:
    def __init__(self, name: str, source: str):
        self.name = name
        #: ``Class.method`` / ``function.inner`` → its definition.
        self.functions: dict[str, ast.AST] = {}
        #: The nodes of each function without those of the functions inside it.
        self.own: dict[str, list[ast.AST]] = {}
        #: name → (module, attribute), or (module, None) for a module itself.
        self.imports: dict[str, tuple[str, Optional[str]]] = {}
        #: function → the names it uses, those of the functions inside it included.
        self.names: dict[str, set[str]] = {}
        self._package = name if name in _packages() else name.rpartition(".")[0]
        self._collect(ast.parse(source), "", [])

    def _collect(self, node: ast.AST, prefix: str, own: list[ast.AST]) -> None:
        # ``ast.iter_child_nodes`` written out: half of the whole check was spent in it.
        children: list[ast.AST] = []
        for value in vars(node).values():
            if isinstance(value, ast.AST):
                children.append(value)
            elif isinstance(value, list):
                children.extend(item for item in value if isinstance(item, ast.AST))
        for child in children:
            if isinstance(child, _LEAVES):
                continue
            if isinstance(child, _FUNCTIONS):
                name = prefix + child.name
                self.functions[name] = child
                self.own[name] = []
                self.names[name] = set()
                self._collect(child, f"{name}.", self.own[name])
                if prefix[:-1] in self.names:
                    self.names[prefix[:-1]] |= self.names[name]
                continue
            own.append(child)
            if prefix[:-1] in self.names and isinstance(child, (ast.Name, ast.Attribute)):
                self.names[prefix[:-1]].add(child.id if isinstance(child, ast.Name) else child.attr)
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                self._import(child)
            self._collect(child, f"{prefix}{child.name}." if isinstance(child, ast.ClassDef) else prefix, own)

    def _import(self, node: ast.AST) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                self.imports[name] = (alias.name if alias.asname else name, None)
            return
        base = node.module or ""
        if node.level:
            parent = self._package.split(".")
            base = ".".join([*parent[:len(parent) - node.level + 1], *([node.module] if node.module else [])])
        for alias in node.names:
            self.imports[alias.asname or alias.name] = (base, alias.name)

    def everything(self, function: str) -> Iterator[ast.AST]:
        """The nodes of a function, those of the functions inside it included."""
        for name, nodes in self.own.items():
            if name == function or name.startswith(f"{function}."):
                yield from nodes


ROOT = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=None)
def _packages() -> dict[str, Path]:
    return {".".join(path.parent.relative_to(ROOT).parts): path for path in (ROOT / "openprogram").rglob("__init__.py")}


@lru_cache(maxsize=None)
def _module(name: str) -> Optional[Module]:
    if not name.startswith("openprogram"):
        return None
    path = _packages().get(name) or ROOT.joinpath(*name.split(".")).with_suffix(".py")
    try:
        return Module(name, path.read_text(encoding="utf-8"))
    except OSError:
        return None


class Source:
    """The package's functions, optionally with one module's text replaced."""

    def __init__(self, reads: frozenset[str], replaced: Optional[dict[str, str]] = None):
        self.reads = reads
        self._texts = replaced or {}
        self._replaced = {name: Module(name, text) for name, text in (replaced or {}).items()}
        self._reaches: dict[tuple[str, str], Optional[tuple[str, ...]]] = {}
        self._listed: dict[str, None] = {}
        #: function → its parameters that are given conversations.
        self._given: dict[tuple[str, str], set[str]] = {}
        #: The functions that return conversations, and their bare names.
        self._returning: set[tuple[str, str]] = set()
        self._returning_names: set[str] = set()

    def module(self, name: str) -> Optional[Module]:
        return self._replaced.get(name) or _module(name)

    # Names

    def _exported(self, module: str, name: str, depth: int = 0) -> Optional[tuple[str, str]]:
        found = self.module(module)
        if found is None or depth > 4:
            return None
        if name in found.functions:
            return module, name
        if name in found.imports:
            base, attribute = found.imports[name]
            return self._exported(base, attribute, depth + 1) if attribute else None
        return None

    def _named(self, node: ast.AST, module: Module, inside: str) -> Optional[tuple[str, str]]:
        """The package function a name or attribute stands for."""
        if isinstance(node, ast.Name):
            scope = inside
            while scope:
                if f"{scope}.{node.id}" in module.functions:
                    return module.name, f"{scope}.{node.id}"
                scope = scope.rpartition(".")[0]
            return self._exported(module.name, node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner = node.value.id
            if owner in ("self", "cls"):
                scope = inside
                while scope := scope.rpartition(".")[0]:
                    if f"{scope}.{node.attr}" in module.functions:
                        return module.name, f"{scope}.{node.attr}"
                return None
            if owner in module.imports:
                base, attribute = module.imports[owner]
                target = f"{base}.{attribute}" if attribute else base
                if self.module(target) is not None:
                    return self._exported(target, node.attr)
        return None

    # What a piece of code reads

    def reaches(self, nodes: list[ast.AST], module: Module, inside: str) -> Optional[tuple[str, ...]]:
        """The calls from ``nodes`` to a content read, or None."""
        called: list[tuple[str, str]] = []
        for top in nodes:
            for node in ast.walk(top):
                if not isinstance(node, (ast.Name, ast.Attribute)) or not isinstance(node.ctx, ast.Load):
                    continue
                if isinstance(node, ast.Attribute) and node.attr in self.reads:
                    return (node.attr,)
                target = self._named(node, module, inside)
                if target is not None:
                    called.append(target)
        for target in called:
            path = self._function_reaches(target)
            if path is not None:
                return (f"{target[0]}:{target[1]}", *path)
        return None

    def _function_reaches(self, key: tuple[str, str]) -> Optional[tuple[str, ...]]:
        if key not in self._reaches:
            self._reaches[key] = None  # a function that calls itself adds nothing
            module = self.module(key[0])
            function = module.functions[key[1]]
            self._reaches[key] = self.reaches(function.body, module, key[1])
        return self._reaches[key]

    # Loops over conversations

    def _is_listing(self, node: ast.AST, held: set[str], module: Module, inside: str) -> bool:
        def again(child: ast.AST) -> bool:
            return self._is_listing(child, held, module, inside)

        if isinstance(node, ast.Name):
            return node.id in held
        if isinstance(node, ast.Attribute):
            return node.attr == "session_ids"  # a project's
        if isinstance(node, ast.Call):
            function = node.func
            name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
            if name in LISTINGS or (name in _PASS_ON and any(map(again, node.args))):
                return True
            if isinstance(function, ast.Attribute) and name in _VIEWS and again(function.value):
                return True
            # ``asyncio.to_thread(db.list_sessions, ...)``
            if any(isinstance(argument, ast.Attribute) and argument.attr in LISTINGS for argument in node.args):
                return True
            return name in self._returning_names and self._named(function, module, inside) in self._returning
        if isinstance(node, ast.BoolOp):
            return any(map(again, node.values))
        if isinstance(node, ast.IfExp):
            return again(node.body) or again(node.orelse)
        if isinstance(node, ast.BinOp):
            return again(node.left) or again(node.right)
        if isinstance(node, (ast.Await, ast.Starred, ast.NamedExpr)):
            return again(node.value)
        if isinstance(node, ast.Subscript):
            return isinstance(node.slice, ast.Slice) and again(node.value)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return any(isinstance(item, ast.Starred) and again(item) for item in node.elts)
        if isinstance(node, _COMPREHENSIONS):
            return again(node.generators[0].iter)
        return False

    def _find_listings(self) -> None:
        """Collect the modules that list conversations or are handed a list of them.

        A function that returns conversations makes its callers' modules
        worth reading, and one called with a list of them loops over its
        parameter, so this goes on until nothing new is found.
        """
        texts = {**_texts(), **self._texts}
        wanted = set(LISTINGS)
        changed = True
        while changed:
            changed = False
            for word in wanted:
                whole = re.compile(rf"(?<!\w){word}(?!\w)")
                for name, text in texts.items():
                    if name not in self._listed and word in text and whole.search(text):
                        self._listed[name] = None
            wanted = set()
            for name in list(self._listed):
                module = self.module(name)
                for function, own in module.own.items():
                    if not self._may_list(module, function):
                        continue
                    held = self._held(module, function)
                    changed |= self._hand_on(own, held, module, function)
                    if (name, function) in self._returning:
                        continue
                    if any(isinstance(node, (ast.Return, ast.YieldFrom)) and node.value
                           and self._is_listing(node.value, held, module, function) for node in own):
                        self._returning.add((name, function))
                        self._returning_names.add(function.rpartition(".")[2])
                        if "." not in function:  # only these are named outside their module
                            wanted.add(function)
                        changed = True

    def _hand_on(self, own: list[ast.AST], held: set[str], module: Module, inside: str) -> bool:
        """Note the parameters that calls among ``own`` give a list of conversations to."""
        noted = False
        for call in own:
            if not isinstance(call, ast.Call) or not (call.args or call.keywords):
                continue
            given = [argument for argument in (*enumerate(call.args), *((word.arg, word.value) for word in call.keywords))
                     if self._is_listing(argument[1], held, module, inside)]
            target = self._named(call.func, module, inside) if given else None
            if target is None:
                continue
            parameters = self.module(target[0]).functions[target[1]].args
            names = [parameter.arg for parameter in (*parameters.posonlyargs, *parameters.args)]
            if names[:1] in (["self"], ["cls"]):
                names = names[1:]
            for place, _value in given:
                name = place if isinstance(place, str) else names[place] if isinstance(place, int) and place < len(names) else None
                if name and name not in self._given.setdefault(target, set()):
                    self._given[target].add(name)
                    self._listed[target[0]] = None
                    noted = True
        return noted

    def _may_list(self, module: Module, function: str) -> bool:
        return ((module.name, function) in self._given
                or not (LISTINGS | self._returning_names).isdisjoint(module.names[function]))

    def _held(self, module: Module, function: str) -> set[str]:
        """The variables of ``function`` that hold conversations."""
        nodes = [node for node in module.everything(function)
                 if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor))]
        held = set(self._given.get((module.name, function), ()))
        while True:
            before = len(held)
            for node in nodes:
                if isinstance(node, (ast.For, ast.AsyncFor)):
                    if self._is_listing(node.iter, held, module, function):
                        held |= _filled(node)
                elif node.value is not None and self._is_listing(node.value, held, module, function):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    held |= {target.id for target in targets if isinstance(target, ast.Name)}
            if len(held) == before:
                return held

    def loops(self, module: Module) -> Iterator[tuple[str, list[ast.AST]]]:
        """``(function, what runs per conversation)`` for each loop of ``module``."""
        for name, own in module.own.items():
            if not self._may_list(module, name):
                continue
            loops = [node for node in own if isinstance(node, (ast.For, ast.AsyncFor, *_COMPREHENSIONS))]
            held = self._held(module, name)
            for node in loops:
                if isinstance(node, (ast.For, ast.AsyncFor)):
                    if self._is_listing(node.iter, held, module, name):
                        yield name, node.body
                elif self._is_listing(node.generators[0].iter, held, module, name):
                    first, *more = node.generators
                    made = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
                    yield name, [*made, *first.ifs, *more]

    def content_loops(self) -> dict[str, tuple[str, ...]]:
        """Every function whose loop over conversations reads their content → one path to the read."""
        # The syntax trees hold no garbage; collecting while they are built took a third of the time.
        collecting = gc.isenabled()
        gc.disable()
        try:
            self._find_listings()
            found: dict[str, tuple[str, ...]] = {}
            for name in self._listed:
                module = self.module(name)
                for function, body in self.loops(module):
                    path = self.reaches(body, module, function)
                    if path is not None:
                        found.setdefault(f"{name}:{function}", path)
            return found
        finally:
            if collecting:
                gc.enable()


def _filled(loop: ast.AST) -> set[str]:
    """The variables a loop puts one entry per turn into."""
    names = set()
    for node in ast.walk(loop):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _FILLS
                and isinstance(node.func.value, ast.Name)):
            names.add(node.func.value.id)
        elif isinstance(node, ast.Assign):
            names |= {target.value.id for target in node.targets
                      if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)}
    return names


@lru_cache(maxsize=None)
def _texts() -> dict[str, str]:
    texts = {}
    for path in (ROOT / "openprogram").rglob("*.py"):
        parts = path.relative_to(ROOT).with_suffix("").parts
        name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        texts[name] = path.read_text(encoding="utf-8")
    return texts
