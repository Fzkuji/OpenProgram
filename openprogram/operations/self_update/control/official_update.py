"""Give an official update to the update controller.

``official.replay`` decides which commits ride on an update and may try several
candidates. Each candidate is one update record of kind ``official``, so a
trial that fails is an ``aborted`` record and the phase table stays as it is.

This runs outside the worker, because the switch restarts the worker. It holds
each update's controller lock and heartbeat, the same as the controller the
tool starts; if it dies, the worker's watchdog restarts that controller and the
update finishes from its phase.

The desktop App splits the two halves, as other apps do with a download in the
background and a switch on restart: ``upgrade --prepare`` stops a candidate
that passed its trial in ``ready``, marked ``held`` and with no controller, and
the next ``upgrade`` switches to it (:func:`activate_held`). Nothing else moves
a held update; another update that needs the slot cancels it first. That
``upgrade`` returns once the new version's worker answers, so the App starts
again on it at once; the checks, probation and commit go on in the update's
own controller, which rolls back on a failure like any other.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Iterable

from ..official import replay
from ..official.repository import ReleaseError
from ..store import SelfUpdateStore
from ..types import ActiveUpdateError, CorruptUpdateStateError, UpdatePhase, UpdateRecord, UpdateRequest, is_held, is_terminal, mint_update_id
from ..versions import pointer as pointers
from ..versions import store as sealed
from openprogram.host._platform import runtime_layout as paths
from openprogram.host._platform.filesystem import remove_file
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.host._platform.runtime_layout import Layout, current_runtime, shell_hosts
from . import backend
from . import switch
from .maintenance import leave_maintenance
from .switch import LiveHost, SwitchController, candidate_version, controlling, take_next

_NO_CONVERSATION = "official-update"
_AGENT = "main"
#: Outcome of ``upgrade --prepare``: tried and held for a restart.
PREPARED = "prepared"
_SWITCHED = (UpdatePhase.ACTIVATING, UpdatePhase.VERIFYING)


class _Attempts:
    """One record per candidate; a trial that passes keeps its record for activation."""

    def __init__(self, store: SelfUpdateStore, layout: Layout, host, controller_version: str,
                 hold: dict | None = None, on_progress=None) -> None:
        self.store, self.layout, self.host, self.controller_version = store, layout, host, controller_version
        self.hold_marks = hold
        self.on_progress = on_progress
        self.update_id: str | None = None
        self.held = False
        self._control = None

    def _changed(self, commit: str, tip: str) -> tuple[str, ...]:
        done = run_with_deadline(["git", "-C", str(self.layout.repo), "diff", "--name-only", "-z", f"{tip}..{commit}"],
                                 encoding="utf-8", errors="replace", text=True, timeout=120)
        return tuple(path for path in done.stdout.split("\0") if path) or ("pyproject.toml",)

    def _request(self, version: str) -> UpdateRequest:
        commit = str(sealed.read_manifest(self.layout, version)["commit"])
        tip = self.host.local_tip()
        return UpdateRequest(
            update_id=mint_update_id(), session_id=_NO_CONVERSATION, origin_turn_id=_NO_CONVERSATION,
            origin_assistant_id=_NO_CONVERSATION, agent_id=_AGENT, repo=os.path.normpath(str(self.layout.repo)),
            worktree_id="none", base_sha=tip, candidate_sha=commit, changed_paths=self._changed(commit, tip),
            pre_update_evidence=(f"official-version:{version}",), goal=f"Install the official release as {version}",
            assertions=(f"OpenProgram runs commit {commit}.",), kind="official",
            timeout_seconds=backend.timeout_seconds(backend.VERSIONS),
            # The controller that finishes a rescue is the new version's too: the installed one is what failed.
            controller_version=version if (self.hold_marks or {}).get("rescue") else self.controller_version,
            candidate_version=version,
        )

    def _controller(self) -> SwitchController:
        return SwitchController(self.store, str(self.update_id), self.host, self.layout)

    def _verdict(self, passed_phase: UpdatePhase) -> replay.Verdict:
        state = self.store.load(str(self.update_id)).state
        if state.phase is passed_phase:
            return replay.Verdict(True)
        return replay.Verdict(False, str(state.detail.get("reason") or state.phase.value))

    def _release_control(self) -> None:
        control, self._control = self._control, None
        if control is not None:
            control.__exit__(None, None, None)

    def trial(self, version: str) -> replay.Verdict:
        request = self._request(version)
        try:
            self.store.create(request)
        except ActiveUpdateError as exc:
            # Not this candidate's fault, so replay must not drop a commit over it.
            raise ReleaseError(f"another update is running: {exc}", f"另一个更新正在进行：{exc}") from exc
        self.update_id = request.update_id
        self._control = controlling(self.store.root / request.update_id)
        if not self._control.__enter__():
            self._release_control()
            raise ReleaseError("another controller already holds this update", "另一个控制进程正在处理这个更新")
        try:
            self.store.transition(request.update_id, UpdatePhase.TRIAL, expected_phase=UpdatePhase.PREPARING,
                                  detail={"turn_released": True, **(self.hold_marks or {})})
            if self.on_progress is not None:
                self.on_progress("verifying", 0, 0)
            self._controller().advance(until=UpdatePhase.READY)
            verdict = self._verdict(UpdatePhase.READY)
        except BaseException:
            self._release_control()
            raise
        if not verdict.passed:
            self._release_control()
        return verdict

    def activate(self, version: str) -> replay.Verdict:
        try:
            self._controller().advance()
            return self._verdict(UpdatePhase.SUCCEEDED)
        finally:
            self._release_control()

    def hold(self, version: str) -> replay.Verdict:
        """In place of ``activate`` for ``--prepare``: leave the passed trial in ``ready``, held."""
        try:
            self.held = is_held(self.store.load(str(self.update_id)))
            return replay.Verdict(self.held, "" if self.held else "the prepared update did not stay ready")
        finally:
            self._release_control()


def free_slot(store: SelfUpdateStore, host=None) -> None:
    """End what nothing drives any more, so that no earlier update can refuse this one for good.

    An update whose controller is alive is left alone. One that died before
    its switch changed nothing live and is ended; one that died after it is
    finished here, and ended by force if even that fails. Records that cannot
    be read are moved aside.
    """
    if not store.root.exists():
        return
    try:
        record = store.load_active()
    except (CorruptUpdateStateError, ValueError, KeyError, TypeError):
        moved = store.set_aside_damaged()
        logging.getLogger(__name__).warning("unreadable update records were set aside: %s", ", ".join(moved))
        record = store.load_active()
    if record is None or is_terminal(record.state.phase) or is_held(record) or not switch.owns(record):
        return
    update_id = record.request.update_id
    layout = paths.for_state(store.root.parent)
    if switch.controller_process(store, record) is not None:
        return
    if record.request.kind != "official" and record.state.phase not in _SWITCHED:
        return  # A change being made in a conversation; its turn or its own controller goes on with it.
    with controlling(store.root / update_id) as acquired:
        if not acquired:
            return
        record = store.load(update_id)
        if is_terminal(record.state.phase) or is_held(record):
            return
        if record.state.phase in _SWITCHED:
            for _ in range(switch.COMMIT_ATTEMPTS):
                again = False
                try:
                    SwitchController(store, update_id, host or LiveHost(store, layout), layout).advance()
                except Exception as exc:  # noqa: BLE001 - forced below.
                    # It runs and passed; only its history is not written yet, and that is tried as often as ever.
                    again = isinstance(exc, switch.CommitIncomplete)
                    logging.getLogger(__name__).warning("the unfinished update could not be finished", exc_info=True)
                record = store.load(update_id)
                if is_terminal(record.state.phase):
                    return
                if not again:
                    break
            target = UpdatePhase.NEEDS_MANUAL_RECOVERY
        else:
            target = UpdatePhase.ABORTED
        reason = "the process that installed it ended, and nothing was left to finish it"
        store.transition(update_id, target, expected_phase=record.state.phase,
                         detail={**record.state.detail, "reason": reason, "error": reason})
    leave_maintenance(update_id)
    remove_file(layout.root / "switching")


def _busy(store: SelfUpdateStore) -> str | None:
    """The update holding the slot; a held one gives it up, so it does not count."""
    active = store.load_active()
    if active is None or is_terminal(active.state.phase) or is_held(active):
        return None
    return active.request.update_id


def _tell_owner(result: replay.ReplayResult) -> None:
    """The owner hears the result in their latest conversation, as for direct edits."""
    from ..delivery.owner_notice import tell

    try:
        tell(f"official-{result.release}-{result.outcome}", result.message)
    except Exception:  # noqa: BLE001 - the command already printed the result.
        logging.getLogger(__name__).warning("the release result was not posted", exc_info=True)


def apply_plan(
    update, *, store: SelfUpdateStore | None = None, host=None, layout: Layout | None = None,
    controller_version: str | None = None, hold: dict | None = None, on_progress=None,
) -> replay.ReplayResult:
    """Apply a downloaded update (``official.assemble.Plan``); with ``hold``, prepare and hold it."""
    def run(layout: Layout, lifecycle: replay.Lifecycle, update_id: str, parent: str | None) -> replay.ReplayResult:
        return replay.replay_update(layout, update, lifecycle, update_id=update_id, parent=parent)

    return _controlled(run, store=store, host=host, layout=layout, controller_version=controller_version,
                       hold=hold, on_progress=on_progress)


def _runtime(layout: Layout | None, controller_version: str | None) -> tuple[Layout, str]:
    if layout is None or controller_version is None:
        runtime = current_runtime()
        if runtime is None:
            raise ReleaseError("this installation does not run from the version store", "这一份不是从版本库运行的")
        layout, controller_version = runtime.layout, runtime.version
    return layout, controller_version


def _controlled(
    run, *, store: SelfUpdateStore | None, host, layout: Layout | None, controller_version: str | None,
    hold: dict | None = None, on_progress=None,
) -> replay.ReplayResult:
    layout, controller_version = _runtime(layout, controller_version)
    target = store or SelfUpdateStore()
    free_slot(target, host)
    busy = _busy(target)
    if busy is not None:
        return replay.ReplayResult(outcome=replay.ABORTED, message=f"Update {busy} is running; try again when it finishes.",
                                   message_zh=f"更新 {busy} 正在进行，请在它完成后重试。")
    attempts = _Attempts(target, layout, host or LiveHost(target, layout), controller_version, hold,
                         on_progress=on_progress)
    lifecycle = replay.Lifecycle(trial=attempts.trial, activate=attempts.hold if hold else attempts.activate)
    parent = pointers.read_or_recover(layout).version
    result = run(layout, lifecycle, mint_update_id(), parent)
    if attempts.held and result.outcome == replay.ACTIVATED:
        result.outcome = PREPARED
        result.message, result.message_zh = f"{result.release or 'The update'} is ready.", f"{result.release or '更新'} 已准备就绪。"
    if attempts.update_id is not None:
        result.impact = target.load(attempts.update_id).state.detail.get("impact")
        attempts.host.retention()
        take_next(target)
        if result.outcome != PREPARED:
            _tell_owner(result)
    return result


# Held for a restart ---------------------------------------------------------


def held_update(store: SelfUpdateStore | None = None) -> UpdateRecord | None:
    """The update prepared and held for a restart, if there is one."""
    target = store or SelfUpdateStore()
    if not target.root.exists():
        return None
    record = target.load_active()
    return record if record is not None and is_held(record) else None


def describe_held(record: UpdateRecord) -> dict:
    """What ``upgrade --check --json`` says about a held update."""
    detail = record.state.detail
    # Why the trial did not pass here, on the route that goes on without it.
    untested = (detail.get("trial") or {}).get("untested")
    return {"version": candidate_version(record), "target": str(detail.get("target") or ""),
            "channel": str(detail.get("channel") or ""), "latest_version": str(detail.get("latest_version") or ""),
            "announce": bool(detail.get("announce")), "impact": detail.get("impact"), **({"untested": str(untested)} if untested else {})}


def activate_held(
    record: UpdateRecord, *, store: SelfUpdateStore | None = None, host=None, layout: Layout | None = None,
    interactive: bool = False, on_progress=None,
) -> replay.ReplayResult | None:
    """Switch to a held update. ``None`` when it no longer fits and was cancelled.

    It was tried on top of ``local`` as it was then; when ``local`` has moved
    since, the held version lacks those commits, so it is cancelled and the
    caller installs the update the usual way, which carries them over.
    """
    if layout is None:
        layout, _ = _runtime(None, None)
    target = store or SelfUpdateStore()
    live = host or LiveHost(target, layout)
    update_id = record.request.update_id
    name = str(record.state.detail.get("target") or "the update")
    with controlling(target.root / update_id) as acquired:
        if not acquired:
            return replay.ReplayResult(outcome=replay.ABORTED, release=name,
                                       message=f"{name} is already being applied; try again when it finishes.",
                                       message_zh=f"正在应用 {name}，请在完成后重试。")
        current = target.load(update_id)
        if not is_held(current):
            return replay.ReplayResult(outcome=replay.ABORTED, release=name,
                                       message=f"{name} is no longer waiting for a restart.",
                                       message_zh=f"{name} 已不在等待重启。")
        if not _installed_shell_hosts(layout, candidate_version(current)):
            # Prepared with the App shell staged beside the App: it runs only in that App, after the swap.
            if _staged_app_ready(layout):
                return _held_result(current)
            # That App is gone: install the update the usual way, which stages it again.
            target.cancel_held("the new App it needs is no longer staged")
            return None
        base = str(current.state.detail.get("base_sha") or current.request.base_sha)
        if live.local_tip() != base:
            target.cancel_held("the local line moved after it was prepared")
            return None
        # Up to the new worker answering as the candidate; nothing the owner waits for comes after that.
        SwitchController(
            target, update_id, live, layout, interactive=interactive, on_progress=on_progress,
        ).advance(release_hold=True, until=UpdatePhase.VERIFYING)
    current = target.load(update_id)
    if current.state.phase is UpdatePhase.VERIFYING:
        _hand_over(update_id, target)
        return replay.ReplayResult(outcome=replay.ACTIVATED, release=name, version=candidate_version(record),
                                   message=f"Switched to {name}; its checks finish in the background.",
                                   message_zh=f"已切换到 {name}，它的检查会在后台完成。",
                                   impact=current.state.detail.get("impact"))
    result = _held_outcome(current)
    if is_terminal(current.state.phase):
        live.retention()
        take_next(target)
        _tell_owner(result)
    return result


def _hand_over(update_id: str, store: SelfUpdateStore) -> None:
    """The update's own controller takes the rest, as it does after any controller ends."""
    try:
        switch.launch(update_id, store=store)
    except Exception:  # noqa: BLE001 - the new worker's watchdog starts it when no controller holds the update.
        logging.getLogger(__name__).warning("the update controller was not started here", exc_info=True)


def _held_outcome(record: UpdateRecord) -> replay.ReplayResult:
    """What a held update that ended comes to."""
    state = record.state
    name = str(state.detail.get("target") or "the update")
    reason = str(state.detail.get("reason") or state.phase.value)
    if state.phase is UpdatePhase.SUCCEEDED:
        result = replay.ReplayResult(outcome=replay.ACTIVATED, release=name, message=f"Updated to {name}.",
                                     message_zh=f"已更新到 {name}。")
    elif state.phase is UpdatePhase.ROLLED_BACK:
        message, zh = replay.went_back(name, reason)
        result = replay.ReplayResult(outcome=replay.ROLLED_BACK, release=name, message=message, message_zh=zh)
    else:
        message, zh = replay.not_applied(name, reason)
        result = replay.ReplayResult(outcome=replay.ABORTED, release=name, message=message, message_zh=zh)
    result.version, result.impact = candidate_version(record), state.detail.get("impact")
    return result


def tell_held_result(record: UpdateRecord) -> None:
    """The controller that finished a handed-over update tells the owner how it ended."""
    _tell_owner(_held_outcome(record))


def _installed_shell_hosts(layout: Layout, version: str) -> bool:
    try:
        manifest = sealed.read_manifest(layout, version)
    except Exception:  # noqa: BLE001 - an unreadable version fails in the switch, which says why.
        return True
    compat = manifest.get("shell_compat")
    return shell_hosts(layout, compat, str(manifest.get("base") or "") or None, compat=compat is not None,
                       staged=False)


def _staged_app_ready(layout: Layout) -> bool:
    """Whether a new App is staged beside the running one, for Restart to update to swap in."""
    from ..official import shell as shells
    from ..official.repository import current_platform

    app = shells.running_app(current_platform())
    shells.forget_stale(layout, app)
    staged = shells.read_staged(layout)
    if app is None or staged is None:
        return False
    path = Path(str(staged.get("path") or ""))
    return path == shells.staged_target(app) and path.exists()


def _held_result(record: UpdateRecord) -> replay.ReplayResult:
    name = str(record.state.detail.get("target") or "The update")
    return replay.ReplayResult(outcome=PREPARED, release=name, version=candidate_version(record),
                               message=f"{name} is ready.", message_zh=f"{name} 已准备就绪。", impact=record.state.detail.get("impact"))


def _about(record: UpdateRecord | None, found=None) -> dict:
    """``channel``, ``latest_version`` and ``announce`` for the command's report."""
    if found is not None and (found.done is None or record is None):
        return found.about()
    if record is not None:
        held = describe_held(record)
        return {"channel": held["channel"], "latest_version": held["latest_version"], "announce": held["announce"]}
    return {"channel": "", "latest_version": "", "announce": False}


def prepare_update(
    *, store: SelfUpdateStore | None = None, say=None, on_progress=None,
    trusted_keys: Iterable[str] | None = None, transport=None, rescue: bool = False,
) -> tuple[replay.ReplayResult, dict]:
    """``upgrade --prepare``: download, build and try the update, then hold it for a restart.

    A held update for the same target is reported again without work; one for
    an older target is cancelled and the new one prepared. Offline, a held
    update is still reported. ``rescue`` is the new version's own code
    installing itself (``official.rescue``): its trial reports and never
    refuses, and the switch, which goes back by itself, is the check.
    """
    from ..official import fetch

    target = store or SelfUpdateStore()
    free_slot(target)
    if on_progress is not None:
        on_progress("checking", 0, 0)
    if rescue:
        from ..official.rescue import ready_history

        ready_history(paths.for_state(target.root.parent))
    held = held_update(target)
    try:
        found = fetch.discover(trusted_keys=trusted_keys, transport=transport)
    except ReleaseError:
        if held is not None:
            return _held_result(held), _about(held)
        raise
    if held is not None:
        if found.done is None and describe_held(held)["target"] == found.target:
            return _held_result(held), _about(held, found)
        target.cancel_held(f"replaced by {found.target or 'a newer state'}")
    if found.done is not None:
        return found.done, _about(None, found)
    return fetch.update(found=found, hold=True, say=say, on_progress=on_progress,
                        trusted_keys=trusted_keys, rescue=rescue), _about(None, found)


def apply_update(
    *, store: SelfUpdateStore | None = None, say=None, on_progress=None,
    trusted_keys: Iterable[str] | None = None, host=None, layout: Layout | None = None, transport=None,
    apply_held: bool = False,
) -> tuple[replay.ReplayResult, dict]:
    """``upgrade``: switch to the held update when it is still what would be installed, else install as usual."""
    from ..official import fetch

    target = store or SelfUpdateStore()
    free_slot(target, host)
    held = held_update(target)
    found = None
    if held is not None:
        if apply_held:
            about = _about(held)
            result = activate_held(
                held, store=target, host=host, layout=layout, interactive=True, on_progress=on_progress,
            )
            if result is not None:
                return result, about
            if on_progress is not None:
                on_progress("checking", 0, 0)
            found = fetch.discover(trusted_keys=trusted_keys, transport=transport)
            if found.done is not None:
                return found.done, _about(None, found)
            return fetch.update(found=found, hold=True, say=say, on_progress=on_progress,
                                trusted_keys=trusted_keys), _about(None, found)
        else:
            try:
                found = fetch.discover(trusted_keys=trusted_keys, transport=transport)
            except ReleaseError:
                found = None  # Offline: the held update is what there is.
            if found is None or (found.done is None and describe_held(held)["target"] == found.target):
                about = _about(held, found)
                result = activate_held(held, store=target, host=host, layout=layout, on_progress=on_progress)
                if result is not None:
                    return result, about
                found = None  # Cancelled because ``local`` moved: install it the usual way.
            elif found.done is not None:
                target.cancel_held("nothing to install any more")
            else:
                target.cancel_held(f"replaced by {found.target or 'a newer state'}")
    if found is None:
        if on_progress is not None:
            on_progress("checking", 0, 0)
        found = fetch.discover(trusted_keys=trusted_keys, transport=transport)
    return fetch.update(found=found, say=say, on_progress=on_progress,
                        trusted_keys=trusted_keys), _about(None, found)


__all__ = ["PREPARED", "apply_update", "prepare_update", "activate_held", "apply_plan", "describe_held", "free_slot", "held_update",
           "tell_held_result"]
