"""Contract and unit tests for the single source of truth in ``protected_bundles``."""
from __future__ import annotations

import ast
from pathlib import Path

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import (
    base,
    protected_bundles,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
PROTECTED_BUNDLES_REL = (
    "openprogram/programs/tools/computer_use/computer_use/desktop/cross_platform/protected_bundles.py"
)


def test_credential_and_sensitive_bundles_hierarchy():
    expected_credential = frozenset({
        "com.apple.securityagent",
        "com.apple.loginwindow",
        "com.apple.keychainaccess",
        "com.apple.passwords",
    })
    assert protected_bundles.CREDENTIAL_BUNDLES == expected_credential
    assert len(protected_bundles.CREDENTIAL_BUNDLES) == 4
    assert len(protected_bundles.SENSITIVE_BUNDLES) == 14
    assert protected_bundles.CREDENTIAL_BUNDLES <= protected_bundles.SENSITIVE_BUNDLES
    assert "com.agilebits.onepassword7" in protected_bundles.SENSITIVE_BUNDLES
    assert "com.1password.1password" in protected_bundles.SENSITIVE_BUNDLES


def test_base_reexports_credential_bundles_without_widening_computer_use_refusals():
    assert base.ALWAYS_REFUSED_BUNDLES is protected_bundles.CREDENTIAL_BUNDLES
    assert len(base.ALWAYS_REFUSED_BUNDLES) == 4
    # Password managers stay in SENSITIVE_BUNDLES only so computer_use's refusal scope is unchanged.
    assert "com.1password.1password" not in base.ALWAYS_REFUSED_BUNDLES
    assert "com.agilebits.onepassword7" not in base.ALWAYS_REFUSED_BUNDLES


def test_hidden_from_capture_covers_dev_app_sensitive_and_refused():
    assert protected_bundles.hidden_from_capture("ai.openprogram.desktop.dev", "OpenProgram Dev")
    assert protected_bundles.hidden_from_capture("ai.openprogram.desktop", "OpenProgram")
    assert protected_bundles.hidden_from_capture("com.apple.securityagent", "SecurityAgent")
    assert protected_bundles.hidden_from_capture("com.agilebits.onepassword7", "1Password 7")
    assert protected_bundles.hidden_from_capture(
        "com.example.Vault", "Vault", refused=frozenset({"com.example.vault"})
    )
    assert protected_bundles.hidden_from_capture(
        "com.example.chat", "Signal", refused=frozenset({"signal"})
    )
    assert not protected_bundles.hidden_from_capture(
        "com.apple.Safari", "Safari", refused=frozenset({"signal"})
    )
    assert not protected_bundles.hidden_from_capture("", "", refused=frozenset({""}))


def test_protected_bundles_imports_no_macos_frameworks():
    source_path = REPO_ROOT / PROTECTED_BUNDLES_REL
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    forbidden_roots = {
        "AppKit",
        "ApplicationServices",
        "Cocoa",
        "CoreFoundation",
        "Foundation",
        "Quartz",
        "ScreenCaptureKit",
        "objc",
        "openprogram",
    }
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".", 1)[0])
    assert imported.isdisjoint(forbidden_roots), f"Unexpected imports in protected_bundles.py: {imported & forbidden_roots}"


def test_onepassword7_literal_appears_only_in_protected_bundles():
    hits: list[str] = []
    for path in sorted((REPO_ROOT / "openprogram").rglob("*.py")):
        if "com.agilebits.onepassword7" in path.read_text(encoding="utf-8", errors="ignore"):
            hits.append(path.relative_to(REPO_ROOT).as_posix())
    assert hits == [PROTECTED_BUNDLES_REL], (
        f"com.agilebits.onepassword7 must only appear in {PROTECTED_BUNDLES_REL}, found in: {hits}"
    )
