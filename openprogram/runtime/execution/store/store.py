"""Execution persistence: store."""
from __future__ import annotations

import hashlib

import logging

import json

import time

import uuid


from contextlib import ExitStack, closing, contextmanager


from pathlib import Path

from typing import Any, Callable, Iterator, Mapping


from ..model import CapabilitySet, ExecutionInputRecord, ExecutionRecord, ExecutionStatus, RevisionRecord, TERMINAL_EXECUTION_STATUSES, _json, _snapshot_json


from .shared import (
    ExecutionConflict,
    _fingerprint,
    _event_written,
    _validate_agent_turn_payload,
    _validate_job_agent_payload,
)
from .run_tables import RowConflict, RunRecords, TableHandle, records_for, tables_for
from .state_blobs import StateBlobsOperations
from .projections import ProjectionsOperations
from .commands import CommandsOperations
from .events import EventsOperations
from .records import RecordsOperations

_log = logging.getLogger(__name__)

_UNFINISHED = tuple(status.value for status in ExecutionStatus if status not in TERMINAL_EXECUTION_STATUSES)


class ExecutionStore(StateBlobsOperations, ProjectionsOperations, CommandsOperations, EventsOperations, RecordsOperations):
    """Transactional store with append-only events and materialized records."""

    def __init__(self, path: str | Path, *, records: RunRecords | None = None):
        self.path = Path(path)
        self.tables = tables_for(records if records is not None else records_for(self.path))


    def fresh_view(self) -> "ExecutionStore":
        """This store with everything unfinished in it, also what another process began or changed since the last look.

        A question about one conversation or execution needs no such look: it always sees what others wrote.
        """
        self.tables.take_up_open()
        return self


    def _connect(self) -> TableHandle:
        return self.tables.handle


    def _first_unresolved_effect(self, connection, execution_id: str) -> str | None:
        """An effect of this execution whose outcome is still unknown."""
        row = connection.first("effects", execution_id=execution_id, status=("dispatched", "uncertain"))
        if row is not None:
            return row["effect_id"]
        steps = self.function_steps(execution_id)
        unresolved = steps.unresolved() if steps is not None else ()
        return f"function-step:{execution_id}:{unresolved[0].action_id}" if unresolved else None


    def steps_place(self, session_id: str, execution_id: str):
        """Where the steps of a durable function are recorded, for a process that has no view of this store."""
        from ..function_steps import place_of

        return place_of(self.tables.records.conversations_path, session_id, execution_id)


    def function_steps(self, execution_id: str):
        """What the execution's durable function has done, or None when the execution is unknown."""
        from ..function_steps import FunctionSteps

        record = self.get_execution(execution_id)
        return None if record is None else FunctionSteps(self.steps_place(record.session_id, execution_id))


    @contextmanager
    def _admission_transaction(self, session_id: str) -> Iterator[TableHandle]:
        """Serialize new execution admission with session migration holds.

        A rewind that changes the conversation's files holds them for the
        whole conversation (``operations.workspace_hold``); a new execution
        (a scheduled run, a queued Job) waits for it to end instead of
        starting on files that are being restored."""
        self.tables.ensure_session(session_id)
        from openprogram.state.store.session.operations import wait_for_workspace

        if not wait_for_workspace(session_id):
            raise ExecutionConflict(
                "workspace_rewind",
                "execution admission waits while a rewind restores this conversation's files",
            )
        with self.tables.records.conversation_lock(session_id, timeout=5.0):
            with self._transaction() as connection:
                yield connection


    @contextmanager
    def _ending_transaction(self, execution_id: str) -> Iterator[TableHandle]:
        """A transaction that may end ``execution_id``: what the ending means for its reply is part of it.

        That needs the lock of the conversation, which is taken before the one
        of the run tables. A conversation that stays locked does not hold up
        the ending: the reply then follows, as it is owed
        (``event_effects.settle_ending``).
        """
        execution = self.get_execution(execution_id)
        with ExitStack() as held:
            if execution is not None:
                try:
                    held.enter_context(self.tables.records.conversation_lock(execution.session_id, timeout=5.0))
                except TimeoutError:
                    _log.warning("execution %s changes without the lock of its conversation", execution_id)
            with self._transaction() as connection:
                yield connection


    @contextmanager
    def _transaction(self, *, durable: bool = True) -> Iterator[TableHandle]:
        event_token = _event_written.set(False)
        try:
            with self.tables.transaction(durable=durable) as connection:
                yield connection
            if _event_written.get():
                from ..event_effects import wake_event_effects

                wake_event_effects(self.path)
        finally:
            _event_written.reset(event_token)


    def create_execution(
        self,
        *,
        session_id: str,
        revision_id: str,
        run_id: str | None = None,
        execution_id: str | None = None,
        parent_execution_id: str | None = None,
        source_checkpoint_id: str | None = None,
        capabilities: CapabilitySet = CapabilitySet(),
    ) -> ExecutionRecord:
        with self._admission_transaction(session_id) as connection:
            return self._create_execution_in_transaction(
                connection,
                session_id=session_id,
                revision_id=revision_id,
                run_id=run_id,
                execution_id=execution_id,
                parent_execution_id=parent_execution_id,
                source_checkpoint_id=source_checkpoint_id,
                capabilities=capabilities,
                emit_created_event=True,
            )


    def _create_execution_in_transaction(
        self,
        connection: TableHandle,
        *,
        session_id: str,
        revision_id: str,
        run_id: str | None = None,
        execution_id: str | None = None,
        parent_execution_id: str | None = None,
        source_checkpoint_id: str | None = None,
        capabilities: CapabilitySet = CapabilitySet(),
        emit_created_event: bool = True,
    ) -> ExecutionRecord:
        execution_id = execution_id or f"exec_{uuid.uuid4().hex}"
        if not session_id or not revision_id:
            raise ExecutionConflict(
                "invalid_identity", "session_id and revision_id are required"
            )
        if parent_execution_id is None and source_checkpoint_id is not None:
            raise ExecutionConflict(
                "invalid_checkpoint",
                "root execution cannot have a source checkpoint",
            )
        if self._get_revision(connection, revision_id) is None:
            raise ExecutionConflict(
                "revision_not_found", f"revision not found: {revision_id}"
            )
        if parent_execution_id is not None:
            parent = self._get_execution(connection, parent_execution_id)
            if parent is None:
                raise ExecutionConflict(
                    "parent_not_found", "parent execution does not exist"
                )
            if run_id is None:
                run_id = parent.run_id
            if parent.run_id != run_id or parent.session_id != session_id:
                raise ExecutionConflict(
                    "parent_identity_mismatch",
                    "child execution must share its parent's run and session",
                )
            if source_checkpoint_id is not None:
                checkpoint = connection.get("checkpoints", source_checkpoint_id)
                if checkpoint is None or checkpoint["execution_id"] != parent_execution_id:
                    raise ExecutionConflict(
                        "invalid_checkpoint",
                        "source checkpoint does not belong to the parent execution",
                    )
        run_id = run_id or f"run_{uuid.uuid4().hex}"
        now = time.time()
        run = self._get_run(connection, run_id)
        if run is None:
            connection.insert("runs", {"run_id": run_id, "session_id": session_id, "created_at": now})
        elif run.session_id != session_id:
            raise ExecutionConflict(
                "run_identity_mismatch",
                "run_id is already bound to a different session",
            )
        record = ExecutionRecord(
            execution_id=execution_id,
            run_id=run_id,
            session_id=session_id,
            revision_id=revision_id,
            parent_execution_id=parent_execution_id,
            source_checkpoint_id=source_checkpoint_id,
            status=ExecutionStatus.QUEUED,
            status_version=1,
            capabilities=capabilities,
            created_at=now,
            updated_at=now,
        )
        try:
            self._insert_execution(connection, record)
        except RowConflict as exc:
            raise ExecutionConflict(
                "execution_exists", f"execution already exists: {execution_id}"
            ) from exc
        if emit_created_event:
            self._append_event(
                connection,
                execution_id=execution_id,
                execution_version=record.status_version,
                kind="execution.created",
                payload={"record": record.to_dict()},
                created_at=now,
            )
        return record


    @staticmethod
    def admission_execution_id(session_id: str, key: str) -> str:
        return "exec_" + hashlib.sha256(_json([session_id, key]).encode()).hexdigest()

    def admit_execution(
        self,
        *,
        session_id: str,
        revision_id: str,
        input_ref: str,
        input_hash: str,
        entrypoint: str,
        trusted_actor: Mapping[str, Any],
        config_snapshot_ref: str,
        user_message_id: str | None = None,
        assistant_message_id: str | None = None,
        run_id: str | None = None,
        execution_id: str | None = None,
        parent_execution_id: str | None = None,
        source_checkpoint_id: str | None = None,
        capabilities: CapabilitySet = CapabilitySet(),
        agent_turn_payload: Mapping[str, Any] | None = None,
        job_agent_payload: Mapping[str, Any] | None = None,
        track_process_owner: bool = False,
        admission_key: str | None = None,
        recovery_from: tuple[str, int] | None = None,
        client_request_id: str | None = None,
        client_request_fingerprint: str | None = None,
        write_message: Callable[[], None] | None = None,
    ) -> ExecutionRecord:
        """Admit one execution and its immutable input in one transaction.

        ``write_message`` stores the message the execution answers. It is part
        of that transaction, so neither is there without the other; what it
        raises refuses the admission.

        ``client_request_id`` is the id the client gave the send; one send
        admits one execution per session. A stop that named the send before
        this admission (:meth:`stop_by_request`) is taken here, in the same
        transaction, and the turn ends as stopped when it activates."""
        if not input_ref or not input_hash or not entrypoint or not config_snapshot_ref:
            raise ExecutionConflict(
                "invalid_input", "input_ref, input_hash, entrypoint and config_snapshot_ref are required"
            )
        if not isinstance(trusted_actor, Mapping):
            raise ExecutionConflict("invalid_actor", "trusted_actor must be an object")
        actor_snapshot = _snapshot_json(trusted_actor)
        if agent_turn_payload is not None and job_agent_payload is not None:
            raise ExecutionConflict("invalid_input", "execution input has two Agent payloads")
        if agent_turn_payload is not None and not isinstance(agent_turn_payload, Mapping):
            raise ExecutionConflict("invalid_agent_input", "Agent turn input must be an object")
        if agent_turn_payload is not None:
            _validate_agent_turn_payload(agent_turn_payload)
        if job_agent_payload is not None and not isinstance(job_agent_payload, Mapping):
            raise ExecutionConflict("invalid_job_agent_input", "Job Agent input must be an object")
        if job_agent_payload is not None:
            _validate_job_agent_payload(job_agent_payload)
        agent_payload_json = (
            _json(dict(agent_turn_payload)) if agent_turn_payload is not None else None
        )
        job_payload_json = (
            _json(dict(job_agent_payload)) if job_agent_payload is not None else None
        )
        durable_payload_json = agent_payload_json or job_payload_json
        if job_payload_json is not None and hashlib.sha256(job_payload_json.encode("utf-8")).hexdigest() != input_hash:
            raise ExecutionConflict("input_hash_mismatch", "durable Job Agent input does not match input_hash")
        with self._admission_transaction(session_id) as connection:
            if admission_key is not None:
                if not admission_key or execution_id is not None:
                    raise ExecutionConflict("invalid_admission_key", "Admission key requires a generated identity")
                execution_id = self.admission_execution_id(session_id, admission_key)
                existing = self._get_execution(connection, execution_id)
                if existing is not None:
                    saved = connection.get("execution_inputs", execution_id)
                    durable = connection.get("execution_agent_turn_inputs", execution_id)
                    if (saved is None or existing.session_id != session_id
                            or existing.parent_execution_id != parent_execution_id
                            or existing.source_checkpoint_id != source_checkpoint_id
                            or existing.capabilities != capabilities
                            or saved["input_hash"] != input_hash or saved["entrypoint"] != entrypoint
                            or json.loads(saved["trusted_actor_json"]) != actor_snapshot
                            or saved["config_snapshot_ref"] != config_snapshot_ref
                            or saved["user_message_id"] != user_message_id
                            or saved["assistant_message_id"] != assistant_message_id
                            or (durable["payload_json"] if durable else None) != durable_payload_json):
                        raise ExecutionConflict("admission_key_conflict", "Continuation key has different immutable input")
                    return existing
            if recovery_from is not None:
                from ..recovery.chat_recovery import recovery_state
                previous = self._require_execution(connection, recovery_from[0])
                if previous.session_id != session_id or previous.status_version != recovery_from[1]:
                    raise ExecutionConflict("stale_version", "Interrupted source changed before admission")
                state = recovery_state(self, previous)
                if not state["can_start_new_turn"]:
                    raise ExecutionConflict("recovery_unavailable", str(state["recovery_reason"]))
                if previous.status not in TERMINAL_EXECUTION_STATUSES:
                    self._transition_execution(connection, previous.execution_id,
                        expected_version=previous.status_version, target=ExecutionStatus.INTERRUPTED,
                        reason_code="restart_new_turn", clear_owner=True)
            record = self._create_execution_in_transaction(
                connection,
                session_id=session_id,
                revision_id=revision_id,
                run_id=run_id,
                execution_id=execution_id,
                parent_execution_id=parent_execution_id,
                source_checkpoint_id=source_checkpoint_id,
                capabilities=capabilities,
                emit_created_event=False,
            )
            if track_process_owner:
                from ..process_owner import current_process_owner
                connection.update(
                    "executions",
                    {"owner_lease_json": _json({"process_owner": current_process_owner()})},
                    execution_id=record.execution_id,
                )
                record = self._require_execution(connection, record.execution_id)
            try:
                self._insert_execution_input(
                    connection,
                    ExecutionInputRecord(
                        execution_id=record.execution_id,
                        input_ref=input_ref,
                        input_hash=input_hash,
                        entrypoint=entrypoint,
                        session_id=session_id,
                        user_message_id=user_message_id,
                        assistant_message_id=assistant_message_id,
                        trusted_actor=actor_snapshot,
                        config_snapshot_ref=config_snapshot_ref,
                        created_at=record.created_at,
                    ),
                )
                if durable_payload_json is not None:
                    connection.insert("execution_agent_turn_inputs", {
                        "execution_id": record.execution_id,
                        "payload_json": durable_payload_json,
                        "content_hash": hashlib.sha256(durable_payload_json.encode("utf-8")).hexdigest(),
                        "created_at": record.created_at,
                    })
            except RowConflict as exc:
                raise ExecutionConflict(
                    "execution_input_exists", f"input already exists: {record.execution_id}"
                ) from exc
            if client_request_id:
                # Project the receipt from the immutable turn input. Replaying
                # a request need not load its prompt or attachments.
                branch = None
                if agent_turn_payload is not None and agent_turn_payload["kind"] == "chat":
                    branch = agent_turn_payload["request"].get("branch_id")
                self._bind_client_request(
                    connection, session_id, client_request_id, record.execution_id, now=record.created_at,
                    fingerprint=client_request_fingerprint,
                    admitted_branch_id=branch if isinstance(branch, str) and branch else None,
                )
            self._append_event(
                connection,
                execution_id=record.execution_id,
                execution_version=record.status_version,
                kind="execution.created",
                payload={"record": record.to_dict()},
                created_at=record.created_at,
            )
            if write_message is not None:
                self.tables.before_commit(write_message)
        return record


    #: How long a stop that named a send waits for that send's admission. A
    #: send is admitted within moments of the stop on the same connection;
    #: the window covers a reconnect that delivers the stop first.
    STOP_MARK_SECONDS = 600.0


    def _bind_client_request(
        self, connection: TableHandle, session_id: str, client_request_id: str,
        execution_id: str, *, now: float, fingerprint: str | None, admitted_branch_id: str | None,
    ) -> None:
        """Record the send's id on its admission and take a stop that named it."""
        try:
            connection.update(
                "execution_inputs", {"client_request_id": client_request_id,
                                     "client_request_fingerprint": fingerprint,
                                     "admitted_branch_id": admitted_branch_id},
                execution_id=execution_id,
            )
        except RowConflict as exc:
            raise ExecutionConflict(
                "request_admitted",
                f"this send was already admitted in session {session_id}",
            ) from exc
        mark = connection.get("execution_stop_marks", session_id, client_request_id)
        if mark is None or mark["execution_id"] is not None:
            return
        if mark["expires_at"] <= now:
            connection.delete("execution_stop_marks", session_id=session_id,
                              client_request_id=client_request_id)
            return
        connection.update(
            "execution_stop_marks", {"execution_id": execution_id},
            session_id=session_id, client_request_id=client_request_id,
        )


    def execution_for_request(self, session_id: str, client_request_id: str) -> str | None:
        """The execution a send admitted, or None before its admission."""
        self.tables.ensure_session(session_id)
        with closing(self._connect()) as connection:
            row = connection.first(
                "execution_inputs", session_id=session_id, client_request_id=client_request_id,
            )
            return row["execution_id"] if row is not None else None


    def request_receipt(self, session_id: str, client_request_id: str,
                        fingerprint: str | None) -> dict | None:
        """Identify a durable send without handing out its content or fingerprint."""
        self.tables.ensure_session(session_id)
        with self.tables.lock, closing(self._connect()) as connection:
            row = connection.first(
                "execution_inputs", session_id=session_id, client_request_id=client_request_id,
            )
            if row is None:
                return None
            expected = row.get("client_request_fingerprint")
            if fingerprint is not None and not expected:
                # A pre-fingerprint row is still a used key. It cannot
                # establish ownership of this command or reveal its run.
                return {"matches": False}
            matches = bool(fingerprint and fingerprint == expected)
            execution = connection.get("executions", row["execution_id"])
            if (execution is None or execution.get("session_id") != session_id
                    or not row.get("user_message_id") or not execution.get("status")
                    or type(execution.get("status_version")) is not int or execution["status_version"] < 1):
                # The key exists, so a missing snapshot must not allow a new admission.
                return {"matches": matches}
            branch = row.get("admitted_branch_id")
            return {
                "execution_id": row["execution_id"],
                "original_msg_id": row["user_message_id"],
                "matches": matches,
                "status": execution["status"],
                "status_version": execution["status_version"],
                **({"admitted_branch_id": branch} if matches and branch else {}),
            }


    def request_of_execution(self, execution_id: str) -> str | None:
        """The ``client_request_id`` of the send that admitted this execution, if it had one."""
        self.tables.ensure_execution(execution_id)
        with closing(self._connect()) as connection:
            row = connection.get("execution_inputs", execution_id)
            return row["client_request_id"] if row is not None else None


    def stop_by_request(
        self,
        *,
        session_id: str,
        client_request_id: str,
        command_id: str,
        actor: Mapping[str, Any],
        reason_code: str,
        now: float | None = None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Stop the turn a send starts, whether or not it was admitted yet.

        One transaction decides: when the send admitted an execution, its id
        comes back (``(execution_id, None)``) and the caller stops it like
        any other. Before that, a stop mark is written for the send, or the
        one already there is kept (``(None, mark)``); the send's admission
        takes it. A mark is a value of the conversation, so it outlives a
        Worker restart, and lapses after :data:`STOP_MARK_SECONDS`.
        """
        if not session_id or not client_request_id or not command_id:
            raise ExecutionConflict("invalid_target", "a stop by request names its session and send")
        now = time.time() if now is None else now
        self.tables.ensure_session(session_id)
        with self._transaction() as connection:
            row = connection.first(
                "execution_inputs", session_id=session_id, client_request_id=client_request_id,
            )
            if row is not None:
                return row["execution_id"], None
            mark = connection.get("execution_stop_marks", session_id, client_request_id)
            if mark is not None and mark["expires_at"] > now:
                return None, mark
            connection.delete(
                "execution_stop_marks", session_id=session_id,
                where=lambda found: found["execution_id"] is None and found["expires_at"] <= now,
            )
            mark = connection.insert("execution_stop_marks", {
                "session_id": session_id,
                "client_request_id": client_request_id,
                "command_id": command_id,
                "actor_json": _json(_snapshot_json(actor)),
                "reason_code": reason_code,
                "created_at": now,
                "expires_at": now + self.STOP_MARK_SECONDS,
            }, on_conflict="replace")
            return None, mark


    def stop_mark_for(self, execution_id: str) -> dict[str, Any] | None:
        """The stop mark the admission of ``execution_id`` took, if any."""
        self.tables.ensure_execution(execution_id)
        with closing(self._connect()) as connection:
            return connection.first("execution_stop_marks", execution_id=execution_id)


    def drop_stop_mark(self, execution_id: str) -> None:
        """Forget a taken stop mark once its stop is written."""
        with self._transaction() as connection:
            connection.delete("execution_stop_marks", execution_id=execution_id)


    def get_execution_input(self, execution_id: str) -> ExecutionInputRecord | None:
        self.tables.ensure_execution(execution_id)
        with closing(self._connect()) as connection:
            row = connection.get("execution_inputs", execution_id)
            return self._execution_input(row) if row is not None else None


    def list_inputs_for_session(self, session_id: str) -> list[ExecutionInputRecord]:
        """The message anchors of every execution a session admitted."""
        self.tables.ensure_session(session_id)
        with closing(self._connect()) as connection:
            return [self._execution_input(row) for row in connection.rows("execution_inputs", session_id=session_id)]


    def get_agent_turn_input(self, execution_id: str) -> Mapping[str, Any] | None:
        payload = self._get_durable_agent_input(execution_id)
        if payload is None or payload.get("kind") == "job_agent":
            return None
        _validate_agent_turn_payload(payload)
        return _snapshot_json(payload)


    def get_job_agent_input(self, execution_id: str) -> Mapping[str, Any] | None:
        payload = self._get_durable_agent_input(execution_id)
        if payload is None or payload.get("kind") != "job_agent":
            return None
        _validate_job_agent_payload(payload)
        return _snapshot_json(payload)


    def job_released(self, job_id: str) -> bool:
        """Whether a Job was handed to the dispatcher: it waits in no inbox any more."""
        row = self._job_admission(job_id)
        return row is not None and row["state"] != "preparing" and (
            row["state"] != "queued" or bool(row["dispatch_ready"]))


    def job_to_start(self, job_id: str) -> bool:
        """Whether the dispatcher still has a Job. One whose admission ended is
        started by nobody, even where its execution was left queued."""
        row = self._job_admission(job_id)
        return row is not None and (
            row["state"] in ("live", "stopping") or row["state"] == "queued" and bool(row["dispatch_ready"]))


    def _job_admission(self, job_id: str) -> dict | None:
        self.tables.ensure_execution(job_id)
        with closing(self._connect()) as connection:
            return connection.first("job_admissions", job_id=job_id)


    def _get_durable_agent_input(self, execution_id: str) -> dict[str, Any] | None:
        self.tables.ensure_execution(execution_id)
        with closing(self._connect()) as connection:
            row = connection.get("execution_agent_turn_inputs", execution_id)
        if row is None:
            return None
        payload_raw = str(row["payload_json"])
        if hashlib.sha256(payload_raw.encode("utf-8")).hexdigest() != str(row["content_hash"]):
            raise ExecutionConflict("agent_input_hash_mismatch", "stored Agent turn input failed integrity validation")
        payload = json.loads(payload_raw)
        if not isinstance(payload, dict):
            raise ExecutionConflict("invalid_agent_input", "stored Agent turn input must be an object")
        return payload


    def _copy_execution_input_in_transaction(
        self,
        connection: TableHandle,
        *,
        source_execution_id: str,
        child_execution_id: str,
        created_at: float,
        assistant_message_id: str | None = None,
    ) -> ExecutionInputRecord:
        row = connection.get("execution_inputs", source_execution_id)
        if row is None:
            raise ExecutionConflict(
                "execution_input_missing",
                "branch source must have an immutable execution input",
            )
        source = self._execution_input(row)
        child = ExecutionInputRecord(
            execution_id=child_execution_id,
            input_ref=source.input_ref,
            input_hash=source.input_hash,
            entrypoint=source.entrypoint,
            session_id=source.session_id,
            user_message_id=source.user_message_id,
            assistant_message_id=assistant_message_id or source.assistant_message_id,
            trusted_actor=source.trusted_actor,
            config_snapshot_ref=source.config_snapshot_ref,
            created_at=created_at,
        )
        self._insert_execution_input(connection, child)
        payload = connection.get("execution_agent_turn_inputs", source_execution_id)
        if payload is not None:
            if hashlib.sha256(payload["payload_json"].encode("utf-8")).hexdigest() != payload["content_hash"]:
                raise ExecutionConflict("agent_input_hash_mismatch", "branch source Agent input failed integrity validation")
            connection.insert("execution_agent_turn_inputs", {
                "execution_id": child_execution_id,
                "payload_json": payload["payload_json"],
                "content_hash": payload["content_hash"],
                "created_at": created_at,
            })
        return child

    def clone_execution_input(
        self,
        *,
        source_execution_id: str,
        child_execution_id: str,
        overrides: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Clone an execution's immutable input record (plus merged overrides) for a forked child."""
        self.tables.ensure_execution(source_execution_id)
        self.tables.ensure_execution(child_execution_id)
        override_map = dict(overrides or {})
        now = time.time()
        with self._transaction() as connection:
            row = connection.get("execution_inputs", source_execution_id)
            if row is None:
                return {"cloned": False, "overrides": override_map}
            existing_child = connection.get("execution_inputs", child_execution_id)
            if existing_child is None:
                source = self._execution_input(row)
                child_input = ExecutionInputRecord(
                    execution_id=child_execution_id,
                    input_ref=source.input_ref,
                    input_hash=source.input_hash,
                    entrypoint=source.entrypoint,
                    session_id=source.session_id,
                    user_message_id=source.user_message_id,
                    assistant_message_id=f"{child_execution_id}_reply",
                    trusted_actor=source.trusted_actor,
                    config_snapshot_ref=source.config_snapshot_ref,
                    created_at=now,
                )
                self._insert_execution_input(connection, child_input)
            agent_row = connection.get("execution_agent_turn_inputs", source_execution_id)
            merged_payload: dict[str, Any] | None = None
            if agent_row is not None:
                raw_json = str(agent_row["payload_json"])
                if hashlib.sha256(raw_json.encode("utf-8")).hexdigest() != str(agent_row["content_hash"]):
                    raise ExecutionConflict(
                        "agent_input_hash_mismatch",
                        "branch source Agent input failed integrity validation",
                    )
                parsed = json.loads(raw_json)
                merged_payload = dict(parsed) if isinstance(parsed, dict) else {}
                for k, v in override_map.items():
                    if v is not None:
                        merged_payload[k] = v
                if connection.get("execution_agent_turn_inputs", child_execution_id) is None:
                    encoded = json.dumps(merged_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                    connection.insert("execution_agent_turn_inputs", {
                        "execution_id": child_execution_id,
                        "payload_json": encoded,
                        "content_hash": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
                        "created_at": now,
                    })
            return {"cloned": True, "overrides": override_map, "agent_turn_input": merged_payload}


    @staticmethod
    def _insert_execution_input(
        connection: TableHandle, record: ExecutionInputRecord
    ) -> None:
        connection.insert("execution_inputs", {
            "execution_id": record.execution_id,
            "input_ref": record.input_ref,
            "input_hash": record.input_hash,
            "entrypoint": record.entrypoint,
            "session_id": record.session_id,
            "user_message_id": record.user_message_id,
            "assistant_message_id": record.assistant_message_id,
            "trusted_actor_json": _json(record.trusted_actor),
            "config_snapshot_ref": record.config_snapshot_ref,
            "created_at": record.created_at,
        })


    def create_revision(
        self,
        *,
        manifest: Mapping[str, Any],
        revision_id: str | None = None,
        parent_revision_id: str | None = None,
    ) -> RevisionRecord:
        manifest_value = _snapshot_json(manifest)
        content_hash = _fingerprint(
            {"parent_revision_id": parent_revision_id, "manifest": manifest_value}
        )
        requested_id = revision_id
        revision_id = revision_id or f"rev_{content_hash[:32]}"
        with self._transaction() as connection:
            return self._create_revision_in_transaction(
                connection,
                manifest=manifest_value,
                revision_id=revision_id,
                parent_revision_id=parent_revision_id,
                requested_id=requested_id,
                content_hash=content_hash,
            )


    def _create_revision_in_transaction(
        self,
        connection: TableHandle,
        *,
        manifest: Mapping[str, Any],
        revision_id: str | None,
        parent_revision_id: str | None,
        requested_id: str | None = None,
        content_hash: str | None = None,
    ) -> RevisionRecord:
        manifest_value = _snapshot_json(manifest)
        content_hash = content_hash or _fingerprint(
            {"parent_revision_id": parent_revision_id, "manifest": manifest_value}
        )
        revision_id = revision_id or f"rev_{content_hash[:32]}"
        existing = self._get_revision(connection, revision_id)
        if existing is not None:
            if (
                existing.content_hash != content_hash
                or existing.parent_revision_id != parent_revision_id
            ):
                raise ExecutionConflict(
                    "revision_id_collision",
                    f"revision_id already names different content: {revision_id}",
                )
            return existing
        # Preserve and reuse pre-v3 rows whose identity was hashed from only
        # the manifest.  Their stored hash remains untouched.
        for row in connection.rows("revisions", parent_revision_id=parent_revision_id):
            legacy = self._revision(row)
            if legacy.manifest == manifest_value:
                if requested_id is not None and legacy.revision_id != requested_id:
                    raise ExecutionConflict(
                        "revision_id_collision",
                        "explicit revision_id conflicts with existing content: "
                        f"{requested_id}",
                    )
                return legacy
        by_content_row = connection.first("revisions", content_hash=content_hash)
        if by_content_row is not None:
            by_content = self._revision(by_content_row)
            if by_content.parent_revision_id == parent_revision_id:
                if requested_id is not None and by_content.revision_id != requested_id:
                    raise ExecutionConflict(
                        "revision_id_collision",
                        "explicit revision_id conflicts with existing content: "
                        f"{requested_id}",
                    )
                return by_content
            raise ExecutionConflict(
                "revision_content_exists",
                f"revision content already exists as {by_content.revision_id}",
            )
        if (
            parent_revision_id is not None
            and self._get_revision(connection, parent_revision_id) is None
        ):
            raise ExecutionConflict(
                "parent_revision_not_found",
                f"parent revision not found: {parent_revision_id}",
            )
        now = time.time()
        connection.insert("revisions", {
            "revision_id": revision_id,
            "parent_revision_id": parent_revision_id,
            "content_hash": content_hash,
            "manifest_json": _json(manifest_value),
            "created_at": now,
        })
        return RevisionRecord(
            revision_id=revision_id,
            parent_revision_id=parent_revision_id,
            content_hash=content_hash,
            manifest=manifest_value,
            created_at=now,
        )


    def get_revision(self, revision_id: str) -> RevisionRecord | None:
        with closing(self._connect()) as connection:
            return self._get_revision(connection, revision_id)


    def get_execution(self, execution_id: str) -> ExecutionRecord | None:
        with closing(self._connect()) as connection:
            return self._get_execution(connection, execution_id)


    def list_for_session(self, session_id: str) -> list[ExecutionRecord]:
        """Read a session's complete execution history, including terminal work."""
        self.tables.ensure_session(session_id)
        with closing(self._connect()) as connection:
            return [self._record(row) for row in connection.rows(
                "executions", session_id=session_id, order=("-created_at", "execution_id"),
            )]


    def list_nonterminal(
        self, *, session_id: str | None = None
    ) -> list[ExecutionRecord]:
        filters = {} if session_id is None else {"session_id": session_id}
        with closing(self._connect()) as connection:
            return [self._record(row) for row in connection.rows(
                "executions",
                status=_UNFINISHED,
                order=("created_at", "execution_id"),
                **filters,
            )]


    def transition_execution(
        self,
        execution_id: str,
        *,
        expected_version: int,
        target: ExecutionStatus,
        reason_code: str | None = None,
    ) -> ExecutionRecord:
        with self._ending_transaction(execution_id) as connection:
            return self._transition_execution(
                connection,
                execution_id,
                expected_version=expected_version,
                target=target,
                reason_code=reason_code,
            )
