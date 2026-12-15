"""Contract: shipped Programs in ``examples/`` import only public SDK or ``host_api``.

User Programs and examples must stay isolated from internal host refactors
(e.g., moving runtime or model helper modules). Allowed ``openprogram`` imports
are top-level ``openprogram``, ``openprogram.errors``, ``openprogram.mcp``, and
the explicit host manifest ``openprogram.programs.host_api``. Any remaining legacy exceptions live
in ``KNOWN_VIOLATIONS`` and shrink to empty as Programs are migrated.
"""

from __future__ import annotations

from collections import defaultdict
import importlib
from pathlib import Path

from scripts.programs.check_imports import find_violations

REPO = Path(__file__).resolve().parents[3]

KNOWN_VIOLATIONS: dict[str, list[str]] = {
    "examples/applications/pdf_editor/backend.py": [
        "openprogram.runtime.agent",
    ],
}


def test_host_api_exports_are_importable() -> None:
    host_api = importlib.import_module("openprogram.programs.host_api")
    missing = [name for name in host_api.__all__ if getattr(host_api, name, None) is None]
    assert missing == []


def test_examples_use_only_public_or_host_api_imports() -> None:
    actual_by_file: dict[str, list[str]] = defaultdict(list)
    unexpected = []
    for v in find_violations(REPO / "examples"):
        rel = v.file.relative_to(REPO).as_posix()
        actual_by_file[rel].append(v.module)
        if v.module not in KNOWN_VIOLATIONS.get(rel, ()):
            unexpected.append(v.format(REPO))

    assert unexpected == [], (
        "examples/ must import only openprogram, openprogram.mcp, or "
        "openprogram.programs.host_api:\n" + "\n".join(unexpected)
    )

    stale = [
        f"{rel}: {sorted(set(KNOWN_VIOLATIONS[rel]) - set(actual_by_file.get(rel, ())))}"
        for rel in sorted(KNOWN_VIOLATIONS)
        if set(KNOWN_VIOLATIONS[rel]) - set(actual_by_file.get(rel, ()))
    ]
    assert stale == [], "remove resolved entries from KNOWN_VIOLATIONS:\n" + "\n".join(stale)
