"""The core never imports an interface.

Every package under ``openprogram.interfaces`` (openprogram/interfaces: the
Server, the CLI, ACP, the chat channels, speech) is built on the core; the
core reaches them only through ports an interface registers (for example
``openprogram.host.resources.desktop_link``,
``openprogram.runtime.interface_link``, ``openprogram.runtime.channel_link``
and ``openprogram.runtime.speech_link``). Only the composition roots that
start an interface may import one.

The scan reads every module under ``openprogram/`` outside
``openprogram/interfaces/`` as source, so it also sees imports inside
functions and string imports through ``importlib.import_module`` and
``__import__``.
"""
from __future__ import annotations

from pathlib import Path

from scripts.testing.source_facts import Facts, package_modules, read_facts

ROOT = Path(__file__).resolve().parents[3]
INTERFACES = ("openprogram.interfaces",)

# Composition roots: they exist to start an interface.
COMPOSITION_ROOTS = frozenset({
    # ``python -m openprogram`` runs the CLI application.
    "openprogram/__main__.py",
    # The worker process starts the Server, its runtime and its frontend.
    "openprogram/operations/worker/runner.py",
})

def _names_interface(name: object) -> bool:
    return isinstance(name, str) and any(
        name == prefix or name.startswith(prefix + ".") for prefix in INTERFACES
    )


def _interface_imports(facts: Facts) -> list[str]:
    found: list[str] = []
    for one in facts.imports:
        if one.call:
            found += [f"{one.line}: {one.call}({one.module!r})"] * _names_interface(one.module)
        elif one.module:
            found += [f"{one.line}: from {one.module} import …"] * (not one.relative and _names_interface(one.module))
        else:
            found += [f"{one.line}: import {name}" for name in one.names if _names_interface(name)]
    return found


def _core_violations() -> dict[str, list[str]]:
    return {relative: found for relative, facts in package_modules(ROOT).items()
            if not relative.startswith("openprogram/interfaces/") and (found := _interface_imports(facts))}


def test_core_modules_do_not_import_an_interface():
    violations = {
        path: found for path, found in _core_violations().items()
        if path not in COMPOSITION_ROOTS
    }
    assert violations == {}, (
        "core modules import an interface; reach it through a port it registers:\n"
        + "\n".join(f"{path}\n  " + "\n  ".join(found) for path, found in violations.items())
    )


def test_the_scan_sees_function_local_and_string_imports():
    sample = (
        "import importlib\n"
        "def f():\n"
        "    from openprogram.interfaces.server import server\n"
        "    importlib.import_module('openprogram.interfaces.cli')\n"
        "    __import__('openprogram.interfaces.server')\n"
        "    from openprogram.interfaces import cli\n"
        "    from openprogram.interfaces.channels import outbound\n"
        "    import openprogram.interfaces.speech\n"
    )
    assert len(_interface_imports(read_facts("openprogram/sample.py", sample))) == 6
