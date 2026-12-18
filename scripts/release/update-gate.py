"""A release goes out only after real installations updated to exactly this code.

    .venv/bin/python scripts/release/update-gate.py run
    .venv/bin/python scripts/release/update-gate.py check --commit dev

``run`` updates installations to the commit with ``scripts/testing/update_drill.py``:
the two newest releases, and this code itself with new pages, with changed code, and
with every fault. It takes about half an hour and keeps the result for this
code in the shared Git directory. ``check`` (``publish-github.sh --tag``) asks for that result.
Documentation and release notes may change afterwards; anything that ships may not.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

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


def run(commit: str) -> int:
    release, before = releases = newest_releases(commit)
    root = Path(tempfile.mkdtemp(prefix="openprogram-update-gate-"))
    code = root / "code"
    git("clone", "--quiet", "--shared", "--no-checkout", str(REPOSITORY), str(code))
    subprocess.run(["git", "checkout", "--quiet", "--detach", commit], cwd=code, check=True)

    def drill(name: str) -> bool:
        arguments = [part.format(release=release, before=before) for part in DRILLS[name]]
        log = root / f"{name.replace(' ', '-')}.log"
        with open(log, "w", encoding="utf-8") as output:
            done = subprocess.run([sys.executable, "-B", "scripts/testing/update_drill.py", *arguments,
                                   "--root", str(log.with_suffix(""))], cwd=code, stdout=output, stderr=output)
        print(f"{name}: {'passed' if done.returncode == 0 else 'FAILED'}\n{log.read_text(encoding='utf-8')}", flush=True)
        return done.returncode == 0

    print(f"updating installations to {commit[:12]}; logs in {root}", flush=True)
    with ThreadPoolExecutor(AT_ONCE) as pool:
        passed = dict(zip(DRILLS, pool.map(drill, DRILLS)))
    if not all(passed.values()):
        print(f"failed: {', '.join(name for name, ok in passed.items() if not ok)}; kept in {root}", file=sys.stderr)
        return 1
    target = record_path(commit)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"schema": 1, "commit": commit, "releases": releases, "at": time.time(),
                                  "drills": {name: list(DRILLS[name]) for name in passed}}, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(root, ignore_errors=True)
    print(f"{commit[:12]} may be released")
    return 0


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
