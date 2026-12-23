"""The blocking resource namespaces of :class:`OpenProgram`.

Generated from ``openprogram/interfaces/sdk/resources/`` by
``python -m scripts.generators.generate_sdk_sync``; do not edit by hand.
"""
from __future__ import annotations

from typing import Any, Iterator, Sequence
from openprogram.interfaces.sdk.connection import DEFAULT_MAX_FRAME_BYTES
from openprogram.interfaces.sdk._loop import Blocking, _Loop, iter_blocking


class APIKeys(Blocking):
    """API keys of the Worker."""

    def create(
        self,
        name: str,
        *,
        role: str = 'member',
        scopes: list[str] | tuple[str, ...] | None = None,
        workspace_id: str = 'default',
        org_id: str | None = None,
        principal_id: str | None = None,
        ttl_seconds: float | None = None,
        expires_in_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Create a hashed scoped ``opk_`` API key."""
        return self._loop.call(self._inner.create(
            name,
            role=role,
            scopes=scopes,
            workspace_id=workspace_id,
            org_id=org_id,
            principal_id=principal_id,
            ttl_seconds=ttl_seconds,
            expires_in_seconds=expires_in_seconds,
        ))

    def list(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List non-secret API key metadata records."""
        return self._loop.call(self._inner.list(workspace_id=workspace_id))

    def revoke(self, key_id: str) -> dict[str, Any]:
        """Revoke an API key by ``key_id``."""
        return self._loop.call(self._inner.revoke(key_id))

    def rotate(
        self,
        key_id: str,
        *,
        grace_seconds: float = 3600.0,
        ttl_seconds: float | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Issue a new secret for API key ``key_id``; the old one keeps working for ``grace_seconds``."""
        return self._loop.call(self._inner.rotate(
            key_id,
            grace_seconds=grace_seconds,
            ttl_seconds=ttl_seconds,
            name=name,
        ))


class Audit(Blocking):
    """The tamper-evident audit log."""

    def list_events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List tamper-evident hash-chained audit events."""
        return self._loop.call(self._inner.list_events(limit=limit))

    def verify_chain(self) -> dict[str, Any]:
        """Verify cryptographic integrity of the audit hash chain."""
        return self._loop.call(self._inner.verify_chain())

    def export(self, *, fmt: str = 'jsonl', limit: int = 1000) -> Any:
        """Export hash-chained audit entries as JSONL/CSV text (or JSON envelope)."""
        return self._loop.call(self._inner.export(fmt=fmt, limit=limit))


class Usage(Blocking):
    """Token and cost usage, invoices and chargeback."""

    def list_workspaces(self, *, since: float | None = None) -> dict[str, Any]:
        """Get token/cost usage aggregated by workspace/tenant/principal."""
        return self._loop.call(self._inner.list_workspaces(since=since))

    def export(self, *, fmt: str = 'ndjson', since: float | None = None) -> Any:
        """Export usage billing events in CSV or NDJSON format."""
        return self._loop.call(self._inner.export(fmt=fmt, since=since))

    def get_cache_health(
        self,
        *,
        since: float | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch prompt prefix-cache efficiency and break causes."""
        return self._loop.call(self._inner.get_cache_health(since=since, workspace_id=workspace_id))

    def list_invoices(
        self,
        *,
        workspace_id: str | None = None,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Fetch workspace itemized usage invoice reconciliation."""
        return self._loop.call(self._inner.list_invoices(
            workspace_id=workspace_id,
            period_start=period_start,
            period_end=period_end,
        ))

    def reconcile_invoice(
        self,
        workspace_id: str,
        *,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Reconcile itemized billing invoice for ``workspace_id``."""
        return self._loop.call(self._inner.reconcile_invoice(
            workspace_id,
            period_start=period_start,
            period_end=period_end,
        ))

    def get_chargeback(
        self,
        *,
        group_by: str = 'workspace',
        since: float | None = None,
        until: float | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any]:
        """Cost grouped by ``group_by`` (workspace, user, model, ...) over ``since``..``until``, for chargeback."""
        return self._loop.call(self._inner.get_chargeback(
            group_by=group_by,
            since=since,
            until=until,
            workspace_id=workspace_id,
            org_id=org_id,
        ))


class Orgs(Blocking):
    """Organizations and their single sign-on."""

    def list(self) -> list[dict[str, Any]]:
        """List organizations visible to the authenticated actor."""
        return self._loop.call(self._inner.list())

    def create(
        self,
        org_id: str,
        name: str,
        *,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create an organization."""
        return self._loop.call(self._inner.create(org_id, name, policy=policy))

    def set_saml(self, org_id: str, config: dict[str, Any]) -> dict[str, Any]:
        """Create or update SAML 2.0 Service Provider configuration for ``org_id``."""
        return self._loop.call(self._inner.set_saml(org_id, config))

    def get_saml(self, org_id: str) -> dict[str, Any]:
        """Retrieve SAML 2.0 SP configuration for ``org_id`` (secrets redacted)."""
        return self._loop.call(self._inner.get_saml(org_id))


class Workspaces(Blocking):
    """Workspaces of an organization."""

    def purge(
        self,
        workspace_id: str,
        *,
        delete_sessions: bool = True,
        anonymize_audit: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Purge or pseudonymize all data stored for a workspace."""
        return self._loop.call(self._inner.purge(
            workspace_id,
            delete_sessions=delete_sessions,
            anonymize_audit=anonymize_audit,
            dry_run=dry_run,
        ))

    def list(self, org_id: str) -> list[dict[str, Any]]:
        """List workspaces inside ``org_id``."""
        return self._loop.call(self._inner.list(org_id))

    def create(
        self,
        org_id: str,
        workspace_id: str,
        name: str,
        *,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a workspace inside an organization."""
        return self._loop.call(self._inner.create(org_id, workspace_id, name, policy=policy))


class Secrets(Blocking):
    """Secrets kept for tools and integrations."""

    def list(self, *, scope_type: str = 'workspace', scope_id: str = 'default') -> list[dict[str, Any]]:
        """List encrypted runtime secret metadata (never values)."""
        return self._loop.call(self._inner.list(scope_type=scope_type, scope_id=scope_id))

    def set(
        self,
        name: str,
        value: str,
        *,
        scope_type: str = 'workspace',
        scope_id: str = 'default',
    ) -> dict[str, Any]:
        """Store or rotate an encrypted runtime secret in the vault."""
        return self._loop.call(self._inner.set(name, value, scope_type=scope_type, scope_id=scope_id))

    def delete(
        self,
        name: str,
        *,
        scope_type: str = 'workspace',
        scope_id: str = 'default',
    ) -> dict[str, Any]:
        """Delete a runtime secret by scope and name."""
        return self._loop.call(self._inner.delete(name, scope_type=scope_type, scope_id=scope_id))


class Quotas(Blocking):
    """Per-tenant usage quotas."""

    def list(self, *, workspace_id: str | None = None, org_id: str | None = None) -> dict[str, Any]:
        """The quotas of a workspace or an organization (every one when neither is given)."""
        return self._loop.call(self._inner.list(workspace_id=workspace_id, org_id=org_id))

    def get(self, tenant_id: str) -> dict[str, Any]:
        """Tenant ``tenant_id``'s quota."""
        return self._loop.call(self._inner.get(tenant_id))

    def set(
        self,
        tenant_id: str,
        *,
        rpm: int = 120,
        burst: int = 30,
        max_concurrent: int = 16,
        tpm: int = 0,
        spend_cap_usd: float | None = None,
        soft_budget_ratio: float = 0.8,
        window_seconds: float | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any]:
        """Set tenant ``tenant_id``'s request, token, concurrency and spend limits."""
        return self._loop.call(self._inner.set(
            tenant_id,
            rpm=rpm,
            burst=burst,
            max_concurrent=max_concurrent,
            tpm=tpm,
            spend_cap_usd=spend_cap_usd,
            soft_budget_ratio=soft_budget_ratio,
            window_seconds=window_seconds,
            org_id=org_id,
        ))

    def delete(self, tenant_id: str) -> dict[str, Any]:
        """Remove tenant ``tenant_id``'s quota; the defaults apply again."""
        return self._loop.call(self._inner.delete(tenant_id))


class Policies(Blocking):
    """Access policies and their evaluation."""

    def list(
        self,
        *,
        workspace_id: str | None = None,
        include_global: bool = True,
    ) -> dict[str, Any]:
        """The access policies of a workspace, with the global ones unless ``include_global=False``."""
        return self._loop.call(self._inner.list(
            workspace_id=workspace_id,
            include_global=include_global,
        ))

    def upsert(
        self,
        *,
        name: str,
        effect: str,
        conditions: dict[str, Any],
        workspace_id: str = 'default',
        org_id: str | None = None,
        priority: int = 100,
        reason: str | None = None,
        policy_id: str | None = None,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Create policy ``name``, or replace it: ``effect`` (allow or deny) when ``conditions`` hold."""
        return self._loop.call(self._inner.upsert(
            name=name,
            effect=effect,
            conditions=conditions,
            workspace_id=workspace_id,
            org_id=org_id,
            priority=priority,
            reason=reason,
            policy_id=policy_id,
            enabled=enabled,
        ))

    def evaluate(
        self,
        *,
        action: str,
        actor: dict[str, Any] | None = None,
        resource: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Whether the policies allow ``actor`` to do ``action`` on ``resource``, and which policy decided."""
        return self._loop.call(self._inner.evaluate(
            action=action,
            actor=actor,
            resource=resource,
            context=context,
            workspace_id=workspace_id,
        ))

    def delete(self, policy_id: str) -> dict[str, Any]:
        """Remove policy ``policy_id``."""
        return self._loop.call(self._inner.delete(policy_id))


class Compliance(Blocking):
    """Compliance evidence and retention locks."""

    def get_evidence(
        self,
        *,
        framework: str = 'all',
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Build a signed SOC2/ISO27001 compliance evidence bundle."""
        return self._loop.call(self._inner.get_evidence(
            framework=framework,
            workspace_id=workspace_id,
        ))

    def verify_evidence(self, bundle: dict[str, Any]) -> dict[str, Any]:
        """Verify cryptographic SHA-256 and HMAC signature of a compliance evidence bundle."""
        return self._loop.call(self._inner.verify_evidence(bundle))

    def list_retention_locks(self) -> list[dict[str, Any]]:
        """List workspace WORM audit retention locks and legal holds."""
        return self._loop.call(self._inner.list_retention_locks())

    def set_retention_lock(
        self,
        workspace_id: str,
        *,
        retain_until: float,
        legal_hold: bool = False,
        reason: str = '',
    ) -> dict[str, Any]:
        """Configure or extend a WORM audit retention lock on a workspace."""
        return self._loop.call(self._inner.set_retention_lock(
            workspace_id,
            retain_until=retain_until,
            legal_hold=legal_hold,
            reason=reason,
        ))


class Taint(Blocking):
    """Data-flow taint of conversations, and the policy over it."""

    def get_session(self, session_id: str) -> dict[str, Any]:
        """Fetch persisted dataflow-taint provenance summary for *session_id*."""
        return self._loop.call(self._inner.get_session(session_id))

    def get_policy(self, *, scope_type: str = 'workspace', scope_id: str = '') -> dict[str, Any]:
        """Fetch effective dataflow-taint sink policy."""
        return self._loop.call(self._inner.get_policy(scope_type=scope_type, scope_id=scope_id))

    def set_policy(
        self,
        policy: dict[str, Any],
        *,
        scope_type: str = 'workspace',
        scope_id: str = 'default',
    ) -> dict[str, Any]:
        """Update workspace, org, or global dataflow-taint sink policy."""
        return self._loop.call(self._inner.set_policy(
            policy,
            scope_type=scope_type,
            scope_id=scope_id,
        ))


class System(Blocking):
    """The Worker itself: configuration, event catalog and probes."""

    def reload_config(self) -> dict[str, Any]:
        """Reload configuration and hot-updated limits on the server."""
        return self._loop.call(self._inner.reload_config())

    def get_event_catalog(self) -> dict[str, Any]:
        """Fetch canonical webhook/SSE JSON Schema event catalog."""
        return self._loop.call(self._inner.get_event_catalog())

    def get_liveness(self) -> dict[str, Any]:
        """Whether the Worker process answers (the liveness probe)."""
        return self._loop.call(self._inner.get_liveness())

    def get_readiness(self) -> dict[str, Any]:
        """Whether the Worker is ready to take work, and what is not (the readiness probe; a not-ready answer is returned, not raised)."""
        return self._loop.call(self._inner.get_readiness())


class Workers(Blocking):
    """The Worker processes of a cluster."""

    def list(self) -> dict[str, Any]:
        """List registered backend workers and cluster queue summary."""
        return self._loop.call(self._inner.list())

    def drain(self, worker_id: str) -> dict[str, Any]:
        """Mark a backend worker node as draining."""
        return self._loop.call(self._inner.drain(worker_id))


class Processes(Blocking):
    """Processes the Worker runs for tools."""

    def resize_pty(self, process_id: str, rows: int, cols: int) -> dict[str, Any]:
        """Resize a running managed process PTY."""
        return self._loop.call(self._inner.resize_pty(process_id, rows, cols))


class Team(Blocking):
    """A project's team messages."""

    def post(
        self,
        project_id: str,
        *,
        sender_id: str,
        body: str,
        recipient_id: str | None = None,
        kind: str = 'note',
    ) -> dict:
        """Post a message to a project team coordinator inbox."""
        return self._loop.call(self._inner.post(
            project_id,
            sender_id=sender_id,
            body=body,
            recipient_id=recipient_id,
            kind=kind,
        ))

    def list(
        self,
        project_id: str,
        *,
        recipient_id: str | None = None,
        after_seq: int = 0,
    ) -> list[dict[str, Any]]:
        """List persistent messages from a project team coordinator."""
        return self._loop.call(self._inner.list(
            project_id,
            recipient_id=recipient_id,
            after_seq=after_seq,
        ))


class Collaborators(Blocking):
    """The people a conversation is shared with."""

    def add(
        self,
        session_id: str,
        *,
        principal_id: str = '',
        role: str = 'viewer',
        workspace_id: str | None = None,
        create_invite: bool = False,
        max_uses: int = 1,
        ttl_s: float = 3600.0,
    ) -> dict[str, Any]:
        """Add a session collaborator or mint a share invite."""
        return self._loop.call(self._inner.add(
            session_id,
            principal_id=principal_id,
            role=role,
            workspace_id=workspace_id,
            create_invite=create_invite,
            max_uses=max_uses,
            ttl_s=ttl_s,
        ))

    def list(self, session_id: str) -> list[dict[str, Any]]:
        """List active collaborators on a session."""
        return self._loop.call(self._inner.list(session_id))

    def remove(self, session_id: str, principal_id: str) -> dict[str, Any]:
        """Revoke collaborator access and clear any held steering lease."""
        return self._loop.call(self._inner.remove(session_id, principal_id))


class Steering(Blocking):
    """Who steers a shared conversation."""

    def acquire(
        self,
        session_id: str,
        *,
        node_id: str = 'local',
        ttl_s: float = 60.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Acquire or renew the session turn-steering fencing lease."""
        return self._loop.call(self._inner.acquire(
            session_id,
            node_id=node_id,
            ttl_s=ttl_s,
            force=force,
        ))

    def release(
        self,
        session_id: str,
        *,
        fencing_token: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Release the session turn-steering lease."""
        return self._loop.call(self._inner.release(
            session_id,
            fencing_token=fencing_token,
            force=force,
        ))

    def hand_off(
        self,
        session_id: str,
        to_principal_id: str,
        *,
        to_node_id: str = 'local',
        ttl_s: float = 60.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Atomically transfer turn-steering lease to another collaborator/device."""
        return self._loop.call(self._inner.hand_off(
            session_id,
            to_principal_id,
            to_node_id=to_node_id,
            ttl_s=ttl_s,
            force=force,
        ))


class Approvals(Blocking):
    """Approvals waiting for a decision, and quorums over them."""

    def list_pending(
        self,
        *,
        session_id: str | None = None,
        execution_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List open approval waits and escalation state."""
        return self._loop.call(self._inner.list_pending(
            session_id=session_id,
            execution_id=execution_id,
        ))

    def decide(
        self,
        wait_id: str,
        *,
        decision: str,
        scope: str = 'once',
        reason: str = '',
    ) -> dict[str, Any]:
        """Approve or deny a pending durable wait."""
        return self._loop.call(self._inner.decide(
            wait_id,
            decision=decision,
            scope=scope,
            reason=reason,
        ))

    def issue_tokens(
        self,
        wait_id: str,
        *,
        scope: str = 'once',
        ttl_seconds: float = 600.0,
    ) -> dict[str, Any]:
        """Issue single-use signed HMAC callback URLs for an approval wait."""
        return self._loop.call(self._inner.issue_tokens(
            wait_id,
            scope=scope,
            ttl_seconds=ttl_seconds,
        ))

    def open_quorum(
        self,
        approval_id: str,
        *,
        session_id: str | None = None,
        execution_id: str | None = None,
        action_summary: str = '',
        required_approvals: int = 2,
        distinct_principals_only: bool = True,
        eligible_roles: list[str] | tuple[str, ...] = ('approver', 'owner'),
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        """Create an M-of-N approval quorum for four-eyes review."""
        return self._loop.call(self._inner.open_quorum(
            approval_id,
            session_id=session_id,
            execution_id=execution_id,
            action_summary=action_summary,
            required_approvals=required_approvals,
            distinct_principals_only=distinct_principals_only,
            eligible_roles=eligible_roles,
            ttl_s=ttl_s,
        ))

    def vote(
        self,
        approval_id: str,
        decision: str,
        *,
        role: str | None = None,
        comment: str = '',
    ) -> dict[str, Any]:
        """Cast an approve or reject vote on a four-eyes approval quorum."""
        return self._loop.call(self._inner.vote(approval_id, decision, role=role, comment=comment))

    def get_quorum(self, approval_id: str) -> dict[str, Any]:
        """Retrieve current status and votes for an approval quorum."""
        return self._loop.call(self._inner.get_quorum(approval_id))


class VisualSessions(Blocking):
    """Browser and desktop sessions an Agent drives and a person can take over."""

    def create(
        self,
        *,
        host_kind: str = 'sandbox',
        sandbox_id: str | None = None,
        node_id: str | None = None,
        mode: str = 'cdp_browser',
        profile_volume_id: str | None = None,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str | None = None,
        session_id: str | None = None,
        execution_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a sandbox or mesh-peer visual browser/desktop session."""
        return self._loop.call(self._inner.create(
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
        ))

    def list(
        self,
        *,
        status: str | None = None,
        host_kind: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List workspace visual browser/desktop sessions."""
        return self._loop.call(self._inner.list(status=status, host_kind=host_kind, limit=limit))

    def get(self, visual_id: str) -> dict[str, Any]:
        """Fetch metadata and status for a visual session."""
        return self._loop.call(self._inner.get(visual_id))

    def close(self, visual_id: str) -> dict[str, Any]:
        """Close a visual session and flush any attached encrypted profile volume."""
        return self._loop.call(self._inner.close(visual_id))

    def act(
        self,
        visual_id: str,
        action: str,
        *,
        args: dict[str, Any] | None = None,
        actor: str = 'agent',
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a DOM-ref or coordinate action in a visual session."""
        return self._loop.call(self._inner.act(
            visual_id,
            action,
            args=args,
            actor=actor,
            session_id=session_id,
        ))

    def snapshot(self, visual_id: str, *, session_id: str | None = None) -> dict[str, Any]:
        """Capture a taint-classified DOM/a11y snapshot and frame."""
        return self._loop.call(self._inner.snapshot(visual_id, session_id=session_id))

    def take_over(
        self,
        visual_id: str,
        *,
        action: str = 'request',
        reason: str = 'Human verification required',
        ttl_s: float = 900.0,
        note: str = '',
        save_profile: bool = True,
        base_url: str = '',
    ) -> dict[str, Any]:
        """Request, claim, complete/handback, or cancel a visual human takeover."""
        return self._loop.call(self._inner.take_over(
            visual_id,
            action=action,
            reason=reason,
            ttl_s=ttl_s,
            note=note,
            save_profile=save_profile,
            base_url=base_url,
        ))

    def list_audit(self, visual_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        """List DLP-scrubbed action & taint audit records for a visual session."""
        return self._loop.call(self._inner.list_audit(visual_id, limit=limit))


class Files(Blocking):
    """Uploaded files."""

    def upload(
        self,
        filename: str,
        *,
        content: str | bytes | None = None,
        content_base64: str | None = None,
        purpose: str = 'user_data',
        mime_type: str | None = None,
    ) -> dict[str, Any]:
        """Upload a tenant-scoped file via ``POST /v1/files``."""
        return self._loop.call(self._inner.upload(
            filename,
            content=content,
            content_base64=content_base64,
            purpose=purpose,
            mime_type=mime_type,
        ))

    def list(
        self,
        *,
        purpose: str | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> dict[str, Any]:
        """List uploaded files via ``GET /v1/files``."""
        return self._loop.call(self._inner.list(purpose=purpose, limit=limit, after=after))

    def get(self, file_id: str) -> dict[str, Any]:
        """Retrieve file metadata via ``GET /v1/files/{file_id}``."""
        return self._loop.call(self._inner.get(file_id))

    def get_content(self, file_id: str) -> Any:
        """Download file content via ``GET /v1/files/{file_id}/content``."""
        return self._loop.call(self._inner.get_content(file_id))

    def delete(self, file_id: str) -> dict[str, Any]:
        """Delete a file via ``DELETE /v1/files/{file_id}``."""
        return self._loop.call(self._inner.delete(file_id))


class Batches(Blocking):
    """Batches of model requests."""

    def create(
        self,
        input_file_id: str,
        endpoint: str,
        *,
        completion_window: str = '24h',
        metadata: dict[str, Any] | None = None,
        execute_immediately: bool = True,
    ) -> dict[str, Any]:
        """Create and optionally execute a batch job via ``POST /v1/batches``."""
        return self._loop.call(self._inner.create(
            input_file_id,
            endpoint,
            completion_window=completion_window,
            metadata=metadata,
            execute_immediately=execute_immediately,
        ))

    def list(self, *, limit: int = 20, after: str | None = None) -> dict[str, Any]:
        """List batch jobs via ``GET /v1/batches``."""
        return self._loop.call(self._inner.list(limit=limit, after=after))

    def get(self, batch_id: str) -> dict[str, Any]:
        """Retrieve a batch job via ``GET /v1/batches/{batch_id}``."""
        return self._loop.call(self._inner.get(batch_id))

    def cancel(self, batch_id: str) -> dict[str, Any]:
        """Cancel a batch job via ``POST /v1/batches/{batch_id}/cancel``."""
        return self._loop.call(self._inner.cancel(batch_id))


class Swarms(Blocking):
    """Swarms of Agents working on one goal."""

    def create(
        self,
        tasks: list[dict[str, Any]],
        *,
        project_id: str = 'default',
        session_id: str | None = None,
        max_concurrency: int = 4,
        total_budget_usd: float | None = None,
        auto_merge: bool = False,
        source_repo: str | None = None,
        base_ref: str = 'HEAD',
        integration_branch: str | None = None,
    ) -> dict[str, Any]:
        """Create and enqueue a distributed multi-agent DAG swarm."""
        return self._loop.call(self._inner.create(
            tasks,
            project_id=project_id,
            session_id=session_id,
            max_concurrency=max_concurrency,
            total_budget_usd=total_budget_usd,
            auto_merge=auto_merge,
            source_repo=source_repo,
            base_ref=base_ref,
            integration_branch=integration_branch,
        ))

    def list(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List distributed swarm runs visible to the caller."""
        return self._loop.call(self._inner.list(workspace_id=workspace_id))

    def get(self, swarm_id: str) -> dict[str, Any]:
        """Fetch one distributed swarm run by ID."""
        return self._loop.call(self._inner.get(swarm_id))

    def cancel(self, swarm_id: str) -> dict[str, Any]:
        """Cancel a queued or running distributed swarm."""
        return self._loop.call(self._inner.cancel(swarm_id))


class Memories(Blocking):
    """Long-term memories and their graph."""

    def add(
        self,
        content: str,
        *,
        workspace_id: str = 'default',
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        memory_type: str = 'semantic',
        tags: list[str] | tuple[str, ...] = (),
        metadata: dict[str, Any] | None = None,
        valid_at: float | None = None,
        supersedes_memory_id: str | None = None,
        triples: list[Any] | None = None,
        sync_mesh: bool = False,
    ) -> dict[str, Any]:
        """Add a bi-temporal memory and extract knowledge-graph facts."""
        return self._loop.call(self._inner.add(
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
        ))

    def list(
        self,
        *,
        workspace_id: str = 'default',
        user_id: str | None = None,
        memory_type: str | None = None,
        include_invalid: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List memories in the bi-temporal knowledge graph."""
        return self._loop.call(self._inner.list(
            workspace_id=workspace_id,
            user_id=user_id,
            memory_type=memory_type,
            include_invalid=include_invalid,
            limit=limit,
        ))

    def get(self, memory_id: str) -> dict[str, Any]:
        """Fetch a single memory with its entities, bi-temporal edges, and history."""
        return self._loop.call(self._inner.get(memory_id))

    def update(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        metadata: dict[str, Any] | None = None,
        invalid_at: float | None = None,
    ) -> dict[str, Any]:
        """Update a memory's content, tags, metadata, or bi-temporal validity window."""
        return self._loop.call(self._inner.update(
            memory_id,
            content=content,
            tags=tags,
            metadata=metadata,
            invalid_at=invalid_at,
        ))

    def delete(self, memory_id: str, *, hard: bool = False) -> dict[str, Any]:
        """Soft- or hard-delete a memory from the knowledge graph."""
        return self._loop.call(self._inner.delete(memory_id, hard=hard))

    def search(
        self,
        query: str,
        *,
        workspace_id: str = 'default',
        user_id: str | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        top_k: int = 10,
        graph_hops: int = 2,
    ) -> list[dict[str, Any]]:
        """Execute 4-way RRF hybrid lexical + vector + graph + temporal memory search."""
        return self._loop.call(self._inner.search(
            query,
            workspace_id=workspace_id,
            user_id=user_id,
            valid_at=valid_at,
            as_of_recorded_at=as_of_recorded_at,
            top_k=top_k,
            graph_hops=graph_hops,
        ))

    def query_graph(
        self,
        *,
        workspace_id: str = 'default',
        entity: str | None = None,
        relation: str | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        hops: int = 2,
        include_invalid: bool = False,
    ) -> dict[str, Any]:
        """Time-travel query across entities and bi-temporal knowledge graph edges."""
        return self._loop.call(self._inner.query_graph(
            workspace_id=workspace_id,
            entity=entity,
            relation=relation,
            valid_at=valid_at,
            as_of_recorded_at=as_of_recorded_at,
            hops=hops,
            include_invalid=include_invalid,
        ))

    def consolidate(
        self,
        *,
        workspace_id: str = 'default',
        similarity_threshold: float = 0.88,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Deduplicate and consolidate overlapping memories in a workspace."""
        return self._loop.call(self._inner.consolidate(
            workspace_id=workspace_id,
            similarity_threshold=similarity_threshold,
            dry_run=dry_run,
        ))


class Playbooks(Blocking):
    """Playbooks distilled from successful runs."""

    def distill(
        self,
        *,
        search_id: str | None = None,
        execution_id: str | None = None,
        title: str | None = None,
        prompt: str = '',
        steps: list[dict[str, Any]] | None = None,
        preconditions: list[str] | tuple[str, ...] = (),
        verification_contract: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Distill a reusable playbook from a speculative search, durable trajectory, or explicit steps."""
        return self._loop.call(self._inner.distill(
            search_id=search_id,
            execution_id=execution_id,
            title=title,
            prompt=prompt,
            steps=steps,
            preconditions=preconditions,
            verification_contract=verification_contract,
        ))

    def list(
        self,
        *,
        status: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List or semantically search distilled playbooks."""
        return self._loop.call(self._inner.list(status=status, query=query, limit=limit))

    def get(self, playbook_id: str) -> dict[str, Any]:
        """Fetch a single distilled playbook and rendered skill markdown."""
        return self._loop.call(self._inner.get(playbook_id))

    def promote(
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
        return self._loop.call(self._inner.promote(
            playbook_id,
            baseline_passed=baseline_passed,
            candidate_passed=candidate_passed,
            baseline_scores=baseline_scores,
            candidate_scores=candidate_scores,
            min_pass_rate=min_pass_rate,
            require_improvement=require_improvement,
            force=force,
        ))

    def record_execution(
        self,
        playbook_id: str,
        *,
        outcome: str = 'success',
        score: float = 1.0,
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
        session_id: str | None = None,
        notes: str = '',
    ) -> dict[str, Any]:
        """Record an empirical execution episode for a distilled playbook."""
        return self._loop.call(self._inner.record_execution(
            playbook_id,
            outcome=outcome,
            score=score,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            session_id=session_id,
            notes=notes,
        ))

    def get_telemetry(self, playbook_id: str, *, limit: int = 50) -> dict[str, Any]:
        """Retrieve success rate, cost, latency & recent executions for a playbook."""
        return self._loop.call(self._inner.get_telemetry(playbook_id, limit=limit))

    def delete(self, playbook_id: str) -> dict[str, Any]:
        """Delete a distilled playbook and its execution telemetry."""
        return self._loop.call(self._inner.delete(playbook_id))


class Code(Blocking):
    """Search over indexed code."""

    def search(
        self,
        query: str,
        *,
        root: str | None = None,
        kind: str | None = None,
        limit: int = 20,
        focus_paths: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Search indexed symbols semantically with fused BM25 + PageRank + embedding RRF."""
        return self._loop.call(self._inner.search(
            query,
            root=root,
            kind=kind,
            limit=limit,
            focus_paths=focus_paths,
        ))


class EvalSuites(Blocking):
    """Evaluation suites and their versions."""

    def create(
        self,
        name: str,
        cases: list[dict[str, Any]],
        *,
        description: str = '',
        suite_id: str | None = None,
    ) -> dict:
        """Create an evaluation suite over execution trajectories."""
        return self._loop.call(self._inner.create(
            name,
            cases,
            description=description,
            suite_id=suite_id,
        ))

    def list(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List registered evaluation suites."""
        return self._loop.call(self._inner.list(limit=limit))

    def update(
        self,
        suite_id: str,
        *,
        cases: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Publish a new immutable version for evaluation suite ``suite_id``."""
        return self._loop.call(self._inner.update(
            suite_id,
            cases=cases,
            name=name,
            description=description,
        ))

    def run_matrix(
        self,
        suite_id: str,
        variants: list[dict[str, Any]],
        *,
        version: int | None = None,
    ) -> dict[str, Any]:
        """Benchmark multiple counterfactual variants against an evaluation suite."""
        return self._loop.call(self._inner.run_matrix(suite_id, variants, version=version))


class EvalRuns(Blocking):
    """Finished evaluation runs."""

    def get(self, run_id: str) -> dict:
        """Fetch an evaluation run report by ID."""
        return self._loop.call(self._inner.get(run_id))

    def diff(self, baseline_id: str, candidate_id: str) -> dict[str, Any]:
        """Compare two evaluation run reports and return regressions/improvements."""
        return self._loop.call(self._inner.diff(baseline_id, candidate_id))


class Guardrails(Blocking):
    """Guardrail checks over text."""

    def evaluate(
        self,
        text: str,
        *,
        mode: str = 'enforce',
        rules: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        trace_id: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate text against the online guardrail & rubric judge pipeline."""
        return self._loop.call(self._inner.evaluate(
            text,
            mode=mode,
            rules=rules,
            context=context,
            trace_id=trace_id,
            workspace_id=workspace_id,
        ))

    def get_summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Return rolling online guardrail evaluation summary metrics."""
        return self._loop.call(self._inner.get_summary(workspace_id=workspace_id))


class TestImpact(Blocking):
    """Which tests a change affects, and flaky tests kept out of gates."""

    def analyze_impact(
        self,
        changed_files: list[str],
        *,
        repo_root: str | None = None,
        depth: int = 3,
        workspace_id: str | None = None,
        exclude_quarantined: bool = True,
    ) -> dict[str, Any]:
        """The tests that ``changed_files`` can affect, found through the import graph up to ``depth``."""
        return self._loop.call(self._inner.analyze_impact(
            changed_files,
            repo_root=repo_root,
            depth=depth,
            workspace_id=workspace_id,
            exclude_quarantined=exclude_quarantined,
        ))

    def list_quarantined(
        self,
        *,
        workspace_id: str | None = None,
        quarantined_only: bool = False,
    ) -> dict[str, Any]:
        """Recorded test outcomes; ``quarantined_only`` keeps the tests kept out of gates."""
        return self._loop.call(self._inner.list_quarantined(
            workspace_id=workspace_id,
            quarantined_only=quarantined_only,
        ))

    def quarantine(
        self,
        test_id: str,
        *,
        passed: bool | None = None,
        quarantined: bool | None = None,
        reason: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Record an outcome of test ``test_id``, or put it in or out of quarantine."""
        return self._loop.call(self._inner.quarantine(
            test_id,
            passed=passed,
            quarantined=quarantined,
            reason=reason,
            workspace_id=workspace_id,
        ))


class EvalSimulations(Blocking):
    """Simulated users run against an Agent."""

    def run(
        self,
        scenario: dict[str, Any],
        *,
        agent_replies: list[str] | None = None,
        agent_template: str = '',
        agent_tools: list[str] | None = None,
        n_trials: int = 1,
        workspace_id: str = 'default',
    ) -> dict[str, Any]:
        """Run a multi-turn user simulation scenario and persist its metrics."""
        return self._loop.call(self._inner.run(
            scenario,
            agent_replies=agent_replies,
            agent_template=agent_template,
            agent_tools=agent_tools,
            n_trials=n_trials,
            workspace_id=workspace_id,
        ))

    def list(
        self,
        *,
        workspace_id: str = 'default',
        scenario_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List persisted multi-turn simulation runs."""
        return self._loop.call(self._inner.list(
            workspace_id=workspace_id,
            scenario_id=scenario_id,
            limit=limit,
        ))


class PromptOptimizations(Blocking):
    """Closed-loop prompt optimizations."""

    def run(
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
        workspace_id: str = 'default',
    ) -> dict[str, Any]:
        """Run closed-loop prompt optimization and auto-start canary if gate passes."""
        return self._loop.call(self._inner.run(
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
        ))

    def list(
        self,
        *,
        workspace_id: str = 'default',
        prompt_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List closed-loop prompt optimization runs."""
        return self._loop.call(self._inner.list(
            workspace_id=workspace_id,
            prompt_name=prompt_name,
            limit=limit,
        ))


class Evals(Blocking):
    """Evaluations over execution trajectories."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.suites = EvalSuites(loop, inner.suites)
        self.runs = EvalRuns(loop, inner.runs)
        self.guardrails = Guardrails(loop, inner.guardrails)
        self.tests = TestImpact(loop, inner.tests)
        self.simulations = EvalSimulations(loop, inner.simulations)
        self.optimizations = PromptOptimizations(loop, inner.optimizations)

    def run(self, suite_id: str, *, version: int | None = None) -> dict:
        """Run evaluation suite ``suite_id`` and return the report envelope."""
        return self._loop.call(self._inner.run(suite_id, version=version))

    def gate(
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
        workspace_id: str = 'default',
    ) -> dict[str, Any]:
        """Run pass@k, pass^k, Bootstrap CI, and McNemar significance gate."""
        return self._loop.call(self._inner.gate(
            baseline_passed,
            candidate_passed,
            baseline_scores=baseline_scores,
            candidate_scores=candidate_scores,
            k=k,
            min_pass_rate=min_pass_rate,
            min_pass_power_k=min_pass_power_k,
            require_improvement=require_improvement,
            workspace_id=workspace_id,
        ))

    def compare(
        self,
        *,
        prompt: str = '',
        output_a: str = '',
        output_b: str = '',
        candidate_a: str = 'A',
        candidate_b: str = 'B',
        reference: str = '',
        matches: list[dict[str, Any]] | None = None,
        workspace_id: str = 'default',
    ) -> dict[str, Any]:
        """Run position-swapped pairwise comparison or Elo tournament ranking."""
        return self._loop.call(self._inner.compare(
            prompt=prompt,
            output_a=output_a,
            output_b=output_b,
            candidate_a=candidate_a,
            candidate_b=candidate_b,
            reference=reference,
            matches=matches,
            workspace_id=workspace_id,
        ))


class SpeculativeSearches(Blocking):
    """Speculative searches: several branches of one task, the best one promoted."""

    def run(
        self,
        prompt: str,
        *,
        strategy: str = 'best_of_n',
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
        return self._loop.call(self._inner.run(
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
        ))

    def list(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """List speculative search runs visible to the caller."""
        return self._loop.call(self._inner.list(status=status, limit=limit))

    def get(self, search_id: str) -> dict[str, Any]:
        """Get a speculative search run, its branches & selection report."""
        return self._loop.call(self._inner.get(search_id))

    def promote(self, search_id: str, branch_id: str) -> dict[str, Any]:
        """Promote a clean surviving branch from a speculative search."""
        return self._loop.call(self._inner.promote(search_id, branch_id))

    def cancel(self, search_id: str) -> dict[str, Any]:
        """Cancel an active speculative search run."""
        return self._loop.call(self._inner.cancel(search_id))

    def run_agent(
        self,
        prompt: str,
        *,
        strategy: str = 'best_of_n',
        n_branches: int = 3,
        candidate_models: list[str] | tuple[str, ...] = (),
        max_budget_usd: float | None = None,
        base_sandbox_id: str | None = None,
        test_command: str | None = None,
        verify_paths: list[str] | tuple[str, ...] = (),
        execution_mode: str = 'live',
        auto_apply_winner: bool = False,
        distill_playbook: bool = False,
        placement: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Run a live sandbox/model speculative search rollout with verifier gates & optional playbook distillation."""
        return self._loop.call(self._inner.run_agent(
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
        ))


class WorkflowDeadLetters(Blocking):
    """Workflow runs that failed for good, kept for replay."""

    def list(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """List dead-lettered workflow failures."""
        return self._loop.call(self._inner.list(status=status, limit=limit))

    def replay(
        self,
        dlq_id: str,
        *,
        override_input: dict[str, Any] | None = None,
    ) -> dict:
        """Replay one dead-lettered workflow record with optional input overrides."""
        return self._loop.call(self._inner.replay(dlq_id, override_input=override_input))


class WorkflowRuns(Blocking):
    """Workflow runs: cancel, signal, query and fork one."""

    def fork(
        self,
        execution_id: str,
        *,
        from_step: str,
        override_input: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a new run of the same workflow from step ``from_step`` of this one."""
        return self._loop.call(self._inner.fork(
            execution_id,
            from_step=from_step,
            override_input=override_input,
        ))

    def cancel(self, execution_id: str, *, reason: str | None = None) -> dict[str, Any]:
        """Stop the workflow run."""
        return self._loop.call(self._inner.cancel(execution_id, reason=reason))

    def signal(self, execution_id: str, signal_key: str, *, payload: Any = None) -> dict[str, Any]:
        """Deliver signal ``signal_key`` to a workflow run waiting for it."""
        return self._loop.call(self._inner.signal(execution_id, signal_key, payload=payload))

    def query(
        self,
        execution_id: str,
        query_name: str,
        *,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ask a workflow run query ``query_name``; the run answers without changing."""
        return self._loop.call(self._inner.query(execution_id, query_name, args=args))

    def stream(
        self,
        execution_id: str,
        *,
        after_seq: int = 0,
        last_event_id: str | int | None = None,
        timeout_s: float | None = 300.0,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ) -> Iterator[dict[str, Any]]:
        """The workflow run's events as they happen, each ``{"id", "event", "data"}``."""
        return iter_blocking(self._loop, self._inner.stream(
            execution_id,
            after_seq=after_seq,
            last_event_id=last_event_id,
            timeout_s=timeout_s,
            max_frame_bytes=max_frame_bytes,
        ))


class Executions(Blocking):
    """Durable executions: their events, trajectories, signals and forks."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.speculative = SpeculativeSearches(loop, inner.speculative)

    def start(
        self,
        function: str,
        arguments: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        project_id: str | None = None,
        response_format: Any = None,
        client_request_id: str | None = None,
    ) -> dict[str, Any]:
        """Start Program entry ``function`` (an Agent method) with ``arguments``; returns at once.

        It runs in the conversation ``session_id`` (a new one when omitted),
        bound to ``project_id`` when that names a Project. The record
        returned names the execution: follow it with :meth:`get`,
        :meth:`wait` or :meth:`list_events`. ``AsyncOpenProgram.run_program``
        starts the same run and streams it.
        """
        return self._loop.call(self._inner.start(
            function,
            arguments,
            session_id=session_id,
            project_id=project_id,
            response_format=response_format,
            client_request_id=client_request_id,
        ))

    def get(
        self,
        execution_id: str,
        *,
        conversation_session_id: str | None = None,
    ) -> dict[str, Any]:
        """The execution's record: its status and snapshot."""
        return self._loop.call(self._inner.get(
            execution_id,
            conversation_session_id=conversation_session_id,
        ))

    def wait(
        self,
        execution_id: str,
        *,
        timeout_s: float = 300.0,
        poll_interval_s: float = 0.5,
        conversation_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Wait until the execution ends and return its record; past ``timeout_s`` raises :class:`TimeoutError`."""
        return self._loop.call(self._inner.wait(
            execution_id,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            conversation_session_id=conversation_session_id,
        ))

    def cancel(
        self,
        execution_id: str,
        *,
        expected_version: int = 0,
        command_id: str | None = None,
    ) -> dict[str, Any]:
        """Stop the execution. A workflow run stops with ``op.workflows.runs.cancel``."""
        return self._loop.call(self._inner.cancel(
            execution_id,
            expected_version=expected_version,
            command_id=command_id,
        ))

    def list_events(
        self,
        execution_id: str,
        *,
        after_sequence: int = 0,
        conversation_session_id: str | None = None,
    ) -> dict:
        """The execution's events after ``after_sequence``, and its snapshot."""
        return self._loop.call(self._inner.list_events(
            execution_id,
            after_sequence=after_sequence,
            conversation_session_id=conversation_session_id,
        ))

    def export_trajectory(
        self,
        execution_id: str,
        *,
        format: str = 'json',
        include_audit: bool = False,
    ) -> Any:
        """Export redacted durable execution trajectory in ``json``, ``jsonl``, or ``openai_eval`` format."""
        return self._loop.call(self._inner.export_trajectory(
            execution_id,
            format=format,
            include_audit=include_audit,
        ))

    def replay_counterfactual(
        self,
        execution_id: str,
        *,
        fork_at_step: int = 0,
        override_model: str | None = None,
        override_prompt: str | None = None,
        override_tool_results: dict[Any, Any] | None = None,
        override_params: dict[str, Any] | None = None,
    ) -> dict:
        """Run counterfactual replay from ``fork_at_step`` over a prior execution trajectory."""
        return self._loop.call(self._inner.replay_counterfactual(
            execution_id,
            fork_at_step=fork_at_step,
            override_model=override_model,
            override_prompt=override_prompt,
            override_tool_results=override_tool_results,
            override_params=override_params,
        ))

    def signal(self, execution_id: str, signal_key: str, payload: Any = None) -> dict:
        """Deliver signal ``signal_key`` to a durable execution waiting for it.

        A workflow run takes its signals through ``op.workflows.runs.signal``,
        which also checks the run's workspace and records it in the audit log.
        """
        return self._loop.call(self._inner.signal(execution_id, signal_key, payload))

    def fork_live(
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
        return self._loop.call(self._inner.fork_live(
            execution_id,
            fork_at_step=fork_at_step,
            override_model=override_model,
            override_prompt=override_prompt,
            override_tool_results=override_tool_results,
            override_params=override_params,
        ))

    def get_envelope(self, execution_id: str) -> dict[str, Any]:
        """Retrieve budget envelope status and hierarchical usage counters for *execution_id*."""
        return self._loop.call(self._inner.get_envelope(execution_id))


class Workflows(Blocking):
    """Registered durable workflows."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.dlq = WorkflowDeadLetters(loop, inner.dlq)
        self.runs = WorkflowRuns(loop, inner.runs)

    def list(self) -> list[dict[str, Any]]:
        """List registered durable workflows."""
        return self._loop.call(self._inner.list())

    def run(
        self,
        name: str,
        *,
        input_data: dict[str, Any] | None = None,
        execution_id: str | None = None,
        session_id: str | None = None,
        max_concurrency: int | None = None,
        workspace_id: str | None = None,
    ) -> dict:
        """Start registered workflow ``name`` with ``input_data``; returns the run's record at once.

        Follow the run with ``op.workflows.runs.stream`` or ``op.executions.wait``.
        """
        return self._loop.call(self._inner.run(
            name,
            input_data=input_data,
            execution_id=execution_id,
            session_id=session_id,
            max_concurrency=max_concurrency,
            workspace_id=workspace_id,
        ))

    def get_diagram(self, workflow_name: str, *, run_id: str | None = None) -> dict[str, Any]:
        """The workflow's steps as a diagram, with ``run_id``'s progress on it when given."""
        return self._loop.call(self._inner.get_diagram(workflow_name, run_id=run_id))

    def invalidate_cache(
        self,
        workflow_name: str,
        *,
        step_name: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Forget the cached step results of workflow ``workflow_name`` (one step's with ``step_name``)."""
        return self._loop.call(self._inner.invalidate_cache(
            workflow_name,
            step_name=step_name,
            workspace_id=workspace_id,
        ))


class Events(Blocking):
    """The Worker's event stream: what happens in conversations, as server-sent events."""

    def stream(
        self,
        *,
        session_ids: Sequence[str] = (),
        after_seq: int = 0,
        last_event_id: str | int | None = None,
        once: bool = False,
        timeout_s: float | None = 300.0,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ) -> Iterator[dict[str, Any]]:
        """Events as they happen, each ``{"id", "event", "data"}``.

        ``session_ids`` keeps those conversations' events; ``after_seq`` or
        ``last_event_id`` resumes after an event already seen; ``once``
        sends what is buffered and ends.
        """
        return iter_blocking(self._loop, self._inner.stream(
            session_ids=session_ids,
            after_seq=after_seq,
            last_event_id=last_event_id,
            once=once,
            timeout_s=timeout_s,
            max_frame_bytes=max_frame_bytes,
        ))


class WebhookDeadLetters(Blocking):
    """Webhook deliveries that failed for good, kept for replay."""

    def list(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List dead-lettered webhook deliveries."""
        return self._loop.call(self._inner.list(limit=limit))

    def replay(self, delivery_id: str) -> dict[str, Any]:
        """Replay a dead-lettered webhook delivery."""
        return self._loop.call(self._inner.replay(delivery_id))


class TriggerDeadLetters(Blocking):
    """Trigger firings that failed for good, kept for replay."""

    def list(self, *, workspace_id: str | None = None, status: str | None = None) -> dict[str, Any]:
        """Trigger firings that failed for good."""
        return self._loop.call(self._inner.list(workspace_id=workspace_id, status=status))

    def replay(self, dlq_id: str) -> dict[str, Any]:
        """Fire dead-lettered trigger ``dlq_id`` again."""
        return self._loop.call(self._inner.replay(dlq_id))


class MCPPins(Blocking):
    """Pinned MCP tool definitions and their drift."""

    def list(
        self,
        *,
        server_name: str | None = None,
        status: str | None = None,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List pinned, pending, or quarantined MCP tool manifests."""
        return self._loop.call(self._inner.list(
            server_name=server_name,
            status=status,
            workspace_id=workspace_id,
        ))

    def list_drifts(
        self,
        *,
        server_name: str | None = None,
        event_kind: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List MCP supply-chain drift, rug-pull, and tool-poisoning audit events."""
        return self._loop.call(self._inner.list_drifts(
            server_name=server_name,
            event_kind=event_kind,
            workspace_id=workspace_id,
            limit=limit,
        ))

    def set_policy(
        self,
        *,
        mode: str = 'tofu',
        block_poisoned_descriptions: bool = True,
        quarantine_on_drift: bool = True,
        workspace_id: str = 'default',
    ) -> dict[str, Any]:
        """Configure MCP supply-chain pinning mode (tofu | strict_lock | audit_only)."""
        return self._loop.call(self._inner.set_policy(
            mode=mode,
            block_poisoned_descriptions=block_poisoned_descriptions,
            quarantine_on_drift=quarantine_on_drift,
            workspace_id=workspace_id,
        ))

    def approve(
        self,
        server_name: str,
        tool_name: str,
        *,
        expected_sha256: str | None = None,
        workspace_id: str = 'default',
    ) -> dict[str, Any]:
        """Approve a pending or quarantined MCP tool pin and resync live server tools."""
        return self._loop.call(self._inner.approve(
            server_name,
            tool_name,
            expected_sha256=expected_sha256,
            workspace_id=workspace_id,
        ))

    def quarantine(
        self,
        server_name: str,
        tool_name: str,
        *,
        reason: str = 'quarantined via SDK',
        workspace_id: str = 'default',
    ) -> dict[str, Any]:
        """Manually quarantine an MCP tool and unregister it from active tools."""
        return self._loop.call(self._inner.quarantine(
            server_name,
            tool_name,
            reason=reason,
            workspace_id=workspace_id,
        ))


class ForgeInstallations(Blocking):
    """Installed forge apps."""

    def register(
        self,
        provider: str,
        *,
        external_account: str = '',
        api_base_url: str = '',
        secret_ref_id: str = '',
        webhook_secret_ref_id: str = '',
        secret_value: str | None = None,
        webhook_secret: str | None = None,
        repo_allowlist: list[str] | tuple[str, ...] = (),
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register a GitHub App, GitLab, Linear, or Jira forge installation backed by SecretVault."""
        return self._loop.call(self._inner.register(
            provider,
            external_account=external_account,
            api_base_url=api_base_url,
            secret_ref_id=secret_ref_id,
            webhook_secret_ref_id=webhook_secret_ref_id,
            secret_value=secret_value,
            webhook_secret=webhook_secret,
            repo_allowlist=repo_allowlist,
            policy=policy,
        ))

    def list(self, *, provider: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """List workspace forge installations."""
        return self._loop.call(self._inner.list(provider=provider, limit=limit))

    def delete(self, installation_id: str) -> dict[str, Any]:
        """Delete a forge installation and its PR bindings."""
        return self._loop.call(self._inner.delete(installation_id))


class ForgePullRequests(Blocking):
    """Pull requests a watchdog keeps healthy."""

    def attach(
        self,
        installation_id: str,
        repo_full_name: str,
        pr_number: int,
        branch: str,
        *,
        base_branch: str = 'main',
        head_sha: str = '',
        repo_path: str = '',
        sandbox_id: str | None = None,
        session_id: str | None = None,
        preview_url: str = '',
        parent_binding_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
    ) -> dict[str, Any]:
        """Attach a PR/MR on a forge installation to a durable PRWatchdog run."""
        return self._loop.call(self._inner.attach(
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
        ))

    def list(
        self,
        *,
        installation_id: str | None = None,
        status: str | None = None,
        parent_binding_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List attached PR/MR forge bindings."""
        return self._loop.call(self._inner.list(
            installation_id=installation_id,
            status=status,
            parent_binding_id=parent_binding_id,
            limit=limit,
        ))

    def heal(
        self,
        binding_id: str,
        *,
        post_comment: bool = True,
        update_check_run: bool = True,
    ) -> dict[str, Any]:
        """Trigger live CI evaluation + repair + Check Run/comment posting on a bound PR."""
        return self._loop.call(self._inner.heal(
            binding_id,
            post_comment=post_comment,
            update_check_run=update_check_run,
        ))

    def rebase_stack(self, binding_id: str) -> dict[str, Any]:
        """Rebase descendant stacked PR bindings onto updated parent branch commits."""
        return self._loop.call(self._inner.rebase_stack(binding_id))


class Webhooks(Blocking):
    """Outbound webhook subscriptions."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.dlq = WebhookDeadLetters(loop, inner.dlq)

    def create(
        self,
        url: str,
        *,
        event_types: list[str] | tuple[str, ...] | None = None,
        events: list[str] | tuple[str, ...] = ('*',),
        workspace_id: str = 'default',
        secret: str | None = None,
    ) -> dict[str, Any]:
        """Register an outbound signed webhook subscription."""
        return self._loop.call(self._inner.create(
            url,
            event_types=event_types,
            events=events,
            workspace_id=workspace_id,
            secret=secret,
        ))

    def list(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List registered outbound webhook subscriptions."""
        return self._loop.call(self._inner.list(workspace_id=workspace_id))

    def delete(self, webhook_id: str) -> dict[str, Any]:
        """Delete an outbound webhook subscription by ID."""
        return self._loop.call(self._inner.delete(webhook_id))


class Triggers(Blocking):
    """Triggers that start runs on events."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.dlq = TriggerDeadLetters(loop, inner.dlq)

    def create(
        self,
        name: str,
        *,
        workflow_name: str = '',
        source: str = 'generic',
        event_type: str = '*',
        workspace_id: str = 'default',
        filter_expr: dict[str, Any] | None = None,
        secret: str | None = None,
    ) -> dict[str, Any]:
        """Register an inbound signed webhook trigger."""
        return self._loop.call(self._inner.create(
            name,
            workflow_name=workflow_name,
            source=source,
            event_type=event_type,
            workspace_id=workspace_id,
            filter_expr=filter_expr,
            secret=secret,
        ))

    def delete(self, trigger_id: str) -> dict[str, Any]:
        """Delete an inbound trigger rule by ID."""
        return self._loop.call(self._inner.delete(trigger_id))


class A2A(Blocking):
    """Agent-to-Agent (A2A) protocol: this Worker's agent and remote ones."""

    def get_agent_card(self) -> dict[str, Any]:
        """Fetch this OpenProgram instance's public A2A v0.3/v1.0 AgentCard."""
        return self._loop.call(self._inner.get_agent_card())

    def send(
        self,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send an A2A ``message/send`` RPC call to this instance's ``/a2a`` endpoint."""
        return self._loop.call(self._inner.send(
            text,
            context_id=context_id,
            task_id=task_id,
            metadata=metadata,
        ))

    def stream(
        self,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream A2A ``message/stream`` status/artifact events as async dicts."""
        return iter_blocking(self._loop, self._inner.stream(
            text,
            context_id=context_id,
            task_id=task_id,
            metadata=metadata,
        ))

    def resubscribe(self, task_id: str) -> Iterator[dict[str, Any]]:
        """Resubscribe to SSE events for an active A2A task (``tasks/resubscribe``)."""
        return iter_blocking(self._loop, self._inner.resubscribe(task_id))

    def set_push_config(
        self,
        task_id: str,
        push_notification_config: dict[str, Any],
    ) -> dict[str, Any]:
        """Configure webhook push notifications for an A2A task."""
        return self._loop.call(self._inner.set_push_config(task_id, push_notification_config))

    def get_push_config(self, task_id: str, *, config_id: str | None = None) -> dict[str, Any]:
        """Fetch an A2A task push notification configuration."""
        return self._loop.call(self._inner.get_push_config(task_id, config_id=config_id))

    def list_push_configs(self, task_id: str) -> list[dict[str, Any]]:
        """List push notification configurations for an A2A task."""
        return self._loop.call(self._inner.list_push_configs(task_id))

    def delete_push_config(self, task_id: str, config_id: str) -> dict[str, Any]:
        """Delete an A2A task push notification configuration."""
        return self._loop.call(self._inner.delete_push_config(task_id, config_id))

    def get_task(self, task_id: str) -> dict[str, Any]:
        """Fetch one A2A task by ``task_id``."""
        return self._loop.call(self._inner.get_task(task_id))

    def list_tasks(
        self,
        *,
        context_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List workspace-scoped A2A tasks."""
        return self._loop.call(self._inner.list_tasks(
            context_id=context_id,
            status=status,
            limit=limit,
        ))

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        """Cancel an active A2A task."""
        return self._loop.call(self._inner.cancel_task(task_id))

    def discover_remote(self, base_url: str) -> dict[str, Any]:
        """Discover an external A2A agent card via SSRF-checked server discovery."""
        return self._loop.call(self._inner.discover_remote(base_url))

    def invoke_remote(
        self,
        agent_url: str,
        text: str,
        *,
        context_id: str | None = None,
    ) -> dict[str, Any]:
        """Invoke a remote A2A agent endpoint via SSRF-checked server proxy."""
        return self._loop.call(self._inner.invoke_remote(agent_url, text, context_id=context_id))


class MCP(Blocking):
    """MCP elicitations waiting for an answer."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.pins = MCPPins(loop, inner.pins)

    def list_elicitations(self) -> list[dict[str, Any]]:
        """List pending client-side MCP elicitation prompts."""
        return self._loop.call(self._inner.list_elicitations())

    def respond_elicitation(
        self,
        elicitation_id: str,
        action: str,
        *,
        content: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve a pending MCP elicitation prompt (accept / decline / cancel)."""
        return self._loop.call(self._inner.respond_elicitation(
            elicitation_id,
            action,
            content=content,
        ))


class WatchdogRuns(Blocking):
    """Pull-request watchdog runs."""

    def create(
        self,
        repo_path: str,
        branch: str,
        *,
        base_branch: str = 'main',
        pr_number: int | None = None,
        workspace_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
    ) -> dict[str, Any]:
        """Create an autonomous PR watchdog run via ``POST /api/pr-watchdog/runs``."""
        return self._loop.call(self._inner.create(
            repo_path,
            branch,
            base_branch=base_branch,
            pr_number=pr_number,
            workspace_id=workspace_id,
            max_repair_attempts=max_repair_attempts,
            max_cost_usd=max_cost_usd,
        ))

    def list(self, *, limit: int = 50) -> dict[str, Any]:
        """List PR watchdog runs via ``GET /api/pr-watchdog/runs``."""
        return self._loop.call(self._inner.list(limit=limit))

    def get(self, run_id: str) -> dict[str, Any]:
        """Retrieve one PR watchdog run via ``GET /api/pr-watchdog/runs/{run_id}``."""
        return self._loop.call(self._inner.get(run_id))

    def evaluate(self, run_id: str) -> dict[str, Any]:
        """Evaluate and optionally trigger self-repair for a PR watchdog run."""
        return self._loop.call(self._inner.evaluate(run_id))


class Forge(Blocking):
    """Code forge integrations (GitHub, GitLab, Linear)."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.installations = ForgeInstallations(loop, inner.installations)
        self.prs = ForgePullRequests(loop, inner.prs)

    def sync_linear_issue(
        self,
        installation_id: str,
        issue_id: str,
        *,
        prompt: str = '',
        preview_url: str = '',
        update_state_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a bounded solver run for a Linear issue & sync comment/state back."""
        return self._loop.call(self._inner.sync_linear_issue(
            installation_id,
            issue_id,
            prompt=prompt,
            preview_url=preview_url,
            update_state_id=update_state_id,
        ))


class MeshPeers(Blocking):
    """Paired computers."""

    def list(self) -> list[dict[str, Any]]:
        """List paired computers in the mesh with status & permissions."""
        return self._loop.call(self._inner.list())

    def revoke(self, node_id: str, *, reason: str = '') -> dict[str, Any]:
        """Revoke a peer computer across the entire N-node mesh."""
        return self._loop.call(self._inner.revoke(node_id, reason=reason))


class MeshNodes(Blocking):
    """Files and commands on a paired computer."""

    def file_op(
        self,
        node_id: str,
        action: str,
        *,
        project_id: str,
        path: str = '',
        content: str | None = None,
        pattern: str | None = None,
        max_bytes: int = 262144,
    ) -> dict[str, Any]:
        """Execute a project-confined filesystem operation on any paired computer."""
        return self._loop.call(self._inner.file_op(
            node_id,
            action,
            project_id=project_id,
            path=path,
            content=content,
            pattern=pattern,
            max_bytes=max_bytes,
        ))

    def exec(
        self,
        node_id: str,
        *,
        project_id: str,
        command: list[str],
        timeout_s: float = 30.0,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute an audited command inside a registered project on any opt-in mesh node."""
        return self._loop.call(self._inner.exec(
            node_id,
            project_id=project_id,
            command=command,
            timeout_s=timeout_s,
            session_id=session_id,
        ))

    def get_exec_job(self, node_id: str, job_id: str) -> dict[str, Any]:
        """Fetch an audited remote execution job record from a mesh node."""
        return self._loop.call(self._inner.get_exec_job(node_id, job_id))


class MeshHandoffs(Blocking):
    """Conversations handed from one computer to another."""

    def create(
        self,
        session_id: str,
        target_node_id: str,
        *,
        include_git_diff: bool = True,
        apply_patch: bool = False,
    ) -> dict[str, Any]:
        """Atomically transfer a session and optional git patch to another computer in the mesh."""
        return self._loop.call(self._inner.create(
            session_id,
            target_node_id,
            include_git_diff=include_git_diff,
            apply_patch=apply_patch,
        ))

    def list(self, *, session_id: str | None = None) -> list[dict[str, Any]]:
        """List recorded session handoffs across the mesh."""
        return self._loop.call(self._inner.list(session_id=session_id))


class MeshTerminals(Blocking):
    """Terminals on paired computers."""

    def create(
        self,
        node_id: str,
        project_id: str,
        *,
        command: list[str] | tuple[str, ...] | None = None,
        cols: int = 120,
        rows: int = 32,
    ) -> dict[str, Any]:
        """Spawn a multiplayer live PTY session on local or paired peer *node_id*."""
        return self._loop.call(self._inner.create(
            node_id,
            project_id,
            command=command,
            cols=cols,
            rows=rows,
        ))

    def list(self, *, node_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        """List active/recent multiplayer mesh PTY sessions."""
        return self._loop.call(self._inner.list(node_id=node_id, status=status))

    def close(self, pty_id: str) -> dict[str, Any]:
        """Terminate and close a mesh PTY session."""
        return self._loop.call(self._inner.close(pty_id))


class MeshSyncPairs(Blocking):
    """Folders kept in sync between computers."""

    def create(
        self,
        local_project_id: str,
        peer_node_id: str,
        *,
        repo_fingerprint: str = '',
        mode: str = 'bidirectional',
        pair_id: str | None = None,
    ) -> dict[str, Any]:
        """Register a continuous Merkle delta workspace sync pair."""
        return self._loop.call(self._inner.create(
            local_project_id,
            peer_node_id,
            repo_fingerprint=repo_fingerprint,
            mode=mode,
            pair_id=pair_id,
        ))

    def list(
        self,
        *,
        project_id: str | None = None,
        peer_node_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List configured workspace Merkle sync pairs.

        ``refused_files`` of a pair maps each file that one of its computers
        cannot hold to the reason; ``status`` is then ``incomplete``.
        """
        return self._loop.call(self._inner.list(project_id=project_id, peer_node_id=peer_node_id))

    def reconcile(self, pair_id: str) -> dict[str, Any]:
        """Trigger bidirectional 3-way Merkle reconciliation for *pair_id*."""
        return self._loop.call(self._inner.reconcile(pair_id))

    def reconcile_all(self) -> dict[str, Any]:
        """Reconcile all active workspace sync pairs with online mesh peers."""
        return self._loop.call(self._inner.reconcile_all())


class MeshTunnels(Blocking):
    """Port tunnels between computers."""

    def open(
        self,
        target_port: int,
        *,
        target_node_id: str | None = None,
        ttl_s: float = 3600.0,
        protocol: str = 'http',
    ) -> dict[str, Any]:
        """Open a signed cross-node loopback port tunnel."""
        return self._loop.call(self._inner.open(
            target_port,
            target_node_id=target_node_id,
            ttl_s=ttl_s,
            protocol=protocol,
        ))

    def list(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        """List mesh loopback port tunnels."""
        return self._loop.call(self._inner.list(active_only=active_only))

    def close(self, tunnel_id: str) -> dict[str, Any]:
        """Close an active mesh port tunnel."""
        return self._loop.call(self._inner.close(tunnel_id))


class MeshPresence(Blocking):
    """Who is looking at a conversation, and who steers it."""

    def update(
        self,
        session_id: str,
        *,
        node_id: str | None = None,
        device_name: str = '',
        active_file: str | None = None,
        active_pty_id: str | None = None,
        follow_mode: bool = False,
        cursor_line: int | None = None,
    ) -> dict[str, Any]:
        """Publish local device presence and viewport state for *session_id*."""
        return self._loop.call(self._inner.update(
            session_id,
            node_id=node_id,
            device_name=device_name,
            active_file=active_file,
            active_pty_id=active_pty_id,
            follow_mode=follow_mode,
            cursor_line=cursor_line,
        ))

    def get(self, session_id: str) -> list[dict[str, Any]]:
        """Fetch active devices following *session_id*."""
        return self._loop.call(self._inner.get(session_id))

    def lease(
        self,
        session_id: str,
        *,
        action: str = 'acquire',
        node_id: str | None = None,
        ttl_s: float = 30.0,
    ) -> dict[str, Any]:
        """Acquire or release optimistic turn-steering lease for *session_id*."""
        return self._loop.call(self._inner.lease(
            session_id,
            action=action,
            node_id=node_id,
            ttl_s=ttl_s,
        ))


class MeshCompute(Blocking):
    """Compute across paired computers: inventory, scheduling and leases."""

    def get_inventory(self, *, include_stale: bool = False) -> list[dict[str, Any]]:
        """List paired compute nodes, hardware telemetry, active leases & effective capacity."""
        return self._loop.call(self._inner.get_inventory(include_stale=include_stale))

    def schedule(
        self,
        placement: dict[str, Any],
        *,
        job_id: str | None = None,
        workspace_id: str = 'default',
        reserve: bool = True,
    ) -> dict[str, Any]:
        """Evaluate hardware constraints across mesh nodes and optionally reserve a lease."""
        return self._loop.call(self._inner.schedule(
            placement,
            job_id=job_id,
            workspace_id=workspace_id,
            reserve=reserve,
        ))

    def heartbeat(self, lease_id: str, *, ttl_s: float = 300.0) -> dict[str, Any]:
        """Extend the TTL of an active mesh compute lease."""
        return self._loop.call(self._inner.heartbeat(lease_id, ttl_s=ttl_s))

    def release(self, lease_id: str, *, reason: str = 'released') -> dict[str, Any]:
        """Release an active mesh compute lease."""
        return self._loop.call(self._inner.release(lease_id, reason=reason))

    def list_leases(
        self,
        *,
        node_id: str | None = None,
        status: str | None = 'active',
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List mesh compute leases filtered optionally by node, status, or workspace."""
        return self._loop.call(self._inner.list_leases(
            node_id=node_id,
            status=status,
            workspace_id=workspace_id,
        ))

    def push_telemetry(self, telemetry: dict[str, Any]) -> dict[str, Any]:
        """Push hardware/GPU telemetry snapshot or trigger local probe on the daemon."""
        return self._loop.call(self._inner.push_telemetry(telemetry))


class MeshRelays(Blocking):
    """Relays that reach computers behind NAT."""

    def list(self) -> dict[str, Any]:
        """List registered mesh relay servers and connected peer tunnels."""
        return self._loop.call(self._inner.list())

    def register(
        self,
        relay_url: str,
        *,
        relay_id: str | None = None,
        pubkey_b64: str = '',
        region: str = 'default',
        rtt_ms: float = 0.0,
        active: bool = True,
    ) -> dict[str, Any]:
        """Register or update a mesh relay server endpoint."""
        return self._loop.call(self._inner.register(
            relay_url,
            relay_id=relay_id,
            pubkey_b64=pubkey_b64,
            region=region,
            rtt_ms=rtt_ms,
            active=active,
        ))


class MeshInference(Blocking):
    """Model servers on paired computers."""

    def list_nodes(self) -> list[dict[str, Any]]:
        """List eligible zero-cost peer GPU local-LLM inference nodes."""
        return self._loop.call(self._inner.list_nodes())

    def sync(
        self,
        *,
        scope_type: str = 'workspace',
        scope_id: str = 'default',
        priority: int = 10,
    ) -> dict[str, Any]:
        """Sync healthy mesh GPU local-LLM endpoints into TenantProviderPoolStore."""
        return self._loop.call(self._inner.sync(
            scope_type=scope_type,
            scope_id=scope_id,
            priority=priority,
        ))


class Mesh(Blocking):
    """The mesh of paired computers."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.peers = MeshPeers(loop, inner.peers)
        self.nodes = MeshNodes(loop, inner.nodes)
        self.handoffs = MeshHandoffs(loop, inner.handoffs)
        self.pty = MeshTerminals(loop, inner.pty)
        self.sync_pairs = MeshSyncPairs(loop, inner.sync_pairs)
        self.tunnels = MeshTunnels(loop, inner.tunnels)
        self.presence = MeshPresence(loop, inner.presence)
        self.compute = MeshCompute(loop, inner.compute)
        self.relays = MeshRelays(loop, inner.relays)
        self.inference = MeshInference(loop, inner.inference)

    def get_status(self) -> dict[str, Any]:
        """Retrieve local node identity, mesh topology & outbox status."""
        return self._loop.call(self._inner.get_status())

    def create_pairing(
        self,
        *,
        label: str | None = None,
        permissions: list[str] | tuple[str, ...] | None = None,
        auto_mesh: bool = True,
    ) -> dict[str, Any]:
        """Mint a single-use mutual pairing code & multi-route link for another computer."""
        return self._loop.call(self._inner.create_pairing(
            label=label,
            permissions=permissions,
            auto_mesh=auto_mesh,
        ))

    def join(
        self,
        remote_url: str,
        code: str | None = None,
        *,
        local_routes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Symmetrically pair with another computer and transitively join its N-node mesh."""
        return self._loop.call(self._inner.join(remote_url, code, local_routes=local_routes))

    def list_projects(self, *, include_offline: bool = True) -> list[dict[str, Any]]:
        """List unified projects across all paired computers."""
        return self._loop.call(self._inner.list_projects(include_offline=include_offline))

    def list_sessions(
        self,
        *,
        mesh_project_id: str | None = None,
        include_offline: bool = True,
    ) -> list[dict[str, Any]]:
        """List unified conversations across all paired computers."""
        return self._loop.call(self._inner.list_sessions(
            mesh_project_id=mesh_project_id,
            include_offline=include_offline,
        ))

    def send_message(
        self,
        session_id: str,
        content: str,
        *,
        target_node_id: str | None = None,
        mesh_project_id: str | None = None,
        client_msg_id: str | None = None,
        queue_if_offline: bool = True,
    ) -> dict[str, Any]:
        """Send an idempotent message from any computer to any session in the mesh."""
        return self._loop.call(self._inner.send_message(
            session_id,
            content,
            target_node_id=target_node_id,
            mesh_project_id=mesh_project_id,
            client_msg_id=client_msg_id,
            queue_if_offline=queue_if_offline,
        ))

    def put_state(self, namespace: str, key: str, value: Any) -> dict[str, Any]:
        """Write an LWW-CRDT shared state entry replicated across the mesh."""
        return self._loop.call(self._inner.put_state(namespace, key, value))

    def search(self, query: str, *, limit: int = 20) -> dict[str, Any]:
        """Search unified projects, sessions & shared memory across all paired computers."""
        return self._loop.call(self._inner.search(query, limit=limit))

    def push_clipboard(
        self,
        text: str,
        *,
        workspace_id: str = 'default',
        mime_type: str = 'text/plain',
    ) -> dict[str, Any]:
        """Broadcast DLP-scrubbed universal clipboard content across paired devices."""
        return self._loop.call(self._inner.push_clipboard(
            text,
            workspace_id=workspace_id,
            mime_type=mime_type,
        ))

    def uri_op(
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
        return self._loop.call(self._inner.uri_op(
            uri,
            action=action,
            content=content,
            pattern=pattern,
            command=command,
            timeout_s=timeout_s,
        ))


class CascadeRouting(Blocking):
    """Cascade routing: a cheap model first, a stronger one when needed."""

    def get_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """The workspace's cascade routing policy."""
        return self._loop.call(self._inner.get_policy(workspace_id=workspace_id))

    def set_policy(
        self,
        *,
        workspace_id: str = 'default',
        enabled: bool = True,
        algorithm: str = 'linucb',
        alpha: float = 1.0,
        cost_weight: float = 0.35,
        latency_weight: float = 0.15,
        escalation_confidence_threshold: float = 0.65,
        max_cascades: int = 2,
        prefer_mesh_gpu: bool = True,
        tiers: list[dict[str, Any]] | None = None,
        frontier_baseline_model: str = '',
        frontier_baseline_cost_per_1k: float = 0.015,
    ) -> dict[str, Any]:
        """Set the workspace's cascade routing policy: the models to try in order and how the bandit picks."""
        return self._loop.call(self._inner.set_policy(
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
        ))

    def delete_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Remove the workspace's cascade routing policy."""
        return self._loop.call(self._inner.delete_policy(workspace_id=workspace_id))

    def get_savings(
        self,
        *,
        workspace_id: str | None = None,
        window_hours: float | None = None,
    ) -> dict[str, Any]:
        """What cascade routing saved over ``window_hours``, against always using the strongest model."""
        return self._loop.call(self._inner.get_savings(
            workspace_id=workspace_id,
            window_hours=window_hours,
        ))

    def submit_feedback(
        self,
        decision_id: str,
        *,
        quality_score: float = 1.0,
        accepted: bool | None = None,
        feedback_note: str | None = None,
        workspace_id: str = 'default',
    ) -> dict[str, Any]:
        """Tell the router how good routing decision ``decision_id``'s answer was."""
        return self._loop.call(self._inner.submit_feedback(
            decision_id,
            quality_score=quality_score,
            accepted=accepted,
            feedback_note=feedback_note,
            workspace_id=workspace_id,
        ))

    def simulate(
        self,
        prompts: list[Any],
        *,
        workspace_id: str = 'default',
        policy: dict[str, Any] | None = None,
        available_models: list[str] | None = None,
        seed: int = 42,
    ) -> dict[str, Any]:
        """Which model the cascade would pick for each of ``prompts``, without calling one."""
        return self._loop.call(self._inner.simulate(
            prompts,
            workspace_id=workspace_id,
            policy=policy,
            available_models=available_models,
            seed=seed,
        ))


class Gateway(Blocking):
    """OpenAI- and Anthropic-compatible model calls through the Worker."""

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
        return self._loop.call(self._inner.create_response(
            model,
            input_value,
            instructions=instructions,
            previous_response_id=previous_response_id,
            conversation_id=conversation_id,
        ))

    def create_message(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Call Anthropic Messages-compatible ``POST /v1/messages``."""
        return self._loop.call(self._inner.create_message(
            model,
            messages,
            system=system,
            conversation_id=conversation_id,
        ))


class Routing(Blocking):
    """How model calls are routed between models."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.cascade = CascadeRouting(loop, inner.cascade)

    def get_model_health(self) -> list[dict[str, Any]]:
        """Return live EWMA model router latency/error/cooldown stats."""
        return self._loop.call(self._inner.get_model_health())

    def get_health(self) -> dict[str, Any]:
        """Return cross-worker adaptive model router SLA health via ``GET /api/routing/health``."""
        return self._loop.call(self._inner.get_health())

    def get_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """The workspace's routing policy: fallback chains, hedged models and shadow models."""
        return self._loop.call(self._inner.get_policy(workspace_id=workspace_id))

    def set_policy(
        self,
        *,
        workspace_id: str = 'default',
        fallback_chains: dict[str, list[str]] | None = None,
        hedged_models: dict[str, dict[str, Any]] | None = None,
        shadow_mirrors: dict[str, dict[str, Any]] | None = None,
        soft_budget_ratio: float = 0.8,
        downgrade_model_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Set the workspace's routing policy."""
        return self._loop.call(self._inner.set_policy(
            workspace_id=workspace_id,
            fallback_chains=fallback_chains,
            hedged_models=hedged_models,
            shadow_mirrors=shadow_mirrors,
            soft_budget_ratio=soft_budget_ratio,
            downgrade_model_map=downgrade_model_map,
        ))

    def delete_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Remove the workspace's routing policy."""
        return self._loop.call(self._inner.delete_policy(workspace_id=workspace_id))

    def get_shadow_summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """How shadow models compared with the models that answered."""
        return self._loop.call(self._inner.get_shadow_summary(workspace_id=workspace_id))

    def get_cache_stats(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Hit and miss counts of the routing response cache."""
        return self._loop.call(self._inner.get_cache_stats(workspace_id=workspace_id))

    def invalidate_cache(self, *, workspace_id: str = 'default') -> dict[str, Any]:
        """Empty the workspace's routing response cache."""
        return self._loop.call(self._inner.invalidate_cache(workspace_id=workspace_id))


class ProviderPools(Blocking):
    """Pools of provider deployments one model name spreads over."""

    def list(
        self,
        *,
        scope_type: str | None = None,
        scope_id: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Provider deployments, filtered by scope and provider."""
        return self._loop.call(self._inner.list(
            scope_type=scope_type,
            scope_id=scope_id,
            provider=provider,
        ))

    def add_deployment(
        self,
        *,
        scope_type: str = 'workspace',
        scope_id: str,
        provider: str,
        api_key: str | None = None,
        secret_name: str | None = None,
        deployment_id: str | None = None,
        label: str = '',
        base_url: str = '',
        region: str = '',
        model_alias: str = '',
        headers: dict[str, str] | None = None,
        weight: int = 100,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        billing_mode: str = 'byok',
        markup_bps: int = 0,
        priority: int = 100,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Add a provider deployment (its key or a named secret) to a scope's pool."""
        return self._loop.call(self._inner.add_deployment(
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
        ))

    def update_deployment(self, deployment_id: str, **fields: Any) -> dict[str, Any]:
        """Change fields of deployment ``deployment_id``."""
        return self._loop.call(self._inner.update_deployment(deployment_id, **fields))

    def delete_deployment(
        self,
        deployment_id: str,
        *,
        delete_secret: bool = False,
    ) -> dict[str, Any]:
        """Remove deployment ``deployment_id``, and its stored secret with ``delete_secret``."""
        return self._loop.call(self._inner.delete_deployment(
            deployment_id,
            delete_secret=delete_secret,
        ))

    def set_policy(
        self,
        scope_type: str,
        scope_id: str,
        provider: str = '*',
        *,
        byok_only: bool = False,
    ) -> dict[str, Any]:
        """Set a scope's pool policy for ``provider``; ``byok_only`` allows only the scope's own keys."""
        return self._loop.call(self._inner.set_policy(
            scope_type,
            scope_id,
            provider,
            byok_only=byok_only,
        ))

    def test_deployment(self, deployment_id: str) -> dict[str, Any]:
        """Make a test call through deployment ``deployment_id``."""
        return self._loop.call(self._inner.test_deployment(deployment_id))


class Traces(Blocking):
    """Traces of model and tool calls."""

    def query(
        self,
        *,
        workspace_id: str | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Query persisted trace analytics records and latency/cost summary."""
        return self._loop.call(self._inner.query(
            workspace_id=workspace_id,
            model=model,
            prompt_version=prompt_version,
            status=status,
            limit=limit,
        ))

    def get(self, trace_id: str) -> dict[str, Any]:
        """Fetch one trace record with its tool spans."""
        return self._loop.call(self._inner.get(trace_id))

    def replay(
        self,
        trace_id: str,
        *,
        model: str | None = None,
        prompt_name: str | None = None,
        prompt_version: int | None = None,
        dry_run: bool = True,
        override_prompt: str | None = None,
    ) -> dict[str, Any]:
        """Run trace ``trace_id``'s model call again, with another model or prompt version."""
        return self._loop.call(self._inner.replay(
            trace_id,
            model=model,
            prompt_name=prompt_name,
            prompt_version=prompt_version,
            dry_run=dry_run,
            override_prompt=override_prompt,
        ))

    def get_tree(self, trace_id: str) -> dict[str, Any]:
        """Trace ``trace_id`` as a tree of spans."""
        return self._loop.call(self._inner.get_tree(trace_id))

    def add_feedback(
        self,
        trace_id: str,
        *,
        rating: str,
        score: float | None = None,
        comment: str = '',
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Rate trace ``trace_id``."""
        return self._loop.call(self._inner.add_feedback(
            trace_id,
            rating=rating,
            score=score,
            comment=comment,
            tags=tags,
        ))

    def list_failure_clusters(
        self,
        *,
        workspace_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Failed traces grouped by what went wrong."""
        return self._loop.call(self._inner.list_failure_clusters(
            workspace_id=workspace_id,
            limit=limit,
        ))


class Prompts(Blocking):
    """Registered prompts, their templates and rollouts."""

    def list(self, *, name: str | None = None, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List registered versioned prompts."""
        return self._loop.call(self._inner.list(name=name, workspace_id=workspace_id))

    def register(
        self,
        name: str,
        version: str,
        template: str,
        *,
        workspace_id: str = 'default',
    ) -> dict[str, Any]:
        """Register a versioned prompt template for A/B trace attribution."""
        return self._loop.call(self._inner.register(
            name,
            version,
            template,
            workspace_id=workspace_id,
        ))

    def compare(
        self,
        baseline: str,
        candidate: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Compare trace latency, cost, TTFT, cache hit rate, and eval scores for two prompt versions."""
        return self._loop.call(self._inner.compare(baseline, candidate, workspace_id=workspace_id))

    def set_rollout(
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
        return self._loop.call(self._inner.set_rollout(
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
        ))

    def get_rollout(self, prompt_name: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Retrieve prompt canary rollout configuration and live stats."""
        return self._loop.call(self._inner.get_rollout(prompt_name, workspace_id=workspace_id))

    def resolve(
        self,
        prompt_name: str,
        *,
        sticky_key: str | None = None,
        default_version: int = 1,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve baseline vs. canary version for a prompt deterministically."""
        return self._loop.call(self._inner.resolve(
            prompt_name,
            sticky_key=sticky_key,
            default_version=default_version,
            workspace_id=workspace_id,
        ))

    def evaluate_rollout(
        self,
        prompt_name: str,
        *,
        version: int | None = None,
        ok: bool | None = None,
        latency_ms: float | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Record an optional prompt outcome and evaluate canary SLA thresholds."""
        return self._loop.call(self._inner.evaluate_rollout(
            prompt_name,
            version=version,
            ok=ok,
            latency_ms=latency_ms,
            workspace_id=workspace_id,
        ))

    def put_template(
        self,
        prompt_name: str,
        version: int,
        template_body: str,
        *,
        workspace_id: str = 'default',
        mode: str = 'append',
    ) -> dict[str, Any]:
        """Store ``template_body`` as version ``version`` of prompt ``prompt_name``."""
        return self._loop.call(self._inner.put_template(
            prompt_name,
            version,
            template_body,
            workspace_id=workspace_id,
            mode=mode,
        ))

    def get_template(
        self,
        prompt_name: str,
        version: int,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Version ``version`` of prompt ``prompt_name``'s template."""
        return self._loop.call(self._inner.get_template(
            prompt_name,
            version,
            workspace_id=workspace_id,
        ))


class SandboxWarmPool(Blocking):
    """Sandboxes kept started for quick use."""

    def get_status(self) -> dict[str, Any]:
        """How many sandboxes the warm pool holds started, per profile."""
        return self._loop.call(self._inner.get_status())

    def configure(self, *, profile: str, **kwargs: Any) -> dict[str, Any]:
        """Set how many sandboxes of ``profile`` the warm pool keeps started."""
        return self._loop.call(self._inner.configure(profile=profile, **kwargs))


class SandboxVolumes(Blocking):
    """Volumes sandboxes mount."""

    def create(
        self,
        name: str,
        *,
        region: str | None = None,
        max_size_mb: int = 1024,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a persistent named sandbox volume."""
        return self._loop.call(self._inner.create(
            name,
            region=region,
            max_size_mb=max_size_mb,
            metadata=metadata,
        ))

    def list(self, *, workspace_id: str | None = None, org_id: str | None = None) -> list[dict[str, Any]]:
        """List persistent sandbox volumes visible to the caller."""
        return self._loop.call(self._inner.list(workspace_id=workspace_id, org_id=org_id))

    def delete(self, volume_id: str, *, force: bool = False) -> dict[str, Any]:
        """Delete a persistent sandbox volume."""
        return self._loop.call(self._inner.delete(volume_id, force=force))

    def snapshot(self, volume_id: str, *, label: str = '') -> dict[str, Any]:
        """Create a point-in-time tar.gz snapshot of a sandbox volume."""
        return self._loop.call(self._inner.snapshot(volume_id, label=label))


class SandboxImages(Blocking):
    """Images sandboxes start from."""

    def build(
        self,
        name: str,
        spec: dict[str, Any],
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Build or reuse a content-addressed declarative sandbox environment image."""
        return self._loop.call(self._inner.build(name, spec, workspace_id=workspace_id))

    def list(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List content-addressed sandbox environment images visible to the caller."""
        return self._loop.call(self._inner.list(limit=limit))

    def get(self, image_id: str) -> dict[str, Any]:
        """Fetch a content-addressed sandbox environment image by ID."""
        return self._loop.call(self._inner.get(image_id))

    def delete(self, image_id: str) -> dict[str, Any]:
        """Delete a sandbox environment image by ID."""
        return self._loop.call(self._inner.delete(image_id))


class Sandboxes(Blocking):
    """Sandboxes: isolated machines that run code."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        super().__init__(loop, inner)
        self.warm_pool = SandboxWarmPool(loop, inner.warm_pool)
        self.volumes = SandboxVolumes(loop, inner.volumes)
        self.images = SandboxImages(loop, inner.images)

    def create(
        self,
        *,
        driver: str = 'local_cow',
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
        return self._loop.call(self._inner.create(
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
        ))

    def list(self, *, status: str | None = None, limit: int = 100) -> dict[str, Any]:
        """List managed sandboxes via ``GET /api/sandboxes``."""
        return self._loop.call(self._inner.list(status=status, limit=limit))

    def get(self, sandbox_id: str) -> dict[str, Any]:
        """Retrieve sandbox metadata via ``GET /api/sandboxes/{sandbox_id}``."""
        return self._loop.call(self._inner.get(sandbox_id))

    def exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        timeout_s: float = 30.0,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Execute a command inside a sandbox via ``POST /api/sandboxes/{sandbox_id}/exec``."""
        return self._loop.call(self._inner.exec(sandbox_id, command, timeout_s=timeout_s, cwd=cwd))

    def snapshot(self, sandbox_id: str, *, label: str | None = None) -> dict[str, Any]:
        """Create a CoW snapshot of a sandbox via ``POST /api/sandboxes/{sandbox_id}/snapshot``."""
        return self._loop.call(self._inner.snapshot(sandbox_id, label=label))

    def fork(self, sandbox_id: str, *, snapshot_id: str | None = None) -> dict[str, Any]:
        """Fork a sandbox from current state or snapshot via ``POST /api/sandboxes/{sandbox_id}/fork``."""
        return self._loop.call(self._inner.fork(sandbox_id, snapshot_id=snapshot_id))

    def list_snapshots(self, sandbox_id: str) -> dict[str, Any]:
        """List CoW snapshots for a sandbox via ``GET /api/sandboxes/{sandbox_id}/snapshots``."""
        return self._loop.call(self._inner.list_snapshots(sandbox_id))

    def check_egress(
        self,
        sandbox_id: str,
        host: str,
        *,
        port: int = 443,
        resolved_ips: list[str] | None = None,
    ) -> dict[str, Any]:
        """Evaluate outbound egress policy for a sandbox via ``POST /api/sandboxes/{sandbox_id}/egress-check``."""
        return self._loop.call(self._inner.check_egress(
            sandbox_id,
            host,
            port=port,
            resolved_ips=resolved_ips,
        ))

    def delete(self, sandbox_id: str) -> dict[str, Any]:
        """Delete a sandbox via ``DELETE /api/sandboxes/{sandbox_id}``."""
        return self._loop.call(self._inner.delete(sandbox_id))

    def write_file(self, sandbox_id: str, path: str, content: str) -> dict[str, Any]:
        """Write ``content`` to ``path`` in sandbox ``sandbox_id``."""
        return self._loop.call(self._inner.write_file(sandbox_id, path, content))

    def read_file(self, sandbox_id: str, path: str) -> dict[str, Any]:
        """The content of ``path`` in sandbox ``sandbox_id``."""
        return self._loop.call(self._inner.read_file(sandbox_id, path))

    def list_files(self, sandbox_id: str, *, path: str = '.') -> dict[str, Any]:
        """The entries of folder ``path`` in sandbox ``sandbox_id``."""
        return self._loop.call(self._inner.list_files(sandbox_id, path=path))

    def expose_port(
        self,
        sandbox_id: str,
        port: int,
        *,
        ttl_s: float = 3600.0,
        target_host: str = '127.0.0.1',
        target_port: int | None = None,
        label: str = '',
    ) -> dict[str, Any]:
        """Expose a sandbox loopback port and return a signed preview token."""
        return self._loop.call(self._inner.expose_port(
            sandbox_id,
            port,
            ttl_s=ttl_s,
            target_host=target_host,
            target_port=target_port,
            label=label,
        ))

    def list_ports(self, sandbox_id: str) -> list[dict[str, Any]]:
        """List active exposed preview ports for a sandbox."""
        return self._loop.call(self._inner.list_ports(sandbox_id))

    def revoke_port(self, sandbox_id: str, port: int) -> dict[str, Any]:
        """Revoke an exposed preview port and invalidate its preview tokens."""
        return self._loop.call(self._inner.revoke_port(sandbox_id, port))

    def hibernate(
        self,
        sandbox_id: str,
        *,
        execution_id: str | None = None,
        step_index: int | None = None,
        env_state: dict[str, Any] | None = None,
        process_manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hibernate a running sandbox capturing RAM, env, process & CoW FS checkpoint."""
        return self._loop.call(self._inner.hibernate(
            sandbox_id,
            execution_id=execution_id,
            step_index=step_index,
            env_state=env_state,
            process_manifest=process_manifest,
        ))

    def resume(self, sandbox_id: str, *, checkpoint_id: str | None = None) -> dict[str, Any]:
        """Wake a hibernated sandbox restoring its memory & filesystem checkpoint."""
        return self._loop.call(self._inner.resume(sandbox_id, checkpoint_id=checkpoint_id))

    def list_checkpoints(self, sandbox_id: str) -> list[dict[str, Any]]:
        """List durable memory checkpoints captured for *sandbox_id*."""
        return self._loop.call(self._inner.list_checkpoints(sandbox_id))

    def fork_live(self, sandbox_id: str, *, checkpoint_id: str | None = None) -> dict[str, Any]:
        """Fork a sandbox from a live memory+FS checkpoint preserving env & process state."""
        return self._loop.call(self._inner.fork_live(sandbox_id, checkpoint_id=checkpoint_id))


class BlockingNamespaces:
    """The resource namespaces of :class:`OpenProgram`, one attribute each."""

    executions: Executions
    """Durable executions: their events, trajectories, signals and forks."""
    workflows: Workflows
    """Registered durable workflows."""
    evals: Evals
    """Evaluations over execution trajectories."""
    team: Team
    """A project's team messages."""
    collaborators: Collaborators
    """The people a conversation is shared with."""
    steering: Steering
    """Who steers a shared conversation."""
    approvals: Approvals
    """Approvals waiting for a decision, and quorums over them."""
    visual_sessions: VisualSessions
    """Browser and desktop sessions an Agent drives and a person can take over."""
    api_keys: APIKeys
    """API keys of the Worker."""
    audit: Audit
    """The tamper-evident audit log."""
    usage: Usage
    """Token and cost usage, invoices and chargeback."""
    orgs: Orgs
    """Organizations and their single sign-on."""
    workspaces: Workspaces
    """Workspaces of an organization."""
    secrets: Secrets
    """Secrets kept for tools and integrations."""
    quotas: Quotas
    """Per-tenant usage quotas."""
    policies: Policies
    """Access policies and their evaluation."""
    compliance: Compliance
    """Compliance evidence and retention locks."""
    taint: Taint
    """Data-flow taint of conversations, and the policy over it."""
    system: System
    """The Worker itself: configuration, event catalog and probes."""
    workers: Workers
    """The Worker processes of a cluster."""
    processes: Processes
    """Processes the Worker runs for tools."""
    gateway: Gateway
    """OpenAI- and Anthropic-compatible model calls through the Worker."""
    routing: Routing
    """How model calls are routed between models."""
    provider_pools: ProviderPools
    """Pools of provider deployments one model name spreads over."""
    traces: Traces
    """Traces of model and tool calls."""
    prompts: Prompts
    """Registered prompts, their templates and rollouts."""
    webhooks: Webhooks
    """Outbound webhook subscriptions."""
    triggers: Triggers
    """Triggers that start runs on events."""
    a2a: A2A
    """Agent-to-Agent (A2A) protocol: this Worker's agent and remote ones."""
    mcp: MCP
    """MCP elicitations waiting for an answer."""
    watchdog_runs: WatchdogRuns
    """Pull-request watchdog runs."""
    forge: Forge
    """Code forge integrations (GitHub, GitLab, Linear)."""
    files: Files
    """Uploaded files."""
    batches: Batches
    """Batches of model requests."""
    swarms: Swarms
    """Swarms of Agents working on one goal."""
    memories: Memories
    """Long-term memories and their graph."""
    playbooks: Playbooks
    """Playbooks distilled from successful runs."""
    code: Code
    """Search over indexed code."""
    sandboxes: Sandboxes
    """Sandboxes: isolated machines that run code."""
    mesh: Mesh
    """The mesh of paired computers."""
    events: Events
    """The Worker's event stream."""

    def _attach_resources(self) -> None:
        self.executions = Executions(self._loop, self._client.executions)
        self.workflows = Workflows(self._loop, self._client.workflows)
        self.evals = Evals(self._loop, self._client.evals)
        self.team = Team(self._loop, self._client.team)
        self.collaborators = Collaborators(self._loop, self._client.collaborators)
        self.steering = Steering(self._loop, self._client.steering)
        self.approvals = Approvals(self._loop, self._client.approvals)
        self.visual_sessions = VisualSessions(self._loop, self._client.visual_sessions)
        self.api_keys = APIKeys(self._loop, self._client.api_keys)
        self.audit = Audit(self._loop, self._client.audit)
        self.usage = Usage(self._loop, self._client.usage)
        self.orgs = Orgs(self._loop, self._client.orgs)
        self.workspaces = Workspaces(self._loop, self._client.workspaces)
        self.secrets = Secrets(self._loop, self._client.secrets)
        self.quotas = Quotas(self._loop, self._client.quotas)
        self.policies = Policies(self._loop, self._client.policies)
        self.compliance = Compliance(self._loop, self._client.compliance)
        self.taint = Taint(self._loop, self._client.taint)
        self.system = System(self._loop, self._client.system)
        self.workers = Workers(self._loop, self._client.workers)
        self.processes = Processes(self._loop, self._client.processes)
        self.gateway = Gateway(self._loop, self._client.gateway)
        self.routing = Routing(self._loop, self._client.routing)
        self.provider_pools = ProviderPools(self._loop, self._client.provider_pools)
        self.traces = Traces(self._loop, self._client.traces)
        self.prompts = Prompts(self._loop, self._client.prompts)
        self.webhooks = Webhooks(self._loop, self._client.webhooks)
        self.triggers = Triggers(self._loop, self._client.triggers)
        self.a2a = A2A(self._loop, self._client.a2a)
        self.mcp = MCP(self._loop, self._client.mcp)
        self.watchdog_runs = WatchdogRuns(self._loop, self._client.watchdog_runs)
        self.forge = Forge(self._loop, self._client.forge)
        self.files = Files(self._loop, self._client.files)
        self.batches = Batches(self._loop, self._client.batches)
        self.swarms = Swarms(self._loop, self._client.swarms)
        self.memories = Memories(self._loop, self._client.memories)
        self.playbooks = Playbooks(self._loop, self._client.playbooks)
        self.code = Code(self._loop, self._client.code)
        self.sandboxes = Sandboxes(self._loop, self._client.sandboxes)
        self.mesh = Mesh(self._loop, self._client.mesh)
        self.events = Events(self._loop, self._client.events)


__all__ = [
    "A2A",
    "APIKeys",
    "Approvals",
    "Audit",
    "Batches",
    "BlockingNamespaces",
    "CascadeRouting",
    "Code",
    "Collaborators",
    "Compliance",
    "EvalRuns",
    "EvalSimulations",
    "EvalSuites",
    "Evals",
    "Events",
    "Executions",
    "Files",
    "Forge",
    "ForgeInstallations",
    "ForgePullRequests",
    "Gateway",
    "Guardrails",
    "MCP",
    "MCPPins",
    "Memories",
    "Mesh",
    "MeshCompute",
    "MeshHandoffs",
    "MeshInference",
    "MeshNodes",
    "MeshPeers",
    "MeshPresence",
    "MeshRelays",
    "MeshSyncPairs",
    "MeshTerminals",
    "MeshTunnels",
    "Orgs",
    "Playbooks",
    "Policies",
    "Processes",
    "PromptOptimizations",
    "Prompts",
    "ProviderPools",
    "Quotas",
    "Routing",
    "SandboxImages",
    "SandboxVolumes",
    "SandboxWarmPool",
    "Sandboxes",
    "Secrets",
    "SpeculativeSearches",
    "Steering",
    "Swarms",
    "System",
    "Taint",
    "Team",
    "TestImpact",
    "Traces",
    "TriggerDeadLetters",
    "Triggers",
    "Usage",
    "VisualSessions",
    "WatchdogRuns",
    "WebhookDeadLetters",
    "Webhooks",
    "Workers",
    "WorkflowDeadLetters",
    "WorkflowRuns",
    "Workflows",
    "Workspaces",
]
