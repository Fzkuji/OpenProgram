"""A release needs a passed update drill of exactly the code it ships."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[4]
# Stands in for the drill: one that fails keeps an installation, and what it collected about the failure.
DRILL = """import os, pathlib, sys
print(*sys.argv[1:])
failed = os.environ.get('BROKEN', '-') in sys.argv
if failed and '--root' in sys.argv:
    root = pathlib.Path(sys.argv[sys.argv.index('--root') + 1])
    for name in ('failed-nothing-broken/runtime/recovery.log', 'failed-nothing-broken/worker.log', 'home/python', 'built'):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text('text')
    (root / 'home').chmod(0o555)
sys.exit(failed)
"""


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, value in {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_AUTHOR_NAME": "test",
                        "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "test",
                        "GIT_COMMITTER_EMAIL": "t@example.invalid"}.items():
        monkeypatch.setenv(name, value)
    repository = tmp_path / "repository"
    (repository / "scripts/release").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts/release/update-gate.py", repository / "scripts/release")
    _git(repository, "init", "--quiet", "-b", "dev")
    for version in ("1.0.9", "1.0.10", "1.1.0"):
        _commit(repository, {"pyproject.toml": f'version = "{version}"\n', "openprogram/a.py": "a = 1\n",
                             "scripts/testing/update_drill.py": DRILL})
        _git(repository, "tag", f"v{version}")
    _commit(repository, {"pyproject.toml": 'version = "1.1.1"\n'})
    return repository


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)


def _commit(repository: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repository / name).parent.mkdir(parents=True, exist_ok=True)
        (repository / name).write_text(text)
    _git(repository, "add", ".")
    _git(repository, "commit", "--quiet", "-m", "change")


def _gate(repository: Path, action: str) -> subprocess.CompletedProcess:
    temporary = repository.parent / "temporary"
    temporary.mkdir(exist_ok=True)
    return subprocess.run([sys.executable, "scripts/release/update-gate.py", action], cwd=repository, capture_output=True, text=True,
                          env={**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(temporary))})


def test_passed_drills_let_this_code_out_and_no_other(repository: Path) -> None:
    refused = _gate(repository, "check")
    assert refused.returncode == 1 and "update-gate.py run" in refused.stderr

    ran = _gate(repository, "run")
    assert ran.returncode == 0, ran.stderr
    assert "--from v1.1.0" in ran.stdout and "--from v1.0.10" in ran.stdout
    calls = [line for line in ran.stdout.splitlines() if line.startswith("--runtime ")]
    assert [call.split()[2:] for call in calls[:2]] == [["--from", tag, "--build-only"] for tag in ("v1.1.0", "v1.0.10")]
    assert not any("--build-only" in call for call in calls[2:])
    assert len({call.split()[1] for call in calls}) == 1, "every drill updates to the runtime that was built first"
    assert _gate(repository, "check").returncode == 0

    _commit(repository, {"docs/a.html": "text", ".github/release-notes/v1.1.1.md": "notes"})
    assert _gate(repository, "check").returncode == 0, "what does not ship may still change"
    _commit(repository, {"openprogram/a.py": "a = 2\n"})
    assert _gate(repository, "check").returncode == 1


def test_one_failed_drill_lets_nothing_out(repository: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROKEN", "pages")
    ran = _gate(repository, "run")
    assert ran.returncode == 1 and "failed: new pages" in ran.stderr
    assert _gate(repository, "check").returncode == 1


def test_a_run_leaves_nothing_or_its_logs(repository: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    temporary = repository.parent / "temporary"
    assert _gate(repository, "run").returncode == 0
    assert list(temporary.iterdir()) == []

    monkeypatch.setenv("BROKEN", "pages")
    ran = _gate(repository, "run")
    [kept] = temporary.iterdir()
    assert f"the logs are kept for a day in {kept.resolve()}" in ran.stderr.replace(str(kept), str(kept.resolve()))
    assert (kept / "new-pages.log").exists()
    assert {path.suffix for path in kept.iterdir() if path.is_file()} == {".log", ".lock"}
    assert sorted(path.relative_to(kept).as_posix() for path in kept.glob("*/**/*") if path.is_file()) == [
        "new-pages/failed-nothing-broken/runtime/recovery.log", "new-pages/failed-nothing-broken/worker.log"]


def test_what_killed_runs_left_goes_and_a_running_one_stays(tmp_path: Path) -> None:
    fcntl = pytest.importorskip("fcntl")
    gate = _module(ROOT / "scripts/release/update-gate.py")

    def folder(name: str, days: float = 0, lock: bool = True) -> Path:
        root = tmp_path / name
        (root / "runtime/bin").mkdir(parents=True)
        (root / "runtime/bin/python").write_text("binary")
        (root / "runtime/bin").chmod(0o555)
        (root / "a.log").write_text("log")
        if lock:
            (root / gate.LOCK).touch()
        os.utime(root, (time.time() - days * 86400,) * 2)
        return root

    killed, old = folder(gate.PREFIX + "killed"), folder(gate.PREFIX + "old", days=2)
    without_lock, begins = (folder(gate.PREFIX + name, days, lock=False) for name, days in (("before", 2), ("begins", 0)))
    runs, other = folder(gate.PREFIX + "runs", days=2), folder("somebody-elses", days=2)
    with open(runs / gate.LOCK, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        gate.remove_ended_runs(tmp_path)
    assert sorted(path.name for path in killed.iterdir()) == ["a.log", gate.LOCK]
    assert not old.exists() and not without_lock.exists()
    for whole in (begins, runs, other):
        assert (whole / "runtime/bin/python").exists()


def test_every_fault_the_drill_knows_is_tried_before_a_release() -> None:
    drill, gate = (_module(ROOT / path) for path in ("scripts/testing/update_drill.py", "scripts/release/update-gate.py"))
    tried = [arguments[index + 1] for arguments in gate.DRILLS.values()
             for index, part in enumerate(arguments) if part == "--fault"]
    assert set(drill.FAULTS) <= set(tried)
    changes = [arguments[arguments.index("--change") + 1] for arguments in gate.DRILLS.values() if "--change" in arguments]
    assert set(drill.CHANGES) <= set(changes)


def _module(path: Path):
    specification = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def test_both_installed_releases_keep_the_next_update_possible() -> None:
    gate = _module(ROOT / "scripts/release/update-gate.py")
    for source in ("{release}", "{before}"):
        assert any(source in args and "held-queue" in args for args in gate.DRILLS.values())


def test_nothing_is_tried_without_a_runtime(repository: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROKEN", "--build-only")
    ran = _gate(repository, "run")
    assert ran.returncode == 1 and "nothing was tried" in ran.stderr
    assert "--root" not in ran.stdout and ran.stdout.count("--build-only") == 1
