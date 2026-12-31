from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from openprogram.operations.self_update.control import supervisor
from openprogram.operations.self_update.trial.sandbox import _sandbox_profile


def test_quiescence_waits_without_cancelling_sessions_or_jobs(monkeypatch) -> None:
    from openprogram.runtime.jobs import store as job_store
    from openprogram.state import store as session_store

    from types import SimpleNamespace
    polls = 0

    class Sessions:
        def list_sessions(self, **_kwargs):
            return [{"id": "session-1"}]

    def list_jobs(*_args, **_kwargs):
        nonlocal polls
        polls += 1
        return [SimpleNamespace(id="legacy-job")] if polls == 1 else []

    monkeypatch.setattr(session_store, "default_store", Sessions)
    monkeypatch.setattr(job_store, "list_jobs", list_jobs)
    monkeypatch.setattr(supervisor.time, "sleep", lambda _seconds: None)

    assert supervisor._wait_for_quiescence(supervisor.time.time() + 1) is True
    assert polls == 2


@pytest.mark.macos
def test_candidate_sandbox_reads_a_worktree_under_the_protected_state_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = Path("/usr/bin/sandbox-exec")
    if not sandbox.is_file():
        pytest.skip("requires macOS sandbox-exec")
    home = tmp_path / "home"
    state = home / ".openprogram"
    candidate = state / "worktrees" / "wt_1-candidate"
    update = state / "self-updates" / "su_1"
    artifact, build_home, build_tmp = (update / name for name in ("artifact", "build-home", "build-tmp"))
    for directory in (candidate, artifact, build_home, build_tmp):
        directory.mkdir(parents=True)
    (candidate / "build.sh").write_text("pwd; cat entry.txt\n")
    (candidate / "entry.txt").write_text("candidate source\n")
    (state / "secret.json").write_text("owner state")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    prefix = [str(sandbox), "-p", _sandbox_profile(candidate, artifact, build_home, build_tmp)]
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(build_home), "TMPDIR": str(build_tmp)}
    build = subprocess.run([*prefix, "/bin/bash", str(candidate / "build.sh")], cwd=candidate,
                           env=environment, capture_output=True, text=True, timeout=10)
    assert build.returncode == 0, build.stderr
    assert build.stdout.splitlines() == [str(candidate.resolve()), "candidate source"]
    secret = subprocess.run([*prefix, "/bin/cat", str(state / "secret.json")], env=environment,
                            capture_output=True, text=True, timeout=10)
    assert secret.returncode != 0 and "owner state" not in secret.stdout


@pytest.mark.macos
def test_candidate_sandbox_reads_platform_without_allowing_external_writes(tmp_path: Path) -> None:
    sandbox = Path("/usr/bin/sandbox-exec")
    if not sandbox.is_file():
        pytest.skip("requires macOS sandbox-exec")
    candidate, artifact, build_home, build_tmp = (
        tmp_path / name for name in ("candidate", "artifact", "home", "tmp")
    )
    for directory in (candidate, artifact, build_home, build_tmp):
        directory.mkdir()
    prefix = [str(sandbox), "-p", _sandbox_profile(candidate, artifact, build_home, build_tmp)]
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(build_home), "TMPDIR": str(build_tmp)}
    platform = subprocess.run(
        [*prefix, "/usr/bin/uname", "-s"], env=environment,
        capture_output=True, text=True, timeout=10,
    )
    assert platform.returncode == 0, platform.stderr
    assert platform.stdout.strip() == "Darwin"
    node = shutil.which("node", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    assert node is not None
    host = subprocess.run(
        [*prefix, node, "-e", "const o=require('os');console.log(JSON.stringify({arch:o.arch(),models:o.cpus().map(c=>c.model)}))"],
        env=environment, capture_output=True, text=True, timeout=10,
    )
    assert host.returncode == 0, host.stderr
    observed = json.loads(host.stdout)
    assert observed["arch"] == "arm64"
    assert observed["models"] and all(value.startswith("Apple ") for value in observed["models"])
    for target, allowed in ((artifact / "own-output", True), (tmp_path / "outside-output", False)):
        result = subprocess.run(
            [*prefix, "/usr/bin/touch", str(target)], env=environment,
            capture_output=True, text=True, timeout=10,
        )
        assert (result.returncode == 0) is allowed, result.stderr
        assert target.exists() is allowed


@pytest.mark.macos
def test_candidate_sandbox_cannot_mutate_saved_controller_runtime(tmp_path: Path) -> None:
    sandbox = Path("/usr/bin/sandbox-exec")
    if not sandbox.is_file():
        pytest.skip("requires macOS sandbox-exec")
    update = tmp_path / "update"
    candidate = tmp_path / "candidate"
    artifact = update / "artifact"
    build_home = update / "build-home"
    build_tmp = update / "build-tmp"
    build_runtime = build_home / "runtime-base/bin/python"
    saved_runtime = update / "controller/runtime/bin/python"
    for directory in (candidate, artifact, build_tmp, build_runtime.parent, saved_runtime.parent):
        directory.mkdir(parents=True, exist_ok=True)
    build_runtime.write_text("trusted", encoding="utf-8")
    saved_runtime.write_text("trusted", encoding="utf-8")
    prefix = [
        str(sandbox),
        "-p",
        _sandbox_profile(candidate, artifact, build_home, build_tmp),
        "/bin/sh",
        "-c",
    ]
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(build_home), "TMPDIR": str(build_tmp)}

    build_write = subprocess.run(
        [*prefix, f'printf candidate > "{build_runtime}"'],
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    saved_write = subprocess.run(
        [*prefix, f'printf candidate > "{saved_runtime}"'],
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert build_write.returncode == 0, build_write.stderr
    assert build_runtime.read_text(encoding="utf-8") == "candidate"
    assert saved_write.returncode != 0
    assert saved_runtime.read_text(encoding="utf-8") == "trusted"


@pytest.mark.macos
def test_candidate_sandbox_cannot_read_installed_app(tmp_path: Path) -> None:
    sandbox = Path("/usr/bin/sandbox-exec")
    installed_app = Path("/Applications/OpenProgram.app")
    if not sandbox.is_file() or not installed_app.is_dir():
        pytest.skip("requires macOS sandbox-exec and the canonical installed App")
    candidate = tmp_path / "candidate"
    artifact_root = tmp_path / "update" / "artifact"
    build_home = tmp_path / "update" / "build-home"
    build_tmp = tmp_path / "update" / "build-tmp"
    for directory in (candidate, artifact_root, build_home, build_tmp):
        directory.mkdir(parents=True, exist_ok=True)
    profile = tmp_path / "update" / "sandbox.sb"
    profile.write_text(
        _sandbox_profile(
            candidate, artifact_root, build_home, build_tmp
        ),
        encoding="utf-8",
    )
    readable = artifact_root / "install-dir-readable"
    allowed = artifact_root / "staging-write-allowed"
    command = (
        f'/bin/ls "{installed_app}" >/dev/null 2>&1 '
        f'&& /usr/bin/touch "{readable}"; '
        f'/usr/bin/touch "{allowed}"'
    )

    result = subprocess.run(
        [str(sandbox), "-f", str(profile), "/bin/sh", "-c", command],
        capture_output=True,
        text=True,
        timeout=10,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(build_home),
            "TMPDIR": str(build_tmp),
        },
    )

    assert result.returncode == 0, result.stderr
    assert readable.exists() is False
    assert allowed.is_file()


def test_controller_lock_does_not_follow_symlink(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.write_text("unchanged", encoding="utf-8")
    (tmp_path / "supervisor.lock").symlink_to(outside)

    with pytest.raises(OSError):
        with supervisor._controller_lock(tmp_path):
            pass
    assert outside.read_text(encoding="utf-8") == "unchanged"
