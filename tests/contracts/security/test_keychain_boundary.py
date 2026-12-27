"""macOS' keychain is the person's: one module reaches it, for declared callers.

``openprogram/host/_platform/keychain.py`` runs macOS' ``security`` for the
features in its ``FEATURES``, with their permission and inside an act of the
person (docs/reference/design/providers/auth/credential-file-hardening.html).
These tests keep every other way closed: the program itself, the Security
framework, libraries that wrap them, Electron's ``safeStorage`` and a Chromium
that looks for its own key there.
"""
from __future__ import annotations

import ast
from pathlib import Path
import re
import subprocess

import pytest

from openprogram.host._platform import keychain
from scripts.testing.file_facts import scan_files

ROOT = Path(__file__).resolve().parents[3]
MODULE = "openprogram.host._platform.keychain"
MODULE_FILE = "openprogram/host/_platform/keychain.py"

#: The only other files that name macOS' ``security``, and which of its
#: commands each may run. None reads or writes an item of the person's.
OTHER_PROGRAMS = {
    # Sign the App and its releases, with a keychain of their own.
    "openprogram/operations/self_update/delivery/signing_keychain.py": {
        "create-keychain", "unlock-keychain", "set-key-partition-list", "list-keychains",
        "set-keychain-settings", "delete-keychain"},
    # The authorization database, which is not the keychain.
    "openprogram/programs/tools/computer_use/computer_use/desktop/macos/locked_use/plugin.py": {"authorizationdb"},
}
#: Where an act of the person arrives that may use the keychain.
ACTS = {
    "openprogram/interfaces/server/routes/settings/harness_models.py",  # a pick or a switch on an agent's card
    "openprogram/interfaces/cli/commands/providers/gateway.py",  # `openprogram gateway connect|disconnect`
    "openprogram/interfaces/cli/commands/maintenance/uninstall.py",  # `openprogram uninstall`, once it is confirmed
}
#: Electron's ``safeStorage`` on Windows only, where its key is protected by the
#: sign-in to Windows (DPAPI) and nothing is asked: the text the App's terminals keep.
WINDOWS_ONLY = {"apps/desktop/main.js": ['storage: process.platform === "win32" ? require("electron").safeStorage : null,']}
#: What of the module takes or gives an item; the rest only says who is asking.
REACHES = {"read_password", "write_password", "write_url_password", "remove_url_password", "_run", "_take"}
ASKS = {"in_act", "KeychainError", "NotAllowed", "NoItem"}

COMMANDS = (r"(?:find|add|delete|set)-(?:generic|internet)-password(?:-partition-list)?|find-(?:key|certificate|identity)|"
            r"(?:create|unlock|lock|delete|default|login|list|dump)-keychains?|set-keychain-\w+|set-key-partition-list|"
            r"show-keychain-info|authorizationdb")
PROGRAM = re.compile(rf"/usr/bin/security\b|\bsecurity\s+(?:-i\b|{COMMANDS})|^(?:{COMMANDS})(?:\s|$)")
FRAMEWORK = re.compile(r"\bSec(?:Item|Keychain)[A-Z]\w*|Security\.framework|\bkSecClass\w*")
LIBRARIES = {"keyring", "keyrings", "secretstorage", "browser_cookie3", "pycookiecheat", "Security", "keytar"}
#: Calls whose first argument names the program they start.
STARTS = {"run", "Popen", "call", "check_call", "check_output", "system", "popen", "create_subprocess_exec",
          "create_subprocess_shell", "spawn", "which", "_run"}


def _files(*suffixes: str) -> list[Path]:
    """The product's own sources with one of ``suffixes`` (``none``: a script or hook without one):
    what git holds, or a new file it does not ignore."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
         "openprogram", "scripts", "apps/desktop", "apps/cli", "apps/web"],
        cwd=ROOT, check=True, capture_output=True, text=True).stdout.split("\0")
    return [ROOT / name for name in sorted(listed)
            if (Path(name).suffix or "none") in suffixes and "/tests/" not in name and (ROOT / name).is_file()]


_docs = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _python_uses(source: str) -> list[tuple[int, str]]:
    """Each way to the keychain in a Python source, docstrings and comments aside."""
    tree = ast.parse(source)
    prose = {id(node.body[0].value) for node in ast.walk(tree)
             if isinstance(node, _docs) and node.body and isinstance(node.body[0], ast.Expr)}
    prose |= {id(node.value) for node in ast.walk(tree)  # a string that stands alone says something, does nothing
              if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    uses = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose:
            if PROGRAM.search(node.value) or FRAMEWORK.search(node.value):
                uses.append((node.lineno, node.value))
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            first = node.args[0] if node.args else None
            if name in STARTS and isinstance(first, ast.Constant) and first.value == "security":
                uses.append((node.lineno, "security"))
        elif isinstance(node, (ast.List, ast.Tuple)):
            first = node.elts[0] if node.elts else None
            if len(node.elts) > 1 and isinstance(first, ast.Constant) and first.value == "security" \
                    and isinstance(node.elts[1], ast.Constant) and re.match(rf"-|{COMMANDS}", str(node.elts[1].value)):
                uses.append((node.lineno, "security"))
        elif isinstance(node, ast.Import):
            uses += [(node.lineno, alias.name) for alias in node.names if alias.name.split(".")[0] in LIBRARIES]
        elif isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] in LIBRARIES:
            uses.append((node.lineno, node.module))
        elif isinstance(node, (ast.Attribute, ast.Name)) and FRAMEWORK.search(getattr(node, "attr", getattr(node, "id", ""))):
            uses.append((node.lineno, ast.unparse(node)))
    return uses


def _script_uses(source: str) -> list[tuple[int, str]]:
    """Each way to the keychain in a shell, JavaScript, TypeScript, C or Swift source, comment lines aside."""
    uses = []
    for number, line in enumerate(source.splitlines(), 1):
        if re.match(r"\s*(//|#(?!include|import)|/?\*)", line):
            continue
        if (PROGRAM.search(line) or FRAMEWORK.search(line) or re.search(rf"[\"'`](?:{COMMANDS})[\"'`\s]", line)
                or re.search(r"\b(?:exec|spawn)\w*\(\s*[\"']security[\"']", line)
                or re.search(r"\bsafeStorage\b|[\"']keytar[\"']|enableCookieEncryption", line, re.I)):
            uses.append((number, line.strip()))
    return uses


def _file_uses(name: str, source: str) -> list[list]:
    if Path(name).suffix == ".py":
        if not re.search(r"security|Sec(Item|Keychain)|keyring|secretstorage|cookie|keychain|-password|Security", source):
            return []
        uses = _python_uses(source)
    else:
        uses = _script_uses(source)
    return [list(use) for use in uses]


def _uses() -> dict[str, list[tuple[int, str]]]:
    files = _files(".py", "none", ".sh", ".bash", ".zsh", ".js", ".jsx", ".cjs", ".mjs", ".ts", ".tsx", ".c", ".m",
                   ".mm", ".swift", ".json", ".yml", ".plist")
    sources = ((path.relative_to(ROOT).as_posix(),
                path.read_text(encoding="utf-8", errors="strict" if path.suffix == ".py" else "replace"))
               for path in files)
    return {name: [(line, text) for line, text in uses]
            for name, uses in scan_files(sources, _file_uses, checker=__file__) if uses}


def test_one_module_reaches_the_keychain() -> None:
    found = _uses()
    assert MODULE_FILE in found, "the search no longer finds what it is for"
    windows_only = {name: [line for _number, line in found.pop(name, [])] for name in WINDOWS_ONLY}
    assert windows_only == WINDOWS_ONLY
    others = {name: uses for name, uses in found.items() if name != MODULE_FILE and name not in OTHER_PROGRAMS}
    assert not others, f"reach macOS' keychain through {MODULE_FILE} only: {others}"
    assert set(OTHER_PROGRAMS) <= set(found), "take a file that no longer runs security off the list"


def test_signing_and_the_unlock_plug_in_name_no_item_of_the_person() -> None:
    for name, allowed in OTHER_PROGRAMS.items():
        source = (ROOT / name).read_text(encoding="utf-8")
        named = set(re.findall(rf"(?<![\w-])(?:{COMMANDS})(?![\w-])", source)) - {"login-keychain"}
        assert named <= allowed, (name, named - allowed)


def _names_used(source: str) -> set[str]:
    """What a source takes of the module, however it imports it."""
    tree = ast.parse(source)
    package, _, leaf = MODULE.rpartition(".")
    names, used = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == MODULE:
            used |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and (node.module == package or (node.level and node.module == "_platform")):
            names |= {alias.asname or alias.name for alias in node.names if alias.name == leaf}
        elif isinstance(node, ast.Import):
            names |= {alias.asname for alias in node.names if alias.name == MODULE and alias.asname}
            used |= {"*" for alias in node.names if alias.name == MODULE and not alias.asname}
    return used | {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                   and isinstance(node.value, ast.Name) and node.value.id in names}


def test_only_declared_features_and_acts_use_the_module() -> None:
    callers, acts, unknown = {}, set(), {}
    for path in _files(".py"):
        source, name = path.read_text(encoding="utf-8"), path.relative_to(ROOT).as_posix()
        if name == MODULE_FILE or "keychain" not in source:
            continue
        used = _names_used(source)
        if used & REACHES:
            callers[name] = {node.args[0].value for node in ast.walk(ast.parse(source))
                             if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in REACHES
                             and getattr(getattr(node.func, "value", None), "id", "") == "keychain"}
        if "explicit_act" in used:
            acts.add(name)
        if rest := used - REACHES - ASKS - {"explicit_act"}:
            unknown[name] = rest
    assert callers == {name: {feature} for feature, name in keychain.FEATURES.items()}
    assert acts == ACTS, "an act of the person arrives at a settings route or a command, nowhere else"
    assert not unknown


def test_no_browser_looks_for_its_own_key() -> None:
    """Chromium keeps a key in the keychain unless told otherwise; Playwright tells it."""
    started = {"--user-data-dir=": [], "ignore_default_args": [], "ignoreDefaultArgs": []}
    for path in _files(".py", ".js", ".cjs", ".mjs", ".ts"):
        source = path.read_text(encoding="utf-8")
        for mark, names in started.items():
            if mark in source and "--use-mock-keychain" not in source:
                names.append(path.relative_to(ROOT).as_posix())
    assert not started["ignore_default_args"] + started["ignoreDefaultArgs"]
    assert started["--user-data-dir="] == [
        "apps/desktop/main/web-views/browser-profile-import.js",  # reads the person's cookies as they ask, told first
        "openprogram/models/gateway/agents/claude_desktop.py",  # the person's own Claude App, as they start it
    ]
    # At the top level, so before the App is ready, when Chromium has read its switches.
    assert '\nif (process.platform === "darwin") app.commandLine.appendSwitch("use-mock-keychain");\n' in (
        ROOT / "apps/desktop/main.js").read_text(encoding="utf-8")


def test_no_dependency_opens_the_keychain() -> None:
    wrapped = re.compile(r'^\s*name = "(keyring|secretstorage|browser-cookie3|pycookiecheat|pyobjc-framework-security)"$'
                         r'|"node_modules/(?:[^"]*/)?(keytar|keyring|keychain|node-keychain|cross-keychain)"', re.M)
    for name in ("uv.lock", "package-lock.json", "scripts/release/office/package-lock.json"):
        assert not wrapped.findall((ROOT / name).read_text(encoding="utf-8")), name


@pytest.mark.parametrize("source", [
    'subprocess.run(["security", "find-generic-password", "-s", "x"])',
    'subprocess.run(["security", "-i"], input=line)',
    'subprocess.Popen(("/usr/bin/security", *args))',
    'run("security", "dump-keychain")',
    'os.system("security find-internet-password -s x")',
    'argv = [tool, "find-generic-password"]',
    'line = f"add-generic-password -U -s {service} -w {secret}"',
    'import keyring',
    'from browser_cookie3 import chrome',
    'from Security import SecItemCopyMatching',
    'lib.SecKeychainFindGenericPassword(None)',
    'ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")',
])
def test_the_search_finds_a_use_in_python(source: str) -> None:
    assert _python_uses(source)
    assert not _python_uses(f'"""{source.replace(chr(34), chr(39))}"""\nsettings.get("security")\nrow = ["security", "rules"]')


@pytest.mark.parametrize("source", [
    'security find-generic-password -s x',
    'execFile("/usr/bin/security", ["-i"])',
    'execFile(tool, ["find-generic-password"])',
    'spawn("security", ["-i"])',
    'child.stdin.end(`add-generic-password -U -s ${service}`)',
    'const { safeStorage } = require("electron")',
    'SecItemCopyMatching(query, &found)',
])
def test_the_search_finds_a_use_in_a_script(source: str) -> None:
    assert _script_uses(source)
    assert not _script_uses(f"// {source}\nconst kinds = ['security', 'rules'];")


@pytest.mark.parametrize("source, name", [
    (f"from {MODULE} import read_password\nread_password('agy', 's', 'a', permitted=True)", "read_password"),
    ("from openprogram.host._platform import keychain as k\nk.explicit_act()", "explicit_act"),
    (f"import {MODULE}", "*"),
])
def test_the_search_finds_a_caller_however_it_imports(source: str, name: str) -> None:
    assert name in _names_used(source)
