"""Run the self-update controller as a Scheduled Task on Windows.

Unverified until a Windows machine or VM runs it.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
from xml.sax.saxutils import escape

from openprogram.host._platform.process_ownership import no_window_creation_flags
from openprogram.host._platform.processes import console_text


def _task(label: str) -> str:
    return "OpenProgram\\" + label


def _escape_batch_value(value: str) -> str:
    return value.replace("%", "%%")


def _write_env_script(env: dict[str, str], target: Path) -> None:
    lines = ["@echo off"]
    lines.extend(f'set "{name}={_escape_batch_value(value)}"' for name, value in env.items())
    target.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8", newline="")


def _definition(argv: list[str], env: dict[str, str], log: Path, *, env_script: Path | None = None) -> str:
    quoted = " ".join(f'"{part}"' for part in argv)
    if env_script is not None:
        body = f'call "{env_script}" && {quoted} >> "{log}" 2>&1'
    elif env:
        assignments = [f'set "{name}={_escape_batch_value(value)}"' for name, value in env.items()]
        body = " & ".join([*assignments, f'{quoted} >> "{log}" 2>&1'])
    else:
        body = f'{quoted} >> "{log}" 2>&1'
    # Outer quotes prevent cmd.exe /c from stripping inner quotes around spaced paths.
    script = f'/c "{body}"'
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>10</Count></RestartOnFailure>
  </Settings>
  <Actions><Exec><Command>cmd.exe</Command><Arguments>{escape(script)}</Arguments></Exec></Actions>
</Task>
"""


def submit_controller(label: str, argv: list[str], env: dict[str, str], log: Path) -> None:
    from .controller import ControllerLaunchError

    definition = log.with_name("controller-task.xml")
    env_script: Path | None = None
    if env:
        env_script = log.with_name("controller-env.cmd")
        _write_env_script(env, env_script)
    definition.write_text(_definition(argv, env, log, env_script=env_script), encoding="utf-16")
    for arguments in (["/Create", "/TN", _task(label), "/XML", str(definition), "/F"], ["/Run", "/TN", _task(label)]):
        # Bytes, not text: schtasks answers in the code page of its own console.
        result = subprocess.run(["schtasks", *arguments], capture_output=True, timeout=30,
                                creationflags=no_window_creation_flags())
        if result.returncode != 0:
            message = console_text(result.stderr).strip() or console_text(result.stdout).strip()
            raise ControllerLaunchError(f"schtasks failed: {message[:500]}")


def retire_controller(label: str) -> None:
    subprocess.run(["schtasks", "/Delete", "/TN", _task(label), "/F"], capture_output=True, timeout=30,
                   creationflags=no_window_creation_flags())


__all__ = ["retire_controller", "submit_controller"]
