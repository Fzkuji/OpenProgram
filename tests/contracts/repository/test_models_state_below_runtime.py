"""Models and state sit below the runtime and never import it.

``openprogram.models`` (providers, auth, usage) and ``openprogram.state``
(stores, memory, settings) are what the runtime is built on. When they need
something only the runtime has, the runtime hands it down: a parameter
from its caller, a hook or port it fills in when it loads
(``state.memory.writer_agent``,
``state.store.current``, ``state.execution_facts``, ``state.event_sink``;
see ``runtime.lower_layers``), or a table it owns
(``runtime.agent.provider_runtimes``). There are no exceptions, at module
level or inside a function.

The scan reads every module under ``openprogram/models`` and
``openprogram/state`` as source, so it also sees imports inside functions,
relative imports that climb out of the package, and string imports through
``importlib.import_module`` and ``__import__``.
"""
from __future__ import annotations

from pathlib import Path

from scripts.testing.source_facts import Facts, package_modules, read_facts

ROOT = Path(__file__).resolve().parents[3]
LOWER_LAYERS = ("openprogram/models", "openprogram/state")
RUNTIME = "openprogram.runtime"


def _names_runtime(name: object) -> bool:
    return isinstance(name, str) and (name == RUNTIME or name.startswith(RUNTIME + "."))


def _runtime_imports(facts: Facts, *, module_level_only: bool = False) -> list[str]:
    """The imports of the runtime, or only those that run when the module is imported."""
    found: list[str] = []
    for one in facts.imports:
        if module_level_only and not one.loads:
            continue
        if one.call:
            found += [f"{one.call}({one.module!r})"] * _names_runtime(one.module)
        elif _names_runtime(one.module):
            found.append(f"from {one.module} import …")
        elif one.module == "openprogram" and "runtime" in one.names:
            found.append("from openprogram import runtime")
        elif not one.module:
            found += [f"import {name}" for name in one.names if _names_runtime(name)]
    return found


def _violations(*, module_level_only: bool = False) -> dict[str, frozenset[str]]:
    return {relative: frozenset(found) for relative, facts in package_modules(ROOT).items()
            if relative.startswith(tuple(f"{layer}/" for layer in LOWER_LAYERS))
            and (found := _runtime_imports(facts, module_level_only=module_level_only))}


def test_no_module_imports_the_runtime_when_it_loads():
    """No exceptions at module level: loading models or state never loads the runtime."""
    violations = _violations(module_level_only=True)
    assert violations == {}, (
        "models/state import the runtime at module level:\n"
        + "\n".join(f"{path}\n  " + "\n  ".join(sorted(found)) for path, found in violations.items())
    )


def test_models_and_state_do_not_import_the_runtime():
    """No exceptions inside functions either."""
    violations = _violations()
    assert violations == {}, (
        "models/state import the runtime; have the runtime pass it down "
        "(a parameter, a registered hook or port, a table it owns):\n"
        + "\n".join(
            f"{path}\n  " + "\n  ".join(sorted(found))
            for path, found in violations.items()
        )
    )


def _facts(source: str) -> Facts:
    return read_facts("openprogram/state/sample/module.py", source)


def test_the_scan_sees_function_local_relative_and_string_imports():
    sample = _facts(
        "import importlib\n"
        "def f():\n"
        "    from openprogram.runtime.context.session_dag import render\n"
        "    from ...runtime.events import emit\n"
        "    from openprogram import runtime\n"
        "    import openprogram.runtime.agent\n"
        "    importlib.import_module('openprogram.runtime.agent')\n"
        "    __import__('openprogram.runtime')\n"
        "    from ..store import session\n"
    )
    assert len(_runtime_imports(sample)) == 6
    assert _runtime_imports(sample, module_level_only=True) == []

    sample = _facts(
        "try:\n"
        "    from openprogram.runtime.context.session_dag.render import render_dag_messages\n"
        "except ImportError:\n"
        "    render_dag_messages = None\n"
    )
    assert len(_runtime_imports(sample, module_level_only=True)) == 1
