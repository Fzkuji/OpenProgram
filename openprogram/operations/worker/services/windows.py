"""Windows Task Scheduler integration for the persistent worker.

The task is registered for the current user, runs with least privilege at
logon, starts immediately after installation, and retries after failures.
It opens no window (``openprogram/host/_platform/scheduled_task.py``).
No administrator account or password is required. The default profile keeps
the historical task name; a named profile gets a task of its own, and its
launcher sets the profile, because the task does not inherit the environment
of the shell that installed it.

Once the task is installed it owns the worker: start and restart rewrite the
launcher for the runtime that runs the command and start the task again, and
stop ends the task's instance as well as the worker, so the retry policy
does not bring back a worker the user stopped.
"""
from __future__ import annotations

import base64
import hashlib
import shutil
import subprocess
from pathlib import Path

from openprogram.host._platform.language import tr
from openprogram.host._platform.processes import console_text
from openprogram.host._platform.scheduled_task import CONSOLE_HOST, PRIORITY, batch_file, console_arguments
from openprogram.host.worker import paths as worker_paths

TASK_NAME = "OpenProgram Worker"
SCRIPT_NAME = "worker-service.cmd"
#: Starts after a failed run, a minute apart: by the launcher when the worker
#: ends with an error, by the task when the launcher itself was ended.
RETRIES = 3
#: What the update and the removal of the task exit with when no task is registered.
_NO_TASK = 3


def _task_name() -> str:
    """Task name for the active profile, as the launchd label and systemd unit are."""
    from openprogram.state.paths import get_active_profile

    profile = get_active_profile()
    if profile is None:
        return TASK_NAME
    digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:16]
    return f"{TASK_NAME} profile-{digest}"


def _script_path() -> Path:
    return worker_paths.state_dir() / SCRIPT_NAME


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _powershell(script: str) -> tuple[int, str]:
    executable = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if executable is None:
        return 127, tr("PowerShell not found", "没有找到 PowerShell")
    # Left to itself, PowerShell writes its progress and an error to stderr as
    # XML; a failure here answers with its message alone. Every script stops at
    # its first error, so one that reaches its end has succeeded; without the
    # last exit PowerShell ends with 1 after a lookup that found nothing.
    script = (
        "$ProgressPreference='SilentlyContinue';"
        f"try{{{script}}}catch{{[Console]::Error.WriteLine($_.Exception.Message);exit 1}};exit 0"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [
                executable,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            check=False,
            # Bytes, not text: PowerShell answers in the console's code page.
            capture_output=True,
            timeout=30,
            creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    output = console_text(result.stdout) + console_text(result.stderr)
    return result.returncode, output.strip()


# What the launcher sets before it starts the worker. Task Scheduler runs the
# task with the user's logon environment, not that of the shell that installed
# it, so without these a named profile's task would start the default
# profile's worker. PATH is left to the logon environment, which on Windows
# is the user's whole PATH. No secret belongs in this list.
_LAUNCHER_ENVIRONMENT = (
    "OPENPROGRAM_PROFILE",
    "OPENPROGRAM_STATE_DIR",
    "OPENPROGRAM_BIN_DIR",
    "OPENPROGRAM_WEB_PORT",
    "OPENPROGRAM_WORKDIR",
    "OPENPROGRAM_NO_WEB",
    "OPENPROGRAM_IMMUTABLE_RUNTIME",
    "PLAYWRIGHT_BROWSERS_PATH",
)


def _launcher_environment() -> dict[str, str]:
    """The installing command's values the worker needs at every logon."""
    from openprogram.operations.worker.services.systemd import _service_environment

    inherited = _service_environment()
    return {name: inherited[name] for name in _LAUNCHER_ENVIRONMENT if name in inherited}


def _build_script() -> str:
    from openprogram.operations.worker import lifecycle

    # cmd holds the log for as long as the worker runs, so the launcher moves
    # a large one away and not the worker (``lifecycle.rotate_worker_log``).
    return batch_file(
        lifecycle._detached_worker_command(), worker_paths.log_path(),
        environment=_launcher_environment(), directory=Path.home(), retries=RETRIES,
        log_limit_bytes=lifecycle.WORKER_LOG_LIMIT_BYTES, log_generations=lifecycle.WORKER_LOG_GENERATIONS,
    )


def _register_script(task_script: Path) -> str:
    """PowerShell that registers the task, or updates it, without starting it."""
    # The trigger names the user: a logon trigger for every user of the
    # computer is one only an administrator may register.
    return (
        "$ErrorActionPreference='Stop';"
        f"$action=New-ScheduledTaskAction -Execute {_ps_quote(CONSOLE_HOST)} "
        f"-Argument {_ps_quote(console_arguments(task_script))} "
        f"-WorkingDirectory {_ps_quote(str(Path.home()))};"
        "$trigger=New-ScheduledTaskTrigger -AtLogOn "
        "-User ([Security.Principal.WindowsIdentity]::GetCurrent().Name);"
        "$settings=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
        f"-DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount {RETRIES} "
        f"-RestartInterval (New-TimeSpan -Minutes 1) -Priority {PRIORITY} "
        "-ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew;"
        f"Register-ScheduledTask -TaskName {_ps_quote(_task_name())} -Action $action -Trigger $trigger "
        "-Settings $settings -Description 'OpenProgram persistent worker' "
        "-Force | Out-Null"
    )


def _update_script(task_script: Path) -> str:
    """:func:`_register_script` for an installed task.

    A refused update leaves the registered task, which runs the same launcher
    file. ``_NO_TASK`` is the exit code when there is none either.
    """
    return (
        f"try{{{_register_script(task_script)}}}catch{{"
        f"$task=Get-ScheduledTask -TaskName {_ps_quote(_task_name())} -ErrorAction SilentlyContinue;"
        f"if($null -eq $task){{[Console]::Error.WriteLine($_.Exception.Message);exit {_NO_TASK}}}}}"
    )


def _start_script() -> str:
    return f"$ErrorActionPreference='Stop';Start-ScheduledTask -TaskName {_ps_quote(_task_name())}"


def _remove_script() -> str:
    """PowerShell that removes the task; ``_NO_TASK`` is the exit code when there is none."""
    task = _ps_quote(_task_name())
    return (
        "$ErrorActionPreference='Stop';"
        f"$task=Get-ScheduledTask -TaskName {task} -ErrorAction SilentlyContinue;"
        f"if($null -eq $task){{exit {_NO_TASK}}};"
        f"Stop-ScheduledTask -TaskName {task} -ErrorAction SilentlyContinue;"
        f"Unregister-ScheduledTask -TaskName {task} -Confirm:$false"
    )


def _worker_exists() -> bool:
    """Whether a worker runs, or holds the lock and is still starting."""
    from openprogram.operations.worker.lifecycle import _starting_worker_pid, current_worker_pid

    return current_worker_pid() is not None or _starting_worker_pid() is not None


def _stop_owned_worker() -> int:
    """Stop the worker, then end the task instance that ran it.

    The worker is asked first so it shuts down in order and its launcher
    exits zero; ``Stop-ScheduledTask`` alone ends the whole instance at once.
    The instance is ended afterwards all the same: a worker that had to be
    killed leaves a failed run, and a failed run is retried. So is the
    launcher that retries it, which outlives the console host the task ends.
    """
    from openprogram.operations.worker.lifecycle import stop_worker

    if _worker_exists() and stop_worker(prefer_service=False) != 0:
        return 1
    if not _script_path().is_file():
        return 0
    task = _ps_quote(_task_name())
    rc, message = _powershell(
        "$ErrorActionPreference='Stop';"
        f"$task=Get-ScheduledTask -TaskName {task} -ErrorAction SilentlyContinue;"
        f"if($null -ne $task){{"
        f"Stop-ScheduledTask -TaskName {task} -ErrorAction SilentlyContinue;"
        f"$deadline=[DateTime]::UtcNow.AddSeconds(15);"
        f"while([DateTime]::UtcNow -lt $deadline){{"
        f"$cur=Get-ScheduledTask -TaskName {task} -ErrorAction SilentlyContinue;"
        f"if($null -eq $cur -or $cur.State -ne 'Running'){{break}};"
        f"Start-Sleep -Milliseconds 200}}"
        f"}};"
        f"$launcher={_ps_quote(str(_script_path()))};"
        "Get-CimInstance Win32_Process -Filter \"Name='cmd.exe'\" -ErrorAction SilentlyContinue|"
        "Where-Object{$_.CommandLine -and "
        "$_.CommandLine.IndexOf($launcher,[StringComparison]::OrdinalIgnoreCase) -ge 0}|"
        "ForEach-Object{Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue}"
    )
    if rc != 0:
        print(tr(f"Windows Task Scheduler stop failed (rc={rc}): {message}", f"Windows 任务计划程序停止任务失败（返回码 {rc}）：{message}"))
        return rc or 1
    return 0


def start_if_installed() -> int | None:
    """Start the task-owned worker, or return ``None`` when no task is installed.

    Reinstalling rewrites the launcher for the current runtime first, so a
    start after an upgrade, and the next logon, never run an old interpreter.
    ``None`` is also the answer when the task could not be started and no
    worker runs: the caller then starts the worker without the service.
    """
    if not _script_path().is_file():
        return None
    rc = _install()
    return rc if rc == 0 or _worker_exists() else None


def stop_if_installed() -> int | None:
    """Stop the task-owned worker and keep it stopped until the next start or logon."""
    if not _script_path().is_file():
        return None
    rc = _stop_owned_worker()
    if rc == 0:
        print(tr(f"openprogram worker stopped via Task Scheduler ({_task_name()}).", f"已通过任务计划程序停止 openprogram Worker（{_task_name()}）。"))
    return rc


def restart_if_installed() -> int | None:
    """Refresh and restart an installed task using the current runtime.

    Installing over a running task restarts it, so this is a start.
    """
    return start_if_installed()


def start_successor(_predecessor: int) -> int | None:
    """A task runs one instance, so an installed service restarts through Task Scheduler."""
    return 1 if _script_path().is_file() else None


def install() -> int:
    """Install the task and start the worker with it.

    A worker that ran before runs afterwards too: when the task does not
    start, it is started without the service.
    """
    from openprogram.operations.worker.lifecycle import spawn_detached

    was_running = _worker_exists()
    rc = _install()
    if rc != 0 and was_running and not _worker_exists():
        spawn_detached(prefer_service=False)
    return rc


def _install() -> int:
    """Register the task and hand the worker to it.

    A first registration runs before anything is touched, so a refusal
    leaves the running worker and the ordinary start as they were.
    """
    try:
        launcher = _build_script()
    except ValueError as exc:
        print(tr(f"Windows Task Scheduler install failed: {exc}", f"Windows 任务计划程序安装任务失败：{exc}"))
        return 1
    task_script = _script_path()
    installed = task_script.is_file()
    if not installed:
        rc, message = _powershell(_register_script(task_script))
        if rc != 0:
            print(tr(f"Windows Task Scheduler install failed (rc={rc}): {message}",
                     f"Windows 任务计划程序安装任务失败（返回码 {rc}）：{message}"))
            return rc or 1
    rc = _stop_owned_worker()
    if rc != 0:
        if not installed:
            _powershell(_remove_script())
        return rc

    task_script.write_text(launcher, encoding="utf-8", newline="")
    from openprogram.host._platform.filesystem import restrict_to_user

    restrict_to_user(task_script)
    script = _start_script()
    if installed:
        script = f"{_update_script(task_script)};{script}"
    rc, message = _powershell(script)
    if rc == _NO_TASK:
        task_script.unlink(missing_ok=True)
        print(tr(f"Windows Task Scheduler has no task {_task_name()} and refuses to register one: {message}",
                 f"Windows 任务计划程序中没有任务 {_task_name()}，并且拒绝注册它：{message}"))
        print(tr("The worker no longer starts at login.", "Worker 不再在登录时启动。"))
        return rc
    # The call may run out of time after it started the task.
    if rc != 0 and not _worker_exists():
        print(tr(f"Windows Task Scheduler start failed (rc={rc}): {message}", f"Windows 任务计划程序启动任务失败（返回码 {rc}）：{message}"))
        return rc
    print(tr(f"openprogram worker installed as a per-user scheduled task ({_task_name()}).",
             f"openprogram Worker 已安装为当前用户的计划任务（{_task_name()}）。"))
    print(tr(f"  launcher: {task_script}", f"  启动脚本：{task_script}"))
    print(tr(f"  logs:     {worker_paths.log_path()}", f"  日志：{worker_paths.log_path()}"))
    print()
    print(tr("It is now running and will start automatically at login.", "它正在运行，并会在登录时自动启动。"))
    print(tr("Check status:  openprogram worker status", "查看状态：  openprogram worker status"))
    return 0


def uninstall() -> int:
    from openprogram.operations.worker.lifecycle import current_worker_pid, stop_worker

    if (_script_path().is_file() and current_worker_pid() is not None
            and stop_worker(prefer_service=False) != 0):
        return 1
    rc, message = _powershell(_remove_script())
    if rc not in (0, _NO_TASK):
        print(tr(f"Windows Task Scheduler uninstall failed (rc={rc}): {message}", f"Windows 任务计划程序卸载任务失败（返回码 {rc}）：{message}"))
        return rc or 1
    _script_path().unlink(missing_ok=True)
    if rc == _NO_TASK:
        print(tr(f"openprogram worker is not installed: there is no scheduled task {_task_name()}.",
                 f"没有安装 openprogram Worker 服务：不存在计划任务 {_task_name()}。"))
        return 0
    print(tr(f"openprogram worker uninstalled (removed scheduled task {_task_name()}).",
             f"openprogram Worker 服务已卸载（已删除计划任务 {_task_name()}）。"))
    return 0


def is_installed() -> bool:
    return _script_path().is_file()


def status() -> int:
    # Our installer writes the launcher before registering the task and removes
    # it only after unregistering succeeds. Most Desktop users never install
    # this optional task, so skip a several-second PowerShell cold start for
    # the overwhelmingly common negative case.
    if not _script_path().is_file():
        print(tr(f"Windows scheduled task: {_task_name()}", f"Windows 计划任务：{_task_name()}"))
        print(tr("  installed: no", "  已安装：否"))
        return 0

    task = _ps_quote(_task_name())
    script = (
        "$ErrorActionPreference='Stop';"
        f"$task=Get-ScheduledTask -TaskName {task} -ErrorAction SilentlyContinue;"
        "if($null -eq $task){exit 3};"
        f"$info=Get-ScheduledTaskInfo -TaskName {task};"
        "[Console]::Out.WriteLine('state=' + $task.State);"
        "[Console]::Out.WriteLine('last_run=' + $info.LastRunTime.ToString('o'));"
        "[Console]::Out.WriteLine('last_result=' + $info.LastTaskResult)"
    )
    rc, message = _powershell(script)
    print(tr(f"Windows scheduled task: {_task_name()}", f"Windows 计划任务：{_task_name()}"))
    if rc == 3:
        print(tr("  installed: no", "  已安装：否"))
        return 0
    if rc != 0:
        print(tr(f"  status query failed (rc={rc}): {message}", f"  查询状态失败（返回码 {rc}）：{message}"))
        return rc or 1
    print(tr("  installed: yes", "  已安装：是"))
    for line in message.splitlines():
        print(f"  {line}")
    print(tr(f"  launcher:  {_script_path()}", f"  启动脚本：{_script_path()}"))
    return 0


__all__ = [
    "TASK_NAME",
    "install",
    "restart_if_installed",
    "start_successor",
    "start_if_installed",
    "status",
    "stop_if_installed",
    "uninstall",
]
