from __future__ import annotations

import os
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[4]
INSTALLER = ROOT / "apps" / "desktop" / "build" / "installer.nsh"


def _macro(source: str, name: str) -> str:
    body = source[source.index(f"!macro {name}"):]
    return body[: body.index("!macroend")]


def _hook_command(powershell: str, script: str, arguments: str = "") -> tuple[list[str], dict[str, str]]:
    """The command line the installer runs for `!insertmacro openProgramHook`,
    read from installer.nsh, with NSIS's variables filled in."""
    line = next(row for row in _macro(INSTALLER.read_text(encoding="utf-8"), "openProgramHook").splitlines()
                if "nsExec::ExecToStack" in row)
    flags, command = line.split("powershell.exe\" ", 1)[1].split(' -Command "', 1)
    command = command.rstrip('"`').replace("$$", "$").replace("${ARGUMENTS}", arguments)
    return [powershell, *flags.split(), "-Command", command], {
        "OPENPROGRAM_HOOK": str(ROOT / "apps" / "desktop" / "build" / script),
    }


def test_windows_installer_builds_web_and_tui_and_checks_failures() -> None:
    installer = (ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")

    assert "function Invoke-CheckedNative" in installer
    assert "npm.cmd\" ci --include-workspace-root" in installer
    assert "npm.cmd\" run build --workspace apps/web" in installer
    assert "npm.cmd\" run build --workspace apps/cli" in installer
    assert 'cmd /c "npm install"' not in installer
    assert installer.index("if ($Minimal)") < installer.index(
        'Step "installing web and terminal UI dependencies"'
    )


def test_windows_installer_uses_checkout_virtualenv_by_default() -> None:
    installer = (ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")

    resolve = installer[installer.index("function Resolve-Python") :]
    resolve = resolve[: resolve.index("$PY = Resolve-Python")]
    assert "CONDA_PREFIX" not in resolve
    assert "VIRTUAL_ENV" not in resolve
    assert '$HostRoot\\.venv\\Scripts\\python.exe' in resolve


def test_windows_installer_exposes_the_isolated_cli_on_user_path() -> None:
    installer = (ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")

    assert 'Join-Path $env:LOCALAPPDATA "OpenProgram\\bin"' in installer
    assert 'Join-Path $binDir "openprogram.cmd"' in installer
    assert '"$quotedPython" -P -X utf8 -m openprogram %*' in installer
    assert '$environmentKey.SetValue("Path", $updated, $kind)' in installer
    assert '& $PY -m openprogram programs install $source' in installer


def test_windows_release_installer_replaces_stale_launchers_atomically() -> None:
    installer = (
        ROOT / "scripts" / "release" / "install-release.ps1"
    ).read_text(encoding="utf-8")

    launcher_section = installer[installer.index("$LauncherCmd =") :]
    assert 'set `"OPENPROGRAM_IMMUTABLE_RUNTIME=1`"' in launcher_section
    assert 'Publish-CliLauncher $CmdTemporary $LauncherCmd' in launcher_section
    assert 'Move-Atomic $Source $Target (Join-Path $Directory "openprogram.previous.cmd")' in installer
    assert 'Remove-PowerShellLaunchers $Directory' in installer
    assert 'if (-not (Test-Path -LiteralPath $LauncherCmd' not in launcher_section
    assert "ConvertTo-CmdBatchLiteral $PythonBin" in launcher_section
    assert '"`"$CmdPython`" -I -B -X utf8 -m openprogram %*"' in launcher_section
    assert "powershell.exe -NoLogo" not in launcher_section


def test_packaged_runtime_smoke_detects_managed_release_without_env_marker() -> None:
    smoke = (
        ROOT / "scripts" / "release" / "smoke-packaged-runtime.ps1"
    ).read_text(encoding="utf-8")

    assert "Remove-Item Env:OPENPROGRAM_IMMUTABLE_RUNTIME" in smoke
    assert "detect_install_method() is InstallMethod.MANAGED_RELEASE" in smoke


def test_desktop_upgrade_preparation_is_path_scoped_and_long_path_aware() -> None:
    helper = (
        ROOT / "apps" / "desktop" / "build" / "prepare-upgrade.ps1"
    ).read_text(encoding="utf-8")
    installer = (
        ROOT / "apps" / "desktop" / "build" / "installer.nsh"
    ).read_text(encoding="utf-8")

    assert "OpenProgram.exe" in helper
    assert "resources\\app.asar" in helper
    assert "StartsWith(" in helper
    assert "[StringComparison]::OrdinalIgnoreCase" in helper
    assert "ConvertTo-ExtendedPath" in helper
    assert "[IO.Directory]::EnumerateFileSystemEntries" in helper
    assert "$Entry.Length - $ExtendedRoot.Length) -ge 248" in helper
    assert "[IO.FileAttributes]::ReparsePoint" in helper
    assert "prepare-upgrade.ps1" in installer
    assert "customCheckAppRunning" not in installer


def test_installer_hooks_run_where_script_files_may_not() -> None:
    """A Group Policy execution policy (AllSigned, Restricted) outranks
    -ExecutionPolicy Bypass, so `-File hook.ps1` stopped a fresh install on a
    managed PC with "could not stop its background worker". A fresh install
    runs no hook before installing, and every hook goes through -Command."""
    installer = INSTALLER.read_text(encoding="utf-8")
    code = "\n".join(line for line in installer.splitlines() if not line.lstrip().startswith(";"))

    assert "-File" not in code and "-ExecutionPolicy" not in code
    assert code.count("nsExec::ExecToStack") == 1, "every hook runs through openProgramHook"
    hook = _macro(code, "openProgramHook")
    assert "-Command \"& ([scriptblock]::Create([IO.File]::ReadAllText($$env:OPENPROGRAM_HOOK)))" in hook
    assert "-InstallRoot $$env:OPENPROGRAM_INSTALL_ROOT" in hook
    assert '"OPENPROGRAM_INSTALL_ROOT", "$INSTDIR"' in hook

    init = _macro(code, "customInit")
    gate = init.index('${If} ${FileExists} "$INSTDIR\\OpenProgram.exe"')
    assert gate < init.index('${AndIf} ${FileExists} "$INSTDIR\\resources\\app.asar"') < init.index(
        "openProgramHook prepare-upgrade.ps1") < init.index("Quit") < init.rindex("${EndIf}")
    helper = (ROOT / "apps" / "desktop" / "build" / "prepare-upgrade.ps1").read_text(encoding="utf-8")
    assert '"OpenProgram.exe"' in helper and '"resources\\app.asar"' in helper, "the same proof of an install"
    # Nothing in a hook may depend on being a script file.
    for script in ("prepare-upgrade.ps1", "remove-background.ps1", "runtime-users.ps1"):
        text = (ROOT / "apps" / "desktop" / "build" / script).read_text(encoding="utf-8")
        assert "$PSScriptRoot" not in text and "$MyInvocation" not in text and "$PSCommandPath" not in text


def test_uninstalling_the_app_stops_the_worker_and_its_logon_task_and_keeps_user_data() -> None:
    build = ROOT / "apps" / "desktop" / "build"
    installer = (build / "installer.nsh").read_text(encoding="utf-8")
    helper = (build / "remove-background.ps1").read_text(encoding="utf-8")

    hook = installer[installer.index("!macro customUnInstall"):]
    hook = hook[: hook.index("!macroend")]
    # An upgrade runs the old uninstaller too; that must leave the worker alone.
    assert hook.index("${ifNot} ${isUpdated}") < hook.index("remove-background.ps1")
    assert '!insertmacro openProgramHook remove-background.ps1 ""' in hook
    assert "Quit" not in hook and "Abort" not in hook, "a stuck worker must not block the uninstall"

    assert 'Join-Path $env:USERPROFILE ".openprogram"' in helper
    assert '"bin\\openprogram.cmd"' in helper and "worker stop" in helper
    assert "Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false" in helper
    assert "$Arguments.IndexOf($TaskScript" in helper, "only the task this state directory installed"
    # The one name the worker service gives its task and its launcher.
    from openprogram.operations.worker.services import windows as service

    assert f'$TaskName = "{service.TASK_NAME}"' in helper
    assert f'$TaskScriptName = "{service.SCRIPT_NAME}"' in helper
    # Nothing but the generated task launcher is deleted: no conversation, setting or version.
    removals = [line.strip() for line in helper.splitlines()
                if "Remove-Item" in line and not line.lstrip().startswith("#")]
    assert removals == ["Remove-Item -LiteralPath $TaskScript -Force -ErrorAction SilentlyContinue"]
    assert "-Recurse" not in helper and "[IO.Directory]::Delete" not in helper and "rmdir" not in helper.lower()
    assert '$Process.Name -ne "OpenProgram.exe"' in helper
    # An uninstaller run in place is a program under the install folder, and
    # the helper's parent: it is never among the processes the helper ends.
    listing = helper[helper.index("function Get-BackgroundProcess"):]
    listing = listing[: listing.index("\n}")]
    assert "-not $OwnChain.Contains([int]$Process.ProcessId)" in listing
    chain = helper[helper.index("function Get-OwnProcessChain"):helper.index("function Get-BackgroundProcess")]
    assert "$Current = [int]$PID" in chain and "ParentProcessId" in chain
    assert "$OwnChain = Get-OwnProcessChain" in chain
    assert chain.index("} catch {") < chain.index("$Roots = @($Store)"), (
        "without the chain only the version store is searched"
    )
    # electron-builder's own switch covers the Electron profile only, and stays off.
    package = json.loads((ROOT / "apps" / "desktop" / "package.json").read_text(encoding="utf-8"))
    assert package["build"]["nsis"]["deleteAppDataOnUninstall"] is False


def test_windows_product_runtime_uses_short_python_root_without_bytecode() -> None:
    builder = (
        ROOT / "scripts" / "release" / "build-product-runtime.ps1"
    ).read_text(encoding="utf-8")

    assert '$ShortPythonHome = Join-Path $RuntimeRoot "py"' in builder
    assert 'Move-Item -LiteralPath $PythonHome -Destination $ShortPythonHome' in builder
    assert '-Directory -Filter "__pycache__"' in builder
    assert '$_.Extension -in ".pyc", ".pyo"' in builder
    assert 'Invoke-NativeOutput $PythonBin -I -B' in builder
    assert 'Invoke-Native $PythonBin -I -B $Verifier' in builder


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installer contract")
def test_uninstall_helper_spares_the_uninstaller_that_runs_it_in_place(tmp_path: Path) -> None:
    """`Uninstall OpenProgram.exe /S _?=<folder>` runs from the install folder."""

    install = tmp_path / "OpenProgram"
    install.mkdir()
    (install / "OpenProgram.exe").write_bytes(b"marker")
    state = tmp_path / "state"
    state.mkdir()
    command = shutil.which("cmd.exe")
    powershell = shutil.which("powershell.exe")
    assert command and powershell
    # Stands for the uninstaller: a program in the install folder that starts
    # the helper and waits for it.
    uninstaller = install / "Uninstall OpenProgram.exe"
    shutil.copy2(command, uninstaller)
    hook, env = _hook_command(powershell, "remove-background.ps1", "-StateDir $env:OPENPROGRAM_TEST_STATE")

    done = subprocess.run(
        [str(uninstaller), "/d", "/c", *hook],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
        env={**os.environ, **env, "OPENPROGRAM_INSTALL_ROOT": str(install), "OPENPROGRAM_TEST_STATE": str(state),
             # No script file may run, as under a Group Policy; the hook still does.
             "PSExecutionPolicyPreference": "Restricted"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    output = done.stdout.decode("ascii", "replace") + done.stderr.decode("ascii", "replace")
    assert done.returncode == 0, output
    assert "ended 0 process(es)" in output


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installer contract")
def test_uninstalling_gives_the_connected_apps_their_sign_in_back(tmp_path: Path) -> None:
    """The worker is stopped, then every App on its gateway is disconnected;
    a request that fails is named and does not stop the uninstall."""
    state = tmp_path / "state"
    launcher = state / "runtime" / "bin" / "openprogram.cmd"
    launcher.parent.mkdir(parents=True)
    launcher.write_text('@echo %*>>"%~dp0asked.txt"\r\n@exit /b 3\r\n', encoding="ascii", newline="")
    powershell = shutil.which("powershell.exe")
    assert powershell
    hook, env = _hook_command(powershell, "remove-background.ps1", "-StateDir $env:OPENPROGRAM_TEST_STATE")
    done = subprocess.run(
        hook, capture_output=True, text=True, timeout=120,
        env={**os.environ, **env, "OPENPROGRAM_INSTALL_ROOT": str(tmp_path / "OpenProgram"),
             "OPENPROGRAM_TEST_STATE": str(state), "PSExecutionPolicyPreference": "Restricted"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr or done.stdout
    asked = (launcher.parent / "asked.txt").read_text(encoding="ascii").split("\n")
    assert [line.strip() for line in asked if line.strip()] == ["worker stop", "gateway disconnect-all"]
    assert "'gateway disconnect-all' ended with exit code 3" in done.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installer contract")
def test_desktop_upgrade_helper_stops_embedded_process_and_removes_long_file(
    tmp_path: Path,
) -> None:
    root = tmp_path / "OpenProgram"
    resources = root / "resources"
    resources.mkdir(parents=True)
    (root / "OpenProgram.exe").write_bytes(b"marker")
    (resources / "app.asar").write_bytes(b"marker")

    # Keep every component below NTFS's limit while crossing the legacy
    # MAX_PATH threshold that electron-builder's old-install move expands.
    deep = resources / "runtime"
    index = 0
    while len(str(deep / "legacy.pyc")) < 250:
        deep /= f"legacy-{index:02d}-" + ("x" * 32)
        index += 1
    legacy_file = deep / "legacy.pyc"
    extended_deep = Path("\\\\?\\" + str(deep))
    extended_deep.mkdir(parents=True)
    (extended_deep / legacy_file.name).write_bytes(b"old bytecode")
    assert len(str(legacy_file)) >= 248

    command = shutil.which("cmd.exe")
    powershell = shutil.which("powershell.exe")
    assert command and powershell
    embedded = root / "resources" / "runtime" / "worker.exe"
    shutil.copy2(command, embedded)
    # A cmd builtin blocks on our open stdin pipe without spawning a ping
    # child outside the installation root or exiting naturally on a timer.
    worker = subprocess.Popen(
        [str(embedded), "/d", "/q", "/c", "set /p OPENPROGRAM_UPGRADE_FIXTURE=waiting"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        hook, env = _hook_command(powershell, "prepare-upgrade.ps1")
        completed = subprocess.run(
            hook,
            env={**os.environ, **env, "OPENPROGRAM_INSTALL_ROOT": str(root),
                 # No script file may run, as under a Group Policy; the hook still does.
                 "PSExecutionPolicyPreference": "Restricted"},
            check=False,
            capture_output=True,
            text=True,
            # Allow cold PowerShell/CIM startup on loaded native runners,
            # plus the helper's bounded CIM queries and process-exit window.
            # The fixture waits on stdin, so natural exit cannot pass.
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert completed.returncode == 0, completed.stderr or completed.stdout
        worker.wait(timeout=5)
        assert not os.path.exists("\\\\?\\" + str(legacy_file))
        assert "stopped 1 process(es)" in completed.stdout
        assert "removed 1 legacy long-path file(s)" in completed.stdout
    finally:
        assert worker.stdin is not None
        worker.stdin.close()
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=5)


def test_windows_release_installer_reads_the_architecture_on_old_dotnet() -> None:
    """Windows PowerShell on .NET Framework before 4.7.1 has no
    RuntimeInformation.OSArchitecture; strict mode stopped the installer on
    it ("The property 'OSArchitecture' cannot be found"). The read is guarded
    and falls back to the native processor the environment names."""
    installer = (
        ROOT / "scripts" / "release" / "install-release.ps1"
    ).read_text(encoding="utf-8")

    function = installer[installer.index("function Get-OSArchitecture"):installer.index("$Architecture = Get-OSArchitecture")]
    assert function.index("try {") < function.index("::OSArchitecture") < function.index("} catch {")
    assert "$env:PROCESSOR_ARCHITEW6432" in function
    assert '"AMD64" { return "x64" }' in function
    assert '"ARM64" { return "arm64" }' in function
    assert installer.count("::OSArchitecture") == 1


def test_windows_release_installer_names_a_release_without_windows_packages() -> None:
    """A release built without Windows assets answered with a bare
    "release download failed with HTTP 404"; it says what is missing and
    where the source installation is."""
    installer = (
        ROOT / "scripts" / "release" / "install-release.ps1"
    ).read_text(encoding="utf-8")

    download = installer[installer.index('Download-ReleaseFile "$ReleaseUrl/$ArchiveName" $Archive') - 200:]
    assert '-match "HTTP 404"' in download[:600]
    assert "has no Windows $Arch package" in download[:900]
    assert "install.html#development-checkout" in download[:900]


def test_the_last_uninstall_offers_to_delete_the_version_store_unticked() -> None:
    build = ROOT / "apps" / "desktop" / "build"
    installer = (build / "installer.nsh").read_text(encoding="utf-8")
    helper = (build / "runtime-users.ps1").read_text(encoding="utf-8")

    install = installer[installer.index("!macro customInstall"):]
    install = install[: install.index("!macroend")]
    assert '!insertmacro openProgramHook runtime-users.ps1 "-Action add"' in install

    hook = installer[installer.index("!macro customUnInstall"):]
    hook = hook[: hook.index("!macroend")]
    # Only a real uninstall, after the worker that runs from the store stopped.
    assert hook.index("${ifNot} ${isUpdated}") < hook.index("remove-background.ps1") < hook.index("-Action remove")
    # Default No; a silent uninstall keeps the store.
    assert "MB_YESNO|MB_DEFBUTTON2" in hook and "/SD IDNO IDNO keep_runtime" in hook
    assert hook.index("IDNO keep_runtime") < hook.index("-Action delete") < hook.index("keep_runtime:")
    assert "Quit" not in hook and "Abort" not in hook

    # The helper deletes the store folder and nothing else.
    removals = [line.strip() for line in helper.splitlines()
                if "Remove-Item" in line and not line.lstrip().startswith("#")]
    assert len(removals) == 1 and "Remove-Item -LiteralPath $Store -Recurse" in removals[0]
    assert '$Store = Join-Path ([IO.Path]::GetFullPath($StateDir)) "runtime"' in helper
    assert 'Get-InstallId "app" $InstallRoot' in helper


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installer contract")
def test_hook_exit_codes_reach_the_installer_under_a_restricted_policy(tmp_path: Path) -> None:
    """runtime-users.ps1 answers the uninstaller with exit 10 and the size;
    through -Command that code is still the process's."""
    powershell = shutil.which("powershell.exe")
    assert powershell
    store = tmp_path / "state" / "runtime"
    store.mkdir(parents=True)
    (store / "blob").write_bytes(b"x" * 1024)
    hook, env = _hook_command(powershell, "runtime-users.ps1", "-Action remove -StateDir $env:OPENPROGRAM_TEST_STATE")
    done = subprocess.run(
        hook, capture_output=True, text=True, timeout=120,
        env={**os.environ, **env, "OPENPROGRAM_INSTALL_ROOT": str(tmp_path / "OpenProgram"),
             "OPENPROGRAM_TEST_STATE": str(tmp_path / "state"), "PSExecutionPolicyPreference": "Restricted"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 10, done.stderr or done.stdout
    assert done.stdout == "0"


def test_the_users_data_goes_only_after_two_questions_that_name_its_folder() -> None:
    hook = _macro(INSTALLER.read_text(encoding="utf-8"), "customUnInstall")
    keeps, _, deletes, _ = (line.strip() for line in hook.splitlines() if "IDYES keep_data" in line or "IDNO keep_data" in line)
    # Enter keeps the data in both, and so does a silent uninstall.
    assert "MB_DEFBUTTON" not in keeps and keeps.endswith("/SD IDYES IDYES keep_data") and "Yes keeps it" in keeps
    assert "MB_YESNO|MB_DEFBUTTON2" in deletes and deletes.endswith("/SD IDNO IDNO keep_data")
    for question in (keeps, deletes):
        assert r"$PROFILE\.openprogram" in question and len(question.split('"')[1]) + 2 * 260 < 1024
    for data in ("conversations", "Memory", "settings", "credentials", "backups"):
        assert data in keeps, data
    order = [hook.index(part) for part in ("${ifNot} ${isUpdated}", "StrCpy $2 $0", "another OpenProgram install uses it",
                                           keeps, deletes, "-Action delete-data", "keep_data:")]
    assert order == sorted(order)


def test_every_question_of_the_uninstaller_is_asked_in_chinese_too() -> None:
    hook = _macro(INSTALLER.read_text(encoding="utf-8"), "customUnInstall")
    boxes = [line.strip() for line in hook.splitlines() if line.strip().startswith("MessageBox")]
    english, chinese = boxes[::2], boxes[1::2]
    assert len(english) == len(chinese) >= 5
    for one, other in zip(english, chinese):
        # The same buttons, default, silent answer and label, and the same folders.
        before, said, after = one.split('"')
        assert [before, after] == other.split('"')[::2] and said.isascii()
        text = other.split('"')[1]
        assert any("\u4e00" <= char <= "\u9fff" for char in text) and len(text) + 2 * 260 < 1024
        for part in (r"$PROFILE\.openprogram", r"$APPDATA\openprogram-desktop", "$1"):
            assert (part in said) == (part in text)
    maker = ROOT / "node_modules" / "app-builder-lib" / "out" / "targets" / "nsis" / "NsisTarget.js"
    if maker.is_file():
        assert '"-INPUTCHARSET", "UTF8"' in maker.read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installer contract")
@pytest.mark.parametrize("record, code, said", [
    ('{"claude_desktop": {"files": {}}, "~takeout": {}, "hermes#bots": {"x": 1}}', 3, "claude_desktop"),
    ("{broken", 3, "harness-stash.json"), ('{"~takeout": {}, "hermes#bots": {"x": 1}}', 0, ""), ("{}", 0, ""),
])
def test_the_data_stays_while_it_holds_what_connected_apps_had_before(tmp_path: Path, record, code, said) -> None:
    from openprogram.models.gateway import stash

    powershell = shutil.which("powershell.exe")
    assert powershell
    state = tmp_path / ".openprogram"
    (state / "gateway").mkdir(parents=True)
    (state / "gateway" / stash.NAME).write_text(record, encoding="utf-8")
    hook, env = _hook_command(powershell, "runtime-users.ps1", "-Action delete-data -StateDir $env:OPENPROGRAM_TEST_STATE")
    done = subprocess.run(hook, capture_output=True, text=True, timeout=120,
                          env={**os.environ, **env, "OPENPROGRAM_INSTALL_ROOT": str(tmp_path / "App"),
                               "OPENPROGRAM_TEST_STATE": str(state)},
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == code, done.stderr or done.stdout
    assert state.exists() == bool(code) and said in done.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installer contract")
def test_deleting_the_data_enters_no_junction_and_reaches_long_paths(tmp_path: Path) -> None:
    powershell = shutil.which("powershell.exe")
    assert powershell
    state = tmp_path / "with space & 100% [x]" / ".openprogram"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mine.txt").write_text("mine", encoding="utf-8")
    deep = "\\\\?\\" + str(state / ("d" * 80) / ("e" * 80) / ("f" * 80))
    os.makedirs(deep)
    with open(deep + "\\file.txt", "w", encoding="utf-8") as file:
        file.write("x")
    os.chmod(deep + "\\file.txt", 0o444)
    import _winapi
    _winapi.CreateJunction(str(outside), str(state / "link"))
    hook, env = _hook_command(powershell, "runtime-users.ps1", "-Action delete-data -StateDir $env:OPENPROGRAM_TEST_STATE")
    environment = {**os.environ, **env, "OPENPROGRAM_INSTALL_ROOT": str(tmp_path / "App"),
                   "OPENPROGRAM_TEST_STATE": str(state)}
    done = subprocess.run(hook, capture_output=True, text=True, timeout=120, env=environment,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr or done.stdout
    assert not state.exists() and (outside / "mine.txt").read_text(encoding="utf-8") == "mine"


def test_uninstalling_removes_the_link_scheme_of_this_install_only() -> None:
    hook = _macro(INSTALLER.read_text(encoding="utf-8"), "customUnInstall")
    read = hook.index(r'ReadRegStr $0 HKCU "Software\Classes\openprogram\shell\open\command" ""')
    own = hook.index('${if} $1 == "$INSTDIR\\"')
    delete = hook.index(r'DeleteRegKey HKCU "Software\Classes\openprogram"')
    # Not when an upgrade replaces the App, and only for a command in this folder.
    assert hook.index("${ifNot} ${isUpdated}") < read < own < delete < hook.index("${endif}", own)
    assert hook.count("DeleteRegKey") == 1


def test_the_explorer_menu_entries_are_the_users_and_go_with_this_install() -> None:
    source = INSTALLER.read_text(encoding="utf-8")
    entry = _macro(source, "openProgramMenuEntry")
    # Paths with spaces stay one argument, and nothing is written for the whole computer.
    assert """'"$INSTDIR\\OpenProgram.exe" "--open-path=${PATH}"'""" in entry
    assert "HKLM" not in source and "SHCTX" not in source and "SHELL_CONTEXT" not in source

    added = [line.split('"')[1] for line in _macro(source, "customInstall").splitlines()
             if "!insertmacro openProgramMenuEntry" in line]
    assert added == [rf"Software\Classes\{kind}\shell\OpenProgram"
                     for kind in ("*", "Directory", r"Directory\Background", "Drive")]
    hook = _macro(source, "customUnInstall")
    removed = [line.split('"')[1] for line in hook.splitlines() if "!insertmacro openProgramForgetMenuEntry" in line]
    assert removed == added
    assert hook.index("${ifNot} ${isUpdated}") < hook.index("openProgramForgetMenuEntry") < hook.index("openProgramForgetSignIn")

    for name, deletion in (("openProgramForgetMenuEntry", 'DeleteRegKey HKCU "${KEY}"'),
                           ("openProgramForgetSignIn", "DeleteRegValue HKCU")):
        body = _macro(source, name)
        assert body.index("openProgramCommandFolder") < body.index('${if} $1 == "$INSTDIR\\"') < body.index(deletion)


def test_uninstalling_offers_to_delete_the_apps_own_data_with_no_as_the_default() -> None:
    hook = _macro(INSTALLER.read_text(encoding="utf-8"), "customUnInstall")
    package = json.loads((ROOT / "apps" / "desktop" / "package.json").read_text(encoding="utf-8"))
    # Electron names the folder after the package.
    folder = f"$APPDATA\\{package['name']}"
    question = next(line for line in hook.splitlines() if "MessageBox" in line and folder in line)
    assert "MB_YESNO|MB_DEFBUTTON2" in question and question.endswith("/SD IDNO IDNO keep_app_data")
    delete = hook.index(f'RMDir /r "{folder}"')
    assert hook.index("${ifNot} ${isUpdated}") < hook.index(question) < delete < hook.index("keep_app_data:")
    assert hook.count("RMDir") == 1
    # In an install for all users $APPDATA is ProgramData until the context changes.
    assert hook.index("SetShellVarContext current") < hook.index(folder)
    assert delete < hook.index("SetShellVarContext all")


def test_the_question_about_the_apps_own_data_names_what_only_that_folder_holds() -> None:
    hook = _macro(INSTALLER.read_text(encoding="utf-8"), "customUnInstall")
    question = next(line for line in hook.splitlines() if "MessageBox" in line and "$APPDATA" in line)
    page = (ROOT / "docs" / "install" / "install.html").read_text(encoding="utf-8")
    row = next(line for line in page.splitlines() if r"%APPDATA%\openprogram-desktop" in line)
    for text in (question, row):
        for data in ("unsaved file edits", "unsent messages", "bookmarks", "appearance",
                     "browsing history", "sign-ins", "the same folder"):
            assert data in text, data
    # The App's preferences are in that folder; the settings kept are those of ~/.openprogram.
    kept = question.split(r"$\r$\n")[-1]
    assert r"provider settings and credentials in $PROFILE\.openprogram are a separate question" in kept
    # NSIS cuts a string at 1024 characters, and $APPDATA and $PROFILE are up to 260 each.
    assert len(question.split('"')[1]) + 2 * 260 < 1024
