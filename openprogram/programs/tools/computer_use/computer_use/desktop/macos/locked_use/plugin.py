"""The unlock plug-in: building its bundle, installing it with the unlock rule, and removing both.

The bundle is built from ``OpenProgramUnlock.c`` into the runtime's identity
App (``scripts/release/build-macos-runtime-app.py``), so a release signs it
with the runtime. Installing copies it to ``/Library/Security/SecurityAgentPlugins``,
adds the right ``ai.openprogram.unlock`` whose one mechanism is its
``allow``, and puts that right first in ``system.login.screensaver``, which
becomes one of its rights (``k-of-n`` 1): ours, any other there (Codex adds
its own), then the password. Removing takes out only what installing added.
Both need an administrator: macOS asks for the password in its own dialog.
"""
from __future__ import annotations

import logging
import plistlib
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

_log = logging.getLogger(__name__)

NAME = "OpenProgramUnlock"
BUNDLE = f"{NAME}.bundle"
IDENTIFIER = "ai.openprogram.unlock"
RIGHT = "ai.openprogram.unlock"
MECHANISM = f"{NAME}:allow"
UNLOCK_RULE = "system.login.screensaver"
PLUGINS = Path("/Library/Security/SecurityAgentPlugins")
INSTALLED = PLUGINS / BUNDLE
SOURCE = Path(__file__).with_name(f"{NAME}.c")
# The process the plug-in takes answers from, as its code requires (``PEER_REQUIREMENT``).
RUNTIME_REQUIREMENT = ('identifier "ai.openprogram.runtime" and anchor apple generic '
                       'and certificate leaf[subject.OU] = "P7U5M4PX5L"')
PASSWORD = "use-login-window-ui"


class PluginError(RuntimeError):
    pass


def build(destination: Path) -> Path:
    """Build the bundle at ``destination`` (a ``.bundle`` path) for both Mac architectures, signed ad hoc."""
    destination = Path(destination)
    executable = destination / "Contents" / "MacOS" / NAME
    executable.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["clang", "-O2", "-Wall", "-Wextra", "-Werror", "-bundle", "-mmacosx-version-min=11.0",
                    "-arch", "arm64", "-arch", "x86_64", "-framework", "Security", "-framework", "CoreFoundation",
                    str(SOURCE), "-o", str(executable)], check=True)
    with (destination / "Contents" / "Info.plist").open("wb") as stream:
        plistlib.dump({"CFBundleIdentifier": IDENTIFIER, "CFBundleName": NAME, "CFBundleExecutable": NAME,
                       "CFBundlePackageType": "BNDL", "CFBundleVersion": "1", "CFBundleShortVersionString": "1",
                       "CFBundleInfoDictionaryVersion": "6.0", "LSMinimumSystemVersion": "11.0"},
                      stream, sort_keys=True)
    subprocess.run(["codesign", "--force", "--sign", "-", "--identifier", IDENTIFIER, "--timestamp=none",
                    str(destination)], check=True)
    return destination


def _enclosing_app_bundle(candidate: str | Path | None) -> Path | None:
    if not candidate:
        return None
    for raw in (Path(candidate), Path(candidate).resolve()):
        for current in (raw, *raw.parents):
            if current.suffix == ".app" and current.is_dir():
                return current
    return None


def runtime_app() -> Path | None:
    """The runtime's identity App this worker runs as, else ``None``."""
    found = _enclosing_app_bundle(sys.executable)
    if found is not None:
        return found
    try:
        from openprogram.host._platform.runtime_layout import current_runtime

        rt = current_runtime()
        if rt is not None:
            return _enclosing_app_bundle(rt.layout.launcher())
    except Exception:
        _log.debug("resolving runtime launcher app bundle failed", exc_info=True)
    return None


def shipped() -> Path | None:
    """The bundle that came with this runtime."""
    app = runtime_app()
    bundle = app / "Contents" / "Resources" / BUNDLE if app else None
    return bundle if bundle is not None and (bundle / "Contents" / "MacOS" / NAME).is_file() else None


def runtime_is_signed() -> bool:
    """Whether this worker is the runtime the plug-in answers to: OpenProgram's Developer ID signature."""
    app = runtime_app()
    if app is None:
        return False
    checked = subprocess.run(["codesign", "--verify", f"-R={RUNTIME_REQUIREMENT}", str(app)],
                             capture_output=True, text=True)
    return checked.returncode == 0


def _read_rule(name: str) -> dict | None:
    read = subprocess.run(["security", "authorizationdb", "read", name], capture_output=True)
    if read.returncode != 0 or not read.stdout.strip():
        return None
    try:
        return plistlib.loads(read.stdout)
    except Exception:
        return None


def _rights(rule: dict) -> list[str]:
    value = rule.get("rule")
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str):
        return [value]
    return [PASSWORD]


def _with_ours(rule: dict) -> dict:
    """The unlock rule with our right first and the others after it, any one of them enough."""
    rights = [right for right in _rights(rule) if right != RIGHT]
    if PASSWORD not in rights:
        rights.append(PASSWORD)
    kept = {key: value for key, value in rule.items() if key not in ("created", "modified")}
    return {**kept, "class": "rule", "rule": [RIGHT, *rights], "k-of-n": 1}


def _without_ours(rule: dict) -> dict:
    rights = [right for right in _rights(rule) if right != RIGHT] or [PASSWORD]
    kept = {key: value for key, value in rule.items() if key not in ("created", "modified")}
    if rights == [PASSWORD]:
        kept.pop("k-of-n", None)
        return {**kept, "class": "rule", "rule": [PASSWORD]}
    return {**kept, "class": "rule", "rule": rights, "k-of-n": 1}


def _right() -> dict:
    """Our right: the plug-in's mechanism, asked only by Apple's security code, one try."""
    return {"class": "evaluate-mechanisms", "mechanisms": [MECHANISM], "shared": True, "tries": 1, "version": 1,
            "identifier": "com.apple.security", "requirement": 'identifier "com.apple.security" and anchor apple',
            "comment": "Screen unlock that asks OpenProgram whether a running computer_use turn started it."}


def installed() -> bool:
    """Whether the bundle is in place and the unlock rule asks it first."""
    rule = _read_rule(UNLOCK_RULE)
    return (INSTALLED / "Contents" / "MacOS" / NAME).is_file() and rule is not None and _rights(rule)[:1] == [RIGHT] \
        and _read_rule(RIGHT) is not None


def _as_administrator(script: str) -> None:
    """Run ``script`` with sh as root, after macOS asks the user for an administrator's password."""
    with tempfile.TemporaryDirectory(prefix="openprogram-unlock-") as folder:
        path = Path(folder) / "run.sh"
        path.write_text("set -eu\n" + script, encoding="utf-8")
        command = f"/bin/sh {shlex.quote(str(path))}"
        apple = f'do shell script "{command}" with administrator privileges'
        done = subprocess.run(["osascript", "-e", apple], capture_output=True, text=True)
        if done.returncode != 0:
            said = (done.stderr or done.stdout or "").strip()
            if "-128" in said or "canceled" in said.lower() or "cancelled" in said.lower():
                raise PluginError("the administrator password was not given, so nothing changed")
            raise PluginError(f"installing needs an administrator and failed: {said or done.returncode}")


def install() -> None:
    """Install the plug-in and put it first in the unlock rule."""
    if sys.platform != "darwin":
        raise PluginError("working while the screen is locked is only on macOS")
    if not runtime_is_signed():
        raise PluginError("this OpenProgram is not signed with OpenProgram's Developer ID, which the unlock "
                          "plug-in answers to; it works in the OpenProgram installed from a release")
    bundle = shipped()
    if bundle is None:
        raise PluginError("this OpenProgram has no unlock plug-in in its runtime; update it")
    rule = _read_rule(UNLOCK_RULE) or {"class": "rule", "rule": [PASSWORD]}
    with tempfile.TemporaryDirectory(prefix="openprogram-unlock-rules-") as folder:
        right_file, rule_file = Path(folder) / "right.plist", Path(folder) / "rule.plist"
        right_file.write_bytes(plistlib.dumps(_right()))
        rule_file.write_bytes(plistlib.dumps(_with_ours(rule)))
        target = shlex.quote(str(INSTALLED))
        _as_administrator(
            f"mkdir -p {shlex.quote(str(PLUGINS))}\n"
            f"rm -rf {target}\n"
            f"/usr/bin/ditto {shlex.quote(str(bundle))} {target}\n"
            f"chown -R root:wheel {target}\n"
            f"chmod -R go-w {target}\n"
            f"/usr/bin/security authorizationdb write {RIGHT} < {shlex.quote(str(right_file))}\n"
            f"/usr/bin/security authorizationdb write {UNLOCK_RULE} < {shlex.quote(str(rule_file))}\n")
    if not installed():
        raise PluginError("the unlock plug-in did not install")


def uninstall() -> None:
    """Take our right out of the unlock rule and remove the plug-in; the password is asked as before."""
    if sys.platform != "darwin":
        return
    rule = _read_rule(UNLOCK_RULE)
    if rule is None and not INSTALLED.exists() and _read_rule(RIGHT) is None:
        return
    with tempfile.TemporaryDirectory(prefix="openprogram-unlock-rules-") as folder:
        steps = []
        if rule is not None and RIGHT in _rights(rule):
            rule_file = Path(folder) / "rule.plist"
            rule_file.write_bytes(plistlib.dumps(_without_ours(rule)))
            steps.append(f"/usr/bin/security authorizationdb write {UNLOCK_RULE} < {shlex.quote(str(rule_file))}")
        if _read_rule(RIGHT) is not None:
            steps.append(f"/usr/bin/security authorizationdb remove {RIGHT} || true")
        steps.append(f"rm -rf {shlex.quote(str(INSTALLED))}")
        _as_administrator("\n".join(steps) + "\n")


__all__ = ["BUNDLE", "INSTALLED", "PluginError", "build", "install", "installed", "runtime_is_signed", "shipped",
           "uninstall"]
