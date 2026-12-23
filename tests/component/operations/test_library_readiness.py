"""What a new base's libraries cost the first time is paid once, outside the Worker."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from openprogram.operations.worker import library_readiness
from openprogram.operations.worker.library_readiness import BYTECODE, NATIVE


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
    monkeypatch.setattr(library_readiness, "library_root", lambda: root)
    return root


def _compiled(directory):
    return sorted(path.name.split(".")[0] for path in (directory / "__pycache__").glob("*.pyc"))


def test_a_runtime_that_writes_its_own_bytecode_is_left_alone(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)

    def never(*_args, **_kwargs):
        raise AssertionError("nothing should be started")

    assert library_readiness.run_once(BYTECODE, run=never, dont_write=False) == "not_needed"
    assert not (root / "__pycache__").exists()


def test_the_libraries_are_compiled_once_and_the_sealed_package_is_not(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)

    assert library_readiness.run_once(BYTECODE, dont_write=True) == "done"

    packages = root / "site-packages"
    assert _compiled(root) == ["module"]
    assert _compiled(packages / "pkg") == ["__init__"]
    # A file that does not compile is skipped; the rest is still written.
    assert "broken" not in _compiled(packages)
    assert not (packages / "openprogram" / "__pycache__").exists()
    assert not (packages / "pkg" / "tests" / "__pycache__").exists()
    assert json.loads(library_readiness.record_path(root, BYTECODE).read_text())["root"] == str(root)

    def never(*_args, **_kwargs):
        raise AssertionError("a finished base is not compiled again")

    assert library_readiness.run_once(BYTECODE, run=never, dont_write=True) == "done_before"


def test_the_written_bytecode_is_what_an_import_with_dash_b_loads(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)
    library_readiness.run_once(BYTECODE, dont_write=True)
    probe = "import sys, pkg; print(pkg.__cached__ is not None and pkg.__spec__.cached.endswith('.pyc'))"
    shown = subprocess.run(
        [sys.executable, "-I", "-B", "-c", f"import sys; sys.path.insert(0, {str(root / 'site-packages')!r}); {probe}"],
        capture_output=True, text=True, check=True,
    )
    assert shown.stdout.strip() == "True"


def test_a_change_to_the_installed_packages_compiles_again(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)
    library_readiness.run_once(BYTECODE, dont_write=True)
    monkeypatch.setattr(library_readiness, "fingerprint", lambda _root: {"root": str(root), "python": "other", "packages": 0})

    assert not library_readiness.is_done(root, BYTECODE)


def _installed(root, *names):
    for name in names:
        (root / "site-packages" / f"{name}.dist-info").mkdir()


def test_a_deployment_of_the_product_alone_repeats_nothing(tmp_path, monkeypatch):
    """Installing ``openprogram`` changes the folder's time; no library changed."""
    root = _library(tmp_path, monkeypatch)
    _installed(root, "fastapi-1.0", "openprogram-1.0")
    before = library_readiness.fingerprint(root)
    (root / "site-packages" / "openprogram-1.0.dist-info").rmdir()
    _installed(root, "openprogram-1.1")
    os.utime(root / "site-packages", (1, 1))

    assert library_readiness.fingerprint(root) == before


def test_another_library_version_is_another_base(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)
    _installed(root, "fastapi-1.0")
    before = library_readiness.fingerprint(root)
    (root / "site-packages" / "fastapi-1.0.dist-info").rename(root / "site-packages" / "fastapi-1.1.dist-info")

    assert library_readiness.fingerprint(root) != before


def test_a_compile_that_runs_too_long_is_stopped_and_not_recorded(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)

    class Stuck:
        pid = 0
        killed = False

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("compileall", timeout)

        def kill(self):
            self.killed = True

    stuck = Stuck()
    monkeypatch.setattr(library_readiness, "lower_priority", lambda *_args: None)

    assert library_readiness.run_once(BYTECODE, run=lambda *_a, **_k: stuck, dont_write=True) == "timed_out"
    assert stuck.killed
    assert not library_readiness.is_done(root, BYTECODE)


def test_the_compile_writes_bytecode_and_uses_one_core(tmp_path):
    command = library_readiness.command(tmp_path, BYTECODE)
    assert "-B" not in command
    assert command[:4] == [sys.executable, "-I", "-m", "compileall"]
    assert command[command.index("-j") + 1] == "1"
    assert command[-1] == str(tmp_path)


def test_each_step_is_recorded_on_its_own(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)
    started = []

    class Loaded:
        pid = 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(library_readiness, "lower_priority", lambda *_args: None)
    run = lambda command, **_options: started.append(command) or Loaded()  # noqa: E731

    assert library_readiness.run_once(NATIVE, run=run, dont_write=True) == "done"
    assert library_readiness.is_done(root, NATIVE) and not library_readiness.is_done(root, BYTECODE)
    assert library_readiness.run_once(NATIVE, run=run, dont_write=True) == "done_before"
    assert len(started) == 1 and "openprogram.interfaces.server.prewarm" in started[0]


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0, reason="needs a folder it cannot write")
def test_an_install_that_cannot_be_written_is_not_tried_at_every_start(tmp_path, monkeypatch):
    root = _library(tmp_path, monkeypatch)
    root.chmod(0o555)
    try:
        assert library_readiness.run_once(BYTECODE, run=lambda *_a, **_k: pytest.fail("started"), dont_write=True) == "read_only"
    finally:
        root.chmod(0o755)


def test_windows_creationflags_use_idle_priority():
    flags = library_readiness.low_priority_creation_flags(idle=True)
    expected_idle = getattr(subprocess, "IDLE_PRIORITY_CLASS", 0x00000040)
    assert flags & expected_idle == expected_idle
