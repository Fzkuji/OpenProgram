"""The blocking client: the asynchronous one on an event loop of its own.

``OpenProgram`` runs an :class:`AsyncOpenProgram` on a private loop in a
daemon thread and waits for each call there, so a script, a notebook or a
thread pool uses it without ``asyncio``. Events and results are the same
objects; an :class:`ApprovalRequest` or :class:`Question` from here answers
by blocking.
"""
from __future__ import annotations

import asyncio
import dataclasses
import threading
from typing import Any, Callable, Iterator, Sequence

from openprogram.interfaces.sdk import events as ev
from openprogram.interfaces.sdk.client import AsyncOpenProgram, AsyncProgramRun, AsyncSession, AsyncTurn
from openprogram.interfaces.sdk.middleware import SDKMiddleware


class _Loop:
    """One event loop in a daemon thread; :meth:`call` runs a coroutine there and waits."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="openprogram-sdk",
                                        daemon=True)
        self._thread.start()

    def call(self, coroutine) -> Any:
        if threading.current_thread() is self._thread:
            raise RuntimeError("a blocking OpenProgram call from inside one of its own callbacks")
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)
        if not self._thread.is_alive():
            self.loop.close()


def _blocking(loop: _Loop, event: ev.Event) -> ev.Event:
    """``event`` answering by blocking, for an event that waits for an answer."""
    answer = getattr(event, "_answer", None)
    if answer is None:
        return event
    return dataclasses.replace(event, _answer=lambda *args: loop.call(answer(*args)))


class _Followed:
    """The blocking face of a turn or a Program run."""

    def __init__(self, loop: _Loop, inner) -> None:
        self._loop = loop
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        if name in ("session_id", "execution_id", "status", "msg_id", "node_id", "name",
                    "permission_mode", "request_id"):
            return getattr(self._inner, name)
        raise AttributeError(name)

    def __iter__(self) -> Iterator[ev.Event]:
        stream = self._inner.__aiter__()
        while True:
            try:
                event = self._loop.call(stream.__anext__())
            except StopAsyncIteration:
                return
            yield _blocking(self._loop, event)

    def cancel(self) -> None:
        """Stop it."""
        self._loop.call(self._inner.cancel())


class Turn(_Followed):
    """A turn the Worker runs: iterate it for events, :meth:`result` waits for its end."""

    _inner: AsyncTurn

    def result(self) -> ev.TurnResult:
        """Wait for the turn's end. A failed or refused turn raises."""
        return self._loop.call(self._inner.result())

    def steer(self, text: str, *, attachments: list[dict] | None = None) -> dict:
        """Inject live steering instructions into this running turn."""
        return self._loop.call(self._inner.steer(text, attachments=attachments))

    def pause(self, *, reason: str | None = None) -> dict:
        """Pause the running turn at the next safe point."""
        return self._loop.call(self._inner.pause(reason=reason))

    def continue_turn(self) -> dict:
        """Resume a paused turn."""
        return self._loop.call(self._inner.continue_turn())

    def fork(self, *, manifest_id: str, checkpoint_id: str, proof_hash: str) -> dict:
        """Fork this turn's execution from a validated checkpoint."""
        return self._loop.call(self._inner.fork(
            manifest_id=manifest_id,
            checkpoint_id=checkpoint_id,
            proof_hash=proof_hash,
        ))

    def retry(self) -> dict:
        """Retry this turn's execution."""
        return self._loop.call(self._inner.retry())


class ProgramRun(_Followed):
    """A Program entry running on the Worker."""

    _inner: AsyncProgramRun

    def result(self) -> ev.ProgramResult:
        """Wait for the run's end; a failed run raises :class:`ProgramFailed`."""
        return self._loop.call(self._inner.result())


def _iter_sync_stream(loop: _Loop, async_iterable: Any) -> Iterator[Any]:
    stream = async_iterable.__aiter__()
    try:
        while True:
            try:
                yield loop.call(stream.__anext__())
            except StopAsyncIteration:
                return
    finally:
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            try:
                loop.call(aclose())
            except RuntimeError:
                pass


class Session:
    """One conversation; see :class:`AsyncSession`."""

    def __init__(self, loop: _Loop, inner: AsyncSession) -> None:
        self._loop = loop
        self._inner = inner

    @property
    def id(self) -> str:
        return self._inner.id

    def __repr__(self) -> str:
        return f"Session({self.id!r})"

    def send(self, text: str, **options: Any) -> Turn:
        """Send ``text``; returns the turn (see :meth:`AsyncSession.send`)."""
        return Turn(self._loop, self._loop.call(self._inner.send(text, **options)))

    def run(self, text: str, *, on_approval: Callable[[ev.ApprovalRequest], Any] | None = None,
            on_question: Callable[[ev.Question], Any] | None = None,
            on_text: Callable[[str], Any] | None = None, **options: Any) -> ev.TurnResult:
        """Send ``text`` and wait for the reply (see :meth:`AsyncSession.run`).

        The handlers run in this thread, so they may block or prompt.
        """
        if on_approval is None and on_question is None:
            options.setdefault("interactive", False)
        turn = self.send(text, **options)
        for event in turn:
            if isinstance(event, ev.TextDelta) and on_text is not None:
                on_text(event.text)
            elif isinstance(event, ev.ApprovalRequest):
                verdict = on_approval(event) if on_approval is not None else False
                if verdict:
                    event.approve(verdict if isinstance(verdict, str) else "once")
                else:
                    event.deny()
            elif isinstance(event, ev.Question):
                answer = on_question(event) if on_question is not None else None
                if answer is None:
                    event.decline()
                else:
                    event.answer(answer)
        return turn.result()

    def stream_object(self, text: str, schema: Any, **options: Any) -> Iterator[dict[str, Any] | Any]:
        """Synchronously iterate progressive partial structured objects then the validated result."""
        return _iter_sync_stream(self._loop, self._inner.stream_object(text, schema, **options))

    def set_model(self, model: str) -> None:
        """Keep ``model`` (``provider/model``) for this conversation's later turns."""
        self._loop.call(self._inner.set_model(model))

    def messages(self) -> list[ev.Message]:
        """The messages of the conversation's current branch."""
        return self._loop.call(self._inner.messages())

    def run_program(self, name: str, **arguments: Any) -> ProgramRun:
        """Start Program entry ``name`` in this conversation."""
        return ProgramRun(self._loop, self._loop.call(self._inner.run_program(name, **arguments)))

    def archive(self) -> dict:
        """Archive this conversation (reversible)."""
        return self._loop.call(self._inner.archive())

    def unarchive(self) -> dict:
        """Unarchive this conversation."""
        return self._loop.call(self._inner.unarchive())

    def delete(self) -> dict:
        """Permanently delete this conversation on the Worker."""
        return self._loop.call(self._inner.delete())

    def fork_at(self, msg_id: str) -> dict:
        """Move HEAD to ``msg_id`` so the next turn forks a sibling branch."""
        return self._loop.call(self._inner.fork_at(msg_id))

    def retry_turn(self, msg_id: str) -> dict:
        """Retry user turn ``msg_id``."""
        return self._loop.call(self._inner.retry_turn(msg_id))


class OpenProgram:
    """A blocking client of one Worker; see :class:`AsyncOpenProgram` for the arguments.

    ``with OpenProgram() as op:`` connects (starting this profile's Worker
    when none runs) and closes at the end of the block.
    """

    def __init__(self, *, url: str | None = None, token: str | None = None,
                 start: bool = True,
                 middlewares: Sequence[SDKMiddleware] = (),
                 auto_reconnect: bool = False,
                 max_reconnect_attempts: int = 5,
                 reconnect_base_delay_s: float = 0.25) -> None:
        self._loop = _Loop()
        self._client = self._loop.call(_build(
            url, token, start, middlewares,
            auto_reconnect, max_reconnect_attempts, reconnect_base_delay_s,
        ))
        self._closed = False

    def __enter__(self) -> "OpenProgram":
        try:
            self._loop.call(self._client._connected())
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    @property
    def server(self) -> dict:
        """Who the Worker says it is."""
        return self._client.server

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._loop.call(self._client.close())
        finally:
            self._loop.stop()

    def session(self, session_id: str | None = None, *, agent: str | None = None,
                project: str | None = None) -> Session:
        """A conversation: ``session_id`` resumes one, none starts a new one."""
        return Session(self._loop, self._client.session(session_id, agent=agent, project=project))

    def sessions(self) -> list[ev.SessionInfo]:
        """Every conversation, most recently updated first."""
        return self._loop.call(self._client.sessions())

    def agents(self) -> list[ev.AgentInfo]:
        """The saved Agents."""
        return self._loop.call(self._client.agents())

    def models(self) -> list[ev.ModelInfo]:
        """The models enabled in Settings."""
        return self._loop.call(self._client.models())

    def run_program(self, name: str, arguments: dict | None = None, *,
                    session_id: str | None = None) -> ProgramRun:
        """Start Program entry ``name`` with ``arguments``."""
        return ProgramRun(self._loop, self._loop.call(
            self._client.run_program(name, arguments, session_id=session_id)))

    def stream_object(
        self,
        text: str,
        schema: Any,
        *,
        agent: str | None = None,
        project: str | None = None,
        **options: Any,
    ) -> Iterator[dict[str, Any] | Any]:
        """Start a conversation and stream progressive partial objects then the validated model."""
        return _iter_sync_stream(
            self._loop,
            self._client.stream_object(
                text,
                schema,
                agent=agent,
                project=project,
                **options,
            ),
        )

    def health(self) -> dict:
        """Check Worker liveness and product version."""
        return self._loop.call(self._client.health())

    def replay_execution(self, execution_id: str, *, after_sequence: int = 0) -> dict:
        """Fetch execution events and snapshot after ``after_sequence``."""
        return self._loop.call(self._client.replay_execution(execution_id, after_sequence=after_sequence))

    def export_trajectory(
        self,
        execution_id: str,
        *,
        format: str = "json",
        include_audit: bool = False,
    ):
        """Export redacted durable execution trajectory."""
        return self._loop.call(
            self._client.export_trajectory(execution_id, format=format, include_audit=include_audit)
        )

    def replay_counterfactual(
        self,
        execution_id: str,
        *,
        fork_at_step: int = 0,
        override_model: str | None = None,
        override_prompt: str | None = None,
        override_tool_results: dict | None = None,
        override_params: dict | None = None,
    ) -> dict:
        """Run counterfactual replay from ``fork_at_step`` over a prior execution trajectory."""
        return self._loop.call(
            self._client.replay_counterfactual(
                execution_id,
                fork_at_step=fork_at_step,
                override_model=override_model,
                override_prompt=override_prompt,
                override_tool_results=override_tool_results,
                override_params=override_params,
            )
        )

    def send_workflow_signal(self, execution_id: str, signal_key: str, payload=None) -> dict:
        """Deliver a durable workflow signal to ``execution_id``."""
        return self._loop.call(
            self._client.send_workflow_signal(execution_id, signal_key, payload=payload)
        )

    def list_workflows(self) -> list[dict[str, Any]]:
        """List registered durable workflows."""
        return self._loop.call(self._client.list_workflows())

    def run_workflow(
        self,
        name: str,
        *,
        input_data: dict[str, Any] | None = None,
        execution_id: str | None = None,
        session_id: str | None = None,
        max_concurrency: int | None = None,
    ) -> dict:
        """Start a registered durable workflow by name."""
        return self._loop.call(
            self._client.run_workflow(
                name,
                input_data=input_data,
                execution_id=execution_id,
                session_id=session_id,
                max_concurrency=max_concurrency,
            )
        )

    def list_workflow_dlq(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List dead-lettered workflow failures."""
        return self._loop.call(self._client.list_workflow_dlq(status=status, limit=limit))

    def replay_workflow_dlq(
        self,
        dlq_id: str,
        *,
        override_input: dict[str, Any] | None = None,
    ) -> dict:
        """Replay one dead-lettered workflow record."""
        return self._loop.call(
            self._client.replay_workflow_dlq(dlq_id, override_input=override_input)
        )

    def create_eval_suite(
        self,
        name: str,
        cases: list[dict[str, Any]],
        *,
        description: str = "",
        suite_id: str | None = None,
    ) -> dict:
        """Create an evaluation suite over execution trajectories."""
        return self._loop.call(
            self._client.create_eval_suite(
                name, cases, description=description, suite_id=suite_id
            )
        )

    def list_eval_suites(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List registered evaluation suites."""
        return self._loop.call(self._client.list_eval_suites(limit=limit))

    def run_eval(self, suite_id: str, *, version: int | None = None) -> dict:
        """Run evaluation suite ``suite_id`` and return the report envelope."""
        return self._loop.call(self._client.run_eval(suite_id, version=version))

    def update_eval_suite(
        self,
        suite_id: str,
        *,
        cases: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Publish a new immutable version for evaluation suite ``suite_id``."""
        return self._loop.call(
            self._client.update_eval_suite(
                suite_id,
                cases=cases,
                name=name,
                description=description,
            )
        )

    def get_eval_run(self, run_id: str) -> dict:
        """Fetch an evaluation run report by ID."""
        return self._loop.call(self._client.get_eval_run(run_id))

    def post_team_message(
        self,
        project_id: str,
        *,
        sender_id: str,
        body: str,
        recipient_id: str | None = None,
        kind: str = "note",
    ) -> dict:
        """Post a message to a project team coordinator inbox."""
        return self._loop.call(
            self._client.post_team_message(
                project_id,
                sender_id=sender_id,
                body=body,
                recipient_id=recipient_id,
                kind=kind,
            )
        )

    def list_team_messages(
        self,
        project_id: str,
        *,
        recipient_id: str | None = None,
        after_seq: int = 0,
    ) -> list[dict[str, Any]]:
        """List persistent messages from a project team coordinator."""
        return self._loop.call(
            self._client.list_team_messages(
                project_id,
                recipient_id=recipient_id,
                after_seq=after_seq,
            )
        )

    def attach_turn(self, session_id: str, execution_id: str, *, after_sequence: int = 0) -> Turn:
        """Attach to an existing execution and stream its events."""
        return Turn(self._loop, self._loop.call(
            self._client.attach_turn(session_id, execution_id, after_sequence=after_sequence)))

    def create_api_key(
        self,
        name: str,
        *,
        role: str = "member",
        scopes: list[str] | tuple[str, ...] | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        principal_id: str | None = None,
        ttl_seconds: float | None = None,
        expires_in_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Create a hashed scoped ``opk_`` API key."""
        return self._loop.call(
            self._client.create_api_key(
                name,
                role=role,
                scopes=scopes,
                workspace_id=workspace_id,
                org_id=org_id,
                principal_id=principal_id,
                ttl_seconds=ttl_seconds,
                expires_in_seconds=expires_in_seconds,
            )
        )

    def list_api_keys(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List non-secret API key metadata records."""
        return self._loop.call(self._client.list_api_keys(workspace_id=workspace_id))

    def revoke_api_key(self, key_id: str) -> dict[str, Any]:
        """Revoke an API key by ``key_id``."""
        return self._loop.call(self._client.revoke_api_key(key_id))

    def list_audit_events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List tamper-evident hash-chained audit events."""
        return self._loop.call(self._client.list_audit_events(limit=limit))

    def verify_audit_chain(self) -> dict[str, Any]:
        """Verify cryptographic integrity of the audit hash chain."""
        return self._loop.call(self._client.verify_audit_chain())

    def export_audit(self, *, fmt: str = "jsonl", limit: int = 1000) -> Any:
        """Export hash-chained audit entries."""
        return self._loop.call(self._client.export_audit(fmt=fmt, limit=limit))

    def usage_workspaces(self, *, since: float | None = None) -> dict[str, Any]:
        """Get token/cost usage aggregated by workspace/tenant/principal."""
        return self._loop.call(self._client.usage_workspaces(since=since))

    def export_usage(self, *, fmt: str = "ndjson", since: float | None = None) -> Any:
        """Export usage billing events in CSV or NDJSON format."""
        return self._loop.call(self._client.export_usage(fmt=fmt, since=since))

    def create_webhook(
        self,
        url: str,
        *,
        event_types: list[str] | tuple[str, ...] | None = None,
        events: list[str] | tuple[str, ...] = ("*",),
        workspace_id: str = "default",
        secret: str | None = None,
    ) -> dict[str, Any]:
        """Register an outbound signed webhook subscription."""
        return self._loop.call(
            self._client.create_webhook(
                url,
                event_types=event_types,
                events=events,
                workspace_id=workspace_id,
                secret=secret,
            )
        )

    def list_webhooks(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List registered outbound webhook subscriptions."""
        return self._loop.call(self._client.list_webhooks(workspace_id=workspace_id))

    def delete_webhook(self, webhook_id: str) -> dict[str, Any]:
        """Delete an outbound webhook subscription by ID."""
        return self._loop.call(self._client.delete_webhook(webhook_id))

    def list_webhook_dlq(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List dead-lettered webhook deliveries."""
        return self._loop.call(self._client.list_webhook_dlq(limit=limit))

    def replay_webhook_dlq(self, delivery_id: str) -> dict[str, Any]:
        """Replay a dead-lettered webhook delivery."""
        return self._loop.call(self._client.replay_webhook_dlq(delivery_id))

    def create_trigger(
        self,
        name: str,
        *,
        workflow_name: str = "",
        source: str = "generic",
        event_type: str = "*",
        workspace_id: str = "default",
        filter_expr: dict[str, Any] | None = None,
        secret: str | None = None,
    ) -> dict[str, Any]:
        """Register an inbound signed webhook trigger."""
        return self._loop.call(
            self._client.create_trigger(
                name,
                workflow_name=workflow_name,
                source=source,
                event_type=event_type,
                workspace_id=workspace_id,
                filter_expr=filter_expr,
                secret=secret,
            )
        )

    def delete_trigger(self, trigger_id: str) -> dict[str, Any]:
        """Delete an inbound trigger rule by ID."""
        return self._loop.call(self._client.delete_trigger(trigger_id))

    def reload_config(self) -> dict[str, Any]:
        """Reload configuration and hot-updated limits on the server."""
        return self._loop.call(self._client.reload_config())

    def diff_eval_runs(self, baseline_id: str, candidate_id: str) -> dict[str, Any]:
        """Compare two evaluation run reports and return regressions/improvements."""
        return self._loop.call(self._client.diff_eval_runs(baseline_id, candidate_id))

    def run_eval_matrix(
        self,
        suite_id: str,
        variants: list[dict[str, Any]],
        *,
        version: int | None = None,
    ) -> dict[str, Any]:
        """Benchmark multiple counterfactual variants against an evaluation suite."""
        return self._loop.call(
            self._client.run_eval_matrix(suite_id, variants, version=version)
        )

    def fork_execution_live(
        self,
        execution_id: str,
        *,
        fork_at_step: int = 0,
        override_model: str | None = None,
        override_prompt: str | None = None,
        override_tool_results: dict[str, Any] | None = None,
        override_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fork an execution at a checkpoint/step and run live counterfactual replay."""
        return self._loop.call(
            self._client.fork_execution_live(
                execution_id,
                fork_at_step=fork_at_step,
                override_model=override_model,
                override_prompt=override_prompt,
                override_tool_results=override_tool_results,
                override_params=override_params,
            )
        )

    def resize_process_pty(self, process_id: str, rows: int, cols: int) -> dict[str, Any]:
        """Resize a running managed process PTY."""
        return self._loop.call(self._client.resize_process_pty(process_id, rows, cols))

    def purge_workspace(
        self,
        workspace_id: str,
        *,
        delete_sessions: bool = True,
        anonymize_audit: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Purge or pseudonymize workspace tenant data."""
        return self._loop.call(
            self._client.purge_workspace(
                workspace_id,
                delete_sessions=delete_sessions,
                anonymize_audit=anonymize_audit,
                dry_run=dry_run,
            )
        )

    def usage_cache_health(
        self,
        *,
        since: float | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch prompt prefix-cache efficiency and break causes."""
        return self._loop.call(
            self._client.usage_cache_health(since=since, workspace_id=workspace_id)
        )

    def usage_invoices(
        self,
        *,
        workspace_id: str | None = None,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Fetch workspace itemized usage invoice reconciliation."""
        return self._loop.call(
            self._client.usage_invoices(
                workspace_id=workspace_id,
                period_start=period_start,
                period_end=period_end,
            )
        )

    def reconcile_usage_invoice(
        self,
        workspace_id: str,
        *,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Reconcile itemized billing invoice for ``workspace_id``."""
        return self._loop.call(
            self._client.reconcile_usage_invoice(
                workspace_id,
                period_start=period_start,
                period_end=period_end,
            )
        )

    def list_orgs(self) -> list[dict[str, Any]]:
        """List organizations visible to the authenticated actor."""
        return self._loop.call(self._client.list_orgs())

    def create_org(
        self,
        org_id: str,
        name: str,
        *,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create an organization."""
        return self._loop.call(self._client.create_org(org_id, name, policy=policy))

    def list_workspaces(self, org_id: str) -> list[dict[str, Any]]:
        """List workspaces inside ``org_id``."""
        return self._loop.call(self._client.list_workspaces(org_id))

    def create_workspace(
        self,
        org_id: str,
        workspace_id: str,
        name: str,
        *,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a workspace inside an organization."""
        return self._loop.call(
            self._client.create_workspace(org_id, workspace_id, name, policy=policy)
        )

    def list_secrets(self, *, scope_type: str = "workspace", scope_id: str = "default") -> list[dict[str, Any]]:
        """List encrypted runtime secret metadata (never values)."""
        return self._loop.call(self._client.list_secrets(scope_type=scope_type, scope_id=scope_id))

    def set_secret(
        self,
        name: str,
        value: str,
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
    ) -> dict[str, Any]:
        """Store or rotate an encrypted runtime secret in the vault."""
        return self._loop.call(
            self._client.set_secret(name, value, scope_type=scope_type, scope_id=scope_id)
        )

    def delete_secret(self, name: str, *, scope_type: str = "workspace", scope_id: str = "default") -> dict[str, Any]:
        """Delete a runtime secret by name and scope."""
        return self._loop.call(
            self._client.delete_secret(name, scope_type=scope_type, scope_id=scope_id)
        )

    def list_pending_approvals(self, *, session_id: str | None = None, execution_id: str | None = None) -> list[dict[str, Any]]:
        """List open approval waits and escalation state."""
        return self._loop.call(
            self._client.list_pending_approvals(session_id=session_id, execution_id=execution_id)
        )

    def decide_approval(self, wait_id: str, *, decision: str, scope: str = "once", reason: str = "") -> dict[str, Any]:
        """Approve or deny a pending durable wait."""
        return self._loop.call(
            self._client.decide_approval(wait_id, decision=decision, scope=scope, reason=reason)
        )

    def issue_approval_tokens(self, wait_id: str, *, scope: str = "once", ttl_seconds: float = 600.0) -> dict[str, Any]:
        """Issue single-use signed HMAC callback URLs for an approval wait."""
        return self._loop.call(
            self._client.issue_approval_tokens(wait_id, scope=scope, ttl_seconds=ttl_seconds)
        )

    def query_traces(
        self,
        *,
        workspace_id: str | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Query persisted trace analytics records and latency/cost summary."""
        return self._loop.call(
            self._client.query_traces(
                workspace_id=workspace_id,
                model=model,
                prompt_version=prompt_version,
                status=status,
                limit=limit,
            )
        )

    def get_trace(self, trace_id: str) -> dict[str, Any]:
        """Fetch one trace record with its tool spans."""
        return self._loop.call(self._client.get_trace(trace_id))

    def list_prompts(self, *, name: str | None = None, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List registered versioned prompts."""
        return self._loop.call(self._client.list_prompts(name=name, workspace_id=workspace_id))

    def register_prompt(
        self,
        name: str,
        version: str,
        template: str,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Register a versioned prompt template for A/B trace attribution."""
        return self._loop.call(
            self._client.register_prompt(name, version, template, workspace_id=workspace_id)
        )

    def compare_prompts(
        self,
        baseline: str,
        candidate: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Compare trace latency, cost, TTFT, cache hit rate, and eval scores for two prompt versions."""
        return self._loop.call(
            self._client.compare_prompts(baseline, candidate, workspace_id=workspace_id)
        )

    def model_router_health(self) -> list[dict[str, Any]]:
        """Return live EWMA model router latency/error/cooldown stats."""
        return self._loop.call(self._client.model_router_health())

    def compliance_evidence(self, *, framework: str = "all", workspace_id: str | None = None) -> dict[str, Any]:
        """Build a signed SOC2/ISO27001 compliance evidence bundle."""
        return self._loop.call(
            self._client.compliance_evidence(framework=framework, workspace_id=workspace_id)
        )

    def verify_compliance_evidence(self, bundle: dict[str, Any]) -> dict[str, Any]:
        """Verify cryptographic SHA-256 and HMAC signature of a compliance evidence bundle."""
        return self._loop.call(self._client.verify_compliance_evidence(bundle))

    def list_retention_locks(self) -> list[dict[str, Any]]:
        """List workspace WORM audit retention locks and legal holds."""
        return self._loop.call(self._client.list_retention_locks())

    def set_retention_lock(
        self,
        workspace_id: str,
        *,
        retain_until: float,
        legal_hold: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """Configure or extend a WORM audit retention lock on a workspace."""
        return self._loop.call(
            self._client.set_retention_lock(
                workspace_id,
                retain_until=retain_until,
                legal_hold=legal_hold,
                reason=reason,
            )
        )

    def event_catalog(self) -> dict[str, Any]:
        """Fetch canonical webhook/SSE JSON Schema event catalog."""
        return self._loop.call(self._client.event_catalog())

    def create_response(
        self,
        model: str,
        input_value: Any,
        *,
        instructions: str | None = None,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Call OpenAI Responses-compatible ``POST /v1/responses``."""
        return self._loop.call(
            self._client.create_response(
                model,
                input_value,
                instructions=instructions,
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
            )
        )

    def create_anthropic_message(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Call Anthropic Messages-compatible ``POST /v1/messages``."""
        return self._loop.call(
            self._client.create_anthropic_message(
                model,
                messages,
                system=system,
                conversation_id=conversation_id,
            )
        )

    def create_swarm(
        self,
        tasks: list[dict[str, Any]],
        *,
        project_id: str = "default",
        session_id: str | None = None,
        max_concurrency: int = 4,
        total_budget_usd: float | None = None,
        auto_merge: bool = False,
        source_repo: str | None = None,
        base_ref: str = "HEAD",
        integration_branch: str | None = None,
    ) -> dict[str, Any]:
        """Create and enqueue a distributed multi-agent DAG swarm."""
        return self._loop.call(
            self._client.create_swarm(
                tasks,
                project_id=project_id,
                session_id=session_id,
                max_concurrency=max_concurrency,
                total_budget_usd=total_budget_usd,
                auto_merge=auto_merge,
                source_repo=source_repo,
                base_ref=base_ref,
                integration_branch=integration_branch,
            )
        )

    def list_swarms(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List distributed swarm runs visible to the caller."""
        return self._loop.call(self._client.list_swarms(workspace_id=workspace_id))

    def get_swarm(self, swarm_id: str) -> dict[str, Any]:
        """Fetch one distributed swarm run by ID."""
        return self._loop.call(self._client.get_swarm(swarm_id))

    def cancel_swarm(self, swarm_id: str) -> dict[str, Any]:
        """Cancel a queued or running distributed swarm."""
        return self._loop.call(self._client.cancel_swarm(swarm_id))

    def list_workers(self) -> dict[str, Any]:
        """List registered backend workers and cluster queue summary."""
        return self._loop.call(self._client.list_workers())

    def drain_worker(self, worker_id: str) -> dict[str, Any]:
        """Mark a backend worker node as draining."""
        return self._loop.call(self._client.drain_worker(worker_id))

    # -- Wave 13 enterprise APIs --

    def upload_file(
        self,
        filename: str,
        *,
        content: str | bytes | None = None,
        content_base64: str | None = None,
        purpose: str = "user_data",
        mime_type: str | None = None,
    ) -> dict[str, Any]:
        """Upload a tenant-scoped file via ``POST /v1/files``."""
        return self._loop.call(
            self._client.upload_file(
                filename,
                content=content,
                content_base64=content_base64,
                purpose=purpose,
                mime_type=mime_type,
            )
        )

    def list_files(
        self,
        *,
        purpose: str | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> dict[str, Any]:
        """List uploaded files via ``GET /v1/files``."""
        return self._loop.call(self._client.list_files(purpose=purpose, limit=limit, after=after))

    def get_file(self, file_id: str) -> dict[str, Any]:
        """Retrieve file metadata via ``GET /v1/files/{file_id}``."""
        return self._loop.call(self._client.get_file(file_id))

    def get_file_content(self, file_id: str) -> Any:
        """Download file content via ``GET /v1/files/{file_id}/content``."""
        return self._loop.call(self._client.get_file_content(file_id))

    def delete_file(self, file_id: str) -> dict[str, Any]:
        """Delete a file via ``DELETE /v1/files/{file_id}``."""
        return self._loop.call(self._client.delete_file(file_id))

    def create_batch(
        self,
        input_file_id: str,
        endpoint: str,
        *,
        completion_window: str = "24h",
        metadata: dict[str, Any] | None = None,
        execute_immediately: bool = True,
    ) -> dict[str, Any]:
        """Create and optionally execute a batch job via ``POST /v1/batches``."""
        return self._loop.call(
            self._client.create_batch(
                input_file_id,
                endpoint,
                completion_window=completion_window,
                metadata=metadata,
                execute_immediately=execute_immediately,
            )
        )

    def list_batches(self, *, limit: int = 20, after: str | None = None) -> dict[str, Any]:
        """List batch jobs via ``GET /v1/batches``."""
        return self._loop.call(self._client.list_batches(limit=limit, after=after))

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        """Retrieve a batch job via ``GET /v1/batches/{batch_id}``."""
        return self._loop.call(self._client.get_batch(batch_id))

    def cancel_batch(self, batch_id: str) -> dict[str, Any]:
        """Cancel a batch job via ``POST /v1/batches/{batch_id}/cancel``."""
        return self._loop.call(self._client.cancel_batch(batch_id))

    def create_sandbox(
        self,
        *,
        driver: str = "local_cow",
        workspace_id: str | None = None,
        image: str | None = None,
        memory_mb: int = 512,
        cpus: float = 1.0,
        network_enabled: bool = True,
        allowed_domains: dict[str, str] | list[str] | None = None,
        allowed_ports: list[int] | None = None,
        ttl_s: float = 3600.0,
        metadata: dict[str, Any] | None = None,
        driver_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a managed sandbox via ``POST /api/sandboxes``."""
        return self._loop.call(
            self._client.create_sandbox(
                driver=driver,
                workspace_id=workspace_id,
                image=image,
                memory_mb=memory_mb,
                cpus=cpus,
                network_enabled=network_enabled,
                allowed_domains=allowed_domains,
                allowed_ports=allowed_ports,
                ttl_s=ttl_s,
                metadata=metadata,
                driver_options=driver_options,
            )
        )

    def list_sandboxes(self, *, status: str | None = None, limit: int = 100) -> dict[str, Any]:
        """List managed sandboxes via ``GET /api/sandboxes``."""
        return self._loop.call(self._client.list_sandboxes(status=status, limit=limit))

    def get_sandbox(self, sandbox_id: str) -> dict[str, Any]:
        """Retrieve sandbox metadata via ``GET /api/sandboxes/{sandbox_id}``."""
        return self._loop.call(self._client.get_sandbox(sandbox_id))

    def exec_sandbox(
        self,
        sandbox_id: str,
        command: str,
        *,
        timeout_s: float = 30.0,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Execute a command inside a sandbox via ``POST /api/sandboxes/{sandbox_id}/exec``."""
        return self._loop.call(self._client.exec_sandbox(sandbox_id, command, timeout_s=timeout_s, cwd=cwd))

    def snapshot_sandbox(self, sandbox_id: str, *, label: str | None = None) -> dict[str, Any]:
        """Create a CoW snapshot of a sandbox via ``POST /api/sandboxes/{sandbox_id}/snapshot``."""
        return self._loop.call(self._client.snapshot_sandbox(sandbox_id, label=label))

    def fork_sandbox(self, sandbox_id: str, *, snapshot_id: str | None = None) -> dict[str, Any]:
        """Fork a sandbox from current state or snapshot via ``POST /api/sandboxes/{sandbox_id}/fork``."""
        return self._loop.call(self._client.fork_sandbox(sandbox_id, snapshot_id=snapshot_id))

    def list_sandbox_snapshots(self, sandbox_id: str) -> dict[str, Any]:
        """List CoW snapshots for a sandbox via ``GET /api/sandboxes/{sandbox_id}/snapshots``."""
        return self._loop.call(self._client.list_sandbox_snapshots(sandbox_id))

    def check_sandbox_egress(
        self,
        sandbox_id: str,
        host: str,
        *,
        port: int = 443,
        resolved_ips: list[str] | None = None,
    ) -> dict[str, Any]:
        """Evaluate outbound egress policy for a sandbox."""
        return self._loop.call(
            self._client.check_sandbox_egress(sandbox_id, host, port=port, resolved_ips=resolved_ips)
        )

    def delete_sandbox(self, sandbox_id: str) -> dict[str, Any]:
        """Delete a sandbox via ``DELETE /api/sandboxes/{sandbox_id}``."""
        return self._loop.call(self._client.delete_sandbox(sandbox_id))

    def create_pr_watchdog_run(
        self,
        repo_path: str,
        branch: str,
        *,
        base_branch: str = "main",
        pr_number: int | None = None,
        workspace_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
    ) -> dict[str, Any]:
        """Create an autonomous PR watchdog run."""
        return self._loop.call(
            self._client.create_pr_watchdog_run(
                repo_path,
                branch,
                base_branch=base_branch,
                pr_number=pr_number,
                workspace_id=workspace_id,
                max_repair_attempts=max_repair_attempts,
                max_cost_usd=max_cost_usd,
            )
        )

    def list_pr_watchdog_runs(self, *, limit: int = 50) -> dict[str, Any]:
        """List PR watchdog runs."""
        return self._loop.call(self._client.list_pr_watchdog_runs(limit=limit))

    def get_pr_watchdog_run(self, run_id: str) -> dict[str, Any]:
        """Retrieve one PR watchdog run."""
        return self._loop.call(self._client.get_pr_watchdog_run(run_id))

    def evaluate_pr_watchdog_run(self, run_id: str) -> dict[str, Any]:
        """Evaluate and optionally trigger self-repair for a PR watchdog run."""
        return self._loop.call(self._client.evaluate_pr_watchdog_run(run_id))

    def routing_health(self) -> dict[str, Any]:
        """Return cross-worker adaptive model router SLA health."""
        return self._loop.call(self._client.routing_health())

    def set_prompt_rollout(
        self,
        prompt_name: str,
        *,
        baseline_version: int = 1,
        canary_version: int | None = None,
        canary_percent: int = 0,
        min_samples: int = 20,
        max_error_rate: float = 0.05,
        max_p95_latency_ms: float = 5000.0,
        auto_rollback: bool = True,
        workspace_id: str | None = None,
        clear_outcomes: bool = True,
    ) -> dict[str, Any]:
        """Configure prompt canary traffic splitting and SLA rollback rules."""
        return self._loop.call(
            self._client.set_prompt_rollout(
                prompt_name,
                baseline_version=baseline_version,
                canary_version=canary_version,
                canary_percent=canary_percent,
                min_samples=min_samples,
                max_error_rate=max_error_rate,
                max_p95_latency_ms=max_p95_latency_ms,
                auto_rollback=auto_rollback,
                workspace_id=workspace_id,
                clear_outcomes=clear_outcomes,
            )
        )

    def get_prompt_rollout(self, prompt_name: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Retrieve prompt canary rollout configuration and live stats."""
        return self._loop.call(self._client.get_prompt_rollout(prompt_name, workspace_id=workspace_id))

    def resolve_prompt(
        self,
        prompt_name: str,
        *,
        sticky_key: str | None = None,
        default_version: int = 1,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve baseline vs. canary version for a prompt deterministically."""
        return self._loop.call(
            self._client.resolve_prompt(
                prompt_name,
                sticky_key=sticky_key,
                default_version=default_version,
                workspace_id=workspace_id,
            )
        )

    def evaluate_prompt_rollout(
        self,
        prompt_name: str,
        *,
        version: int | None = None,
        ok: bool | None = None,
        latency_ms: float | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Record an optional prompt outcome and evaluate canary SLA thresholds."""
        return self._loop.call(
            self._client.evaluate_prompt_rollout(
                prompt_name,
                version=version,
                ok=ok,
                latency_ms=latency_ms,
                workspace_id=workspace_id,
            )
        )

    def evaluate_guardrails(
        self,
        text: str,
        *,
        mode: str = "enforce",
        rules: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        trace_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate text against the online guardrail & rubric judge pipeline."""
        return self._loop.call(
            self._client.evaluate_guardrails(
                text,
                mode=mode,
                rules=rules,
                context=context,
                trace_id=trace_id,
                workspace_id=workspace_id,
            )
        )

    def guardrails_summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Return rolling online guardrail evaluation summary metrics."""
        return self._loop.call(self._client.guardrails_summary(workspace_id=workspace_id))

    def configure_saml(self, org_id: str, config: dict[str, Any]) -> dict[str, Any]:
        """Create or update SAML 2.0 Service Provider configuration for ``org_id``."""
        return self._loop.call(self._client.configure_saml(org_id, config))

    def get_saml_config(self, org_id: str) -> dict[str, Any]:
        """Retrieve SAML 2.0 SP configuration for ``org_id``."""
        return self._loop.call(self._client.get_saml_config(org_id))

    # ---- Wave 14-17B Sync Parity Methods ----

    def get_routing_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.get_routing_policy(workspace_id=workspace_id))

    def set_routing_policy(
        self,
        *,
        workspace_id: str = "default",
        fallback_chains: dict[str, list[str]] | None = None,
        hedged_models: dict[str, dict[str, Any]] | None = None,
        shadow_mirrors: dict[str, dict[str, Any]] | None = None,
        soft_budget_ratio: float = 0.80,
        downgrade_model_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.set_routing_policy(
                workspace_id=workspace_id,
                fallback_chains=fallback_chains,
                hedged_models=hedged_models,
                shadow_mirrors=shadow_mirrors,
                soft_budget_ratio=soft_budget_ratio,
                downgrade_model_map=downgrade_model_map,
            )
        )

    def delete_routing_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.delete_routing_policy(workspace_id=workspace_id))

    def routing_shadow_summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.routing_shadow_summary(workspace_id=workspace_id))

    def routing_cache_stats(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.routing_cache_stats(workspace_id=workspace_id))

    def invalidate_routing_cache(self, *, workspace_id: str = "default") -> dict[str, Any]:
        return self._loop.call(self._client.invalidate_routing_cache(workspace_id=workspace_id))

    def get_cascade_routing_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.get_cascade_routing_policy(workspace_id=workspace_id))

    def set_cascade_routing_policy(
        self,
        *,
        workspace_id: str = "default",
        enabled: bool = True,
        algorithm: str = "linucb",
        alpha: float = 1.0,
        cost_weight: float = 0.35,
        latency_weight: float = 0.15,
        escalation_confidence_threshold: float = 0.65,
        max_cascades: int = 2,
        prefer_mesh_gpu: bool = True,
        tiers: list[dict[str, Any]] | None = None,
        frontier_baseline_model: str = "",
        frontier_baseline_cost_per_1k: float = 0.015,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.set_cascade_routing_policy(
                workspace_id=workspace_id,
                enabled=enabled,
                algorithm=algorithm,
                alpha=alpha,
                cost_weight=cost_weight,
                latency_weight=latency_weight,
                escalation_confidence_threshold=escalation_confidence_threshold,
                max_cascades=max_cascades,
                prefer_mesh_gpu=prefer_mesh_gpu,
                tiers=tiers,
                frontier_baseline_model=frontier_baseline_model,
                frontier_baseline_cost_per_1k=frontier_baseline_cost_per_1k,
            )
        )

    def delete_cascade_routing_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.delete_cascade_routing_policy(workspace_id=workspace_id))

    def routing_cascade_savings(
        self,
        *,
        workspace_id: str | None = None,
        window_hours: float | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.routing_cascade_savings(workspace_id=workspace_id, window_hours=window_hours)
        )

    def submit_routing_cascade_feedback(
        self,
        decision_id: str,
        *,
        quality_score: float = 1.0,
        accepted: bool | None = None,
        feedback_note: str | None = None,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.submit_routing_cascade_feedback(
                decision_id,
                quality_score=quality_score,
                accepted=accepted,
                feedback_note=feedback_note,
                workspace_id=workspace_id,
            )
        )

    def simulate_routing_cascade(
        self,
        prompts: list[Any],
        *,
        workspace_id: str = "default",
        policy: dict[str, Any] | None = None,
        available_models: list[str] | None = None,
        seed: int = 42,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.simulate_routing_cascade(
                prompts,
                workspace_id=workspace_id,
                policy=policy,
                available_models=available_models,
                seed=seed,
            )
        )

    def replay_trace(
        self,
        trace_id: str,
        *,
        model: str | None = None,
        prompt_name: str | None = None,
        prompt_version: int | None = None,
        dry_run: bool = True,
        override_prompt: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.replay_trace(
                trace_id,
                model=model,
                prompt_name=prompt_name,
                prompt_version=prompt_version,
                dry_run=dry_run,
                override_prompt=override_prompt,
            )
        )

    def trace_tree(self, trace_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.trace_tree(trace_id))

    def add_trace_feedback(
        self,
        trace_id: str,
        *,
        rating: str,
        score: float | None = None,
        comment: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.add_trace_feedback(
                trace_id,
                rating=rating,
                score=score,
                comment=comment,
                tags=tags,
            )
        )

    def trace_failure_clusters(self, *, workspace_id: str | None = None, limit: int = 200) -> dict[str, Any]:
        return self._loop.call(self._client.trace_failure_clusters(workspace_id=workspace_id, limit=limit))

    def put_prompt_template(
        self,
        prompt_name: str,
        version: int,
        template_body: str,
        *,
        workspace_id: str = "default",
        mode: str = "append",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.put_prompt_template(
                prompt_name,
                version,
                template_body,
                workspace_id=workspace_id,
                mode=mode,
            )
        )

    def get_prompt_template(self, prompt_name: str, version: int, *, workspace_id: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.get_prompt_template(prompt_name, version, workspace_id=workspace_id))

    def list_quotas(self, *, workspace_id: str | None = None, org_id: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.list_quotas(workspace_id=workspace_id, org_id=org_id))

    def get_quota(self, tenant_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.get_quota(tenant_id))

    def set_quota(
        self,
        tenant_id: str,
        *,
        rpm: int = 120,
        burst: int = 30,
        max_concurrent: int = 16,
        tpm: int = 0,
        spend_cap_usd: float | None = None,
        soft_budget_ratio: float = 0.80,
        window_seconds: float | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.set_quota(
                tenant_id,
                rpm=rpm,
                burst=burst,
                max_concurrent=max_concurrent,
                tpm=tpm,
                spend_cap_usd=spend_cap_usd,
                soft_budget_ratio=soft_budget_ratio,
                window_seconds=window_seconds,
                org_id=org_id,
            )
        )

    def delete_quota(self, tenant_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.delete_quota(tenant_id))

    def rotate_api_key(
        self,
        key_id: str,
        *,
        grace_seconds: float = 3600.0,
        ttl_seconds: float | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.rotate_api_key(
                key_id,
                grace_seconds=grace_seconds,
                ttl_seconds=ttl_seconds,
                name=name,
            )
        )

    def list_policies(self, *, workspace_id: str | None = None, include_global: bool = True) -> dict[str, Any]:
        return self._loop.call(self._client.list_policies(workspace_id=workspace_id, include_global=include_global))

    def upsert_policy(
        self,
        *,
        name: str,
        effect: str,
        conditions: dict[str, Any],
        workspace_id: str = "default",
        org_id: str | None = None,
        priority: int = 100,
        reason: str | None = None,
        policy_id: str | None = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.upsert_policy(
                name=name,
                effect=effect,
                conditions=conditions,
                workspace_id=workspace_id,
                org_id=org_id,
                priority=priority,
                reason=reason,
                policy_id=policy_id,
                enabled=enabled,
            )
        )

    def evaluate_policy(
        self,
        *,
        action: str,
        actor: dict[str, Any] | None = None,
        resource: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.evaluate_policy(
                action=action,
                actor=actor,
                resource=resource,
                context=context,
                workspace_id=workspace_id,
            )
        )

    def delete_policy(self, policy_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.delete_policy(policy_id))

    def sandbox_write_file(self, sandbox_id: str, path: str, content: str) -> dict[str, Any]:
        return self._loop.call(self._client.sandbox_write_file(sandbox_id, path, content))

    def sandbox_read_file(self, sandbox_id: str, path: str) -> dict[str, Any]:
        return self._loop.call(self._client.sandbox_read_file(sandbox_id, path))

    def sandbox_list_files(self, sandbox_id: str, *, path: str = ".") -> dict[str, Any]:
        return self._loop.call(self._client.sandbox_list_files(sandbox_id, path=path))

    def sandbox_warm_pool_status(self) -> dict[str, Any]:
        return self._loop.call(self._client.sandbox_warm_pool_status())

    def configure_sandbox_warm_pool(self, *, profile: str, **kwargs: Any) -> dict[str, Any]:
        return self._loop.call(self._client.configure_sandbox_warm_pool(profile=profile, **kwargs))

    def fork_workflow_run(
        self,
        execution_id: str,
        *,
        from_step: str,
        override_input: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.fork_workflow_run(
                execution_id,
                from_step=from_step,
                override_input=override_input,
            )
        )

    def workflow_diagram(self, workflow_name: str, *, run_id: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.workflow_diagram(workflow_name, run_id=run_id))

    def list_trigger_dlq(self, *, workspace_id: str | None = None, status: str | None = None) -> dict[str, Any]:
        return self._loop.call(self._client.list_trigger_dlq(workspace_id=workspace_id, status=status))

    def replay_trigger_dlq(self, dlq_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.replay_trigger_dlq(dlq_id))

    def test_impact(
        self,
        changed_files: list[str],
        *,
        repo_root: str | None = None,
        depth: int = 3,
        workspace_id: str | None = None,
        exclude_quarantined: bool = True,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.test_impact(
                changed_files,
                repo_root=repo_root,
                depth=depth,
                workspace_id=workspace_id,
                exclude_quarantined=exclude_quarantined,
            )
        )

    def list_quarantined_tests(self, *, workspace_id: str | None = None, quarantined_only: bool = False) -> dict[str, Any]:
        return self._loop.call(
            self._client.list_quarantined_tests(workspace_id=workspace_id, quarantined_only=quarantined_only)
        )

    def record_test_quarantine(
        self,
        test_id: str,
        *,
        passed: bool | None = None,
        quarantined: bool | None = None,
        reason: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.record_test_quarantine(
                test_id,
                passed=passed,
                quarantined=quarantined,
                reason=reason,
                workspace_id=workspace_id,
            )
        )

    def healthz_live(self) -> dict[str, Any]:
        return self._loop.call(self._client.healthz_live())

    def healthz_ready(self) -> dict[str, Any]:
        return self._loop.call(self._client.healthz_ready())

    def list_provider_pools(
        self,
        *,
        scope_type: str | None = None,
        scope_id: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.list_provider_pools(
                scope_type=scope_type,
                scope_id=scope_id,
                provider=provider,
            )
        )

    def create_provider_pool_deployment(
        self,
        *,
        scope_type: str = "workspace",
        scope_id: str,
        provider: str,
        api_key: str | None = None,
        secret_name: str | None = None,
        deployment_id: str | None = None,
        label: str = "",
        base_url: str = "",
        region: str = "",
        model_alias: str = "",
        headers: dict[str, str] | None = None,
        weight: int = 100,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        billing_mode: str = "byok",
        markup_bps: int = 0,
        priority: int = 100,
        enabled: bool = True,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.create_provider_pool_deployment(
                scope_type=scope_type,
                scope_id=scope_id,
                provider=provider,
                api_key=api_key,
                secret_name=secret_name,
                deployment_id=deployment_id,
                label=label,
                base_url=base_url,
                region=region,
                model_alias=model_alias,
                headers=headers,
                weight=weight,
                rpm_limit=rpm_limit,
                tpm_limit=tpm_limit,
                billing_mode=billing_mode,
                markup_bps=markup_bps,
                priority=priority,
                enabled=enabled,
            )
        )

    def update_provider_pool_deployment(self, deployment_id: str, **fields: Any) -> dict[str, Any]:
        return self._loop.call(self._client.update_provider_pool_deployment(deployment_id, **fields))

    def delete_provider_pool_deployment(
        self,
        deployment_id: str,
        *,
        delete_secret: bool = False,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.delete_provider_pool_deployment(deployment_id, delete_secret=delete_secret)
        )

    def set_provider_pool_policy(
        self,
        scope_type: str,
        scope_id: str,
        provider: str = "*",
        *,
        byok_only: bool = False,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.set_provider_pool_policy(scope_type, scope_id, provider, byok_only=byok_only)
        )

    def test_provider_pool_deployment(self, deployment_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.test_provider_pool_deployment(deployment_id))

    def get_usage_chargeback(
        self,
        *,
        group_by: str = "workspace",
        since: float | None = None,
        until: float | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.get_usage_chargeback(
                group_by=group_by,
                since=since,
                until=until,
                workspace_id=workspace_id,
                org_id=org_id,
            )
        )

    def cancel_workflow_run(
        self,
        execution_id: str,
        *,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(self._client.cancel_workflow_run(execution_id, reason=reason))

    def signal_workflow_run(
        self,
        execution_id: str,
        signal_key: str,
        *,
        payload: Any = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.signal_workflow_run(execution_id, signal_key, payload=payload)
        )

    def query_workflow_run(
        self,
        execution_id: str,
        query_name: str,
        *,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(self._client.query_workflow_run(execution_id, query_name, args=args))

    def invalidate_workflow_cache(
        self,
        workflow_name: str,
        *,
        step_name: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.invalidate_workflow_cache(
                workflow_name,
                step_name=step_name,
                workspace_id=workspace_id,
            )
        )

    def create_sandbox_volume(
        self,
        name: str,
        *,
        region: str | None = None,
        max_size_mb: int = 1024,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.create_sandbox_volume(
                name,
                region=region,
                max_size_mb=max_size_mb,
                metadata=metadata,
            )
        )

    def list_sandbox_volumes(
        self,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._loop.call(
            self._client.list_sandbox_volumes(
                workspace_id=workspace_id,
                org_id=org_id,
            )
        )

    def delete_sandbox_volume(
        self,
        volume_id: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.delete_sandbox_volume(
                volume_id,
                force=force,
            )
        )

    def snapshot_sandbox_volume(
        self,
        volume_id: str,
        *,
        label: str = "",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.snapshot_sandbox_volume(
                volume_id,
                label=label,
            )
        )

    def expose_sandbox_port(
        self,
        sandbox_id: str,
        port: int,
        *,
        ttl_s: float = 3600.0,
        target_host: str = "127.0.0.1",
        target_port: int | None = None,
        label: str = "",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.expose_sandbox_port(
                sandbox_id,
                port,
                ttl_s=ttl_s,
                target_host=target_host,
                target_port=target_port,
                label=label,
            )
        )

    def list_sandbox_ports(self, sandbox_id: str) -> list[dict[str, Any]]:
        return self._loop.call(self._client.list_sandbox_ports(sandbox_id))

    def revoke_sandbox_port(self, sandbox_id: str, port: int) -> dict[str, Any]:
        return self._loop.call(self._client.revoke_sandbox_port(sandbox_id, port))

    def semantic_code_search(
        self,
        query: str,
        *,
        root: str | None = None,
        kind: str | None = None,
        limit: int = 20,
        focus_paths: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.semantic_code_search(
                query,
                root=root,
                kind=kind,
                limit=limit,
                focus_paths=focus_paths,
            )
        )

    def get_execution_envelope(self, execution_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.get_execution_envelope(execution_id))

    def get_a2a_agent_card(self) -> dict[str, Any]:
        return self._loop.call(self._client.get_a2a_agent_card())

    def send_a2a_message(
        self,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.send_a2a_message(
                text,
                context_id=context_id,
                task_id=task_id,
                metadata=metadata,
            )
        )

    def stream_a2a_message(
        self,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Synchronously iterate SSE status/artifact events from A2A ``message/stream``."""
        return _iter_sync_stream(
            self._loop,
            self._client.stream_a2a_message(
                text,
                context_id=context_id,
                task_id=task_id,
                metadata=metadata,
            ),
        )

    def resubscribe_a2a_task(self, task_id: str) -> Iterator[dict[str, Any]]:
        """Synchronously iterate resumed SSE events for an A2A task."""
        return _iter_sync_stream(self._loop, self._client.resubscribe_a2a_task(task_id))

    def set_a2a_push_config(
        self,
        task_id: str,
        push_notification_config: dict[str, Any],
    ) -> dict[str, Any]:
        return self._loop.call(self._client.set_a2a_push_config(task_id, push_notification_config))

    def get_a2a_push_config(
        self,
        task_id: str,
        *,
        config_id: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(self._client.get_a2a_push_config(task_id, config_id=config_id))

    def list_a2a_push_configs(self, task_id: str) -> list[dict[str, Any]]:
        return self._loop.call(self._client.list_a2a_push_configs(task_id))

    def delete_a2a_push_config(self, task_id: str, config_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.delete_a2a_push_config(task_id, config_id))

    def get_a2a_task(self, task_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.get_a2a_task(task_id))

    def list_a2a_tasks(
        self,
        *,
        context_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self._loop.call(
            self._client.list_a2a_tasks(
                context_id=context_id,
                status=status,
                limit=limit,
            )
        )

    def cancel_a2a_task(self, task_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.cancel_a2a_task(task_id))

    def discover_remote_a2a_agent(self, base_url: str) -> dict[str, Any]:
        return self._loop.call(self._client.discover_remote_a2a_agent(base_url))

    def invoke_remote_a2a_agent(
        self,
        agent_url: str,
        text: str,
        *,
        context_id: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.invoke_remote_a2a_agent(
                agent_url,
                text,
                context_id=context_id,
            )
        )

    def list_mcp_elicitations(self) -> list[dict[str, Any]]:
        return self._loop.call(self._client.list_mcp_elicitations())

    def respond_mcp_elicitation(
        self,
        elicitation_id: str,
        action: str,
        *,
        content: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.respond_mcp_elicitation(
                elicitation_id,
                action,
                content=content,
            )
        )

    def get_mesh_status(self) -> dict[str, Any]:
        return self._loop.call(self._client.get_mesh_status())

    def create_mesh_pairing(
        self,
        *,
        label: str | None = None,
        permissions: list[str] | tuple[str, ...] | None = None,
        auto_mesh: bool = True,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.create_mesh_pairing(
                label=label,
                permissions=permissions,
                auto_mesh=auto_mesh,
            )
        )

    def join_mesh(
        self,
        remote_url: str,
        code: str | None = None,
        *,
        local_routes: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.join_mesh(remote_url, code, local_routes=local_routes)
        )

    def list_mesh_peers(self) -> list[dict[str, Any]]:
        return self._loop.call(self._client.list_mesh_peers())

    def revoke_mesh_peer(self, node_id: str, *, reason: str = "") -> dict[str, Any]:
        return self._loop.call(self._client.revoke_mesh_peer(node_id, reason=reason))

    def list_mesh_projects(self, *, include_offline: bool = True) -> list[dict[str, Any]]:
        return self._loop.call(self._client.list_mesh_projects(include_offline=include_offline))

    def list_mesh_sessions(
        self,
        *,
        mesh_project_id: str | None = None,
        include_offline: bool = True,
    ) -> list[dict[str, Any]]:
        return self._loop.call(
            self._client.list_mesh_sessions(
                mesh_project_id=mesh_project_id,
                include_offline=include_offline,
            )
        )

    def send_mesh_message(
        self,
        session_id: str,
        content: str,
        *,
        target_node_id: str | None = None,
        mesh_project_id: str | None = None,
        client_msg_id: str | None = None,
        queue_if_offline: bool = True,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.send_mesh_message(
                session_id,
                content,
                target_node_id=target_node_id,
                mesh_project_id=mesh_project_id,
                client_msg_id=client_msg_id,
                queue_if_offline=queue_if_offline,
            )
        )

    def put_mesh_state(self, namespace: str, key: str, value: Any) -> dict[str, Any]:
        return self._loop.call(self._client.put_mesh_state(namespace, key, value))

    def search_mesh(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        return self._loop.call(self._client.search_mesh(query, limit=limit))

    def mesh_node_file_op(
        self,
        node_id: str,
        action: str,
        *,
        project_id: str,
        path: str = "",
        content: str | None = None,
        pattern: str | None = None,
        max_bytes: int = 262_144,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.mesh_node_file_op(
                node_id,
                action,
                project_id=project_id,
                path=path,
                content=content,
                pattern=pattern,
                max_bytes=max_bytes,
            )
        )

    def mesh_node_exec(
        self,
        node_id: str,
        *,
        project_id: str,
        command: list[str],
        timeout_s: float = 30.0,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.mesh_node_exec(
                node_id,
                project_id=project_id,
                command=command,
                timeout_s=timeout_s,
                session_id=session_id,
            )
        )

    def mesh_get_exec_job(self, node_id: str, job_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.mesh_get_exec_job(node_id, job_id))

    def mesh_handoff_session(
        self,
        session_id: str,
        target_node_id: str,
        *,
        include_git_diff: bool = True,
        apply_patch: bool = False,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.mesh_handoff_session(
                session_id,
                target_node_id,
                include_git_diff=include_git_diff,
                apply_patch=apply_patch,
            )
        )

    def mesh_list_handoffs(self, *, session_id: str | None = None) -> list[dict[str, Any]]:
        return self._loop.call(self._client.mesh_list_handoffs(session_id=session_id))

    # -- Wave 20A: Dataflow-Taint Firewall & MCP Supply-Chain Pinning --------

    def get_session_taint(self, session_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.get_session_taint(session_id))

    def get_taint_policy(
        self,
        *,
        scope_type: str = "workspace",
        scope_id: str = "",
    ) -> dict[str, Any]:
        return self._loop.call(self._client.get_taint_policy(scope_type=scope_type, scope_id=scope_id))

    def set_taint_policy(
        self,
        policy: dict[str, Any],
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.set_taint_policy(policy, scope_type=scope_type, scope_id=scope_id)
        )

    def list_mcp_pins(
        self,
        *,
        server_name: str | None = None,
        status: str | None = None,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._loop.call(
            self._client.list_mcp_pins(server_name=server_name, status=status, workspace_id=workspace_id)
        )

    def list_mcp_pin_drifts(
        self,
        *,
        server_name: str | None = None,
        event_kind: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self._loop.call(
            self._client.list_mcp_pin_drifts(
                server_name=server_name,
                event_kind=event_kind,
                workspace_id=workspace_id,
                limit=limit,
            )
        )

    def set_mcp_pin_policy(
        self,
        *,
        mode: str = "tofu",
        block_poisoned_descriptions: bool = True,
        quarantine_on_drift: bool = True,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.set_mcp_pin_policy(
                mode=mode,
                block_poisoned_descriptions=block_poisoned_descriptions,
                quarantine_on_drift=quarantine_on_drift,
                workspace_id=workspace_id,
            )
        )

    def approve_mcp_pin(
        self,
        server_name: str,
        tool_name: str,
        *,
        expected_sha256: str | None = None,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.approve_mcp_pin(
                server_name,
                tool_name,
                expected_sha256=expected_sha256,
                workspace_id=workspace_id,
            )
        )

    def quarantine_mcp_pin(
        self,
        server_name: str,
        tool_name: str,
        *,
        reason: str = "quarantined via SDK",
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.quarantine_mcp_pin(
                server_name,
                tool_name,
                reason=reason,
                workspace_id=workspace_id,
            )
        )

    # -- Wave 20B: Bi-Temporal Knowledge Graph & Memory-as-a-Service --------

    def add_memory(
        self,
        content: str,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        memory_type: str = "semantic",
        tags: list[str] | tuple[str, ...] = (),
        metadata: dict[str, Any] | None = None,
        valid_at: float | None = None,
        supersedes_memory_id: str | None = None,
        triples: list[Any] | None = None,
        sync_mesh: bool = False,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.add_memory(
                content,
                workspace_id=workspace_id,
                user_id=user_id,
                agent_id=agent_id,
                session_id=session_id,
                project_id=project_id,
                memory_type=memory_type,
                tags=tags,
                metadata=metadata,
                valid_at=valid_at,
                supersedes_memory_id=supersedes_memory_id,
                triples=triples,
                sync_mesh=sync_mesh,
            )
        )

    def list_memories(
        self,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        memory_type: str | None = None,
        include_invalid: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self._loop.call(
            self._client.list_memories(
                workspace_id=workspace_id,
                user_id=user_id,
                memory_type=memory_type,
                include_invalid=include_invalid,
                limit=limit,
            )
        )

    def get_memory(self, memory_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.get_memory(memory_id))

    def update_memory(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        metadata: dict[str, Any] | None = None,
        invalid_at: float | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.update_memory(
                memory_id,
                content=content,
                tags=tags,
                metadata=metadata,
                invalid_at=invalid_at,
            )
        )

    def delete_memory(self, memory_id: str, *, hard: bool = False) -> dict[str, Any]:
        return self._loop.call(self._client.delete_memory(memory_id, hard=hard))

    def search_memories(
        self,
        query: str,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        top_k: int = 10,
        graph_hops: int = 2,
    ) -> list[dict[str, Any]]:
        return self._loop.call(
            self._client.search_memories(
                query,
                workspace_id=workspace_id,
                user_id=user_id,
                valid_at=valid_at,
                as_of_recorded_at=as_of_recorded_at,
                top_k=top_k,
                graph_hops=graph_hops,
            )
        )

    def query_memory_graph(
        self,
        *,
        workspace_id: str = "default",
        entity: str | None = None,
        relation: str | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        hops: int = 2,
        include_invalid: bool = False,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.query_memory_graph(
                workspace_id=workspace_id,
                entity=entity,
                relation=relation,
                valid_at=valid_at,
                as_of_recorded_at=as_of_recorded_at,
                hops=hops,
                include_invalid=include_invalid,
            )
        )

    def consolidate_memories(
        self,
        *,
        workspace_id: str = "default",
        similarity_threshold: float = 0.88,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.consolidate_memories(
                workspace_id=workspace_id,
                similarity_threshold=similarity_threshold,
                dry_run=dry_run,
            )
        )

    # -- Wave 20C: Closed-Loop Evals, Multi-Turn Simulator & Optimizer -------

    def eval_statistical_gate(
        self,
        baseline_passed: list[bool],
        candidate_passed: list[bool],
        *,
        baseline_scores: list[float] | None = None,
        candidate_scores: list[float] | None = None,
        k: int = 3,
        min_pass_rate: float | None = None,
        min_pass_power_k: float | None = None,
        require_improvement: bool = False,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.eval_statistical_gate(
                baseline_passed,
                candidate_passed,
                baseline_scores=baseline_scores,
                candidate_scores=candidate_scores,
                k=k,
                min_pass_rate=min_pass_rate,
                min_pass_power_k=min_pass_power_k,
                require_improvement=require_improvement,
                workspace_id=workspace_id,
            )
        )

    def eval_arena_compare(
        self,
        *,
        prompt: str = "",
        output_a: str = "",
        output_b: str = "",
        candidate_a: str = "A",
        candidate_b: str = "B",
        reference: str = "",
        matches: list[dict[str, Any]] | None = None,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.eval_arena_compare(
                prompt=prompt,
                output_a=output_a,
                output_b=output_b,
                candidate_a=candidate_a,
                candidate_b=candidate_b,
                reference=reference,
                matches=matches,
                workspace_id=workspace_id,
            )
        )

    def run_eval_simulation(
        self,
        scenario: dict[str, Any],
        *,
        agent_replies: list[str] | None = None,
        agent_template: str = "",
        agent_tools: list[str] | None = None,
        n_trials: int = 1,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.run_eval_simulation(
                scenario,
                agent_replies=agent_replies,
                agent_template=agent_template,
                agent_tools=agent_tools,
                n_trials=n_trials,
                workspace_id=workspace_id,
            )
        )

    def list_eval_simulations(
        self,
        *,
        workspace_id: str = "default",
        scenario_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self._loop.call(
            self._client.list_eval_simulations(
                workspace_id=workspace_id,
                scenario_id=scenario_id,
                limit=limit,
            )
        )

    def optimize_prompt_closed_loop(
        self,
        prompt_name: str,
        baseline_template: str,
        scenarios: list[dict[str, Any]],
        *,
        baseline_version: int = 1,
        n_trials: int = 2,
        rounds: int = 2,
        min_improvement: float = 0.05,
        auto_start_canary: bool = True,
        canary_percent: int = 10,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.optimize_prompt_closed_loop(
                prompt_name,
                baseline_template,
                scenarios,
                baseline_version=baseline_version,
                n_trials=n_trials,
                rounds=rounds,
                min_improvement=min_improvement,
                auto_start_canary=auto_start_canary,
                canary_percent=canary_percent,
                workspace_id=workspace_id,
            )
        )

    def list_eval_optimizations(
        self,
        *,
        workspace_id: str = "default",
        prompt_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self._loop.call(
            self._client.list_eval_optimizations(
                workspace_id=workspace_id,
                prompt_name=prompt_name,
                limit=limit,
            )
        )

    # -- Wave 21A: Live Multi-Computer Unified OS Fabric ---------------------

    def mesh_pty_create(
        self,
        node_id: str,
        project_id: str,
        *,
        command: list[str] | tuple[str, ...] | None = None,
        cols: int = 120,
        rows: int = 32,
    ) -> dict[str, Any]:
        return self._loop.call(self._client.mesh_pty_create(node_id, project_id, command=command, cols=cols, rows=rows))

    def mesh_pty_list(self, *, node_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        return self._loop.call(self._client.mesh_pty_list(node_id=node_id, status=status))

    def mesh_pty_close(self, pty_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.mesh_pty_close(pty_id))

    def mesh_sync_pair_create(
        self,
        local_project_id: str,
        peer_node_id: str,
        *,
        repo_fingerprint: str = "",
        mode: str = "bidirectional",
        pair_id: str | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.mesh_sync_pair_create(
                local_project_id,
                peer_node_id,
                repo_fingerprint=repo_fingerprint,
                mode=mode,
                pair_id=pair_id,
            )
        )

    def mesh_sync_pairs(self, *, project_id: str | None = None, peer_node_id: str | None = None) -> list[dict[str, Any]]:
        return self._loop.call(self._client.mesh_sync_pairs(project_id=project_id, peer_node_id=peer_node_id))

    def mesh_sync_reconcile(self, pair_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.mesh_sync_reconcile(pair_id))

    def mesh_tunnel_open(
        self,
        target_port: int,
        *,
        target_node_id: str | None = None,
        ttl_s: float = 3600.0,
        protocol: str = "http",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.mesh_tunnel_open(
                target_port,
                target_node_id=target_node_id,
                ttl_s=ttl_s,
                protocol=protocol,
            )
        )

    def mesh_tunnels(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        return self._loop.call(self._client.mesh_tunnels(active_only=active_only))

    def mesh_tunnel_close(self, tunnel_id: str) -> dict[str, Any]:
        return self._loop.call(self._client.mesh_tunnel_close(tunnel_id))

    def mesh_presence_update(
        self,
        session_id: str,
        *,
        node_id: str | None = None,
        device_name: str = "",
        active_file: str | None = None,
        active_pty_id: str | None = None,
        follow_mode: bool = False,
        cursor_line: int | None = None,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.mesh_presence_update(
                session_id,
                node_id=node_id,
                device_name=device_name,
                active_file=active_file,
                active_pty_id=active_pty_id,
                follow_mode=follow_mode,
                cursor_line=cursor_line,
            )
        )

    def mesh_presence_get(self, session_id: str) -> list[dict[str, Any]]:
        return self._loop.call(self._client.mesh_presence_get(session_id))

    def mesh_steering_lease(
        self,
        session_id: str,
        *,
        action: str = "acquire",
        node_id: str | None = None,
        ttl_s: float = 30.0,
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.mesh_steering_lease(
                session_id,
                action=action,
                node_id=node_id,
                ttl_s=ttl_s,
            )
        )

    def mesh_clipboard_push(
        self,
        text: str,
        *,
        workspace_id: str = "default",
        mime_type: str = "text/plain",
    ) -> dict[str, Any]:
        return self._loop.call(
            self._client.mesh_clipboard_push(
                text,
                workspace_id=workspace_id,
                mime_type=mime_type,
            )
        )

    def mesh_compute_inventory(self, *, include_stale: bool = False) -> list[dict[str, Any]]:
        """List paired compute nodes, hardware telemetry, active leases & effective capacity."""
        return self._loop.call(self._client.mesh_compute_inventory(include_stale=include_stale))

    def mesh_compute_schedule(
        self,
        placement: dict[str, Any],
        *,
        job_id: str | None = None,
        workspace_id: str = "default",
        reserve: bool = True,
    ) -> dict[str, Any]:
        """Evaluate hardware constraints across mesh nodes and optionally reserve a lease."""
        return self._loop.call(
            self._client.mesh_compute_schedule(
                placement,
                job_id=job_id,
                workspace_id=workspace_id,
                reserve=reserve,
            )
        )

    def mesh_compute_lease_heartbeat(self, lease_id: str, *, ttl_s: float = 300.0) -> dict[str, Any]:
        """Extend the TTL of an active mesh compute lease."""
        return self._loop.call(self._client.mesh_compute_lease_heartbeat(lease_id, ttl_s=ttl_s))

    def mesh_compute_lease_release(self, lease_id: str, *, reason: str = "released") -> dict[str, Any]:
        """Release an active mesh compute lease."""
        return self._loop.call(self._client.mesh_compute_lease_release(lease_id, reason=reason))

    def mesh_compute_leases(
        self,
        *,
        node_id: str | None = None,
        status: str | None = "active",
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List mesh compute leases filtered optionally by node, status, or workspace."""
        return self._loop.call(
            self._client.mesh_compute_leases(
                node_id=node_id,
                status=status,
                workspace_id=workspace_id,
            )
        )

    def mesh_compute_telemetry_push(self, telemetry: dict[str, Any]) -> dict[str, Any]:
        """Push hardware/GPU telemetry snapshot or trigger local probe on the daemon."""
        return self._loop.call(self._client.mesh_compute_telemetry_push(telemetry))

    def mesh_relays(self) -> dict[str, Any]:
        """List registered mesh relay servers and connected peer tunnels."""
        return self._loop.call(self._client.mesh_relays())

    def mesh_relay_register(
        self,
        relay_url: str,
        *,
        relay_id: str | None = None,
        pubkey_b64: str = "",
        region: str = "default",
        rtt_ms: float = 0.0,
        active: bool = True,
    ) -> dict[str, Any]:
        """Register or update a mesh relay server endpoint."""
        return self._loop.call(
            self._client.mesh_relay_register(
                relay_url,
                relay_id=relay_id,
                pubkey_b64=pubkey_b64,
                region=region,
                rtt_ms=rtt_ms,
                active=active,
            )
        )

    def mesh_uri_op(
        self,
        uri: str,
        *,
        action: str,
        content: str | None = None,
        pattern: str | None = None,
        command: list[str] | str | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Run a file or exec operation transparently against a ``mesh://<node>/<project>`` URI."""
        return self._loop.call(
            self._client.mesh_uri_op(
                uri,
                action=action,
                content=content,
                pattern=pattern,
                command=command,
                timeout_s=timeout_s,
            )
        )

    def mesh_reconcile_all_sync_pairs(self) -> dict[str, Any]:
        """Reconcile all active workspace sync pairs with online mesh peers."""
        return self._loop.call(self._client.mesh_reconcile_all_sync_pairs())

    def mesh_inference_nodes(self) -> list[dict[str, Any]]:
        """List eligible zero-cost peer GPU local-LLM inference nodes."""
        return self._loop.call(self._client.mesh_inference_nodes())

    def mesh_inference_sync(
        self,
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
        priority: int = 10,
    ) -> dict[str, Any]:
        """Sync healthy mesh GPU local-LLM endpoints into TenantProviderPoolStore."""
        return self._loop.call(
            self._client.mesh_inference_sync(
                scope_type=scope_type,
                scope_id=scope_id,
                priority=priority,
            )
        )

    def hibernate_sandbox(
        self,
        sandbox_id: str,
        *,
        execution_id: str | None = None,
        step_index: int | None = None,
        env_state: dict[str, Any] | None = None,
        process_manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hibernate a running sandbox capturing RAM, env, process & CoW FS checkpoint."""
        return self._loop.call(
            self._client.hibernate_sandbox(
                sandbox_id,
                execution_id=execution_id,
                step_index=step_index,
                env_state=env_state,
                process_manifest=process_manifest,
            )
        )

    def resume_sandbox(
        self,
        sandbox_id: str,
        *,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        """Wake a hibernated sandbox restoring its memory & filesystem checkpoint."""
        return self._loop.call(self._client.resume_sandbox(sandbox_id, checkpoint_id=checkpoint_id))

    def list_sandbox_checkpoints(self, sandbox_id: str) -> list[dict[str, Any]]:
        """List durable memory checkpoints captured for *sandbox_id*."""
        return self._loop.call(self._client.list_sandbox_checkpoints(sandbox_id))

    def fork_live_sandbox(
        self,
        sandbox_id: str,
        *,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        """Fork a sandbox from a live memory+FS checkpoint preserving env & process state."""
        return self._loop.call(self._client.fork_live_sandbox(sandbox_id, checkpoint_id=checkpoint_id))

    def build_sandbox_image(
        self,
        name: str,
        spec: dict[str, Any],
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Build or reuse a content-addressed declarative sandbox environment image."""
        return self._loop.call(self._client.build_sandbox_image(name, spec, workspace_id=workspace_id))

    def list_sandbox_images(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List content-addressed sandbox environment images visible to the caller."""
        return self._loop.call(self._client.list_sandbox_images(limit=limit))

    def get_sandbox_image(self, image_id: str) -> dict[str, Any]:
        """Fetch a content-addressed sandbox environment image by ID."""
        return self._loop.call(self._client.get_sandbox_image(image_id))

    def delete_sandbox_image(self, image_id: str) -> dict[str, Any]:
        """Delete a sandbox environment image by ID."""
        return self._loop.call(self._client.delete_sandbox_image(image_id))

    def run_speculative_search(
        self,
        prompt: str,
        *,
        strategy: str = "best_of_n",
        n_branches: int = 3,
        candidate_models: list[str] | tuple[str, ...] = (),
        max_budget_usd: float | None = None,
        first_verified_wins: bool = False,
        auto_apply_winner: bool = False,
        base_sandbox_id: str | None = None,
        placement: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Run a speculative Best-of-N / early-prune race / beam tree-search rollout."""
        return self._loop.call(
            self._client.run_speculative_search(
                prompt,
                strategy=strategy,
                n_branches=n_branches,
                candidate_models=candidate_models,
                max_budget_usd=max_budget_usd,
                first_verified_wins=first_verified_wins,
                auto_apply_winner=auto_apply_winner,
                base_sandbox_id=base_sandbox_id,
                placement=placement,
                **extra,
            )
        )

    def list_speculative_searches(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List speculative search runs visible to the caller."""
        return self._loop.call(self._client.list_speculative_searches(status=status, limit=limit))

    def get_speculative_search(self, search_id: str) -> dict[str, Any]:
        """Get a speculative search run, its branches & selection report."""
        return self._loop.call(self._client.get_speculative_search(search_id))

    def promote_speculative_branch(self, search_id: str, branch_id: str) -> dict[str, Any]:
        """Promote a clean surviving branch from a speculative search."""
        return self._loop.call(self._client.promote_speculative_branch(search_id, branch_id))

    def cancel_speculative_search(self, search_id: str) -> dict[str, Any]:
        """Cancel an active speculative search run."""
        return self._loop.call(self._client.cancel_speculative_search(search_id))

    def run_speculative_agent_search(
        self,
        prompt: str,
        *,
        strategy: str = "best_of_n",
        n_branches: int = 3,
        candidate_models: list[str] | tuple[str, ...] = (),
        max_budget_usd: float | None = None,
        base_sandbox_id: str | None = None,
        test_command: str | None = None,
        verify_paths: list[str] | tuple[str, ...] = (),
        execution_mode: str = "live",
        auto_apply_winner: bool = False,
        distill_playbook: bool = False,
        placement: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Run a live sandbox/model speculative search rollout with verifier gates & optional playbook distillation."""
        return self._loop.call(
            self._client.run_speculative_agent_search(
                prompt,
                strategy=strategy,
                n_branches=n_branches,
                candidate_models=candidate_models,
                max_budget_usd=max_budget_usd,
                base_sandbox_id=base_sandbox_id,
                test_command=test_command,
                verify_paths=verify_paths,
                execution_mode=execution_mode,
                auto_apply_winner=auto_apply_winner,
                distill_playbook=distill_playbook,
                placement=placement,
                **extra,
            )
        )

    def distill_playbook(
        self,
        *,
        search_id: str | None = None,
        execution_id: str | None = None,
        title: str | None = None,
        prompt: str = "",
        steps: list[dict[str, Any]] | None = None,
        preconditions: list[str] | tuple[str, ...] = (),
        verification_contract: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Distill a reusable playbook from a speculative search, durable trajectory, or explicit steps."""
        return self._loop.call(
            self._client.distill_playbook(
                search_id=search_id,
                execution_id=execution_id,
                title=title,
                prompt=prompt,
                steps=steps,
                preconditions=preconditions,
                verification_contract=verification_contract,
            )
        )

    def list_playbooks(
        self,
        *,
        status: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List or semantically search distilled playbooks."""
        return self._loop.call(self._client.list_playbooks(status=status, query=query, limit=limit))

    def get_playbook(self, playbook_id: str) -> dict[str, Any]:
        """Fetch a single distilled playbook and rendered skill markdown."""
        return self._loop.call(self._client.get_playbook(playbook_id))

    def promote_playbook(
        self,
        playbook_id: str,
        *,
        baseline_passed: list[bool] | tuple[bool, ...] = (),
        candidate_passed: list[bool] | tuple[bool, ...] = (),
        baseline_scores: list[float] | None = None,
        candidate_scores: list[float] | None = None,
        min_pass_rate: float = 0.7,
        require_improvement: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Promote a distilled playbook through statistical evaluation gates."""
        return self._loop.call(
            self._client.promote_playbook(
                playbook_id,
                baseline_passed=baseline_passed,
                candidate_passed=candidate_passed,
                baseline_scores=baseline_scores,
                candidate_scores=candidate_scores,
                min_pass_rate=min_pass_rate,
                require_improvement=require_improvement,
                force=force,
            )
        )

    def record_playbook_execution(
        self,
        playbook_id: str,
        *,
        outcome: str = "success",
        score: float = 1.0,
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
        session_id: str | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        """Record an empirical execution episode for a distilled playbook."""
        return self._loop.call(
            self._client.record_playbook_execution(
                playbook_id,
                outcome=outcome,
                score=score,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                session_id=session_id,
                notes=notes,
            )
        )

    def playbook_telemetry(self, playbook_id: str, *, limit: int = 50) -> dict[str, Any]:
        """Retrieve success rate, cost, latency & recent executions for a playbook."""
        return self._loop.call(self._client.playbook_telemetry(playbook_id, limit=limit))

    def delete_playbook(self, playbook_id: str) -> dict[str, Any]:
        """Delete a distilled playbook and its execution telemetry."""
        return self._loop.call(self._client.delete_playbook(playbook_id))

    def register_forge_installation(
        self,
        provider: str,
        *,
        external_account: str = "",
        api_base_url: str = "",
        secret_ref_id: str = "",
        webhook_secret_ref_id: str = "",
        secret_value: str | None = None,
        webhook_secret: str | None = None,
        repo_allowlist: list[str] | tuple[str, ...] = (),
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register a GitHub App, GitLab, Linear, or Jira forge installation backed by SecretVault."""
        return self._loop.call(
            self._client.register_forge_installation(
                provider,
                external_account=external_account,
                api_base_url=api_base_url,
                secret_ref_id=secret_ref_id,
                webhook_secret_ref_id=webhook_secret_ref_id,
                secret_value=secret_value,
                webhook_secret=webhook_secret,
                repo_allowlist=repo_allowlist,
                policy=policy,
            )
        )

    def list_forge_installations(
        self,
        *,
        provider: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List workspace forge installations."""
        return self._loop.call(self._client.list_forge_installations(provider=provider, limit=limit))

    def delete_forge_installation(self, installation_id: str) -> dict[str, Any]:
        """Delete a forge installation and its PR bindings."""
        return self._loop.call(self._client.delete_forge_installation(installation_id))

    def attach_pr_watchdog(
        self,
        installation_id: str,
        repo_full_name: str,
        pr_number: int,
        branch: str,
        *,
        base_branch: str = "main",
        head_sha: str = "",
        repo_path: str = "",
        sandbox_id: str | None = None,
        session_id: str | None = None,
        preview_url: str = "",
        parent_binding_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
    ) -> dict[str, Any]:
        """Attach a PR/MR on a forge installation to a durable PRWatchdog run."""
        return self._loop.call(
            self._client.attach_pr_watchdog(
                installation_id,
                repo_full_name,
                pr_number,
                branch,
                base_branch=base_branch,
                head_sha=head_sha,
                repo_path=repo_path,
                sandbox_id=sandbox_id,
                session_id=session_id,
                preview_url=preview_url,
                parent_binding_id=parent_binding_id,
                max_repair_attempts=max_repair_attempts,
                max_cost_usd=max_cost_usd,
            )
        )

    def list_forge_pr_bindings(
        self,
        *,
        installation_id: str | None = None,
        status: str | None = None,
        parent_binding_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List attached PR/MR forge bindings."""
        return self._loop.call(
            self._client.list_forge_pr_bindings(
                installation_id=installation_id,
                status=status,
                parent_binding_id=parent_binding_id,
                limit=limit,
            )
        )

    def trigger_pr_heal(
        self,
        binding_id: str,
        *,
        post_comment: bool = True,
        update_check_run: bool = True,
    ) -> dict[str, Any]:
        """Trigger live CI evaluation + repair + Check Run/comment posting on a bound PR."""
        return self._loop.call(
            self._client.trigger_pr_heal(
                binding_id,
                post_comment=post_comment,
                update_check_run=update_check_run,
            )
        )

    def rebase_pr_stack(self, binding_id: str) -> dict[str, Any]:
        """Rebase descendant stacked PR bindings onto updated parent branch commits."""
        return self._loop.call(self._client.rebase_pr_stack(binding_id))

    def sync_linear_issue_run(
        self,
        installation_id: str,
        issue_id: str,
        *,
        prompt: str = "",
        preview_url: str = "",
        update_state_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a bounded solver run for a Linear issue & sync comment/state back."""
        return self._loop.call(
            self._client.sync_linear_issue_run(
                installation_id,
                issue_id,
                prompt=prompt,
                preview_url=preview_url,
                update_state_id=update_state_id,
            )
        )

    # -- Sandbox & Mesh Visual Browser/Desktop & Takeover (Wave 22D) ----------

    def create_visual_session(
        self,
        *,
        host_kind: str = "sandbox",
        sandbox_id: str | None = None,
        node_id: str | None = None,
        mode: str = "cdp_browser",
        profile_volume_id: str | None = None,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str | None = None,
        session_id: str | None = None,
        execution_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a sandbox or mesh-peer visual browser/desktop session."""
        return self._loop.call(
            self._client.create_visual_session(
                host_kind=host_kind,
                sandbox_id=sandbox_id,
                node_id=node_id,
                mode=mode,
                profile_volume_id=profile_volume_id,
                viewport_width=viewport_width,
                viewport_height=viewport_height,
                initial_url=initial_url,
                session_id=session_id,
                execution_id=execution_id,
                workspace_id=workspace_id,
            )
        )

    def list_visual_sessions(
        self,
        *,
        status: str | None = None,
        host_kind: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List workspace visual browser/desktop sessions."""
        return self._loop.call(
            self._client.list_visual_sessions(
                status=status,
                host_kind=host_kind,
                limit=limit,
            )
        )

    def get_visual_session(self, visual_id: str) -> dict[str, Any]:
        """Fetch metadata and status for a visual session."""
        return self._loop.call(self._client.get_visual_session(visual_id))

    def close_visual_session(self, visual_id: str) -> dict[str, Any]:
        """Close a visual session and flush any attached encrypted profile volume."""
        return self._loop.call(self._client.close_visual_session(visual_id))

    def visual_session_action(
        self,
        visual_id: str,
        action: str,
        *,
        args: dict[str, Any] | None = None,
        actor: str = "agent",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a DOM-ref or coordinate action in a visual session."""
        return self._loop.call(
            self._client.visual_session_action(
                visual_id,
                action,
                args=args,
                actor=actor,
                session_id=session_id,
            )
        )

    def visual_session_snapshot(
        self,
        visual_id: str,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Capture a taint-classified DOM/a11y snapshot and frame."""
        return self._loop.call(self._client.visual_session_snapshot(visual_id, session_id=session_id))

    def visual_session_takeover(
        self,
        visual_id: str,
        *,
        action: str = "request",
        reason: str = "Human verification required",
        ttl_s: float = 900.0,
        note: str = "",
        save_profile: bool = True,
        base_url: str = "",
    ) -> dict[str, Any]:
        """Request, claim, complete/handback, or cancel a visual human takeover."""
        return self._loop.call(
            self._client.visual_session_takeover(
                visual_id,
                action=action,
                reason=reason,
                ttl_s=ttl_s,
                note=note,
                save_profile=save_profile,
                base_url=base_url,
            )
        )

    def list_visual_session_audit(
        self,
        visual_id: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List DLP-scrubbed action & taint audit records for a visual session."""
        return self._loop.call(self._client.list_visual_session_audit(visual_id, limit=limit))

    # -- Collaborative Workspaces, Steering Leases & Quorums (Wave 22E) -------

    def add_session_collaborator(
        self,
        session_id: str,
        *,
        principal_id: str = "",
        role: str = "viewer",
        workspace_id: str | None = None,
        create_invite: bool = False,
        max_uses: int = 1,
        ttl_s: float = 3600.0,
    ) -> dict[str, Any]:
        """Add a session collaborator or mint a share invite."""
        return self._loop.call(
            self._client.add_session_collaborator(
                session_id,
                principal_id=principal_id,
                role=role,
                workspace_id=workspace_id,
                create_invite=create_invite,
                max_uses=max_uses,
                ttl_s=ttl_s,
            )
        )

    def list_session_collaborators(self, session_id: str) -> list[dict[str, Any]]:
        """List active collaborators on a session."""
        return self._loop.call(self._client.list_session_collaborators(session_id))

    def remove_session_collaborator(self, session_id: str, principal_id: str) -> dict[str, Any]:
        """Revoke collaborator access and clear any held steering lease."""
        return self._loop.call(self._client.remove_session_collaborator(session_id, principal_id))

    def acquire_steering_lease(
        self,
        session_id: str,
        *,
        node_id: str = "local",
        ttl_s: float = 60.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Acquire or renew the session turn-steering fencing lease."""
        return self._loop.call(
            self._client.acquire_steering_lease(session_id, node_id=node_id, ttl_s=ttl_s, force=force)
        )

    def release_steering_lease(
        self,
        session_id: str,
        *,
        fencing_token: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Release the session turn-steering lease."""
        return self._loop.call(
            self._client.release_steering_lease(session_id, fencing_token=fencing_token, force=force)
        )

    def handoff_steering_lease(
        self,
        session_id: str,
        to_principal_id: str,
        *,
        to_node_id: str = "local",
        ttl_s: float = 60.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Atomically transfer turn-steering lease to another collaborator/device."""
        return self._loop.call(
            self._client.handoff_steering_lease(
                session_id,
                to_principal_id,
                to_node_id=to_node_id,
                ttl_s=ttl_s,
                force=force,
            )
        )

    def open_approval_quorum(
        self,
        approval_id: str,
        *,
        session_id: str | None = None,
        execution_id: str | None = None,
        action_summary: str = "",
        required_approvals: int = 2,
        distinct_principals_only: bool = True,
        eligible_roles: list[str] | tuple[str, ...] = ("approver", "owner"),
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        """Create an M-of-N approval quorum for four-eyes review."""
        return self._loop.call(
            self._client.open_approval_quorum(
                approval_id,
                session_id=session_id,
                execution_id=execution_id,
                action_summary=action_summary,
                required_approvals=required_approvals,
                distinct_principals_only=distinct_principals_only,
                eligible_roles=eligible_roles,
                ttl_s=ttl_s,
            )
        )

    def vote_approval_quorum(
        self,
        approval_id: str,
        decision: str,
        *,
        role: str | None = None,
        comment: str = "",
    ) -> dict[str, Any]:
        """Cast an approve or reject vote on a four-eyes approval quorum."""
        return self._loop.call(
            self._client.vote_approval_quorum(approval_id, decision, role=role, comment=comment)
        )

    def get_approval_quorum(self, approval_id: str) -> dict[str, Any]:
        """Retrieve current status and votes for an approval quorum."""
        return self._loop.call(self._client.get_approval_quorum(approval_id))


async def _build(url, token, start, middlewares=(), auto_reconnect=False,
                 max_reconnect_attempts=5, reconnect_base_delay_s=0.25) -> AsyncOpenProgram:
    # Made on the client's own loop, where its lock and tasks live.
    return AsyncOpenProgram(
        url=url,
        token=token,
        start=start,
        middlewares=middlewares,
        auto_reconnect=auto_reconnect,
        max_reconnect_attempts=max_reconnect_attempts,
        reconnect_base_delay_s=reconnect_base_delay_s,
    )


__all__ = ["OpenProgram", "ProgramRun", "Session", "Turn"]
