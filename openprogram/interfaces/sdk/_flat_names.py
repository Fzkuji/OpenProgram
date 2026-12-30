"""The flat method names the clients had before the resource namespaces, kept as deprecated aliases.

``op.create_sandbox(...)`` still works and warns once per name, pointing
at ``op.sandboxes.create(...)``. :func:`install_flat_aliases` puts the
aliases on a client class; ``FLAT_NAMES`` maps each old name to its new
dotted path under the client.
"""
from __future__ import annotations

import functools
import inspect
import warnings
from typing import Any

FLAT_NAMES: dict[str, str] = {
    "replay_execution": "executions.list_events",
    "export_trajectory": "executions.export_trajectory",
    "replay_counterfactual": "executions.replay_counterfactual",
    "send_workflow_signal": "executions.signal",
    "fork_execution_live": "executions.fork_live",
    "get_execution_envelope": "executions.get_envelope",
    "run_speculative_search": "executions.speculative.run",
    "list_speculative_searches": "executions.speculative.list",
    "get_speculative_search": "executions.speculative.get",
    "promote_speculative_branch": "executions.speculative.promote",
    "cancel_speculative_search": "executions.speculative.cancel",
    "run_speculative_agent_search": "executions.speculative.run_agent",
    "list_workflows": "workflows.list",
    "run_workflow": "workflows.run",
    "workflow_diagram": "workflows.get_diagram",
    "invalidate_workflow_cache": "workflows.invalidate_cache",
    "list_workflow_dlq": "workflows.dlq.list",
    "replay_workflow_dlq": "workflows.dlq.replay",
    "cancel_workflow_run": "workflows.runs.cancel",
    "signal_workflow_run": "workflows.runs.signal",
    "query_workflow_run": "workflows.runs.query",
    "fork_workflow_run": "workflows.runs.fork",
    "run_eval": "evals.run",
    "eval_statistical_gate": "evals.gate",
    "eval_arena_compare": "evals.compare",
    "create_eval_suite": "evals.suites.create",
    "list_eval_suites": "evals.suites.list",
    "update_eval_suite": "evals.suites.update",
    "run_eval_matrix": "evals.suites.run_matrix",
    "get_eval_run": "evals.runs.get",
    "diff_eval_runs": "evals.runs.diff",
    "evaluate_guardrails": "evals.guardrails.evaluate",
    "guardrails_summary": "evals.guardrails.get_summary",
    "test_impact": "evals.tests.analyze_impact",
    "list_quarantined_tests": "evals.tests.list_quarantined",
    "record_test_quarantine": "evals.tests.quarantine",
    "run_eval_simulation": "evals.simulations.run",
    "list_eval_simulations": "evals.simulations.list",
    "optimize_prompt_closed_loop": "evals.optimizations.run",
    "list_eval_optimizations": "evals.optimizations.list",
    "post_team_message": "team.post",
    "list_team_messages": "team.list",
    "add_session_collaborator": "collaborators.add",
    "list_session_collaborators": "collaborators.list",
    "remove_session_collaborator": "collaborators.remove",
    "acquire_steering_lease": "steering.acquire",
    "release_steering_lease": "steering.release",
    "handoff_steering_lease": "steering.hand_off",
    "list_pending_approvals": "approvals.list_pending",
    "decide_approval": "approvals.decide",
    "issue_approval_tokens": "approvals.issue_tokens",
    "open_approval_quorum": "approvals.open_quorum",
    "vote_approval_quorum": "approvals.vote",
    "get_approval_quorum": "approvals.get_quorum",
    "create_visual_session": "visual_sessions.create",
    "list_visual_sessions": "visual_sessions.list",
    "get_visual_session": "visual_sessions.get",
    "close_visual_session": "visual_sessions.close",
    "visual_session_action": "visual_sessions.act",
    "visual_session_snapshot": "visual_sessions.snapshot",
    "visual_session_takeover": "visual_sessions.take_over",
    "list_visual_session_audit": "visual_sessions.list_audit",
    "create_api_key": "api_keys.create",
    "list_api_keys": "api_keys.list",
    "revoke_api_key": "api_keys.revoke",
    "rotate_api_key": "api_keys.rotate",
    "list_audit_events": "audit.list_events",
    "verify_audit_chain": "audit.verify_chain",
    "export_audit": "audit.export",
    "usage_workspaces": "usage.list_workspaces",
    "export_usage": "usage.export",
    "usage_cache_health": "usage.get_cache_health",
    "usage_invoices": "usage.list_invoices",
    "reconcile_usage_invoice": "usage.reconcile_invoice",
    "get_usage_chargeback": "usage.get_chargeback",
    "list_orgs": "orgs.list",
    "create_org": "orgs.create",
    "configure_saml": "orgs.set_saml",
    "get_saml_config": "orgs.get_saml",
    "list_workspaces": "workspaces.list",
    "create_workspace": "workspaces.create",
    "purge_workspace": "workspaces.purge",
    "list_secrets": "secrets.list",
    "set_secret": "secrets.set",
    "delete_secret": "secrets.delete",
    "list_quotas": "quotas.list",
    "get_quota": "quotas.get",
    "set_quota": "quotas.set",
    "delete_quota": "quotas.delete",
    "list_policies": "policies.list",
    "upsert_policy": "policies.upsert",
    "evaluate_policy": "policies.evaluate",
    "delete_policy": "policies.delete",
    "compliance_evidence": "compliance.get_evidence",
    "verify_compliance_evidence": "compliance.verify_evidence",
    "list_retention_locks": "compliance.list_retention_locks",
    "set_retention_lock": "compliance.set_retention_lock",
    "get_session_taint": "taint.get_session",
    "get_taint_policy": "taint.get_policy",
    "set_taint_policy": "taint.set_policy",
    "reload_config": "system.reload_config",
    "event_catalog": "system.get_event_catalog",
    "healthz_live": "system.get_liveness",
    "healthz_ready": "system.get_readiness",
    "list_workers": "workers.list",
    "drain_worker": "workers.drain",
    "resize_process_pty": "processes.resize_pty",
    "create_response": "gateway.create_response",
    "create_anthropic_message": "gateway.create_message",
    "routing_health": "routing.get_health",
    "model_router_health": "routing.get_model_health",
    "get_routing_policy": "routing.get_policy",
    "set_routing_policy": "routing.set_policy",
    "delete_routing_policy": "routing.delete_policy",
    "routing_shadow_summary": "routing.get_shadow_summary",
    "routing_cache_stats": "routing.get_cache_stats",
    "invalidate_routing_cache": "routing.invalidate_cache",
    "get_cascade_routing_policy": "routing.cascade.get_policy",
    "set_cascade_routing_policy": "routing.cascade.set_policy",
    "delete_cascade_routing_policy": "routing.cascade.delete_policy",
    "routing_cascade_savings": "routing.cascade.get_savings",
    "submit_routing_cascade_feedback": "routing.cascade.submit_feedback",
    "simulate_routing_cascade": "routing.cascade.simulate",
    "list_provider_pools": "provider_pools.list",
    "create_provider_pool_deployment": "provider_pools.add_deployment",
    "update_provider_pool_deployment": "provider_pools.update_deployment",
    "delete_provider_pool_deployment": "provider_pools.delete_deployment",
    "set_provider_pool_policy": "provider_pools.set_policy",
    "test_provider_pool_deployment": "provider_pools.test_deployment",
    "query_traces": "traces.query",
    "get_trace": "traces.get",
    "replay_trace": "traces.replay",
    "trace_tree": "traces.get_tree",
    "add_trace_feedback": "traces.add_feedback",
    "trace_failure_clusters": "traces.list_failure_clusters",
    "list_prompts": "prompts.list",
    "register_prompt": "prompts.register",
    "compare_prompts": "prompts.compare",
    "set_prompt_rollout": "prompts.set_rollout",
    "get_prompt_rollout": "prompts.get_rollout",
    "resolve_prompt": "prompts.resolve",
    "evaluate_prompt_rollout": "prompts.evaluate_rollout",
    "put_prompt_template": "prompts.put_template",
    "get_prompt_template": "prompts.get_template",
    "create_webhook": "webhooks.create",
    "list_webhooks": "webhooks.list",
    "delete_webhook": "webhooks.delete",
    "list_webhook_dlq": "webhooks.dlq.list",
    "replay_webhook_dlq": "webhooks.dlq.replay",
    "create_trigger": "triggers.create",
    "delete_trigger": "triggers.delete",
    "list_trigger_dlq": "triggers.dlq.list",
    "replay_trigger_dlq": "triggers.dlq.replay",
    "get_a2a_agent_card": "a2a.get_agent_card",
    "send_a2a_message": "a2a.send",
    "stream_a2a_message": "a2a.stream",
    "resubscribe_a2a_task": "a2a.resubscribe",
    "set_a2a_push_config": "a2a.set_push_config",
    "get_a2a_push_config": "a2a.get_push_config",
    "list_a2a_push_configs": "a2a.list_push_configs",
    "delete_a2a_push_config": "a2a.delete_push_config",
    "get_a2a_task": "a2a.get_task",
    "list_a2a_tasks": "a2a.list_tasks",
    "cancel_a2a_task": "a2a.cancel_task",
    "discover_remote_a2a_agent": "a2a.discover_remote",
    "invoke_remote_a2a_agent": "a2a.invoke_remote",
    "list_mcp_elicitations": "mcp.list_elicitations",
    "respond_mcp_elicitation": "mcp.respond_elicitation",
    "list_mcp_pins": "mcp.pins.list",
    "list_mcp_pin_drifts": "mcp.pins.list_drifts",
    "set_mcp_pin_policy": "mcp.pins.set_policy",
    "approve_mcp_pin": "mcp.pins.approve",
    "quarantine_mcp_pin": "mcp.pins.quarantine",
    "create_pr_watchdog_run": "watchdog_runs.create",
    "list_pr_watchdog_runs": "watchdog_runs.list",
    "get_pr_watchdog_run": "watchdog_runs.get",
    "evaluate_pr_watchdog_run": "watchdog_runs.evaluate",
    "register_forge_installation": "forge.installations.register",
    "list_forge_installations": "forge.installations.list",
    "delete_forge_installation": "forge.installations.delete",
    "attach_pr_watchdog": "forge.prs.attach",
    "list_forge_pr_bindings": "forge.prs.list",
    "trigger_pr_heal": "forge.prs.heal",
    "rebase_pr_stack": "forge.prs.rebase_stack",
    "sync_linear_issue_run": "forge.sync_linear_issue",
    "upload_file": "files.upload",
    "list_files": "files.list",
    "get_file": "files.get",
    "get_file_content": "files.get_content",
    "delete_file": "files.delete",
    "create_batch": "batches.create",
    "list_batches": "batches.list",
    "get_batch": "batches.get",
    "cancel_batch": "batches.cancel",
    "create_swarm": "swarms.create",
    "list_swarms": "swarms.list",
    "get_swarm": "swarms.get",
    "cancel_swarm": "swarms.cancel",
    "add_memory": "memories.add",
    "list_memories": "memories.list",
    "get_memory": "memories.get",
    "update_memory": "memories.update",
    "delete_memory": "memories.delete",
    "search_memories": "memories.search",
    "query_memory_graph": "memories.query_graph",
    "consolidate_memories": "memories.consolidate",
    "distill_playbook": "playbooks.distill",
    "list_playbooks": "playbooks.list",
    "get_playbook": "playbooks.get",
    "promote_playbook": "playbooks.promote",
    "record_playbook_execution": "playbooks.record_execution",
    "playbook_telemetry": "playbooks.get_telemetry",
    "delete_playbook": "playbooks.delete",
    "semantic_code_search": "code.search",
    "create_sandbox": "sandboxes.create",
    "list_sandboxes": "sandboxes.list",
    "get_sandbox": "sandboxes.get",
    "exec_sandbox": "sandboxes.exec",
    "snapshot_sandbox": "sandboxes.snapshot",
    "fork_sandbox": "sandboxes.fork",
    "list_sandbox_snapshots": "sandboxes.list_snapshots",
    "check_sandbox_egress": "sandboxes.check_egress",
    "delete_sandbox": "sandboxes.delete",
    "sandbox_write_file": "sandboxes.write_file",
    "sandbox_read_file": "sandboxes.read_file",
    "sandbox_list_files": "sandboxes.list_files",
    "hibernate_sandbox": "sandboxes.hibernate",
    "resume_sandbox": "sandboxes.resume",
    "list_sandbox_checkpoints": "sandboxes.list_checkpoints",
    "fork_live_sandbox": "sandboxes.fork_live",
    "expose_sandbox_port": "sandboxes.expose_port",
    "list_sandbox_ports": "sandboxes.list_ports",
    "revoke_sandbox_port": "sandboxes.revoke_port",
    "sandbox_warm_pool_status": "sandboxes.warm_pool.get_status",
    "configure_sandbox_warm_pool": "sandboxes.warm_pool.configure",
    "create_sandbox_volume": "sandboxes.volumes.create",
    "list_sandbox_volumes": "sandboxes.volumes.list",
    "delete_sandbox_volume": "sandboxes.volumes.delete",
    "snapshot_sandbox_volume": "sandboxes.volumes.snapshot",
    "build_sandbox_image": "sandboxes.images.build",
    "list_sandbox_images": "sandboxes.images.list",
    "get_sandbox_image": "sandboxes.images.get",
    "delete_sandbox_image": "sandboxes.images.delete",
    "get_mesh_status": "mesh.get_status",
    "create_mesh_pairing": "mesh.create_pairing",
    "join_mesh": "mesh.join",
    "list_mesh_projects": "mesh.list_projects",
    "list_mesh_sessions": "mesh.list_sessions",
    "send_mesh_message": "mesh.send_message",
    "put_mesh_state": "mesh.put_state",
    "search_mesh": "mesh.search",
    "mesh_clipboard_push": "mesh.push_clipboard",
    "mesh_uri_op": "mesh.uri_op",
    "list_mesh_peers": "mesh.peers.list",
    "revoke_mesh_peer": "mesh.peers.revoke",
    "mesh_node_file_op": "mesh.nodes.file_op",
    "mesh_node_exec": "mesh.nodes.exec",
    "mesh_get_exec_job": "mesh.nodes.get_exec_job",
    "mesh_handoff_session": "mesh.handoffs.create",
    "mesh_list_handoffs": "mesh.handoffs.list",
    "mesh_pty_create": "mesh.pty.create",
    "mesh_pty_list": "mesh.pty.list",
    "mesh_pty_close": "mesh.pty.close",
    "mesh_sync_pair_create": "mesh.sync_pairs.create",
    "mesh_sync_pairs": "mesh.sync_pairs.list",
    "mesh_sync_reconcile": "mesh.sync_pairs.reconcile",
    "mesh_reconcile_all_sync_pairs": "mesh.sync_pairs.reconcile_all",
    "mesh_tunnel_open": "mesh.tunnels.open",
    "mesh_tunnels": "mesh.tunnels.list",
    "mesh_tunnel_close": "mesh.tunnels.close",
    "mesh_presence_update": "mesh.presence.update",
    "mesh_presence_get": "mesh.presence.get",
    "mesh_steering_lease": "mesh.presence.lease",
    "mesh_compute_inventory": "mesh.compute.get_inventory",
    "mesh_compute_schedule": "mesh.compute.schedule",
    "mesh_compute_lease_heartbeat": "mesh.compute.heartbeat",
    "mesh_compute_lease_release": "mesh.compute.release",
    "mesh_compute_leases": "mesh.compute.list_leases",
    "mesh_compute_telemetry_push": "mesh.compute.push_telemetry",
    "mesh_relays": "mesh.relays.list",
    "mesh_relay_register": "mesh.relays.register",
    "mesh_inference_nodes": "mesh.inference.list_nodes",
    "mesh_inference_sync": "mesh.inference.sync",
}

_warned: set[tuple[str, str]] = set()


def _warn(owner: str, old: str, path: str) -> None:
    if (owner, old) in _warned:
        return
    _warned.add((owner, old))
    warnings.warn(f"{owner}.{old}() is deprecated; use op.{path}() instead", DeprecationWarning,
                  stacklevel=3)


def _target(client: Any, path: str) -> Any:
    target = client
    for part in path.split("."):
        target = getattr(target, part)
    return target


_RESOURCE_HINTS: dict[str, Any] | None = None


def _resource_method(namespaces: type, path: str) -> Any:
    """The method ``path`` names on the resource classes ``namespaces`` annotates.

    The classes are found through the asynchronous namespaces (whose
    instances need no loop); a blocking class has its asynchronous twin's
    name without ``Async``, in the module of ``namespaces``.
    """
    global _RESOURCE_HINTS
    import sys
    import typing

    from openprogram.interfaces.sdk.resources import ResourceNamespaces

    if _RESOURCE_HINTS is None:
        _RESOURCE_HINTS = typing.get_type_hints(ResourceNamespaces)
    head, *rest = path.split(".")
    node = _RESOURCE_HINTS[head](None)
    for part in rest[:-1]:
        node = getattr(node, part)
    cls = type(node)
    if namespaces is not ResourceNamespaces:
        cls = getattr(sys.modules[namespaces.__module__], cls.__name__.removeprefix("Async"))
    return getattr(cls, rest[-1])


def _alias(owner: str, old: str, path: str, method: Any, *, blocking: bool) -> Any:
    doc = f"Deprecated: use ``op.{path}()``."
    if blocking:
        def alias(self, *args: Any, **kwargs: Any) -> Any:
            _warn(owner, old, path)
            return _target(self, path)(*args, **kwargs)
    elif inspect.isasyncgenfunction(method):
        async def alias(self, *args: Any, **kwargs: Any) -> Any:
            _warn(owner, old, path)
            async for item in _target(self, path)(*args, **kwargs):
                yield item
    else:
        async def alias(self, *args: Any, **kwargs: Any) -> Any:
            _warn(owner, old, path)
            return await _target(self, path)(*args, **kwargs)
    functools.update_wrapper(alias, method, assigned=("__annotations__",), updated=())
    alias.__name__ = old
    alias.__qualname__ = f"{owner}.{old}"
    alias.__doc__ = doc
    alias.__signature__ = inspect.signature(method)
    return alias


class _LazyFlatAlias:
    """Materialise a deprecated flat alias on first attribute access and cache it on the class."""

    __slots__ = ("_old", "_path", "_namespaces", "_blocking")

    def __init__(self, old: str, path: str, namespaces: type, *, blocking: bool) -> None:
        self._old = old
        self._path = path
        self._namespaces = namespaces
        self._blocking = blocking

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        if owner is None:
            return self
        method = _resource_method(self._namespaces, self._path)
        fn = _alias(owner.__name__, self._old, self._path, method, blocking=self._blocking)
        setattr(owner, self._old, fn)
        return fn if obj is None else fn.__get__(obj, owner)


def install_flat_aliases(cls: type, namespaces: type, *, blocking: bool) -> None:
    """Give client class ``cls`` every name in :data:`FLAT_NAMES` as a deprecated alias.

    ``namespaces`` is the class whose annotations name the resource classes
    (the async ``ResourceNamespaces`` or the generated blocking one).
    """
    for old, path in FLAT_NAMES.items():
        if old not in cls.__dict__:
            setattr(cls, old, _LazyFlatAlias(old, path, namespaces, blocking=blocking))


__all__ = ["FLAT_NAMES", "install_flat_aliases"]
