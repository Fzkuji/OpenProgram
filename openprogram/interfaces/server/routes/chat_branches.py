"""REST routes for ContextGit chat operations — retry / edit / checkout /
copy into a new session.

Kept separate from ``server.py`` so that:

  * server.py doesn't keep growing past 3k lines
  * the DAG-editing endpoints are in one place with their shared fork
    helper, not scattered alongside unrelated routes
  * tests can register just this router against a minimal FastAPI app

These routes reach back into server.py for the live conversation dict
and the run-active predicate via lazy imports (see the handlers below).
That avoids an import cycle while still letting the routes sit in their
own module. Globals like ``_sessions`` aren't moved out of
server.py because doing so would touch every other site that uses them,
and this refactor is scoped to the ContextGit surface.

See docs/reference/design/context/overview.html for semantics (retry = fork with same
content, edit = fork with new content, checkout = pure HEAD move).
"""
from __future__ import annotations

import asyncio
import logging
import threading
import uuid
import json

from typing import Any

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.caller import authority_of
from openprogram.interfaces.server.rbac import (
    authorize_session_tenant,
    limited_access,
    require_route_scope,
)
from openprogram.state.authority import normalize_authority

_log = logging.getLogger(__name__)


router = APIRouter()


def _require_chat_write_actor(
    request: Request | dict[str, Any] | None,
    body: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None, JSONResponse | None]:
    """Authenticate ``chat:write`` scope on HTTP requests while preserving direct unit-test calls."""
    if isinstance(request, dict) and body is None and not hasattr(request, "scope"):
        body, request = request, None
    if request is None:
        return None, None, body, None
    actor, bound_session, auth_err = require_route_scope(request, "chat:write")  # type: ignore[arg-type]
    if auth_err is not None:
        return None, None, body, auth_err
    return actor, bound_session, body, None


def _authorize_chat_write_session(
    actor: dict[str, Any] | None,
    session_id: Any,
    bound_session: str | None,
) -> JSONResponse | None:
    if actor is None:
        return None
    ok_sess, _ = authorize_session_tenant(
        actor,
        str(session_id or ""),
        "chat:write",
        bound_session=bound_session,
        require_session_id=True,
    )
    if not ok_sess:
        return JSONResponse(content={"error": "forbidden"}, status_code=403)
    return None


def is_checkout_target(node) -> bool:
    """A HEAD/checkout/fork target is a CHAIN-level turn. On disk those
    carry ``caller`` of "ROOT" (user turns, ROOT-hung code records) or
    "" (reply nodes); a node whose caller is another call lives inside
    an Agent method's execution subtree and is not a conversation
    branch. Mirrored by ``_isChainTurn`` in dag/render/inspector.ts."""
    return getattr(node, "caller", None) in (None, "", "ROOT")


def _refused(refusal: dict) -> dict:
    """A refusal of the run slot or of a repeated request, as a fork result."""
    from openprogram.interfaces.server.websocket_actions.chat.turn_request import request_receipt_fields

    return {"__error__": (refusal["error"], 409),
            **{key: refusal[key] for key in ("code", "kind") if refusal.get(key)},
            **request_receipt_fields(refusal)}


def _deleted_fork(session_id: str) -> dict:
    from openprogram.interfaces.server import server as _srv

    _srv._remove_deleted_session_files(session_id)
    return {"__error__": ("This conversation was deleted.", 410), "code": "session_deleted"}


def _fork_response(result: dict) -> JSONResponse:
    """The answer to ``/api/chat/retry`` and ``/api/chat/edit``."""
    if "__error__" not in result:
        return JSONResponse(content=result)
    content = dict(result)
    msg, status = content.pop("__error__")
    return JSONResponse(status_code=status, content={"error": msg, **content})


def _fork_user_turn_and_run(
    session_id: str, pivot_id: str, new_content: str | None,
    attachments: list[dict] | None = None, client_request_id: str | None = None,
    lookup_only: bool = False, authority: dict | None = None, from_owner: bool = True,
) -> dict:
    """Shared engine for retry / edit.

    Finds the nearest user-message ancestor of ``pivot_id``, creates a
    sibling user message at the same position in the DAG (same
    ``predecessor``), sets that as HEAD, and kicks off execution. The
    old turn + its assistant subtree stay reachable as a sibling
    branch.

    ``new_content=None`` → retry (reuse the original content).
    A string → edit (use the new content).

    Returns a dict that the caller JSON-encodes. Errors are signalled
    via the ``__error__`` key so the caller can produce the right
    status code without raising.

    A request repeated with its ``client_request_id`` starts nothing: it is
    answered with the execution the first one admitted.
    """
    from openprogram.interfaces.server import server as _srv  # lazy — avoids circular import
    from openprogram.interfaces.server.websocket_actions.chat.turn_repeat import repeated_send

    if _srv._session_deleted(session_id):
        return _deleted_fork(session_id)
    fingerprint = None
    if client_request_id:
        from openprogram.interfaces.server.websocket_actions.chat.turn_request import request_fingerprint

        # A changed pivot, edit or attachment is a different request even
        # when the first fork has since moved off the selected branch.
        fingerprint = request_fingerprint("edit" if new_content is not None else "retry", {
            "pivot_id": pivot_id, "content": new_content, "attachments": attachments or [],
        })
    repeated = repeated_send(session_id, client_request_id, fingerprint, lookup_only)
    if repeated:
        return _refused(repeated)

    # Reject while the selected branch runs. The UI also greys the
    # buttons, but defense in depth: forking mid-run would orphan the
    # in-flight assistant reply against a HEAD that's about to move. A
    # turn on another branch keeps running beside the retry.
    # A turn that has already sent its terminal frame is only finishing up:
    # an edit or retry fired on seeing that frame waits for the slot to be
    # given back, as a send does.
    from openprogram.interfaces.server.server_runtime.session_lifecycle import (
        selected_run_blocks,
    )
    if selected_run_blocks(session_id):
        return {"__error__": (
            "a run is currently active — wait for it to finish or stop it first",
            409,
        )}

    with _srv._sessions_lock:
        conv = _srv._sessions.get(session_id)
        if conv is None:
            return {"__error__": ("unknown conv", 404)}
        # conv["messages"] only holds the current head's linear chain.
        # Retry/edit commonly target a sibling that is by definition
        # off-chain, so look up against the whole conversation.
        from openprogram.runtime.context.session_database import default_db as _db_for_retry
        # Which message the new turn sends is decided in the runtime, so
        # every surface (``--print`` too) forks the same way.
        from openprogram.runtime.conversation.turn_admission.branch_fork import ForkError, plan_fork, rows_of_fork
        from openprogram.runtime.permissions.authority import (
            local_owner_authority,
            restricted_mesh_peer_authority,
        )
        authority = authority or restricted_mesh_peer_authority() or local_owner_authority()
        try:
            plan = plan_fork(rows_of_fork(_db_for_retry(), session_id, pivot_id), pivot_id, new_content,
                             authority=authority)
        except ForkError as exc:
            return {"__error__": (str(exc), exc.status)}
        src_user, new_user, new_msg_id = plan.source, plan.message, plan.msg_id
        has_assistant_child = plan.new_branch and new_content is None

    # Reserve the selected branch before any DAG/HEAD mutation. Admission
    # and persistence both remain inside this ownership window.
    refusal = _srv.reserve_operation(
        session_id, "edit" if new_content is not None else "retry", new_msg_id,
        key=f"send:{client_request_id}" if client_request_id else None, on_repeat="refuse",
        fingerprint=fingerprint,
    )
    if refusal is not None:
        return _refused(refusal)
    if _srv._session_deleted(session_id):
        # Deleted after its messages were read: nothing is forked in it.
        _srv._release_run_reservation(session_id, new_msg_id)
        return _deleted_fork(session_id)

    # Retry/edit uses the same durable Agent admission as WS chat. The
    # forked message id is transport/DAG provenance only; execution_id is
    # minted by the canonical store and returned after admission.
    try:
        from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
        from openprogram.runtime.conversation.turn_admission.turn_input import build_turn_request

        adapter = CanonicalAgentAdapter(
            event_sink=lambda env: _srv._broadcast(json.dumps(env, default=str)),
        )
        from openprogram.runtime.conversation.session_settings.session_config import load_session_run_config

        dispatch_attachments, first_index = None, 1
        if attachments or (new_content is None and new_user.get("media")):
            from openprogram.interfaces.server.websocket_actions.chat import _persist_attachments, _attachments_for_dispatch
            from openprogram.state.store.session.files.media import attachments_from_records, records_for_attachments
            session_dir = _db_for_retry()._session_dir(session_id)  # noqa: SLF001
            if attachments:
                new_user["content"] = _persist_attachments(
                    session_id, attachments, str(new_user.get("content") or ""), named_here=from_owner,
                )
            else:
                # A retry sends the pictures its message sent, where they stood.
                first_index = min((row["index"] for row in new_user["media"] if isinstance(row, dict)
                                   and isinstance(row.get("index"), int)), default=1)
                attachments = attachments_from_records(new_user["media"], session_dir)
            dispatch_attachments = _attachments_for_dispatch(attachments)
            if dispatch_attachments:
                # Kept so later requests send them again, after the text
                # (``store.session.media``).
                media = records_for_attachments(session_dir, dispatch_attachments, first_index)
                if media:
                    new_user["media"] = media
        # A retry or an edit makes a new branch that starts with a copy of
        # the settings the branch it leaves from has now (model, effort,
        # permission, Sandbox, Agent), never the settings the old turn ran
        # with: a permission tightened since then stays tightened.
        run_config = load_session_run_config(session_id)
        from openprogram.state.store.session.branch_config import branch_identity
        branch_fields = {}
        if new_content is not None or has_assistant_child:
            branch_fields = {"branch_id": branch_identity(session_id, new_msg_id),
                             "branch_from": src_user.get("predecessor") or "ROOT"}
        request = build_turn_request(
            session_id,
            str(new_user.get("model_input") or new_user.get("content") or ""),
            # The Agent, model, effort, Fast, tools and permission are the
            # branch's the retry starts from, filled at admission
            # (freeze_branch_request); a new fork copies them once.
            agent_id=None,
            source="web",
            msg_id=new_msg_id,
            authority=authority,
            permission={"permission_mode": None},
            run_config=("additional_working_dirs",),
            run_cfg=run_config,
            user_already_persisted=True,
            attachments=dispatch_attachments,
            **branch_fields,
        )
        def write_message() -> None:
            if new_content is not None or has_assistant_child:
                if client_request_id:
                    new_user["client_request_id"] = client_request_id
                _srv._append_msg(conv, new_user, strict=True)

        admission = adapter.admit(
            request,
            trusted_actor=authority,
            user_message_id=new_msg_id,
            assistant_message_id=f"{new_msg_id}_reply",
            config_snapshot_ref=f"session:{session_id}",
            client_request_id=client_request_id, client_request_fingerprint=fingerprint,
            write_message=write_message,
        )
    except Exception as exc:
        _srv._release_run_reservation(session_id, new_msg_id)
        if getattr(exc, "code", None) == "request_admitted":
            # The first attempt was admitted after the look above.
            return _refused(repeated_send(session_id, client_request_id, fingerprint, True))
        if _srv._session_deleted(session_id):
            return _deleted_fork(session_id)
        if getattr(exc, "code", None) == "attachment_refused":
            return {"__error__": (str(exc), 400)}
        from openprogram.state import disk_room
        if disk_room.refused_write(exc):
            return {"__error__": (disk_room.NOT_SENT, 507), "code": disk_room.CODE}
        return {"__error__": (f"retry admission failed: {type(exc).__name__}: {exc}", 500)}

    if _srv._session_deleted(session_id):
        # The deletion listed the work to stop before this was admitted.
        try:
            adapter.fail_admission(admission, reason_code="cancel.session")
        finally:
            _srv._release_run_reservation(session_id, new_msg_id)
        return _deleted_fork(session_id)

    try:
        _srv._save_session(session_id)
    except BaseException as exc:
        adapter.fail_admission(admission, reason_code="user_persist_failed", failure_text=f"{type(exc).__name__}: {exc}")
        _srv._release_run_reservation(session_id, new_msg_id)
        return {"__error__": (f"retry persistence failed: {type(exc).__name__}: {exc}", 500)}

    if plan.replaces:
        # The turn being retried left only an error. The new turn is written
        # and selected, so the failed one goes: a branch per failed attempt
        # is nothing to go back to.
        try:
            _db_for_retry().delete_branch_tail(session_id, str(src_user.get("id")))
        except Exception:
            _log.warning("could not remove the failed turn %s a retry replaced",
                         src_user.get("id"), exc_info=True)

    with _srv._running_tasks_lock:
        task = _srv._running_tasks.get(session_id)
        if task and task.get("msg_id") == new_msg_id:
            task["execution_id"] = admission.execution_id
            task["status_version"] = admission.status_version

    def _run_canonical():
        def _publish_activation(active):
            with _srv._running_tasks_lock:
                task = _srv._running_tasks.get(session_id)
                if task and task.get("execution_id") == active.admission.execution_id:
                    task["status_version"] = active.status_version
            _srv._emit_running_task_event(session_id)

        async def _activate():
            activated = await adapter.activate(
                admission, on_activated=_publish_activation,
            )
            # ``None``: a stop reached the retry before it ran; no result.
            return activated[1] if activated is not None else None

        import asyncio
        try:
            asyncio.run(_activate())
        finally:
            if _srv._finish_owned_run(session_id, new_msg_id):
                _srv._emit_running_task_event(
                    session_id,
                    cleared_msg_id=new_msg_id,
                    cleared_execution_id=admission.execution_id,
                )

    try:
        worker = threading.Thread(target=_run_canonical, args=(), kwargs={}, daemon=True)
    except BaseException as exc:
        adapter.fail_admission(admission, reason_code="agent_runner_error", failure_text=f"{type(exc).__name__}: {exc}")
        _srv._release_run_reservation(session_id, new_msg_id)
        _srv._emit_running_task_event(
            session_id,
            cleared_msg_id=new_msg_id,
            cleared_execution_id=admission.execution_id,
        )
        return {"__error__": (f"retry activation failed: {type(exc).__name__}: {exc}", 500)}
    with _srv._running_tasks_lock:
        task = _srv._running_tasks.get(session_id)
        if task and task.get("msg_id") == new_msg_id:
            task["execution_id"] = admission.execution_id
            task["status_version"] = admission.status_version
    if not _srv._activate_run_reservation(session_id, new_msg_id, worker):
        adapter.fail_admission(
            admission, reason_code="agent_runner_error",
            failure_text="retry execution reservation was lost before startup",
        )
        _srv._release_run_reservation(session_id, new_msg_id)
        _srv._emit_running_task_event(
            session_id,
            cleared_msg_id=new_msg_id,
            cleared_execution_id=admission.execution_id,
        )
        return {"__error__": ("retry execution reservation was lost before startup", 500)}
    _srv._emit_running_task_event(session_id)
    try:
        worker.start()
    except BaseException as exc:
        adapter.fail_admission(admission, reason_code="agent_runner_error", failure_text=f"{type(exc).__name__}: {exc}")
        if _srv._finish_owned_run(session_id, new_msg_id):
            _srv._emit_running_task_event(
                session_id,
                cleared_msg_id=new_msg_id,
                cleared_execution_id=admission.execution_id,
            )
        _srv._release_run_reservation(session_id, new_msg_id)
        return {"__error__": (f"retry activation failed: {type(exc).__name__}: {exc}", 500)}

    return {
        "session_id": session_id,
        "msg_id": new_msg_id,
        "forked_from": src_user.get("id"),
        "execution_id": admission.execution_id,
    }


async def _fork_once(request: Request | None, body: dict, session_id: str, pivot_id: str, **fork: Any) -> JSONResponse:
    """Run a retry or an edit off the event loop, a repeat of it after its first attempt."""
    from openprogram.interfaces.server.websocket_actions.chat.turn_repeat import run_one_attempt
    from openprogram.interfaces.server.websocket_actions.chat.turn_request import client_request_id_of

    request_id = client_request_id_of(body)
    if request_id:
        fork["client_request_id"] = request_id
    if isinstance(request, Request):  # a direct unit-test call has none
        fork["authority"] = normalize_authority(authority_of(request.scope))
        fork["from_owner"] = not limited_access(request.scope)
    result = await run_one_attempt(
        session_id, request_id, _fork_user_turn_and_run, session_id, pivot_id, **fork,
    )
    return _fork_response(result)


@router.post("/api/chat/retry")
async def post_chat_retry(request: Request = None, body: dict = None):
    """Retry the user turn at or above ``msg_id``.

    Forks a sibling user message with the SAME content, runs it, sets
    HEAD to the new turn. Old turn + assistant subtree stay in the DAG,
    reachable via ``< N / M >``, unless the old reply is only an error:
    then the new turn takes its place (``branch_fork.plan_fork``).
    """
    actor, bound_session, body, auth_err = _require_chat_write_actor(request, body)
    if auth_err is not None:
        return auth_err
    if not isinstance(body, dict):
        return JSONResponse(content={"error": "no body"}, status_code=400)
    session_id = body.get("session_id")
    pivot_id = body.get("msg_id")
    if not isinstance(session_id, str) or not session_id or not isinstance(pivot_id, str) or not pivot_id:
        return JSONResponse(
            content={"error": "session_id and msg_id required"}, status_code=400,
        )
    tenant_err = await asyncio.to_thread(_authorize_chat_write_session, actor, session_id, bound_session)
    if tenant_err is not None:
        return tenant_err
    # Same blocking store and admission work as edit; keep it off the loop.
    return await _fork_once(request, body, session_id, pivot_id, new_content=None)


REWIND_MODES = ("code_and_conversation", "conversation", "code")


def _observed_paths(body: dict) -> list[str] | None:
    """The files a rewind request asks to put back too; ``None`` when malformed."""
    value = body.get("restore_observed") or []
    return value if isinstance(value, list) and all(isinstance(path, str) for path in value) else None


def _rewind_plan(session_id: str, msg_id: str, mode: str, restore_observed: list[str]) -> dict:
    """The dry run behind the Rewind dialog. Writes nothing, and leaves crash
    recovery alone while a run owns the session."""
    from openprogram.interfaces.server import server as _srv
    from openprogram.runtime.conversation.rewinds.rewind import plan_rewind

    plan = plan_rewind(
        session_id, msg_id, mode=mode, recover=not _srv._is_run_active(session_id),
        restore_observed=restore_observed,
    )
    return {key: plan.get(key) for key in (
        "status", "mode", "files", "summary", "has_changes", "skipped",
        "observed", "shell_gaps", "no_snapshots", "snapshot_limits", "snapshot_left_out", "beside",
        "code_available", "code_unavailable_reason", "checkpoint", "conflicts",
        "unavailable", "plan_hash", "plan_hashes", "idempotency_key", "user_text",
        "attachments", "linked_impacts", "turns_reverted", "error", "error_code",
    )}


def _with_reserved_run(session_id: str, action, *, scope: str = "branch",
                       key: str | None = None) -> dict:
    """Run a rewind as the selected branch's foreground operation.

    ``scope="conversation"`` for a rewind that restores files: refused while
    another branch runs or waits on an approval, with ``blocking`` naming
    that branch and the ids a Stop of it needs. A repeat carrying the
    ``key`` of the rewind that holds the slot waits for it and then returns
    its outcome (``reserve_operation``)."""
    from openprogram.interfaces.server import server as _srv

    reservation = f"rewind_{uuid.uuid4().hex}"
    refusal = _srv.reserve_operation(session_id, "rewind", reservation, scope=scope, key=key)
    if refusal is not None:
        return {"__error__": (refusal["error"], 409),
                **{key: refusal[key] for key in ("code", "kind", "blocking") if key in refusal}}
    try:
        return action()
    finally:
        _srv._release_run_reservation(session_id, reservation)


def _apply_rewind(
    session_id: str, msg_id: str, plan_hash: str, idempotency_key: str, mode: str,
    restore_observed: list[str],
) -> dict:
    """Do exactly the confirmed plan on the current branch; recovery history
    is not exposed as a sibling when the user continues."""
    from openprogram.interfaces.server import server as _srv
    from openprogram.runtime.conversation.rewinds.rewind import rewind_to
    from openprogram.runtime.conversation.rewinds.rewind_marks import list_rewind_marks

    def apply() -> dict:
        result = rewind_to(
            session_id, msg_id,
            idempotency_key=idempotency_key,
            expected_plan_hash=plan_hash,
            mode=mode,
            restore_observed=restore_observed,
        )
        if result.get("status") != "committed":
            if result.get("error") == "stale_plan":
                return {"__error__": ("Files changed since you asked to rewind. Rewind again.", 409)}
            return {
                "__error__": (result.get("error") or "Could not restore the files", 409),
                "status": result.get("status"),
            }
        mirror_rewound_head(_srv, session_id, result)
        result["marks"] = list_rewind_marks(session_id)
        return result

    from openprogram.interfaces.server.websocket_actions.chat.rewind import (
        mirror_rewound_head, rewind_scope, rewind_slot_key,
    )
    return _with_reserved_run(session_id, apply, scope=rewind_scope(mode),
                              key=rewind_slot_key(idempotency_key))


def _switch_rewind(session_id: str, edge_id, expected_head_id, undo: bool) -> dict:
    from openprogram.interfaces.server import server as _srv
    from openprogram.runtime.conversation.rewinds.rewind_marks import redo_rewind, undo_rewind

    def apply() -> dict:
        result = (undo_rewind if undo else redo_rewind)(
            session_id, edge_id=edge_id, expected_head_id=expected_head_id,
        )
        if result.get("head_changed"):
            _srv._set_active_head(session_id, result.get("new_head_id"))
            _srv.refresh_context_stats(session_id)
        return result

    return _with_reserved_run(session_id, apply)


@router.post("/api/chat/rewind_plan")
async def post_chat_rewind_plan(request: Request = None, body: dict = None):
    """What rewinding to a user message would do, for the Rewind dialog."""
    actor, bound_session, body, auth_err = _require_chat_write_actor(request, body)
    if auth_err is not None:
        return auth_err
    body = body if isinstance(body, dict) else {}
    session_id, msg_id = body.get("session_id"), body.get("msg_id")
    mode = body.get("mode") or "code_and_conversation"
    if not isinstance(session_id, str) or not session_id or not isinstance(msg_id, str) or not msg_id:
        return JSONResponse(content={"error": "session_id and msg_id required"}, status_code=400)
    if mode not in REWIND_MODES:
        return JSONResponse(content={"error": f"unknown mode {mode!r}"}, status_code=400)
    restore_observed = _observed_paths(body)
    if restore_observed is None:
        return JSONResponse(content={"error": "restore_observed must be a list of paths"}, status_code=400)
    tenant_err = await asyncio.to_thread(_authorize_chat_write_session, actor, session_id, bound_session)
    if tenant_err is not None:
        return tenant_err
    return JSONResponse(content=await run_in_threadpool(
        _rewind_plan, session_id, msg_id, mode, restore_observed,
    ))


@router.post("/api/chat/rewind_points")
async def post_chat_rewind_points(request: Request = None, body: dict = None):
    """Every message the conversation can rewind to, newest first."""
    from openprogram.interfaces.server import server as _srv
    from openprogram.runtime.conversation.rewinds.rewind import list_rewind_points

    actor, bound_session, body, auth_err = _require_chat_write_actor(request, body)
    if auth_err is not None:
        return auth_err
    session_id = (body if isinstance(body, dict) else {}).get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return JSONResponse(content={"error": "session_id required"}, status_code=400)
    tenant_err = await asyncio.to_thread(_authorize_chat_write_session, actor, session_id, bound_session)
    if tenant_err is not None:
        return tenant_err
    points = await run_in_threadpool(
        # Whether a turn runs is read under the conversation's lock too.
        lambda: list_rewind_points(session_id, None, recover=not _srv._is_run_active(session_id)),
    )
    return JSONResponse(content={"session_id": session_id, "points": points})


@router.post("/api/chat/rewind_marks")
async def post_chat_rewind_marks(request: Request = None, body: dict = None):
    """Rewound here / Rewind undone rows for the transcript at the current HEAD."""
    from openprogram.runtime.conversation.rewinds.rewind_marks import list_rewind_marks

    actor, bound_session, body, auth_err = _require_chat_write_actor(request, body)
    if auth_err is not None:
        return auth_err
    session_id = (body if isinstance(body, dict) else {}).get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return JSONResponse(content={"error": "session_id required"}, status_code=400)
    tenant_err = await asyncio.to_thread(_authorize_chat_write_session, actor, session_id, bound_session)
    if tenant_err is not None:
        return tenant_err
    marks = await run_in_threadpool(list_rewind_marks, session_id)
    return JSONResponse(content={"session_id": session_id, "marks": marks})


@router.post("/api/chat/rewind")
async def post_chat_rewind(request: Request = None, body: dict = None):
    """Apply the plan /api/chat/rewind_plan showed, in the chosen mode."""
    actor, bound_session, body, auth_err = _require_chat_write_actor(request, body)
    if auth_err is not None:
        return auth_err
    body = body if isinstance(body, dict) else {}
    session_id, msg_id = body.get("session_id"), body.get("msg_id")
    plan_hash, idempotency_key = body.get("plan_hash"), body.get("idempotency_key")
    mode = body.get("mode") or "code_and_conversation"
    if not all(isinstance(v, str) and v for v in (session_id, msg_id, plan_hash, idempotency_key)):
        return JSONResponse(
            content={"error": "session_id, msg_id, plan_hash and idempotency_key required"},
            status_code=400,
        )
    if mode not in REWIND_MODES:
        return JSONResponse(content={"error": f"unknown mode {mode!r}"}, status_code=400)
    restore_observed = _observed_paths(body)
    if restore_observed is None:
        return JSONResponse(content={"error": "restore_observed must be a list of paths"}, status_code=400)
    if mode != "conversation" and isinstance(actor, dict):
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope

        if actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS and not authority_has_scope(actor, "files:write"):
            return JSONResponse(
                content={"error": "FORBIDDEN", "message": "the files:write scope is required"},
                status_code=403,
            )
    tenant_err = await asyncio.to_thread(_authorize_chat_write_session, actor, session_id, bound_session)
    if tenant_err is not None:
        return tenant_err
    result = await run_in_threadpool(
        _apply_rewind, session_id, msg_id, plan_hash, idempotency_key, mode, restore_observed,
    )
    if "__error__" in result:
        message, code = result["__error__"]
        # A refusal names what runs (``kind``) and, for a rewind that
        # restores files, the branch in the way with the ids to stop it.
        return JSONResponse(content={
            "error": message, "status": result.get("status"),
            **{key: result[key] for key in ("code", "kind", "blocking") if key in result},
        }, status_code=code)
    return JSONResponse(content={
        "status": result.get("status"),
        "mode": result.get("mode") or mode,
        "new_head_id": result.get("new_head_id"),
        "head_changed": bool(result.get("head_changed")),
        "turns_reverted": result.get("turns_reverted", 0),
        "user_text": result.get("user_text", ""),
        "restored_paths": result.get("total_restored_paths") or [],
        "skipped": result.get("skipped") or [],
        "observed": result.get("observed") or [],
        "marks": result.get("marks") or [],
        "errors": [str(error) for error in result.get("errors") or []],
    })


async def _switch_response(request: Request | dict | None, body: dict | None, undo: bool):
    actor, bound_session, body, auth_err = _require_chat_write_actor(request, body)
    if auth_err is not None:
        return auth_err
    body = body if isinstance(body, dict) else {}
    session_id = body.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return JSONResponse(content={"error": "session_id required"}, status_code=400)
    tenant_err = await asyncio.to_thread(_authorize_chat_write_session, actor, session_id, bound_session)
    if tenant_err is not None:
        return tenant_err
    result = await run_in_threadpool(
        _switch_rewind, session_id, body.get("edge_id"), body.get("expected_head_id"), undo,
    )
    if "__error__" in result:
        message, code = result["__error__"]
        return JSONResponse(content={"error": message}, status_code=code)
    return JSONResponse(content=result, status_code=200 if result.get("status") == "committed" else 409)


@router.post("/api/chat/rewind_undo")
async def post_chat_rewind_undo(request: Request = None, body: dict = None):
    """Bring back the messages a rewind left. Files stay as they are."""
    return await _switch_response(request, body, undo=True)


@router.post("/api/chat/rewind_redo")
async def post_chat_rewind_redo(request: Request = None, body: dict = None):
    """Go back to the rewound conversation. Files stay as they are."""
    return await _switch_response(request, body, undo=False)


@router.post("/api/chat/edit")
async def post_chat_edit(request: Request = None, body: dict = None):
    """Edit a user message: fork with new content and re-run.

    Same non-destructive behavior as retry — the old turn stays
    accessible as a sibling. Difference: the new sibling's content is
    whatever the user typed in the edit box.
    """
    actor, bound_session, body, auth_err = _require_chat_write_actor(request, body)
    if auth_err is not None:
        return auth_err
    if not isinstance(body, dict):
        return JSONResponse(content={"error": "no body"}, status_code=400)
    session_id = body.get("session_id")
    pivot_id = body.get("msg_id")
    new_content = body.get("content")
    if not isinstance(session_id, str) or not session_id or not isinstance(pivot_id, str) or not pivot_id or new_content is None:
        return JSONResponse(
            content={"error": "session_id, msg_id, content required"},
            status_code=400,
        )
    tenant_err = await asyncio.to_thread(_authorize_chat_write_session, actor, session_id, bound_session)
    if tenant_err is not None:
        return tenant_err
    attachments = body.get("attachments")
    if attachments is not None and (
        not isinstance(attachments, list) or len(attachments) > 20
        or any(not isinstance(item, dict) or not isinstance(item.get("data"), str)
               or item.get("type") not in ("image", "document") for item in attachments)
    ):
        return JSONResponse(content={"error": "Invalid attachment payload (maximum 20 files)"}, status_code=400)
    if not isinstance(new_content, str) or (not new_content.strip() and not attachments):
        return JSONResponse(content={"error": "Message content or attachments required"}, status_code=400)
    # File persistence and admission perform blocking disk IO. Keep the event
    # loop available for other sessions while the reservation owns this edit.
    return await _fork_once(request, body, session_id, pivot_id,
                            new_content=new_content, attachments=attachments)


@router.post("/api/chat/checkout")
async def post_chat_checkout(request: Request = None, body: dict = None):
    """Move the conversation HEAD to a specific commit.

    Pure display op — nothing re-executes and no file changes. The UI
    re-renders the linear history from the new HEAD back to root. Used by
    ``< N / M >`` navigation to switch between sibling versions and by the
    graph view's checkout; a message sent next attaches under the new HEAD.

    Switching is a view change: it is never refused because a turn or an
    operation runs on the branch left or the branch entered. Each keeps
    running on its own branch (``switch_branch``). The response carries
    ``previous_head_id``, the HEAD before the move, so a caller can move
    back, and ``active_branch_id``, the branch now selected.
    """
    from openprogram.interfaces.server import server as _srv

    actor, bound_session, body, auth_err = _require_chat_write_actor(request, body)
    if auth_err is not None:
        return auth_err
    if not isinstance(body, dict):
        return JSONResponse(content={"error": "no body"}, status_code=400)
    session_id = body.get("session_id")
    target_id = body.get("msg_id")
    if not isinstance(session_id, str) or not session_id or not isinstance(target_id, str) or not target_id:
        return JSONResponse(
            content={"error": "session_id and msg_id required"}, status_code=400,
        )
    tenant_err = await asyncio.to_thread(_authorize_chat_write_session, actor, session_id, bound_session)
    if tenant_err is not None:
        return tenant_err
    return await run_in_threadpool(_checkout, _srv, session_id, target_id, body)


def _checkout(_srv, session_id: str, target_id: str, body: dict):
    """Select the branch ending at ``target_id``."""
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    # Validate target_id against the FULL DAG, not the current linear
    # chain — that's the whole point of checkout. Looking it up in
    # conv["messages"] (which only holds the head's chain) means
    # off-branch clicks always 404'd.
    if not db.message_exists(session_id, target_id):
        return JSONResponse(content={"error": "unknown msg"}, status_code=404)
    # Reject checkout to function-internal nodes — a node whose
    # ``caller`` is another call lives inside an Agent method's
    # execution subtree (LLM exec rows, nested code calls). Those are
    # not conversation branches; switching HEAD into one yields a
    # nonsense transcript mixing internal exec output with the
    # user-visible reply. Chain-level turns carry ``caller`` of "ROOT"
    # (user turns, ROOT-hung code records) or "" (reply nodes) — on
    # disk: 0001-u caller='ROOT' pred='ROOT', 0002-l caller=''
    # pred=<user>. The old gate keyed on ``predecessor`` — the CHAIN
    # edge since the parent/called_by rename — and so rejected every
    # turn except the first.
    _node = db.get_node(session_id, target_id)
    if _node is not None and not is_checkout_target(_node):
        return JSONResponse(
            content={"error": "function-internal node is not a checkout target"},
            status_code=400,
        )
    if target_id in db.withdrawn(session_id):
        return JSONResponse(content={"error": "This version was withdrawn by Rewind; use Undo rewind to recover it."}, status_code=409)
    switched = _srv.switch_branch(session_id, target_id, branch_id=body.get("branch_id"))
    if not switched["ok"]:
        return JSONResponse(content={"error": switched["error"], "code": switched["code"]}, status_code=409)
    _srv._save_session(session_id)
    # HEAD moved to another chain, so the context the next request carries
    # is a different set of nodes — re-estimate rather than keep showing the
    # measurement taken on the branch we left.
    _srv.refresh_context_stats(session_id)
    return JSONResponse(content={
        "session_id": session_id,
        "head_id": target_id,
        "previous_head_id": switched["previous_head_id"],
        "active_branch_id": switched["active_branch_id"],
    })


@router.post("/api/chat/branch_session")
async def post_chat_branch_session(request: Request = None, body: dict = None):
    """Copy a conversation into a NEW session up to ``msg_id``.

    Body ``{"session_id", "msg_id"?, "title"?}``; without ``msg_id`` the
    copy ends at HEAD, or at the last finished turn while one runs ("Copy
    conversation" in the ⋯ menu). Unlike checkout this never touches the
    source session and works while a turn runs there.
    Responds with the ``branch_session_result`` data:
    ``{"session_id", "msg_id", "ok", "new_session_id", "error"?, "code"?}``
    — 200 on success, 404 for an unknown session or message, 400 for a
    message that is not a conversation turn or is still being written.
    """
    from openprogram.interfaces.server.websocket_actions.branch import run_branch_session

    actor, bound_session, body, auth_err = _require_chat_write_actor(request, body)
    if auth_err is not None:
        return auth_err
    body = body if isinstance(body, dict) else {}
    raw_session_id = body.get("session_id")
    if raw_session_id is not None and not isinstance(raw_session_id, str):
        return JSONResponse(
            content={"ok": False, "code": "bad_request", "error": "session_id must be a string"},
            status_code=400,
        )
    session_id = raw_session_id.strip() if isinstance(raw_session_id, str) else None
    if session_id:
        tenant_err = await asyncio.to_thread(_authorize_chat_write_session, actor, session_id, bound_session)
        if tenant_err is not None:
            return tenant_err
    data = await run_in_threadpool(
        run_branch_session, session_id, body.get("msg_id"), body.get("title"), body.get("branch_id"),
    )
    if data.get("ok"):
        return JSONResponse(content=data)
    status = {
        "unknown_session": 404,
        "unknown_message": 404,
        "internal": 500,
        "broken_chain": 500,
    }.get(data.get("code") or "", 400)
    return JSONResponse(content=data, status_code=status)
