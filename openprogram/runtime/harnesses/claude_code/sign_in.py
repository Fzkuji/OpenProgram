"""Start the installed Claude Code's own browser sign-in."""
from __future__ import annotations

import contextlib
import subprocess
import threading

from openprogram.host._platform.process_ownership import ProcessTreeOwner
from openprogram.runtime.harnesses.claude_code import client

SIGN_IN_TIMEOUT_SECONDS = 180
_sign_in_lock = threading.Lock()


def sign_in() -> str | None:
    """Return a UI error code, or None after Claude Code completes sign-in."""
    if not _sign_in_lock.acquire(blocking=False):
        return "sign_in_in_progress"
    owner = ProcessTreeOwner()
    try:
        binary = client.binary_path()
        if binary is None:
            return "not_installed"
        # The CLI owns the browser callback and credential store. Its output
        # can contain authorization URLs, so keep it out of logs and replies.
        process = owner.popen(
            [*client.command(binary), "auth", "login", "--claudeai"],
            env=client.child_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            if process.wait(timeout=SIGN_IN_TIMEOUT_SECONDS):
                return "sign_in_failed"
        except subprocess.TimeoutExpired:
            owner.terminate()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=2)
            return "sign_in_timeout"
        owner.release()
        return None
    except OSError:
        return "sign_in_failed"
    finally:
        owner.terminate()
        _sign_in_lock.release()
