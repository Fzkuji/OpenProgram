"""Applications whose windows must stay out of captured events and screenshots.

Pure standard library: safe to import on any platform and before any macOS
frameworks are loaded.
"""
from __future__ import annotations

OWN_PREFIX = "ai.openprogram."

# System security and credential prompts: always refused by computer_use in
# every permission mode (including bypass), and always hidden from capture.
CREDENTIAL_BUNDLES = frozenset({
    "com.apple.securityagent",
    "com.apple.loginwindow",
    "com.apple.keychainaccess",
    "com.apple.passwords",
})

# The same on Windows, by program name: the password, PIN and Windows Hello prompt,
# the User Account Control prompt, the sign-in and lock screens, and the two
# windows that show stored passwords (keymgr.dll runs in rundll32). The Windows
# drivers add them, so a program of the same name elsewhere is not refused.
WINDOWS_CREDENTIAL_PROGRAMS = frozenset({
    "credentialuibroker",
    "consent",
    "logonui",
    "lockapp",
    "credwiz",
    "keymgr",
})

# Password managers on Windows, by program name.
WINDOWS_PASSWORD_PROGRAMS = frozenset({
    "1password",
    "bitwarden",
    "dashlane",
    "enpass",
    "keepass",
    "keepassxc",
    "keeperpasswordmanager",
    "lastpass",
    "nordpass",
    "protonpass",
    "proton pass",
    "roboform",
    "strongbox",
})

# All applications excluded from workflow recording and Live Control captures
# and targets: OpenProgram itself, CREDENTIAL_BUNDLES, and password managers.
SENSITIVE_BUNDLES = CREDENTIAL_BUNDLES | frozenset({
    "ai.openprogram.desktop",
    "ai.openprogram.runtime",
    "com.1password.1password",
    "com.agilebits.onepassword7",
    "com.agilebits.onepassword-osx",
    "com.bitwarden.desktop",
    "com.lastpass.lastpassmacdesktop",
    "com.dashlane.dashlanephonefinal",
    "org.keepassxc.keepassxc",
    "com.apple.coreservices.uiagent",
})


def hidden_from_capture(bundle: str, name: str = "", *, refused: frozenset[str] = frozenset()) -> bool:
    """Whether an application's windows stay out of a picture that is kept or sent to a model."""
    return (bundle or "").strip().lower().startswith(OWN_PREFIX) or holds_secrets(bundle, name, refused=refused)


def holds_secrets(bundle: str, name: str = "", *, refused: frozenset[str] = frozenset()) -> bool:
    """Whether an application is a password store or a security window, or one the owner refuses."""
    key = (bundle or "").strip().lower()
    names = {candidate for candidate in (key, (name or "").strip().lower()) if candidate}
    return key in SENSITIVE_BUNDLES and not key.startswith(OWN_PREFIX) or bool(names & refused)


def hidden_on_windows(*names: str, refused: frozenset[str] = frozenset()) -> bool:
    """The same for a Windows application, by its program's file name, its Start menu name or its application id."""
    found = {name.strip().lower() for name in names if name and name.strip()}
    return bool(found & (WINDOWS_CREDENTIAL_PROGRAMS | WINDOWS_PASSWORD_PROGRAMS | refused))


__all__ = ["CREDENTIAL_BUNDLES", "OWN_PREFIX", "SENSITIVE_BUNDLES", "WINDOWS_CREDENTIAL_PROGRAMS",
           "WINDOWS_PASSWORD_PROGRAMS", "hidden_from_capture", "hidden_on_windows", "holds_secrets"]
