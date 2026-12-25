"""No browser OpenProgram starts for itself makes the system ask the person for a password.

Chromium takes the key of a profile's cookies from the keychain on macOS and
from the desktop's password store on Linux. A browser on a profile OpenProgram
made is started through Playwright's ``launch``, which gives it a fixed key
instead, or with ``own_browser.own_profile_arguments()``.
"""
from __future__ import annotations

import ast
import re

from openprogram.host._platform import own_browser
from tests.support.repository import ROOT, tracked_source_files

FOLDERS = ("openprogram", "apps", "scripts", "examples", "website")
#: Files that start a browser on a profile OpenProgram made, with the arguments above.
OWN = {"openprogram/host/backend/visual_runtime.py", "openprogram/host/resources/page_pdf.py"}
#: The same in a skill's script, which runs without OpenProgram and names both arguments itself.
OWN_SCRIPTS = {"openprogram/extensions/skills/builtin/office-files/scripts/convert.py"}
#: Files that start a browser with the person's own key, each with the reason.
WITH_THE_PERSONS_KEY = {
    "apps/desktop/main/web-views/browser-profile-import.js":
        "reads the cookies of the person's browser, which its real key encrypts; only when the person imports cookies",
    "openprogram/interfaces/standalone/server.py":
        "opens the web interface in the person's browser with the person's profile",
    "openprogram/programs/applications/browser/firefox.py":
        "the person's Firefox with the person's profile; Firefox keeps its key in the profile",
    "openprogram/programs/applications/browser/extension.py":
        "the person's Chromium browser with the person's profile, reached through the extension the person installed",
    "openprogram/models/gateway/agents/claude_desktop.py":
        "the person's Claude Desktop, whose sign-in its real key encrypts; only when the person starts it",
}
_STARTS = re.compile(r"--(?:user-data-dir|headless=|remote-debugging-(?:port|pipe)|app=|executable-path)")
_COMMENT = re.compile(r"^\s*(?://|/?\*|#).*$", re.MULTILINE)


def _command_text(name: str, source: str) -> str:
    """What of ``source`` can reach a command line: no comments, no docstrings."""
    if not name.endswith(".py"):
        return _COMMENT.sub("", source)
    tree = ast.parse(source)
    statements = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return "\n".join(node.value for node in ast.walk(tree)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in statements)


def _sources() -> dict[str, str]:
    code = {".py", ".js", ".cjs", ".mjs", ".ts", ".tsx", ".sh", ".ps1", ".swift"}
    return {path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8", errors="replace")
            for path in tracked_source_files(*FOLDERS) if path.suffix in code}


def test_every_browser_started_on_a_profile_of_ours_has_the_fixed_key() -> None:
    sources = _sources()
    starts = {name for name, source in sources.items()
              if _STARTS.search(source) and _STARTS.search(_command_text(name, source))}
    assert starts - OWN - OWN_SCRIPTS - WITH_THE_PERSONS_KEY.keys() == set(), (
        "start it through Playwright's launch or with own_browser.own_profile_arguments()")
    assert (OWN | OWN_SCRIPTS | WITH_THE_PERSONS_KEY.keys()) - starts == set(), "these start no browser any more"
    for name in OWN:
        assert "*own_profile_arguments()," in sources[name], name
    for name in OWN_SCRIPTS:
        assert '"--use-mock-keychain", "--password-store=basic", f"--user-data-dir=' in sources[name], name


def test_playwright_keeps_the_arguments_it_gives_every_browser() -> None:
    changed = re.compile(r"ignore_default_args|ignoreDefaultArgs")
    assert [name for name, source in _sources().items() if changed.search(source)] == []


def test_the_desktop_app_has_the_fixed_key() -> None:
    main = _sources()["apps/desktop/main.js"]
    mac = 'if (process.platform === "darwin") app.commandLine.appendSwitch("use-mock-keychain");'
    linux = 'if (process.platform === "linux") app.commandLine.appendSwitch("password-store", "basic");'
    # Statements of the module itself: it is loaded before the App is ready, as a switch needs (shell/loader.js).
    assert {mac, linux} <= set(main.splitlines())
    # With these no cookie may be encrypted: an earlier start wrote none that needs the real key.
    # ``safeStorage`` is taken on Windows only (test_keychain_boundary.py).
    assert not any("safeStorage." in source or "enableCookieEncryption" in source
                   for name, source in _sources().items() if name.startswith("apps/desktop/"))


def test_the_arguments_of_each_system(monkeypatch) -> None:
    for platform, arguments in (("darwin", ["--use-mock-keychain"]), ("linux", ["--password-store=basic"]),
                                ("win32", [])):
        monkeypatch.setattr(own_browser.sys, "platform", platform)
        assert own_browser.own_profile_arguments() == arguments
