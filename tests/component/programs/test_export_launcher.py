"""The ``run.cmd`` and ``run.sh`` an exported application is started with."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.programs._host.ui import export


def _package(tmp_path: Path) -> Path:
    package = tmp_path / "package"
    (package / "ui").mkdir(parents=True)
    (package / "ui" / "index.html").write_text("<p>hi</p>", encoding="utf-8")
    return package


def _exported(tmp_path, monkeypatch, interpreter: str) -> Path:
    package = _package(tmp_path)
    definition = {"id": "demo", "title": "Demo", "version": "1.0", "ui": {"entry": "ui/index.html"}}
    monkeypatch.setattr(export, "resolve_package", lambda _name: package)
    monkeypatch.setattr(export.catalog, "manifest", lambda _path: definition)
    monkeypatch.setattr(export, "check_exportable", lambda _definition: None)
    monkeypatch.setattr(export.sys, "executable", interpreter)
    return Path(export.export("demo", tmp_path / "out", format="dir", python="reference")["path"])


def test_an_ascii_interpreter_needs_no_code_page(tmp_path, monkeypatch):
    script = (_exported(tmp_path, monkeypatch, r"C:\Python\python.exe") / "run.cmd").read_bytes()
    assert b"chcp" not in script and script.count(b"\n") == script.count(b"\r\n")


def test_the_code_page_is_set_before_a_path_that_needs_it(tmp_path, monkeypatch):
    target = _exported(tmp_path, monkeypatch, "C:\\Users\\张三\\100%\\python.exe")
    lines = (target / "run.cmd").read_text(encoding="utf-8").splitlines()
    interpreter = next(i for i, line in enumerate(lines) if "张三" in line)
    assert "chcp 65001 >nul" in lines[:interpreter]
    assert lines[interpreter] == 'set "console=C:\\Users\\张三\\100%%\\python.exe"'
    assert b"\r" not in (target / "run.sh").read_bytes()


@pytest.mark.skipif(os.name != "nt", reason="runs a batch file")
def test_cmd_starts_an_interpreter_below_a_folder_with_a_chinese_name(tmp_path, monkeypatch):
    folder = tmp_path / "中文 100%"
    folder.mkdir()
    # where.exe answers any arguments; only that it starts matters here.
    interpreter = folder / "python.exe"
    shutil.copy2(Path(os.environ["SystemRoot"]) / "System32" / "where.exe", interpreter)
    target = _exported(tmp_path, monkeypatch, str(interpreter))
    done = subprocess.run([os.environ["COMSPEC"], "/d", "/c", str(target / "run.cmd")],
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    assert b"cannot find the path" not in done.stderr
    assert done.returncode == 2, (done.stdout, done.stderr)  # where.exe: wrong arguments


def test_an_export_made_by_a_windowed_python_names_the_console_one(tmp_path, monkeypatch):
    # The packaged Windows worker runs on pythonw.exe, which cannot print the address --no-open asks for.
    target = _exported(tmp_path, monkeypatch, r"C:\App\python\pythonw.exe")
    lines = (target / "run.cmd").read_text(encoding="utf-8").splitlines()
    assert r'set "console=C:\App\python\python.exe"' in lines and r'set "windowed=C:\App\python\pythonw.exe"' in lines


@pytest.mark.skipif(os.name != "nt" or not Path(sys.executable).with_name("pythonw.exe").is_file(),
                    reason="runs a batch file and pythonw.exe")
def test_a_double_click_leaves_no_console_open(tmp_path, monkeypatch):
    # Stands in for the application's launcher: says which interpreter runs it.
    package = tmp_path / "modules" / "openprogram" / "interfaces" / "standalone"
    package.mkdir(parents=True)
    for folder in (package.parent.parent, package.parent, package):
        (folder / "__init__.py").write_text("", encoding="utf-8")
    said = tmp_path / "said.txt"
    (package / "__main__.py").write_text(
        "import pathlib, sys, time\n"
        "if sys.stdout is None:\n"
        "    time.sleep(3)\n"
        f"    pathlib.Path({str(said)!r}).write_text(sys.executable + '\\n' + '\\n'.join(sys.argv[1:]), encoding='utf-8')\n"
        "else:\n"
        "    print(sys.executable, sys.argv[-1])\n", encoding="utf-8")
    target = _exported(tmp_path, monkeypatch, sys.executable)
    environment = {**os.environ, "PYTHONPATH": str(tmp_path / "modules")}

    def run(*arguments, output=subprocess.PIPE):
        return subprocess.run([os.environ["COMSPEC"], "/d", "/c", str(target / "run.cmd"), *arguments],
                              stdout=output, stderr=output, stdin=subprocess.DEVNULL, timeout=60, env=environment, cwd=tmp_path,
                              text=True, creationflags=subprocess.CREATE_NO_WINDOW)

    printed = run("--no-open")
    assert printed.returncode == 0 and "pythonw.exe" not in printed.stdout and "--no-open" in printed.stdout, printed
    assert not said.exists()

    assert run(output=subprocess.DEVNULL).returncode == 0  # the application would hold a pipe open
    assert not said.exists(), "run.cmd waits for the application"
    deadline = time.monotonic() + 30
    while not said.exists() or not said.read_text(encoding="utf-8"):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    interpreter, *arguments = said.read_text(encoding="utf-8").splitlines()
    assert Path(interpreter).name.lower() == "pythonw.exe"
    assert arguments[:3] == ["launch", "--package", str(target / "app")]


def test_the_settings_come_from_the_openprogram_that_exported(tmp_path, monkeypatch):
    from openprogram.state import paths

    home = tmp_path / "home"
    (home / ".openprogram-dev").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(paths, "get_state_dir", lambda: home / ".openprogram-dev")
    target = _exported(tmp_path, monkeypatch, r"C:\Python\python.exe")
    assert r'set "settings=%USERPROFILE%\.openprogram-dev"' in (target / "run.cmd").read_text(encoding="utf-8")
    assert 'settings="$HOME/.openprogram-dev"' in (target / "run.sh").read_text(encoding="utf-8")


@pytest.mark.skipif(os.name != "nt", reason="runs a batch file")
def test_cmd_passes_the_exporting_state_folder_or_the_default_one(tmp_path, monkeypatch):
    from openprogram.state import paths

    package = tmp_path / "modules" / "openprogram" / "interfaces" / "standalone"
    package.mkdir(parents=True)
    for folder in (package.parent.parent, package.parent, package):
        (folder / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import sys\nprint(ascii(sys.argv[sys.argv.index('--settings-from') + 1]))\n", encoding="utf-8")
    state = tmp_path / "状态 100% & more"
    state.mkdir()
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    target = _exported(tmp_path, monkeypatch, sys.executable)
    environment = {**os.environ, "PYTHONPATH": str(tmp_path / "modules"), "USERPROFILE": str(tmp_path / "home")}

    def settings() -> str:
        done = subprocess.run([os.environ["COMSPEC"], "/d", "/c", str(target / "run.cmd"), "--no-open"],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=60, env=environment,
                              cwd=tmp_path, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        assert done.returncode == 0, done
        return done.stdout.strip()

    assert settings() == ascii(str(state))
    state.rmdir()
    assert settings() == ascii(str(tmp_path / "home" / ".openprogram"))
