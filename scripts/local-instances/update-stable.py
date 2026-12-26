#!/usr/bin/env python3
"""Install a commit of this checkout into the OpenProgram App on this computer.

    scripts/local-instances/update-stable.py [REF]      (REF is ``dev`` when left out)

The commit's files become one commit on the App's own line of history
(``~/.openprogram/runtime/repo``, branch ``local``) and take the way of an official
update: the version is built beside the running one, tried on a copy of the data,
switched to, watched for two minutes, and taken back by itself when it does not
serve. Only the version store is written; the App bundle and its signature stay.
The next official release replaces these changes or carries them over.
"""
from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys
import time

STATE = Path.home() / ".openprogram"
STORE = STATE / "runtime"
REPO = STORE / "repo"
HERE = Path(__file__).resolve().parents[2]
PASSING = "refs/tmp/update-stable"


def say(text: str) -> None:
    print(time.strftime("%H:%M:%S"), text, flush=True)


def git(where: Path, *arguments: str) -> str:
    done = subprocess.run(["git", "-C", str(where), *arguments], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"git {arguments[0]}: {done.stderr.strip()}")
    return done.stdout.strip()


def carry_over(ref: str) -> str:
    """``ref``'s files as one commit on top of ``local`` in the App's repository."""
    source = git(HERE, "rev-parse", "--verify", f"{ref}^{{commit}}")
    title = f"{git(HERE, 'log', '-1', '--format=%s', source)}\n\nThis computer's {source}"
    # Without a parent, the fetch brings the files alone and none of this checkout's history.
    alone = git(HERE, "commit-tree", f"{source}^{{tree}}", "-m", title)
    git(HERE, "update-ref", PASSING, alone)
    try:
        git(REPO, "fetch", "--quiet", "--no-tags", str(HERE), PASSING)
    finally:
        git(HERE, "update-ref", "-d", PASSING)
    commit = git(REPO, "commit-tree", f"{alone}^{{tree}}", "-p", "refs/heads/local", "-m", title)
    git(REPO, "update-ref", PASSING, commit)
    return commit


def install(commit: str) -> int:
    """Runs in the installed version's own Python, whose update controller does the rest."""
    from openprogram.host._platform import runtime_layout as paths
    from openprogram.operations.self_update.control import official_update as updates
    from openprogram.operations.self_update.control.switch import LiveHost, take_next
    from openprogram.operations.self_update.store import SelfUpdateStore
    from openprogram.operations.self_update.versions import build, pointer

    class Host(LiveHost):
        def _trial_shell(self):
            return None  # The trial opens no App window on the user's screen.

    paths.apply_base_environment()
    running = paths.current_runtime()
    layout, store = running.layout, SelfUpdateStore()
    updates.free_slot(store)
    busy = updates._busy(store)
    if busy:
        say(f"Update {busy} is running; try again when it finishes.")
        return 1
    parent = pointer.read_or_recover(layout).version
    say(f"Building on {parent}")
    made = build.build_version(layout, build.BuildRequest(
        update_id=updates.mint_update_id(), commit=commit, parent=parent, built_by="this computer's checkout"))
    say(f"Built {made.version}; trying it on a copy of the data")
    host = Host(store, layout)
    steps = updates._Attempts(store, layout, host, running.version)
    verdict = steps.trial(made.version)
    if verdict.passed:
        say("The trial passed; switching")
        verdict = steps.activate(made.version)
    say(f"The App runs {pointer.read_or_recover(layout).version}" + ("" if verdict.passed else f". Not installed: {verdict.reason}"))
    host.retention()
    take_next(store)
    return 0 if verdict.passed else 1


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--install":
        return install(sys.argv[2])
    fields = dict(line.partition("=")[::2] for line in (STORE / "current").read_text(encoding="utf-8").splitlines())
    python = STORE / "versions" / fields["version"] / "venv" / "bin" / "python"
    commit = carry_over(sys.argv[1] if len(sys.argv) > 1 else "dev")
    try:
        # Not from this checkout, whose ``openprogram`` is not the installed one.
        return subprocess.run([str(python), "-I", "-B", str(Path(__file__).resolve()), "--install", commit],
                              cwd=os.sep).returncode
    finally:
        git(REPO, "update-ref", "-d", PASSING)


if __name__ == "__main__":
    raise SystemExit(main())
