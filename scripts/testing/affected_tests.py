"""Choose the tests that cover a change instead of running the whole suite.

Usage (from the repository root):

    python -m scripts.testing.affected_tests                 # working tree vs HEAD
    python -m scripts.testing.affected_tests --base dev~3    # changes since a revision
    python -m scripts.testing.affected_tests path/a.py ...   # explicit paths
    python -m scripts.testing.affected_tests --explain       # why each test was picked
    python -m scripts.testing.affected_tests --run           # run the selection
    python -m scripts.testing.affected_tests --run --slow    # include slow tests
    python -m scripts.testing.affected_tests --run --report FILE  # results as JSON

The gate adds ``--stage first`` or ``rest`` with ``--plan FILE``, to stop after what
fails soonest, and ``--earlier FILE``, to leave out what earlier runs prove for this tree.

Python, by what tests executed: ``--run`` records which functions and lines of
the repository each test file executes (``record_executed.py``), and a change
selects the test files that executed what it changes (``executed_code.py``).
The import graph below, the wider rule, decides for a test file without a
record of its present text, for one that starts Python processes whose code is
not recorded, and for what a program that is not Python reads. Contracts,
changed tests, tests that name a changed file, tests named after a changed
module and those under a changed ``conftest.py`` always run.

Python, by imports: a static import graph of ``openprogram/``, ``tests/`` and ``scripts/``
(``import`` statements, relative imports, ``from package import submodule``,
and dotted string literals such as ``importlib.import_module("...")`` or
``monkeypatch.setattr("openprogram.x.y.name", ...)``, plus source paths that
tests read as text); ``source_facts.py`` reads each file once and keeps what it
found by content. From each changed module the selector walks reverse
imports for a bounded number of steps and does not walk through hub modules
(modules imported by very many files), because nearly every test reaches the
core through some hub. Test files named after a changed module are added, and
changed test files always run. Any non-empty change, wherever it is, runs the
contract tests.

Named paths: a file no import reaches (an application's source, a workflow, a
lockfile, a data file) selects the tests that name it or a folder it is in,
directly or in a helper they use. ``not covered by any selection rule`` lists
what no test names.

Web: the same walk over ``apps/web`` imports; Web tests also count path
strings they read or bundle (``readFile``, ``esbuild`` entry points). Any
``.ts``/``.tsx`` change adds ``tsc --noEmit``. A worktree has no
``node_modules``: ``--run`` clones them from the main checkout (never links),
also when a selected Python test shells out to node. Checks that cannot run
are left out, named by count, and the exit status is 2.

Interactive CLI: changes to sources, tests, build configuration or workspace
dependencies run the full Vitest suite (two workers) and TypeScript check.
Each tool runs directly from the locked installation with a temporary HOME.

Docs: every change runs ``scripts.docs_site.check`` over the same scope, so a
code change is told which pages it may have outdated. A change under ``docs/``
also runs the tests that read ``docs/`` or import ``scripts.docs_site``.

Performance gates: changed Web sources run ESLint with the ratchet
(``apps/web/scripts/lint/ratchet.mjs``, only those files; a change to the
rules, the config or the baseline lints everything), and changed modules
under ``openprogram/`` run ``scripts.checks.async_blocking`` on those files.

Slow tests (``@pytest.mark.slow``: building a real bundle, cross-compiling,
starting real processes for many seconds) are left out of a selection unless
their own file changed or ``--slow`` is given; the full suite and CI run them.

A real change must select tests. An empty selection, a Web run with zero
tests, or a CLI run with no passing tests is a failure.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from functools import cache, cached_property
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Iterable

from scripts.testing import executed_code
from scripts.testing.record_executed import FOLDER_VARIABLE
from scripts.testing.source_facts import TOP_FOLDERS, Facts, facts_of, module_name

ROOT = Path(__file__).resolve().parents[2]

PYTHON_ROOTS = ("openprogram", "tests", "scripts")
CLI_ROOT = "apps/cli"
WEB_ROOT = "apps/web"
WEB_TESTS = "apps/web/tests"
CONTRACTS = "tests/contracts"
LIVE_TESTS = "tests/live"

# A module imported by more files than this is a hub: reaching it does not
# select everything behind it. Measured on this repository: the import
# fan-in has a long tail (most modules < 10 importers, a few hundred-plus),
# and walking through the tail selects about 90% of all test files.
HUB_FAN_IN = 25
# How many of the test files that a change reaches most directly run in the first part.
MOST_DIRECT = 30
# So many test files run for one changed function, when as many executed it. Imports leading
# to fewer, further ones are added; imports leading to more, all of those that executed it run.
ENOUGH_TESTS = 25
# Reverse-import steps from a changed module to a test file. One step is a
# test that imports the module; two is a test that imports an importer.
MAX_DEPTH = 3
# A changed hub reaches hundreds of importers; from it the walk takes fewer steps.
HUB_START_DEPTH = 2
# Web modules are smaller and more numerous; the same rule applies.
WEB_HUB_FAN_IN = 25
WEB_MAX_DEPTH = 3

CHANGED_TEST = "changed test file"

# Module names too generic to identify a test by file name.
GENERIC_STEMS = {
    "__init__", "__main__", "base", "common", "core", "types", "utils", "util",
    "helpers", "models", "model", "schema", "_schema", "config", "constants",
    "errors", "main", "service", "shared", "store", "state", "registry", "api",
    "runner", "server", "client", "worker", "context", "session", "tools",
    "manager", "handlers", "routes", "index", "app", "page", "support",
}

WEB_SOURCE_SUFFIXES = (".ts", ".tsx", ".mjs", ".js", ".mts", ".cjs", ".jsx")
WEB_RESOLVE_SUFFIXES = ("", ".ts", ".tsx", ".mjs", ".js", "/index.ts", "/index.tsx", "/index.js")

# npm hoists TypeScript, while Vitest is installed in the CLI workspace.
# Invoke the locked entries directly, without npm or global PATH fallback:
# npx is a .cmd file on Windows, which subprocess does not find.
CLI_VITEST = "node_modules/vitest/vitest.mjs"
CLI_TSC = "../../node_modules/typescript/bin/tsc"
WEB_TYPECHECK = ["node", CLI_TSC, "--noEmit", "-p", "."]
REQUIRED_NODE_TREE = "node_modules"
EXIT_UNAVAILABLE = 2
PROCESSES_VARIABLE = "OPENPROGRAM_TEST_PROCESSES"
# A test over its time limit ends its process, which pytest-xdist replaces and
# names the test. After this many pytest-xdist stops, and what is left has not run.
WORKER_RESTARTS = 50
# Checks that answer for their whole application and take minutes.
REUSABLE_COMMANDS = ("tsc", "CLI Vitest", "CLI tsc")
# A Python test that needs node and its packages says one of these.
_NEEDS_NODE = re.compile(r"""@electron/|node_modules|["'](?:node|npx|npm)["']""")


# ---------------------------------------------------------------- git input


def _git(root: Path, *arguments: str) -> list[str]:
    output = subprocess.run(
        ["git", *arguments], cwd=root, check=True, capture_output=True, text=True
    ).stdout
    return [line for line in output.splitlines() if line.strip()]


def is_linked_worktree(root: Path) -> bool:
    absolute = _git(root, "rev-parse", "--absolute-git-dir")[0]
    return Path(absolute) != (root / _git(root, "rev-parse", "--git-common-dir")[0]).resolve()


def changed_files(root: Path, base: str | None = None) -> list[str]:
    """Files changed against ``base`` (default HEAD), plus untracked files.

    A moved file lists both its old and new path. ``--base`` in the main
    checkout means the committed range only: the dirty tree there belongs to
    other sessions.
    """
    if base and not is_linked_worktree(root):
        return sorted(_git(root, "diff", "--name-only", "--no-renames", base, "HEAD"))
    paths = set(_git(root, "diff", "--name-only", "--no-renames", base or "HEAD"))
    paths.update(_git(root, "ls-files", "--others", "--exclude-standard"))
    return sorted(paths)


def branch_point(root: Path, trunk: str = "dev") -> str | None:
    """Where this branch left ``trunk``, or None when it holds nothing of its own."""
    done = subprocess.run(["git", "merge-base", "HEAD", trunk], cwd=root, capture_output=True, text=True)
    point = done.stdout.strip()
    if done.returncode != 0 or point == _git(root, "rev-parse", "HEAD")[0]:
        return None
    return point


def repository_files(root: Path) -> list[str]:
    paths = set(_git(root, "ls-files", "--", *PYTHON_ROOTS, WEB_ROOT))
    paths.update(
        _git(root, "ls-files", "--others", "--exclude-standard", "--", *PYTHON_ROOTS, WEB_ROOT)
    )
    return sorted(path for path in paths if (root / path).is_file())


# ------------------------------------------------------------ python graph


def is_python_test(path: str) -> bool:
    pure = PurePosixPath(path)
    return (
        pure.parts[0] == "tests"
        and pure.suffix == ".py"
        and pure.name.startswith("test_")
    )


def is_live_test(path: str) -> bool:
    pure = PurePosixPath(path)
    return len(pure.parts) >= 2 and pure.parts[:2] == ("tests", "live")


@dataclass
class PythonGraph:
    modules: dict[str, str]  # dotted name -> path
    imports: dict[str, set[str]]  # path -> imported paths
    references: dict[str, set[str]]  # path -> non-Python repository paths it names
    imports_docs_site: set[str]

    @cached_property
    def importers(self) -> dict[str, set[str]]:
        reverse: dict[str, set[str]] = {}
        for source, targets in self.imports.items():
            for target in targets:
                reverse.setdefault(target, set()).add(source)
        return reverse


def _imported_names(facts: Facts) -> set[str]:
    return {name for found in facts.imports for name in found.modules()} | set(facts.dotted)


def build_python_graph(root: Path, files: Iterable[str]) -> PythonGraph:
    python_files = {
        path for path in files
        if path.endswith(".py") and PurePosixPath(path).parts[0] in PYTHON_ROOTS
    }
    modules = {module_name(path): path for path in python_files}
    imports: dict[str, set[str]] = {path: set() for path in sorted(python_files)}
    references: dict[str, set[str]] = {}
    docs_site_users: set[str] = set()

    @cache
    def resolve(name: str) -> str | None:
        while name:
            if name in modules:
                return modules[name]
            name = name.rpartition(".")[0]
        return None

    for path, facts in facts_of(root, sorted(python_files)).items():
        names = _imported_names(facts)
        # Exact module first: "from pkg import sub" names pkg.sub; when that is
        # not a module, the longest module prefix is the target.
        targets = {target for name in names if (target := resolve(name))}
        targets.update(python_files.intersection(facts.paths))
        targets.discard(path)
        imports[path] = targets
        references[path] = set(facts.paths) - python_files
        if any(name.startswith("scripts.docs_site") for name in names) or any(
                name == "scripts/docs_site" or name.startswith("scripts/docs_site/") for name in facts.paths):
            docs_site_users.add(path)
    return PythonGraph(modules, imports, references, docs_site_users)


# --------------------------------------------------------------- web graph

_REPOSITORY_PATH = tuple(f"{folder}/" for folder in TOP_FOLDERS)

_WEB_SPECIFIER = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+|\brequire\s*\(\s*)(['"])([^'"\n]+)\1"""
)
_WEB_LITERAL = re.compile(r"""(['"`])((?:\.{1,2}/|@/)?[\w@.\-\[\]]+(?:/[\w@.\-\[\]]+)+)\1""")


def _web_resolve(root: Path, base_directory: str, specifier: str, known: set[str]) -> str | None:
    if specifier.startswith("@/"):
        candidate = f"{WEB_ROOT}/{specifier[2:]}"
    elif specifier.startswith("."):
        candidate = posixpath.normpath(f"{base_directory}/{specifier}")
    else:
        candidate = f"{WEB_ROOT}/{specifier}"
    for suffix in WEB_RESOLVE_SUFFIXES:
        if f"{candidate}{suffix}" in known:
            return f"{candidate}{suffix}"
    return None


@dataclass
class WebGraph:
    imports: dict[str, set[str]]
    outside: dict[str, set[str]]  # path -> repository paths outside apps/web it names

    @cached_property
    def importers(self) -> dict[str, set[str]]:
        reverse: dict[str, set[str]] = {}
        for source, targets in self.imports.items():
            for target in targets:
                reverse.setdefault(target, set()).add(source)
        return reverse


def is_web_test(path: str) -> bool:
    return path.startswith(f"{WEB_TESTS}/") and path.endswith(".test.mjs")


def build_web_graph(root: Path, files: Iterable[str]) -> WebGraph:
    web_files = [
        path for path in files
        if path.startswith(f"{WEB_ROOT}/") and "/node_modules/" not in path
        and "/.next/" not in path
    ]
    known = set(web_files)
    imports: dict[str, set[str]] = {}
    outside: dict[str, set[str]] = {}
    for path in web_files:
        if not path.endswith(WEB_SOURCE_SUFFIXES):
            continue
        try:
            text = (root / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        directory = str(PurePosixPath(path).parent)
        targets: set[str] = set()
        specifiers = {match.group(2) for match in _WEB_SPECIFIER.finditer(text)}
        if path.startswith(f"{WEB_TESTS}/"):
            # Tests also read sources as text and bundle entry points by path.
            specifiers |= {match.group(2) for match in _WEB_LITERAL.finditer(text)}
        for specifier in specifiers:
            target = _web_resolve(root, directory, specifier, known)
            if target is None and specifier.startswith("./") and path.startswith(f"{WEB_TESTS}/"):
                # esbuild stdin entries in tests resolve from the Web root.
                target = _web_resolve(root, WEB_ROOT, specifier, known)
            if target and target != path:
                targets.add(target)
            elif target is None and "/" in specifier:
                # Read from its own folder, from apps/web or from the root.
                named = {posixpath.normpath(f"{base}{specifier}") for base in (f"{directory}/", f"{WEB_ROOT}/", "")}
                outside.setdefault(path, set()).update(
                    one for one in named if one.startswith(_REPOSITORY_PATH) and not one.startswith(f"{WEB_ROOT}/"))
        imports[path] = targets
    return WebGraph(imports, outside)


# ---------------------------------------------------------------- selection


@dataclass
class Selection:
    python_tests: dict[str, str] = field(default_factory=dict)  # path -> reason
    web_tests: dict[str, str] = field(default_factory=dict)
    typecheck: list[str] = field(default_factory=list)  # files that need tsc
    docs_check: list[str] = field(default_factory=list)  # files the docs check covers
    # Arguments that name the scope for the docs check. None: the paths above.
    docs_scope: list[str] | None = None
    uncovered: list[str] = field(default_factory=list)  # changes no rule covers
    notes: list[str] = field(default_factory=list)
    # Performance gates (docs/reference/design/ui/performance-architecture.html):
    # paths to check, or ["--all"] when the rules or their baseline changed.
    lint_ratchet: list[str] = field(default_factory=list)
    async_blocking: list[str] = field(default_factory=list)
    # A file under apps/web/app/ changed: every shell route still needs an
    # interaction scenario (scripts/testing/perf/coverage.py).
    perf_coverage: bool = False
    cli_changes: list[str] = field(default_factory=list)  # full Vitest suite and tsc
    # Counted work of the main paths (scripts/testing/perf/work_check.py): the
    # Worker's, the page's.
    worker_work: bool = False
    page_work: bool = False
    # Test files that executed what changed, the most direct first.
    direct: list[str] = field(default_factory=list)
    # Test files whose record shows that they executed nothing of the change.
    untouched: list[str] = field(default_factory=list)

    def add_python(self, path: str, reason: str) -> None:
        if not is_live_test(path):
            self.python_tests.setdefault(path, reason)

    def add_web(self, path: str, reason: str) -> None:
        self.web_tests.setdefault(path, reason)


def _reverse_walk(
    starts: dict[str, str],
    importers: dict[str, set[str]],
    is_test,
    hub_fan_in: int,
    max_depth: int,
    hub_start_depth: int | None = None,
) -> dict[str, str]:
    """Breadth-first walk over reverse imports; returns test -> reason chain."""
    found: dict[str, str] = {}
    seen: dict[str, int] = {}
    queue: deque[tuple[str, int, str, int]] = deque()
    for start, origin in starts.items():
        limit = max_depth
        if hub_start_depth is not None and len(importers.get(start, ())) > hub_fan_in:
            limit = min(max_depth, hub_start_depth)
        queue.append((start, 0, origin, limit))
        seen[start] = 0
    while queue:
        node, depth, chain, limit = queue.popleft()
        if depth >= limit:
            continue
        # A hub that is itself the change still selects its direct importers;
        # a hub reached on the way does not expand further.
        if depth > 0 and len(importers.get(node, ())) > hub_fan_in:
            continue
        for importer in sorted(importers.get(node, ())):
            next_chain = f"{chain} <- {importer}"
            if is_test(importer):
                found.setdefault(importer, next_chain)
            if importer not in seen or seen[importer] > depth + 1:
                seen[importer] = depth + 1
                queue.append((importer, depth + 1, next_chain, limit))
    return found


def _tests_named_after(path: str, test_files: Iterable[str]) -> list[str]:
    stem = PurePosixPath(path).stem.lstrip("_")
    if f"_{stem}" in GENERIC_STEMS or stem in GENERIC_STEMS or len(stem) < 5:
        return []
    pattern = re.compile(rf"(?:.*/)?test_{re.escape(stem)}(_[a-z0-9_]+)?\.py")
    return [test for test in test_files if stem in test and pattern.fullmatch(test)]


def _affects_cli(path: str) -> bool:
    # Include removed paths. A deleted test or changed config can alter test discovery.
    if path in {
        "package.json", "package-lock.json", ".npmrc",
        # The CLI imports these Web modules, and keybindings/core reads the action table.
        "apps/web/lib/keybindings/core.ts", "apps/web/lib/vim/vim.ts", "apps/web/lib/models/auto-model.ts",
        "apps/web/lib/git/pull-requests.ts", "apps/web/lib/git/github-problems.ts", "apps/web/components/mcp/mcp-words.ts",
        "openprogram/state/user/keybinding_actions.json",
    }:
        return True
    # The terminal draws the rows of the Web's transcript model.
    if path.startswith("apps/web/lib/chat/transcript/model/"):
        return True
    if not path.startswith(f"{CLI_ROOT}/"):
        return False
    relative = path.removeprefix(f"{CLI_ROOT}/")
    return relative in {"package.json", "package-lock.json", ".npmrc"} or relative.startswith((
        "src/", "tests/", "scripts/", "build.", "tsconfig.", "vitest.", "vite.config.", "esbuild.",
    ))


@dataclass(frozen=True)
class Graphs:
    """What imports and names what in one tree; building them is most of a selection's cost."""

    python: PythonGraph
    web: WebGraph

    @classmethod
    def of(cls, root: Path, files: list[str]) -> Graphs:
        return cls(build_python_graph(root, files), build_web_graph(root, files))


def _conftests_of(path: str, graph: PythonGraph) -> list[str]:
    """The ``conftest.py`` files a file of the tests is part of: itself, or those that load it."""
    if not path.startswith("tests/"):
        return []
    if PurePosixPath(path).name == "conftest.py":
        return [path]
    return sorted(user for user in graph.importers.get(path, ()) if PurePosixPath(user).name == "conftest.py")


def select(
    changed: Iterable[str],
    root: Path = ROOT,
    files: list[str] | None = None,
    graphs: Graphs | None = None,
    *,
    hub_fan_in: int = HUB_FAN_IN,
    max_depth: int = MAX_DEPTH,
    hub_start_depth: int | None = HUB_START_DEPTH,
    include_contracts: bool = True,
) -> Selection:
    changed = sorted(set(changed))
    files = repository_files(root) if files is None else files
    existing = set(files)
    selection = Selection(cli_changes=[path for path in changed if _affects_cli(path)])

    python_changes = [
        path for path in changed
        if path.endswith(".py") and PurePosixPath(path).parts[0] in PYTHON_ROOTS
    ]
    other_source_changes = [
        path for path in changed
        if PurePosixPath(path).parts[0] in PYTHON_ROOTS
        and not path.endswith(".py")
    ]
    docs_changes = [path for path in changed if path.startswith("docs/")]
    web_changes = [path for path in changed if path.startswith(f"{WEB_ROOT}/")]

    if changed:
        selection.docs_check = list(changed)
        graphs = graphs or Graphs.of(root, files)
        graph = graphs.python
        importers = graph.importers
        test_files = sorted(
            path for path in graph.imports if is_python_test(path) and not is_live_test(path)
        )
        live_changed = False

        starts: dict[str, str] = {}
        for path in python_changes:
            pure = PurePosixPath(path)
            if is_live_test(path):
                live_changed = True
                continue
            if is_python_test(path):
                if path in existing:
                    selection.add_python(path, CHANGED_TEST)
                continue
            # A conftest.py, and a module of the tests it loads, act on every test under its folder.
            for conftest in _conftests_of(path, graph):
                directory = PurePosixPath(conftest).parent
                for test in test_files:
                    if PurePosixPath(test).is_relative_to(directory):
                        selection.add_python(test, f"under {conftest}" + (f", which loads {path}" * (conftest != path)))
            if pure.name == "conftest.py":
                continue
            if path not in existing:
                # Deleted module: tests that still import it must fail or be
                # updated; find them by name.
                name = module_name(path)
                for test, facts in facts_of(root, test_files).items():
                    if any(text.startswith(name) for text in _imported_names(facts)):
                        selection.add_python(test, f"imports deleted {name}")
                continue
            starts[path] = path
            for test in _tests_named_after(path, test_files):
                selection.add_python(test, f"named after {path}")

        # Everything the import graph does not hold is reached by its name: a
        # workflow, a lockfile, a source of an application, a data file.
        named: set[str] = set()
        for path in changed:
            if path.startswith("docs/") or path in python_changes:
                continue
            for user, references in graph.references.items():
                if not any(names(reference, path) for reference in references):
                    continue
                named.add(path)
                if not is_python_test(user):
                    # A helper or a script: the tests that use it.
                    starts.setdefault(user, f"{path} (named by {user})")
                elif not is_live_test(user):
                    selection.add_python(user, f"names path {path}")

        folders = _modules_by_folder(graph.imports) if other_source_changes else {}
        for path in other_source_changes:
            # Data files are loaded by the modules beside them.
            siblings = _beside(path, folders)
            for sibling in siblings:
                if not is_python_test(sibling):
                    starts.setdefault(sibling, f"{path} (beside {sibling})")
                elif not is_live_test(sibling):
                    selection.add_python(sibling, f"beside {path}")
            if path not in named and not siblings and not path.endswith("README.md"):
                selection.uncovered.append(path)

        found = _reverse_walk(
            starts, importers, is_python_test, hub_fan_in, max_depth, hub_start_depth
        )
        for test, chain in found.items():
            selection.add_python(test, f"imports {chain.split(' <- ')[0]}: {chain}")

        if docs_changes:
            for test in test_files:
                references = graph.references.get(test, ())
                if test in graph.imports_docs_site or any(
                    reference == "docs" or reference.startswith("docs/")
                    for reference in references
                ):
                    selection.add_python(test, "reads docs/ or uses scripts.docs_site")

        if include_contracts:
            for test in test_files:
                if test.startswith(f"{CONTRACTS}/"):
                    selection.add_python(test, "contracts always run")
        if live_changed:
            selection.notes.append(
                f"{LIVE_TESTS}/ requires local provider credentials and is excluded from offline "
                "affected_tests; run `.venv/bin/python -m scripts.testing.live_tests` locally"
            )

    if changed:
        named |= _select_web(graphs.web, existing, web_changes, changed, selection)
    _select_performance_gates(changed, selection)

    handled_roots = ("openprogram/", "scripts/", "tests/", "docs/", f"{WEB_ROOT}/")
    for path in changed:
        if not path.startswith(handled_roots):
            selection.uncovered.append(path)
    covered = {*selection.cli_changes, *named} if changed else set()
    selection.uncovered = [path for path in selection.uncovered if path not in covered]
    return selection


# Reasons of the wider rule that a record of what the test executed replaces.
_BY_IMPORT = ("imports ", "beside ")


def by_execution(wider: Selection, changed: Iterable[str], base: str, root: Path, files: list[str],
                 graphs: Graphs, *, enough: float = ENOUGH_TESTS) -> Selection:
    """The wider selection less the tests that executed nothing of the change, plus ``enough``
    of those that did and that the import graph did not reach."""
    changed = sorted(set(changed))
    tests = [path for path in files if is_python_test(path) and not is_live_test(path)]
    if not any(reason.startswith(_BY_IMPORT) for reason in wider.python_tests.values()) and not any(
            PurePosixPath(path).parts[0] in PYTHON_ROOTS for path in changed):
        return wider  # nothing a Python test executes
    reached = executed_code.reached_by(changed, root, base, tests, graphs.python.importers)
    if reached is None:
        wider.notes.append(f"python tests: {len(wider.python_tests)} chosen by imports; no run has recorded yet what tests execute")
        return wider
    not_python = [path for path in changed if not path.endswith(".py")]
    read_by_others = select(not_python, root, files, graphs, include_contracts=False).python_tests if (
        not_python and reached.others) else {}
    chosen: dict[str, str] = {}
    unknown = executed = 0
    for test, reason in wider.python_tests.items():
        if not reason.startswith(_BY_IMPORT):
            chosen[test] = reason
        elif test in reached.tests:
            chosen[test] = reached.tests[test]
            executed += 1
        elif test not in reached.recorded:
            chosen[test] = f"{reason} (what it executes is not recorded)"
            unknown += 1
        elif test in reached.others and test in read_by_others:
            chosen[test] = f"{reason} (it starts another program, which may read it)"
    further = executed_code.most_focused(reached, wider.python_tests, enough)
    for test in sorted(further):
        chosen[test] = reached.tests[test]
        executed += 1
    left = len(reached.tests.keys() - chosen.keys())
    direct = sorted((test for test in reached.tests if test in chosen), key=lambda test: (-reached.weight[test], test))
    note = (f"python tests: {len(chosen)} chosen, {len(wider.python_tests)} by imports alone; {executed} executed changed code, "
            f"{unknown} have no usable record, {len(chosen) - executed - unknown} always run or name a changed file"
            + (f"; {left} more executed widely used code of it, which those cover" if left else ""))
    return replace(wider, python_tests=chosen, direct=direct, notes=[*wider.notes, note],
                   untouched=sorted(test for test in chosen if test in reached.recorded and test not in reached.tests
                                    and not (not_python and test in reached.others) and chosen[test] != CHANGED_TEST))


def names(reference: str, path: str) -> bool:
    """Whether a file that names ``reference`` may read ``path``.

    A folder stands for what is in it, unless it is a root of its own
    (``openprogram``, ``apps/web``): those are named to build other paths, to
    run a command there or to stand for the whole, never for one file.
    """
    if reference == path:
        return True
    depth = reference.count("/")
    return depth > (1 if reference.startswith("apps/") else 0) and path.startswith(f"{reference}/")


def _modules_by_folder(modules: Iterable[str]) -> dict[str, list[str]]:
    folders: dict[str, list[str]] = {}
    for module in modules:
        folder, _slash, name = module.rpartition("/")
        if name not in {"__init__.py", "conftest.py"}:
            folders.setdefault(folder, []).append(module)
    return folders


def _beside(path: str, folders: dict[str, list[str]]) -> list[str]:
    """The modules in the folder of a data file; for a fixture of the tests, in the
    nearest folder above it that has some."""
    folder = path.rpartition("/")[0]
    while not folders.get(folder) and folder.startswith("tests/") and folder.count("/") > 1:
        folder = folder.rpartition("/")[0]
    return folders.get(folder, [])


LINT_RATCHET = "scripts/lint/ratchet.mjs"  # relative to apps/web
_LINTED_WEB = tuple(f"{WEB_ROOT}/{directory}/" for directory in ("app", "pages", "components", "lib", "src"))
_LINT_RULE_FILES = (f"{WEB_ROOT}/scripts/lint/", f"{WEB_ROOT}/eslint.config.mjs", f"{WEB_ROOT}/package.json")
PERF = "scripts/testing/perf/"
WORK_BUDGETS = f"{WEB_TESTS}/perf/perf-budgets.json"
#: What decides how much work a path of the Worker takes, beside the product itself.
_WORKER_WORK_FILES = (WORK_BUDGETS, f"{PERF}work_", "scripts/testing/worker_responsiveness", "pyproject.toml", "uv.lock")
#: Likewise for the page: the replayed Worker, the page mounted without a browser, and the libraries it loads.
_PAGE_WORK_FILES = (WORK_BUDGETS, f"{PERF}work_check.py", f"{PERF}page_work.py", f"{PERF}probe.js", f"{PERF}replay.py",
                    f"{PERF}world.py", f"{PERF}activity.py", f"{WEB_TESTS}/perf/", f"{WEB_TESTS}/_support/",
                    f"{WEB_ROOT}/package.json", "package-lock.json")
ASYNC_BLOCKING = "scripts.checks.async_blocking"
_ASYNC_BLOCKING_FILES = ("scripts/checks/async_blocking.py", "scripts/checks/async_blocking_baseline.json")


def _select_performance_gates(changed: list[str], selection: Selection) -> None:
    """Changed Web sources get ESLint with the ratchet and the page's counted work;
    changed Worker modules the async-blocking check and the Worker's counted work."""
    selection.worker_work = any(path.startswith(("openprogram/", *_WORKER_WORK_FILES)) for path in changed)
    # The page also reads a few files of the Worker, the keyboard actions for one.
    selection.page_work = any(path.startswith((*_LINTED_WEB, *_PAGE_WORK_FILES))
                              or path.startswith("openprogram/") and path.endswith(".json") for path in changed)
    if any(path.startswith(_LINT_RULE_FILES) for path in changed):
        selection.lint_ratchet = ["--all"]
        # Linting every file is what covers the rules, the config and the baseline.
        selection.uncovered = [path for path in selection.uncovered if not path.startswith(_LINT_RULE_FILES)]
    else:
        selection.lint_ratchet = [path for path in changed
                                  if path.startswith(_LINTED_WEB) and path.endswith(WEB_SOURCE_SUFFIXES)]
    if any(path in _ASYNC_BLOCKING_FILES for path in changed):
        selection.async_blocking = ["--all"]
    else:
        selection.async_blocking = [path for path in changed
                                    if path.startswith("openprogram/") and path.endswith(".py")]


def _select_web(
    graph: WebGraph,
    existing: set[str],
    web_changes: list[str],
    changed: list[str],
    selection: Selection,
) -> set[str]:
    """Select Web tests; returns the changed files outside ``apps/web`` that Web files name."""
    importers = graph.importers
    starts: dict[str, str] = {}
    named: set[str] = set()
    for path in changed:
        if path.startswith((f"{WEB_ROOT}/", "docs/")):
            continue
        for user, outside in graph.outside.items():
            if any(names(reference, path) for reference in outside):
                named.add(path)
                if is_web_test(user):
                    selection.add_web(user, f"names path {path}")
                else:
                    starts.setdefault(user, f"{path} (named by {user})")
    for path in web_changes:
        if path.startswith(f"{WEB_ROOT}/app/"):
            selection.perf_coverage = True
        if path.endswith((".ts", ".tsx")):
            selection.typecheck.append(path)
        if is_web_test(path):
            if path in existing:
                selection.add_web(path, CHANGED_TEST)
            continue
        if path not in existing:
            selection.uncovered.append(path)
            continue
        starts[path] = path
    found = _reverse_walk(
        starts, importers, is_web_test, WEB_HUB_FAN_IN, WEB_MAX_DEPTH, HUB_START_DEPTH
    )
    for test, chain in found.items():
        selection.add_web(test, f"imports {chain.split(' <- ')[0]}: {chain}")
    for path in starts:
        if path.startswith(f"{WEB_TESTS}/") or path not in web_changes:
            continue  # test helpers only matter through the tests that use them
        if not any(
            reason.startswith(f"imports {path}:") for reason in selection.web_tests.values()
        ) and not path.endswith((".ts", ".tsx")):
            selection.uncovered.append(path)
    return named


# ------------------------------------------------ what earlier runs proved

# A change to one of these can turn any result. pytest.ini settings are in
# pyproject.toml; the last four decide what runs and how it is judged.
_DECIDE_EVERY_NAME = {"conftest.py", "pyproject.toml", "setup.py", "uv.lock",
                      "package.json", "package-lock.json", ".npmrc"}
_DECIDE_EVERY_PATH = {f"scripts/testing/{name}.py" for name in (
    "affected_tests", "source_facts", "source_units", "executed_code", "record", "record_executed", "in_child/sitecustomize", "gate")}


def decides_every_result(path: str, graph: PythonGraph) -> bool:
    if PurePosixPath(path).name in _DECIDE_EVERY_NAME or path in _DECIDE_EVERY_PATH:
        return True
    return bool(_conftests_of(path, graph))


@dataclass
class Proven:
    """Results of earlier runs that hold for this tree, with the commit each was found on."""

    python: dict[str, tuple[str, str]] = field(default_factory=dict)  # path -> ("whole" or "fast", commit)
    web: dict[str, str] = field(default_factory=dict)
    commands: dict[str, str] = field(default_factory=dict)  # label -> commit


def _typechecked(path: str, graph: WebGraph) -> bool:
    """Whether tsc reads this file: it follows imports into JavaScript and JSON, also outside ``apps/web``."""
    if path.startswith(f"{WEB_ROOT}/"):
        return path.endswith((*WEB_SOURCE_SUFFIXES, ".json")) and not is_web_test(path)
    return any(names(reference, path) for user, outside in graph.outside.items()
               if not user.startswith(f"{WEB_TESTS}/") for reference in outside)


def proven_by(runs: list[dict], root: Path, files: list[str], graphs: Graphs) -> Proven:
    """A file that passed on an earlier tree is proven when what changed since does
    not reach it, by the same rules that select tests for a change."""
    proven = Proven()
    for run in runs:
        commit = run["commit"]
        try:
            since = changed_files(root, commit)
        except subprocess.CalledProcessError:
            continue  # Git dropped the unnamed commit
        if any(decides_every_result(path, graphs.python) for path in since):
            continue
        # All that executed what changed since: a sample of them proves nothing for the others.
        reached = by_execution(select(since, root, files, graphs, include_contracts=False), since, commit, root, files, graphs,
                               enough=math.inf)
        for path, how in run["passed"]["python"].items():
            if path not in reached.python_tests and proven.python.get(path, ("",))[0] != "whole":
                proven.python[path] = (how, commit)
        for path in run["passed"]["web"]:
            if path not in reached.web_tests:
                proven.web.setdefault(path, commit)
        held = set(run["passed"]["commands"])
        if reached.cli_changes:
            held -= {"CLI Vitest", "CLI tsc"}
        if any(_typechecked(path, graphs.web) for path in since):
            held.discard("tsc")
        for label in held:
            proven.commands.setdefault(label, commit)
    return proven


def without_proven(selection: Selection, proven: Proven, *, slow: bool = False) -> tuple[Selection, dict]:
    """The selection less what is proven, and that part as a run records what passed.

    The contracts look at the whole tree, so no earlier tree answers for them.
    """
    python = {
        path: proven.python[path][0] for path, reason in selection.python_tests.items()
        if path in proven.python and not path.startswith(f"{CONTRACTS}/")
        and (proven.python[path][0] == "whole" or not slow and reason != CHANGED_TEST)
    }
    web = sorted(set(selection.web_tests) & set(proven.web))
    labels = [label for label, wanted in (("tsc", selection.typecheck), ("CLI Vitest", selection.cli_changes),
                                          ("CLI tsc", selection.cli_changes)) if wanted and label in proven.commands]
    if len([label for label in labels if label.startswith("CLI")]) == 1:
        labels = [label for label in labels if label == "tsc"]  # they are planned together
    left = replace(
        selection,
        python_tests={path: reason for path, reason in selection.python_tests.items() if path not in python},
        web_tests={path: reason for path, reason in selection.web_tests.items() if path not in web},
        typecheck=[] if "tsc" in labels else selection.typecheck,
        cli_changes=[] if "CLI tsc" in labels else selection.cli_changes,
    )
    return left, {"python": python, "web": web, "commands": labels}


def stages(selection: Selection, failed_before: Iterable[str] = ()) -> tuple[Selection, Selection]:
    """What most likely fails and what takes seconds; then the rest.

    A large run took half an hour to report what its first two minutes could.
    """
    failed = set(failed_before)
    direct = set([path for path in selection.direct if path in selection.python_tests][:MOST_DIRECT])
    python = {path: reason for path, reason in selection.python_tests.items()
              if path in failed or path in direct or reason == CHANGED_TEST or path.startswith(f"{CONTRACTS}/")}
    web = {path: reason for path, reason in selection.web_tests.items()
           if path in failed or reason == CHANGED_TEST}
    first = replace(selection, python_tests=python, web_tests=web, cli_changes=[])
    rest = Selection(
        python_tests={path: reason for path, reason in selection.python_tests.items() if path not in python},
        web_tests={path: reason for path, reason in selection.web_tests.items() if path not in web},
        cli_changes=selection.cli_changes,
    )
    return first, rest


# ----------------------------------------------------------------- commands


def python_executable(root: Path) -> str:
    venv = root / ".venv" / "bin" / "python"
    return ".venv/bin/python" if venv.exists() else sys.executable


WITHOUT_SLOW = "not live and not browser and not slow"


def commands(
    selection: Selection, root: Path = ROOT, *, slow: bool = False, base: str | None = None,
) -> list[tuple[str, list[str]]]:
    """(working directory relative to root, argv) for each command to run.

    A changed test file runs whole; every other selected file runs without
    its slow tests unless ``slow`` is set. A budget of counted work may rise
    above the one of ``base`` only with a new reason.
    """
    planned: list[tuple[str, list[str]]] = []
    # Local checks share the machine with the interactive clients. Limit
    # process fan-out even when the selection reaches the full suite; the gate,
    # which runs once on the machine, says how many it has room for.
    # worksteal keeps the tests of a file together, so what they share is built
    # once; handing them out singly cost a tenth more on the contracts.
    pytest = [python_executable(root), "-m", "pytest", "-q", "-p", "no:cacheprovider",
              "-n", "auto", f"--maxprocesses={os.environ.get(PROCESSES_VARIABLE, '3')}", "--dist", "worksteal",
              f"--max-worker-restart={WORKER_RESTARTS}"]
    changed = sorted(path for path, reason in selection.python_tests.items() if reason == CHANGED_TEST)
    reached = sorted(path for path, reason in selection.python_tests.items() if reason != CHANGED_TEST)
    if slow:
        changed, reached = sorted(selection.python_tests), []
    if reached:
        planned.append((".", [*pytest, "-m", WITHOUT_SLOW, *reached]))
    if changed:
        planned.append((".", [*pytest, "-m", "not live and not browser", *changed]))
    if selection.web_tests:
        web_tests = sorted(
            PurePosixPath(path).relative_to(WEB_ROOT).as_posix() for path in selection.web_tests
        )
        planned.append((WEB_ROOT, [
            "node", "--no-warnings", "--experimental-strip-types", "--test",
            "--test-concurrency=2", "--test-reporter=spec", f"--test-timeout={WEB_FILE_LIMIT_MS}", *web_tests,
        ]))
    if selection.typecheck:
        planned.append((WEB_ROOT, [*WEB_TYPECHECK]))
    if selection.cli_changes:
        planned.append((CLI_ROOT, ["node", CLI_VITEST, "run", "--maxWorkers=2"]))
        planned.append((CLI_ROOT, ["node", CLI_TSC, "--noEmit"]))
    if selection.lint_ratchet:
        planned.append((WEB_ROOT, ["node", LINT_RATCHET, *selection.lint_ratchet]))
    if selection.async_blocking:
        paths = [] if selection.async_blocking == ["--all"] else selection.async_blocking
        planned.append((".", [python_executable(root), "-m", ASYNC_BLOCKING, *paths]))
    for name in ("worker", "page"):
        if getattr(selection, f"{name}_work"):
            planned.append((".", [python_executable(root), "-m", "scripts.testing.perf", name, "--base", base or "HEAD"]))
    if selection.perf_coverage:
        planned.append((".", [python_executable(root), "-m", "scripts.testing.perf", "coverage"]))
    if selection.docs_check:
        scope = selection.docs_check if selection.docs_scope is None else selection.docs_scope
        planned.append((".", [python_executable(root), "-m", "scripts.docs_site.check", *scope]))
    return planned


def render_command(directory: str, argv: list[str]) -> str:
    command = shlex.join(argv)
    return command if directory == "." else f"(cd {shlex.quote(directory)} && {command})"


def suite_sizes(root: Path = ROOT, files: list[str] | None = None) -> tuple[int, int]:
    files = repository_files(root) if files is None else files
    return (
        sum(1 for path in files if is_python_test(path)),
        sum(1 for path in files if is_web_test(path)),
    )


# ------------------------------------------------------------ running them

# node --test waits for ever by default; the slowest file takes under a minute.
WEB_FILE_LIMIT_MS = 180_000


def main_checkout(root: Path) -> Path | None:
    """The checkout whose .git this tree shares; ``root`` itself when not a worktree."""
    try:
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=root, check=True, capture_output=True, text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return Path(common).parent


def _drop_nested_link(tree: Path) -> None:
    """Remove a ``node_modules`` link inside a cloned ``node_modules``.

    A repeated ``ln -s`` in the main checkout leaves one pointing at the main
    checkout's own packages. In a clone it is a second copy of every package:
    two Reacts load, hooks fail, and tests that wait for a render never end.
    """
    nested = tree / "node_modules"
    if nested.is_symlink():
        nested.unlink()


def _clone_tree(source: Path, target: Path) -> str | None:
    """Copy-on-write clone, renamed into place so a concurrent run never sees half."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f"{target.name}.cloning-{os.getpid()}")
    flag = ["-c"] if sys.platform == "darwin" else ["--reflink=auto"]
    result = subprocess.run(
        ["cp", *flag, "-R", "-p", str(source), str(partial)], capture_output=True, text=True
    )
    if result.returncode != 0:
        shutil.rmtree(partial, ignore_errors=True)
        return f"cloning {source} failed: {result.stderr.strip() or result.returncode}"
    _drop_nested_link(partial)
    try:
        partial.rename(target)
    except OSError:
        # Another run got there first.
        shutil.rmtree(partial, ignore_errors=True)
        if not target.is_dir():
            return f"could not put the clone at {target}"
    return None


def _prepare_node(root: Path, workspace: str) -> str | None:
    """Clone only the requested workspace's packages and the hoisted tree."""
    if shutil.which("node") is None:
        return "node is not on PATH"
    checkout = main_checkout(root)
    required = root / REQUIRED_NODE_TREE
    if not required.is_dir():
        source = checkout / REQUIRED_NODE_TREE if checkout else None
        if source is None or checkout == root or not source.is_dir():
            return f"{required} is missing and there is no main checkout copy to clone; run npm ci there"
        print(f"cloning {source} into this worktree", flush=True)
        failure = _clone_tree(source, required)
        if failure:
            return failure
    relative = Path(workspace) / "node_modules"
    target = root / relative
    if not target.is_dir() and checkout and checkout != root and (checkout / relative).is_dir():
        failure = _clone_tree(checkout / relative, target)
        if failure:
            return failure
    if checkout and checkout != root:
        # Older workspace clones can still contain a second React.
        for tree in (required, target):
            if not tree.is_symlink():
                _drop_nested_link(tree)
    return None


def prepare_web(root: Path) -> str | None:
    return _prepare_node(root, WEB_ROOT)


def prepare_cli(root: Path) -> str | None:
    failure = _prepare_node(root, CLI_ROOT)
    if failure:
        return failure
    try:
        packages = json.loads((root / "package-lock.json").read_text(encoding="utf-8"))["packages"]
        for entry, package in (
            (CLI_VITEST, "apps/cli/node_modules/vitest"), (CLI_TSC, "node_modules/typescript"),
        ):
            if not (root / CLI_ROOT / entry).is_file():
                return f"missing {entry} under {CLI_ROOT}. Restore the locked dependencies with npm ci"
            installed = json.loads((root / package / "package.json").read_text(encoding="utf-8"))["version"]
            expected = packages[package]["version"]
            if installed != expected:
                return f"{package} is {installed}, expected {expected} from package-lock.json. Run npm ci"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"cannot verify the CLI installation against package-lock.json: {exc}"
    return None


_WEB_TEST_COUNT = re.compile(r"^\s*(?:\S+\s+|#\s*)?tests\s+(\d+)\s*$")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def web_test_count(lines: Iterable[str]) -> int | None:
    """The total from a ``node --test`` summary; None when there is no summary."""
    total = None
    for line in lines:
        match = _WEB_TEST_COUNT.match(_ANSI.sub("", line))
        if match:
            total = int(match.group(1))
    return total


def _stream(command: list[str], directory: Path, *, env: dict[str, str] | None = None) -> tuple[int, list[str]]:
    """Run, echoing output as it comes, and return the lines as well."""
    process = subprocess.Popen(
        command, cwd=directory, env=_test_environment() if env is None else env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace",
    )
    lines: list[str] = []
    assert process.stdout is not None
    for line in process.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        lines.append(line)
    return process.wait(), lines


def _test_environment() -> dict[str, str]:
    """The caller's variables, with compiled files kept: without them every
    process compiles the product again. The gate names a folder for them; any
    other checkout keeps them beside the sources, where Git ignores them."""
    return {name: value for name, value in os.environ.items() if name != "PYTHONDONTWRITEBYTECODE"}


def _run_recorded(label: str, command: list[str], directory: Path, *, measured: bool) -> tuple[int, list[str], dict]:
    """Run one check; a measured pytest names failures as they happen, times each file
    and records what it executes."""
    command = _with_kept_state(label, command)
    if label != "pytest" or not measured:
        return *_stream(command, directory), {}
    with TemporaryDirectory(prefix="openprogram-test-record-", ignore_cleanup_errors=True) as folder:
        record, executed = Path(folder) / "files.json", Path(folder) / "executed"
        executed.mkdir()
        status, lines = _stream([*command[:3], "-p", "scripts.testing.record", "-p", "scripts.testing.record_executed",
                                 *command[3:]], directory,
                                env={**_test_environment(), "OPENPROGRAM_TEST_RECORD": str(record),
                                     FOLDER_VARIABLE: str(executed)})
        _keep_executed(executed, directory)
        try:
            return status, lines, json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return status, lines, {}


def _keep_executed(folder: Path, root: Path) -> None:
    """Without a record the wider rule decides, so a failure here is told and changes no result."""
    store = executed_code.store_of(root)
    if store is None:
        return
    try:
        kept = executed_code.keep(folder, root, store)
    except Exception as error:  # noqa: BLE001 - see above
        print(f"what the tests executed could not be kept: {error!r}", file=sys.stderr)
    else:
        print(f"recorded what {kept} test files execute")


def _note_passed(passed: dict, directory: str, command: list[str], label: str, failure: FailedCommand | None) -> None:
    """Add what a finished command proved; one that stopped early proves nothing."""
    if failure is not None and not failure.complete:
        return
    failed = set(failure.files) if failure else set()
    if label == "pytest":
        how = "fast" if WITHOUT_SLOW in command else "whole"
        passed["python"].update({part: how for part in command if part.startswith("tests/") and part not in failed})
    elif label == "node --test":
        passed["web"] += [f"{directory}/{part}" for part in command if part.endswith(".test.mjs") and part not in failed]
    elif failure is None and label in REUSABLE_COMMANDS:
        passed["commands"].append(label)


def _with_kept_state(label: str, command: list[str]) -> list[str]:
    """The command as it is run: tsc with its last results, when the caller keeps them."""
    folder = os.environ.get("OPENPROGRAM_TYPESCRIPT_STATE")
    if label == "tsc" and folder:
        return [*command, "--incremental", "--tsBuildInfoFile", str(Path(folder) / "web.tsbuildinfo")]
    return command


def _vitest_passed(lines: Iterable[str]) -> bool:
    return any(re.match(r"^\s*Tests\s+[1-9]\d* passed\b", _ANSI.sub("", line)) for line in lines)


def cli_environment(home: str) -> dict[str, str]:
    # The REPL can write history and drafts. Keep children away from the
    # caller's profile, credentials, backend, and Node startup hooks.
    env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "SystemDrive", "COMSPEC", "PATHEXT") if key in os.environ}
    env.update(
        HOME=home, USERPROFILE=home, OPENPROGRAM_DATA_DIR=str(Path(home) / "data"),
        OPENPROGRAM_STATE_DIR=str(Path(home) / "state"), PYTHONDONTWRITEBYTECODE="1",
        CI="1", NO_COLOR="1", npm_config_offline="true",
    )
    return env


def _stream_cli(command: list[str], directory: Path) -> tuple[int, list[str]]:
    with TemporaryDirectory(prefix="openprogram-cli-tests-") as home:
        return _stream(command, directory, env=cli_environment(home))


def needs_node(root: Path, test: str) -> bool:
    """Whether a Python test, or a helper beside it, runs node."""
    try:
        text = (root / test).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if _NEEDS_NODE.search(text):
        return True
    return any(_NEEDS_NODE.search(helper.read_text(encoding="utf-8", errors="replace"))
               for helper in (root / test).parent.glob("*.py")
               if not helper.name.startswith("test_") and helper.name != "__init__.py"
               and re.search(rf"\b{re.escape(helper.stem)}\b", text))


WORKER_WORK, PAGE_WORK = "counted work of the Worker", "counted work of the page"
COUNTED_WORK = frozenset({WORKER_WORK, PAGE_WORK})


def _is_pytest(command: list[str]) -> bool:
    return command[1:3] == ["-m", "pytest"]


def _label(command: list[str]) -> str:
    if LINT_RATCHET in command:
        return "lint ratchet"
    if ASYNC_BLOCKING in command:
        return "async blocking check"
    if CLI_VITEST in command:
        return "CLI Vitest"
    if command[:len(WEB_TYPECHECK)] == WEB_TYPECHECK:
        return "tsc"
    if CLI_TSC in command:
        return "CLI tsc"
    if command[0] == "node":
        return "node --test"
    if "scripts.testing.perf" in command:
        return {"worker": WORKER_WORK, "page": PAGE_WORK}.get(command[3], "scenario coverage")
    return "docs check" if "scripts.docs_site.check" in command else "pytest"


@dataclass
class FailedCommand:
    """One failed command of a run, as ``--report`` writes it."""

    directory: str
    command: list[str]
    status: int
    failures: list[str]  # test ids, or the lines naming what is wrong
    files: list[str]  # the test files among them, relative to ``directory``
    # Every failure is in ``failures``. False when the command stopped early
    # or failed without naming anything: then the rest was not judged.
    complete: bool


_PYTEST_FAILURE = re.compile(r"^(?:FAILED|ERROR) ((tests/\S+?\.py)(?:::[^\[\s]+(?:\[.*?\](?= - |$))?)?)(?: - .*)?$")
_WORKER_ENDED = re.compile(r"^worker '\w+' crashed while running ")
# pytest-xdist refuses to run anything when its workers collected different tests.
_NOTHING_RAN = re.compile(r"^ERROR gw\d+ - Different tests were collected")
_NODE_FAILURE = re.compile(r"^test at (\S+?):\d+:\d+$")
_OVER_BUDGET = re.compile(r"^\w+: (?:\w+ is over its budget|\w+ was raised under its old reason|"
                          r"\w+ has a budget without a reason|\w+ needs a reason of its own|no budgets for this path)$")
# How each other check names a problem. Positions in the file are left out, so
# the same problem reads the same after lines moved.
_CHECK_FAILURE = {
    "tsc": re.compile(r"^\S+\(\d+,\d+\): error .*$|^error TS\d+: .*$"),
    "lint ratchet": re.compile(r"^\S+: \S+ \d+, the baseline allows \d+$"),
    "async blocking check": re.compile(r"^\S+: .+ \d+, the baseline allows \d+$"),
    "scenario coverage": re.compile(r"^  /\S*$"),
    "docs check": re.compile(r"^\S+?(?::\d+)?: error \S+: .*$"),
    # Without the numbers, which move a little between runs; they are on the next line.
    WORKER_WORK: _OVER_BUDGET, PAGE_WORK: _OVER_BUDGET,
}
_POSITION = re.compile(r"\(\d+,\d+\)(?=:)|:\d+(?=:)")


def judge(directory: str, command: list[str], status: int, lines: Iterable[str]) -> FailedCommand | None:
    """What failed in a finished command, read from its output; None when it passed."""
    label = _label(command)
    clean = [_ANSI.sub("", line).rstrip() for line in lines]
    if directory == CLI_ROOT:
        # The terminal commands check the entire workspace. A failed or
        # uncollected run must not be excused by a missing file on the parent.
        if status == 0 and (label != "CLI Vitest" or _vitest_passed(clean)):
            return None
        return FailedCommand(directory, list(command), status, [], [], False)
    if status == 0 and (label != "node --test" or web_test_count(clean)):
        return None
    if label == "pytest" and status == 5 and (
            WITHOUT_SLOW in command or any(re.search(r"\b\d+ deselected\b", line) for line in clean)):
        return None  # tests are there, all left out by their markers (pytest-xdist does not say so)
    failures: list[str] = []
    files: set[str] = set()
    if label == "pytest":
        for match in filter(None, map(_PYTEST_FAILURE.match, clean)):
            failures.append(match.group(1))
            files.add(match.group(2))
        failures = list(dict.fromkeys(failures))
    elif label == "node --test":
        for line, following in zip(clean, clean[1:]):
            if match := _NODE_FAILURE.match(line):
                name = re.sub(r" \([\d.]+ms\)$", "", following.lstrip("✖ "))
                failures.append(f"{match.group(1)}: {name}")
                files.add(match.group(1))
    else:
        seen: dict[str, int] = {}
        for line in clean:
            if _CHECK_FAILURE[label].match(line):
                line = _POSITION.sub("", line).strip()
                seen[line] = seen.get(line, 0) + 1
                # A second identical problem in one file is a further failure.
                failures.append(line if seen[line] == 1 else f"{line} ({seen[line]})")
    # tsc exits 2 when it reports type errors; for the others 2 means they stopped early.
    finished = status == 1 or label == "tsc" and status == 2
    complete = finished and bool(failures) and not (label == "pytest" and (
        any(map(_NOTHING_RAN.match, clean)) or sum(map(bool, map(_WORKER_ENDED.match, clean))) > WORKER_RESTARTS))
    return FailedCommand(directory, list(command), status, failures, sorted(files), complete)


def numbers_of(command: list[str], lines: Iterable[str]) -> dict[str, str]:
    """For the checks of counted work, what each failure says below its name: both numbers and what grew most."""
    if _label(command) not in COUNTED_WORK:
        return {}
    clean = [line.rstrip() for line in lines]
    return {line: below.strip() for line, below in zip(clean, clean[1:])
            if _OVER_BUDGET.match(line) and below.startswith("    ")}


_COUNTED = re.compile(r"budget ([\d,]+)(?: \(up to ([\d,]+) passes\))?, now ([\d,]+);")


def adds_work(numbers: str, parent: str) -> bool:
    """Whether a count over its budget on both sides is larger than the parent's by more
    than its tolerance: the parent's own excess does not excuse that."""
    counts = [_COUNTED.match(text) for text in (numbers, parent)]
    if not all(counts):
        return False
    budget, passes, now = (int((text or "0").replace(",", "")) for text in counts[0].groups())
    return now > int(counts[1][3].replace(",", "")) + max(0, passes - budget)


def run_planned(planned: list[tuple[str, list[str]]], root: Path = ROOT, *, docs_tool_blocks: bool = True,
                report: dict | None = None) -> int:
    """Run everything that can run. 0 all passed, 1 a failure, 2 Node checks could not run.

    ``docs_tool_blocks`` is off in the main checkout without named paths: the
    docs tool failing there may come from another session's half-edited file.
    ``report`` receives the failed commands and why anything could not run.
    """
    needs_packages = {id(command) for directory, command in planned if directory == WEB_ROOT or _label(command) == PAGE_WORK}
    web_commands = [command for _directory, command in planned if id(command) in needs_packages]
    node_tests = [arg for _directory, command in planned if _is_pytest(command) for arg in command
                  if arg.startswith("tests/") and needs_node(root, arg)]
    unavailable = prepare_web(root) if web_commands or node_tests else None
    cli_unavailable = prepare_cli(root) if any(directory == CLI_ROOT for directory, _ in planned) else None
    failed: list[str] = []
    if report is not None:
        report.update(unavailable=unavailable or cli_unavailable, failed=[], durations={}, seconds={})
        report.setdefault("passed", {"python": {}, "web": [], "commands": []})
    for directory, command in planned:
        label = _label(command)
        if (unavailable and id(command) in needs_packages) or (cli_unavailable and directory == CLI_ROOT):
            continue
        if unavailable and node_tests and _is_pytest(command):
            command = [arg for arg in command if arg not in node_tests]
            if not any(arg.startswith("tests/") for arg in command):
                continue
        print(f"\n$ {render_command(directory, command)}", flush=True)
        began = time.monotonic()
        if directory == CLI_ROOT:
            status, lines = _stream_cli(command, root / directory)
        else:
            status, lines, durations = _run_recorded(label, command, root / directory, measured=report is not None)
            if report is not None:
                report["durations"].update(durations)
        if report is not None:
            report["seconds"][label] = report["seconds"].get(label, 0.0) + round(time.monotonic() - began, 1)
        failure = judge(directory, command, status, lines)
        if report is not None and failure and (docs_tool_blocks or label != "docs check" or status != 2):
            report["failed"].append(asdict(failure))
        if report is not None:
            _note_passed(report["passed"], directory, command, label, failure)
        if label == "docs check" and status == 2:
            print("docs check could not run (exit 2): this is the tool, not a page", file=sys.stderr)
            if docs_tool_blocks:
                failed.append("docs check could not run")
        elif status == 5 and WITHOUT_SLOW in command:
            print("every selected test here is slow; --slow runs them")
        elif status != 0:
            failed.append(label)
        elif label == "node --test" and not web_test_count(lines):
            print("node --test finished without running a test", file=sys.stderr)
            failed.append("node --test (0 tests)")
        elif label == "CLI Vitest" and failure:
            failed.append("CLI Vitest (no passing tests)")
    if cli_unavailable:
        print(f"\nCOULD NOT RUN CLI Vitest and the typecheck: {cli_unavailable}", file=sys.stderr)
    if unavailable and web_commands:
        files = sum(1 for command in web_commands if command[0] == "node" for arg in command if arg.endswith(".test.mjs"))
        typecheck = any(_label(command) == "tsc" for command in web_commands)
        print(
            f"\nCOULD NOT RUN {files} Web test files{' and the typecheck' if typecheck else ''}: {unavailable}",
            file=sys.stderr,
        )
    if unavailable and node_tests:
        print(f"\nCOULD NOT RUN {len(node_tests)} Python test files that need node: {unavailable}", file=sys.stderr)
    if failed:
        print("\nfailed: " + ", ".join(failed))
        return 1
    if unavailable or cli_unavailable:
        return EXIT_UNAVAILABLE
    print("\nall selected checks passed")
    return 0


# --------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.testing.affected_tests",
        description="Print (or run) the tests that cover the changed files.",
    )
    parser.add_argument("paths", nargs="*", help="changed paths (default: git diff HEAD + untracked)")
    parser.add_argument("--base", help="compare against this revision instead of HEAD")
    parser.add_argument("--run", action="store_true", help="run the selected commands")
    parser.add_argument("--explain", action="store_true", help="show why each test was picked")
    parser.add_argument("--slow", action="store_true",
                        help="also run the slow tests of files that did not change")
    parser.add_argument("--report", metavar="FILE", type=Path,
                        help="with --run, write what failed and passed as JSON (scripts/testing/gate.py reads it)")
    parser.add_argument("--earlier", metavar="FILE", type=Path,
                        help="results of earlier runs as JSON: leave out what they prove for this tree")
    parser.add_argument("--plan", metavar="FILE", type=Path,
                        help="with --stage: the first part writes the rest here, and the second runs what it finds")
    parser.add_argument("--stage", choices=("first", "rest"),
                        help="only the contracts, the changed tests, what failed before and the short checks; or only the rest")
    arguments = parser.parse_args(argv)
    if bool(arguments.stage) != bool(arguments.plan):
        parser.error("--stage and --plan belong together")
    if arguments.stage == "rest":
        return _run_rest(arguments)

    files = repository_files(ROOT)
    base = arguments.base
    changed = arguments.paths or changed_files(ROOT, base)
    linked = is_linked_worktree(ROOT)
    if not arguments.paths and not base and not changed and linked:
        # Commits in a worktree pass no hook: judge the branch before it is merged.
        base = branch_point(ROOT)
        if base:
            changed = changed_files(ROOT, base)
            print(f"no uncommitted changes: checking this branch against dev ({base[:10]})")
    graphs = Graphs.of(ROOT, files) if changed else None
    selection = select(changed, ROOT, files, graphs)
    if graphs is not None and not arguments.slow:  # the records are of runs without the slow tests
        selection = by_execution(selection, changed, base or "HEAD", ROOT, files, graphs)
    if not arguments.paths:
        # Without named paths the docs check works out the scope itself, and
        # only it knows a shared checkout's dirty tree is not this session's.
        selection.docs_scope = ["--base", base] if base else []
    earlier = json.loads(arguments.earlier.read_text(encoding="utf-8")) if arguments.earlier and changed else []
    failed_before = {path for run in earlier if run["same_change"] for path in run["failed"]}
    for path in sorted(failed_before.intersection(files)):
        # It failed on this change once, whatever the rules say of it now.
        (selection.add_web if is_web_test(path) else selection.add_python)(path, "failed in the last run of this change")
    selected = selection
    selection, reused = without_proven(selection, proven_by(earlier, ROOT, files, graphs) if earlier else Proven(),
                                       slow=arguments.slow)
    parts = stages(selection, failed_before)
    if arguments.stage:
        # Kept, not chosen again: the first part adds records, by which another choice would come out.
        arguments.plan.write_text(json.dumps({"changed": len(changed), "rest": asdict(parts[1]), "untouched": selection.untouched}), encoding="utf-8")
        parts = parts[:1]
    planned = [command for part in parts for command in commands(part, ROOT, slow=arguments.slow, base=base)]
    python_total, web_total = suite_sizes(ROOT, files)

    print(f"changed files: {len(changed)}")
    print(f"python test files: {len(selection.python_tests)} of {python_total}")
    print(f"web test files: {len(selection.web_tests)} of {web_total}")
    print(f"web typecheck: {'yes' if selection.typecheck else 'no'}")
    if selection.cli_changes:
        print("interactive CLI: full Vitest suite and typecheck")
    print(f"docs check: {'yes' if selection.docs_check else 'no'}")
    for gate, chosen in (("lint ratchet", selection.lint_ratchet), ("async blocking check", selection.async_blocking)):
        print(f"{gate}: {'all files' if chosen == ['--all'] else f'{len(chosen)} files' if chosen else 'no'}")
    print(f"counted work: {' and '.join(name for name in ('worker', 'page') if getattr(selection, f'{name}_work')) or 'no'}")
    for note in selection.notes:
        print(f"note: {note}")
    if selection.uncovered:
        print("not covered by any selection rule:")
        for path in sorted(set(selection.uncovered)):
            print(f"  {path}")
    if arguments.explain:
        if selection.cli_changes:
            print("\nCLI suite and typecheck selected by:")
            for path in selection.cli_changes:
                print(f"  {path}")
        for label, chosen in (("python", selection.python_tests), ("web", selection.web_tests)):
            if chosen:
                print(f"\n{label} tests:")
                for path in sorted(chosen):
                    print(f"  {path}\n      {chosen[path]}")
    if not changed:
        print("\nno changes, nothing to run")
        return 0
    if any(reused.values()):
        print(f"proven by earlier runs and not reached since: {len(reused['python'])} python and "
              f"{len(reused['web'])} web test files" + "".join(f", {label}" for label in reused["commands"]))
    if not selected.python_tests and not selected.web_tests and not selected.cli_changes:
        print(f"\nno test covers these {len(changed)} changes; the selector is wrong", file=sys.stderr)
        return 1
    # What is proven holds for this tree too: the next run may start from it.
    report = {"uncovered": sorted(set(selection.uncovered)), "untouched": selection.untouched, "passed": reused}
    return _run_commands(arguments, planned, report, docs_tool_blocks=bool(arguments.paths) or linked)


def _run_rest(arguments: argparse.Namespace) -> int:
    """The second part, as the first one left it."""
    plan = json.loads(arguments.plan.read_text(encoding="utf-8"))
    rest = Selection(**plan["rest"])
    print("\nsecond part: everything selected that has not run yet")
    print(f"changed files: {plan['changed']}\npython test files: {len(rest.python_tests)}\nweb test files: {len(rest.web_tests)}")
    planned = commands(rest, ROOT, slow=arguments.slow, base=arguments.base)
    return _run_commands(arguments, planned, {"uncovered": [], "untouched": plan["untouched"]}, docs_tool_blocks=True)


def _run_commands(arguments: argparse.Namespace, planned: list[tuple[str, list[str]]], report: dict, *,
                  docs_tool_blocks: bool) -> int:
    print("\ncommands:")
    for directory, command in planned:
        print(f"  {render_command(directory, command)}")
    if not arguments.run:
        return 0
    status = run_planned(planned, ROOT, docs_tool_blocks=docs_tool_blocks, report=report)
    if arguments.report:
        arguments.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return status


if __name__ == "__main__":
    sys.exit(main())
