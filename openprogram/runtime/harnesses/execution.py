"""Admission and dispatch for the selected external conversation engine."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, NoReturn

from . import HELPER_SPAWN_SOURCE, _field, _harness_provider, engine_for, is_removed_agent, turn_files
from .capabilities import ENGINES, EngineCapabilities, acp_engine


def external_turn(request: Any) -> ExternalTurn | None:
    """Select without starting a client or checking a not-yet-resolved continuation."""
    provider = _harness_provider(request)
    if provider is None:
        return None
    # An added agent that was removed has no registration: its turn says so.
    return ExternalTurn(provider, ENGINES.get(provider) or acp_engine(provider.removesuffix("-harness")))


def _note_own_tools(blocks: list[dict]) -> None:
    """On another machine the agent's own tools change files past the record a rewind restores from."""
    from .permissions import is_read_only_acp_call

    names = [str(block.get("tool") or "") for block in blocks if isinstance(block, dict)]
    if any(name and not is_read_only_acp_call(name) for name in names):
        from openprogram.state.store.snapshot.checkpoint.helpers import note_unrecorded_changes
        note_unrecorded_changes("third_party_agent")


@dataclass(frozen=True)
class ExternalTurn:
    """The same resolved capabilities govern command admission and execution."""

    provider: str
    capabilities: EngineCapabilities

    def _refuse(self, requirement: str) -> NoReturn:
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError

        raise LLMError(
            message=(f"{self.provider} cannot enforce {requirement}. "
                     "Select OpenProgram to run this task with these requirements."),
            provider=self.provider, reason=ErrorReason.INVALID_REQUEST,
        )

    def _check(self, req, history: list[dict], continuation, execution_context) -> None:
        from openprogram.host.sandbox import resolve_policy
        from openprogram.state.subagent_envelope import current_subagent_envelope

        from .handoff import branch_key, thread_key

        if continuation is not None:
            self._refuse("a native execution checkpoint")
        missing = getattr(req, "_admitted_controls", frozenset()) - self.capabilities.controls
        if missing:
            self._refuse(f"previously admitted controls ({', '.join(sorted(missing))})")
        if getattr(req, "response_format", None) is not None:
            self._refuse("the required response_format")
        if not self.capabilities.steer and (execution_context or {}).get("steer_inputs"):
            self._refuse("pending steering instructions")
        if (getattr(req, "advance_head", True) is False and getattr(req, "source", None) == HELPER_SPAWN_SOURCE
                and getattr(req, "message_origin", None) != "agent_delivery"
                and (not getattr(req, "user_msg_id", None) or thread_key(req, history) == branch_key(req))):
            self._refuse("a separate helper thread")
        # A vendor sandbox and approval requests for a subset of tools cannot
        # enforce host policy over every action the engine takes.
        enabled = getattr(req, "sandbox_enabled", None)
        if enabled is True or resolve_policy(session_enabled=enabled) is not None:
            self._refuse("the host sandbox")
        requests = [req]
        if getattr(req, "authority_tier", None) == "owner":
            from openprogram.runtime.permissions.approvals.lifecycle import current_permission_request

            try:
                requests.append(current_permission_request(req))
            except Exception:  # a failed policy read cannot authorize opaque work
                self._refuse("host permission rules while the active policy is unavailable")
        for request in requests:
            rules = getattr(request, "permission_rules", None)
            for kind in ("deny", "ask"):
                if _field(rules, kind):
                    self._refuse(f"host {kind} rules for all tool calls")
        tracker = current_subagent_envelope()
        if tracker and (restrictions := tracker.envelope.restricted_fields()):
            self._refuse("subagent restrictions " + ", ".join(restrictions))

    def _check_folder(self, req, label: str) -> None:
        """An outside agent reads the folder's own files by itself. Claude Code can leave them out, and
        Codex its instruction files; any other agent does not start before the person agreed to them."""
        from openprogram.runtime.conversation.session_settings.workdir import runtime_location_for
        from openprogram.state.store.project.folder_trust import pending_for_engine

        if self.provider == "claude-code-harness":
            return
        folder = runtime_location_for(req.session_id, branch_id=getattr(req, "branch_id", None)).get("workdir")
        files = pending_for_engine(str(folder), self.provider) if folder else []
        if self.provider == "codex-harness":
            files = [item for item in files if "/.codex/" in f"/{item.path}" or item.kind == "skill"]
        if not files:
            return
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError

        shown = ", ".join(item.path for item in files[:4]) + (", ..." if len(files) > 4 else "")
        raise LLMError(
            message=f"{label} would use files of this folder that you have not agreed to: {shown}. "
                    "Review them with /trust, then send the message again.",
            provider=self.provider, reason=ErrorReason.INVALID_REQUEST)

    def run_turn(
        self, *, req, history: list[dict], cancel_event, execution_context, continuation=None, **kwargs,
    ) -> tuple[str, dict, list[dict]]:
        from openprogram.models.usage.request import begin_external_work
        from openprogram.state.facts.execution import current_job_resource_context

        from .usage import external_usage

        def stopped() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        def admit_job() -> bool:
            # The claim snapshot can contain stale session limits. The governor
            # refreshes every owner and checks the frozen Job constraints together.
            job = current_job_resource_context()
            if job is not None and not stopped():
                try:
                    reason = job.governor.start_external_turn(job.job_id, stopped=stopped)
                except Exception:
                    self._refuse("Job accounting while its limits are unavailable")
                if reason:
                    self._refuse(reason)
            return not stopped()

        if is_removed_agent(self.provider):
            from openprogram.models.providers.failures.errors import ErrorReason, LLMError
            raise LLMError(
                message="The agent this conversation runs in was removed from OpenProgram. "
                        "Choose another one in the Harness menu.",
                provider=self.provider, reason=ErrorReason.INVALID_REQUEST)
        if stopped():
            return "", external_usage(self.provider, {}, cancellation="not_started"), []
        self._check(req, history, continuation, execution_context)
        engine = engine_for(self.provider)
        if engine is None or engine.provider != self.provider:
            self._refuse("the selected engine registration")
        if not stopped():
            limit = begin_external_work(req.session_id, admit_job=admit_job)
            if limit is not None:
                self._refuse(f"Goal limit {limit}")
        if stopped():
            return "", external_usage(self.provider, {}, cancellation="not_started"), []
        from . import HARNESS_IDS, host_tools
        from .machine import of_turn, runs_there

        harness = HARNESS_IDS.get(self.provider, self.provider)
        there = of_turn(req, self.provider)
        if there is not None and not runs_there(harness):
            from openprogram.models.providers.failures.errors import ErrorReason, LLMError
            raise LLMError(
                message=f"{engine.label} runs on this computer only, and this conversation's folder is on {there.name}. "
                        "Choose another agent in the Harness menu.",
                provider=self.provider, reason=ErrorReason.INVALID_REQUEST)
        if there is None:
            self._check_folder(req, engine.label)
        # The tools given act on a project folder of this computer.
        tools_given = host_tools.turn(
            req, harness, on_event=kwargs.get("on_event"), cancel_event=cancel_event,
            execution_context=execution_context) if there is None else nullcontext()
        # What the agent changes on another machine is not recorded: a rewind says so.
        files = turn_files.recorded(req, self.provider, stopped) if there is None else nullcontext()
        try:
            with files, tools_given:
                text, usage, tools = engine.run_turn(
                    req=req, history=history, cancel_event=cancel_event, execution_context=execution_context, **kwargs,
                )
        finally:
            if there is not None:
                _note_own_tools(kwargs.get("ordered_blocks_out") or [])
        usage = usage or {}
        cancellation = None
        if stopped():
            # A local stop or a process exit is not a remote acknowledgement.
            confirmed = self.capabilities.confirms_stop and usage.get("cancellation") == "acknowledged"
            cancellation = "acknowledged" if confirmed else "unconfirmed"
        return text, external_usage(self.provider, usage, cancellation=cancellation), tools
