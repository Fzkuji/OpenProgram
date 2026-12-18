"""A release needs a passed update drill of exactly the code it ships."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]
DRILL = "import os, sys\nprint(*sys.argv[1:])\nsys.exit(os.environ.get('BROKEN', '-') in sys.argv)\n"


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
    return subprocess.run([sys.executable, "scripts/release/update-gate.py", action], cwd=repository, capture_output=True, text=True)


def test_passed_drills_let_this_code_out_and_no_other(repository: Path) -> None:
    refused = _gate(repository, "check")
    assert refused.returncode == 1 and "update-gate.py run" in refused.stderr

    ran = _gate(repository, "run")
    assert ran.returncode == 0, ran.stderr
    assert "--from v1.1.0" in ran.stdout and "--from v1.0.10" in ran.stdout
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
