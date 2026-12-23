"""Do once per base what its libraries cost a process the first time, on this computer.

A base is a Python and the installed libraries. Two things about a new one
are slow once and would otherwise fall on the first Worker that runs from it,
in its own threads and holding the interpreter:

``bytecode``
    A product runtime ships Python source only (bytecode would enlarge every
    download, see ``scripts/release/build-product-runtime.ps1``) and always
    runs with ``-B``, so each start would compile the standard library,
    FastAPI, the MCP SDK and every provider SDK again. The files written are
    ordinary timestamp-checked ``.pyc`` in each ``__pycache__``: a source file
    that changes is compiled in memory as before, never run from a stale file.
``native``
    The operating system checks a native library the first time any process
    loads it. On a new base that is over ten seconds for the frameworks and
    SDKs a Worker loads, spent inside ``import``.

Both run in separate low-priority processes. A version's build does them
before the version is tried (``self_update/versions/build.py``), and a
development deploy before it switches (``self_update/control/dev_release.py``), so both change to
a base that is ready. The Worker does what is missing after its
first page has loaded: a first installation, whose base no build prepared. A
step that finished leaves a record in the library tree itself, so it goes
with the base; a file that cannot be compiled or written (a path too long on
Windows, a read-only install) is skipped. The version's own ``openprogram``
package is compiled when the version is built and its files are sealed.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

from openprogram.host._platform.process_ownership import low_priority_creation_flags, lower_priority

from .startup_log import worker_print

#: Long enough for a slow disk at low priority; a run cut short starts over
#: the next time and skips what it already wrote.
TIMEOUT_SECONDS = 900.0
#: Not compiled: the product package (sealed with its version), test suites
#: and the Python 2 fixtures some packages carry.
EXCLUDE = r"[\\/](site-packages[\\/]openprogram|tests?|lib2to3|idlelib|turtledemo)[\\/]"
BYTECODE, NATIVE = "bytecode", "native"


def library_root() -> Path | None:
    """The running interpreter's library tree, third-party packages included."""
    try:
        root = Path(sysconfig.get_path("stdlib")).resolve()
    except (TypeError, OSError):
        return None
    return root if root.is_dir() else None


def _installed_libraries(root: Path) -> str:
    """Digest of the installed distributions, the product's own left out.

    Every deployment installs ``openprogram`` anew, which changes the
    folder's own time although no library changed.
    """
    found: list[str] = []
    try:
        for entry in os.scandir(root / "site-packages"):
            if entry.name.endswith(".dist-info") and not entry.name.startswith("openprogram-"):
                found.append(f"{entry.name} {entry.stat().st_mtime_ns}")
    except OSError:
        return ""
    return hashlib.sha256("\n".join(sorted(found)).encode()).hexdigest()


def fingerprint(root: Path) -> dict[str, object]:
    """What a finished step was of: the tree, the Python, the libraries installed."""
    return {"root": str(root), "python": sys.version, "packages": _installed_libraries(root)}


def record_path(root: Path, step: str) -> Path:
    return root / "__pycache__" / f"openprogram-{step}.json"


def is_done(root: Path, step: str) -> bool:
    try:
        saved = json.loads(record_path(root, step).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return saved == fingerprint(root)


def needed(*, dont_write: bool | None = None) -> bool:
    """Only an installed runtime, which is started with ``-B``; a checkout writes bytecode as it goes."""
    return sys.dont_write_bytecode if dont_write is None else dont_write


def command(root: Path, step: str) -> list[str]:
    if step == BYTECODE:
        # No ``-B`` here: this process is the one that writes. One job, so it
        # takes a single core while the App is in use.
        return [sys.executable, "-I", "-m", "compileall", "-q", "-j", "1", "-x", EXCLUDE, str(root)]
    isolated = ["-I"] if sys.flags.isolated else []
    return [sys.executable, *isolated, "-B", "-m", "openprogram.interfaces.server.prewarm"]


def run_once(step: str, *, run=subprocess.Popen, dont_write: bool | None = None) -> str:
    """Do ``step`` for the running interpreter's base unless it was done; returns what happened."""
    if not needed(dont_write=dont_write):
        return "not_needed"
    root = library_root()
    if root is None:
        return "no_library"
    if is_done(root, step):
        return "done_before"
    if not os.access(root, os.W_OK):
        return "read_only"  # It could not be recorded, so every start would do it again.
    options: dict[str, object] = {
        "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        # Idle class: compiling, and the Defender scan of each file written,
        # give way to the window and to request threads on a cold start.
        options["creationflags"] = low_priority_creation_flags(idle=True)
    try:
        process = run(command(root, step), **options)
    except OSError:
        return "failed_to_start"
    lower_priority(process, 19)
    try:
        # compileall exits 1 when any file would not compile, and a library
        # may not load on this computer; both would go the same way again.
        process.wait(timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        return "timed_out"
    record = record_path(root, step)
    try:
        record.parent.mkdir(exist_ok=True)
        record.write_text(json.dumps(fingerprint(root)), encoding="utf-8")
    except OSError:
        return "unrecorded"
    return "done"


def carry_over(source: Path, target: Path) -> None:
    """Record in ``target``, a copy of the library tree ``source``, the steps done in ``source``."""
    for step in (BYTECODE, NATIVE):
        if is_done(source.resolve(), step):
            record_path(target.resolve(), step).write_text(json.dumps(fingerprint(target.resolve())), encoding="utf-8")


def run_reported(step: str) -> None:
    """The Worker's call: best effort, one log line when there was something to do."""
    began = time.monotonic()
    try:
        outcome = run_once(step)
    except Exception as exc:  # noqa: BLE001 - never a reason to disturb the Worker
        outcome = f"skipped ({type(exc).__name__}: {exc})"
    if outcome not in {"not_needed", "done_before"}:
        worker_print(f"library {step}: {outcome} in {time.monotonic() - began:.0f} s")


def main() -> int:
    """``python -m openprogram.operations.worker.library_readiness``: every step, for this Python's base."""
    for step in (BYTECODE, NATIVE):  # compiled first, the libraries load faster
        run_reported(step)
    return 0


if __name__ == "__main__":
    sys.exit(main())
