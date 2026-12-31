"""The macOS side of :mod:`.controller`: the update controller as a launchd job."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess


class LaunchError(RuntimeError):
    """The controller could not be submitted to launchd."""


def _launchctl(*args: str) -> tuple[int, str]:
    executable = Path("/bin/launchctl")
    if not executable.is_file() or executable.is_symlink():
        return 127, "launchctl not found"
    try:
        result = subprocess.run(
            [str(executable), *args],
            capture_output=True,
            text=True,
            timeout=15,
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(Path.home()),
            },
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    return result.returncode, (result.stdout + result.stderr).strip()


def submit_controller(label: str, argv: list[str], env: dict[str, str], log: Path) -> None:
    """Run the update controller under launchd, restarted on abnormal exit."""
    import plistlib

    definition = log.with_name("controller.plist")
    with open(definition, "wb") as stream:
        plistlib.dump({
            "Label": label, "ProgramArguments": argv, "EnvironmentVariables": env,
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
            "StandardOutPath": str(log), "StandardErrorPath": str(log),
        }, stream)
    domain = f"gui/{os.getuid()}"
    if _launchctl("print", f"{domain}/{label}")[0] == 0:
        rc, message = _launchctl("kickstart", f"{domain}/{label}")
    else:
        rc, message = _launchctl("bootstrap", domain, str(definition))
    if rc != 0:
        raise LaunchError(f"launchctl failed ({rc}): {message}")


def retire_controller(label: str) -> None:
    _launchctl("bootout", f"gui/{os.getuid()}/{label}")


__all__ = ["LaunchError", "retire_controller", "submit_controller"]
