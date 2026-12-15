"""Compile the installed Python libraries once, on this computer.

A product runtime ships Python source only (bytecode would enlarge every
download, see ``scripts/release/build-product-runtime.ps1``) and always runs
with ``-B``, so nothing ever wrote it either: each start compiled the
standard library, FastAPI, the MCP SDK and every provider SDK again, about a
second before the port was bound and more in the warm-up thread, holding the
interpreter while it did. The Worker now compiles the base's libraries once
per base, after the first page has loaded, in a separate low-priority
process. Later starts, and every CLI command, load the result.

The files are ordinary timestamp-checked ``.pyc`` in each ``__pycache__``,
so a source file that changes is compiled in memory again as before, never
run from a stale file. Only the base interpreter's library tree is compiled:
the version's own ``openprogram`` package is compiled when the version is
built and its files are sealed (``self_update/versions/build.py``). A file
that cannot be compiled or written (a path too long on Windows, a read-only
install) is skipped. Works the same on macOS, Windows and Linux.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path

from .startup_log import worker_print

MARKER_NAME = "runtime-bytecode.json"
#: Long enough for a slow disk at low priority; a run cut short starts over
#: at the next start and skips what it already wrote.
TIMEOUT_SECONDS = 900.0
#: Not compiled: the product package (sealed with its version), test suites
#: and the Python 2 fixtures some packages carry.
EXCLUDE = r"[\\/](site-packages[\\/]openprogram|tests?|lib2to3|idlelib|turtledemo)[\\/]"


def library_root() -> Path | None:
    """The running interpreter's library tree, third-party packages included."""
    try:
        root = Path(sysconfig.get_path("stdlib")).resolve()
    except (TypeError, OSError):
        return None
    return root if root.is_dir() else None


def _site_packages(root: Path) -> Path:
    return root / "site-packages"


def fingerprint(root: Path) -> dict[str, object]:
    """What a finished compile was of: the tree, the Python, the packages installed."""
    try:
        packages = _site_packages(root).stat().st_mtime_ns
    except OSError:
        packages = 0
    return {"root": str(root), "python": sys.version, "packages": packages}


def _marker(state_dir: Path) -> Path:
    return state_dir / MARKER_NAME


def is_done(state_dir: Path, root: Path) -> bool:
    try:
        saved = json.loads(_marker(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return saved == fingerprint(root)


def needed(*, dont_write: bool | None = None) -> bool:
    """Only where nothing else writes bytecode: a runtime started with ``-B``."""
    return sys.dont_write_bytecode if dont_write is None else dont_write


def command(root: Path, executable: str | None = None) -> list[str]:
    # No ``-B`` here: this process is the one that writes. One job, so it
    # takes a single core while the App is in use.
    return [executable or sys.executable, "-I", "-m", "compileall", "-q", "-j", "1",
            "-x", EXCLUDE, str(root)]


def _windows_creationflags() -> int:
    # Yield background bytecode compilation and its Defender writes so cold
    # Windows startup stays responsive for UI and worker request threads.
    return (
        getattr(subprocess, "IDLE_PRIORITY_CLASS", 0x00000040)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )


def _lower_priority(process: subprocess.Popen) -> None:
    if os.name == "nt":
        return  # set at creation
    try:
        os.setpriority(os.PRIO_PROCESS, process.pid, 19)
    except (OSError, AttributeError):
        pass


def compile_once(state_dir: Path, *, run=subprocess.Popen, dont_write: bool | None = None) -> str:
    """Compile the library tree unless it was already; returns what happened."""
    if not needed(dont_write=dont_write):
        return "not_needed"
    root = library_root()
    if root is None:
        return "no_library"
    if is_done(state_dir, root):
        return "done_before"
    options: dict[str, object] = {
        "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        options["creationflags"] = _windows_creationflags()
    try:
        process = run(command(root), **options)
    except OSError:
        return "failed_to_start"
    _lower_priority(process)
    try:
        # compileall exits 1 when any file would not compile; the rest is
        # written, and the same files would fail again, so that is finished.
        process.wait(timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        return "timed_out"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        _marker(state_dir).write_text(json.dumps(fingerprint(root)), encoding="utf-8")
    except OSError:
        return "compiled_unrecorded"
    return "compiled"


def run_in_background() -> None:
    """The Worker's call: best effort, one log line when it compiled."""
    import time

    try:
        from openprogram.state.paths import get_state_dir

        began = time.monotonic()
        outcome = compile_once(get_state_dir())
        if outcome in {"compiled", "compiled_unrecorded", "timed_out", "failed_to_start"}:
            worker_print(f"library bytecode: {outcome} in {time.monotonic() - began:.0f} s")
    except Exception as exc:  # noqa: BLE001 - never a reason to disturb the Worker
        worker_print(f"library bytecode: skipped ({type(exc).__name__}: {exc})")
