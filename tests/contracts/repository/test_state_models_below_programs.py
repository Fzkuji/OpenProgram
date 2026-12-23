"""State and models sit below Programs and extensions and never import them.

``openprogram.state`` (stores, memory, settings) and ``openprogram.models``
(providers, auth, usage) are what Programs and extensions are built on. When
they need something only a Program has — the registered web-search backends
for a settings choice list, the Goal tool's budget record for usage metering,
the browser's argument normaliser — the upper layer hands it down through a
port the lower layer owns and the upper layer fills when it loads, exactly as
the runtime does in ``runtime.lower_layers``. There are no exceptions, at
module level or inside a function.

The scan reads every module under ``openprogram/state`` and
``openprogram/models`` as source, so it also sees imports inside functions,
relative imports that climb out of the package, and string imports through
``importlib.import_module`` and ``__import__``. Imports that break the rule
today are listed in ``ALLOWED``; the test fails on a new one and on an entry
that no longer occurs, so the list only shrinks.
"""
from __future__ import annotations

from pathlib import Path

from scripts.testing.source_facts import Facts, module_name, package_modules

ROOT = Path(__file__).resolve().parents[3]
LOWER_LAYERS = ("openprogram/state", "openprogram/models")
UPPER = ("openprogram.programs", "openprogram.extensions")

# (file, imported module) pairs that break the rule today. Remove an entry
# when its import goes away; never add one.
ALLOWED: frozenset[tuple[str, str]] = frozenset({})


def _within(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


def _imported_modules(facts: Facts) -> set[str]:
    """Every module a file imports, resolved to absolute names."""
    return {name for found in facts.imports for name in found.modules()}


def _scan() -> dict[tuple[str, str], str]:
    package = package_modules(ROOT)
    modules = set(map(module_name, package))
    violations: dict[tuple[str, str], str] = {}
    for layer in LOWER_LAYERS:
        for relative, facts in package.items():
            if not relative.startswith(f"{layer}/"):
                continue
            # Keep the names that are modules (drop ``package.attribute`` guesses).
            for name in sorted(_imported_modules(facts) & modules):
                if _within(name, UPPER):
                    violations[(relative, name)] = layer
    return violations


def test_state_and_models_do_not_import_programs_or_extensions():
    violations = _scan()
    new = sorted(pair for pair in violations if pair not in ALLOWED)
    stale = sorted(pair for pair in ALLOWED if pair not in violations)
    assert new == [], (
        "state/models import Programs or extensions; have the upper layer hand it "
        "down through a port it fills when it loads (do not allow it):\n"
        + "\n".join(f"  {file}: {name}" for file, name in new)
    )
    assert stale == [], "these allowed imports are gone; delete them from ALLOWED:\n" + "\n".join(
        f"  {pair!r}," for pair in stale
    )
