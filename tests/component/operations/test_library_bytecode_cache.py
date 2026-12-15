"""The installed libraries are compiled once per base, on this computer."""
from __future__ import annotations

import json
import subprocess
import sys

from openprogram.operations.worker import bytecode_cache


def _library(tmp_path, monkeypatch):
    root = tmp_path / "lib"
    (root / "site-packages" / "pkg").mkdir(parents=True)
    (root / "site-packages" / "pkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "site-packages" / "pkg" / "tests").mkdir()
    (root / "site-packages" / "pkg" / "tests" / "test_it.py").write_text("x = 1\n", encoding="utf-8")
    (root / "site-packages" / "openprogram").mkdir()
    (root / "site-packages" / "openprogram" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    (root / "site-packages" / "broken.py").write_text("def (:\n", encoding="utf-8")
    (root / "module.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(bytecode_cache, "library_root", lambda: root)
    return root


def _compiled(directory):
    return sorted(path.name.split(".")[0] for path in (directory / "__pycache__").glob("*.pyc"))


def test_a_runtime_that_writes_its_own_bytecode_is_left_alone(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)

    def never(*_args, **_kwargs):
        raise AssertionError("nothing should be started")

    assert bytecode_cache.compile_once(tmp_path / "state", run=never, dont_write=False) == "not_needed"
    assert not (root / "__pycache__").exists()


def test_the_libraries_are_compiled_once_and_the_sealed_package_is_not(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)
    state = tmp_path / "state"

    assert bytecode_cache.compile_once(state, dont_write=True) == "compiled"

    packages = root / "site-packages"
    assert _compiled(root) == ["module"]
    assert _compiled(packages / "pkg") == ["__init__"]
    # A file that does not compile is skipped; the rest is still written.
    assert "broken" not in _compiled(packages)
    assert not (packages / "openprogram" / "__pycache__").exists()
    assert not (packages / "pkg" / "tests" / "__pycache__").exists()
    assert json.loads((state / bytecode_cache.MARKER_NAME).read_text())["root"] == str(root)

    def never(*_args, **_kwargs):
        raise AssertionError("a finished base is not compiled again")

    assert bytecode_cache.compile_once(state, run=never, dont_write=True) == "done_before"


def test_the_written_bytecode_is_what_an_import_with_dash_b_loads(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)
    bytecode_cache.compile_once(tmp_path / "state", dont_write=True)
    probe = "import sys, pkg; print(pkg.__cached__ is not None and pkg.__spec__.cached.endswith('.pyc'))"
    shown = subprocess.run(
        [sys.executable, "-I", "-B", "-c", f"import sys; sys.path.insert(0, {str(root / 'site-packages')!r}); {probe}"],
        capture_output=True, text=True, check=True,
    )
    assert shown.stdout.strip() == "True"


def test_a_change_to_the_installed_packages_compiles_again(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)
    state = tmp_path / "state"
    bytecode_cache.compile_once(state, dont_write=True)
    monkeypatch.setattr(bytecode_cache, "fingerprint", lambda _root: {"root": str(root), "python": "other", "packages": 0})

    assert not bytecode_cache.is_done(state, root)


def test_a_compile_that_runs_too_long_is_stopped_and_not_recorded(tmp_path, monkeypatch):
    _library(tmp_path, monkeypatch)
    state = tmp_path / "state"

    class Stuck:
        pid = 0
        killed = False

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("compileall", timeout)

        def kill(self):
            self.killed = True

    stuck = Stuck()
    monkeypatch.setattr(bytecode_cache, "_lower_priority", lambda _process: None)

    assert bytecode_cache.compile_once(state, run=lambda *_a, **_k: stuck, dont_write=True) == "timed_out"
    assert stuck.killed
    assert not (state / bytecode_cache.MARKER_NAME).exists()


def test_the_command_writes_bytecode_and_uses_one_core(tmp_path):
    command = bytecode_cache.command(tmp_path, "python")
    assert "-B" not in command
    assert command[:4] == ["python", "-I", "-m", "compileall"]
    assert command[command.index("-j") + 1] == "1"
    assert command[-1] == str(tmp_path)


def test_windows_creationflags_use_idle_priority():
    flags = bytecode_cache._windows_creationflags()
    expected_idle = getattr(subprocess, "IDLE_PRIORITY_CLASS", 0x00000040)
    assert flags & expected_idle == expected_idle
