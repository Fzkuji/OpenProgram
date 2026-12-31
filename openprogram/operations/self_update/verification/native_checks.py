"""Run approved CLI and candidate checks with native isolation and identity receipts."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import time

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, open_regular_binary
from ..types import DEFAULT_APP_PATH
from ..types import UpdatePhase

CLI_ENTRIES = {"cli:version": ("--version",), "cli:help": ("--help",)}
NATIVE_ENTRIES = CLI_ENTRIES.keys() | {"test:python"}


def _file(root: Path, relative: str) -> Path:
    if (not isinstance(relative, str) or not relative or len(relative) > 512
            or "\\" in relative or PurePosixPath(relative).is_absolute()
            or str(PurePosixPath(relative)) != relative or ".." in PurePosixPath(relative).parts):
        raise ValueError("invalid candidate path")
    current = root
    for part in ("", *PurePosixPath(relative).parts):
        current = current / part
        if current.is_symlink():
            raise ValueError("symlink in candidate path")
    return current


def _hash(path: Path, *, limit: int) -> str:
    with open_regular_binary(path) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("invalid candidate file")
        digest = hashlib.sha256()
        size = 0
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            size += len(chunk)
            if size > limit:
                raise ValueError("candidate file exceeds size bound")
            digest.update(chunk)
        return digest.hexdigest()


def version_identity(version_dir: Path, *, expected_revision=None) -> dict:
    """What a receipt says about the runtime it ran; read from the sealed version's ``version.json``."""
    from openprogram.host._platform import runtime_layout as paths

    try:
        manifest_path = version_dir / "version.json"
        manifest_bytes = manifest_path.read_bytes()
        manifest = json.loads(manifest_bytes)
        revision = manifest["commit"]
        if not re.fullmatch(r"[0-9a-f]{40}", revision) or expected_revision not in (None, revision):
            raise ValueError
        python = paths.venv_python(version_dir / "venv")
        package = paths.site_packages(version_dir, manifest["base"]) / "openprogram"
        return dict(python=str(python), prefix=str(python.parent.parent), revision=revision,
                    python_sha256=hashlib.sha256(python.resolve().read_bytes()).hexdigest(),
                    manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                    cli_sha256=hashlib.sha256((package / "__main__.py").read_bytes()).hexdigest())
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("sealed version identity is unavailable or changed") from None


def trial_version_dir(record) -> Path | None:
    """The version being tried, when the update is in its trial."""
    if record.state.phase is not UpdatePhase.TRIAL:
        return None
    return Path(record.state.detail["trial"]["version_dir"])


def identity_for(record, *, expected_revision=None) -> dict:
    version_dir = trial_version_dir(record)
    if version_dir is None:
        raise ValueError("command and candidate checks run in the trial")
    return version_identity(version_dir, expected_revision=expected_revision)


def admit_plan(plan, request) -> None:
    # The trial's own identity proves the runtime, at the time it runs.
    for check in plan["checks"]:
        if check["entry"] == "test:python":
            candidate_identity(request, check)


def candidate_identity(request, check, *, frozen=None) -> dict:
    from openprogram.state.worktree import manager
    from openprogram.state.worktree.types import WorktreeStatus

    from ..candidate_source import git, recorded_path, validate_candidate_snapshot, validate_registered_worktree

    worktree = manager.get_manager().get_worktree(request.worktree_id)
    if (worktree is None or worktree.status is not WorktreeStatus.ACTIVE
            or worktree.source_repo != request.repo):
        raise ValueError("candidate test worktree ownership changed")
    source = recorded_path(request.repo, "source repo")
    candidate = recorded_path(worktree.worktree_path, "candidate worktree")
    if frozen is not None and (str(candidate) != frozen["candidate_path"] or worktree.branch_name != frozen["branch_name"]):
        raise ValueError("candidate test no longer matches its frozen worktree")
    validate_registered_worktree(source, candidate, request.candidate_sha, worktree.branch_name)
    validate_candidate_snapshot(candidate, request.candidate_sha)
    script = _file(candidate, check["argv"][0])
    git(candidate, "ls-files", "--error-unmatch", "--", check["argv"][0])
    return dict(path=str(candidate), branch=worktree.branch_name, revision=request.candidate_sha,
                script=check["argv"][0], script_sha256=_hash(script, limit=1_048_576))


def observe_native(store, record, check, deadline, revalidate) -> dict:
    from ..repair.repair_candidate import _test
    from .system_probe import _probe_system
    from .system_probe import trial_target

    end = time.monotonic() + min(check["timeout_seconds"], deadline - time.time())

    def remaining():
        revalidate()
        value = end - time.monotonic()
        if value <= 0:
            raise TimeoutError("native verification deadline expired")
        return value

    identity = identity_for(record, expected_revision=record.request.candidate_sha)
    target = trial_target(record)
    candidate = frozen = None
    if check["entry"] == "test:python":
        from ..repair.source_repair import _config
        frozen = _config(store, record)
        if frozen is None:
            raise ValueError("candidate test requires frozen source identity")
        candidate = candidate_identity(record.request, check, frozen=frozen)
        argv = [identity["python"], "-I", "-B", str(Path(candidate["path"]) / candidate["script"]), *check["argv"][1:]]
    else:
        argv = [identity["python"], "-I", "-B", "-m", "openprogram", *CLI_ENTRIES[check["entry"]]]
    before = _probe_system(record, record.request.candidate_sha, remaining(), target=target)
    directory = store.root / record.request.update_id
    with tempfile.TemporaryDirectory(prefix="native-check-", dir=directory) as temporary:
        scratch = Path(temporary)
        cwd = Path(candidate["path"]) if candidate else scratch / "cwd"
        if candidate is None:
            cwd.mkdir(mode=PRIVATE_DIRECTORY_MODE)
        code, output = _test(argv, cwd, scratch, remaining(), remaining,
                             verification=True, output_limit=check["max_output_bytes"])
    # A receipt is emitted only after temporary resources and processes clean up.
    observed_at = time.time()
    if identity_for(record, expected_revision=record.request.candidate_sha) != identity:
        raise ValueError("installed runtime changed during verification")
    if candidate is not None and candidate_identity(record.request, check, frozen=frozen) != candidate:
        raise ValueError("candidate changed during verification")
    after = _probe_system(record, record.request.candidate_sha, remaining(), target=target)
    if before["worker_pid"] != after["worker_pid"]:
        raise ValueError("worker changed during native verification")
    remaining()
    execution = {"origin": "installed_app", "argv": argv, "cwd": "isolated_scratch",
                 "runtime": identity, "cleanup_complete": True}
    if candidate is not None:
        execution.update(origin="candidate_test", cwd=candidate["path"], candidate=candidate)
    return {"system_gate": after, "observation": {
        "entry": check["entry"], "status": code, "content_type": "text/plain",
        "body": output, "observed_at": observed_at,
        "execution": execution,
    }}


def validate_execution(observation, check, request, *, passed, candidate_config=None, runtime_root=None) -> None:
    execution = observation.get("execution")
    test = check["entry"] == "test:python"
    keys = {"origin", "argv", "cwd", "runtime", "cleanup_complete"} | ({"candidate"} if test else set())
    if (not isinstance(execution, dict) or set(execution) != keys
            or execution["origin"] != ("candidate_test" if test else "installed_app")
            or execution["cleanup_complete"] is not True or type(observation.get("status")) is not int
            or passed and observation["status"] != 0):
        raise ValueError("native verification did not complete successfully")
    runtime = execution["runtime"]
    if (not isinstance(runtime, dict) or set(runtime) != {
        "python", "prefix", "revision", "python_sha256", "manifest_sha256", "cli_sha256",
    } or runtime["revision"] != request.candidate_sha
            or any(not isinstance(runtime[key], str) or not re.fullmatch(r"[0-9a-f]{64}", runtime[key])
                   for key in ("python_sha256", "manifest_sha256", "cli_sha256"))):
        raise ValueError("native runtime receipt does not match the candidate")
    python = Path(runtime["python"])
    root = runtime_root if runtime_root is not None else Path(DEFAULT_APP_PATH) / "Contents/Resources/runtime"
    if test:
        candidate = execution["candidate"]
        if (candidate_config is None or not isinstance(candidate, dict)
                or set(candidate) != {"path", "branch", "revision", "script", "script_sha256"}
                or candidate["path"] != candidate_config["candidate_path"]
                or candidate["branch"] != candidate_config["branch_name"]
                or candidate["revision"] != request.candidate_sha or candidate["script"] != check["argv"][0]
                or execution["cwd"] != candidate["path"] or not isinstance(candidate["script_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", candidate["script_sha256"])):
            raise ValueError("candidate test receipt does not match frozen source")
        expected = [str(python), "-I", "-B", str(Path(candidate["path"]) / candidate["script"]), *check["argv"][1:]]
    else:
        if execution["cwd"] != "isolated_scratch":
            raise ValueError("unexpected CLI working directory")
        expected = [str(python), "-I", "-B", "-m", "openprogram", *CLI_ENTRIES[check["entry"]]]
    if (not python.is_absolute() or ".." in python.parts or not python.is_relative_to(root)
            or str(python.parent.parent) != runtime["prefix"]
            or execution["argv"] != expected):
        raise ValueError("native runtime receipt has an unexpected invocation")
