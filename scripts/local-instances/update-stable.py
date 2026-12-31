#!/usr/bin/env python3
"""Install a commit of this checkout into the OpenProgram App on this computer.

    scripts/local-instances/update-stable.py [REF] [OPTIONS]   (REF is ``dev`` when left out)

Options:
    --fast              Fast local iteration: sets --observe 15 (unless --observe
                        is given) and skips the redundant full data-copy trial
                        after a quick import smoke probe when no destructive
                        migration is present. Full live health checks and
                        automatic rollback remain active.
    --observe SECONDS   Post-switch probation window in seconds (default: 120,
                        or 15 with --fast).
    --skip-trial        Skip the full data-copy trial after the import smoke
                        probe when no destructive migration is present.

The commit's files become one commit on the App's own line of history
(``~/.openprogram/runtime/repo``, branch ``local``) and take the way of an official
update: the version is built beside the running one, tried (or smoke-probed with
``--fast``/``--skip-trial``), switched to, watched for the observation window,
and taken back by itself when it does not serve. The last lines say what got
worse in the self check (``doctor``) and which checks did not pass without
stopping the update. Only the version store is
written; the App bundle and its signature stay. The next official release
replaces these changes or carries them over.
"""
from __future__ import annotations

import argparse
import inspect
import os
from pathlib import Path
import subprocess
import sys
import time

STATE = Path.home() / ".openprogram"
STORE = STATE / "runtime"
REPO = STORE / "repo"
HERE = Path(__file__).resolve().parents[2]
PASSING = "refs/tmp/update-stable"
DEFAULT_OBSERVE_SECONDS = 120
FAST_OBSERVE_SECONDS = 15
SMOKE_IMPORTS = (
    "openprogram",
    "openprogram.interfaces.server.server",
    "openprogram.operations.worker.runner",
)


def say(text: str) -> None:
    print(time.strftime("%H:%M:%S"), text, flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Install a local commit into the stable OpenProgram App.")
    parser.add_argument("ref", nargs="?", default="dev", help="Git ref to install (default: dev)")
    parser.add_argument("--fast", action="store_true",
                        help=f"Set --observe {FAST_OBSERVE_SECONDS} and skip full data-copy trial when safe")
    parser.add_argument("--observe", type=int, default=None,
                        help=f"Post-switch observation window in seconds (default: {DEFAULT_OBSERVE_SECONDS})")
    parser.add_argument("--skip-trial", action="store_true",
                        help="Skip full data-copy trial after import smoke probe when no destructive migration")
    parser.add_argument("--install", metavar="COMMIT", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.observe is None:
        args.observe = FAST_OBSERVE_SECONDS if args.fast else DEFAULT_OBSERVE_SECONDS
    if args.observe < 0:
        parser.error("--observe must be >= 0")
    if args.fast:
        args.skip_trial = True
    return args


def git(where: Path, *arguments: str) -> str:
    done = subprocess.run(["git", "-C", str(where), *arguments], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"git {arguments[0]}: {done.stderr.strip()}")
    return done.stdout.strip()


def carry_over(ref: str) -> str:
    """``ref``'s files as one commit on top of ``local`` in the App's repository."""
    source = git(HERE, "rev-parse", "--verify", f"{ref}^{{commit}}")
    title = f"{git(HERE, 'log', '-1', '--format=%s', source)}\n\nThis computer's {source}"
    parent = git(REPO, "rev-parse", "--verify", "refs/heads/local^{commit}")
    marker = subprocess.check_output(
        [sys.executable, "-I", "-B", str(HERE / "scripts/publishing/migration_trailers.py"), source, parent, str(REPO)],
        cwd=HERE, text=True,
    ).strip()
    if marker:
        title += f"\n\n{marker}"
    # Without a parent, the fetch brings the files alone and none of this checkout's history.
    alone = git(HERE, "commit-tree", f"{source}^{{tree}}", "-m", title)
    git(HERE, "update-ref", PASSING, alone)
    try:
        git(REPO, "fetch", "--quiet", "--no-tags", str(HERE), PASSING)
    finally:
        git(HERE, "update-ref", "-d", PASSING)
    commit = git(REPO, "commit-tree", f"{alone}^{{tree}}", "-p", parent, "-m", title)
    git(REPO, "update-ref", PASSING, commit)
    return commit


def _smoke_probe(layout, version: str, *, timeout: float = 30.0) -> None:
    """Fast import check in the candidate's own venv before touching the live worker."""
    from openprogram.host._platform import runtime_layout as paths

    python = paths.venv_python(layout.version(version) / "venv")
    code = "; ".join(f"import {mod}" for mod in SMOKE_IMPORTS)
    done = subprocess.run([str(python), "-I", "-B", "-c", code], capture_output=True, text=True, timeout=timeout)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()[-1000:]
        raise RuntimeError(f"import smoke probe failed: {detail}")


def _can_skip_trial(layout, parent: str, version: str) -> bool:
    """Skip full data-copy trial only when the candidate declares no destructive migration."""
    from openprogram.operations.self_update.versions import store as versions

    previous_manifest = versions.read_manifest(layout, parent)
    candidate_manifest = versions.read_manifest(layout, version)
    return versions.destructive_migration(previous_manifest, candidate_manifest) is None


def _make_controller(switch_module, store, update_id: str, host, layout, *, observe: int, on_progress):
    """Build a SwitchController, supporting both new probation_seconds and older installed versions."""
    controller_cls = switch_module.SwitchController
    params = inspect.signature(controller_cls.__init__).parameters
    kwargs = {"on_progress": on_progress}
    if "probation_seconds" in params:
        kwargs["probation_seconds"] = observe
    else:
        switch_module.PROBATION_SECONDS = observe
    return controller_cls(store, update_id, host, layout, **kwargs)


def install(
    commit: str,
    *,
    observe: int = DEFAULT_OBSERVE_SECONDS,
    skip_trial: bool = False,
) -> int:
    """Runs in the installed version's own Python, whose update controller does the rest."""
    from openprogram.host._platform import runtime_layout as paths
    from openprogram.operations.self_update.control import official_update as updates
    from openprogram.operations.self_update.control import switch
    from openprogram.operations.self_update.control.switch import Failed, LiveHost, take_next
    from openprogram.operations.self_update.store import SelfUpdateStore
    from openprogram.operations.self_update.versions import build, pointer, store as versions

    started = time.monotonic()
    live_announced = False
    findings: list[str] = []

    def on_progress(stage: str, current: int, total: int) -> None:
        nonlocal live_announced
        if stage == "quiescing":
            say("Quiescing running worker")
        elif stage == "switching":
            say("Switching to candidate worker")
        elif stage == "live":
            live_announced = True
            say(f"Live on PID {current} (usable now); observing for {total}s...")

    class Host(LiveHost):
        def _trial_shell(self):
            return None  # The trial opens no App window on the user's screen.

        def note_recovery(self, line: str) -> None:
            super().note_recovery(line)
            findings.append(line.partition(": ")[2] or line)  # Without the id of the update.

        def trial(self, record, version: str) -> dict:
            if not skip_trial:
                report = super().trial(record, version)
                findings.extend(report["notes"])
                return report
            try:
                _smoke_probe(self.layout, version)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                raise Failed(str(exc)) from exc
            return {
                "isolation": "smoke",
                "checks": ["import_smoke"],
                "notes": ["full data-copy trial skipped for local checkout deploy"],
            }

    class LocalAttempts(updates._Attempts):
        def _controller(self):
            return _make_controller(
                switch, self.store, str(self.update_id), self.host, self.layout,
                observe=observe, on_progress=on_progress,
            )

    paths.apply_base_environment()
    running = paths.current_runtime()
    layout, store = running.layout, SelfUpdateStore()
    updates.free_slot(store)
    busy = updates._busy(store)
    if busy:
        say(f"Update {busy} is running; try again when it finishes.")
        return 1
    parent = pointer.read_or_recover(layout).version
    request_kwargs = dict(
        update_id=updates.mint_update_id(),
        commit=commit,
        parent=parent,
        built_by="this computer's checkout",
    )
    if skip_trial and "incremental_assets" in inspect.signature(build.BuildRequest).parameters:
        request_kwargs["incremental_assets"] = True
    request = build.BuildRequest(**request_kwargs)

    def sealed_version() -> str | None:
        # A retry of --install must refer to exactly the same local commit and running parent.
        for item in versions.list_versions(layout):
            if (item.get("commit"), item.get("parent"), item.get("built_by")) != (commit, parent, request.built_by):
                continue
            if versions.changed_files(layout.version(item["id"]), item["base"]):
                raise SystemExit("The sealed build changed on disk. Run a fresh update.")
            return item["id"]
        return None

    build_started = time.monotonic()
    version = sealed_version()
    if version is None:
        say(f"Building on {parent}")
        try:
            version = build.build_version(layout, request).version
        except subprocess.TimeoutExpired as exc:
            # Git can time out removing the temporary checkout after the atomic seal.
            if exc.cmd[:4] != ["git", "worktree", "remove", "--force"]:
                raise
            version = sealed_version()
            if version is None:
                raise
            say("Temporary checkout cleanup timed out. Verified the sealed build.")
    build_elapsed = time.monotonic() - build_started

    if skip_trial and not _can_skip_trial(layout, parent, version):
        say(f"Built {version} in {build_elapsed:.1f}s; destructive migration present, running full trial")
        skip_trial = False
    elif skip_trial:
        say(f"Built {version} in {build_elapsed:.1f}s; running import smoke probe (trial skipped)")
    else:
        say(f"Built {version} in {build_elapsed:.1f}s; trying it on a copy of the data")

    host = Host(store, layout)
    steps = LocalAttempts(store, layout, host, running.version, on_progress=on_progress)
    trial_started = time.monotonic()
    verdict = steps.trial(version)
    trial_elapsed = time.monotonic() - trial_started
    if verdict.passed:
        say(f"{'Smoke probe' if skip_trial else 'The trial'} passed in {trial_elapsed:.1f}s; switching (observe={observe}s)")
        original_probation = switch.PROBATION_SECONDS
        try:
            verdict = steps.activate(version)
        finally:
            switch.PROBATION_SECONDS = original_probation
        if verdict.passed and not live_announced:
            pid = host.running_worker()
            if pid is not None:
                say(f"Live on PID {pid} (usable now); observation complete ({observe}s)")
    total_elapsed = time.monotonic() - started
    say(
        f"The App runs {pointer.read_or_recover(layout).version} in {total_elapsed:.1f}s"
        + ("" if verdict.passed else f". Not installed: {verdict.reason}")
    )
    # They do not stop the update of a version somebody else released, but the change that made something worse is here.
    if findings:
        say("What the checks found:")
        for finding in findings:
            say(f"  {finding}")
    host.retention()
    take_next(store)
    return 0 if verdict.passed else 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.install is not None:
        return install(args.install, observe=args.observe, skip_trial=args.skip_trial)
    fields = dict(line.partition("=")[::2] for line in (STORE / "current").read_text(encoding="utf-8").splitlines())
    python = STORE / "versions" / fields["version"] / "venv" / "bin" / "python"
    subprocess.run(["sh", str(HERE / "scripts/git-hooks/install.sh")], check=False)
    carry_started = time.monotonic()
    commit = carry_over(args.ref)
    say(f"Prepared {commit[:12]} from {args.ref} in {time.monotonic() - carry_started:.1f}s")
    command = [str(python), "-I", "-B", str(Path(__file__).resolve()), "--install", commit, "--observe", str(args.observe)]
    if args.skip_trial:
        command.append("--skip-trial")
    try:
        # Not from this checkout, whose ``openprogram`` is not the installed one.
        return subprocess.run(command, cwd=os.sep).returncode
    finally:
        git(REPO, "update-ref", "-d", PASSING)


if __name__ == "__main__":
    raise SystemExit(main())
