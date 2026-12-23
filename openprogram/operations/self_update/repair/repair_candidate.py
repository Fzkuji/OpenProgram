"""Apply bounded model edits and test a new isolated candidate without installing it."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import selectors
import shlex
import signal
import stat
import subprocess
import sys
import time

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from ..types import IterationMode
from ..types import _validate_changed_path
from ..candidate_source import (
    git, recorded_path, validate_candidate_snapshot, validate_registered_worktree,
)


def allowed_path(request, path):
    _validate_changed_path(path)
    parts = PurePosixPath(path).parts
    if (any(part in {".git", ".gitmodules", ".gitattributes", ".worktreeinclude"} or part.startswith(".env") for part in parts)
            or any(ord(c) < 32 for c in path)):
        raise ValueError("source repair cannot modify Git metadata or environment files")
    allowed = (any(fnmatch.fnmatchcase(path, pattern) for pattern in request.iteration_policy.allowed_paths)
               if request.iteration_policy.mode is IterationMode.BOUNDED_AUTO else path in request.changed_paths)
    if not allowed:
        raise ValueError("source repair path is outside the original scope")


def check_repair_paths(request, changed, repaired):
    """Hold the repair's own edits to the update's original scope."""
    for path in repaired:
        allowed_path(request, path)
    if set(changed) - set(request.changed_paths) - set(repaired):
        raise ValueError("source repair changed paths outside its edits")


def _file(root, relative):
    path = root / relative
    if path.resolve() != path or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("source repair path contains a symlink")
    if path.exists():
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1_048_576:
            raise ValueError("source repair requires a bounded regular file")
        return path, path.read_bytes().decode("utf-8")
    return path, None


def _edits(request, root, edits):
    if not isinstance(edits, list) or not 1 <= len(edits) <= 32:
        raise ValueError("source repair requires 1 to 32 edits")
    files = {}
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"path", "old_text", "new_text"}:
            raise ValueError("invalid source edit")
        allowed_path(request, edit["path"])
        path, original = _file(root, edit["path"])
        if path in files:
            original = files[path][1]
        before, after = edit["old_text"], edit["new_text"]
        if (before is not None and (not isinstance(before, str) or not before)
                or after is not None and not isinstance(after, str) or before == after):
            raise ValueError("invalid source edit text")
        # Model-facing readers normalize line endings. Match their LF text
        # against a consistently CRLF source without rewriting untouched lines.
        # Mixed-newline files retain exact matching; ambiguity still fails below.
        if original is not None and "\r\n" in original and "\n" not in original.replace("\r\n", ""):
            before = before.replace("\r\n", "\n").replace("\n", "\r\n") if before is not None else None
            after = after.replace("\r\n", "\n").replace("\n", "\r\n") if after is not None else None
        if before is None:
            if original is not None:
                raise ValueError("new source file already exists")
            changed = after
        elif original is None or original.count(before) != 1:
            raise ValueError("source edit does not uniquely match original text")
        elif after is None:
            if before != original:
                raise ValueError("deletion must match the entire source file")
            changed = None
        else:
            changed = original.replace(before, after, 1)
        files[path] = (files[path][0] if path in files else original, changed)
    return files


# A separate stdlib-only watchdog bounds the test even if the worker exits.
# The candidate subprocess cannot signal it across the native sandbox boundary.
_WATCHDOG = '''import os, signal, subprocess, sys, time
parent, seconds = int(sys.argv[1]), float(sys.argv[2])
def stop(*_):
    raise SystemExit(125)
signal.signal(signal.SIGTERM, stop)
child = None
try:
    child = subprocess.Popen(sys.argv[3:], start_new_session=True)
    end = time.monotonic() + seconds
    while child.poll() is None:
        if os.getppid() != parent:
            raise SystemExit(125)
        if time.monotonic() >= end:
            raise SystemExit(124)
        time.sleep(.05)
    raise SystemExit(child.returncode)
finally:
    if child is not None:
        try: os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError: pass
        child.wait()
'''


def _sealed_runtime_reads(python) -> list:
    """Under sealed versions the interpreter lives in the state directory a test may not read."""
    from openprogram.host._platform.runtime_layout import current_runtime

    runtime = current_runtime()
    if runtime is None:
        return []
    interpreter = Path(python).absolute()
    return sorted({runtime.layout.version(runtime.version), Path(sys.base_prefix).resolve(), interpreter.parent.parent,
                   interpreter.resolve().parent.parent})


def _parents_within(paths, top) -> list:
    """The folders above ``paths``, up to ``top``, that a path lookup has to stat."""
    found = {top}
    for path in paths:
        current = path
        while current != current.parent and current.is_relative_to(top):
            found.add(current)
            current = current.parent
    return sorted(found)


def _resolved_python(argv) -> list:
    """A required test names Python plainly; it gets this interpreter, never one found on PATH."""
    if argv and argv[0] in {"python", "python3", Path(sys.executable).name}:
        argv[0] = sys.executable
    return argv


def _test_environment(home, temporary) -> dict:
    system = os.environ.get("SystemRoot", r"C:\Windows") if os.name == "nt" else "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    values = dict(PATH=os.pathsep.join((str(Path(sys.executable).parent), system)),
                  HOME=str(home), TMPDIR=str(temporary), CI="1", PYTHONDONTWRITEBYTECODE="1",
                  GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if os.name == "nt":
        # Without SystemDrive, Windows makes folders of that literal name in the working directory.
        values.update(USERPROFILE=str(home), TEMP=str(temporary), TMP=str(temporary), SystemRoot=system,
                      SystemDrive=os.environ.get("SystemDrive", "C:"))
    return values


def _test_elsewhere(command, candidate, scratch, home, temporary, remaining, check, output_limit):
    """The adapter a trial uses: bubblewrap on Linux; no OS sandbox on Windows."""
    from ..trial.sandbox import TrialPolicy, wrap_with_no_network
    from openprogram.state.paths import get_state_dir
    from openprogram.state.store.session.files.atomic_file import atomic_write_text

    argv = list(command)
    if not argv:
        raise ValueError("empty required test")
    policy = TrialPolicy(directory=scratch, live_state=get_state_dir(), worker_port=0, model_port=0,
                         readable=tuple(_sealed_runtime_reads(argv[0])), writable=(candidate, home, temporary))
    code, output = _run_unconfined(wrap_with_no_network(policy, argv), candidate, _test_environment(home, temporary),
                                   scratch, remaining, check, output_limit)
    atomic_write_text(scratch / "test.log", output)
    return code, output


def _run_unconfined(argv, candidate, env, scratch, remaining, check, output_limit):
    """Windows has no OS sandbox: the separate home and the test's time limit are the isolation."""
    log = scratch / "test.output"
    with open(log, "wb") as stream:
        proc = subprocess.Popen(argv, cwd=candidate, env=env, stdout=stream, stderr=subprocess.STDOUT)
    end = time.monotonic() + remaining
    try:
        while proc.poll() is None:
            check()
            if time.monotonic() >= end:
                raise ValueError("required test exceeded its time limit")
            if log.stat().st_size > output_limit:
                raise ValueError("required test output exceeded 1 MiB")
            time.sleep(.1)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return proc.returncode, log.read_bytes().decode("utf-8", errors="replace")


def _test(command, candidate, scratch, remaining, check, *, verification=False, output_limit=1_048_576):
    from ..control.supervisor import _sandbox_profile
    from openprogram.state.store.session.files.atomic_file import atomic_write_text
    if verification:
        if (not isinstance(command, list) or not command
                or any(not isinstance(arg, str) or "\0" in arg for arg in command)
                or not Path(command[0]).is_absolute()
                or type(output_limit) is not int or not 1 <= output_limit <= 262144):
            raise ValueError("native verification requires fixed argv and output bound")
    else:
        command = _resolved_python(shlex.split(command))
    home, temporary = scratch / "home", scratch / "tmp"
    for directory in (home, temporary):
        directory.mkdir(mode=PRIVATE_DIRECTORY_MODE)
    if platform.system() != "Darwin":
        return _test_elsewhere(command, candidate, scratch, home, temporary, remaining, check, output_limit)
    from ..control.supervisor import _sandbox_executable
    sandbox = _sandbox_executable()
    profile = _sandbox_profile(candidate, scratch, home, temporary)
    if verification:
        # A forked child can leave the watchdog's process group via setsid.
        # Native acceptance is single-process; enforce this before code runs.
        profile += "(deny process-fork)\n"
        # Source and user data remain read-only/inaccessible even if test code
        # tries to override HOME or write through a relative path.
        profile += f"(deny file-read* (subpath {json.dumps(str(Path.home().resolve()))}))\n"
        for readable in (candidate, scratch, Path(command[0]).parent.parent):
            profile += f"(allow file-read* (subpath {json.dumps(str(readable))}))\n"
        profile += f"(deny file-write* (subpath {json.dumps(str(candidate))}))\n"
    profile += f"(allow file-read* (subpath {json.dumps(str(candidate))}))\n"
    profile += f"(deny file-write* (literal {json.dumps(str(candidate / '.git'))}))\n"
    runtime = Path(sys.base_prefix).resolve()
    if runtime.is_relative_to(Path("/Applications/OpenProgram.app/Contents/Resources/runtime")):
        # Packaged tests may read the running interpreter, never write the App.
        profile += f"(allow file-read* (subpath {json.dumps(str(runtime))}))\n"
    argv = list(command)
    if not argv:
        raise ValueError("empty required test")
    sealed = _sealed_runtime_reads(argv[0] if verification else sys.executable)
    for readable in sealed:
        # Reading the running version is not writing it: a later deny of the
        # state directory has already been passed, and no write rule names it.
        profile += f"(allow file-read* (subpath {json.dumps(str(readable))}))\n"
    if sealed:
        for folder in _parents_within(sealed, Path.home().resolve()):
            profile += f"(allow file-read-metadata (literal {json.dumps(str(folder))}))\n"
    profile_path = scratch / "test.sb"
    atomic_write_text(profile_path, profile)
    env = _test_environment(home, temporary)
    # -I ignores PYTHONDONTWRITEBYTECODE; the unsandboxed watchdog needs -B.
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", _WATCHDOG, str(os.getpid()), str(remaining),
                             str(sandbox), "-f", str(profile_path), *argv], cwd=candidate,
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    output = bytearray()
    total = 0
    try:
        os.set_blocking(proc.stdout.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                check()
                if selector.select(.1):
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    output.extend(chunk)
                    if not verification:
                        del output[:-200_000]
                    if total > output_limit:
                        raise ValueError("native output exceeded its approved limit" if verification
                                         else "required test output exceeded 1 MiB")
        check()
        return proc.wait(timeout=2), output.decode("utf-8", errors="replace")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        proc.stdout.close()
        if not verification:
            atomic_write_text(scratch / "test.log", output.decode("utf-8", errors="replace"))


def materialize(store, record, frozen, repair_request, output, check):
    """Controller-only mutation. An existing intent is never replayed."""
    from .source_repair import _path
    from openprogram.state.store.session.files.atomic_file import atomic_write_text
    from openprogram.state.worktree.types import Worktree
    from openprogram.state.worktree.store import save_worktree
    from openprogram.state.worktree.manager import _broadcast_worktree_status
    source = recorded_path(record.request.repo, "source repo")
    original = recorded_path(frozen["candidate_path"], "original candidate")
    validate_registered_worktree(source, original, record.request.candidate_sha, frozen["branch_name"])
    validate_candidate_snapshot(original, record.request.candidate_sha)
    _edits(record.request, original, output["edits"])
    suffix = hashlib.sha256(repair_request["job_id"].encode()).hexdigest()[:12]
    root = store.root.parent / "worktrees"
    if root.is_symlink() or root.resolve() != root:
        raise ValueError("repair worktree root is not canonical")
    root.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    candidate = root / f"wt_{suffix}-source-repair"
    branch = f"op/self-update/{record.request.update_id}/{record.state.attempt}"
    worktree = Worktree(id=f"wt_{suffix}", source_repo=str(source), worktree_path=str(candidate),
                        branch_name=branch, base_ref=record.request.candidate_sha,
                        parent_session=record.request.session_id, parent_job=repair_request["job_id"])
    check()
    intent = _path(store, record, "intent")
    if intent.exists() or intent.is_symlink() or candidate.exists() or candidate.is_symlink():
        raise ValueError("interrupted source repair requires inspection; mutations are not replayed")
    store._write_json(intent, dict(schema=1, worktree=worktree.to_dict(), output=output))
    # This path deliberately uses pinned Git and no .worktreeinclude copying.
    git(source, "worktree", "add", "-b", branch, str(candidate), record.request.candidate_sha)
    save_worktree(worktree)
    _broadcast_worktree_status(worktree)
    files = _edits(record.request, candidate, output["edits"])
    for path, (before, after) in files.items():
        check()
        if _file(candidate, path.relative_to(candidate).as_posix())[1] != before:
            raise ValueError("candidate changed before applying source edit")
        if after is None:
            path.unlink()
        else:
            mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, after)
            path.chmod(mode)
    check()
    paths = [path.relative_to(candidate).as_posix() for path in files]
    git(candidate, "add", "--", *paths)
    git(candidate, "-c", "user.name=OpenProgram Self Update", "-c", "user.email=self-update@localhost",
         "-c", "commit.gpgsign=false", "commit", "-m", "Apply bounded self-update source repair")
    sha = git(candidate, "rev-parse", "HEAD")
    changed = tuple(filter(None, git(candidate, "diff", "--name-only", "-z", f"{record.request.base_sha}..{sha}").split("\0")))
    repaired = filter(None, git(candidate, "diff", "--name-only", "-z", f"{record.request.candidate_sha}..{sha}").split("\0"))
    check_repair_paths(record.request, changed, repaired)
    validate_candidate_snapshot(candidate, sha)
    manifest = dict(worktree_id=worktree.id, worktree_path=str(candidate), branch_name=branch,
                    candidate_sha=sha, base_sha=record.request.base_sha, changed_paths=list(changed), tests=[])
    store._write_json(_path(store, record, "candidate"), manifest)
    git_file = (candidate / ".git").read_bytes()
    for index, command in enumerate(record.request.iteration_policy.required_tests):
        remaining = check()
        scratch = store.root / record.request.update_id / f"repair-test-{record.state.attempt}-{index}"
        scratch.mkdir(mode=PRIVATE_DIRECTORY_MODE)
        code, log = _test(command, candidate, scratch, remaining, check)
        if (candidate / ".git").is_symlink() or (candidate / ".git").read_bytes() != git_file:
            raise ValueError("candidate Git binding changed during required tests")
        validate_registered_worktree(source, candidate, sha, branch)
        validate_candidate_snapshot(candidate, sha)
        manifest["tests"].append(dict(command=command, candidate_sha=sha, exit_code=code,
                                      log_sha256=hashlib.sha256(log.encode()).hexdigest(), log_path=str(scratch / "test.log")))
        store._write_json(_path(store, record, "candidate"), manifest)
        if code != 0:
            raise ValueError(f"required test failed with exit {code}")
    check()
    return manifest
