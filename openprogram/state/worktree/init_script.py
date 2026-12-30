"""``.worktreeinit`` — trusted setup script executed inside a newly created worktree.

If ``source_repo/.worktreeinit`` exists, :func:`run_init_script` verifies strict
symlink containment and ``folder_trust`` gating before running it inside the
new worktree directory with bounded timeout, ``stdin=subprocess.DEVNULL``, and
worktree lifecycle environment variables:

* ``OPENPROGRAM_WORKTREE_PATH`` — absolute path of the new worktree
* ``OPENPROGRAM_MAIN_CHECKOUT`` — absolute path of the main git checkout
* ``OPENPROGRAM_BRANCH`` — branch name checked out in the new worktree

Security invariants (matching ``.openprogram/hooks.json``):

* Symlinks escaping ``source_repo`` (or non-regular files) are ALWAYS refused,
  even when ``OPENPROGRAM_TRUST_FOLDERS=1`` is set.
* An untrusted repository NEVER executes ``.worktreeinit``; execution requires
  explicit ``folder_trust.agreed_to(init_path)`` or ``OPENPROGRAM_TRUST_FOLDERS=1``.
* When ``folder_trust.asks()`` is active and the script is not yet agreed to,
  the file is noted via ``folder_trust.allows(init_path, note=True)`` so it
  surfaces in ``folder_trust.review()`` without running.
"""
from __future__ import annotations

import errno
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from openprogram.host._platform.process_ownership import run_with_deadline

_log = logging.getLogger(__name__)

INIT_SCRIPT_NAME = ".worktreeinit"
DEFAULT_INIT_TIMEOUT_S = 60.0
MAX_INIT_TIMEOUT_S = 300.0
INIT_TIMEOUT_ENV = "OPENPROGRAM_WORKTREE_INIT_TIMEOUT"
_MAX_OUTPUT_CHARS = 8_000


@dataclass(frozen=True)
class InitScriptResult:
    """Outcome of running (or skipping) ``.worktreeinit`` for a new worktree."""

    found: bool = False
    trusted: bool = False
    ran: bool = False
    succeeded: bool = False
    timed_out: bool = False
    returncode: int | None = None
    skipped_reason: str | None = None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    duration_s: float = 0.0

    @property
    def status(self) -> str | None:
        if not self.found:
            return None
        if not self.ran:
            return "skipped"
        if self.succeeded:
            return "ok"
        if self.timed_out:
            return "timed_out"
        return "failed"


def _resolve_timeout(timeout_s: float | None) -> float:
    if timeout_s is not None:
        return max(0.05, min(float(timeout_s), MAX_INIT_TIMEOUT_S))
    raw = os.environ.get(INIT_TIMEOUT_ENV, "").strip()
    if raw:
        try:
            parsed = float(raw)
            if parsed > 0:
                return max(0.05, min(parsed, MAX_INIT_TIMEOUT_S))
        except ValueError:
            pass
    return DEFAULT_INIT_TIMEOUT_S


def _check_containment(init_path: Path, resolved_root: Path) -> tuple[Path | None, str | None]:
    """Ensure ``init_path`` resolves to a regular file contained within ``resolved_root``."""
    try:
        resolved_file = init_path.resolve(strict=True)
    except OSError:
        return None, "broken_symlink" if init_path.is_symlink() else "not_found"
    if not resolved_file.is_relative_to(resolved_root):
        return None, "symlink_escape"
    if not resolved_file.is_file():
        return None, "not_regular_file"
    return resolved_file, None


def is_init_script_trusted(
    init_path: str | os.PathLike,
    repo_root: str | os.PathLike,
) -> tuple[bool, str | None]:
    """Return ``(True, None)`` iff ``init_path`` is contained in ``repo_root`` and trusted.

    Matches the ``folder_trust`` security invariants enforced for
    ``.openprogram/hooks.json``.
    """
    try:
        resolved_root = Path(repo_root).expanduser().resolve()
    except OSError:
        return False, "invalid_repo_root"
    candidate = Path(init_path)
    resolved_file, containment_err = _check_containment(candidate, resolved_root)
    if containment_err is not None or resolved_file is None:
        return False, containment_err or "not_found"

    from openprogram.state.store.project import folder_trust

    if folder_trust._all_are_the_owners():
        return True, None
    if folder_trust.agreed_to(candidate):
        return True, None
    if folder_trust.asks():
        # Surface the untrusted script in folder_trust.review() without trusting it.
        folder_trust.allows(candidate, note=True)
    return False, "untrusted"


def _posix_shell() -> str:
    return shutil.which("sh") or "/bin/sh"


def _build_command(script_path: Path) -> tuple[list[str], bool]:
    """Return ``(argv, direct_exec)`` for running ``script_path`` without ``shell=True``."""
    if os.name == "nt":
        shell = shutil.which("bash") or shutil.which("sh")
        if shell:
            return [shell, str(script_path)], False
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", str(script_path)], False
    if os.access(script_path, os.X_OK):
        return [str(script_path)], True
    return [_posix_shell(), str(script_path)], False


def _tail(text: str, limit: int = _MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[-limit:]


def run_init_script(
    source_repo: str | os.PathLike,
    worktree_path: str | os.PathLike,
    *,
    branch_name: str,
    timeout_s: float | None = None,
) -> InitScriptResult:
    """Execute ``source_repo/.worktreeinit`` inside ``worktree_path`` if present and trusted.

    Returns immediately with ``found=False`` (and zero subprocess/trust work) when
    no ``.worktreeinit`` entry exists in ``source_repo``.
    """
    try:
        resolved_root = Path(source_repo).expanduser().resolve()
    except OSError as exc:
        return InitScriptResult(found=False, error=f"invalid source_repo: {exc}")

    init_path = resolved_root / INIT_SCRIPT_NAME
    if not init_path.is_symlink() and not init_path.exists():
        return InitScriptResult(found=False)

    resolved_file, containment_err = _check_containment(init_path, resolved_root)
    if containment_err is not None or resolved_file is None:
        reason = containment_err or "invalid_init_script"
        _log.warning("refusing .worktreeinit at %s (%s)", init_path, reason)
        return InitScriptResult(
            found=True,
            trusted=False,
            ran=False,
            skipped_reason=reason,
            error=f".worktreeinit refused: {reason}",
        )

    trusted, trust_reason = is_init_script_trusted(init_path, resolved_root)
    if not trusted:
        reason = trust_reason or "untrusted"
        _log.info("skipping untrusted .worktreeinit at %s (%s)", init_path, reason)
        return InitScriptResult(
            found=True,
            trusted=False,
            ran=False,
            skipped_reason=reason,
            error=f".worktreeinit skipped: {reason}",
        )

    resolved_worktree = str(Path(worktree_path).expanduser().resolve())
    effective_timeout = _resolve_timeout(timeout_s)
    env = {
        **os.environ,
        "OPENPROGRAM_WORKTREE_PATH": resolved_worktree,
        "OPENPROGRAM_MAIN_CHECKOUT": str(resolved_root),
        "OPENPROGRAM_BRANCH": str(branch_name),
    }

    argv, direct_exec = _build_command(resolved_file)
    started = time.monotonic()
    try:
        try:
            proc = run_with_deadline(
                argv,
                cwd=resolved_worktree,
                env=env,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=effective_timeout,
            )
        except OSError as exc:
            if direct_exec and exc.errno == errno.ENOEXEC:
                proc = run_with_deadline(
                    [_posix_shell(), str(resolved_file)],
                    cwd=resolved_worktree,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=effective_timeout,
                )
            else:
                raise
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - started
        stdout = _tail(exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
        stderr = _tail(exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
        msg = f".worktreeinit timed out after {effective_timeout:g}s"
        _log.warning("%s in %s", msg, resolved_worktree)
        return InitScriptResult(
            found=True,
            trusted=True,
            ran=True,
            succeeded=False,
            timed_out=True,
            returncode=None,
            stdout=stdout,
            stderr=stderr,
            error=msg,
            duration_s=elapsed,
        )
    except OSError as exc:
        elapsed = time.monotonic() - started
        msg = f".worktreeinit failed to start: {type(exc).__name__}: {exc}"
        _log.warning("%s in %s", msg, resolved_worktree)
        return InitScriptResult(
            found=True,
            trusted=True,
            ran=True,
            succeeded=False,
            error=msg,
            duration_s=elapsed,
        )

    elapsed = time.monotonic() - started
    stdout = _tail(proc.stdout or "")
    stderr = _tail(proc.stderr or "")
    if proc.returncode != 0:
        detail = (stderr.strip() or stdout.strip() or f"exit code {proc.returncode}")[:400]
        msg = f".worktreeinit exited with code {proc.returncode}: {detail}"
        _log.warning("%s in %s", msg, resolved_worktree)
        return InitScriptResult(
            found=True,
            trusted=True,
            ran=True,
            succeeded=False,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            error=msg,
            duration_s=elapsed,
        )

    return InitScriptResult(
        found=True,
        trusted=True,
        ran=True,
        succeeded=True,
        returncode=0,
        stdout=stdout,
        stderr=stderr,
        duration_s=elapsed,
    )


__all__ = [
    "DEFAULT_INIT_TIMEOUT_S",
    "INIT_SCRIPT_NAME",
    "INIT_TIMEOUT_ENV",
    "InitScriptResult",
    "MAX_INIT_TIMEOUT_S",
    "is_init_script_trusted",
    "run_init_script",
]
