"""Owner-only conversational self-update request tools.

These tools only validate and persist an immutable candidate request.
Building, activation, restart, verification, and rollback are owned by the
update's controller rather than this worker process.
"""

from __future__ import annotations

import functools
import json
from dataclasses import replace
import os
from pathlib import Path
import time
from typing import Any, Mapping

from openprogram.runtime.permissions import tool_profiles
from openprogram.runtime.agent.turns.request import get_turn_request
from openprogram.programs._host.runtime import function
from openprogram.operations.self_update import (
    ActiveUpdateError,
    IterationMode,
    IterationPolicy,
    SelfUpdateError,
    SelfUpdateStore,
    UpdatePhase,
    UpdateRequest,
    mint_update_id,
)
from openprogram.operations.self_update.candidate_source import (
    SelfUpdateToolError,
    git,
    recorded_path,
    require_local_owner,
)
from openprogram.state.worktree.manager import get_manager
from openprogram.state.worktree.types import WorktreeStatus


def _require_backend_host(name: str) -> None:
    from openprogram.operations.self_update.control import backend

    try:
        backend.require_host(name)
    except backend.BackendUnavailable as exc:
        raise SelfUpdateToolError(str(exc)) from exc


def _iteration_policy(value: Mapping[str, Any] | None) -> IterationPolicy:
    if value is None:
        return IterationPolicy()
    if not isinstance(value, Mapping):
        raise SelfUpdateToolError("iteration_policy must be an object")
    allowed = {"mode", "max_attempts", "deadline", "allowed_paths", "required_tests"}
    unknown = set(value) - allowed
    if unknown:
        raise SelfUpdateToolError(
            "iteration_policy contains unsupported fields: " + ", ".join(sorted(unknown))
        )
    for field in ("allowed_paths", "required_tests"):
        raw = value.get(field)
        if raw is not None and not isinstance(raw, list):
            raise SelfUpdateToolError(f"iteration_policy {field} must be an array")
    try:
        policy = IterationPolicy(
            mode=IterationMode(
                value.get("mode", IterationMode.APPROVE_EACH_ACTIVATION.value)
            ),
            max_attempts=value.get("max_attempts", 3),
            deadline=value.get("deadline"),
            allowed_paths=tuple(value.get("allowed_paths") or ()),
            required_tests=tuple(value.get("required_tests") or ()),
        )
    except (TypeError, ValueError) as exc:
        raise SelfUpdateToolError(f"invalid iteration_policy: {exc}") from exc
    if policy.deadline is not None and policy.deadline <= time.time():
        raise SelfUpdateToolError("iteration_policy deadline must be in the future")
    return policy


def _check_plan_arguments(goal, assertions, iteration_policy, verification_plan) -> None:
    """The checks of a prepare call that need nothing but its arguments."""
    if not isinstance(goal, str) or not goal.strip():
        raise SelfUpdateToolError("goal is required")
    if (
        not isinstance(assertions, list)
        or not assertions
        or any(not isinstance(value, str) or not value.strip() for value in assertions)
    ):
        raise SelfUpdateToolError("assertions must be a non-empty list of strings")
    _iteration_policy(iteration_policy)
    if verification_plan is not None:
        from types import SimpleNamespace
        from openprogram.operations.self_update.verification.verification_plan import validate_plan
        try:
            validate_plan(verification_plan, SimpleNamespace(assertions=tuple(assertions)))
        except ValueError as exc:
            raise SelfUpdateToolError(f"verification_plan: {exc}") from exc


def _precheck(args: dict) -> str | None:
    """Refuse a prepare call with invalid arguments before it asks for approval."""
    if action_of(args) != "prepare":
        return None
    try:
        _check_plan_arguments(args.get("goal"), args.get("assertions"),
                              args.get("iteration_policy"), args.get("verification_plan"))
    except SelfUpdateToolError as exc:
        return str(exc)
    return None


# ``UpdateRequest`` names a worktree; going back to a built version has none.
_NO_WORKTREE = "none"


def _running_layout():
    from openprogram.host._platform.runtime_layout import current_runtime

    runtime = current_runtime()
    if runtime is None:
        raise SelfUpdateToolError("this action needs an installation that runs from sealed versions")
    return runtime


def _task_name(task: Any) -> str:
    from openprogram.host._platform.runtime_layout import valid_id

    if not valid_id(task):
        raise SelfUpdateToolError(
            "task must be letters, digits, dots, dashes or underscores, starting with a letter or digit"
        )
    return str(task)


def _begin_update(*, task: Any, req: Any, manager: Any) -> dict[str, Any]:
    """Open ``work/<task>`` from ``local`` and make it this turn's working directory."""
    from openprogram.state.worktree.context import move_worktree
    from openprogram.state.worktree.manager import WorktreeError

    require_local_owner(req)
    name = _task_name(task)
    runtime = _running_layout()
    layout = runtime.layout
    destination = layout.work / name
    if destination.exists():
        raise SelfUpdateToolError(f"task {name} already has a worktree at {destination}")
    layout.work.mkdir(parents=True, exist_ok=True)
    try:
        worktree = manager.create_worktree(
            str(layout.repo), branch_name=f"op/wt/{name}", base_ref="refs/heads/local",
            label=name, parent_session=req.session_id, destination=str(destination),
        )
    except WorktreeError as exc:
        raise SelfUpdateToolError(str(exc)) from exc
    move_worktree(worktree.worktree_path)
    return {
        "task": name,
        "worktree_id": worktree.id,
        "path": worktree.worktree_path,
        "next": ('Edit and commit there with your ordinary tools, then call '
                 f'self_update(action="prepare", task="{name}", goal=..., assertions=[...]).'),
    }


def _list_versions() -> dict[str, Any]:
    from openprogram.operations.self_update.versions import pointer, store as sealed

    runtime = _running_layout()
    layout = runtime.layout
    present = pointer.read_or_recover(layout)
    versions = []
    for manifest in sealed.list_versions(layout):
        version = str(manifest["id"])
        versions.append({
            "version": version,
            "commit": manifest.get("commit"),
            "built_at": manifest.get("built_at"),
            "summary": manifest.get("summary"),
            "destructive_migration": manifest.get("destructive_migration"),
            "current": version == present.version,
            "last_good": version == present.last_good,
            "previous_good": version == present.previous_good,
        })
    return {"current": present.version, "probation": present.probation or None, "versions": versions}


def _freeze_configs(request: UpdateRequest, req: Any, policy: IterationPolicy, verification_plan: dict | None,
                    *, candidate: Path | None, branch_name: str) -> tuple[UpdateRequest, dict[str, Any]]:
    """Freeze what the update's later stages must not be able to change.

    A request with no worktree (``candidate`` is None) has no source to repair,
    so it gets no repair config and a failure ends with the diagnosis.
    """
    from openprogram.operations.self_update.verification.verifier_config import freeze_verifier_config
    from openprogram.operations.self_update.verification.verifier_config import config_evidence
    from openprogram.operations.self_update.repair.diagnosis import freeze_config
    from openprogram.operations.self_update.repair.diagnosis import config_evidence as diagnosis_evidence
    from openprogram.operations.self_update.control.continuation import freeze_config as freeze_continuation
    from openprogram.operations.self_update.control.continuation import config_evidence as continuation_evidence
    from openprogram.operations.self_update.repair.source_repair import freeze_config as freeze_repair
    from openprogram.operations.self_update.repair.source_repair import config_evidence as repair_evidence
    from openprogram.operations.self_update.repair.next_candidate import root_config
    from openprogram.operations.self_update.repair.next_candidate import config_evidence as iteration_evidence

    continuation_config = freeze_continuation(request, req)
    verifier_config = freeze_verifier_config(request, req, verification_plan=verification_plan)
    diagnosis_config = freeze_config(request, verifier_config)
    repair_config = (None if candidate is None else
                     freeze_repair(request, verifier_config, candidate_path=str(candidate), branch_name=branch_name))
    iteration_config = root_config(request)
    if policy.mode is IterationMode.BOUNDED_AUTO and (policy.deadline is None or policy.deadline <= time.time()
                                                    or not policy.required_tests):
        raise ValueError("bounded_auto requires a future total deadline and non-empty required_tests")
    if policy.deadline is not None:
        request = replace(request, timeout_seconds=min(request.timeout_seconds, int(policy.deadline - request.created_at)))
    request = replace(request, pre_update_evidence=(
        *request.pre_update_evidence, config_evidence(verifier_config), diagnosis_evidence(diagnosis_config),
        *(() if repair_config is None else (repair_evidence(repair_config),)),
        iteration_evidence(iteration_config), continuation_evidence(continuation_config)))
    configs = {
        "verifier_config": verifier_config, "diagnosis_config": diagnosis_config,
        "iteration_config": iteration_config, "continuation_config": continuation_config,
    }
    if repair_config is not None:
        configs["source_repair_config"] = repair_config
    return request, configs


def _origin_turn(req: Any, assistant_id: str) -> str:
    turn = getattr(req, "user_msg_id", None)
    if not turn and assistant_id.endswith("_reply"):
        turn = assistant_id[: -len("_reply")]
    return turn or assistant_id


def _prepare_version_update(
    *, task: Any, goal: str, assertions: list[str], iteration_policy: Mapping[str, Any] | None, req: Any,
    assistant_id: str, manager: Any, store: SelfUpdateStore, verification_plan: dict | None = None,
) -> dict[str, Any]:
    """Validate the task's commits, then start the update or queue it."""
    from openprogram.operations.self_update.control import backend

    require_local_owner(req)
    if not isinstance(assistant_id, str) or not assistant_id.strip():
        raise SelfUpdateToolError("self-update must run inside a persisted chat turn")
    name = _task_name(task)
    runtime = _running_layout()
    layout = runtime.layout
    tree = (layout.work / name).resolve()
    worktree = next((item for item in manager.list_worktrees()
                     if Path(item.worktree_path).resolve() == tree), None)
    if worktree is None:
        raise SelfUpdateToolError(f'no task {name}; call self_update(action="begin", task="{name}") first')
    if worktree.status is not WorktreeStatus.ACTIVE:
        raise SelfUpdateToolError("the task's worktree must be active")
    candidate = recorded_path(worktree.worktree_path, "candidate worktree")
    if git(candidate, "status", "--porcelain=v1", "--untracked-files=all"):
        raise SelfUpdateToolError("commit your changes first")
    candidate_sha = git(candidate, "rev-parse", "HEAD")
    _check_plan_arguments(goal, assertions, iteration_policy, verification_plan)
    local = git(layout.repo, "rev-parse", "refs/heads/local")
    if candidate_sha == local or git(candidate, "rev-list", "--count", f"{local}..{candidate_sha}") == "0":
        raise SelfUpdateToolError("the task has no commits beyond the running code")
    fork_point = git(candidate, "merge-base", local, candidate_sha)
    changed = tuple(path for path in git(
        candidate, "diff", "--name-only", "--diff-filter=ACDMRTUXB", "-z", f"{fork_point}..{candidate_sha}",
    ).split("\0") if path)
    if not changed:
        raise SelfUpdateToolError("candidate commit contains no changes")
    policy = _iteration_policy(iteration_policy)
    request = UpdateRequest(
        update_id=mint_update_id(), session_id=req.session_id, origin_turn_id=_origin_turn(req, assistant_id),
        origin_assistant_id=assistant_id, agent_id=req.agent_id, repo=os.path.normpath(str(layout.repo)),
        worktree_id=worktree.id, base_sha=local, candidate_sha=candidate_sha, changed_paths=changed,
        pre_update_evidence=("git-status:clean", f"source-head:{local}", f"candidate-head:{candidate_sha}"),
        goal=goal.strip(), assertions=tuple(value.strip() for value in assertions), iteration_policy=policy,
        timeout_seconds=backend.VERSIONS_TIMEOUT_SECONDS, kind="change",
        controller_version=runtime.version, task=name,
    )
    try:
        request, configs = _freeze_configs(request, req, policy, verification_plan,
                                           candidate=candidate, branch_name=worktree.branch_name)
    except (SelfUpdateError, ValueError) as exc:
        raise SelfUpdateToolError(str(exc)) from exc
    return _start_version_update(
        request, configs, store,
        summary={"task": name},
        next_step=("After this turn ends the running version builds the change, tries it on a copy of your "
                   "data, switches to it and watches it, going back on any failure. "
                   "The result arrives in this conversation; self_update() shows progress."),
    )


def _start_version_update(
    request: UpdateRequest, configs: dict[str, Any], store: SelfUpdateStore, *,
    summary: dict[str, Any], next_step: str,
) -> dict[str, Any]:
    """Save the request and start its controller, or queue it behind the running one."""
    from openprogram.operations.self_update.control import backend

    result = {"update_id": request.update_id, "backend": backend.VERSIONS, **summary,
              "candidate_sha": request.candidate_sha, "base_sha": request.base_sha,
              "changed_paths": list(request.changed_paths)}
    try:
        state = store.create(request, **configs)
    except ActiveUpdateError:
        position = store.enqueue(request, configs)
        return {**result, "queued": True, "position": position,
                "next": "Another update is running. This one starts when it finishes; self_update() shows the queue."}
    except (SelfUpdateError, ValueError) as exc:
        raise SelfUpdateToolError(str(exc)) from exc
    try:
        backend.launch(store, request.update_id)
    except Exception as exc:
        store.transition(request.update_id, UpdatePhase.ABORTED, expected_phase=UpdatePhase.PREPARING,
                         detail={"reason": "controller launch failed", "error": str(exc)[:1000]})
        raise SelfUpdateToolError(f"the controller could not be started: {exc}") from exc
    return {**result, "phase": state.phase.value, "turn_release_pending": True, "next": next_step}


def _submit_version_undo(
    plan: Any, *, req: Any, assistant_id: str, manager: Any, store: SelfUpdateStore
) -> dict[str, Any]:
    """Hand a resolved undo to the versions lifecycle as a schema 2 request."""
    from openprogram.operations.self_update.control import backend, undo

    if not isinstance(assistant_id, str) or not assistant_id.strip():
        raise SelfUpdateToolError("self-update must run inside a persisted chat turn")
    runtime = _running_layout()
    layout = runtime.layout
    fields = plan.request_fields()
    worktree_id, branch, path = _NO_WORKTREE, "local", None
    if plan.kind == undo.UNDO_COMMIT:
        try:
            work = undo.create_revert(layout, plan, manager=manager, parent_session=req.session_id)
        except undo.UndoError as exc:
            raise SelfUpdateToolError(str(exc)) from exc
        fields["candidate_sha"] = work.head
        worktree_id, branch, path = work.worktree_id, work.branch, work.path
    candidate_sha = str(fields.pop("candidate_sha"))
    if candidate_sha == plan.local_tip:
        raise SelfUpdateToolError("OpenProgram already runs that code.")
    changed = tuple(item for item in git(
        layout.repo, "diff", "--name-only", "--diff-filter=ACDMRTUXB", "-z", f"{candidate_sha}..{plan.local_tip}",
    ).split("\0") if item)
    if not changed:
        raise SelfUpdateToolError("That version has the same files as the running code, so there is nothing to go back from.")
    policy = _iteration_policy(None)
    goal, assertions, base_sha = str(fields.pop("goal")), tuple(fields.pop("assertions")), str(fields.pop("base_sha"))
    request = UpdateRequest(
        update_id=mint_update_id(), session_id=req.session_id, origin_turn_id=_origin_turn(req, assistant_id),
        origin_assistant_id=assistant_id, agent_id=req.agent_id, repo=os.path.normpath(str(layout.repo)),
        worktree_id=worktree_id, base_sha=base_sha, candidate_sha=candidate_sha, changed_paths=changed,
        pre_update_evidence=("git-status:clean", f"source-head:{base_sha}", f"candidate-head:{candidate_sha}"),
        goal=goal, assertions=assertions, iteration_policy=policy,
        timeout_seconds=backend.VERSIONS_TIMEOUT_SECONDS,
        controller_version=runtime.version, **fields,
    )
    try:
        request, configs = _freeze_configs(request, req, policy, None, candidate=path, branch_name=branch)
    except (SelfUpdateError, ValueError) as exc:
        raise SelfUpdateToolError(str(exc)) from exc
    return _start_version_update(
        request, configs, store,
        summary={"kind": plan.kind, "target": plan.target},
        next_step=("After this turn ends the running version tries the older code on a copy of your data, "
                   "switches to it and watches it, returning on any failure. "
                   "The result arrives in this conversation; self_update() shows progress."),
    )


def _undo_update(
    *, target: str, req: Any, assistant_id: str, manager: Any, store: SelfUpdateStore
) -> dict[str, Any]:
    require_local_owner(req)
    if not isinstance(target, str) or not target.strip():
        raise SelfUpdateToolError("target is required: a version id, or a commit to undo")
    from openprogram.operations.self_update.control import backend, undo

    backend_name = backend.select()
    if backend_name == backend.CHECKOUT:
        return backend.checkout_result()
    _require_backend_host(backend_name)
    from openprogram.host._platform.runtime_layout import Layout

    try:
        plan = undo.plan(Layout(backend.runtime_root()), target.strip())
    except undo.UndoError as exc:
        raise SelfUpdateToolError(str(exc)) from exc
    return _submit_version_undo(plan, req=req, assistant_id=assistant_id, manager=manager, store=store)


def _resolve_record(update_id: str | None, store: SelfUpdateStore):
    if update_id:
        return store.load(update_id)
    record = store.load_active()
    if record is None:
        raise SelfUpdateToolError("no active self-update")
    return record


def _status_update(
    *, update_id: str | None, req: Any, store: SelfUpdateStore
) -> dict[str, Any]:
    require_local_owner(req)
    from openprogram.operations.self_update.control.projection import read_status
    from openprogram.operations.self_update.types import UpdateNotFoundError
    queued = store.queued() if update_id is None else []
    try:
        status = read_status(store, session_id=req.session_id, update_id=update_id, owner=True)
    except UpdateNotFoundError:
        if queued:
            return {"queued": queued}
        raise SelfUpdateToolError("no matching self-update") from None
    except (SelfUpdateError, ValueError, OSError, KeyError, TypeError):
        raise SelfUpdateToolError("self-update state is unavailable or inconsistent") from None
    return {**status, "queued": queued} if queued else status


def _turn_context() -> tuple[Any, str]:
    req = get_turn_request()
    if req is None:
        raise SelfUpdateToolError("self-update tool requires an active chat turn")
    from openprogram.state.store import _current_turn_id

    assistant_id = _current_turn_id.get()
    if not assistant_id:
        raise SelfUpdateToolError("self-update tool requires an active assistant turn")
    return req, assistant_id


ACTIONS = ("status", "begin", "prepare", "retry", "cancel", "versions", "undo")
# Actions that install something; each binds one exact candidate.
APPROVED_ACTIONS = frozenset({"prepare", "retry", "undo"})


def action_of(args: Mapping[str, Any] | None) -> str:
    """The action a ``self_update`` call names; an omitted action reads status."""
    value = (args or {}).get("action") if isinstance(args, Mapping) else None
    return str(value or "status")


# Reading the status and the kept versions only reads; cancelling stops the
# runtime's own work; every other action changes the installed code.
_READ_ACTIONS = ("status", "versions")


def _capability(args: Mapping[str, Any] | None) -> str:
    action = action_of(args)
    return "fs.read" if action in _READ_ACTIONS else (
        "runtime.control" if action == "cancel" else "process.exec")


tool_profiles.register("self_update", tool_profiles.ToolProfile(
    capability=_capability,
    reads_only=lambda args: action_of(args) in _READ_ACTIONS,
))


def _overview() -> str:
    return """
        Change OpenProgram itself. Writing is never gated; only activation is checked.

        1. self_update(action="begin", task="short-name") opens a private copy of the code and
           makes it this turn's working directory. Edit, test and commit there.
        2. self_update(action="prepare", task, goal, assertions) hands it over. After this turn
           the running version builds the change, tries it on a copy of your data, waits for a
           quiet moment, switches and watches the new version, and goes back on any failure.
           Messages sent during the short switch run right after it.
        3. self_update() reads progress and the queue; self_update(action="versions") lists
           what is kept. self_update(action="cancel") stops an update before the switch.
    """


def _prepare_guide() -> str:
    from openprogram.operations.self_update.verification.native_checks import NATIVE_ENTRIES
    from openprogram.operations.self_update.verification.system_probe import DOCS_PAGE, OBSERVATION_ENTRIES
    entries = ", ".join(sorted({*OBSERVATION_ENTRIES, *NATIVE_ENTRIES, "ui:main", DOCS_PAGE}))
    return f"""
        self_update(action="prepare", task, goal, assertions, iteration_policy=None, verification_plan=None)

        - task: the name given to begin. Its worktree must be clean, with commits beyond the
          running code. A change based on an older commit is rebased for you.
        - goal: one sentence on what the change is for.
        - assertions: non-empty list of observable facts the new version must satisfy.
          They are numbered acceptance-1, acceptance-2, ... in order.
        - iteration_policy: {{"mode": "approve_each_activation" | "bounded_auto",
          "max_attempts": 1-3 (default 3), "deadline": unix seconds, "allowed_paths": [globs],
          "required_tests": [test paths]}}. The default mode installs each new SHA only when
          retry is called, and that call is decided like any other. bounded_auto installs
          repairs on its own, inside the attempt budget, a future deadline, allowed_paths
          and non-empty required_tests.
        - verification_plan: {{"schema": 1, "checks": [...]}} with one check per assertion:
          {{"id", "assertion_id": "acceptance-N", "entry", "timeout_seconds": 1-60,
          "max_output_bytes": 1-262144 (1-1572864 for ui:main)}}. entry is one of: {entries}.
          /docs/<path>.html reads a page of the new version's docs site (for documentation
          changes, e.g. /docs/install/upgrade.html for docs/install/upgrade.html);
          "test:python" adds "argv": [relative script.py, ...] run in the candidate;
          "ui:main" captures the page of the version being tried (the model needs image input).
          Without a plan the verifier judges the assertions from its own observations.

        When another update holds the slot this request waits in the queue. The result names
        the update_id or the queue position.
    """


def _retry_guide() -> str:
    return """
        self_update(action="retry", update_id, candidate_sha)

        After a rollback, status shows the repaired candidate that was tested. retry
        submits exactly that SHA as the next attempt of the same update: the original goal,
        assertions, scope, model and attempt budget carry over. The result is the new child
        request, not proof that it installed; read status afterwards.
    """


def _undo_guide() -> str:
    return """
        self_update(action="undo", target)

        - target is a version id: return to exactly that version; everything after it stops
          running, and the old line stays reachable under refs/openprogram/undone/.
        - target is a commit: remove that one commit with a revert and keep the later ones.
          If later commits changed the same lines the undo stops and names the files.
        - A version that is no longer on disk is built again from its commit.

        From a terminal, `openprogram versions use <id>` switches at once with no checks.
    """


def _requires_approval(action: str = "status", **_: Any) -> bool:
    return str(action or "status") in APPROVED_ACTIONS


def _with_progress(run):
    """Put what the update is doing, in plain words, at the front of the result."""
    @functools.wraps(run)
    def reported(*args: Any, **kwargs: Any) -> Any:
        from openprogram.operations.self_update.control.progress import annotate

        return annotate(run(*args, **kwargs), SelfUpdateStore())
    return reported


@function(
    name="self_update",
    description=(
        "Install a committed change to OpenProgram itself and follow it through build, "
        "verification, rollback and repair. "
        "Actions: status (default), begin, prepare, retry, cancel, versions, undo. "
        "The first result explains the workflow; each action's parameters come from help."
    ),
    toolset=["core"],
    requires_approval=_requires_approval,
    path_params={},
    unsafe_in=["plan"],
)
@_with_progress
def self_update(
    action: str = "status",
    update_id: str | None = None,
    task: str | None = None,
    candidate_sha: str | None = None,
    goal: str | None = None,
    assertions: list[str] | None = None,
    iteration_policy: dict[str, Any] | None = None,
    verification_plan: dict[str, Any] | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    """Run one self-update action.

    Args:
        action: status, begin, prepare, retry, cancel, versions or undo.
        update_id: The update to read, retry or cancel; defaults to the active one.
        task: begin, prepare: a short name for the piece of work.
        candidate_sha: retry: the exact commit to install.
        goal: prepare: what the change is for.
        assertions: prepare: facts the new version must satisfy.
        iteration_policy: prepare: retry mode and repair budget.
        verification_plan: prepare: checks bound to each assertion.
        target: undo: the version id to go back to, or the commit to remove.
    """
    req, assistant_id = _turn_context()
    if action == "status":
        return _status_update(update_id=update_id, req=req, store=SelfUpdateStore())
    if action == "cancel":
        return _cancel_iteration(update_id=update_id, req=req, store=SelfUpdateStore())
    if action in {"begin", "versions"}:
        from openprogram.operations.self_update.control import backend
        if backend.select() == backend.CHECKOUT:
            return backend.checkout_result()
        if action == "versions":
            require_local_owner(req)
            return _list_versions()
        return _begin_update(task=task, req=req, manager=get_manager())
    if action == "prepare":
        from openprogram.operations.self_update.control import backend
        backend_name = backend.select()
        if backend_name == backend.CHECKOUT:
            return backend.checkout_result()
        _require_backend_host(backend_name)
        return _prepare_version_update(
            task=task, goal=goal or "", assertions=assertions, iteration_policy=iteration_policy, req=req,
            assistant_id=assistant_id, manager=get_manager(), store=SelfUpdateStore(),
            verification_plan=verification_plan,
        )
    if action == "retry":
        from openprogram.operations.self_update.control import backend
        from openprogram.operations.self_update.repair.next_candidate import submit
        backend_name = backend.select()
        if backend_name == backend.CHECKOUT:
            return backend.checkout_result()
        _require_backend_host(backend_name)
        return submit(update_id, candidate_sha, req=req, assistant_id=assistant_id)
    if action == "undo":
        return _undo_update(
            target=target or "", req=req, assistant_id=assistant_id, manager=get_manager(),
            store=SelfUpdateStore(),
        )
    raise SelfUpdateToolError(f"unknown action {action!r}; use one of {', '.join(ACTIONS)}")


def _cancel_iteration(*, update_id: str | None, req: Any, store: SelfUpdateStore) -> dict[str, Any]:
    """Stop an update and everything its iteration started."""
    require_local_owner(req)
    from openprogram.operations.self_update.repair import next_candidate
    if update_id and store.remove_queued(update_id):
        return {"update_id": update_id, "status": "stopped", "phase": "aborted"}
    try:
        record = _resolve_record(update_id, store)
    except SelfUpdateError as exc:
        raise SelfUpdateToolError(str(exc)) from exc
    if next_candidate._config(store, record) is None:
        # A request without frozen iteration configuration has nothing to stop
        # but itself, and only before activation.
        return _abort_request(record, req=req, store=store)
    try:
        return next_candidate.cancel(record.request.update_id, req, store)
    except (SelfUpdateError, ValueError) as exc:
        raise SelfUpdateToolError(str(exc)) from exc


def _abort_request(record: Any, *, req: Any, store: SelfUpdateStore) -> dict[str, Any]:
    if record.state.phase not in {UpdatePhase.PREPARING, UpdatePhase.BUILDING, UpdatePhase.TRIAL,
                                  UpdatePhase.READY, UpdatePhase.QUIESCING}:
        raise SelfUpdateToolError(f"cannot cancel self-update in {record.state.phase.value}")
    try:
        state = store.transition(
            record.request.update_id,
            UpdatePhase.ABORTED,
            expected_phase=record.state.phase,
            detail={**record.state.detail, "reason": "owner requested cancellation",
                    "cancelled_by_session": req.session_id},
        )
    except SelfUpdateError as exc:
        raise SelfUpdateToolError(str(exc)) from exc
    return {"update_id": record.request.update_id, "status": "stopped", "phase": state.phase.value}


from openprogram.programs._authoring import guides as _guides
from openprogram.programs._authoring import prechecks as _prechecks

_prechecks.register("self_update", _precheck)

_guides.register("self_update", [
    _guides.Guide("self_update", _overview, mode="open", activates=("worktree_create",)),
    _guides.Guide("self_update.prepare", _prepare_guide, summary="parameters, iteration policy and verification plan",
                  required_for=lambda args: action_of(args) == "prepare"),
    _guides.Guide("self_update.retry", _retry_guide, summary="install the repaired candidate after a rollback",
                  required_for=lambda args: action_of(args) == "retry"),
    _guides.Guide("self_update.undo", _undo_guide, summary="go back to a kept version or remove one commit",
                  required_for=lambda args: action_of(args) == "undo"),
])


@function(
    name="self_update_observe",
    description=("For the active post-update verifier only: execute an approved frozen check_id "
                 "and save identity-bound evidence (local HTTP, fixed CLI, candidate script or page capture). "
                 "Do not supply execution arguments. Legacy requests accept entry: /api/commands, /api/diagnostics, "
                 "/api/doctor, /healthz, /chat, or a docs page /docs/<path>.html. "
                 "HTML and candidate tests are not installed UI evidence."),
    toolset=["core"],
    path_params={},
)
def self_update_observe(entry: str = "", check_id: str | None = None) -> dict[str, Any]:
    from openprogram.operations.self_update.verification.verification_channel import observe
    result = observe(entry, check_id=check_id)
    if result["entry"] == "ui:main":
        from openprogram.models.providers.types import AgentToolResult
        from openprogram.models.providers.types import ImageContent, TextContent
        capture = json.loads(result["body"])
        image = capture["screenshot"].pop("data")
        result["body"] = json.dumps(capture, allow_nan=False)
        return AgentToolResult(content=[TextContent(text=json.dumps(result, allow_nan=False)),
                                        ImageContent(data=image, mime_type="image/png")])
    return result


__all__ = ["self_update", "self_update_observe", "action_of", "APPROVED_ACTIONS"]
