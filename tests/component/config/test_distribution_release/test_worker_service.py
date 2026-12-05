"""release worker service tests."""
from __future__ import annotations
from types import SimpleNamespace
from ._support import Path, plistlib, sys


def test_service_install_imports_keys_before_starting_with_a_clean_environment(tmp_path, monkeypatch):
    from openprogram.models.auth import store
    from openprogram.operations.worker import services

    monkeypatch.setattr(store, "_store", None)
    monkeypatch.setattr(store, "default_root", lambda: tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "test-install-key")

    def install_with_service_environment():
        monkeypatch.delenv("OPENAI_API_KEY")
        rows = store.AuthStore(tmp_path).get("openai").credentials
        assert [row.payload.auth_value for row in rows] == ["test-install-key"]
        return 0

    monkeypatch.setattr(services, "_backend", lambda: SimpleNamespace(install=install_with_service_environment))
    assert services.install() == 0


def test_launchd_replacement_unloads_keepalive_before_stopping_worker(
    tmp_path: Path, monkeypatch
) -> None:
    from openprogram.operations.worker.services import launchd
    from openprogram.operations.worker import lifecycle

    plist_path = tmp_path / "ai.openprogram.worker.plist"
    plist_path.write_bytes(plistlib.dumps({"Label": launchd.LABEL}))
    events: list[str] = []

    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)
    monkeypatch.setattr(
        launchd,
        "_launchctl",
        lambda *args: (events.append(f"launchctl:{args[0]}") or (0, "")),
    )
    monkeypatch.setattr(lifecycle, "current_worker_pid", lambda: 12345)
    monkeypatch.setattr(
        lifecycle,
        "stop_worker",
        lambda **kwargs: (events.append(f"stop:{kwargs}") or 0),
    )

    assert launchd.install() == 0
    assert events == [
        "launchctl:list",
        "launchctl:unload",
        "stop:{'prefer_service': False}",
        "launchctl:load",
    ]



def test_launchd_replaces_an_unloaded_stale_plist(tmp_path: Path, monkeypatch) -> None:
    from openprogram.operations.worker.services import launchd
    from openprogram.operations.worker import lifecycle

    plist_path = tmp_path / "ai.openprogram.worker.plist"
    plist_path.write_bytes(plistlib.dumps({"Label": launchd.LABEL}))
    events: list[str] = []

    def fake_launchctl(*args: str) -> tuple[int, str]:
        events.append(f"launchctl:{args[0]}")
        if args[0] == "list":
            return 113, f'Could not find service "{launchd.LABEL}"'
        return 0, ""

    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)
    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)
    monkeypatch.setattr(lifecycle, "current_worker_pid", lambda: None)

    assert launchd.install() == 0
    assert events == ["launchctl:list", "launchctl:load"]
    assert plist_path.is_file()



def test_worker_stop_unloads_the_launchd_job_instead_of_signalling_it(
    tmp_path: Path, monkeypatch
) -> None:
    from openprogram.operations.worker import lifecycle, services
    from openprogram.operations.worker.services import launchd

    plist_path = tmp_path / "ai.openprogram.worker.plist"
    plist_path.write_bytes(plistlib.dumps({"Label": launchd.LABEL}))
    events: list[str] = []

    def fake_launchctl(*args: str) -> tuple[int, str]:
        events.append(f"launchctl:{args[0]}")
        return 0, "loaded"

    monkeypatch.setattr(services, "_backend", lambda: launchd)
    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)
    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)
    monkeypatch.setattr(lifecycle, "current_worker_pid", lambda: None)
    monkeypatch.setattr(
        lifecycle.os, "kill", lambda *args: events.append("kill"),
    )

    assert lifecycle.stop_worker() == 0
    assert events == ["launchctl:list", "launchctl:unload"]
    assert plist_path.is_file()



def test_launchd_stop_then_stops_a_worker_still_holding_the_lock(
    tmp_path: Path, monkeypatch
) -> None:
    from openprogram.operations.worker import lifecycle
    from openprogram.operations.worker.services import launchd

    plist_path = tmp_path / "ai.openprogram.worker.plist"
    plist_path.write_bytes(plistlib.dumps({"Label": launchd.LABEL}))
    events: list[str] = []

    def fake_launchctl(*args: str) -> tuple[int, str]:
        events.append(f"launchctl:{args[0]}")
        if args[0] == "list":
            return 113, f'Could not find service "{launchd.LABEL}"'
        return 0, ""

    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)
    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)
    monkeypatch.setattr(lifecycle, "current_worker_pid", lambda: 12345)
    monkeypatch.setattr(
        lifecycle,
        "stop_worker",
        lambda **kwargs: (events.append(f"stop:{kwargs}") or 0),
    )

    assert launchd.stop_if_installed() == 0
    assert events == ["launchctl:list", "stop:{'prefer_service': False}"]



def test_launchd_start_and_restart_reload_through_install(
    tmp_path: Path, monkeypatch
) -> None:
    from openprogram.operations.worker.services import launchd

    plist_path = tmp_path / "ai.openprogram.worker.plist"
    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)
    monkeypatch.setattr(launchd, "install", lambda: 7)

    assert launchd.start_if_installed() is None
    assert launchd.stop_if_installed() is None
    assert launchd.restart_if_installed() is None

    plist_path.write_bytes(plistlib.dumps({"Label": launchd.LABEL}))
    assert launchd.start_if_installed() == 7
    assert launchd.restart_if_installed() == 7



def test_launchd_unload_failure_preserves_the_service_plist(
    tmp_path: Path, monkeypatch
) -> None:
    from openprogram.operations.worker.services import launchd

    plist_path = tmp_path / "ai.openprogram.worker.plist"
    original = plistlib.dumps({"Label": launchd.LABEL})
    plist_path.write_bytes(original)

    def fake_launchctl(*args: str) -> tuple[int, str]:
        if args[0] == "list":
            return 0, "loaded"
        return 5, "synthetic unload failure"

    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)
    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)

    assert launchd.uninstall() == 5
    assert plist_path.read_bytes() == original



def test_launchd_worker_preserves_packaged_python_flags(monkeypatch, tmp_path) -> None:
    import plistlib as _plistlib
    from openprogram.host.system_access import macos_identity
    from openprogram.operations.worker import lifecycle
    from openprogram.operations.worker.services import launchd

    # The import system reads other sys.flags fields while _build_plist
    # imports lazily, so keep every real flag and override only these two.
    flags = SimpleNamespace(**{
        name: getattr(sys.flags, name) for name in dir(sys.flags)
        if not name.startswith("_") and isinstance(getattr(sys.flags, name), (int, bool))
    })
    flags.isolated, flags.dont_write_bytecode = 1, 1
    monkeypatch.setattr(lifecycle.sys, "flags", flags)

    # Headless fallback (no desktop .app bundle): preserves inner python flags verbatim.
    monkeypatch.setattr(macos_identity, "desktop_app_bundle", lambda *a, **kw: None)
    plist = launchd._build_plist()
    assert plist["ProgramArguments"] == [
        sys.executable,
        "-I",
        "-B",
        "-u",
        "-m",
        "openprogram",
        "worker",
        "run",
    ]
    assert "ProcessType" not in plist

    # With a desktop .app bundle present: wraps via ELECTRON_RUN_AS_NODE + AssociatedBundleIdentifiers.
    fake_app = tmp_path / "OpenProgram.app"
    (fake_app / "Contents" / "MacOS").mkdir(parents=True)
    exe = fake_app / "Contents" / "MacOS" / "OpenProgram"
    exe.write_text("")
    (fake_app / "Contents" / "Info.plist").write_bytes(
        _plistlib.dumps({"CFBundleIdentifier": "ai.openprogram.desktop", "CFBundleName": "OpenProgram"})
    )
    monkeypatch.setattr(macos_identity, "desktop_app_bundle", lambda *a, **kw: fake_app)
    wrapped = launchd._build_plist()
    assert wrapped["ProgramArguments"][:2] == [str(exe), "-e"]
    assert wrapped["ProgramArguments"][3:] == ["--", sys.executable, "-I", "-B", "-u", "-m", "openprogram", "worker", "run"]
    assert wrapped["EnvironmentVariables"]["ELECTRON_RUN_AS_NODE"] == "1"
    assert wrapped["EnvironmentVariables"]["OPENPROGRAM_RESPONSIBLE_APP"] == str(fake_app)
    assert wrapped["AssociatedBundleIdentifiers"] == ["ai.openprogram.desktop"]



def test_detached_worker_on_windows_keeps_the_utf8_mode_its_launcher_set() -> None:
    from openprogram.operations.worker.lifecycle import _detached_worker_command

    flags = SimpleNamespace(isolated=1, dont_write_bytecode=1, utf8_mode=1)
    assert _detached_worker_command(flags, windows=True)[1:] == [
        "-I", "-B", "-X", "utf8", "-u", "-m", "openprogram", "worker", "run",
    ]
    # Elsewhere the mode follows the locale, and a service file names no option for it.
    assert "-X" not in _detached_worker_command(flags, windows=False)
    flags.utf8_mode = 0
    assert "-X" not in _detached_worker_command(flags, windows=True)


def test_detached_worker_preserves_packaged_python_flags() -> None:
    from openprogram.operations.worker.lifecycle import _detached_worker_command

    command = _detached_worker_command(
        SimpleNamespace(isolated=1, dont_write_bytecode=1)
    )
    assert command[1:] == [
        "-I",
        "-B",
        "-u",
        "-m",
        "openprogram",
        "worker",
        "run",
    ]



def test_linux_worker_process_probe_treats_zombie_as_stopped(monkeypatch) -> None:
    from openprogram.operations.worker import lifecycle

    monkeypatch.setattr(lifecycle.sys, "platform", "linux")
    monkeypatch.setattr(
        lifecycle.Path,
        "read_text",
        lambda self, **kwargs: "123 (openprogram) Z 1 2 3",
    )
    assert lifecycle._process_alive(123) is False



def test_launchd_named_profile_gets_its_own_job(monkeypatch) -> None:
    from openprogram.operations.worker.services import launchd

    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    default_plist = launchd._plist_path()
    assert launchd._build_plist()["Label"] == launchd.LABEL
    assert "OPENPROGRAM_PROFILE" not in launchd._build_plist()["EnvironmentVariables"]

    monkeypatch.setenv("OPENPROGRAM_PROFILE", "demo")
    plist = launchd._build_plist()
    assert plist["Label"] != launchd.LABEL
    assert launchd._plist_path() != default_plist
    assert launchd._plist_path().name == f"{plist['Label']}.plist"
    assert plist["EnvironmentVariables"]["OPENPROGRAM_PROFILE"] == "demo"


def _managed_runtime(monkeypatch, root: Path):
    from types import SimpleNamespace

    from openprogram.host._platform import runtime_layout

    layout = SimpleNamespace(root=root, launcher=lambda: root / "identity" / "OpenProgram.app" / "Contents" / "MacOS" / "OpenProgram")
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda prefix=None: SimpleNamespace(layout=layout))
    return layout


def test_a_managed_login_job_names_no_version_and_restarts_only_a_crash(tmp_path: Path, monkeypatch) -> None:
    from openprogram.host.system_access import macos_identity
    from openprogram.operations.worker.services import launchd

    monkeypatch.setattr(macos_identity, "desktop_app_bundle", lambda *a, **kw: None)
    root = tmp_path / "runtime"
    layout = _managed_runtime(monkeypatch, root)
    plist_path = tmp_path / "ai.openprogram.worker.plist"
    plist_path.write_bytes(plistlib.dumps({"EnvironmentVariables": {"OPENPROGRAM_APP_PATH": "/Applications/OpenProgram.app/Contents/MacOS"}}))
    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)
    base = root / "bases" / "py3.12-1"
    environ = {
        "PATH": f"{base}/git/bin:{base}/bin:/usr/bin:/bin",
        "PLAYWRIGHT_BROWSERS_PATH": f"{base}/assets/playwright",
        "OPENPROGRAM_IMMUTABLE_RUNTIME": "1",
    }

    job = launchd._build_plist(environ)

    # The launcher picks the version; nothing in the job names one.
    assert job["ProgramArguments"][0] == str(layout.launcher())
    assert job["EnvironmentVariables"]["PATH"] == "/usr/bin:/bin"
    assert "PLAYWRIGHT_BROWSERS_PATH" not in job["EnvironmentVariables"]
    # A refresh that does not know the App keeps the one the job had.
    assert job["EnvironmentVariables"]["OPENPROGRAM_APP_PATH"] == "/Applications/OpenProgram.app/Contents/MacOS"
    assert job["KeepAlive"] == {"SuccessfulExit": False}

    # With the desktop app present, login item still picks the unversioned launcher inside the desktop wrapper.
    fake_app = tmp_path / "OpenProgram.app"
    (fake_app / "Contents" / "MacOS").mkdir(parents=True)
    desktop_exe = fake_app / "Contents" / "MacOS" / "OpenProgram"
    desktop_exe.write_text("")
    (fake_app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "ai.openprogram.desktop", "CFBundleName": "OpenProgram"})
    )
    monkeypatch.setattr(macos_identity, "desktop_app_bundle", lambda *a, **kw: fake_app)
    wrapped = launchd._build_plist(environ)
    assert wrapped["ProgramArguments"][0] == str(desktop_exe)
    assert str(layout.launcher()) in wrapped["ProgramArguments"]
    assert wrapped["AssociatedBundleIdentifiers"] == ["ai.openprogram.desktop"]


def test_the_worker_refreshes_a_stale_login_job_without_starting_another(tmp_path: Path, monkeypatch) -> None:
    from openprogram.operations.worker.services import launchd

    _managed_runtime(monkeypatch, tmp_path / "runtime")
    plist_path = tmp_path / "ai.openprogram.worker.plist"
    plist_path.write_bytes(plistlib.dumps({"Label": launchd.LABEL, "ProgramArguments": ["/gone/python"]}))
    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)
    calls = []

    def fake_launchctl(*args):
        calls.append(args)
        # Loaded, failing, with no process.
        return 0, '{\n\t"LastExitStatus" = 19968;\n\t"Label" = "ai.openprogram.worker";\n};'

    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)

    assert launchd.refresh_login_item() is True
    assert plistlib.loads(plist_path.read_bytes()) == launchd._build_plist()
    # The stale job stops retrying; nothing is loaded, so no second worker starts.
    assert calls == [("list", launchd.LABEL), ("unload", str(plist_path))]

    calls.clear()
    assert launchd.refresh_login_item() is False
    assert calls == []


def test_the_worker_leaves_a_running_login_job_loaded(tmp_path: Path, monkeypatch) -> None:
    from openprogram.operations.worker.services import launchd

    _managed_runtime(monkeypatch, tmp_path / "runtime")
    plist_path = tmp_path / "ai.openprogram.worker.plist"
    plist_path.write_bytes(plistlib.dumps({"Label": launchd.LABEL}))
    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)
    calls = []

    def fake_launchctl(*args):
        calls.append(args)
        return 0, '{\n\t"PID" = 4242;\n\t"Label" = "ai.openprogram.worker";\n};'

    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)

    assert launchd.refresh_login_item() is True
    assert calls == [("list", launchd.LABEL)]


def test_a_command_line_install_writes_no_login_item(tmp_path: Path, monkeypatch) -> None:
    from openprogram.host._platform import runtime_layout
    from openprogram.operations.worker.services import launchd

    monkeypatch.setattr(runtime_layout, "current_runtime", lambda prefix=None: None)
    plist_path = tmp_path / "ai.openprogram.worker.plist"
    monkeypatch.setattr(launchd, "_plist_path", lambda: plist_path)

    assert launchd.refresh_login_item() is False
    assert not plist_path.exists()
