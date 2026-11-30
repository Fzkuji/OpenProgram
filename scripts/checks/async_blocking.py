"""No blocking call inside an ``async def`` in the Worker.

A blocking call in a coroutine stops the event loop: every reply and socket
push waits while it runs. This check reads ``openprogram/`` with ``ast`` and
reports calls from an explicit list (``time.sleep``, ``requests.get``,
``subprocess.run`` and the like) made directly in an ``async def`` body.
A call inside a nested ``def`` or ``lambda`` is not reported: that is how
work is handed to ``asyncio.to_thread`` or an executor.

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
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from typing import Iterable, Sequence

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "openprogram"
BASELINE = ROOT / "scripts" / "checks" / "async_blocking_baseline.json"
BASELINE_FROM_ROOT = BASELINE.relative_to(ROOT).as_posix()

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
})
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
    return dotted if dotted == "input" else None


def _direct_calls(function: ast.AsyncFunctionDef) -> Iterable[ast.Call]:
    """Calls that run on the event loop when the coroutine runs."""
    stack: list[ast.AST] = [*function.args.defaults, *function.args.kw_defaults, *function.body]
    stack = [node for node in stack if node is not None]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def hits(source: str, path: str = "<source>") -> list[tuple[int, str]]:
    """(line, call) for each blocking call made directly inside an ``async def``."""
    tree = ast.parse(source, filename=path)
    lines = source.splitlines()
    aliases = _aliases(tree)
    found: list[tuple[int, str]] = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.AsyncFunctionDef):
            continue
        for call in _direct_calls(function):
            name = _qualified(call, aliases)
            if name not in BLOCKING:
                continue
            last = getattr(call, "end_lineno", None) or call.lineno
            above = lines[call.lineno - 2] if call.lineno >= 2 else ""
            own = lines[call.lineno - 1:last]
            if any(_ALLOW.search(line) for line in own) or (
                    above.lstrip().startswith("#") and _ALLOW.search(above)):
                continue
            found.append((call.lineno, name))
    return sorted(found)


def counts_for(paths: Iterable[str], root: Path = ROOT) -> tuple[Baseline, dict[str, list[tuple[int, str]]]]:
    counts: Baseline = {}
    detail: dict[str, list[tuple[int, str]]] = {}
    for path in paths:
        file = root / path
        if not file.is_file():
            continue
        found = hits(file.read_text(encoding="utf-8"), path)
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


def _git_show(revision: str, root: Path) -> str | None:
    done = subprocess.run(["git", "show", f"{revision}:{BASELINE_FROM_ROOT}"], cwd=root,
                          capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else None


def list_raises(since: str | None, root: Path = ROOT) -> int:
    log = ["git", "log", "--format=%H%x09%ad%x09%s", "--date=short"]
    if since:
        log.append(f"--since={since}")
    commits = subprocess.run([*log, "--", BASELINE_FROM_ROOT], cwd=root, check=True,
                             capture_output=True, text=True).stdout.splitlines()
    total = 0
    for line in commits:
        sha, date, subject = line.split("\t", 2)
        before = _git_show(f"{sha}^", root)
        if before is None:
            continue  # the commit that created the baseline
        found = raises(load_baseline(before), load_baseline(_git_show(sha, root)))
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
    counts, detail = counts_for(scope)
    raised, lowered = compare(counts, baseline, scope)
    for path, call, count, allowed in raised:
        print(f"{path}: {call} {count}, the baseline allows {allowed}", file=sys.stderr)
        for line, name in detail.get(path, []):
            if name == call:
                print(f"  {path}:{line} {call}() blocks the event loop inside async def", file=sys.stderr)
    if raised:
        print("\nRun it with asyncio.to_thread(...) or use the async client; if it is fine where it is, "
              "mark the line `# blocking-ok: <reason>`. The baseline is raised only by editing "
              f"{BASELINE_FROM_ROOT}, with the reason in the commit.", file=sys.stderr)
    if lowered:
        if arguments.lower:
            BASELINE.write_text(format_baseline(lower(baseline, counts, scope)), encoding="utf-8")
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
