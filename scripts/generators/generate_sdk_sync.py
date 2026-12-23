"""Write the blocking resource namespaces of the remote client from the asynchronous ones.

    python -m scripts.generators.generate_sdk_sync

Each class in ``openprogram/interfaces/sdk/resources/`` gets a blocking twin
in ``openprogram/interfaces/sdk/sync_resources.py``: the same methods, the
same signatures and docstrings, each running the asynchronous method on the
client's private loop. A stream becomes an iterator.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "openprogram/interfaces/sdk/resources"
TARGET = ROOT / "openprogram/interfaces/sdk/sync_resources.py"
_IMPORTS = {
    "Any": "typing", "Sequence": "typing", "Iterator": "typing",
    "DEFAULT_MAX_FRAME_BYTES": "openprogram.interfaces.sdk.connection",
}


def _blocking_name(name: str) -> str:
    return name.removeprefix("Async")


def _is_stream(fn: ast.AsyncFunctionDef) -> bool:
    return any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in ast.walk(fn))


def _param(arg: ast.arg, default: ast.expr | None, prefix: str = "") -> str:
    text = prefix + arg.arg
    if arg.annotation is not None:
        text += f": {ast.unparse(arg.annotation)}"
        if default is not None:
            text += f" = {ast.unparse(default)}"
    elif default is not None:
        text += f"={ast.unparse(default)}"
    return text


def _params(a: ast.arguments) -> list[str]:
    positional = a.posonlyargs + a.args
    defaults = [None] * (len(positional) - len(a.defaults)) + list(a.defaults)
    out = [_param(arg, default) for arg, default in zip(positional, defaults)]
    if a.posonlyargs:
        out.insert(len(a.posonlyargs), "/")
    if a.vararg:
        out.append(_param(a.vararg, None, "*"))
    elif a.kwonlyargs:
        out.append("*")
    out += [_param(arg, default) for arg, default in zip(a.kwonlyargs, a.kw_defaults)]
    if a.kwarg:
        out.append(_param(a.kwarg, None, "**"))
    return out


def _signature(fn: ast.AsyncFunctionDef, used: set[str]) -> tuple[str, str]:
    params = _params(fn.args)
    args = ", ".join(params)
    if len(f"    def {fn.name}({args}) -> dict[str, Any]:") > 100:
        args = "\n" + "".join(f"        {param},\n" for param in params) + "    "
    returns = ""
    if fn.returns is not None:
        node = fn.returns
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id == "AsyncIterator"):
            node = ast.Subscript(value=ast.Name("Iterator"), slice=node.slice)
        returns = f" -> {ast.unparse(node)}"
    for part in (fn.args, fn.returns):
        if part is None:
            continue
        for node in ast.walk(part):
            if isinstance(node, ast.Name):
                used.add("Iterator" if node.id == "AsyncIterator" else node.id)
    return args, returns


def _forward(fn: ast.AsyncFunctionDef) -> str:
    a = fn.args
    parts = [arg.arg for arg in a.posonlyargs + a.args if arg.arg != "self"]
    if a.vararg:
        parts.append(f"*{a.vararg.arg}")
    parts += [f"{arg.arg}={arg.arg}" for arg in a.kwonlyargs]
    if a.kwarg:
        parts.append(f"**{a.kwarg.arg}")
    return ", ".join(parts)


def _children(cls: ast.ClassDef) -> list[tuple[str, str]]:
    out = []
    for node in cls.body:
        if isinstance(node, ast.FunctionDef) and node.name == "__init__":
            for stmt in node.body:
                if (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)
                        and isinstance(stmt.value.func, ast.Name)):
                    out.append((stmt.targets[0].attr, stmt.value.func.id))
    return out


def _class(cls: ast.ClassDef, used: set[str]) -> str:
    name = _blocking_name(cls.name)
    lines = [f"class {name}(Blocking):"]
    doc = ast.get_docstring(cls) or ""
    lines.append(f'    """{doc}"""' if doc else f'    """The blocking face of {cls.name}."""')
    children = _children(cls)
    if children:
        lines += ["", "    def __init__(self, loop: _Loop, inner: Any) -> None:",
                  "        super().__init__(loop, inner)"]
        lines += [f"        self.{attr} = {_blocking_name(child)}(loop, inner.{attr})"
                  for attr, child in children]
        used.add("Any")
    for fn in cls.body:
        if not isinstance(fn, ast.AsyncFunctionDef) or fn.name.startswith("_"):
            continue
        args, returns = _signature(fn, used)
        lines += ["", f"    def {fn.name}({args}){returns}:"]
        doc = ast.get_docstring(fn, clean=False)
        if doc:
            lines.append(f'        """{doc}"""')
        forwarded = _forward(fn)
        call = f"self._inner.{fn.name}({forwarded})"
        if len(call) > 70:
            call = (f"self._inner.{fn.name}(\n"
                    + "".join(f"            {part},\n" for part in forwarded.split(", "))
                    + "        )")
        if _is_stream(fn):
            lines.append(f"        return iter_blocking(self._loop, {call})")
        else:
            lines.append(f"        return self._loop.call({call})")
    return "\n".join(lines)


def _namespaces() -> list[tuple[str, str, str]]:
    tree = ast.parse((SOURCE / "__init__.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ResourceNamespaces")
    out = []
    body = cls.body
    for index, node in enumerate(body):
        if isinstance(node, ast.AnnAssign):
            doc = body[index + 1].value.value if index + 1 < len(body) and isinstance(body[index + 1], ast.Expr) else ""
            out.append((node.target.id, ast.unparse(node.annotation), doc))
    return out


def render() -> str:
    used: set[str] = set()
    classes = []
    for path in sorted(SOURCE.glob("*.py")):
        if path.name.startswith("_"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        classes += [_class(node, used) for node in tree.body
                    if isinstance(node, ast.ClassDef) and node.name.startswith("Async")]
    namespaces = _namespaces()
    mixin = ["class BlockingNamespaces:",
             '    """The resource namespaces of :class:`OpenProgram`, one attribute each."""', ""]
    for attr, cls, doc in namespaces:
        mixin += [f"    {attr}: {_blocking_name(cls)}", f'    """{doc}"""']
    mixin += ["", "    def _attach_resources(self) -> None:"]
    mixin += [f"        self.{attr} = {_blocking_name(cls)}(self._loop, self._client.{attr})"
              for attr, cls, _doc in namespaces]
    used.discard("self")
    unknown = sorted(name for name in used if name not in _IMPORTS and not name[0].islower()
                     and name not in {"None"})
    if unknown:
        raise SystemExit(f"generate_sdk_sync: no import known for {unknown}")
    by_module: dict[str, list[str]] = {}
    for name in sorted(used & set(_IMPORTS)):
        by_module.setdefault(_IMPORTS[name], []).append(name)
    header = ['"""The blocking resource namespaces of :class:`OpenProgram`.',
              "",
              "Generated from ``openprogram/interfaces/sdk/resources/`` by",
              "``python -m scripts.generators.generate_sdk_sync``; do not edit by hand.",
              '"""',
              "from __future__ import annotations",
              ""]
    for module in sorted(by_module, key=lambda m: (m != "typing", m)):
        header.append(f"from {module} import {', '.join(by_module[module])}")
    header += ["from openprogram.interfaces.sdk._loop import Blocking, _Loop, iter_blocking", ""]
    names = sorted([_blocking_name(c.split("(")[0].removeprefix("class ")) for c in classes]
                   + ["BlockingNamespaces"])
    names = sorted({c.split("(")[0].removeprefix("class ") for c in classes} | {"BlockingNamespaces"})
    footer = ["__all__ = ["] + [f'    "{n}",' for n in names] + ["]"]
    return "\n".join(header) + "\n\n" + "\n\n\n".join(classes + ["\n".join(mixin)]) + "\n\n\n" + "\n".join(footer) + "\n"


def main() -> None:
    TARGET.write_text(render(), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
