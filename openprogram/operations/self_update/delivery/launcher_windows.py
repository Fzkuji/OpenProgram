"""Run the self-update controller as a Scheduled Task on Windows.

The task opens no window and restarts a controller that ended with an error
(``openprogram/host/_platform/scheduled_task.py``). A submission while the
task waits to do that ends the wait: ``/Run`` alone is ignored as long as an
instance of the task exists. No test registers it: its
definition and its batch file are checked without Task Scheduler.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
from xml.sax.saxutils import escape

from openprogram.host._platform.process_ownership import no_window_creation_flags
from openprogram.host._platform.processes import console_text
from openprogram.host._platform.scheduled_task import CONSOLE_HOST, PRIORITY, batch_file, console_arguments

RETRIES = 10


def _task(label: str) -> str:
    return "OpenProgram\\" + label


def _definition(script: Path) -> str:
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>{PRIORITY}</Priority>
    <RestartOnFailure><Interval>PT1M</Interval><Count>{RETRIES}</Count></RestartOnFailure>
  </Settings>
  <Actions><Exec><Command>{CONSOLE_HOST}</Command><Arguments>{escape(console_arguments(script))}</Arguments></Exec></Actions>
</Task>
"""


def submit_controller(label: str, argv: list[str], env: dict[str, str], log: Path) -> None:
    from .controller import ControllerLaunchError

    definition = log.with_name("controller-task.xml")
    script = log.with_name("controller-task.cmd")
    retry_now = log.with_name("controller-task.retry")
    # A batch file cannot hold the quotes some PATH entries have; no lookup needs them.
    env = {name: value.replace('"', "") if name == "PATH" else value for name, value in env.items()}
    try:
        script.write_text(batch_file(argv, log, environment=env, retries=RETRIES, retry_now=retry_now),
                          encoding="utf-8", newline="")
    except ValueError as exc:
        raise ControllerLaunchError(str(exc)) from exc
    definition.write_text(_definition(script), encoding="utf-16")
    # A new instance removes the file before it starts the controller.
    retry_now.touch()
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
