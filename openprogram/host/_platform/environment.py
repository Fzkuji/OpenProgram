"""Platform environment."""
from __future__ import annotations
import functools as _functools
import os as _os
import re as _re
import subprocess as _subprocess
import sys as _sys
from openprogram.host._platform import processes
from openprogram.host._platform.language import Both, tr


#: The variables Windows gives every program: where the system, the installed
#: programs and the user's own folders are. A program started without them
#: cannot load PowerShell or open a socket, and does not find what is installed
#: under Program Files. None holds a credential. The names are in upper case,
#: as ``os.environ`` spells them on Windows.
WINDOWS_SYSTEM_VARIABLES = frozenset({
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "OS",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432",
    "ALLUSERSPROFILE", "PUBLIC",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "USERNAME", "USERDOMAIN", "COMPUTERNAME",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
})


def windows_system_environment() -> dict[str, str]:
    """:data:`WINDOWS_SYSTEM_VARIABLES` of this process, for a program given an
    environment of its own; empty on other systems."""
    if _sys.platform != "win32":
        return {}
    return {name: _os.environ[name] for name in WINDOWS_SYSTEM_VARIABLES if name in _os.environ}


def ensure_utf8_stdio() -> None:
    """Force ``sys.stdout`` / ``sys.stderr`` to UTF-8 with replacement.

    On Windows the console defaults to ``cp1252`` (or ``gbk``, depending
    on locale) — both unable to encode the chat content that flows
    through our ``print`` -based ``_log``. Non-ASCII traffic (Chinese
    queries, em-dashes, …) raises ``UnicodeEncodeError`` mid-handler and
    bubbles out as a 500. ``errors='replace'`` is intentionally lossy —
    logs are diagnostic, not data: better a "?" placeholder than a
    crashed request.

    No-op on POSIX (stdout already utf-8) and on Python builds that
    don't expose ``reconfigure``.
    """
    for stream in (_sys.stdout, _sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError):
            pass


def private_stdin():
    """Take standard input for this process alone; return it as a binary stream.

    A server whose client writes to its standard input calls this before it
    starts to read. Every program it starts afterwards inherits the null
    device. On Windows a program that looks at an inherited pipe blocks for
    as long as this process waits for a line there, and on every system a
    program that reads would take a part of the protocol. ``sys.stdin`` is at
    its end from then on.
    """
    stream = _sys.stdin.buffer
    try:
        if stream.fileno() != 0:
            return stream
    except (AttributeError, OSError, ValueError):
        return stream
    own = open(_os.dup(0), "rb")
    null = _os.open(_os.devnull, _os.O_RDONLY)
    _os.dup2(null, 0)
    _os.close(null)
    return own


def input_arrives(descriptor: int, seconds: float) -> bool:
    """Whether ``descriptor`` has something to read, its end included, within ``seconds``.

    Nothing is read, and no thread stays behind waiting for input.
    """
    if _sys.platform != "win32":
        import select

        try:
            return bool(select.select([descriptor], [], [], seconds)[0])
        except (OSError, ValueError):
            return True
    import ctypes
    import msvcrt
    import time
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32")
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    kernel.PeekNamedPipe.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD,
    ]
    handle = msvcrt.get_osfhandle(descriptor)
    if kernel.GetFileType(handle) != 3:  # FILE_TYPE_PIPE; a file never waits
        return True
    available = wintypes.DWORD()
    deadline = time.monotonic() + seconds
    # The call fails once the writer has closed the pipe: that is the end.
    while kernel.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
        if available.value:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def can_open_browser() -> bool:
    """Whether an automatic browser launch is meaningful on this host.

    Linux servers and SSH sessions commonly have ``xdg-open`` installed but
    no graphical session.  Calling :mod:`webbrowser` there either produces a
    misleading success or starts a helper that cannot display anything.  WSLg
    and desktop Linux expose DISPLAY/WAYLAND_DISPLAY and remain supported.
    """

    if not _sys.platform.startswith("linux"):
        return True
    return bool(
        _os.environ.get("DISPLAY") or _os.environ.get("WAYLAND_DISPLAY")
    )


def open_browser_url(url: str, *, new: int = 2) -> bool:
    """Best-effort open ``url`` without launching dead helpers headlessly."""

    if not can_open_browser():
        return False
    try:
        import webbrowser

        return bool(webbrowser.open(url, new=new))
    except Exception:
        return False


def tui_child_requires_direct_stdio_inheritance() -> bool:
    """Whether an interactive Node TUI must inherit the console directly.

    Windows exposes console streams as native handles behind CRT file
    descriptors.  Passing descriptors saved with :func:`os.dup` through
    ``subprocess.Popen(stdout=..., stderr=...)`` is not stable across the
    detached worker bootstrap and can fail with ``WinError 6``.  Direct
    inheritance also preserves Node's ``isTTY``/raw-mode detection.

    POSIX descriptors remain safe to duplicate, which lets the Python startup
    phase write to a log before the Ink child takes over the real terminal.
    Keep this platform distinction in the compatibility seam rather than in
    the CLI launcher.
    """

    return _sys.platform == "win32"


def tui_worker_ready_timeout_seconds() -> float:
    """Upper bound for the TUI's detached-worker cold start.

    A complete Windows runtime can spend over a minute in Defender's first
    scan. POSIX has no equivalent reason to leave an apparently blank terminal
    waiting for two minutes after a worker startup failure.
    """

    return 120.0 if _sys.platform == "win32" else 30.0


@_functools.cache
def _windows_default_wsl2_distribution() -> tuple[str | None, str | None]:
    """Return the default WSL2 distribution and an actionable failure.

    Reading the per-user WSL registry avoids launching ``wsl.exe`` on hosts
    where it is installed as a Windows feature but has no distribution.  On
    those machines the launcher can wait for interactive setup indefinitely.
    """

    if _sys.platform != "win32":
        return None, Both("WSL2 delegation is only available on Windows", "只有 Windows 可以使用 WSL2")
    try:
        import winreg

        root_path = r"Software\Microsoft\Windows\CurrentVersion\Lxss"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, root_path) as root:
            default_id, _ = winreg.QueryValueEx(root, "DefaultDistribution")
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            root_path + "\\" + str(default_id),
        ) as distro:
            name, _ = winreg.QueryValueEx(distro, "DistributionName")
            version, _ = winreg.QueryValueEx(distro, "Version")
    except (OSError, ValueError, TypeError):
        return None, Both(
            "Windows sandbox needs a default WSL2 distribution with "
            "bubblewrap installed",
            "Windows 沙箱需要一个默认的 WSL2 发行版，并在其中安装 bubblewrap",
        )
    if int(version) != 2:
        return None, Both(f"default WSL distribution {name!r} is not WSL2", f"默认的 WSL 发行版 {name!r} 不是 WSL2")
    if not str(name).strip():
        return None, Both("default WSL2 distribution has no name", "默认的 WSL2 发行版没有名称")
    return str(name), None


#: Distributions that Docker Desktop and Rancher Desktop keep for themselves.
_WSL_INTERNAL_PREFIXES = ("docker-desktop", "rancher-desktop")


def windows_wsl_distributions() -> list[str]:
    """The names of the user's installed WSL distributions, the default one first.

    Read from the per-user registry, as the default distribution is, so that
    neither ``wsl.exe`` nor a distribution is started. Empty off Windows and
    without WSL.
    """

    if _sys.platform != "win32":
        return []
    import winreg

    root_path = r"Software\Microsoft\Windows\CurrentVersion\Lxss"
    names: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, root_path) as root:
            try:
                default_id = str(winreg.QueryValueEx(root, "DefaultDistribution")[0])
            except OSError:
                default_id = ""
            for index in range(winreg.QueryInfoKey(root)[0]):
                key = winreg.EnumKey(root, index)
                try:
                    with winreg.OpenKey(root, key) as distro:
                        name = str(winreg.QueryValueEx(distro, "DistributionName")[0]).strip()
                        try:
                            installed = int(winreg.QueryValueEx(distro, "State")[0]) == 1
                        except (OSError, ValueError, TypeError):
                            installed = True
                except OSError:
                    continue
                if not name or not installed or name.lower().startswith(_WSL_INTERNAL_PREFIXES):
                    continue
                names.insert(0 if key == default_id else len(names), name)
    except OSError:
        return []
    return names


def _windows_wsl_executable() -> str | None:
    import shutil

    return shutil.which("wsl.exe") if _sys.platform == "win32" else None


def windows_wsl_exec_prefix() -> list[str]:
    """Return a stable argv prefix for the default WSL2 distribution."""

    executable = _windows_wsl_executable()
    distribution, reason = _windows_default_wsl2_distribution()
    if executable is None:
        raise RuntimeError(Both("Windows sandbox needs wsl.exe", "Windows 沙箱需要 wsl.exe"))
    if reason is not None or distribution is None:
        raise RuntimeError(reason or Both("Windows sandbox needs a default WSL2 distribution",
                                          "Windows 沙箱需要一个默认的 WSL2 发行版"))
    return [executable, "--distribution", distribution, "--exec"]


def windows_native_sandbox_off() -> bool:
    """Whether ``OPENPROGRAM_WINDOWS_SANDBOX`` turns the sandbox without WSL2 off, so that WSL2 is the only one."""
    return _os.environ.get("OPENPROGRAM_WINDOWS_SANDBOX", "").strip().lower() in {"0", "false", "no", "off"}


@_functools.cache
def windows_wsl_sandbox_reason() -> Both | None:
    """Why WSL2+bubblewrap cannot enforce the Windows sandbox, if any."""

    try:
        prefix = windows_wsl_exec_prefix()
    except RuntimeError as exc:
        return Both.of(exc)
    probe = (
        "command -v bwrap >/dev/null 2>&1 || exit 21; "
        "command -v bash >/dev/null 2>&1 || exit 22; "
        "exec bwrap --new-session --die-with-parent --unshare-pid "
        "--unshare-ipc --unshare-uts --unshare-net --cap-drop ALL "
        "--ro-bind / / --proc /proc --dev /dev -- /bin/true"
    )
    flags = getattr(_subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = _subprocess.run(
            [*prefix, "sh", "-c", probe],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=flags,
        )
    except _subprocess.TimeoutExpired:
        return Both("Windows WSL2 sandbox probe timed out", "检查 Windows WSL2 沙箱超时")
    except OSError as exc:
        return Both(f"Windows WSL2 sandbox probe failed: {exc}", f"检查 Windows WSL2 沙箱失败：{exc}")
    if result.returncode == 0:
        return None
    if result.returncode == 21:
        return Both("Windows sandbox needs bubblewrap in the default WSL2 distribution",
                    "Windows 沙箱需要在默认的 WSL2 发行版中安装 bubblewrap")
    if result.returncode == 22:
        return Both("Windows sandbox needs /bin/bash in the default WSL2 distribution",
                    "Windows 沙箱需要默认的 WSL2 发行版中有 /bin/bash")
    lines = (result.stderr or result.stdout).strip().splitlines()
    detail = f": {lines[-1]}" if lines else ""
    return Both("WSL2 bubblewrap cannot create the required namespaces" + detail,
                "WSL2 中的 bubblewrap 无法创建所需的命名空间" + detail)


_WIN_DRIVE_RE = _re.compile(r"^([A-Za-z]):[\\/](.*)$")


def fast_windows_drive_to_wsl(path: str) -> str | None:
    """Fast pure translation of ``C:\\...`` or ``C:/...`` to ``/mnt/c/...`` without spawning wslpath."""
    match = _WIN_DRIVE_RE.match(str(path))
    if not match:
        return None
    drive = match.group(1).lower()
    rest = match.group(2).replace("\\", "/").lstrip("/")
    return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"


_WSL_SHARE_RE = _re.compile(r"^[\\/]{2}(?:wsl\.localhost|wsl\$)[\\/]([^\\/]+)(.*)$", _re.IGNORECASE)


def wsl_share(path: str) -> tuple[str, str] | None:
    """``(distribution, Linux path)`` of a folder in WSL as Windows opens it
    (``\\\\wsl.localhost\\Ubuntu\\home\\me``), else ``None``. Nothing is started."""
    match = _WSL_SHARE_RE.match(str(path))
    return (match.group(1), match.group(2).replace("\\", "/") or "/") if match else None


@_functools.lru_cache(maxsize=64)
def wsl_path_kinds(paths: tuple[str, ...]) -> dict[str, str] | None:
    """Classify WSL POSIX paths via one batched ``wsl`` check, or ``None`` if unavailable."""
    clean = tuple(p for p in paths if isinstance(p, str) and p.startswith("/") and not p.startswith("//"))
    if not clean or (_os.name != "nt" and _sys.platform != "win32"):
        return None
    try:
        prefix = windows_wsl_exec_prefix()
    except RuntimeError:
        return None
    probe = (
        'for p in "$@"; do '
        'if [ -d "$p" ]; then printf "d\\t%s\\n" "$p"; '
        'elif [ -e "$p" ]; then printf "f\\t%s\\n" "$p"; '
        'else printf "m\\t%s\\n" "$p"; fi; done'
    )
    flags = getattr(_subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = _subprocess.run(
            [*prefix, "sh", "-c", probe, "sh", *clean],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=flags,
        )
    except (OSError, _subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    kinds: dict[str, str] = {}
    for line in result.stdout.splitlines():
        tag, sep, path = line.partition("\t")
        if not sep:
            continue
        kinds[path] = {"d": "dir", "f": "file", "m": "missing"}.get(tag, "file")
    return kinds


@_functools.lru_cache(maxsize=512)
def windows_path_to_wsl(path: str) -> str:
    """Translate one absolute Windows path through the selected WSL distro."""
    raw = _os.fspath(path)
    if isinstance(raw, str) and raw.startswith("/") and not raw.startswith("//"):
        return raw
    absolute = _os.path.abspath(raw)
    prefix = windows_wsl_exec_prefix()
    flags = getattr(_subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = _subprocess.run(
            [*prefix, "wslpath", "-a", "-u", absolute],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=flags,
        )
    except (_subprocess.TimeoutExpired, OSError) as exc:
        raise RuntimeError(f"could not translate Windows path for WSL2: {exc}") from exc
    translated = result.stdout.strip()
    if result.returncode != 0 or not translated.startswith("/"):
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(
            f"could not translate Windows path for WSL2: {absolute}"
            + (f" ({detail})" if detail else "")
        )
    return translated


def managed_release_target(
    system: str | None = None,
    machine: str | None = None,
) -> tuple[str, str, str, str] | None:
    """Return the formal runtime platform, arch, suffix and installer.

    This is the single platform seam used by the managed updater. Archive
    format is part of the target contract: POSIX runtimes use ``tar.gz`` and
    Windows runtimes use a ZIP that needs no Unix compatibility layer.
    The architecture is the running interpreter's, which an x64 install on
    Windows on Arm keeps.
    """

    import platform as _platform

    from openprogram.host._platform.architecture import interpreter_architecture

    system = system or _platform.system()
    machine = (machine or interpreter_architecture()).lower()
    platform_name = {
        "Darwin": "macos",
        "Linux": "linux",
        "Windows": "windows",
    }.get(system)
    arch = {
        "arm64": "arm64",
        "aarch64": "arm64",
        "x86_64": "x86_64",
        "amd64": "x86_64",
    }.get(machine)
    if platform_name is None or arch is None:
        return None
    if platform_name == "windows":
        return platform_name, arch, ".zip", "install-release.ps1"
    return platform_name, arch, ".tar.gz", "install-release.sh"


def release_installer_command(path) -> list[str]:
    """Build the native command for one downloaded release installer."""

    import shutil

    value = _os.fspath(path)
    if value.lower().endswith(".ps1"):
        executable = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        if executable is None:
            raise OSError("PowerShell is required to run the release installer")
        return [
            executable,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            value,
        ]
    return ["sh", value]


def release_installer_fallback_command(path) -> list[str] | None:
    """Return a Git-for-Windows fallback for a POSIX installer, if present.

    Formal Windows releases use PowerShell. This fallback only preserves the
    ability to exercise or recover an older POSIX-tagged managed installer on
    a Windows host where ``sh`` is not on PATH.
    """

    import shutil

    value = _os.fspath(path)
    if _sys.platform != "win32" or not value.lower().endswith(".sh"):
        return None
    git = shutil.which("git.exe")
    if not git:
        return None
    candidate = _os.path.abspath(
        _os.path.join(_os.path.dirname(git), "..", "bin", "sh.exe")
    )
    return [candidate, value] if _os.path.isfile(candidate) else None


def platform_environment_advisories(state_dir) -> list[tuple[bool, str, str]]:
    """Return non-blocking host advice without changing system settings.

    Rows are marked successful because these are optional platform capability
    and performance notes rather than requirements for running OpenProgram.
    No probe changes service state, security policy, ACLs, or file modes.
    """

    if _sys.platform.startswith("linux"):
        from openprogram.host._platform import host_facts

        sandbox_reason = host_facts.sandbox_unavailable_reason()
        sandbox_detail = (
            tr("available (bubblewrap namespaces verified)", "可用（已验证 bubblewrap 命名空间）")
            if sandbox_reason is None
            else tr(f"optional isolation unavailable: {sandbox_reason}", f"可选的隔离不可用：{sandbox_reason}")
        )
        service_reason = _linux_systemd_user_reason()
        service_detail = (
            tr("available", "可用")
            if service_reason is None
            else tr(f"optional login service unavailable: {service_reason}; "
                    "use `openprogram worker start`",
                    f"可选的登录服务不可用：{service_reason}；请使用 `openprogram worker start`")
        )
        return [
            (True, "linux sandbox", sandbox_detail),
            (True, "systemd user service", service_detail),
        ]

    if _sys.platform != "win32":
        return []

    unread = tr("status unavailable; no setting was changed", "无法读取状态；没有更改任何设置")
    long_paths = processes._windows_powershell(
        "$v=(Get-ItemProperty "
        "'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\FileSystem' "
        "-Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled;"
        "if($null -eq $v){'unknown'}elseif($v -eq 1){'enabled'}else{'disabled'}"
    ).strip().lower()
    if long_paths == "enabled":
        long_path_detail = tr("enabled", "已启用")
    elif long_paths == "disabled":
        long_path_detail = tr(
            "disabled — enable Win32 long paths if deeply nested Programs fail",
            "未启用；如果嵌套很深的程序运行失败，请启用 Win32 长路径",
        )
    else:
        long_path_detail = unread

    import json

    defender_output = processes._windows_powershell(
        "$s=Get-MpComputerStatus -ErrorAction Stop;"
        "$p=Get-MpPreference -ErrorAction Stop;"
        "[pscustomobject]@{realTime=[bool]$s.RealTimeProtectionEnabled;"
        "exclusions=@($p.ExclusionPath)}|ConvertTo-Json -Compress",
        timeout=8.0,
    ).strip()
    runtime_dir = _os.path.join(_os.fspath(state_dir), "runtime")
    defender_detail = unread
    if defender_output:
        try:
            payload = json.loads(defender_output)
            exclusions = payload.get("exclusions") or []
            if isinstance(exclusions, str):
                exclusions = [exclusions]
            normalized_runtime = _os.path.normcase(_os.path.abspath(runtime_dir))
            excluded = any(
                _os.path.normcase(_os.path.abspath(str(value))).rstrip("\\/")
                == normalized_runtime.rstrip("\\/")
                for value in exclusions
                if value
            )
            if excluded:
                defender_detail = tr(f"runtime exclusion present: {runtime_dir}", f"已排除运行时文件夹：{runtime_dir}")
            elif payload.get("realTime"):
                defender_detail = tr(
                    "real-time scanning active; if startup is slow, consider "
                    f"excluding only {runtime_dir}",
                    f"实时扫描已开启；如果启动缓慢，可以考虑只排除 {runtime_dir}",
                )
            else:
                defender_detail = tr("real-time scanning is not active", "实时扫描没有开启")
        except (TypeError, ValueError, OSError):
            pass

    return [
        (True, "windows long paths", long_path_detail),
        (True, "windows defender", defender_detail),
    ]


def _linux_systemd_user_reason() -> str | None:
    """Why a Linux systemd user manager cannot be reached, if any."""

    import shutil

    executable = shutil.which("systemctl")
    if executable is None:
        return "systemctl is not installed"
    try:
        result = _subprocess.run(
            [executable, "--user", "show-environment"],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except _subprocess.TimeoutExpired:
        return "systemctl --user timed out"
    except OSError as exc:
        return f"systemctl --user probe failed: {exc}"
    if result.returncode == 0:
        return None
    lines = (result.stderr or result.stdout).strip().splitlines()
    detail = lines[-1] if lines else f"exit status {result.returncode}"
    container = (
        _os.path.exists("/.dockerenv")
        or _os.path.exists("/run/.containerenv")
        or bool(_os.environ.get("container"))
    )
    if container:
        return f"container has no reachable user manager ({detail})"
    return detail


def conversational_update_backend() -> str | None:
    """Installed source-update controller adapter, not the release updater.

    A worker service adapter alone is insufficient: packaging, activation,
    recovery and native verification must all implement the same transaction.
    Only the macOS controller currently supplies that complete adapter.
    """
    return "launchd" if _sys.platform == "darwin" else None


def worker_service_backend() -> str | None:
    """Name of the per-user worker service adapter for this host."""

    if _sys.platform == "darwin":
        return "launchd"
    if _sys.platform == "linux":
        return "systemd"
    if _sys.platform == "win32":
        return "windows"
    return None


@_functools.cache
def _source_checkout_version() -> str | None:
    """Return ``[project].version`` when running directly from a source checkout."""
    pkg_dir = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    if _os.path.basename(pkg_dir) != "openprogram" or not _os.path.isfile(
        _os.path.join(pkg_dir, "__init__.py")
    ):
        return None
    pyproject_path = _os.path.join(_os.path.dirname(pkg_dir), "pyproject.toml")
    if not _os.path.isfile(pyproject_path):
        return None
    try:
        import tomllib

        with open(pyproject_path, "rb") as stream:
            data = tomllib.load(stream)
    except Exception:  # noqa: BLE001 - fall back to installed package metadata
        return None
    project = data.get("project") if isinstance(data, dict) else None
    if not isinstance(project, dict) or project.get("name") != "openprogram":
        return None
    raw_version = project.get("version")
    if isinstance(raw_version, str) and raw_version.strip():
        return raw_version.strip()
    return None


def package_version() -> str | None:
    """The active ``openprogram`` version (source checkout ``pyproject.toml`` first, else installed metadata)."""
    checkout_ver = _source_checkout_version()
    if checkout_ver is not None:
        return checkout_ver
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("openprogram")
    except PackageNotFoundError:
        return None
