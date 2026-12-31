"""Take one change to a sealed version and switch to it, from the old version.

This module runs out of process, from the version that was current when the
update was prepared, so a changed updater applies only from the next switch.
Everything it does to the outside world goes through a :class:`LiveHost`.

The phase in ``state.json`` says how far an update got; ``switch.json`` in the
update directory records what happened inside ``activating`` and ``verifying``.
A controller that dies is restarted and carries on from those two files, and
each step is safe to repeat.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
import errno
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

from ..store import SelfUpdateStore, is_candidate_worker
from ..types import ConcurrentUpdateError, UpdatePhase, UpdateRecord, is_held, is_terminal
from openprogram.host._platform import runtime_layout as paths
from ..versions import impact as impacts
from ..versions import pointer as pointers
from ..versions import store as sealed
from ..versions.removal import remove_tree
from openprogram.host._platform.runtime_layout import Layout
from openprogram.host._platform.served_version import needed_by_worker
from .held_turns import count as count_held
from .maintenance import enter_maintenance, leave_maintenance
from .rollback_intent import RECOVERY_SECONDS, begin_rollback
from openprogram.host._platform import filesystem
from openprogram.host._platform.process_ownership import run_with_deadline

_log = logging.getLogger(__name__)

JOURNAL = "switch.json"
# The process controlling an update says who it is here, once, while it holds the update.
CONTROLLER = "controller.json"
# The running shell says where it is here, and is asked to relaunch there.
SHELL_RECORD = "shell.json"
SHELL_RELAUNCH = "shell-relaunch"
SHELL_HANDSHAKE_SECONDS = 90.0 if os.name == "nt" else 30.0
CHECKPOINT_REQUESTED = "checkpoint-requested"
# A controller just launched has this long to say who it is before it is launched again.
CONTROLLER_START_SECONDS = 30.0
TURN_RELEASE_SECONDS = 1800
QUIET_SECONDS = 600
INTERACTIVE_QUIESCE_SECONDS = 15
QUIESCE_LIMIT_SECONDS = 1800
#: How long the running version gets to answer before it is replaced.
OLD_PROBE_SECONDS = 300
#: The same for a release, which goes on without an answer.
RELEASE_OLD_PROBE_SECONDS = 60
MAINTENANCE_SECONDS = 2400
START_SECONDS = 120
#: How long a running worker gets to take a version over before it is started on it instead.
TAKEOVER_SECONDS = 20
MIGRATION_LIMIT_SECONDS = 1800
# Longer than every check after the switch together can take.
POINTER_PROBATION_SECONDS = 1200
VERIFY_LIMIT_SECONDS = RECOVERY_SECONDS  # 390 s
PROBATION_SECONDS = 120
PROBATION_POLL_SECONDS = 5.0
# A restart of the worker during probation is not the version failing; more than these are.
PROBATION_RESTARTS = 2
COMMIT_ATTEMPTS = 5
ROLLBACK_WRITE_SECONDS = 30
MAX_REBASES = 3
_ERROR_LIMIT = 2000


# The stores that are not databases and that a version's migration can rewrite.
SNAPSHOT_FOLDERS = ("conversations", "projects", "sessions", "functions", "memory", "active")


def _write_text_atomic(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a sibling temp file and Windows sharing-safe replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(text)
        filesystem.replace_file(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _clear(target: Path) -> None:
    """Delete an earlier copy, its read-only files (Git's objects) included."""
    def remove() -> None:
        remaining = remove_tree(target)
        if remaining:
            raise PermissionError(errno.EACCES, "an earlier copy could not be deleted", remaining[0])

    filesystem.retry_sharing_violation(remove)


def _copy_tree(source: Path, target: Path) -> None:
    """Copy a folder, as a copy-on-write clone where the file system can make one."""
    # A copy's own path is longer than what it copies: files below it can pass Windows' MAX_PATH.
    source, target = filesystem.deep_directory(source), filesystem.deep_directory(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    _clear(target)  # A resumed switch repeats this, and cp would nest inside an existing copy.
    clone = {"darwin": ["cp", "-c", "-R"]}.get(sys.platform) or (
        ["cp", "--reflink=auto", "-R"] if sys.platform.startswith("linux") else None)
    if clone is not None and subprocess.run([*clone, str(source), str(target)], capture_output=True).returncode == 0:
        return
    _clear(target)
    filesystem.copy_tree(source, target)


class Failed(RuntimeError):
    """A step failed; the phase it failed in decides what happens next."""


class RebaseConflict(Failed):
    def __init__(self, reason: str, files: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.files = files


WINDOWS_NOTE = ("Windows is unverified for this update path, and has no OS sandbox for a trial: the temporary "
                "data directory, the separate port and the sanitized copy are the only isolation.")


def owns(record: UpdateRecord) -> bool:
    """Whether this update runs under the ``versions`` backend."""
    return bool(record.request.controller_version)


def installs_release(record: UpdateRecord) -> bool:
    """Whether this update installs an official release or a kept version, not a change made here.

    The owner cannot repair a release, so a check that fails for a reason of
    this computer would refuse every release for good. Such an update ends
    only over what shows that the version does not serve; everything else is
    written down (``recovery.log``, the trial's notes) and the switch, which
    goes back by itself, decides.
    """
    return record.request.kind in ("official", "undo_to")


def is_rescue(record: UpdateRecord) -> bool:
    """Whether the new version installs itself because the running one could not install it."""
    return record.state.detail.get("rescue") is True


def candidate_version(record: UpdateRecord) -> str:
    return record.request.candidate_version or str(record.state.detail.get("candidate_version") or "")


def candidate_commit(record: UpdateRecord) -> str:
    """The commit actually built: rebasing lands the request under another SHA."""
    return str(record.state.detail.get("landed_sha") or record.request.candidate_sha)


def result_summary(record: UpdateRecord) -> dict | None:
    """What this backend adds to the status of one of its updates."""
    if not owns(record):
        return None
    detail = record.state.detail
    summary = {key: detail[key] for key in (
        "candidate_version", "landed_sha", "rebases", "reason", "turn_check", "held_turns", "backup", "trial",
    ) if key in detail}
    if os.name == "nt":
        summary["windows_note"] = WINDOWS_NOTE
    return summary


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class CommitIncomplete(RuntimeError):
    """A commit step failed. The controller exits abnormally and resumes it."""


class LiveHost:
    """The controller's effects on this machine."""

    def __init__(self, store: SelfUpdateStore, layout: Layout) -> None:
        self.store, self.layout = store, layout
        self.state_dir = store.root.parent

    # Git ----------------------------------------------------------------

    def _git(self, cwd: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
        from ..official.repository import repeat_refused_write

        return repeat_refused_write(args[0], lambda: run_with_deadline(
            [
                "git",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.longpaths=true",
                "-C",
                str(cwd),
                *args,
            ],
            encoding="utf-8", errors="replace", text=True, timeout=timeout,
            env={**os.environ, "GIT_EDITOR": "true", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}))

    def local_tip(self) -> str:
        result = self._git(self.layout.repo, "rev-parse", "--verify", "refs/heads/local^{commit}")
        if result.returncode != 0:
            raise Failed("the local line cannot be read")
        return result.stdout.strip()

    def worktree(self, record: UpdateRecord) -> Path | None:
        from openprogram.state.worktree.manager import get_manager

        if not record.request.task:
            return None
        entry = get_manager().get_worktree(record.request.worktree_id)
        if entry is None:
            raise Failed("the task's worktree is no longer registered")
        return Path(entry.worktree_path)

    def is_based_on(self, record: UpdateRecord, commit: str, base: str) -> bool:
        tree = self.worktree(record)
        return tree is None or self._git(tree, "merge-base", "--is-ancestor", base, commit).returncode == 0

    def rebase(self, record: UpdateRecord, onto: str) -> str:
        tree = self.worktree(record)
        if tree is None:
            raise Failed("this update has no worktree to rebase")
        result = self._git(tree, "rebase", onto, timeout=300)
        if result.returncode != 0:
            files = tuple(line for line in self._git(tree, "diff", "--name-only", "--diff-filter=U").stdout.splitlines() if line)
            self._git(tree, "rebase", "--abort")
            raise RebaseConflict(f"the change does not rebase cleanly onto {onto[:10]}", files)
        return self._git(tree, "rev-parse", "HEAD").stdout.strip()

    def move_local(self, commit: str, expected: str, version: str) -> None:
        """Commit the switch to history; repeating it is harmless."""
        if self.local_tip() != commit:
            result = self._git(self.layout.repo, "update-ref", "refs/heads/local", commit, expected)
            if result.returncode != 0:
                raise Failed(f"the local line did not move: {result.stderr.strip()[:300]}")
        self._pin_version(commit, version)

    def go_back_local(self, update_id: str, commit: str, expected: str, version: str) -> None:
        """``local`` moves off its line (an undo, or a release): the old tip is saved first."""
        from . import undo

        undo.commit_going_back(self.layout, update_id, commit, expected_tip=expected)
        self._pin_version(commit, version)

    def _pin_version(self, commit: str, version: str) -> None:
        result = self._git(self.layout.repo, "update-ref", f"refs/openprogram/version/{version}", commit)
        if result.returncode != 0:
            raise Failed(f"the version ref was not written: {result.stderr.strip()[:300]}")

    def backup_repo(self) -> None:
        """A failed bundle costs a backup, never the switch."""
        directory = self.layout.root / "repo-backups"
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.bundle"
        result = self._git(self.layout.repo, "bundle", "create", str(target), "refs/heads/local", timeout=600)
        if result.returncode != 0:
            _log.warning("repository backup failed: %s", result.stderr.strip()[:300])
        failed = [target] if result.returncode != 0 else []
        for old in [*failed, *sorted(set(directory.glob("*.bundle")) - set(failed))[:-3]]:
            with suppress(OSError):  # One a scanner holds goes with the next backup.
                filesystem.remove_file(old)

    # Build and trial ------------------------------------------------------

    def build(self, record: UpdateRecord, commit: str, parent: str) -> str:
        from ..versions.build import BuildRequest, build_version

        built = build_version(self.layout, BuildRequest(
            update_id=record.request.update_id, commit=commit, worktree=self.worktree(record),
            parent=parent or None, built_by=record.request.controller_version,
        ))
        return built.version

    def trial(self, record: UpdateRecord, version: str) -> dict:
        from ..trial.engine import ENVIRONMENT_CHECKS, TrialRequest, plan_tests, run_trial
        from ..trial.verifier import run_verifier

        def verify(instance, baseline) -> dict:
            current = self.store.load(record.request.update_id)
            return run_verifier(self.store, current, instance, live=self._target(), host_pid=instance.process.pid,
                                doctor_baseline=baseline)

        # The verifier is a Job in the conversation that asked for the change;
        # an official release has no such conversation, so it skips this check.
        conversational = (self.store.root / record.request.update_id / "verifier-config.json").is_file()
        shell = self._trial_shell()
        result = run_trial(TrialRequest(
            layout=self.layout, record=record, store=self.store, candidate=version,
            previous=pointers.read_or_recover(self.layout).version, live_state=self.state_dir,
            worktree=self.worktree(record), tests=plan_tests(self.store, record) if conversational else (),
            verifier=verify if conversational else None,
            shell_executable=shell,
            advisory=ENVIRONMENT_CHECKS if installs_release(record) else frozenset(),
        ))
        report = {"isolation": result.isolation, "checks": list(result.checks), "notes": list(result.notes),
                  "evidence": str(result.evidence) if result.evidence else None}
        if result.backup:
            report["backup"] = True
        if not result.passed:
            reason = f"{result.failed_check}: {result.reason}"
            if not is_rescue(record):
                raise Failed(reason)
            # The last route in: the switch itself, which goes back, is the check.
            report.update(untested=reason, backup=True)
        return report

    def impact(self, version: str) -> impacts.Impact:
        """What switching the worker and the App that run now to ``version`` restarts."""
        shell = self._running_shell()
        return impacts.between(self.layout, pointers.read_or_recover(self.layout).version, version,
                               shell=None if shell is None else str(shell.get("versionId") or ""))

    def takes_over(self) -> bool:
        """Whether the running worker follows the pointer by itself; one that does says what it serves."""
        return bool(needed_by_worker(self.layout))

    # Tasks ----------------------------------------------------------------

    def wait_idle(self, until: float) -> bool:
        from .supervisor import _wait_for_quiescence

        return _wait_for_quiescence(until)

    def request_checkpoint(self, record: UpdateRecord) -> None:
        """Ask the worker to pause what is running; it does so at its next pass."""
        path = self.store.root / record.request.update_id / CHECKPOINT_REQUESTED
        self.store._write_json(path, {"schema": 1, "at": time.time()})

    # Probes ---------------------------------------------------------------

    def _target(self, baseline: dict[str, bool] | None = None, *, advisory: bool = False):
        from openprogram.host.security.backend_endpoint import read_active_web_access
        from ..verification.system_probe import ProbeTarget

        return ProbeTarget(port=read_active_web_access(self.state_dir).port, state_dir=self.state_dir,
                           doctor_baseline={} if baseline is None else baseline, doctor_advisory=advisory)

    def _report_doctor(self, record: UpdateRecord, gate: dict) -> dict:
        """Write down the rows that got worse, and give back the gate in its stored form."""
        regressed = gate.pop("doctor_regressed", None)
        if regressed:
            self.note_recovery(f"{record.request.update_id}: worse in doctor after the switch: {', '.join(regressed)}")
        return gate

    def _subsystems(self, observation: dict) -> dict:
        body = json.loads(observation["body"])
        value = body.get("subsystems")
        return value if isinstance(value, dict) else {}

    def probe_old(self, record: UpdateRecord) -> dict:
        """The old version's reference. Only health or identity failing stops the update.

        One probe reads it all: the doctor rows it checks are the baseline.
        The old version is waited on, not timed: it is the one being
        replaced, often for being slow, and a slow answer is still one a
        rollback can return to. A release does not need it to answer at all: a
        version that stopped working is the one that most needs replacing.
        """
        from openprogram.host.security.backend_endpoint import OwnerAuthError
        from ..verification.system_probe import SystemProbeError, _probe_system

        seconds = OLD_PROBE_SECONDS if not installs_release(record) else RELEASE_OLD_PROBE_SECONDS
        try:
            target = self._target()
            probe = _probe_system(record, None, seconds, "/api/diagnostics", 1_048_576,
                                  target=target, patient=True)
        except (SystemProbeError, OwnerAuthError, OSError, ValueError) as exc:
            if not isinstance(exc, SystemProbeError) or str(exc).rsplit(": ", 1)[-1] in {"owner_auth", "identity", "health"}:
                if installs_release(record):
                    return self._unanswered(record, exc)
                raise Failed(f"the running version does not answer, so a rollback would have nothing to return to: {exc}") from exc
            probe = _probe_system(record, None, OLD_PROBE_SECONDS, "/api/diagnostics", 1_048_576,
                                  target=target, through_health=True, patient=True)
        return {"gate": probe["system_gate"], "doctor": probe["doctor"],
                "subsystems": self._subsystems(probe["observation"])}

    def _unanswered(self, record: UpdateRecord, error: Exception) -> dict:
        """The reference when the running version answers nothing: who it is, from its manifest."""
        self.note_recovery(f"{record.request.update_id}: updating a version that does not answer: {error}")
        manifest = sealed.read_manifest(self.layout, pointers.read_or_recover(self.layout).version)
        gate = {"schema": 1, "candidate_sha": str(manifest["commit"]), "attempt": record.state.attempt,
                "worker_pid": 0, "verified_at": time.time(), "checks": {}}
        return {"gate": gate, "doctor": {}, "subsystems": {}, "unanswered": str(error)[:_ERROR_LIMIT]}

    def stop_worker(self) -> None:
        from openprogram.operations.worker.lifecycle import stop_worker

        # A service that cannot be asked to stop leaves the process itself.
        if stop_worker(prefer_service=True) != 0 and stop_worker(prefer_service=False) != 0:
            raise Failed("the worker did not stop")

    def start_worker(self) -> None:
        from ..delivery.controller import worker_environment
        from openprogram.operations.worker.lifecycle import spawn_detached

        if spawn_detached(prefer_service=True, environment=worker_environment(store=self.store)) != 0:
            raise Failed("the worker did not start")

    def running_worker(self) -> int | None:
        from openprogram.host.worker.process import current_worker_pid

        return current_worker_pid()

    def prepare_successor(self) -> bool:
        """Start the version the pointer names beside the running worker; whether it is ready."""
        from ..delivery.controller import worker_environment
        from openprogram.operations.worker.lifecycle import prepare_successor

        return prepare_successor(environment=worker_environment(store=self.store))

    def hand_over(self) -> bool:
        from openprogram.operations.worker.lifecycle import hand_over

        return hand_over()

    def snapshot_databases(self, update_id: str) -> str:
        """Copy every store a migration can rewrite, before a destructive migration runs.

        Nothing writes meanwhile, so the folders, with the record of each
        conversation, and ``revisions.jsonl`` beside them are copied as files; each
        other database is then replaced by a consistent backup. The lists made from
        those records are left out: ``versions restore-data`` has them made again.
        """
        from openprogram.runtime.execution.store.run_records import RunRecords
        from ..trial.data_copy import DERIVED

        # The copies lie deeper than the data, some of them past Windows' MAX_PATH.
        state = filesystem.deep_directory(self.state_dir)
        target = state / "backups" / f"pre-switch-{update_id}"
        target.mkdir(parents=True, exist_ok=True)
        for name in SNAPSHOT_FOLDERS:
            if (state / name).is_dir():
                _copy_tree(state / name, target / name)
        revisions = RunRecords(state).global_path
        if revisions.is_file():
            shutil.copy2(revisions, target / revisions.name)
        backups, root = state / "backups", filesystem.deep_directory(self.layout.root)
        for source in (*state.rglob("*.db"), *(path for path in state.glob("*.sqlite") if path.name not in DERIVED)):
            if backups in source.parents or root in source.parents:
                continue
            relative = source.relative_to(state)
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            damaged = False
            origin = sqlite3.connect(filesystem.read_only_database_uri(source), uri=True, timeout=30)
            try:
                copy = sqlite3.connect(destination, timeout=30)
                try:
                    origin.backup(copy)
                except sqlite3.DatabaseError:
                    damaged = True  # A damaged database is kept as the file it is.
                finally:
                    copy.close()
            finally:
                origin.close()
            if damaged:
                shutil.copy2(source, destination)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{destination}{suffix}")
                filesystem.retry_sharing_violation(lambda p=sidecar: p.unlink(missing_ok=True))
        config = state / "config.json"
        if config.is_file():
            shutil.copy2(config, target / "config.json")
        return filesystem.plain_path(target)

    def is_up(self, record: UpdateRecord, commit: str, *, loaded: bool = True) -> int | None:
        """The worker's pid once it answers with this identity; with ``loaded``, only one started on it."""
        from openprogram.host.security.backend_endpoint import OwnerAuthError
        from ..verification.system_probe import SystemProbeError, _probe_system

        try:
            gate = _probe_system(record, commit, 20, require_loaded=loaded, target=self._target(), through_health=True)
        except (SystemProbeError, OwnerAuthError, OSError, ValueError):
            return None  # A worker still starting has not written its access file yet.
        return gate["worker_pid"]

    def migrating(self, version: str) -> bool:
        """Whether a store is still migrating: its marker names a process that still runs."""
        return sealed.migrating_process(self.layout.migrating(version)) is not None

    def probe_candidate(self, record: UpdateRecord, version: str, commit: str, reference: dict, *,
                        loaded: bool = True) -> dict:
        """Observe the candidate under the regression rule; of a release only what keeps it from serving counts."""
        from ..verification.system_probe import SystemProbeError, _probe_system

        release = installs_release(record)
        answer_by = time.monotonic() + START_SECONDS
        expected = [
            name for name, value in (reference.get("subsystems") or {}).items()
            if not str(name).startswith("channel:")
            and isinstance(value, dict)
            and value.get("status") == "running"
        ]
        deadline = time.monotonic() + 60.0
        probe: dict[str, Any]
        while True:
            try:
                probe = _probe_system(record, commit, 60, "/api/diagnostics", 1_048_576, require_loaded=loaded,
                                      target=self._target(reference.get("doctor") or {}, advisory=release), patient=True)
            except SystemProbeError:
                if not release or time.monotonic() >= answer_by:
                    raise
                time.sleep(1.0)
                continue
            body = json.loads(probe["observation"]["body"])
            if body.get("runtime_version") not in (None, version):
                raise Failed(f"the running version is {body.get('runtime_version')}, not {version}")
            current = self._subsystems(probe["observation"])
            pending_subsystems = any(
                (not isinstance(current.get(name), dict) or current[name].get("status") == "deferred")
                for name in expected
            )
            if (body.get("boot_complete") is not False and not pending_subsystems) or time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        try:
            self.compare_subsystems(reference, current)
        except Failed as exc:
            if not release:
                raise
            self.note_recovery(f"{record.request.update_id}: {exc}")
        return self._report_doctor(record, probe["system_gate"])

    @staticmethod
    def compare_subsystems(reference: dict, current: dict) -> None:
        for name, value in (reference.get("subsystems") or {}).items():
            if str(name).startswith("channel:"):
                continue
            if isinstance(value, dict) and value.get("status") == "running":
                state = current.get(name)
                if not isinstance(state, dict) or state.get("status") != "running":
                    raise Failed(f"{name} stopped running after the switch")

    def probe_restored(self, record: UpdateRecord, revision: str, reference: dict) -> dict:
        """Wait for the previous version to answer again. It was just started, so the first refusals say nothing."""
        from openprogram.host.security.backend_endpoint import OwnerAuthError
        from ..verification.system_probe import SystemProbeError, probe_instance

        deadline = time.monotonic() + START_SECONDS
        while True:
            try:
                target = self._target(reference.get("doctor") or {}, advisory=True)
                return self._report_doctor(record, probe_instance(record, target, revision=revision, timeout=60))
            except (SystemProbeError, OwnerAuthError, OSError, ValueError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1.0)

    def turn_check(self, record: UpdateRecord) -> str:
        """A real Agent turn on the candidate, run by its worker."""
        from ..verification.system_probe import SystemProbeError, _probe_system, post_worker

        try:
            body = post_worker(f"/api/self-updates/{record.request.update_id}/turn-check", self._target(), timeout=180)
        except SystemProbeError:
            _probe_system(record, None, 15, target=self._target(), through_health=True)
            return "inconclusive"
        outcome = body.get("outcome")
        if outcome == "failed":
            raise Failed(f"the agent loop failed on the new version: {str(body.get('error'))[:500]}")
        return "ok" if outcome == "ok" else "inconclusive"

    def probation(self, record: UpdateRecord, version: str, commit: str, pid: int, reference: dict, until: float) -> None:
        """Hold the candidate under watch until ``until``.

        A release may miss answers (a busy computer, one that slept) and may
        have its worker restarted by its owner; it fails by staying silent or
        by restarting again and again.
        """
        from openprogram.host.security.backend_endpoint import OwnerAuthError
        from ..verification.system_probe import SystemProbeError, _probe_system

        release = installs_release(record)
        restarts, silent_since = 0, None
        while time.time() < until or silent_since is not None:
            if pointers.read(self.layout).version != version:
                raise Failed("the pointer left the candidate during probation")
            try:
                probe = _probe_system(record, commit, 30, "/api/diagnostics", 1_048_576, require_loaded=True,
                                      target=self._target(), through_health=True)
            except (SystemProbeError, OwnerAuthError, OSError, ValueError) as exc:
                if not release:
                    raise
                silent_since = silent_since or time.monotonic()
                if time.monotonic() - silent_since >= START_SECONDS:
                    raise Failed(f"the new version stopped answering: {exc}") from exc
                time.sleep(PROBATION_POLL_SECONDS)
                continue
            silent_since = None
            if probe["system_gate"]["worker_pid"] != pid:
                restarts += 1
                if not release or restarts > PROBATION_RESTARTS:
                    raise Failed("the worker restarted during probation")
                pid = probe["system_gate"]["worker_pid"]
            if not release:
                self.compare_subsystems(reference, self._subsystems(probe["observation"]))
            time.sleep(min(PROBATION_POLL_SECONDS, max(0.0, until - time.time())))

    def _running_shell(self) -> dict | None:
        """What the open desktop shell recorded about itself; ``None`` when none is open."""
        from openprogram.host._platform.processes import process_alive

        try:
            shell = _read_json(self.layout.root / SHELL_RECORD)
            return shell if isinstance(shell.get("pid"), int) and process_alive(shell["pid"]) else None
        except (OSError, ValueError, AttributeError):
            return None

    def _trial_shell(self) -> Path | None:
        """The App a candidate's desktop code is tried in: a shell staged for the next restart, else the open one."""
        from ..official import shell as shells

        staged = shells.read_staged(self.layout)
        if staged and staged.get("executable"):
            executable = Path(str(staged.get("path") or "")) / str(staged["executable"])
            if executable.is_file():
                return executable
        shell = self._running_shell()
        return None if shell is None else Path(str(shell.get("executable")))

    def shell_handshake(self, record: UpdateRecord, version: str) -> None:
        """Have the open shell run the new desktop code, and wait for it to load.

        Restart to update starts the App again as soon as the new worker
        answers, so by now the open shell usually runs this version already:
        its own handshake is the answer and nothing is relaunched. A shell
        still on the previous desktop code is asked to relaunch.
        """
        failed = self.layout.boot / f"{version}.desktop-failed"
        if failed.exists():
            raise Failed("the desktop shell could not load the new version")
        shell = self._running_shell()
        if shell is None:
            return  # A CLI install, or the App is closed: nothing to relaunch.
        ready = self.layout.boot / f"{version}.desktop-ready"
        if shell.get("versionId") == version:
            self._await_handshake(ready, failed, shell["pid"],
                                  START_SECONDS if installs_release(record) else SHELL_HANDSHAKE_SECONDS)
            return
        ready.unlink(missing_ok=True)
        request = self.layout.root / SHELL_RELAUNCH
        _write_text_atomic(request, f"{version}\n")
        # The App shows its window again when it has loaded, which activates
        # it. A user who is in another application keeps the front.
        from openprogram.host._platform import front
        front.watch_for(front.bundles(*front.APP_BUNDLES), SHELL_HANDSHAKE_SECONDS)
        deadline = time.monotonic() + SHELL_HANDSHAKE_SECONDS
        try:
            while time.monotonic() < deadline:
                if failed.exists():
                    raise Failed("the desktop shell could not load the new version")
                try:
                    handshake = _read_json(ready)
                except (OSError, ValueError):
                    handshake = {}
                if handshake.get("main_ready") and handshake.get("window_loaded"):
                    return
                time.sleep(0.5)
        finally:
            filesystem.retry_sharing_violation(lambda: request.unlink(missing_ok=True))
        if installs_release(record):
            # An App that did not relaunch in time runs its previous code until its next start, which tries this one.
            self.note_recovery(f"{record.request.update_id}: the open App did not start again in time")
            return
        raise Failed(f"the desktop shell did not load the new version within {int(SHELL_HANDSHAKE_SECONDS)} seconds")

    def _await_handshake(self, ready: Path, failed: Path, pid: int, seconds: float) -> None:
        """Wait for the handshake of the shell ``pid``, which already runs this version."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if failed.exists():
                raise Failed("the desktop shell could not load the new version")
            try:
                handshake = _read_json(ready)
            except (OSError, ValueError):
                handshake = {}
            if handshake.get("pid") == pid and handshake.get("main_ready") and handshake.get("window_loaded"):
                return
            time.sleep(0.5)
        raise Failed(f"the desktop shell did not load the new version within {int(seconds)} seconds")

    def release_shell(self, version: str) -> None:
        """After a rollback, a shell running ``version``'s desktop code starts again on the restored one."""
        shell = self._running_shell()
        if shell is not None and shell.get("versionId") == version:
            _write_text_atomic(self.layout.root / SHELL_RELAUNCH, f"{version}\n")

    def retention(self) -> None:
        from ..versions import retention

        retention.run(self.layout, self.state_dir)

    def note_recovery(self, line: str) -> None:
        with open(self.layout.recovery_log, "a", encoding="utf-8") as stream:
            stream.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n")


class SwitchController:
    """Drive one update from its durable phase to a terminal phase."""

    def __init__(
        self,
        store: SelfUpdateStore,
        update_id: str,
        host: Any,
        layout: Layout,
        *,
        interactive: bool = False,
        on_progress=None,
        probation_seconds: float | None = None,
    ) -> None:
        self.store, self.update_id, self.host, self.layout = store, update_id, host, layout
        self.interactive = interactive
        self.on_progress = on_progress
        self.probation_seconds = probation_seconds
        self.directory = store.root / update_id
        self.journal_path = self.directory / JOURNAL

    # Durable state ---------------------------------------------------------

    def _record(self) -> UpdateRecord:
        return self.store.load(self.update_id)

    def _journal(self) -> dict:
        try:
            return _read_json(self.journal_path)
        except (OSError, ValueError):
            return {}

    def _note(self, **changes: Any) -> dict:
        journal = {**self._journal(), **changes}
        self.store._write_json(self.journal_path, journal)
        return journal

    def _move(self, target: UpdatePhase, **changes: Any) -> None:
        record = self._record()
        self.store.transition(self.update_id, target, expected_phase=record.state.phase,
                              detail={**record.state.detail, **changes})

    def _end(self, target: UpdatePhase, reason: str, **changes: Any) -> None:
        self._move(target, reason=reason[:_ERROR_LIMIT], error=reason[:_ERROR_LIMIT], **changes)

    def _reopen_admission(self) -> None:
        leave_maintenance(self.update_id)
        filesystem.remove_file(self.layout.root / "switching")

    def _announce_switch(self, *, deadline: float) -> None:
        """Tell the App that the worker and the pointer may name different versions until ``deadline``."""
        self.layout.root.mkdir(parents=True, exist_ok=True)
        filesystem.write_json_atomic(
            self.layout.root / "switching",
            {"pid": os.getpid(), "deadline": deadline, "update_id": self.update_id},
            indent=None,
            trailing_newline=True,
        )

    def _close_admission(self, *, deadline: float) -> None:
        self._announce_switch(deadline=deadline)
        enter_maintenance(self.update_id, deadline=deadline)

    # The phases --------------------------------------------------------------

    def _preparing(self) -> None:
        record = self._record()
        if record.request.kind == "official":
            self._end(UpdatePhase.ABORTED, "the preparing official update exited before completing")
            return
        deadline = record.request.created_at + TURN_RELEASE_SECONDS
        while record.state.phase is UpdatePhase.PREPARING:
            if time.time() >= deadline:
                self._end(UpdatePhase.ABORTED, "the turn that requested this update never finished")
                return
            time.sleep(0.2)
            record = self._record()

    def _building(self) -> None:
        record = self._record()
        commit = candidate_commit(record)
        base = str(record.state.detail.get("base_sha") or self.host.local_tip())
        changes: dict[str, Any] = {"base_sha": base}
        if commit != base and not self.host.is_based_on(record, commit, base):
            commit = self.host.rebase(record, base)
            self.store.rebind_candidate(self.update_id, commit)
        running = paths.current_runtime()
        version = self.host.build(record, commit, running.version if running else record.request.controller_version)
        self._move(UpdatePhase.TRIAL, landed_sha=commit, candidate_version=version, **changes)

    def _trial(self) -> None:
        record = self._record()
        try:
            result = self.host.trial(record, candidate_version(record))
        except Exception as exc:  # noqa: BLE001 - any failure leaves the live instance untouched.
            raise Failed(f"the trial failed: {exc}") from exc
        self._move(UpdatePhase.READY, trial=result if isinstance(result, dict) else {},
                   impact=self.host.impact(candidate_version(record)).to_dict())

    def _ready(self) -> None:
        record = self._record()
        base = str(record.state.detail.get("base_sha") or record.request.base_sha)
        local = self.host.local_tip()
        if local == base:
            self._move(UpdatePhase.QUIESCING)
            return
        rebases = int(record.state.detail.get("rebases") or 0) + 1
        if rebases > MAX_REBASES:
            raise Failed("the local line kept moving; the change was rebased three times")
        commit = self.host.rebase(record, local)
        self.store.rebind_candidate(self.update_id, commit)
        self._retire_trial_evidence(rebases)
        self._move(UpdatePhase.BUILDING, landed_sha=commit, base_sha=local, rebases=rebases)

    def _retire_trial_evidence(self, rebases: int) -> None:
        """A new trial issues a new grant, so the previous one moves aside."""
        attempt = self._record().state.attempt
        names = [f"verifier-grant-{attempt}.json", f"verifier-result-{attempt}.json", "observations"]
        keep = self.directory / f"rebase-{rebases}"
        for name in names:
            source = self.directory / name
            if source.exists():
                keep.mkdir(exist_ok=True)
                filesystem.replace_file(source, keep / name)

    def _quiescing(self) -> None:
        record = self._record()
        if self.on_progress is not None:
            self.on_progress("quiescing", 0, 0)
        # What runs may have changed since the trial, so this is what decides.
        impact = self.host.impact(candidate_version(record))
        in_place = not impact.restarts_worker and self.host.takes_over()
        if in_place:
            pass  # Nothing stops, so nothing has to be waited for or paused.
        elif self.interactive:
            self.host.request_checkpoint(record)
            if not self._idle(time.time() + INTERACTIVE_QUIESCE_SECONDS):
                _log.warning("tasks still running on interactive restart; checkpointed for resume")
        else:
            entered = record.state.updated_at
            if not self._idle(entered + QUIET_SECONDS):
                self.host.request_checkpoint(record)
                if not self._idle(entered + QUIESCE_LIMIT_SECONDS):
                    raise Failed("tasks were still running after 30 minutes")
        record = self._record()
        reference = self.host.probe_old(record)
        present = pointers.read_or_recover(self.layout)
        self._note(update=self.update_id, reference=reference, from_version=present.version,
                   from_base=present.base, generation=present.generation, impact=impact.to_dict(), in_place=in_place)
        self._move(UpdatePhase.ACTIVATING, impact=impact.to_dict(), previous_system_gate=reference["gate"])

    def _idle(self, until: float) -> bool:
        """Wait for quiet in slices, so a cancelled update stops waiting."""
        while True:
            if self._record().state.phase is not UpdatePhase.QUIESCING:
                raise ConcurrentUpdateError("the update left quiescing")
            if self.host.wait_idle(min(time.time() + 20, until)):
                return True
            if time.time() >= until:
                return False

    def _activating(self) -> None:
        record = self._record()
        version = candidate_version(record)
        if self.on_progress is not None:
            self.on_progress("switching", 0, 0)
        journal = self._journal()
        present = pointers.read_or_recover(self.layout)
        if present.version != version and present.generation > int(journal["generation"]):
            # The pointer moved and came back while this controller was away.
            raise Failed("the launcher returned the pointer to the previous version")
        if present.version != version:
            self._switch_pointer(record, version, journal)
            if self._record().state.phase is not UpdatePhase.ACTIVATING:
                return
        elif not journal.get("in_place") and self.host.is_up(record, candidate_commit(record)) is None:
            # Died between moving the pointer and the candidate answering.
            running = self.host.running_worker()
            if running is None:
                self.host.start_worker()
            elif running == journal.get("predecessor"):
                self._replace_worker(record)
        self._await_candidate(record, version)

    def _switch_pointer(self, record: UpdateRecord, version: str, journal: dict) -> None:
        candidate = sealed.read_manifest(self.layout, version)
        previous = {}
        if candidate.get("migration_boundary"):
            # Rescue may be replacing an unreadable version. It cannot prove
            # this declaration was applied, so take the backup in that case.
            with suppress(sealed.SealError):
                previous = sealed.read_manifest(self.layout, journal["from_version"])
        migration = sealed.destructive_migration(previous, candidate)
        if journal.get("in_place") and migration:
            journal = self._note(in_place=False)
        if journal.get("in_place"):
            self._move_pointer(version, journal)
            return
        if journal.get("stopped"):
            # Died after stopping the worker and before moving the pointer:
            # the old worker must be back to checkpoint what is left.
            self.host.start_worker()
        if migration or (record.state.detail.get("trial") or {}).get("backup"):
            self._switch_stopped(record, version, journal)
            return
        self._announce_switch(deadline=time.time() + MAINTENANCE_SECONDS)
        self._note(predecessor=self.host.running_worker())
        try:
            self._move_pointer(version, journal)
        except (pointers.PointerConflict, pointers.PointerError, OSError) as exc:
            self._pointer_stayed(exc)
            return
        self._replace_worker(record)

    def _switch_stopped(self, record: UpdateRecord, version: str, journal: dict) -> None:
        """Nothing may run between the copy of the databases and the version that rewrites them."""
        self._quiet_worker(record)
        self._note(stopped=True)
        self.host.stop_worker()
        changes = {"backup": self.host.snapshot_databases(self.update_id)}
        try:
            self._move_pointer(version, journal)
        except (pointers.PointerConflict, pointers.PointerError, OSError) as exc:
            self.host.start_worker()
            self._pointer_stayed(exc, **changes)
            return
        self._note(**changes)
        self.host.start_worker()

    def _pointer_stayed(self, error: Exception, **changes: Any) -> None:
        self._reopen_admission()
        self._end(UpdatePhase.ABORTED, f"the pointer could not be moved: {error}", diagnose=True, **changes)
        self._start_diagnosis()

    def _replace_worker(self, record: UpdateRecord) -> None:
        """The running worker goes on serving until one of the version the pointer names is ready.

        Where that one cannot prepare beside it, the worker is stopped first
        and the new one started after it.
        """
        ready = self.host.prepare_successor()
        self._quiet_worker(record)
        if not (ready and self.host.hand_over()):
            self.host.stop_worker()
            self.host.start_worker()

    def _quiet_worker(self, record: UpdateRecord) -> None:
        """New turns are held, and what runs is checkpointed and given a moment to end."""
        deadline = time.time() + MAINTENANCE_SECONDS
        self._close_admission(deadline=deadline)
        self.host.request_checkpoint(record)
        grace = INTERACTIVE_QUIESCE_SECONDS if self.interactive else 60
        if not self.host.wait_idle(min(time.time() + grace, deadline)):
            _log.warning("tasks still running at the switch; they resume after the restart")

    def _move_pointer(self, version: str, journal: dict) -> None:
        pointers.activate(self.layout, int(journal["generation"]), version=version,
                          base=str(sealed.read_manifest(self.layout, version)["base"]),
                          update_id=self._probation_id(), deadline=int(time.time() + POINTER_PROBATION_SECONDS))

    def _probation_id(self) -> str:
        return paths.require_id(self.update_id, "update id")

    def _await_candidate(self, record: UpdateRecord, version: str) -> None:
        commit = candidate_commit(record)
        if self._journal().get("in_place"):
            pid = self._await_takeover(record, commit)
            if pid is not None:
                self._note(pid=pid, verify_started=time.time())
                self._move(UpdatePhase.VERIFYING, pid=pid)
                return
            # It should have followed the pointer; starting it again always does.
            self._note(in_place=False, predecessor=self.host.running_worker())
            self._replace_worker(record)
        started = time.monotonic()
        limit = started + START_SECONDS
        hard = started + MIGRATION_LIMIT_SECONDS
        while True:
            if pointers.read(self.layout).version != version:
                raise Failed("the candidate crashed and the launcher returned to the previous version")
            pid = self.host.is_up(record, commit)
            if pid is not None:
                break
            now = time.monotonic()
            if self.host.migrating(version):
                limit = min(hard, now + START_SECONDS)
            if now >= limit:
                raise Failed("the candidate did not start")
            time.sleep(0.2)
        self._note(pid=pid, verify_started=time.time())
        self._move(UpdatePhase.VERIFYING, pid=pid, **self._backup_detail())

    def _await_takeover(self, record: UpdateRecord, commit: str) -> int | None:
        """The running worker's pid once it serves the new version, or ``None`` when it does not in time."""
        deadline = time.monotonic() + TAKEOVER_SECONDS
        while True:
            pid = self.host.is_up(record, commit, loaded=False)
            if pid is not None or time.monotonic() >= deadline:
                return pid
            time.sleep(0.2)

    def _backup_detail(self) -> dict:
        backup = self._journal().get("backup")
        return {"backup": backup} if backup else {}

    def _verifying(self) -> None:
        record = self._record()
        journal = self._journal()
        version, commit = candidate_version(record), candidate_commit(record)
        if journal.get("committing"):
            self._commit(record, version, commit, journal)
            return
        reference = journal["reference"]
        started = float(journal.get("verify_started") or record.state.updated_at)
        # A computer that slept through this has not shown anything about a release.
        deadline = started + VERIFY_LIMIT_SECONDS if not installs_release(record) else float("inf")
        if journal.get("in_place"):
            # The code is the one that has been running; what is new is only read, and the trial read it.
            self.host.probe_candidate(record, version, commit, reference, loaded=False)
            journal = self._note(turn_check="unchanged")
            self._handshake(record, version, journal)
            self._commit(record, version, commit, journal)
            return
        if not journal.get("probed"):
            self._within(deadline)
            self.host.probe_candidate(record, version, commit, reference)
            journal = self._note(probed=True)
        if "turn_check" not in journal:
            self._within(deadline)
            journal = self._note(turn_check=self.host.turn_check(record))
        probation_window = PROBATION_SECONDS if self.probation_seconds is None else max(0.0, float(self.probation_seconds))
        if not journal.get("admission_open"):
            held = count_held(self.store)
            self._reopen_admission()
            journal = self._note(admission_open=True, held_turns=held, probation_started=time.time())
            if self.on_progress is not None:
                self.on_progress("live", int(journal["pid"]), int(probation_window))
        self.host.probation(record, version, commit, int(journal["pid"]), reference,
                            float(journal["probation_started"]) + probation_window)
        self._handshake(record, version, journal)
        self._commit(record, version, commit, journal)

    def _handshake(self, record: UpdateRecord, version: str, journal: dict) -> None:
        """Only an App whose own code changed starts again."""
        if (journal.get("impact") or {}).get("restarts_app"):
            self.host.shell_handshake(record, version)

    @staticmethod
    def _within(deadline: float) -> None:
        if time.time() >= deadline:
            raise Failed("verification ran past its time limit")

    def _commit(self, record: UpdateRecord, version: str, commit: str, journal: dict) -> None:
        """Every check has passed, so from here the only way is forward."""
        present = pointers.read(self.layout)
        if present.version != version:
            raise Failed("the pointer left the candidate before commit")
        journal = self._note(committing=True, commits=int(journal.get("commits") or 0) + 1)
        base = str(record.state.detail.get("base_sha") or record.request.base_sha)
        try:
            if present.probation:
                pointers.commit(self.layout, present.generation)
            if record.request.kind in ("undo_to", "official"):
                self.host.go_back_local(self.update_id, commit, base, version)
            else:
                self.host.move_local(commit, base, version)
            self.host.backup_repo()
        except Exception as exc:  # noqa: BLE001 - each step repeats harmlessly on resume.
            if not installs_release(record) or journal["commits"] < COMMIT_ATTEMPTS:
                raise CommitIncomplete(str(exc)) from exc
            # The version runs and passed. What cannot be recorded must not hold the next update back.
            self.host.note_recovery(f"{self.update_id}: installed, but its history was not written: {exc}")
        self._end_success(journal)

    def _end_success(self, journal: dict) -> None:
        record = self._record()
        self.store.transition(self.update_id, UpdatePhase.SUCCEEDED, expected_phase=record.state.phase, detail={
            **record.state.detail, "turn_check": journal.get("turn_check"), "held_turns": journal.get("held_turns", 0),
        })

    # Failure -----------------------------------------------------------------

    def _abort(self, error: Exception, *, diagnose: bool) -> None:
        changes: dict[str, Any] = {"diagnose": True} if diagnose else {}
        if isinstance(error, RebaseConflict):
            changes["files"] = list(error.files)
        self._end(UpdatePhase.ABORTED, str(error), **changes)
        if diagnose:
            self._start_diagnosis()

    def _start_diagnosis(self) -> None:
        """A failure in ``trial`` or later gets the same read-only diagnosis as a rollback."""
        from ..repair.diagnosis import prepare_after_rollback

        try:
            with self.store._locked():
                prepare_after_rollback(self.store, self.store._load_unlocked(self.update_id))
        except Exception:  # noqa: BLE001 - the failure itself is already recorded.
            _log.exception("diagnosis could not be prepared")

    def _rollback(self, reason: str) -> None:
        record = self._record()
        version = candidate_version(record)
        journal = self._journal()
        try:
            intent = begin_rollback(self.store, self.update_id, reason)
        except ValueError:
            intent = None
        outcome = pointers.rollback(self.layout, version, deadline=time.time() + ROLLBACK_WRITE_SECONDS)
        changes: dict[str, Any] = {"rollback": outcome}
        try:
            self.host.release_shell(version)
        except Exception:  # noqa: BLE001 - a shell not asked loads the restored version at its next start.
            _log.warning("the open shell was not asked to start again", exc_info=True)
        try:
            self.host.stop_worker()
        except Exception:  # noqa: BLE001 - a candidate that will not stop is replaced at start.
            _log.warning("the candidate worker did not stop for rollback", exc_info=True)
        target = UpdatePhase.ROLLED_BACK
        try:
            self.host.start_worker()
            revision = intent["previous_revision"] if intent else None
            gate = self.host.probe_restored(record, revision, journal.get("reference") or {})
            changes["restored_system_gate"] = gate
        except Exception as exc:  # noqa: BLE001 - the old version failing is what this branch is for.
            target = UpdatePhase.NEEDS_MANUAL_RECOVERY
            changes["recovery_error"] = str(exc)[:_ERROR_LIMIT]
            self.host.note_recovery(
                f"{self.update_id}: the previous version did not come back after rollback: {exc}")
        backup = journal.get("backup")
        if backup:
            changes["backup"] = backup
        self._end(target, reason, **changes)
        self._reopen_admission()

    def advance(self, until: UpdatePhase | None = None, *, release_hold: bool = False) -> None:
        """Run until the update is terminal, or has reached ``until``.

        An update held ready for a restart stops in ``ready`` unless
        ``release_hold``: only its owner's restart takes it further.
        """
        steps = {
            UpdatePhase.PREPARING: self._preparing,
            UpdatePhase.BUILDING: self._building,
            UpdatePhase.TRIAL: self._trial,
            UpdatePhase.READY: self._ready,
            UpdatePhase.QUIESCING: self._quiescing,
            UpdatePhase.ACTIVATING: self._activating,
            UpdatePhase.VERIFYING: self._verifying,
        }
        while not is_terminal(phase := (record := self._record()).state.phase) and phase is not until:
            if not release_hold and is_held(record):
                return
            try:
                steps[phase]()
            except ConcurrentUpdateError:
                if is_terminal(self._record().state.phase):
                    return
                raise
            except CommitIncomplete:
                raise
            except Exception as exc:  # noqa: BLE001 - every failure has to end the update.
                _log.exception("self-update %s failed in %s", self.update_id, phase.value)
                current = self._record().state.phase
                if current in (UpdatePhase.ACTIVATING, UpdatePhase.VERIFYING):
                    if self._pointer_moved():
                        self._rollback(str(exc))
                    else:
                        # Nothing live changed: the old worker comes back.
                        self._fail_before_pointer(exc)
                elif not is_terminal(current):
                    self._abort(exc, diagnose=current not in (UpdatePhase.PREPARING, UpdatePhase.BUILDING))

    def _pointer_moved(self) -> bool:
        record = self._record()
        try:
            return pointers.read(self.layout).version == candidate_version(record) or (
                pointers.read(self.layout).generation > int(self._journal().get("generation", 1 << 62)))
        except pointers.PointerError:
            return True

    def _fail_before_pointer(self, error: Exception) -> None:
        if self._journal().get("stopped"):
            try:
                self.host.start_worker()
            except Exception:  # noqa: BLE001 - the shell and launcher still recover a stopped worker.
                _log.warning("the old worker did not restart", exc_info=True)
        self._reopen_admission()
        self._abort(error, diagnose=True)


# Worker side ------------------------------------------------------------------


def launch(update_id: str, *, store: SelfUpdateStore | None = None) -> None:
    from ..delivery.controller import launch_controller

    if os.environ.get("OPENPROGRAM_TRIAL", "").strip() == "1":
        return  # A trial's sweep works on its copy and starts nothing outside it.
    launch_controller(update_id, store=store)


def _durable(request) -> bool:
    from openprogram.runtime.context.session_database import default_db

    try:
        return default_db().message_exists(request.session_id, request.origin_assistant_id)
    except Exception:  # noqa: BLE001 - an unreadable conversation means the turn is not proven.
        return False


def _local_tip(store: SelfUpdateStore) -> str:
    """What ``local`` is now; a queued request was prepared against an older tip."""
    layout = paths.for_state(store.root.parent)
    result = run_with_deadline(["git", "-C", str(layout.repo), "rev-parse", "--verify", "refs/heads/local^{commit}"],
                               encoding="utf-8", errors="replace", text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError("the local line cannot be read")
    return result.stdout.strip()


def clear_finished_admission(store: SelfUpdateStore, layout: Layout) -> bool:
    """Finish reopening admission for a controller that died just after ending its update."""
    from .maintenance import load_maintenance

    try:
        with store._locked():
            marker = load_maintenance(store)
            if marker is None or not is_terminal(store._load_unlocked(marker["update_id"]).state.phase):
                return False
    except (RuntimeError, ValueError, OSError):
        return False  # Not this function's to judge; the marker's deadline still applies.
    leave_maintenance(marker["update_id"])
    filesystem.remove_file(layout.root / "switching")
    return True


def take_next(store: SelfUpdateStore) -> str | None:
    """Start the head of the queue when the slot is free."""
    state = store.take_queued(durable=_durable, local_tip=lambda: _local_tip(store))
    if state is None:
        return None
    launch(state.update_id, store=store)
    return state.update_id


def record_guard_rollback(store: SelfUpdateStore, record: UpdateRecord, layout: Layout) -> bool:
    """Record a rollback the launcher's guard made with no controller alive."""
    journal_path = store.root / record.request.update_id / JOURNAL
    try:
        journal = _read_json(journal_path)
        present = pointers.read(layout)
    except (OSError, ValueError, pointers.PointerError):
        return False
    if (record.state.phase not in (UpdatePhase.ACTIVATING, UpdatePhase.VERIFYING)
            or present.version == candidate_version(record)
            or present.generation <= int(journal.get("generation", 1 << 62))
            or is_candidate_worker(record)):
        return False
    reason = "the new version kept crashing and the launcher returned to the previous one"
    store.transition(record.request.update_id, UpdatePhase.ROLLED_BACK, expected_phase=record.state.phase, detail={
        **record.state.detail, "reason": reason, "error": reason, "rollback": "launcher",
    })
    leave_maintenance(record.request.update_id)
    filesystem.remove_file(layout.root / "switching")
    return True


def reconcile_at_start(store: SelfUpdateStore, record: UpdateRecord | None) -> None:
    """Worker start: finish what a dead controller left, then start the next."""
    clear_finished_admission(store, paths.for_state(store.root.parent))
    if record is not None and is_held(record):
        return  # Prepared ahead of a restart; it waits for its owner.
    if record is not None and owns(record):
        layout = paths.for_state(store.root.parent)
        if record_guard_rollback(store, record, layout):
            take_next(store)
            return
        launch(record.request.update_id, store=store)
    elif record is None:
        take_next(store)


def controller_process(store: SelfUpdateStore, record: UpdateRecord) -> tuple[int, str] | None:
    """``(pid, start token)`` of the process controlling a live update, while
    it still runs; ``None`` when none says it controls the update or the one
    that said so has ended."""
    from openprogram.host._platform.processes import process_started_as

    try:
        said = json.loads((store.root / record.request.update_id / CONTROLLER).read_text(encoding="utf-8"))
        pid, started = int(said["pid"]), str(said["started"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (pid, started) if process_started_as(pid, started) is not False else None


# Controller entry ----------------------------------------------------------------


@contextmanager
def controlling(directory: Path) -> Iterator[bool]:
    """Hold an update's controller lock and say which process holds it; yields whether it was free.

    The Worker's watchdog follows that process and learns from the operating
    system when it ends (``watchdog.tick``); it writes nothing while it lives.
    """
    from openprogram.host._platform.processes import process_start_token
    from .supervisor import _controller_lock

    with _controller_lock(directory) as acquired:
        if not acquired:
            yield False
            return
        said = directory / CONTROLLER
        staged = directory / f".{CONTROLLER}.{os.getpid()}"
        staged.write_text(json.dumps({"pid": os.getpid(), "started": process_start_token(os.getpid())}),
                          encoding="utf-8")
        filesystem.replace_file(staged, said)
        try:
            yield True
        finally:
            with suppress(OSError):  # It names a process that ends, so one left behind misleads nobody.
                filesystem.remove_file(said)


def run(update_id: str, *, store: SelfUpdateStore | None = None, host: Any = None) -> int:
    """The controller process. An exit other than 0 is restarted by the service manager."""
    from ..delivery.controller import retire_controller

    paths.apply_base_environment()
    target = store or SelfUpdateStore()
    layout = paths.for_state(target.root.parent)
    directory = target.root / update_id
    with controlling(directory) as acquired:
        if not acquired:
            return 0
        SwitchController(target, update_id, host or LiveHost(target, layout), layout).advance()
    record = target.load(update_id)
    if is_terminal(record.state.phase):
        clear_finished_admission(target, layout)
        try:
            (host or LiveHost(target, layout)).retention()
        except Exception:  # noqa: BLE001 - retention runs again at the next worker start.
            _log.warning("retention failed", exc_info=True)
        if record.request.kind == "official" and record.state.detail.get("held") is True:
            # Restart to update handed this one over once the new version answered.
            from .official_update import tell_held_result

            tell_held_result(record)
        take_next(target)
        retire_controller(update_id)
    return 0


__all__ = [
    "CommitIncomplete", "Failed", "JOURNAL", "LiveHost", "RebaseConflict", "SNAPSHOT_FOLDERS", "SwitchController", "candidate_commit",
    "candidate_version", "clear_finished_admission",
    "controller_process", "controlling", "launch", "owns", "reconcile_at_start", "record_guard_rollback", "result_summary", "run",
    "take_next",
]
