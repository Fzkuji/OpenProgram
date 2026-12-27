"""Component tests for staged_checks.py, pre-commit wiring, and repo_doctor.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def synthetic_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    # It would put this checkout's own scripts before the copied ones.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--quiet", "-b", "dev", str(repo)], check=True)

    for rel in (
        "pyproject.toml",
        "scripts/checks/__init__.py",
        "scripts/checks/staged_checks.py",
        "scripts/git-hooks/pre-commit",
        "scripts/git-hooks/commit-msg",
        "scripts/git-hooks/pre-push",
        "scripts/git-hooks/post-merge",
        "scripts/git-hooks/install.sh",
        "tests/contracts/repository/test_test_layout.py",
        "tests/support/repository.py",
        "tests/support/unit_runtime.py",
    ):
        src = ROOT / rel
        if src.is_file():
            dst = repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    _write(repo / ".gitignore", ".venv/\n__pycache__/\n")
    _write(repo / "openprogram/__init__.py", '"""Pkg."""\n')
    assert _git(repo, "add", ".").returncode == 0
    assert _git(repo, "commit", "--quiet", "-m", "init").returncode == 0

    venv_py = repo / ".venv/bin/python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    venv_py.chmod(0o755)
    subprocess.run(["sh", str(repo / "scripts/git-hooks/install.sh")], cwd=repo, check=True)
    return repo


def _run_staged_checks(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "scripts.checks.staged_checks", *args],
        cwd=repo,
        capture_output=True,
        text=True,
    )


def test_staged_ruff_blocks_staged_s110_and_ignores_unstaged_dirty_file(synthetic_repo: Path) -> None:
    # Unstaged dirty file with S110 must not block another commit.
    _write(
        synthetic_repo / "openprogram/theirs.py",
        "def f():\n    try:\n        return 1\n    except Exception:\n        pass\n",
    )
    _write(synthetic_repo / "openprogram/clean.py", "def ok() -> int:\n    return 1\n")
    assert _git(synthetic_repo, "add", "openprogram/clean.py").returncode == 0

    ok_res = _run_staged_checks(synthetic_repo, "--ruff")
    assert ok_res.returncode == 0, ok_res.stderr

    # Now stage a violation and confirm it is refused.
    _write(
        synthetic_repo / "openprogram/bad.py",
        "def g():\n    try:\n        return 1\n    except Exception:\n        pass\n",
    )
    assert _git(synthetic_repo, "add", "openprogram/bad.py").returncode == 0

    bad_res = _run_staged_checks(synthetic_repo, "--ruff")
    assert bad_res.returncode == 1
    assert "S110" in bad_res.stderr
    assert str(Path("openprogram/bad.py")) in bad_res.stderr


def test_staged_secrets_blocks_tokens_redacts_output_and_allows_aws_example(synthetic_repo: Path) -> None:
    fake_aws_example = "AKIA" + "IOSFODNN7EXAMPLE"
    _write(synthetic_repo / "openprogram/docs_sample.py", f'EXAMPLE_KEY = "{fake_aws_example}"\n')
    assert _git(synthetic_repo, "add", "openprogram/docs_sample.py").returncode == 0
    assert _run_staged_checks(synthetic_repo, "--secrets").returncode == 0

    fake_ghp = "ghp_" + ("aB3dE5fG7h" * 3) + "123456"
    assert len(fake_ghp) == 40
    _write(synthetic_repo / "openprogram/leak.py", f'TOKEN = "{fake_ghp}"\n')
    assert _git(synthetic_repo, "add", "openprogram/leak.py").returncode == 0

    res = _run_staged_checks(synthetic_repo, "--secrets")
    assert res.returncode == 1
    assert "openprogram/leak.py" in res.stderr
    assert fake_ghp not in res.stderr  # redacted

    pem_header = "-----BEGIN " + "PRIVATE KEY-----"
    _write(synthetic_repo / "openprogram/leak.py", f"{pem_header}\n")
    assert _git(synthetic_repo, "add", "openprogram/leak.py").returncode == 0
    pem_res = _run_staged_checks(synthetic_repo, "--secrets")
    assert pem_res.returncode == 1
    assert "[PRIVATE KEY HEADER]" in pem_res.stderr


def test_staged_unit_layout_blocks_component_deps_and_allows_pure_unit(synthetic_repo: Path) -> None:
    _write(
        synthetic_repo / "tests/unit/demo/test_pure.py",
        "def test_ok():\n    assert 1 + 1 == 2\n",
    )
    assert _git(synthetic_repo, "add", "tests/unit/demo/test_pure.py").returncode == 0
    assert _run_staged_checks(synthetic_repo, "--unit-layout").returncode == 0

    _write(
        synthetic_repo / "tests/unit/demo/test_bad.py",
        "import subprocess\n\ndef test_sub():\n    assert subprocess is not None\n",
    )
    assert _git(synthetic_repo, "add", "tests/unit/demo/test_bad.py").returncode == 0
    bad_res = _run_staged_checks(synthetic_repo, "--unit-layout")
    assert bad_res.returncode == 1
    assert "subprocess" in bad_res.stderr
    assert "tests/unit/demo/test_bad.py" in bad_res.stderr


def test_pre_commit_hook_enforces_staged_checks_end_to_end(synthetic_repo: Path) -> None:
    _write(synthetic_repo / "openprogram/good.py", "def x() -> int:\n    return 2\n")
    assert _git(synthetic_repo, "add", "openprogram/good.py").returncode == 0
    clean = _git(synthetic_repo, "commit", "--quiet", "-m", "good")
    assert clean.returncode == 0, clean.stderr

    _write(
        synthetic_repo / "openprogram/bad_ruff.py",
        "def bad():\n    try:\n        return 1\n    except Exception:\n        pass\n",
    )
    assert _git(synthetic_repo, "add", "openprogram/bad_ruff.py").returncode == 0
    refused_ruff = _git(synthetic_repo, "commit", "--quiet", "-m", "bad ruff")
    assert refused_ruff.returncode != 0
    assert "S110" in refused_ruff.stderr
    assert _git(synthetic_repo, "reset", "--quiet", "HEAD", "--", "openprogram/bad_ruff.py").returncode == 0

    _write(
        synthetic_repo / "tests/unit/demo/test_tc.py",
        "from fastapi.testclient import TestClient\n\ndef test_tc():\n    assert TestClient\n",
    )
    assert _git(synthetic_repo, "add", "tests/unit/demo/test_tc.py").returncode == 0
    refused = _git(synthetic_repo, "commit", "--quiet", "-m", "bad unit")
    assert refused.returncode != 0
    assert "TestClient" in refused.stderr


# The command runs the repository contracts itself: about 100 s on an idle
# machine, so the general limit of 120 s would judge the load, not the result.
@pytest.mark.timeout(900)
def test_repo_doctor_rechecks_changed_and_removed_unit_files(synthetic_repo: Path, monkeypatch) -> None:
    from scripts.checks import repo_doctor
    from scripts.testing import file_facts

    monkeypatch.setattr(file_facts, "cache_folder", lambda: synthetic_repo / ".facts")
    rel = "tests/unit/demo/test_probe.py"
    probe = synthetic_repo / rel
    _write(probe, "import subprocess\n")
    assert _git(synthetic_repo, "add", rel).returncode == 0
    first = repo_doctor.check_unit_test_layout(synthetic_repo)
    assert not first["ok"] and "subprocess" in first["offenders"][rel]
    assert repo_doctor.check_unit_test_layout(synthetic_repo) == first
    _write(probe, "def test_ok(): pass\n")
    assert repo_doctor.check_unit_test_layout(synthetic_repo)["ok"]
    _write(probe, "import subprocess\n")
    assert repo_doctor.check_unit_test_layout(synthetic_repo) == first
    probe.unlink()
    assert repo_doctor.check_unit_test_layout(synthetic_repo)["offenders"] == {}


def test_repo_doctor_publish_gate_and_json_report() -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    gate_run, full_run = (subprocess.Popen(
        [sys.executable, "-B", "-m", "scripts.checks.repo_doctor", *options, "--json"],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) for options in (["--publish-gate"], []))
    gate, full = (subprocess.CompletedProcess(run.args, 0, *run.communicate()) for run in (gate_run, full_run))
    gate.returncode, full.returncode = gate_run.returncode, full_run.returncode
    assert gate.returncode == 0, gate.stdout + gate.stderr
    gate_data = json.loads(gate.stdout)
    assert gate_data["ok"] is True
    assert set(gate_data["checks"]) == {
        "ruff",
        "layers",
        "package_readmes",
        "cli_translations",
        "state_dir_classification",
        "unit_test_layout",
    }

    assert full.returncode == 0, full.stdout + full.stderr
    report = json.loads(full.stdout)
    assert report["ok"] is True
    assert report["structural_debt"]["unit_tests_with_component_deps"] == 0
    assert "hooks" in report
    assert "git_hygiene" in report
    assert "structural_debt" in report


def test_install_sh_recovers_from_orphaned_stamp_and_blocks_live_downgrade(synthetic_repo: Path) -> None:
    hooks_dir = synthetic_repo / ".git/hooks"
    base_sha = _git(synthetic_repo, "rev-parse", "HEAD").stdout.strip()

    # Create an orphaned commit on a temporary branch, install from it, then delete the branch.
    assert _git(synthetic_repo, "checkout", "-b", "temp-orphan").returncode == 0
    _write(synthetic_repo / "scripts/git-hooks/pre-push", "#!/bin/sh\n# orphan\n")
    assert _git(synthetic_repo, "add", "scripts/git-hooks/pre-push").returncode == 0
    assert _git(synthetic_repo, "commit", "--quiet", "-m", "orphan").returncode == 0
    orphan_sha = _git(synthetic_repo, "rev-parse", "HEAD").stdout.strip()
    subprocess.run(["sh", str(synthetic_repo / "scripts/git-hooks/install.sh")], cwd=synthetic_repo, check=True)
    assert (hooks_dir / ".installed-from").read_text(encoding="utf-8").strip() == orphan_sha

    # Return to dev and drop the temp branch so orphan_sha is contained by no ref.
    assert _git(synthetic_repo, "checkout", "-q", "dev").returncode == 0
    assert _git(synthetic_repo, "branch", "-D", "temp-orphan").returncode == 0
    subprocess.run(["sh", str(synthetic_repo / "scripts/git-hooks/install.sh")], cwd=synthetic_repo, check=True)
    assert (hooks_dir / ".installed-from").read_text(encoding="utf-8").strip() == base_sha
    assert "# orphan" not in (hooks_dir / "pre-push").read_text(encoding="utf-8")

    # On a live branch ahead of base, checking out base must NOT downgrade hooks unless --force is passed.
    _write(synthetic_repo / "scripts/git-hooks/pre-push", "#!/bin/sh\n# newer\n")
    assert _git(synthetic_repo, "add", "scripts/git-hooks/pre-push").returncode == 0
    assert _git(synthetic_repo, "commit", "--quiet", "-m", "newer").returncode == 0
    subprocess.run(["sh", str(synthetic_repo / "scripts/git-hooks/install.sh")], cwd=synthetic_repo, check=True)

    assert _git(synthetic_repo, "checkout", "-q", base_sha).returncode == 0
    downgrade = subprocess.run(
        ["sh", str(synthetic_repo / "scripts/git-hooks/install.sh")],
        cwd=synthetic_repo,
        capture_output=True,
        text=True,
    )
    assert downgrade.returncode == 0
    assert "git hooks left as installed" in downgrade.stderr
    assert "# newer" in (hooks_dir / "pre-push").read_text(encoding="utf-8")

    subprocess.run(
        ["sh", str(synthetic_repo / "scripts/git-hooks/install.sh"), "--force"],
        cwd=synthetic_repo,
        check=True,
    )
    assert (hooks_dir / ".installed-from").read_text(encoding="utf-8").strip() == base_sha


def test_repo_doctor_prunes_only_orphaned_remote_refs(synthetic_repo: Path) -> None:
    head_sha = _git(synthetic_repo, "rev-parse", "HEAD").stdout.strip()
    assert _git(synthetic_repo, "remote", "add", "origin", "https://example.invalid/repo.git").returncode == 0
    assert _git(synthetic_repo, "update-ref", "refs/remotes/origin/dev", head_sha).returncode == 0
    assert _git(synthetic_repo, "update-ref", "refs/remotes/ghost/main", head_sha).returncode == 0
    assert _git(synthetic_repo, "update-ref", "refs/archive/branches/keep", head_sha).returncode == 0

    from scripts.checks import repo_doctor

    assert repo_doctor.find_orphaned_remote_refs(synthetic_repo) == ["refs/remotes/ghost/main"]
    pruned = repo_doctor.prune_orphaned_remote_refs(synthetic_repo)
    assert pruned == ["refs/remotes/ghost/main"]
    assert repo_doctor.find_orphaned_remote_refs(synthetic_repo) == []
    assert _git(synthetic_repo, "rev-parse", "--verify", "refs/remotes/origin/dev").returncode == 0
    assert _git(synthetic_repo, "rev-parse", "--verify", "refs/archive/branches/keep").returncode == 0
    assert _git(synthetic_repo, "rev-parse", "--verify", "refs/heads/dev").returncode == 0
