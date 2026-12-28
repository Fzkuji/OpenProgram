"""Contract and unit tests for ``protected_bundles`` (own prefix + user-only refused_apps)."""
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


def test_no_builtin_credential_or_password_manager_denylists():
    for removed in (
        "CREDENTIAL_BUNDLES",
        "SENSITIVE_BUNDLES",
        "WINDOWS_CREDENTIAL_PROGRAMS",
        "WINDOWS_PASSWORD_PROGRAMS",
        "holds_secrets",
    ):
        assert not hasattr(protected_bundles, removed), f"{removed} should be removed"
    assert not hasattr(base, "ALWAYS_REFUSED_BUNDLES")
    assert not hasattr(base, "password_fields_refused")
    assert not hasattr(base, "refuse_password_field")


def test_hidden_from_capture_and_windows_obey_only_own_prefix_and_user_refused():
    assert protected_bundles.OWN_PREFIX == "ai.openprogram."
    # OpenProgram's own bundles remain hidden from display captures.
    assert protected_bundles.hidden_from_capture("ai.openprogram.desktop.dev", "OpenProgram Dev")
    assert protected_bundles.hidden_from_capture("ai.openprogram.desktop", "OpenProgram")
    assert not protected_bundles.is_refused("ai.openprogram.desktop", "OpenProgram")

    # Password managers and system authentication windows are neither refused nor hidden by default.
    for bundle, name in (
        ("com.apple.securityagent", "SecurityAgent"),
        ("com.apple.loginwindow", "loginwindow"),
        ("com.apple.keychainaccess", "Keychain Access"),
        ("com.apple.passwords", "Passwords"),
        ("com.apple.coreservices.uiagent", "CoreServicesUIAgent"),
        ("com.1password.1password", "1Password"),
        ("com.agilebits.onepassword7", "1Password 7"),
        ("com.bitwarden.desktop", "Bitwarden"),
        ("org.keepassxc.keepassxc", "KeePassXC"),
    ):
        assert not protected_bundles.hidden_from_capture(bundle, name)
        assert not protected_bundles.is_refused(bundle, name)

    for program in (
        "1Password",
        "Bitwarden",
        "KeePassXC",
        "CredentialUIBroker",
        "consent",
        "LogonUI",
        "LockApp",
        "credwiz",
        "keymgr",
    ):
        assert not protected_bundles.hidden_on_windows(program)

    # Explicit user-configured computer_use.refused_apps entries still apply.
    assert protected_bundles.hidden_from_capture(
        "com.example.Vault", "Vault", refused=frozenset({"com.example.vault"})
    )
    assert protected_bundles.hidden_from_capture(
        "com.example.chat", "Signal", refused=frozenset({"signal"})
    )
    assert protected_bundles.is_refused("com.example.chat", "Signal", refused=frozenset({"signal"}))
    assert protected_bundles.hidden_on_windows("Signal", refused=frozenset({"signal"}))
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


def test_no_hardcoded_password_manager_bundles_in_computer_use_or_live_control():
    for root in (
        REPO_ROOT / "openprogram/programs/tools/computer_use",
        REPO_ROOT / "openprogram/programs/applications/live_control",
    ):
        for path in sorted(root.rglob("*.py")):
            text = path.read_text(encoding="utf-8", errors="ignore")
            for literal in (
                "com.agilebits.onepassword7",
                "com.1password.1password",
                "com.bitwarden.desktop",
                "com.apple.keychainaccess",
                "com.apple.securityagent",
                "credentialuibroker",
            ):
                assert literal not in text.lower(), f"Unexpected {literal!r} in {path.relative_to(REPO_ROOT)}"
