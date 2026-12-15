"""Model calls: the compatible gateway, routing, provider pools, traces and prompts."""
from __future__ import annotations

from typing import Any

from openprogram.interfaces.sdk.resources._base import Resource, _quote


class AsyncCascadeRouting(Resource):
    """Cascade routing: a cheap model first, a stronger one when needed."""

    async def get_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """The workspace's cascade routing policy."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/cascade/policy{suffix}")
        return res if isinstance(res, dict) else {}

    async def set_policy(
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
        """Set the workspace's cascade routing policy: the models to try in order and how the bandit picks."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "enabled": bool(enabled),
            "algorithm": algorithm,
            "alpha": float(alpha),
            "cost_weight": float(cost_weight),
            "latency_weight": float(latency_weight),
            "escalation_confidence_threshold": float(escalation_confidence_threshold),
            "max_cascades": int(max_cascades),
            "prefer_mesh_gpu": bool(prefer_mesh_gpu),
            "frontier_baseline_model": frontier_baseline_model,
            "frontier_baseline_cost_per_1k": float(frontier_baseline_cost_per_1k),
        }
        if tiers is not None:
            body["tiers"] = list(tiers)
        connection = await self._connected()
        res = await connection.http("PUT", "/api/routing/cascade/policy", body=body)
        return res if isinstance(res, dict) else {}

    async def delete_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Remove the workspace's cascade routing policy."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/routing/cascade/policy{suffix}")
        return res if isinstance(res, dict) else {}

    async def get_savings(
        self,
        *,
        workspace_id: str | None = None,
        window_hours: float | None = None,
    ) -> dict[str, Any]:
        """What cascade routing saved over ``window_hours``, against always using the strongest model."""
        params: list[str] = []
        if workspace_id:
            params.append(f"workspace_id={_quote(workspace_id)}")
        if window_hours is not None:
            params.append(f"window_hours={float(window_hours)}")
        suffix = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/cascade/savings{suffix}")
        return res if isinstance(res, dict) else {}

    async def submit_feedback(
        self,
        decision_id: str,
        *,
        quality_score: float = 1.0,
        accepted: bool | None = None,
        feedback_note: str | None = None,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Tell the router how good routing decision ``decision_id``'s answer was."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "decision_id": decision_id,
            "quality_score": float(quality_score),
        }
        if accepted is not None:
            body["accepted"] = bool(accepted)
        if feedback_note is not None:
            body["feedback_note"] = feedback_note
        connection = await self._connected()
        res = await connection.http("POST", "/api/routing/cascade/feedback", body=body)
        return res if isinstance(res, dict) else {}

    async def simulate(
        self,
        prompts: list[Any],
        *,
        workspace_id: str = "default",
        policy: dict[str, Any] | None = None,
        available_models: list[str] | None = None,
        seed: int = 42,
    ) -> dict[str, Any]:
        """Which model the cascade would pick for each of ``prompts``, without calling one."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "prompts": list(prompts),
            "seed": int(seed),
        }
        if policy is not None:
            body["policy"] = dict(policy)
        if available_models is not None:
            body["available_models"] = list(available_models)
        connection = await self._connected()
        res = await connection.http("POST", "/api/routing/cascade/simulate", body=body)
        return res if isinstance(res, dict) else {}


class AsyncGateway(Resource):
    """OpenAI- and Anthropic-compatible model calls through the Worker."""

    async def create_response(
        self,
        model: str,
        input_value: Any,
        *,
        instructions: str | None = None,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Call OpenAI Responses-compatible ``POST /v1/responses``."""
        connection = await self._connected()
        body: dict[str, Any] = {"model": model, "input": input_value}
        if instructions is not None:
            body["instructions"] = instructions
        if previous_response_id is not None:
            body["previous_response_id"] = previous_response_id
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        res = await connection.http("POST", "/v1/responses", body=body)
        return res if isinstance(res, dict) else {}

    async def create_message(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        system: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        """Call Anthropic Messages-compatible ``POST /v1/messages``."""
        connection = await self._connected()
        body: dict[str, Any] = {"model": model, "messages": messages}
        if system is not None:
            body["system"] = system
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        res = await connection.http("POST", "/v1/messages", body=body)
        return res if isinstance(res, dict) else {}


class AsyncRouting(Resource):
    """How model calls are routed between models."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.cascade = AsyncCascadeRouting(client)

    async def get_model_health(self) -> list[dict[str, Any]]:
        """Return live EWMA model router latency/error/cooldown stats."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/analytics/models/health")
        return list(res.get("models") or []) if isinstance(res, dict) else []

    async def get_health(self) -> dict[str, Any]:
        """Return cross-worker adaptive model router SLA health via ``GET /api/routing/health``."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/routing/health")
        return res if isinstance(res, dict) else {}

    async def get_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """The workspace's routing policy: fallback chains, hedged models and shadow models."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/policy{suffix}")
        return res if isinstance(res, dict) else {}

    async def set_policy(
        self,
        *,
        workspace_id: str = "default",
        fallback_chains: dict[str, list[str]] | None = None,
        hedged_models: dict[str, dict[str, Any]] | None = None,
        shadow_mirrors: dict[str, dict[str, Any]] | None = None,
        soft_budget_ratio: float = 0.80,
        downgrade_model_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Set the workspace's routing policy."""
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "soft_budget_ratio": float(soft_budget_ratio),
        }
        if fallback_chains is not None:
            body["fallback_chains"] = dict(fallback_chains)
        if hedged_models is not None:
            body["hedged_models"] = dict(hedged_models)
        if shadow_mirrors is not None:
            body["shadow_mirrors"] = dict(shadow_mirrors)
        if downgrade_model_map is not None:
            body["downgrade_model_map"] = dict(downgrade_model_map)
        connection = await self._connected()
        res = await connection.http("PUT", "/api/routing/policy", body=body)
        return res if isinstance(res, dict) else {}

    async def delete_policy(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Remove the workspace's routing policy."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/routing/policy{suffix}")
        return res if isinstance(res, dict) else {}

    async def get_shadow_summary(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """How shadow models compared with the models that answered."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/shadow/summary{suffix}")
        return res if isinstance(res, dict) else {}

    async def get_cache_stats(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Hit and miss counts of the routing response cache."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/routing/cache/stats{suffix}")
        return res if isinstance(res, dict) else {}

    async def invalidate_cache(self, *, workspace_id: str = "default") -> dict[str, Any]:
        """Empty the workspace's routing response cache."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/routing/cache/invalidate", body={"workspace_id": workspace_id})
        return res if isinstance(res, dict) else {}


class AsyncProviderPools(Resource):
    """Pools of provider deployments one model name spreads over."""

    async def list(
        self,
        *,
        scope_type: str | None = None,
        scope_id: str | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Provider deployments, filtered by scope and provider."""
        params: list[str] = []
        if scope_type is not None:
            params.append(f"scope_type={_quote(scope_type)}")
        if scope_id is not None:
            params.append(f"scope_id={_quote(scope_id)}")
        if provider is not None:
            params.append(f"provider={_quote(provider)}")
        qs = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/identity/provider-pools{qs}")
        return res if isinstance(res, dict) else {}

    async def add_deployment(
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
        """Add a provider deployment (its key or a named secret) to a scope's pool."""
        body: dict[str, Any] = {
            "scope_type": scope_type,
            "scope_id": scope_id,
            "provider": provider,
            "label": label,
            "base_url": base_url,
            "region": region,
            "model_alias": model_alias,
            "headers": dict(headers or {}),
            "weight": int(weight),
            "rpm_limit": rpm_limit,
            "tpm_limit": tpm_limit,
            "billing_mode": billing_mode,
            "markup_bps": int(markup_bps),
            "priority": int(priority),
            "enabled": bool(enabled),
        }
        if api_key is not None:
            body["api_key"] = api_key
        if secret_name is not None:
            body["secret_name"] = secret_name
        if deployment_id is not None:
            body["deployment_id"] = deployment_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/identity/provider-pools", body=body)
        return res if isinstance(res, dict) else {}

    async def update_deployment(
        self,
        deployment_id: str,
        **fields: Any,
    ) -> dict[str, Any]:
        """Change fields of deployment ``deployment_id``."""
        connection = await self._connected()
        res = await connection.http(
            "PATCH",
            f"/api/identity/provider-pools/{_quote(deployment_id)}",
            body=fields,
        )
        return res if isinstance(res, dict) else {}

    async def delete_deployment(
        self,
        deployment_id: str,
        *,
        delete_secret: bool = False,
    ) -> dict[str, Any]:
        """Remove deployment ``deployment_id``, and its stored secret with ``delete_secret``."""
        qs = "?delete_secret=true" if delete_secret else ""
        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/identity/provider-pools/{_quote(deployment_id)}{qs}",
        )
        return res if isinstance(res, dict) else {}

    async def set_policy(
        self,
        scope_type: str,
        scope_id: str,
        provider: str = "*",
        *,
        byok_only: bool = False,
    ) -> dict[str, Any]:
        """Set a scope's pool policy for ``provider``; ``byok_only`` allows only the scope's own keys."""
        body = {
            "scope_type": scope_type,
            "scope_id": scope_id,
            "provider": provider,
            "byok_only": bool(byok_only),
        }
        connection = await self._connected()
        res = await connection.http("PUT", "/api/identity/provider-pools/policy", body=body)
        return res if isinstance(res, dict) else {}

    async def test_deployment(self, deployment_id: str) -> dict[str, Any]:
        """Make a test call through deployment ``deployment_id``."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/identity/provider-pools/{_quote(deployment_id)}/test")
        return res if isinstance(res, dict) else {}


class AsyncTraces(Resource):
    """Traces of model and tool calls."""

    async def query(
        self,
        *,
        workspace_id: str | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Query persisted trace analytics records and latency/cost summary."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {"limit": str(int(limit))}
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        if model is not None:
            qs["model"] = model
        if prompt_version is not None:
            qs["prompt_version"] = prompt_version
        if status is not None:
            qs["status"] = status
        res = await connection.http("GET", f"/api/analytics/traces?{urllib.parse.urlencode(qs)}")
        return res if isinstance(res, dict) else {}

    async def get(self, trace_id: str) -> dict[str, Any]:
        """Fetch one trace record with its tool spans."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(trace_id, safe="")
        res = await connection.http("GET", f"/api/analytics/traces/{encoded}")
        return res if isinstance(res, dict) else {}

    async def replay(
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
        body: dict[str, Any] = {"dry_run": bool(dry_run)}
        if model is not None:
            body["model"] = model
        if prompt_name is not None:
            body["prompt_name"] = prompt_name
        if prompt_version is not None:
            body["prompt_version"] = int(prompt_version)
        if override_prompt is not None:
            body["override_prompt"] = override_prompt
        connection = await self._connected()
        res = await connection.http("POST", f"/api/analytics/traces/{_quote(trace_id)}/replay", body=body)
        return res if isinstance(res, dict) else {}

    async def get_tree(self, trace_id: str) -> dict[str, Any]:
        """Trace ``trace_id`` as a tree of spans."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/analytics/traces/{_quote(trace_id)}/tree")
        return res if isinstance(res, dict) else {}

    async def add_feedback(
        self,
        trace_id: str,
        *,
        rating: str,
        score: float | None = None,
        comment: str = "",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Rate trace ``trace_id``."""
        body: dict[str, Any] = {"rating": str(rating), "comment": comment}
        if score is not None:
            body["score"] = float(score)
        if tags is not None:
            body["tags"] = list(tags)
        connection = await self._connected()
        res = await connection.http("POST", f"/api/analytics/traces/{_quote(trace_id)}/feedback", body=body)
        return res if isinstance(res, dict) else {}

    async def list_failure_clusters(
        self,
        *,
        workspace_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Failed traces grouped by what went wrong."""
        params = [f"limit={int(limit)}"]
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/analytics/traces/failure-clusters?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}


class AsyncPrompts(Resource):
    """Registered prompts, their templates and rollouts."""

    async def list(self, *, name: str | None = None, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List registered versioned prompts."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {}
        if name is not None:
            qs["name"] = name
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        suffix = f"?{urllib.parse.urlencode(qs)}" if qs else ""
        res = await connection.http("GET", f"/api/analytics/prompts{suffix}")
        return list(res.get("prompts") or []) if isinstance(res, dict) else []

    async def register(
        self,
        name: str,
        version: str,
        template: str,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Register a versioned prompt template for A/B trace attribution."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/api/analytics/prompts",
            body={"name": name, "version": version, "template": template, "workspace_id": workspace_id},
        )
        return res if isinstance(res, dict) else {}

    async def compare(
        self,
        baseline: str,
        candidate: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Compare trace latency, cost, TTFT, cache hit rate, and eval scores for two prompt versions."""
        import urllib.parse

        connection = await self._connected()
        qs: dict[str, str] = {"baseline": baseline, "candidate": candidate}
        if workspace_id is not None:
            qs["workspace_id"] = workspace_id
        res = await connection.http("GET", f"/api/analytics/prompts/compare?{urllib.parse.urlencode(qs)}")
        return res if isinstance(res, dict) else {}

    async def set_rollout(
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
        body: dict[str, Any] = {
            "baseline_version": int(baseline_version),
            "canary_percent": int(canary_percent),
            "min_samples": int(min_samples),
            "max_error_rate": float(max_error_rate),
            "max_p95_latency_ms": float(max_p95_latency_ms),
            "auto_rollback": bool(auto_rollback),
            "clear_outcomes": bool(clear_outcomes),
        }
        if canary_version is not None:
            body["canary_version"] = int(canary_version)
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("PUT", f"/api/analytics/prompts/{_quote(prompt_name)}/rollout", body=body)
        return res if isinstance(res, dict) else {}

    async def get_rollout(self, prompt_name: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        """Retrieve prompt canary rollout configuration and live stats."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/analytics/prompts/{_quote(prompt_name)}/rollout{suffix}")
        return res if isinstance(res, dict) else {}

    async def resolve(
        self,
        prompt_name: str,
        *,
        sticky_key: str | None = None,
        default_version: int = 1,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve baseline vs. canary version for a prompt deterministically."""
        body: dict[str, Any] = {"default_version": int(default_version)}
        if sticky_key is not None:
            body["sticky_key"] = sticky_key
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/analytics/prompts/{_quote(prompt_name)}/resolve", body=body)
        return res if isinstance(res, dict) else {}

    async def evaluate_rollout(
        self,
        prompt_name: str,
        *,
        version: int | None = None,
        ok: bool | None = None,
        latency_ms: float | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Record an optional prompt outcome and evaluate canary SLA thresholds."""
        body: dict[str, Any] = {}
        if version is not None:
            body["version"] = int(version)
        if ok is not None:
            body["ok"] = bool(ok)
        if latency_ms is not None:
            body["latency_ms"] = float(latency_ms)
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", f"/api/analytics/prompts/{_quote(prompt_name)}/rollout/evaluate", body=body)
        return res if isinstance(res, dict) else {}

    async def put_template(
        self,
        prompt_name: str,
        version: int,
        template_body: str,
        *,
        workspace_id: str = "default",
        mode: str = "append",
    ) -> dict[str, Any]:
        """Store ``template_body`` as version ``version`` of prompt ``prompt_name``."""
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            f"/api/analytics/prompts/{_quote(prompt_name)}/templates/{int(version)}",
            body={"workspace_id": workspace_id, "mode": mode, "template_body": template_body},
        )
        return res if isinstance(res, dict) else {}

    async def get_template(
        self,
        prompt_name: str,
        version: int,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Version ``version`` of prompt ``prompt_name``'s template."""
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/analytics/prompts/{_quote(prompt_name)}/templates/{int(version)}{suffix}",
        )
        return res if isinstance(res, dict) else {}


__all__ = ["AsyncCascadeRouting", "AsyncGateway", "AsyncPrompts", "AsyncProviderPools", "AsyncRouting", "AsyncTraces"]
