"""What each process role may import before it serves, read from the source.

A process starts by importing its entry modules; everything they import at
module level comes with them, before the first request can be answered. These
tests walk that graph without importing anything (module-level imports, those
under module-level ``if``/``try`` included; function bodies and
``if TYPE_CHECKING`` blocks left out) and hold it to a declared boundary, so a
feature added later cannot add to a start: it is imported where it is used
(``host/_platform/lean_imports.on_use``, a function-level import, an index of
names). docs/reference/design/runtime/operations/startup-latency.html.

Each role names its entry modules, the functions whose own imports run before
it serves (``create_app`` builds the app before the port binds), and the
packages it may reach: ours by their first three name parts, third-party ones
by their top-level name; the standard library is always allowed. An allowance
nothing reaches any more fails too, so the lists only shrink.

Package ``__init__`` files are held to the same rule: importing a package must
not import a heavy dependency or the Programs, except for the packages that
are such a feature themselves.

The front process of worker-processes.html gets its own role here when it
exists; today's Worker is the agent host.
"""
from __future__ import annotations

import ast
import sys
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

#: Never before a process serves; each named for why.
FORBIDDEN = {
    "openprogram.programs": "feature package: the Programs and every tool",
    "cryptography": "heavy dependency: mesh encryption, GitHub App signing",
    "mcp": "heavy dependency: the MCP SDK",
    "openai": "heavy dependency: a provider SDK",
    "anthropic": "heavy dependency: a provider SDK",
    "google": "heavy dependency: a provider SDK",
    "aiohttp": "heavy dependency: an HTTP client",
    "httpx": "heavy dependency: the HTTP client",
    "httpcore": "heavy dependency: the HTTP client",
    "requests": "heavy dependency: an HTTP client",
    "charset_normalizer": "heavy dependency: requests' encoding detection",
    "jsonschema": "heavy dependency: JSON Schema validation",
    "referencing": "heavy dependency: JSON Schema references",
    "yaml": "heavy dependency: YAML",
    "rich": "heavy dependency: terminal rendering",
    "pygments": "heavy dependency: syntax highlighting",
    "trio": "heavy dependency: an async runtime",
    "tiktoken": "heavy dependency: token counting",
}


@dataclass(frozen=True)
class Role:
    entries: tuple[str, ...]
    entry_functions: tuple[tuple[str, str], ...]
    ours: frozenset[str]
    third_party: frozenset[str]


ROLES = {
    # A plain command: `openprogram --version`, `openprogram sessions list`.
    "cli": Role(
        entries=("openprogram.interfaces.cli",),
        entry_functions=(),
        ours=frozenset({
            "host", "host._platform", "interfaces", "interfaces.cli",
        }),
        third_party=frozenset(),
    ),
    # Today's Worker: the CLI, the runner, the server built before its port
    # binds, and the actions the first page sends.
    "agent host": Role(
        entries=(
            "openprogram.interfaces.cli",
            "openprogram.operations.worker.runner",
            "openprogram.interfaces.server",
            "openprogram.interfaces.server.server",
            "openprogram.interfaces.server.server_runtime.websocket_dispatch",
            "openprogram.interfaces.server.websocket_actions.session",
        ),
        entry_functions=(
            ("openprogram.interfaces.server.server", "create_app"),
            ("openprogram.interfaces.server.server", "start_server"),
        ),
        ours=frozenset({
            "extensions", "extensions.lower_layers", "extensions.mcp", "host", "host._platform",
            "host.backend", "host.cancellation", "host.errors", "host.file_changes", "host.runtime_facts",
            "host.sandbox", "host.security", "host.worker", "interfaces", "interfaces.a2a",
            "interfaces.channels", "interfaces.cli", "interfaces.mcp_server",
            "interfaces.server", "interfaces.speech", "models", "models.auth", "models.auto_ref",
            "models.catalogue_read", "models.listing", "models.part_ports", "models.providers",
            "models.usage", "operations", "operations.collab", "operations.forge",
            "operations.forge_plane", "operations.mesh", "operations.pr_watchdog",
            "operations.project_logo", "operations.sandbox_manager", "operations.self_update",
            "operations.telemetry", "operations.worker", "runtime", "runtime.agent",
            "runtime.channel_link", "runtime.context", "runtime.conversation", "runtime.evals",
            "runtime.evals_link", "runtime.events", "runtime.execution", "runtime.harnesses",
            "runtime.interface_link", "runtime.jobs", "runtime.lower_layers",
            "runtime.permissions", "runtime.speech_link",
            "runtime.tool_calls", "runtime.verification", "state", "state.abac_policy",
            "state.api_batches", "state.api_files", "state.attachments", "state.audit_chain",
            "state.authority", "state.backend_adapter", "state.event_sink", "state.facts",
            "state.files", "state.forge_connections", "state.identity_header",
            "state.live_events", "state.memory", "state.mesh_state", "state.messages", "state.mesh_use", "state.object_store",
            "state.org_hierarchy", "state.paths", "state.playbook_store", "state.protocols",
            "state.provider_pools", "state.relational", "state.safeguards", "state.sandbox",
            "state.secrets", "state.session_collab", "state.speculative_runs",
            "state.standalone", "state.store", "state.trace_context", "state.user", "state.work",
            "state.worktree",
        }),
        # zstandard: the texts of a conversation's record are packed with it.
        third_party=frozenset({"anyio", "fastapi", "orjson", "pydantic", "starlette", "zstandard"}),
    ),
    # The Utility host's child: each job's module loads when the job first runs.
    "utility host": Role(
        entries=("openprogram.operations.utility_host.__main__",),
        entry_functions=(("openprogram.operations.utility_host.__main__", "main"),),
        ours=frozenset({"host", "host._platform", "host.process_logging", "operations", "operations.utility_host"}),
        third_party=frozenset(),
    ),
}

#: Packages that are a heavy feature themselves: importing one is using it.
FEATURE_PACKAGES = ("openprogram.programs",)


def _path(module: str) -> Path | None:
    base = ROOT.joinpath(*module.split("."))
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    return None


def _type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _imports(body: list[ast.stmt], package: str):
    """(line, module, names) of the imports that run as ``body`` runs."""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(node, ast.If) and _type_checking(node.test):
            yield from _imports(node.orelse, package)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, ()
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = ".".join(parts[: len(parts) - node.level + 1])
                target = f"{base}.{node.module}" if node.module else base
            else:
                target = node.module or ""
            yield node.lineno, target, tuple(alias.name for alias in node.names)
        for field in ("body", "orelse", "handlers", "finalbody"):
            block = getattr(node, field, None)
            if isinstance(block, list) and block and isinstance(block[0], ast.AST):
                yield from _imports(block, package)


def _package_of(module: str) -> str:
    path = _path(module)
    return module if path is not None and path.name == "__init__.py" else module.rpartition(".")[0]


def _targets(module: str, names: tuple[str, ...]) -> list[str]:
    found = [module]
    if module.startswith("openprogram"):
        found += [f"{module}.{n}" for n in names if n != "*" and _path(f"{module}.{n}")]
    return found


@lru_cache(maxsize=None)
def _edges(module: str) -> tuple[tuple[int, str], ...]:
    tree = ast.parse(_path(module).read_text(encoding="utf-8"))
    return tuple((line, target) for line, name, names in _imports(tree.body, _package_of(module))
                 for target in _targets(name, names))


def _function_edges(module: str, function: str) -> tuple[tuple[int, str], ...]:
    tree = ast.parse(_path(module).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function:
            return tuple((line, target) for line, name, names in _imports(node.body, _package_of(module))
                         for target in _targets(name, names))
    raise LookupError(f"{module} has no function {function}")


def _reach(entries, entry_functions=()) -> dict[str, tuple[str, int] | None]:
    """Every module reached, with the importer and line that first reached it."""
    reached: dict[str, tuple[str, int] | None] = {}
    queue: deque[str] = deque()

    def add(module: str, via: tuple[str, int] | None) -> None:
        parts = module.split(".")
        for i in range(1, len(parts) + 1):  # importing a.b.c runs a and a.b first
            name = ".".join(parts[:i])
            if name not in reached:
                reached[name] = via
                if name.startswith("openprogram") and _path(name):
                    queue.append(name)

    for module in entries:
        add(module, None)
    for module, function in entry_functions:
        add(module, None)
        for line, target in _function_edges(module, function):
            add(target, (f"{module}.{function}", line))
    while queue:
        module = queue.popleft()
        for line, target in _edges(module):
            add(target, (module, line))
    return reached


def _how(reached, module: str) -> str:
    steps = []
    while reached.get(module) is not None and len(steps) < 30:
        importer, line = reached[module]
        steps.append(f"{importer}:{line} imports {module}")
        module = importer if importer in reached else importer.rpartition(".")[0]
    return "\n    ".join(steps) or f"{module} is an entry"


def _forbidden(name: str) -> str | None:
    for prefix, why in FORBIDDEN.items():
        if name == prefix or name.startswith(prefix + "."):
            return why
    return None


def _check_role(name: str, role: Role) -> list[str]:
    reached = _reach(role.entries, role.entry_functions)
    problems = [f"{name}: {package} ({why})\n    {_how(reached, package)}"
                for package, why in FORBIDDEN.items() if package in reached]
    ours = {".".join(m.split(".")[1:3]) for m in reached
            if m.startswith("openprogram.") and not _forbidden(m)}
    for package in sorted(ours - role.ours):
        first = next(m for m in reached if m == f"openprogram.{package}")
        problems.append(f"{name}: openprogram.{package} is not allowed here\n    {_how(reached, first)}")
    third = {m.split(".")[0] for m in reached if not m.startswith("openprogram")}
    third -= set(sys.stdlib_module_names) | {"__future__"}
    for package in sorted(third - role.third_party):
        if not _forbidden(package):
            problems.append(f"{name}: third-party {package} is not allowed here\n    {_how(reached, package)}")
    for package in sorted(role.ours - ours):
        problems.append(f"{name}: nothing reaches openprogram.{package} any more: remove it from ours")
    for package in sorted(role.third_party - third):
        problems.append(f"{name}: nothing reaches {package} any more: remove it from third_party")
    return problems


def test_each_role_reaches_only_what_it_declares_before_it_serves():
    problems = [p for name, role in ROLES.items() for p in _check_role(name, role)]
    assert not problems, "\n".join(problems)


def test_importing_a_package_imports_no_heavy_dependency():
    problems = []
    for init in sorted((ROOT / "openprogram").rglob("__init__.py")):
        package = ".".join(init.parent.relative_to(ROOT).parts)
        if package.startswith(FEATURE_PACKAGES) or "__pycache__" in init.parts:
            continue
        reached = _reach((package,))
        problems += [f"{package}: {heavy} ({why})\n    {_how(reached, heavy)}"
                     for heavy, why in FORBIDDEN.items() if heavy in reached]
    assert not problems, "\n".join(problems)


def test_the_walk_sees_module_level_imports_and_not_function_bodies(tmp_path, monkeypatch):
    package = tmp_path / "openprogram" / "probe"
    package.mkdir(parents=True)
    (tmp_path / "openprogram" / "__init__.py").write_text("")
    (package / "__init__.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "import json\n"
        "try:\n    import yaml\nexcept ImportError:\n    yaml = None\n"
        "if TYPE_CHECKING:\n    import httpx\n"
        "def later():\n    import cryptography\n"
        "from . import leaf\n")
    (package / "leaf.py").write_text("import mcp\n")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    _edges.cache_clear()
    try:
        reached = _reach(("openprogram.probe",))
    finally:
        _edges.cache_clear()
    assert {"json", "yaml", "openprogram.probe.leaf", "mcp"} <= set(reached)
    assert "httpx" not in reached and "cryptography" not in reached
    assert _how(reached, "mcp") == ("openprogram.probe.leaf:1 imports mcp\n    "
                                    "openprogram.probe:11 imports openprogram.probe.leaf")
