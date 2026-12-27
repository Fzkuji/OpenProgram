"""No blocking call inside an ``async def`` in the Worker.

A blocking call in a coroutine stops the event loop: every reply and socket
push waits while it runs. This check reads ``openprogram/`` with ``ast`` and
reports what an ``async def`` body does itself:

* a call from an explicit list: ``time.sleep``, ``requests.get``,
  ``subprocess.run``, ``open``, ``shutil.copy``, ``sqlite3.connect`` and the like;
* a method that reads or writes a file (``path.read_text()``) or runs SQL
  (``connection.execute()``);
* a store: a call of a function named like ``get_trace_store`` or
  ``default_db``, whose first call opens its database, and a method of what it
  returned. An awaited method is the store's own asynchronous one;
* an ``import`` of a module that the Worker's start does not load, since the
  first caller then reads and runs it.

A call inside a nested ``def`` or ``lambda`` is not reported: that is how
work is handed to ``asyncio.to_thread`` or an executor. A call that a helper
function hides is found by the tests of the server
(``tests/support/loop_guard.py``).

The hits that existed when the check was turned on are recorded per file in
``async_blocking_baseline.json``; a file's count may only fall
(docs/reference/design/ui/performance-architecture.html). A call that is
fine where it is (a bounded wait in a shutdown path) carries
``# blocking-ok: <reason>`` on its line or the line above.

    python -m scripts.checks.async_blocking [paths...]   check these files (default: all of openprogram/)
    python -m scripts.checks.async_blocking --lower ...  also lower entries that fell
    python -m scripts.checks.async_blocking --raises [--since "1 week ago"]
                                                         list every commit that raised an entry
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from contextlib import nullcontext
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from typing import Callable, Iterable, Sequence

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))
from scripts.testing.file_facts import cached_reader  # noqa: E402

PACKAGE = "openprogram"
BASELINE = ROOT / "scripts" / "checks" / "async_blocking_baseline.json"
BASELINE_FROM_ROOT = BASELINE.relative_to(ROOT).as_posix()
#: What the tests of the server reached (tests/support/loop_guard.py), in the same form.
REACHED_FROM_ROOT = "tests/support/loop_guard_baseline.json"

_HTTP_VERBS = ("get", "post", "put", "patch", "delete", "head", "options", "request")
BLOCKING = frozenset({
    "time.sleep",
    *(f"requests.{verb}" for verb in _HTTP_VERBS),
    *(f"httpx.{verb}" for verb in (*_HTTP_VERBS, "stream")),
    "urllib.request.urlopen",
    "subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output",
    "subprocess.getoutput", "subprocess.getstatusoutput",
    "os.system", "os.popen", "os.wait", "os.waitpid",
    "webbrowser.open", "webbrowser.open_new", "webbrowser.open_new_tab",
    "socket.create_connection", "socket.getaddrinfo", "socket.gethostbyname",
    "input",
    "open", "io.open", "os.open", "os.listdir", "os.scandir", "os.walk", "os.mkdir", "os.makedirs",
    "os.remove", "os.unlink", "os.rmdir", "os.removedirs", "os.rename", "os.replace", "os.fsync",
    "shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.copytree", "shutil.move", "shutil.rmtree",
    "shutil.make_archive", "shutil.unpack_archive",
    "tempfile.mkstemp", "tempfile.mkdtemp", "tempfile.TemporaryDirectory",
    "tempfile.TemporaryFile", "tempfile.NamedTemporaryFile",
    "sqlite3.connect",
})
#: Builtins, which need no import.
_BUILTINS = frozenset({"input", "open"})
#: Methods with these names read or write files or a database, whatever they
#: belong to. One of an asynchronous library is awaited, and is not reported.
METHODS = frozenset({
    "read_text", "read_bytes", "write_text", "write_bytes", "iterdir", "rglob", "mkdir", "unlink", "rmdir",
    "execute", "executemany", "executescript", "commit", "fetchone", "fetchall",
})
#: What the rule for names with a prefix writes before the name.
STORE, IMPORT = "store ", "import "
_STORE_GETTER = re.compile(r"_?(?:get|open|default|active)_(?:\w+_)?(?:store|db|database|ledger)$")
#: Not named like stores, and open a database when they are made or first used.
_ALSO_STORES = frozenset({
    "get_abac_policy_engine", "get_dlp_engine", "get_prompt_rollout_manager", "get_sandbox_manager",
})
#: The Worker imports these before it listens; what they import with them is loaded too.
_START = ("openprogram.interfaces.server.server",)
_START_FUNCTIONS = ("create_app", "start_server")
_ALLOW = re.compile(r"#\s*blocking-ok:\s*\S")

Baseline = dict[str, dict[str, int]]  # path -> call -> count


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _aliases(tree: ast.Module) -> dict[str, str]:
    """Local name -> the dotted name it stands for, from the module's imports."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    names[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    names[head] = head
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return names


def _qualified(call: ast.Call, aliases: dict[str, str]) -> str | None:
    dotted = _dotted(call.func)
    if dotted is None:
        return None
    head, _, rest = dotted.partition(".")
    if head in aliases:
        resolved = aliases[head]
        return f"{resolved}.{rest}" if rest else resolved
    return dotted if dotted in _BUILTINS else None


def _own_nodes(function: ast.AsyncFunctionDef) -> Iterable[tuple[ast.AST, bool]]:
    """(node, awaited) for what runs on the event loop when the coroutine runs."""
    stack: list[tuple[ast.AST, bool]] = [
        (node, False) for node in (*function.args.defaults, *function.args.kw_defaults, *function.body) if node]
    while stack:
        node, awaited = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield node, awaited
        waits = isinstance(node, ast.Await)
        stack.extend((child, waits) for child in ast.iter_child_nodes(node))


def _store_getter(call: ast.AST) -> str | None:
    dotted = _dotted(call.func) if isinstance(call, ast.Call) else None
    name = dotted.rsplit(".", 1)[-1] if dotted else ""
    return name if name in _ALSO_STORES or _STORE_GETTER.match(name) else None


def _imported(node: ast.Import | ast.ImportFrom, module: str, package: bool) -> list[str]:
    """The modules an import statement names, and what may be modules in them."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    base = node.module or ""
    if node.level:
        parts = module.split(".")
        parts = parts[:len(parts) - node.level + package]
        base = ".".join([*parts, base] if base else parts)
    return [base, *(f"{base}.{alias.name}" for alias in node.names)]


def _module_name(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".").removesuffix(".__init__")


def hits(source: str, path: str = "<source>", started: frozenset[str] | None = None) -> list[tuple[int, str]]:
    """(line, what) for each blocking call made directly inside an ``async def``.

    ``started``: the modules loaded at the start (:func:`startup_modules`);
    without them, imports are not looked at.
    """
    if "async def" not in source:
        return []
    tree = ast.parse(source, filename=path)
    lines = source.splitlines()
    aliases = _aliases(tree)
    found: list[tuple[int, str]] = []

    def report(node: ast.AST, name: str) -> None:
        last = getattr(node, "end_lineno", None) or node.lineno
        above = lines[node.lineno - 2] if node.lineno >= 2 else ""
        own = lines[node.lineno - 1:last]
        if not (any(_ALLOW.search(line) for line in own) or (
                above.lstrip().startswith("#") and _ALLOW.search(above))):
            found.append((node.lineno, name))

    for function in ast.walk(tree):
        if not isinstance(function, ast.AsyncFunctionDef):
            continue
        nodes = list(_own_nodes(function))
        #: Local names that hold a store, by the function that returned it.
        stores = {target.id: getter for node, _ in nodes if isinstance(node, ast.Assign)
                  for getter in [_store_getter(node.value)] if getter
                  for target in node.targets if isinstance(target, ast.Name)}
        for node, awaited in nodes:
            if isinstance(node, (ast.Import, ast.ImportFrom)) and started is not None:
                named = _imported(node, _module_name(path), path.endswith("__init__.py"))
                first = named if isinstance(node, ast.Import) else named[:1]
                for module in first:
                    if module.split(".")[0] not in sys.stdlib_module_names and module not in started:
                        report(node, IMPORT + module)
            if not isinstance(node, ast.Call):
                continue
            name = _qualified(node, aliases)
            if name in BLOCKING:
                report(node, name)
                continue
            if awaited:
                continue
            getter = _store_getter(node)
            if getter:
                report(node, STORE + getter)
            elif isinstance(node.func, ast.Attribute):
                owner = node.func.value
                store = stores.get(owner.id) if isinstance(owner, ast.Name) else _store_getter(owner)
                if store:
                    report(node, f"{STORE}{store}.{node.func.attr}")
                elif node.func.attr in METHODS:
                    report(node, f".{node.func.attr}")
    return sorted(found)


def _runs_at_import(body: Iterable[ast.AST]) -> Iterable[ast.Import | ast.ImportFrom]:
    stack = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
            stack.extend(node.orelse)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        elif isinstance(node, (ast.stmt, ast.ExceptHandler)):
            stack.extend(ast.iter_child_nodes(node))


def startup_modules(root: Path = ROOT) -> frozenset[str]:
    """Follow the Worker's startup imports anew, reusing each unchanged file's own imports."""
    with cached_reader(_imports_of, checker=__file__) as lookup:
        return _startup_modules(root, lookup)


def _startup_modules(root: Path, lookup: Callable[[str, str], list[str]]) -> frozenset[str]:
    loaded: set[str] = set()
    missing: set[str] = set()
    waiting = list(_START)
    while waiting:
        parts = waiting.pop().split(".")
        for end in range(1, len(parts) + 1):
            module = ".".join(parts[:end])
            if module in loaded or module in missing:
                continue
            if parts[0] != PACKAGE:
                loaded.add(module)
                continue
            base = root.joinpath(*parts[:end])
            package = (base / "__init__.py").is_file()
            file = base / "__init__.py" if package else base.with_suffix(".py")
            if not package and not file.is_file():
                missing.add(module)
                continue
            loaded.add(module)
            # Relative imports in a package and a module of the same name differ.
            waiting.extend(lookup(module + "/" if package else module, file.read_text(encoding="utf-8")))
    return frozenset(loaded)


def _imports_of(name: str, source: str) -> list[str]:
    module, package = name.removesuffix("/"), name.endswith("/")
    tree = ast.parse(source)
    bodies = [tree.body]
    if module in _START:
        bodies += [node.body for node in tree.body
                   if isinstance(node, ast.FunctionDef) and node.name in _START_FUNCTIONS]
    return sorted({name for body in bodies for node in _runs_at_import(body)
                   for name in _imported(node, module, package)})


def _all_hits(path: str, source: str) -> list[tuple[int, str]]:
    # What the worker preloads can change without any edit to this file.
    return hits(source, path, frozenset())


def counts_for(paths: Iterable[str], root: Path = ROOT, *, partial: bool = False) -> tuple[Baseline, dict[str, list[tuple[int, str]]]]:
    counts: Baseline = {}
    detail: dict[str, list[tuple[int, str]]] = {}
    started = startup_modules(root)
    # A check of named paths must not evict the rest of the package.
    scan = nullcontext(_all_hits) if partial else cached_reader(_all_hits, checker=__file__)
    with scan as lookup:
        for path in paths:
            file = root / path
            if not file.is_file():
                continue
            source = file.read_text(encoding="utf-8")
            if "async def" not in source:
                continue
            found = [(line, name) for line, name in lookup(path, source)
                     if not (name.startswith(IMPORT) and name[len(IMPORT):] in started)]
            if found:
                detail[path] = found
                counts[path] = dict(Counter(name for _line, name in found))
    return counts, detail


def compare(counts: Baseline, baseline: Baseline, scope: Iterable[str]) -> tuple[list[tuple], list[tuple]]:
    """(raised, lowered) as (path, call, count, allowed) for each file in scope."""
    raised: list[tuple] = []
    lowered: list[tuple] = []
    for path in sorted(set(scope)):
        now, allowed = counts.get(path, {}), baseline.get(path, {})
        for call in sorted(set(now) | set(allowed)):
            count, limit = now.get(call, 0), allowed.get(call, 0)
            if count > limit:
                raised.append((path, call, count, limit))
            elif count < limit:
                lowered.append((path, call, count, limit))
    return raised, lowered


def lower(baseline: Baseline, counts: Baseline, scope: Iterable[str]) -> Baseline:
    """The baseline with entries in scope lowered to their counts; never raised."""
    in_scope = set(scope)
    result: Baseline = {}
    for path, calls in baseline.items():
        kept = {}
        for call, allowed in calls.items():
            value = min(allowed, counts.get(path, {}).get(call, 0)) if path in in_scope else allowed
            if value > 0:
                kept[call] = value
        if kept:
            result[path] = kept
    return result


def raises(before: Baseline, after: Baseline) -> list[tuple[str, str, int, int]]:
    """(path, call, was, count) for entries that grew or appeared."""
    return [(path, call, before.get(path, {}).get(call, 0), count)
            for path, calls in sorted(after.items()) for call, count in sorted(calls.items())
            if count > before.get(path, {}).get(call, 0)]


def format_baseline(baseline: Baseline) -> str:
    ordered = {path: dict(sorted(calls.items())) for path, calls in sorted(baseline.items()) if calls}
    return json.dumps(ordered, indent=2) + "\n"


def load_baseline(text: str | None) -> Baseline:
    return json.loads(text) if text else {}


def package_files(root: Path = ROOT) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in (root / PACKAGE).rglob("*.py"))


def in_package(path: str) -> bool:
    pure = PurePosixPath(path)
    return bool(pure.parts) and pure.parts[0] == PACKAGE and pure.suffix == ".py"


def _git_show(revision: str, root: Path, file: str) -> str | None:
    done = subprocess.run(["git", "show", f"{revision}:{file}"], cwd=root,
                          capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else None


def list_raises(since: str | None, root: Path = ROOT) -> int:
    total = 0
    for file in (BASELINE_FROM_ROOT, REACHED_FROM_ROOT):
        log = ["git", "log", "--format=%H%x09%ad%x09%s", "--date=short"]
        if since:
            log.append(f"--since={since}")
        commits = subprocess.run([*log, "--", file], cwd=root, check=True,
                                 capture_output=True, text=True).stdout.splitlines()
        for line in commits:
            sha, date, subject = line.split("\t", 2)
            before = _git_show(f"{sha}^", root, file)
            if before is None:
                continue  # the commit that created the baseline
            found = raises(load_baseline(before), load_baseline(_git_show(sha, root, file)))
            if not found:
                continue
            total += len(found)
            print(f"{sha[:10]} {date} {subject}")
            for path, call, was, count in found:
                print(f"  {path} {call}: {was} -> {count}")
    print(f"{total} raised entries" if total else "no baseline raises")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.checks.async_blocking",
                                     description="Blocking calls inside async def, against a baseline.")
    parser.add_argument("paths", nargs="*", help="files to check (default: all of openprogram/)")
    parser.add_argument("--lower", action="store_true", help="lower baseline entries that fell")
    parser.add_argument("--raises", action="store_true", help="list commits that raised an entry")
    parser.add_argument("--since", help="with --raises: only commits since this date")
    arguments = parser.parse_args(argv)
    if arguments.raises:
        return list_raises(arguments.since)

    baseline = load_baseline(BASELINE.read_text(encoding="utf-8") if BASELINE.is_file() else None)
    if arguments.paths:
        scope = sorted({Path(path).as_posix().removeprefix("./") for path in arguments.paths if in_package(path)})
    else:
        scope = sorted(set(package_files()) | set(baseline))
    counts, detail = counts_for(scope, ROOT, partial=bool(arguments.paths))
    raised, lowered = compare(counts, baseline, scope)
    for path, call, count, allowed in raised:
        print(f"{path}: {call} {count}, the baseline allows {allowed}", file=sys.stderr)
        for line, name in detail.get(path, []):
            if name == call:
                print(f"  {path}:{line} {name} blocks the event loop inside async def", file=sys.stderr)
    if raised:
        print("\nRun it with asyncio.to_thread(...) or use the async client; if it is fine where it is, "
              "mark the line `# blocking-ok: <reason>`. The baseline is raised only by editing "
              f"{BASELINE_FROM_ROOT}, with the reason in the commit.", file=sys.stderr)
    if lowered:
        if arguments.lower:
            BASELINE.write_text(format_baseline(lower(baseline, counts, scope)), encoding="utf-8", newline="\n")
            print(f"lowered {len(lowered)} entries in {BASELINE_FROM_ROOT}")
        else:
            print(f"{len(lowered)} baseline entries fell; lower them so they cannot come back:")
            for path, call, count, allowed in lowered:
                print(f"  {path} {call}: {allowed} -> {count}")
            print("  python -m scripts.checks.async_blocking --lower " + " ".join(sorted({e[0] for e in lowered})))
    print(f"async blocking check: {len(scope)} files, {len(raised)} raised, {len(lowered)} fell")
    return 1 if raised else 0


if __name__ == "__main__":
    sys.exit(main())
