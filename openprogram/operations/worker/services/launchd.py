"""macOS launchd integration for the persistent worker.

Writes ``~/Library/LaunchAgents/ai.openprogram.worker.plist`` (or a
profile-specific job for a named profile) and loads it with ``launchctl``. The plist runs ``<python> -m openprogram
worker run`` under the current user's session, KeepAlive=true so it
restarts if it crashes, RunAtLoad=true so it starts at login.

Logs land in ``<state-dir>/worker.log`` (same file as the detached
``worker start`` flow) so users see one history regardless of how the
worker was launched.

A worker that replaces a running one starts while that one still serves
(``operations/worker/handover.py``), and a launchd job has one process. So
there is a second job, ``<label>.successor``, defined in the state directory
instead of ``LaunchAgents``: launchd never loads it at login. Each replacement
runs the worker under whichever of the two is free and unloads the other, so
exactly one is loaded outside a replacement, and a login always starts the
first.
"""
from __future__ import annotations

import hashlib
import os
import plistlib
import shutil
import subprocess
from pathlib import Path
from typing import Any

from openprogram.state.paths import get_active_profile
from openprogram.host._platform.language import tr
from openprogram.host.worker import paths as worker_paths

LABEL = "ai.openprogram.worker"


def _label() -> str:
    """Return the launchd label for the active profile.

    The default profile keeps the historical label. A named profile gets its
    own job, so installing or restarting it never rewrites or restarts the
    default profile's worker.
    """

    profile = get_active_profile()
    if profile is None:
        return LABEL
    digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:16]
    return f"{LABEL}.profile-{digest}"


def _successor_label() -> str:
    return f"{_label()}.successor"


def _plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{_label()}.plist"


def _jobs() -> dict[str, Path]:
    """The two jobs a worker can run as, by label, with the file that defines each."""
    return {_label(): _plist_path(), _successor_label(): worker_paths.state_dir() / "worker.successor.plist"}


def _without_version_paths(environment: dict[str, str]) -> dict[str, str]:
    """Drop what names one sealed version's base from a managed runtime's job.

    The job outlives every update: its launcher picks the current version
    and the CLI points the process at that version's base on each start
    (``apply_base_environment``), so a base named here would only go stale.
    """
    from openprogram.host._platform.runtime_layout import current_runtime

    runtime = current_runtime()
    if runtime is None:
        return environment
    root = str(runtime.layout.root)

    def inside(value: str) -> bool:
        return value == root or value.startswith(root.rstrip("/") + "/")

    if inside(environment.get("PLAYWRIGHT_BROWSERS_PATH", "")):
        del environment["PLAYWRIGHT_BROWSERS_PATH"]
    if "PATH" in environment:
        kept = [entry for entry in environment["PATH"].split(":") if entry and not inside(entry)]
        if kept:
            environment["PATH"] = ":".join(kept)
        else:
            del environment["PATH"]
    return environment


def _previous_environment() -> dict[str, str]:
    try:
        with open(_plist_path(), "rb") as handle:
            previous = plistlib.load(handle).get("EnvironmentVariables") or {}
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}
    return {str(k): str(v) for k, v in previous.items()} if isinstance(previous, dict) else {}


def _build_plist(environ: dict[str, str] | None = None, *, label: str | None = None) -> dict[str, Any]:
    from openprogram.host.system_access.macos_identity import (
        bundle_info,
        desktop_app_bundle,
        wrap_with_desktop_app_host,
    )
    from openprogram.operations.worker.lifecycle import _detached_worker_command
    from openprogram.operations.worker.services.systemd import _service_environment

    log = str(worker_paths.log_path())
    environment = _without_version_paths(_service_environment(environ))
    # The App that installed this worker, which updates replace beside it.
    # A command-line refresh does not know it, so the job keeps the one it had.
    if "OPENPROGRAM_APP_PATH" not in environment:
        app_path = _previous_environment().get("OPENPROGRAM_APP_PATH")
        if app_path:
            environment["OPENPROGRAM_APP_PATH"] = app_path
    environment.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    environment["HOME"] = str(Path.home())
    command, extra_env = wrap_with_desktop_app_host(_detached_worker_command(), environ=environment)
    environment.update(extra_env)
    plist: dict[str, Any] = {
        "Label": label or _label(),
        "ProgramArguments": command,
        "EnvironmentVariables": environment,
        "WorkingDirectory": str(Path.home()),
        "RunAtLoad": True,
        # A crash is restarted; a stop is not. Updates and the App stop the
        # worker with a signal and start the next version themselves, and a
        # job that came back at once would run whatever version the pointer
        # named before the switch.
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    bundle = desktop_app_bundle(environ=environment)
    if bundle is not None:
        info = bundle_info(bundle)
        if info.get("bundle_id"):
            plist["AssociatedBundleIdentifiers"] = [info["bundle_id"]]
    return plist


def started_by_launchd() -> bool:
    """Whether this process is one of this profile's launchd jobs."""
    return os.environ.get("XPC_SERVICE_NAME") in (_label(), _successor_label())


def refresh_login_item() -> bool:
    """Keep a managed runtime's login job current, from the running worker.

    The App starts its worker itself, so nothing else rewrites the job after
    the App or a version moves: this writes the file (launchd reads it at the
    next login) and, when a stale job is loaded with no process, unloads it
    so launchd stops retrying a launcher that is gone. A running job is left
    as it is. Returns whether the file changed.
    """
    from openprogram.host._platform.runtime_layout import current_runtime

    if current_runtime() is None:
        return False
    plist_file = _plist_path()
    wanted = plistlib.dumps(_build_plist())
    try:
        if plist_file.read_bytes() == wanted:
            return False
    except OSError:
        pass
    loaded, _rc, msg = _loaded_state()
    if loaded and not _has_process(msg):
        _launchctl("unload", str(plist_file))
    plist_file.parent.mkdir(parents=True, exist_ok=True)
    staged = plist_file.with_name(f".{plist_file.name}.{os.getpid()}.tmp")
    staged.write_bytes(wanted)
    from openprogram.host._platform.filesystem import replace_file
    replace_file(staged, plist_file)
    return True


def _launchctl(*args: str) -> tuple[int, str]:
    if shutil.which("launchctl") is None:
        return 127, "launchctl not found"
    try:
        out = subprocess.run(
            ["launchctl", *args],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as e:
        return 1, str(e)
    return out.returncode, (out.stdout + out.stderr).strip()


def _has_process(listing: str) -> bool:
    return '"PID"' in listing


def _loaded_state(label: str | None = None) -> tuple[bool | None, int, str]:
    rc, msg = _launchctl("list", label or _label())
    if rc == 0:
        return True, rc, msg
    if rc == 113 or "could not find service" in msg.lower():
        return False, rc, msg
    return None, rc, msg


def _unload(*options: str, keep: str = "", only: str = "") -> int:
    """Unload this profile's jobs, except ``keep`` or ``only`` one; unloading one stops its worker."""
    for label, plist_file in _jobs().items():
        if label == keep or (only and label != only) or not plist_file.is_file():
            continue
        loaded, rc, msg = _loaded_state(label)
        if loaded is None:
            print(tr(f"launchctl status failed (rc={rc}): {msg}", f"launchctl 查询状态失败（返回码 {rc}）：{msg}"))
            return rc or 1
        if loaded:
            rc, msg = _launchctl("unload", *options, str(plist_file))
            if rc != 0:
                print(tr(f"launchctl unload failed (rc={rc}): {msg}", f"launchctl unload 失败（返回码 {rc}）：{msg}"))
                return rc
    return 0


def install(environ: dict[str, str] | None = None) -> int:
    plist_file = _plist_path()
    plist_file.parent.mkdir(parents=True, exist_ok=True)

    # Disable KeepAlive before stopping the worker. Stopping first lets the
    # old job immediately spawn another process before launchctl is unloaded.
    rc = _unload()
    if rc != 0:
        return rc

    from openprogram.operations.worker.lifecycle import current_worker_pid, stop_worker
    if current_worker_pid() is not None and stop_worker(prefer_service=False) != 0:
        return 1

    with open(plist_file, "wb") as f:
        plistlib.dump(_build_plist(environ), f)

    rc, msg = _launchctl("load", "-w", str(plist_file))
    if rc != 0:
        print(tr(f"launchctl load failed (rc={rc}): {msg}", f"launchctl load 失败（返回码 {rc}）：{msg}"))
        return rc

    print(tr(f"openprogram worker installed as launchd service ({_label()}).",
             f"openprogram Worker 已安装为 launchd 服务（{_label()}）。"))
    print(f"  plist: {plist_file}")
    print(tr(f"  logs:  {worker_paths.log_path()}", f"  日志：{worker_paths.log_path()}"))
    print()
    print(tr("It is now running and will start automatically at login.", "它正在运行，并会在登录时自动启动。"))
    print(tr("Check status:  openprogram worker status", "查看状态：  openprogram worker status"))
    return 0


def start_if_installed() -> int | None:
    """Start the managed service, or return ``None`` when none is installed.

    Reinstalling rewrites ``ProgramArguments`` for the current runtime before
    loading, so a start after an upgrade never relaunches an old interpreter.
    """

    if not _plist_path().is_file():
        return None
    return install()


def stop_if_installed() -> int | None:
    """Stop the launchd-owned worker without KeepAlive starting another.

    Signalling the worker alone is not a stop: KeepAlive relaunches it at
    once, and that new process would import whatever is on disk mid-upgrade.
    Unloading the job stops it and keeps it stopped until the next load or
    login.
    """

    if not _plist_path().is_file():
        return None
    rc = _unload()
    if rc != 0:
        return rc

    # Wait out a worker that is still exiting, and stop a detached one an
    # older CLI started beside the service. Bypass service dispatch to avoid
    # recursing back into this function.
    from openprogram.operations.worker.lifecycle import current_worker_pid, stop_worker

    if current_worker_pid() is not None:
        return stop_worker(prefer_service=False)
    print(tr(f"openprogram worker stopped via launchd ({_label()}).", f"已通过 launchd 停止 openprogram Worker（{_label()}）。"))
    return 0


def restart_if_installed() -> int | None:
    """Refresh and restart an installed service using the current runtime.

    Installing over a running service restarts it, so this is a start.
    """
    return start_if_installed()


def start_successor(predecessor: int) -> int | None:
    """Start the next worker under the job that has no worker; None when no service is installed.

    A worker the App started runs under neither job, and its successor then
    runs under the first, as after any other start of an installed service.
    """
    from openprogram.operations.worker import handover

    if not _plist_path().is_file():
        return None
    _loaded, _rc, listing = _loaded_state()
    label = _successor_label() if _has_process(listing) else _label()
    plist_file = _jobs()[label]
    loaded, rc, listing = _loaded_state(label)
    if loaded is None or (loaded and _has_process(listing)):
        print(tr(f"launchd cannot run {label} beside the worker (rc={rc}): {listing}",
                 f"launchd 无法在 Worker 旁边运行 {label}（返回码 {rc}）：{listing}"))
        return rc or 1
    if loaded:
        rc, msg = _launchctl("unload", str(plist_file))
        if rc != 0:
            print(tr(f"launchctl unload failed (rc={rc}): {msg}", f"launchctl unload 失败（返回码 {rc}）：{msg}"))
            return rc
    plist_file.write_bytes(plistlib.dumps(_build_plist(label=label)))
    handover.request(predecessor, job=label)
    rc, msg = _launchctl("load", "-w", str(plist_file))
    if rc != 0:
        print(tr(f"launchctl load failed (rc={rc}): {msg}", f"launchctl load 失败（返回码 {rc}）：{msg}"))
    return rc


def successor_running() -> bool:
    from openprogram.operations.worker import handover

    asked = handover.current()
    return asked is not None and bool(asked.job) and _has_process(_loaded_state(asked.job)[2])


def cancel_successor(successor_job: str) -> int:
    """Unload the job of a successor that will not take over; launchd would start it again and again."""
    return _unload(only=successor_job)


def stop_predecessor(successor_job: str) -> int:
    """Stop the job a ready successor replaces; the job it runs as stays loaded."""
    return _unload(keep=successor_job)


def uninstall() -> int:
    plist_file = _plist_path()
    if not plist_file.exists():
        print(tr(f"openprogram worker: no launchd service installed at {plist_file}.",
                 f"openprogram Worker：{plist_file} 没有安装 launchd 服务。"))
        return 0
    rc = _unload("-w")
    if rc != 0:
        return rc
    try:
        for path in _jobs().values():
            path.unlink(missing_ok=True)
    except OSError as e:
        print(tr(f"failed to remove {plist_file}: {e}", f"无法删除 {plist_file}：{e}"))
        return 1
    print(tr(f"openprogram worker uninstalled (removed {plist_file}).", f"openprogram Worker 服务已卸载（已删除 {plist_file}）。"))
    return 0


def is_installed() -> bool:
    return _plist_path().is_file()


def status() -> int:
    plist_file = _plist_path()
    print(f"launchd plist: {plist_file}")
    print(tr(f"  installed: {'yes' if plist_file.exists() else 'no'}", f"  已安装：{'是' if plist_file.exists() else '否'}"))
    if not plist_file.exists():
        return 0
    rc, msg = next((found for label in _jobs() if (found := _launchctl("list", label))[0] == 0), (1, ""))
    if rc == 0:
        print(tr("  loaded:    yes", "  已加载：是"))
        # launchctl list <label> prints a property-list-like dict; skim it
        # for PID / LastExitStatus.
        for line in msg.splitlines():
            line = line.strip().rstrip(";")
            if line.startswith('"PID"') or line.startswith('"LastExitStatus"'):
                print(f"  {line}")
    else:
        print(tr("  loaded:    no", "  已加载：否"))
    return 0
