"""Resolve and wrap the single macOS desktop App identity for TCC attribution.

macOS attributes TCC privacy checks (Screen Recording, Accessibility,
Microphone, Camera, Calendars, Reminders, Apple Events) to the responsible
application bundle. Running the worker as a bare runtime helper inside
``~/.openprogram/runtime/identity/OpenProgram.app`` while the visible Electron
App is ``/Applications/OpenProgram.app`` splits permissions across two
identically named "OpenProgram" entries.

Wrapping the worker launch through the desktop App executable with
``ELECTRON_RUN_AS_NODE=1`` keeps the worker in its own background process tree
(never registering an extra Dock/NSRunningApplication instance) while macOS
``tccd`` attributes every check and prompt to the single desktop App bundle.
"""
from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
import plistlib
import sys
from typing import Mapping, Sequence

_log = logging.getLogger(__name__)

RESPONSIBLE_APP_ENV = "OPENPROGRAM_RESPONSIBLE_APP"
_APP_PATH_ENV = "OPENPROGRAM_APP_PATH"
_BUNDLE_PREFIX = "ai.openprogram."

WORKER_HOST_JS = (
    'const { spawn } = require("node:child_process");'
    'const env = { ...process.env };'
    'delete env.ELECTRON_RUN_AS_NODE;'
    'const child = spawn(process.argv[1], process.argv.slice(2), { stdio: "inherit", env });'
    'for (const sig of ["SIGTERM", "SIGINT", "SIGHUP"]) {'
    '  process.on(sig, () => { try { child.kill(sig); } catch {} });'
    '}'
    'child.on("error", (err) => { console.error(err && err.message ? err.message : String(err)); process.exit(127); });'
    'child.on("exit", (code, signal) => {'
    '  if (signal) { try { process.kill(process.pid, signal); } catch {} process.exit(128); }'
    '  process.exit(code ?? 1);'
    '});'
)


def _enclosing_app_bundle(candidate: str | Path | None) -> Path | None:
    if not candidate:
        return None
    try:
        path = Path(candidate).expanduser()
    except (OSError, TypeError, ValueError):
        return None
    for current in (path, *path.parents):
        if current.suffix == ".app" and (current / "Contents" / "Info.plist").is_file():
            return current
    return None


def bundle_info(bundle: Path) -> dict[str, str]:
    """Read application name, bundle id, bundle path, and main executable from a .app."""
    plist_path = bundle / "Contents" / "Info.plist"
    try:
        with plist_path.open("rb") as stream:
            data = plistlib.load(stream)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    bundle_id = str(data.get("CFBundleIdentifier") or "").strip()
    name = str(
        data.get("CFBundleDisplayName")
        or data.get("CFBundleName")
        or bundle.stem
    ).strip()
    exe_name = str(data.get("CFBundleExecutable") or "OpenProgram").strip()
    executable = bundle / "Contents" / "MacOS" / exe_name
    if not bundle_id or not executable.is_file():
        return {}
    return {
        "application": name or "OpenProgram",
        "bundle_id": bundle_id,
        "bundle_path": str(bundle),
        "executable": str(executable),
    }


def _active_profile_name(environ: Mapping[str, str] | None = None) -> str | None:
    if environ is not None:
        raw = str(environ.get("OPENPROGRAM_PROFILE") or "").strip()
        return raw or None
    try:
        from openprogram.state.paths import get_active_profile
        return get_active_profile()
    except Exception:
        raw = str(os.environ.get("OPENPROGRAM_PROFILE") or "").strip()
        return raw or None


def desktop_app_bundle(
    profile: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """Locate the desktop App bundle that owns TCC permissions for this profile."""
    if sys.platform != "darwin":
        return None
    env = os.environ if environ is None else environ
    for key in (RESPONSIBLE_APP_ENV, _APP_PATH_ENV):
        bundle = _enclosing_app_bundle(env.get(key))
        if bundle is not None:
            info = bundle_info(bundle)
            if info.get("bundle_id", "").startswith(_BUNDLE_PREFIX):
                return bundle
    active = profile if profile is not None else _active_profile_name(environ)
    if active == "dev":
        names = ("OpenProgram Dev.app",)
    elif active is None:
        names = ("OpenProgram.app",)
    else:
        return None
    for directory in (Path("/Applications"), Path.home() / "Applications"):
        for app_name in names:
            candidate = directory / app_name
            if candidate.is_dir():
                info = bundle_info(candidate)
                if info.get("bundle_id", "").startswith(_BUNDLE_PREFIX):
                    return candidate
    return None


def responsible_app_bundle(pid: int | None = None) -> Path | None:
    """Return the enclosing OpenProgram .app bundle of macOS's responsible process."""
    if sys.platform != "darwin":
        return None
    target_pid = os.getpid() if pid is None else int(pid)
    try:
        libq = ctypes.CDLL("/usr/lib/system/libquarantine.dylib")
        libq.responsibility_get_pid_responsible_for_pid.argtypes = [ctypes.c_int]
        libq.responsibility_get_pid_responsible_for_pid.restype = ctypes.c_int
        responsible_pid = int(libq.responsibility_get_pid_responsible_for_pid(target_pid))
        if responsible_pid <= 0:
            return None
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        libproc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libproc.proc_pidpath.restype = ctypes.c_int
        buf = ctypes.create_string_buffer(4096)
        length = int(libproc.proc_pidpath(responsible_pid, buf, len(buf)))
        if length <= 0:
            return None
        exe_path = os.fsdecode(buf.value)
    except Exception:
        _log.debug("responsible_app_bundle lookup failed", exc_info=True)
        return None
    bundle = _enclosing_app_bundle(exe_path)
    if bundle is None:
        return None
    info = bundle_info(bundle)
    if not info.get("bundle_id", "").startswith(_BUNDLE_PREFIX):
        return None
    return bundle


def effective_macos_identity() -> dict[str, str]:
    """Return the macOS application identity TCC attributes to this process.

    Order:
    1. Live macOS responsible process bundle (if ``ai.openprogram.*``).
    2. ``OPENPROGRAM_RESPONSIBLE_APP`` environment variable.
    3. ``OPENPROGRAM_APP_PATH`` environment variable (when inside a ``.app``).
    4. ``NSBundle.mainBundle()`` (runtime helper bundle or direct .app run).
    """
    if sys.platform != "darwin":
        return {}
    bundle = responsible_app_bundle()
    if bundle is not None:
        info = bundle_info(bundle)
        if info:
            return info
    for key in (RESPONSIBLE_APP_ENV, _APP_PATH_ENV):
        env_bundle = _enclosing_app_bundle(os.environ.get(key))
        if env_bundle is not None:
            info = bundle_info(env_bundle)
            if info.get("bundle_id", "").startswith(_BUNDLE_PREFIX):
                return info
    try:
        import Foundation
        main = Foundation.NSBundle.mainBundle()
        bundle_path = str(main.bundlePath() or "")
        if bundle_path.endswith(".app"):
            info = bundle_info(Path(bundle_path))
            if info:
                return info
            return {
                "application": str(
                    main.objectForInfoDictionaryKey_("CFBundleDisplayName")
                    or main.objectForInfoDictionaryKey_("CFBundleName")
                    or Path(bundle_path).stem
                ),
                "bundle_id": str(main.bundleIdentifier() or ""),
                "bundle_path": bundle_path,
                "executable": str(Path(sys.executable).resolve()),
            }
    except Exception:
        _log.debug("NSBundle.mainBundle identity unavailable", exc_info=True)
    return {}


def wrap_with_desktop_app_host(
    command: Sequence[str],
    *,
    profile: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Wrap a worker command in the desktop App executable (``ELECTRON_RUN_AS_NODE=1``).

    Returns ``(wrapped_command, extra_env)``. Off macOS or when no desktop App
    bundle is found, returns ``(list(command), {})``.
    """
    cmd = [str(item) for item in command]
    if sys.platform != "darwin" or not cmd:
        return cmd, {}
    bundle = desktop_app_bundle(profile, environ=environ)
    if bundle is None:
        return cmd, {}
    info = bundle_info(bundle)
    exe = info.get("executable")
    if not exe:
        return cmd, {}
    return (
        [exe, "-e", WORKER_HOST_JS, "--", *cmd],
        {
            "ELECTRON_RUN_AS_NODE": "1",
            RESPONSIBLE_APP_ENV: str(bundle),
        },
    )
