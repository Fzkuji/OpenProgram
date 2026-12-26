"""Linux systemd --user integration for the persistent worker.

Writes ``~/.config/systemd/user/openprogram-worker.service`` for the default
profile (or a profile-specific unit for a named profile) and runs ``systemctl
--user daemon-reload && enable --now`` so the worker starts immediately and on
every subsequent login.

For the unit to keep running after the user logs out (e.g. SSH session
ends), the user typically needs ``sudo loginctl enable-linger $USER``.
We surface a hint about that without running it ourselves — touching
sudo is out of scope for ``openprogram worker install``.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from openprogram.state.paths import get_active_profile
from openprogram.host._platform.language import tr
from openprogram.host.worker import paths as worker_paths
from openprogram.host._platform.filesystem import replace_file

UNIT_NAME = "openprogram-worker.service"


def _unit_name() -> str:
    """Return a stable, filesystem-safe unit name for the active profile.

    Keep the historical name for the default profile.  Named profiles use a
    digest rather than embedding user input in a systemd identifier or path;
    this also lets multiple profile workers coexist without one profile's
    start/stop/install operation claiming another profile's service.
    """

    profile = get_active_profile()
    if profile is None:
        return UNIT_NAME
    digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:16]
    return f"openprogram-worker-profile-{digest}.service"


def _unit_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "systemd" / "user" / _unit_name()


def _systemctl(*args: str) -> tuple[int, str]:
    if shutil.which("systemctl") is None:
        return 127, "systemctl not found"
    try:
        out = subprocess.run(
            ["systemctl", "--user", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return 124, "systemctl --user timed out"
    except OSError as e:
        return 1, str(e)
    return out.returncode, (out.stdout + out.stderr).strip()


def _unit_quote(value: str, *, command_argument: bool = False) -> str:
    """Quote one systemd value without activating specifier expansion.

    Unit files treat ``%`` as a specifier even inside quotes.  ExecStart also
    expands ``$NAME``; doubling both metacharacters preserves literal paths
    such as ``/home/100%/Open Program/$runtime/python``.
    """

    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    escaped = escaped.replace("%", "%%")
    if command_argument:
        escaped = escaped.replace("$", "$$")
    return f'"{escaped}"'


def _service_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment a login service must retain from the CLI launcher.

    Managed runtimes locate bundled browsers and the GUI detector through
    these variables, while PATH is needed for user-installed tools and bwrap.
    Keep this an explicit non-secret allowlist: copying the complete install
    shell environment into a persistent unit would leak provider keys.
    """

    values = {"PYTHONUNBUFFERED": "1"}
    for name in (
        "PATH",
        "PLAYWRIGHT_BROWSERS_PATH",
        "OPENPROGRAM_IMMUTABLE_RUNTIME",
        "OPENPROGRAM_STATE_DIR",
        "OPENPROGRAM_BIN_DIR",
        "OPENPROGRAM_PROFILE",
        "OPENPROGRAM_WEB_PORT",
        "OPENPROGRAM_WORKDIR",
        "OPENPROGRAM_NO_WEB",
        "OPENPROGRAM_APP_PATH",
    ):
        value = (os.environ if environ is None else environ).get(name)
        if value:
            values[name] = value
    return values


def _unit_path_value(value: str) -> str:
    """Path directives consume literal text, not ExecStart's quoted words."""
    value = str(value)
    if any(character in value for character in "\r\n\0") or value.endswith("\\") or value != value.strip():
        raise ValueError("systemd path cannot be represented as one literal directive")
    return value.replace("%", "%%")


def _build_unit() -> str:
    from openprogram.operations.worker.lifecycle import _detached_worker_command

    command = " ".join(
        _unit_quote(arg, command_argument=True)
        for arg in _detached_worker_command()
    )
    log = str(worker_paths.log_path())
    environment = "".join(
        f"Environment={_unit_quote(name + '=' + value)}\n"
        for name, value in _service_environment().items()
    )
    return (
        "[Unit]\n"
        "Description=OpenProgram persistent worker (webui + channels)\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={command}\n"
        "WorkingDirectory=%h\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        f"StandardOutput=append:{_unit_path_value(log)}\n"
        f"StandardError=append:{_unit_path_value(log)}\n"
        f"{environment}"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _write_unit(unit_file: Path, content: bytes) -> None:
    """Atomically replace a user unit and make the file contents durable."""

    temporary = unit_file.with_name(f".{unit_file.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(temporary, unit_file)
    finally:
        temporary.unlink(missing_ok=True)


def _restore_install(
    unit_file: Path,
    previous: bytes | None,
    *,
    unit_name: str,
    was_enabled: bool,
    was_active: bool,
    detached_was_running: bool,
) -> None:
    """Best-effort rollback after daemon-reload/enable fails."""

    _systemctl("disable", "--now", unit_name)
    try:
        if previous is None:
            unit_file.unlink(missing_ok=True)
        else:
            _write_unit(unit_file, previous)
    except OSError as exc:
        print(tr(f"warning: could not restore previous systemd unit: {exc}", f"警告：无法恢复之前的 systemd 单元：{exc}"))
    _systemctl("daemon-reload")
    if previous is not None:
        if was_enabled:
            _systemctl("enable", unit_name)
    _resume_previous_worker(
        unit_name=unit_name,
        was_active=was_active,
        detached_was_running=detached_was_running,
    )


def _resume_previous_worker(
    *,
    unit_name: str,
    was_active: bool,
    detached_was_running: bool,
) -> None:
    """Restore whichever worker ownership model was active before install."""

    if was_active:
        _systemctl("start", unit_name)
    elif detached_was_running:
        from openprogram.operations.worker.lifecycle import spawn_detached

        spawn_detached(prefer_service=False)


def _print_systemd_error(action: str, rc: int, message: str) -> None:
    print(tr(f"systemctl --user {action} failed (rc={rc}): {message}", f"systemctl --user {action} 失败（返回码 {rc}）：{message}"))
    lowered = message.lower()
    if (
        rc == 127
        or "not found" in lowered
        or "not been booted with systemd" in lowered
    ):
        print(tr("This Linux host does not provide systemd user services.", "这台 Linux 主机不提供 systemd 用户服务。"))
        print(tr("Use `openprogram worker start` or the host's service manager instead.",
                 "请改用 `openprogram worker start` 或这台主机的服务管理器。"))
    elif "failed to connect to bus" in lowered or "no medium found" in lowered:
        print(tr("No systemd user bus is available in this session.", "此登录会话中没有可用的 systemd 用户总线。"))
        print(tr("Log in through a normal user session, or run `openprogram worker start`.",
                 "请通过普通的用户登录会话登录，或运行 `openprogram worker start`。"))


def _linger_enabled() -> bool | None:
    """Return the current user's systemd linger state when discoverable."""

    executable = shutil.which("loginctl")
    user = os.environ.get("USER")
    if executable is None or not user:
        return None
    try:
        result = subprocess.run(
            [executable, "show-user", user, "--property=Linger", "--value"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip().lower()
    if value in {"yes", "true", "1"}:
        return True
    if value in {"no", "false", "0"}:
        return False
    return None


def install() -> int:
    unit_name = _unit_name()
    unit_file = _unit_path()

    # Verify the executable and the per-user bus before stopping a healthy
    # detached worker or touching an existing unit.  Minimal containers and
    # non-systemd WSL distributions commonly ship a `systemctl` binary that
    # cannot talk to a user manager.
    rc, msg = _systemctl("show-environment")
    if rc != 0:
        _print_systemd_error("show-environment", rc, msg)
        return rc or 1

    try:
        previous = unit_file.read_bytes() if unit_file.exists() else None
    except OSError as exc:
        print(tr(f"failed to read existing systemd unit {unit_file}: {exc}", f"无法读取现有的 systemd 单元 {unit_file}：{exc}"))
        return 1
    enabled_rc, enabled_msg = _systemctl("is-enabled", unit_name)
    if enabled_rc not in {0, 1}:
        _print_systemd_error("is-enabled", enabled_rc, enabled_msg)
        return enabled_rc or 1
    active_rc, active_msg = _systemctl("is-active", unit_name)
    if active_rc not in {0, 3}:
        _print_systemd_error("is-active", active_rc, active_msg)
        return active_rc or 1
    was_enabled = enabled_rc == 0
    was_active = active_rc == 0

    from openprogram.operations.worker.lifecycle import current_worker_pid, stop_worker
    running_pid = current_worker_pid()
    detached_was_running = running_pid is not None and not was_active
    if was_active:
        rc, msg = _systemctl("stop", unit_name)
        if rc != 0:
            _print_systemd_error("stop", rc, msg)
            return rc or 1
    elif running_pid is not None and stop_worker(prefer_service=False) != 0:
        return 1

    try:
        unit_file.parent.mkdir(parents=True, exist_ok=True)
        _write_unit(unit_file, _build_unit().encode("utf-8"))
    except OSError as exc:
        print(tr(f"failed to write systemd unit {unit_file}: {exc}", f"无法写入 systemd 单元 {unit_file}：{exc}"))
        _resume_previous_worker(
            unit_name=unit_name,
            was_active=was_active,
            detached_was_running=detached_was_running,
        )
        return 1
    rc, msg = _systemctl("daemon-reload")
    if rc != 0:
        _print_systemd_error("daemon-reload", rc, msg)
        _restore_install(
            unit_file,
            previous,
            unit_name=unit_name,
            was_enabled=was_enabled,
            was_active=was_active,
            detached_was_running=detached_was_running,
        )
        return rc or 1
    rc, msg = _systemctl("enable", "--now", unit_name)
    if rc != 0:
        _print_systemd_error("enable --now", rc, msg)
        _restore_install(
            unit_file,
            previous,
            unit_name=unit_name,
            was_enabled=was_enabled,
            was_active=was_active,
            detached_was_running=detached_was_running,
        )
        return rc or 1

    print(tr(f"openprogram worker installed as systemd user service ({unit_name}).",
             f"openprogram Worker 已安装为 systemd 用户服务（{unit_name}）。"))
    print(tr(f"  unit:  {unit_file}", f"  单元：{unit_file}"))
    print(tr(f"  logs:  {worker_paths.log_path()}", f"  日志：{worker_paths.log_path()}"))
    print()
    print(tr("It is now running and will start at login.", "它正在运行，并会在登录时启动。"))
    linger = _linger_enabled()
    if linger is False:
        print(tr("It will stop after logout because user lingering is disabled.", "没有启用用户驻留（linger），因此注销后它会停止。"))
        print(tr("To keep it running after logout:  sudo loginctl enable-linger $USER",
                 "要在注销后保持运行：  sudo loginctl enable-linger $USER"))
    elif linger is None:
        print(tr("To keep it running after logout, verify:  loginctl show-user $USER -p Linger",
                 "要在注销后保持运行，请检查：  loginctl show-user $USER -p Linger"))
    print(tr("Check status:  openprogram worker status", "查看状态：  openprogram worker status"))
    return 0


def start_if_installed() -> int | None:
    """Start the managed service, or return ``None`` when none is installed.

    Reusing the transactional installer deliberately refreshes ``ExecStart``
    and the packaged-runtime environment.  That matters after an immutable
    CLI upgrade: a plain ``systemctl start`` could otherwise keep launching a
    Python path captured from the previous release.
    """

    if not _unit_path().is_file():
        return None
    return install()


def stop_if_installed() -> int | None:
    """Stop the systemd-owned worker without replacing it with a detached one."""

    if not _unit_path().is_file():
        return None
    unit_name = _unit_name()
    rc, message = _systemctl("stop", unit_name)
    if rc != 0:
        _print_systemd_error("stop", rc, message)
        return rc or 1

    # Clean up a detached worker left by an older CLI whose restart command did
    # not understand service ownership.  Bypass service dispatch to avoid
    # recursing back into this function.
    from openprogram.operations.worker.lifecycle import current_worker_pid, stop_worker

    if current_worker_pid() is not None:
        return stop_worker(prefer_service=False)
    print(tr(f"openprogram worker stopped via systemd ({unit_name}).", f"已通过 systemd 停止 openprogram Worker（{unit_name}）。"))
    return 0


def restart_if_installed() -> int | None:
    """Refresh and restart an installed unit using the current CLI runtime.

    Installing over a running unit restarts it, so this is a start.
    """
    return start_if_installed()


def start_successor(_predecessor: int) -> int | None:
    """A unit runs one process, so an installed service restarts through systemd."""
    return 1 if _unit_path().is_file() else None


def uninstall() -> int:
    unit_name = _unit_name()
    unit_file = _unit_path()
    if not unit_file.exists():
        print(tr(f"openprogram worker: no systemd user unit at {unit_file}.", f"openprogram Worker：{unit_file} 没有 systemd 用户单元。"))
        return 0
    disable_rc, disable_msg = _systemctl("disable", "--now", unit_name)
    if disable_rc != 0:
        _print_systemd_error("disable --now", disable_rc, disable_msg)
        print(tr(f"The unit file was kept at {unit_file}; uninstall was not applied.", f"单元文件保留在 {unit_file}，没有卸载。"))
        return disable_rc or 1
    try:
        unit_file.unlink()
    except OSError as e:
        print(tr(f"failed to remove {unit_file}: {e}", f"无法删除 {unit_file}：{e}"))
        return 1
    reload_rc, reload_msg = _systemctl("daemon-reload")
    print(tr(f"openprogram worker uninstalled (removed {unit_file}).", f"openprogram Worker 服务已卸载（已删除 {unit_file}）。"))
    if reload_rc != 0:
        _print_systemd_error("daemon-reload", reload_rc, reload_msg)
        print(tr("The service is stopped and disabled; systemd still needs a daemon reload.",
                 "服务已停止并禁用；systemd 仍需要重新加载配置（daemon-reload）。"))
    return reload_rc


def is_installed() -> bool:
    return _unit_path().is_file()


def status() -> int:
    unit_name = _unit_name()
    unit_file = _unit_path()
    print(tr(f"systemd user unit: {unit_file}", f"systemd 用户单元：{unit_file}"))
    print(tr(f"  installed: {'yes' if unit_file.exists() else 'no'}", f"  已安装：{'是' if unit_file.exists() else '否'}"))
    if not unit_file.exists():
        return 0
    rc, msg = _systemctl("is-enabled", unit_name)
    if rc not in {0, 1}:
        _print_systemd_error("is-enabled", rc, msg)
        return rc or 1
    print(tr(f"  enabled:   {'yes' if rc == 0 else 'no'}", f"  已启用：{'是' if rc == 0 else '否'}"))
    rc, msg = _systemctl("is-active", unit_name)
    if rc not in {0, 3}:
        _print_systemd_error("is-active", rc, msg)
        return rc or 1
    print(tr(f"  active:    {'yes' if rc == 0 else 'no'}", f"  正在运行：{'是' if rc == 0 else '否'}"))
    return 0
