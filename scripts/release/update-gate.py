"""A release goes out only after real installations updated to exactly this code.

    .venv/bin/python scripts/release/update-gate.py run
    .venv/bin/python scripts/release/update-gate.py check --commit dev

``run`` updates installations to the commit with ``scripts/testing/update_drill.py``:
the two newest releases, and this code itself with new pages, with changed code, and
with every fault. The base and the frontend of the commit are built first, in the
gate's own folder (``update_drill.py --build-only``), and so are the bases of the
two releases where no installation here has them. A commit with new dependencies
can be tried too: its base comes in with the updates from the releases. It takes about half an hour and keeps the result for this
code in the shared Git directory. ``check`` (``publish-github.sh --tag``) asks for that result.
Documentation and release notes may change afterwards; anything that ships may not.

A run that did not pass keeps its logs for a day, and nothing else: the log of each drill,
and what the drill collected about an update that failed (``<drill>/failed-<fault>/``).
What a killed run left is removed by the next one.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

try:
    import fcntl
except ImportError:  # Windows, where nobody releases from; what ended runs left goes by its age
    fcntl = None  # type: ignore[assignment]

REPOSITORY = Path(__file__).resolve().parents[2]
# What an installed OpenProgram consists of, and what tries it.
SHIPPED = ("openprogram", "apps/cli", "apps/desktop", "apps/web", "pyproject.toml", "uv.lock", "scripts/release",
           "scripts/testing/update_drill.py", "scripts/testing/update_drill_shell.js")


def _with_faults(*names: str) -> tuple[str, ...]:
    return ("--from", "HEAD", "--change", "core", *(part for name in names for part in ("--fault", name)))


# Each is one drill with its own folder. {release} is the newest release, {before} the one before it:
# people skip versions. The faults are split so that they take less time; every one is in a part.
DRILLS: dict[str, tuple[str, ...]] = {
    "the newest release": ("--from", "{release}", "--fault", "none", "--fault", "held-queue", "--fault", "updater"),
    "the release before it": ("--from", "{before}", "--fault", "none", "--fault", "held-queue"),
    "new pages": ("--from", "HEAD", "--change", "pages", "--fault", "none"),
    "changed outer code": ("--from", "HEAD", "--change", "outer", "--fault", "none"),
    "what is installed is broken": _with_faults("updater", "version", "python", "repository"),
    "what is stored is broken": _with_faults("records", "objects", "pointer"),
    "the update is cut short": _with_faults("download", "prepare-killed", "switch-killed"),
}
AT_ONCE = 3
PREFIX = "openprogram-update-gate-"
#: Held by the run a folder belongs to, for as long as it lives.
LOCK = "running.lock"
KEEP_LOGS = 86400


def git(*arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=REPOSITORY, check=True, capture_output=True, text=True).stdout.strip()


def code_id(commit: str) -> str:
    """Names what ships in ``commit``: two commits with the same answer install the same files."""
    return hashlib.sha256(git("ls-tree", commit, "--", *SHIPPED).encode()).hexdigest()[:24]


def record_path(commit: str) -> Path:
    return Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")) / "openprogram-update-gate" / f"{code_id(commit)}.json"


def newest_releases(commit: str) -> list[str]:
    """The two newest releases before the version ``commit`` carries, newest first."""
    own = re.search(r'^version = "([^"]+)"', git("show", f"{commit}:pyproject.toml"), re.MULTILINE)
    present = _number(own[1]) if own else ()
    tags = [tag for tag in git("tag", "--list", "v*").splitlines() if _number(tag[1:])]
    earlier = sorted((tag for tag in tags if _number(tag[1:]) < present), key=lambda tag: _number(tag[1:]))
    if len(earlier) < 2:
        raise SystemExit("no two earlier release tags to update from")
    return earlier[:-3:-1]


def _number(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(".")) if re.fullmatch(r"\d+(\.\d+){2,3}", text) else ()


def _unregister_macos_bundles(root: Path) -> None:
    """Unregister any temporary ``*.app`` bundles under ``root`` from macOS LaunchServices."""
    if sys.platform != "darwin" or not root.is_dir():
        return
    lsregister = Path("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister")
    if not lsregister.is_file():
        return
    bundles: list[str] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if entry.name.lower().endswith(".app"):
                        bundles.append(entry.path)
                    stack.append(Path(entry.path))
        except OSError:
            continue
    if bundles:
        try:
            subprocess.run([str(lsregister), "-u", *bundles], capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass


def _remove(path: Path) -> None:
    _unregister_macos_bundles(path)
    subprocess.run(["chmod", "-R", "u+w", str(path)], capture_output=True)  # what is installed cannot be written to
    shutil.rmtree(path, ignore_errors=True)


def _remove_all_but(folder: Path, kept: set[Path]) -> None:
    if not kept:
        _remove(folder)
        return
    for entry in folder.iterdir():
        if entry in kept:
            continue
        if entry.is_dir() and not entry.is_symlink():
            _remove(entry)
        else:
            entry.unlink(missing_ok=True)


def _keep_logs(root: Path) -> None:
    """Remove the code, the builds and the installations of a run, not what a drill says about a failure."""
    for entry in root.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            _remove_all_but(entry, set(entry.glob("failed-*")))
        elif entry.suffix != ".log" and entry.name != LOCK:
            entry.unlink(missing_ok=True)


def remove_ended_runs(folder: Path) -> None:
    for root in folder.glob(f"{PREFIX}*"):
        old = time.time() - root.stat().st_mtime > KEEP_LOGS
        try:
            with open(root / LOCK, "rb") as lock:
                if fcntl is not None:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif not old:
                    continue
        except FileNotFoundError:
            if not old:
                continue  # it begins just now
        except OSError:
            continue  # it runs, or belongs to somebody else
        if old:
            _remove(root)
        else:
            _keep_logs(root)


def run(commit: str) -> int:
    releases = newest_releases(commit)
    remove_ended_runs(Path(tempfile.gettempdir()))
    root = Path(tempfile.mkdtemp(prefix=PREFIX))
    passed = False
    with open(root / LOCK, "wb") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            passed = _run_in(root, commit, releases)
        finally:
            _remove(root) if passed else _keep_logs(root)
    if not passed:
        print(f"the logs are kept for a day in {root}", file=sys.stderr)
        return 1
    print(f"{commit[:12]} may be released")
    return 0


def _run_in(root: Path, commit: str, releases: list[str]) -> bool:
    release, before = releases
    code = root / "code"
    git("clone", "--quiet", "--shared", "--no-checkout", str(REPOSITORY), str(code))
    subprocess.run(["git", "checkout", "--quiet", "--detach", commit], cwd=code, check=True)

    def run_drill(name: str, *arguments: str) -> bool:
        log = root / f"{name.replace(' ', '-')}.log"
        with open(log, "w", encoding="utf-8") as output:
            done = subprocess.run([sys.executable, "-B", "scripts/testing/update_drill.py", "--runtime", str(root / "runtime"),
                                   *arguments], cwd=code, stdout=output, stderr=output)
        print(f"{name}: {'passed' if done.returncode == 0 else 'FAILED'}\n{log.read_text(encoding='utf-8')}", flush=True)
        return done.returncode == 0

    def drill(name: str) -> bool:
        return run_drill(name, *(part.format(release=release, before=before) for part in DRILLS[name]),
                         "--root", str(root / name.replace(" ", "-")))

    print(f"updating installations to {commit[:12]}; logs in {root}", flush=True)
    # One after the other: a build may start from what the one before it made.
    if not all(run_drill(f"building for the update from {old}", "--from", old, "--build-only") for old in releases):
        print("nothing was tried", file=sys.stderr)
        return False
    with ThreadPoolExecutor(AT_ONCE) as pool:
        passed = dict(zip(DRILLS, pool.map(drill, DRILLS)))
    if not all(passed.values()):
        print(f"failed: {', '.join(name for name, ok in passed.items() if not ok)}", file=sys.stderr)
        return False
    target = record_path(commit)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"schema": 1, "commit": commit, "releases": releases, "at": time.time(),
                                  "drills": {name: list(DRILLS[name]) for name in passed}}, indent=2) + "\n", encoding="utf-8")
    return True


def check(commit: str) -> int:
    try:
        record = json.loads(record_path(commit).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {}
    if record.get("drills") == {name: list(arguments) for name, arguments in DRILLS.items()} and (
            record.get("releases") == newest_releases(commit)):
        return 0
    print(f"no installation was updated to the code of {commit[:12]} yet; run\n"
          f"  .venv/bin/python scripts/release/update-gate.py run --commit {commit[:12]}", file=sys.stderr)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["run", "check"])
    parser.add_argument("--commit", default="HEAD")
    options = parser.parse_args()
    commit = git("rev-parse", f"{options.commit}^{{commit}}")
    return {"run": run, "check": check}[options.action](commit)


if __name__ == "__main__":
    raise SystemExit(main())
