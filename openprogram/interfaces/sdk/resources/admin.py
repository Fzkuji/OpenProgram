"""Administration: keys, audit, usage, organizations, secrets, quotas, policies and the Worker itself."""
from __future__ import annotations

from typing import Any

from openprogram.interfaces.sdk.errors import RequestError
from openprogram.interfaces.sdk.resources._base import Resource, _quote


class AsyncAPIKeys(Resource):
    """API keys of the Worker."""

    async def create(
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
        connection = await self._connected()
        body: dict[str, Any] = {
            "name": name,
            "role": role,
            "workspace_id": workspace_id,
        }
        if scopes is not None:
            body["scopes"] = list(scopes)
        if org_id is not None:
            body["org_id"] = org_id
        if principal_id is not None:
            body["principal_id"] = principal_id
        eff_ttl = ttl_seconds if ttl_seconds is not None else expires_in_seconds
        if eff_ttl is not None:
            body["ttl_seconds"] = eff_ttl
        res = await connection.http("POST", "/api/auth/keys", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List non-secret API key metadata records."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?workspace_id={urllib.parse.quote(workspace_id, safe='')}" if workspace_id else ""
        res = await connection.http("GET", f"/api/auth/keys{qs}")
        return list(res.get("keys") or ()) if isinstance(res, dict) else []

    async def revoke(self, key_id: str) -> dict[str, Any]:
        """Revoke an API key by ``key_id``."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(key_id, safe="")
        res = await connection.http("DELETE", f"/api/auth/keys/{encoded}")
        return res if isinstance(res, dict) else {}

    async def rotate(
        self,
        key_id: str,
        *,
        grace_seconds: float = 3600.0,
        ttl_seconds: float | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Issue a new secret for API key ``key_id``; the old one keeps working for ``grace_seconds``."""
        body: dict[str, Any] = {"grace_seconds": float(grace_seconds)}
        if ttl_seconds is not None:
            body["ttl_seconds"] = float(ttl_seconds)
        if name is not None:
            body["name"] = name
        connection = await self._connected()
        res = await connection.http("POST", f"/api/auth/keys/{_quote(key_id)}/rotate", body=body)
        return res if isinstance(res, dict) else {}


class AsyncAudit(Resource):
    """The tamper-evident audit log."""

    async def list_events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List tamper-evident hash-chained audit events."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/audit/events?limit={max(1, int(limit))}")
        return list(res.get("events") or ()) if isinstance(res, dict) else []

    async def verify_chain(self) -> dict[str, Any]:
        """Verify cryptographic integrity of the audit hash chain."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/audit/verify")
        return res if isinstance(res, dict) else {}

    async def export(self, *, fmt: str = "jsonl", limit: int = 1000) -> Any:
        """Export hash-chained audit entries as JSONL/CSV text (or JSON envelope)."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?format={urllib.parse.quote(fmt, safe='')}&limit={max(1, int(limit))}"
        return await connection.http("GET", f"/api/audit/export{qs}")


class AsyncUsage(Resource):
    """Token and cost usage, invoices and chargeback."""

    async def list_workspaces(self, *, since: float | None = None) -> dict[str, Any]:
        """Get token/cost usage aggregated by workspace/tenant/principal."""
        connection = await self._connected()
        qs = f"?since={float(since)}" if since is not None else ""
        res = await connection.http("GET", f"/api/usage/workspaces{qs}")
        return res if isinstance(res, dict) else {}

    async def export(self, *, fmt: str = "ndjson", since: float | None = None) -> Any:
        """Export usage billing events in CSV or NDJSON format."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?format={urllib.parse.quote(fmt, safe='')}"
        if since is not None:
            qs += f"&since={float(since)}"
        return await connection.http("GET", f"/api/usage/export{qs}")

    async def get_cache_health(
        self,
        *,
        since: float | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch prompt prefix-cache efficiency and break causes."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {}
        if since is not None:
            qs["since"] = str(since)
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        res = await connection.http("GET", f"/api/usage/cache-health{suffix}")
        return res if isinstance(res, dict) else {}

    async def list_invoices(
        self,
        *,
        workspace_id: str | None = None,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Fetch workspace itemized usage invoice reconciliation."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {}
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        if period_start is not None:
            qs["period_start"] = str(period_start)
        if period_end is not None:
            qs["period_end"] = str(period_end)
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        res = await connection.http("GET", f"/api/usage/invoices{suffix}")
        return res if isinstance(res, dict) else {}

    async def reconcile_invoice(
        self,
        workspace_id: str,
        *,
        period_start: float | None = None,
        period_end: float | None = None,
    ) -> dict[str, Any]:
        """Reconcile itemized billing invoice for ``workspace_id``."""
        connection = await self._connected()
        body: dict[str, Any] = {"workspace_id": workspace_id}
        if period_start is not None:
            body["period_start"] = float(period_start)
        if period_end is not None:
            body["period_end"] = float(period_end)
        res = await connection.http("POST", "/api/usage/invoices/reconcile", body=body)
        return res if isinstance(res, dict) else {}

    async def get_chargeback(
        self,
        *,
        group_by: str = "workspace",
        since: float | None = None,
        until: float | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any]:
        """Cost grouped by ``group_by`` (workspace, user, model, ...) over ``since``..``until``, for chargeback."""
        params = [f"group_by={_quote(group_by)}"]
        if since is not None:
            params.append(f"since={float(since)}")
        if until is not None:
            params.append(f"until={float(until)}")
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        if org_id is not None:
            params.append(f"org_id={_quote(org_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/usage/chargeback?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}


class AsyncOrgs(Resource):
    """Organizations and their single sign-on."""

    async def list(self) -> list[dict[str, Any]]:
        """List organizations visible to the authenticated actor."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/orgs")
        return list(res.get("orgs") or []) if isinstance(res, dict) else []

    async def create(
        self,
        org_id: str,
        name: str,
        *,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create an organization."""
        connection = await self._connected()
        body: dict[str, Any] = {"org_id": org_id, "name": name, "policy": dict(policy or {})}
        res = await connection.http("POST", "/api/orgs", body=body)
        return res if isinstance(res, dict) else {}

    async def set_saml(self, org_id: str, config: dict[str, Any]) -> dict[str, Any]:
        """Create or update SAML 2.0 Service Provider configuration for ``org_id``."""
        connection = await self._connected()
        res = await connection.http("PUT", f"/api/auth/saml/{_quote(org_id)}/config", body=dict(config))
        return res if isinstance(res, dict) else {}

    async def get_saml(self, org_id: str) -> dict[str, Any]:
        """Retrieve SAML 2.0 SP configuration for ``org_id`` (secrets redacted)."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/auth/saml/{_quote(org_id)}/config")
        return res if isinstance(res, dict) else {}


class AsyncWorkspaces(Resource):
    """Workspaces of an organization."""

    async def purge(
        self,
        workspace_id: str,
        *,
        delete_sessions: bool = True,
        anonymize_audit: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Purge or pseudonymize all data stored for a workspace."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(workspace_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/workspaces/{encoded}/purge",
            body={
                "delete_sessions": bool(delete_sessions),
                "anonymize_audit": bool(anonymize_audit),
                "dry_run": bool(dry_run),
            },
        )
        return res if isinstance(res, dict) else {}

    async def list(self, org_id: str) -> list[dict[str, Any]]:
        """List workspaces inside ``org_id``."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(org_id, safe="")
        res = await connection.http("GET", f"/api/orgs/{encoded}/workspaces")
        return list(res.get("workspaces") or []) if isinstance(res, dict) else []

    async def create(
        self,
        org_id: str,
        workspace_id: str,
        name: str,
        *,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a workspace inside an organization."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(org_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/orgs/{encoded}/workspaces",
            body={"workspace_id": workspace_id, "name": name, "policy": dict(policy or {})},
        )
        return res if isinstance(res, dict) else {}


class AsyncSecrets(Resource):
    """Secrets kept for tools and integrations."""

    async def list(self, *, scope_type: str = "workspace", scope_id: str = "default") -> list[dict[str, Any]]:
        """List encrypted runtime secret metadata (never values)."""
        import urllib.parse

        connection = await self._connected()
        qs = urllib.parse.urlencode({"scope_type": scope_type, "scope_id": scope_id})
        res = await connection.http("GET", f"/api/secrets?{qs}")
        return list(res.get("secrets") or []) if isinstance(res, dict) else []

    async def set(
        self,
        name: str,
        value: str,
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
    ) -> dict[str, Any]:
        """Store or rotate an encrypted runtime secret in the vault."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/secrets",
            body={"name": name, "value": value, "scope_type": scope_type, "scope_id": scope_id},
        )
        return res if isinstance(res, dict) else {}

    async def delete(self, name: str, *, scope_type: str = "workspace", scope_id: str = "default") -> dict[str, Any]:
        """Delete a runtime secret by scope and name."""
        import urllib.parse

        connection = await self._connected()
        est = urllib.parse.quote(scope_type, safe="")
        esi = urllib.parse.quote(scope_id, safe="")
        ename = urllib.parse.quote(name, safe="")
        res = await connection.http("DELETE", f"/api/secrets/{est}/{esi}/{ename}")
        return res if isinstance(res, dict) else {}


class AsyncQuotas(Resource):
    """Per-tenant usage quotas."""

    async def list(self, *, workspace_id: str | None = None, org_id: str | None = None) -> dict[str, Any]:
        """The quotas of a workspace or an organization (every one when neither is given)."""
        params: list[str] = []
        if workspace_id is not None:
            params.append(f"tenant_id={_quote(workspace_id)}")
        if org_id is not None:
            params.append(f"org_id={_quote(org_id)}")
        suffix = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/identity/quotas{suffix}")
        return res if isinstance(res, dict) else {}

    async def get(self, tenant_id: str) -> dict[str, Any]:
        """Tenant ``tenant_id``'s quota."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/identity/quotas/{_quote(tenant_id)}")
        return res if isinstance(res, dict) else {}

    async def set(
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
        """Set tenant ``tenant_id``'s request, token, concurrency and spend limits."""
        body: dict[str, Any] = {
            "rpm": int(rpm),
            "burst": int(burst),
            "max_concurrent": int(max_concurrent),
            "tpm": int(tpm),
            "soft_budget_ratio": float(soft_budget_ratio),
        }
        if spend_cap_usd is not None:
            body["spend_cap_usd"] = float(spend_cap_usd)
        if window_seconds is not None:
            body["window_seconds"] = float(window_seconds)
        if org_id is not None:
            body["org_id"] = org_id
        connection = await self._connected()
        res = await connection.http("PUT", f"/api/identity/quotas/{_quote(tenant_id)}", body=body)
        return res if isinstance(res, dict) else {}

    async def delete(self, tenant_id: str) -> dict[str, Any]:
        """Remove tenant ``tenant_id``'s quota; the defaults apply again."""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/identity/quotas/{_quote(tenant_id)}")
        return res if isinstance(res, dict) else {}


class AsyncPolicies(Resource):
    """Access policies and their evaluation."""

    async def list(
        self,
        *,
        workspace_id: str | None = None,
        include_global: bool = True,
    ) -> dict[str, Any]:
        """The access policies of a workspace, with the global ones unless ``include_global=False``."""
        params = [f"include_global={'true' if include_global else 'false'}"]
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/policies?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def upsert(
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
        """Create policy ``name``, or replace it: ``effect`` (allow or deny) when ``conditions`` hold."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "name": name,
            "effect": effect,
            "conditions": dict(conditions),
            "priority": int(priority),
            "enabled": bool(enabled),
        }
        if policy_id is not None:
            body["policy_id"] = policy_id
        if org_id is not None:
            body["org_id"] = org_id
        if reason is not None:
            body["reason"] = reason
        connection = await self._connected()
        res = await connection.http("POST", "/api/policies", body=body)
        return res if isinstance(res, dict) else {}

    async def evaluate(
        self,
        *,
        action: str,
        actor: dict[str, Any] | None = None,
        resource: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Whether the policies allow ``actor`` to do ``action`` on ``resource``, and which policy decided."""
        body: dict[str, Any] = {
            "action": action,
            "resource": dict(resource or {}),
            "context": dict(context or {}),
        }
        if actor is not None:
            body["actor"] = dict(actor)
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/policies/evaluate", body=body)
        return res if isinstance(res, dict) else {}

    async def delete(self, policy_id: str) -> dict[str, Any]:
        """Remove policy ``policy_id``."""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/policies/{_quote(policy_id)}")
        return res if isinstance(res, dict) else {}


class AsyncCompliance(Resource):
    """Compliance evidence and retention locks."""

    async def get_evidence(self, *, framework: str = "all", workspace_id: str | None = None) -> dict[str, Any]:
        """Build a signed SOC2/ISO27001 compliance evidence bundle."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {"framework": framework}
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        res = await connection.http("GET", f"/api/compliance/evidence?{urllib.parse.urlencode(qs)}")
        return res if isinstance(res, dict) else {}

    async def verify_evidence(self, bundle: dict[str, Any]) -> dict[str, Any]:
        """Verify cryptographic SHA-256 and HMAC signature of a compliance evidence bundle."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/compliance/evidence/verify", body=bundle)
        return res if isinstance(res, dict) else {}

    async def list_retention_locks(self) -> list[dict[str, Any]]:
        """List workspace WORM audit retention locks and legal holds."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/compliance/retention")
        return list(res.get("retention_locks") or []) if isinstance(res, dict) else []

    async def set_retention_lock(
        self,
        workspace_id: str,
        *,
        retain_until: float,
        legal_hold: bool = False,
        reason: str = "",
    ) -> dict[str, Any]:
        """Configure or extend a WORM audit retention lock on a workspace."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/compliance/retention",
            body={
                "workspace_id": workspace_id,
                "retain_until": float(retain_until),
                "legal_hold": bool(legal_hold),
                "reason": reason,
            },
        )
        return res if isinstance(res, dict) else {}


class AsyncTaint(Resource):
    """Data-flow taint of conversations, and the policy over it."""

    async def get_session(self, session_id: str) -> dict[str, Any]:
        """Fetch persisted dataflow-taint provenance summary for *session_id*."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/security/taint/sessions/{_quote(session_id)}")
        if isinstance(res, dict) and isinstance(res.get("session"), dict):
            return dict(res["session"])
        return res if isinstance(res, dict) else {}

    async def get_policy(
        self,
        *,
        scope_type: str = "workspace",
        scope_id: str = "",
    ) -> dict[str, Any]:
        """Fetch effective dataflow-taint sink policy."""
        import urllib.parse

        qs = urllib.parse.urlencode({"scope_type": scope_type, "scope_id": scope_id})
        connection = await self._connected()
        res = await connection.http("GET", f"/api/security/taint/policy?{qs}")
        return res if isinstance(res, dict) else {}

    async def set_policy(
        self,
        policy: dict[str, Any],
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
    ) -> dict[str, Any]:
        """Update workspace, org, or global dataflow-taint sink policy."""
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            "/api/security/taint/policy",
            body={"scope_type": scope_type, "scope_id": scope_id, "policy": dict(policy)},
        )
        return res if isinstance(res, dict) else {}


class AsyncSystem(Resource):
    """The Worker itself: configuration, event catalog and probes."""

    async def reload_config(self) -> dict[str, Any]:
        """Reload configuration and hot-updated limits on the server."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/system/reload", body={})
        return res if isinstance(res, dict) else {}

    async def get_event_catalog(self) -> dict[str, Any]:
        """Fetch canonical webhook/SSE JSON Schema event catalog."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/system/events/catalog")
        return res if isinstance(res, dict) else {}

    async def get_liveness(self) -> dict[str, Any]:
        """Whether the Worker process answers (the liveness probe)."""
        connection = await self._connected()
        res = await connection.http("GET", "/healthz/live")
        return res if isinstance(res, dict) else {}

    async def get_readiness(self) -> dict[str, Any]:
        """Whether the Worker is ready to take work, and what is not (the readiness probe; a not-ready answer is returned, not raised)."""
        connection = await self._connected()
        try:
            res = await connection.http("GET", "/healthz/ready")
            return res if isinstance(res, dict) else {}
        except RequestError as exc:
            if exc.status == 503 and isinstance(exc.payload, dict):
                return exc.payload
            raise


class AsyncWorkers(Resource):
    """The Worker processes of a cluster."""

    async def list(self) -> dict[str, Any]:
        """List registered backend workers and cluster queue summary."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/system/workers")
        return res if isinstance(res, dict) else {}

    async def drain(self, worker_id: str) -> dict[str, Any]:
        """Mark a backend worker node as draining."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/system/workers/{_quote(worker_id)}/drain", body={})
        return res if isinstance(res, dict) else {}


class AsyncProcesses(Resource):
    """Processes the Worker runs for tools."""

    async def resize_pty(self, process_id: str, rows: int, cols: int) -> dict[str, Any]:
        """Resize a running managed process PTY."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(process_id, safe="")
        res = await connection.http(
            "POST",
            f"/api/process/{encoded}/resize",
            body={"rows": int(rows), "cols": int(cols)},
        )
        return res if isinstance(res, dict) else {}


__all__ = ["AsyncAPIKeys", "AsyncAudit", "AsyncCompliance", "AsyncOrgs", "AsyncPolicies", "AsyncProcesses", "AsyncQuotas", "AsyncSecrets", "AsyncSystem", "AsyncTaint", "AsyncUsage", "AsyncWorkers", "AsyncWorkspaces"]
