"""The host layer sits below the runtime and Programs and never imports them.

``openprogram.host`` — the machine the agent runs on: backends, environments,
the sandbox, managed processes, resources, system access, the platform
bindings — is what the runtime and Programs are built on. When a host module
needs a runtime fact (the bound session and execution, whether the worker is
stopping, the execution store) or a Program's service, the upper layer hands
it down: ``state.execution_facts`` and ``state.event_sink`` already carry the
session facts and the event bus, and a port the host owns carries the rest,
filled by ``runtime.lower_layers`` when the runtime loads. Code that is really
a runtime or Program feature does not live in ``host/`` at all. There are no
exceptions, at module level or inside a function.

The scan reads every module under ``openprogram/host`` as source, so it also
sees imports inside functions, relative imports that climb out of the
package, and string imports through ``importlib.import_module`` and
``__import__``. Imports that break the rule today are listed in ``ALLOWED``;
the test fails on a new one and on an entry that no longer occurs, so the
list only shrinks.
"""
from __future__ import annotations

from pathlib import Path

from scripts.testing.source_facts import Facts, module_name, package_modules

ROOT = Path(__file__).resolve().parents[3]
HOST = "openprogram/host"
UPPER = ("openprogram.runtime", "openprogram.programs", "openprogram.extensions")

# (file, imported module) pairs that break the rule today. Remove an entry
# when its import goes away; never add one.
ALLOWED: frozenset[tuple[str, str]] = frozenset({
})


def _within(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


def _imported_modules(facts: Facts) -> set[str]:
    """Every module a file imports, resolved to absolute names."""
    return {name for found in facts.imports for name in found.modules()}


def _scan() -> dict[tuple[str, str], str]:
    package = package_modules(ROOT)
    modules = set(map(module_name, package))
    violations: dict[tuple[str, str], str] = {}
    for relative, facts in package.items():
        if not relative.startswith(f"{HOST}/"):
            continue
        # Keep the names that are modules (drop ``package.attribute`` guesses).
        for name in sorted(_imported_modules(facts) & modules):
            if _within(name, UPPER):
                violations[(relative, name)] = HOST
    return violations


def test_host_does_not_import_the_runtime_or_programs():
    violations = _scan()
    new = sorted(pair for pair in violations if pair not in ALLOWED)
    stale = sorted(pair for pair in ALLOWED if pair not in violations)
    assert new == [], (
        "host imports the runtime or Programs; have the upper layer hand it down "
        "through a port it fills when it loads, or move the module up (do not allow it):\n"
        + "\n".join(f"  {file}: {name}" for file, name in new)
    )
    assert stale == [], "these allowed imports are gone; delete them from ALLOWED:\n" + "\n".join(
        f"  {pair!r}," for pair in stale
    )
