"""What the runtime hands down to models, state, the host and its own lower
parts when it loads.

``openprogram.models``, ``openprogram.state`` and ``openprogram.host`` sit
below the runtime and never import it. The facts they need from it arrive
through ports they own, filled in here:

* ``state.store.current`` — the store the active Context carries;
* ``state.execution_facts`` — the bound session and execution, running
  turns, live work on a session, the saved Agents, the claimed Job;
* ``state.event_sink`` — the event bus;
* ``host.runtime_facts`` — execution records, the worker stopping, the
  foreground turn, the running call and tool call, the turn's source, a
  conversation's working directories and App surface and the client
  broadcast (the turn's tool policy comes from Programs,
  ``programs._host.lower_layers``);
* ``models.providers.recording.capture`` — the named sections of a
  system prompt the runtime composed, for the prompt-cache check;
* ``models.gateway.claude_code_port`` — the person's Claude Code for the
  gateway's Claude plan: which one is installed, how to start it, its
  stream-JSON process and the error it raises once ended.

Inside the runtime the parts are ordered too (``agent_registry`` < ``jobs``
< ``conversation`` < ``scheduler`` < ``harnesses``). What a lower part needs
of a higher one goes through a link module of the runtime, which imports no
part and is filled here (the modules stay small, so filling them loads no
part):

* ``runtime.conversation_link`` — the conversation side of a Job, for
  ``jobs``: its agent turn and driver, killing its process, the
  conversation's permission and branch settings, the inbox, idle signals and
  a spawned agent's card;
* ``runtime.scheduler_link`` — for ``conversation``: a scheduled run's
  ending and pages, the scheduled tasks, the system-notification fallback
  and time limits;
* ``runtime.harness_link`` — for ``conversation``: the outside agent a turn
  runs in;
* ``runtime.evals_link`` — for ``execution``: the playbook distilled from a
  speculative search;
* ``runtime.permission_link`` — for ``events``: whether a tool call is one
  that the condition of a hook names; for ``permissions``: the record of the
  files that an approved tool changes without naming them; for
  ``execution``: the words of an approval card; for ``security``: the files
  that a call writes.

Each provider imports its runtime module when it is called, never here,
so loading the runtime package stays cheap and a test that replaces a
runtime function (``session_database.default_db``, ``run_control.…``) is what
the lower layers see.
"""
from __future__ import annotations

import os
import sys
from typing import Any

from openprogram.host import runtime_facts as host_runtime_facts
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.state import event_sink
from openprogram.state.facts import execution as execution_facts
from openprogram.state.store.current import register_current_store_resolver


def _current_store():
    from openprogram.runtime.context import session_database

    return session_database.default_db()


def _sessions_above_execution(execution_id: str) -> list[str]:
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.conversation_scope import sessions_above_execution

    store = default_store()
    execution = store.get_execution(execution_id) if store is not None else None
    return sessions_above_execution(store, execution) if execution is not None else []


def _current_session_id():
    from openprogram.runtime.execution.run_control import get_current_session_id

    return get_current_session_id()


def _current_execution_id():
    from openprogram.runtime.execution.run_control import get_current_execution_id

    return get_current_execution_id()


def _turn_running(session_id: str) -> bool:
    from openprogram.runtime.conversation.run_control import is_turn_running

    return is_turn_running(session_id)


def _turn_branch(session_id: str):
    from openprogram.runtime.agent.turns.request import get_turn_request

    req = get_turn_request()
    if req is not None and getattr(req, "session_id", None) == session_id:
        return getattr(req, "branch_id", None) or None
    return None


def _unfinished_jobs(session_id: str):
    from openprogram.runtime.jobs.store import list_jobs
    from openprogram.runtime.jobs.types import is_terminal

    return [
        (job.id, getattr(job, "label", None) or getattr(job, "subject", None) or "", job.status.value)
        for job in list_jobs(session_id, lock_timeout=1.0)
        if not is_terminal(job.status)
    ]


def _current_worktree():
    from openprogram.state.worktree.context import current_worktree_path

    return current_worktree_path()


def _agent_registry():
    from openprogram.runtime.agent_registry import manager

    return manager


def _session_chat_model(session_id):
    from openprogram.runtime.conversation.session_settings.session_model import read_session_chat_model

    return read_session_chat_model(session_id)


def _current_job_resource_context():
    from openprogram.runtime.jobs.runner import current_job_resource_context

    return current_job_resource_context()


def _current_job_operation_timeout(default, *, preemptibility):
    from openprogram.runtime.jobs.runner import current_job_operation_timeout

    return current_job_operation_timeout(default, preemptibility=preemptibility)


def _record_current_job_activity(activity_kind: str) -> bool:
    from openprogram.runtime.jobs.runner import record_current_job_activity

    return record_current_job_activity(activity_kind)


def _emit(event_type, source, payload=None, metadata=None):
    from openprogram.runtime import events

    events.emit_safe(event_type, source, payload, metadata)


def _emit_ws_frame(frame: dict):
    from openprogram.runtime import events

    events.emit_ws_frame(frame)


def _execution(execution_id: str):
    from openprogram.runtime.execution import default_store

    return default_store().get_execution(execution_id)


def _conversation_execution_ids(session_id: str) -> list[str]:
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.conversation_scope import conversation_executions

    return [item.execution_id for item in conversation_executions(default_store(), session_id)]


def _worker_stopping() -> bool:
    from openprogram.runtime.conversation.run_control import is_worker_stopping

    return is_worker_stopping()


def _foreground_turn(session_id: str):
    from openprogram.runtime.execution.run_control import current_token

    return current_token(session_id)


def _current_call_id() -> str:
    from openprogram.runtime.agent.scopes.state import current_call_id

    return current_call_id()


def _current_tool_call_id() -> str:
    from openprogram.runtime.agent.scopes.state import current_tool_call_id

    return current_tool_call_id()


def _turn_request_source():
    from openprogram.runtime.agent.turns.request import get_turn_request

    return getattr(get_turn_request(), "source", None)


def _session_workdir(session_id: str):
    from openprogram.runtime.conversation.session_settings.workdir import runtime_location_for

    workdir = runtime_location_for(session_id)["workdir"]
    return workdir if isinstance(workdir, str) and workdir else None


def _session_additional_working_dirs(session_id: str):
    from openprogram.runtime.conversation.session_settings.session_config import load_session_run_config

    return load_session_run_config(session_id).additional_working_dirs


def _surface_context():
    from openprogram.runtime.conversation import surface_context

    return surface_context.current()


def _broadcast(frame: dict) -> None:
    from openprogram.runtime import interface_link

    interface_link.broadcast(frame)


def _forget_session_runs(session_id: str) -> None:
    from openprogram.runtime.execution.store import default_store

    default_store().tables.forget_session(session_id)


def _system_prompt_parts(text: str):
    from openprogram.runtime.context.prompt_assembly.components import prompt_parts

    return prompt_parts(text)


# ── jobs.conversation_link ───────────────────────────────────────────────

def _agent_driver(executions, **options):
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver

    return AgentProductionDriver(executions, **options)


def _agent_capabilities(payload):
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver

    return AgentProductionDriver.capabilities_for_payload(payload)


def _agent_adapter(**options):
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter

    return CanonicalAgentAdapter(**options)


def _record_files_left(session_id: str) -> None:
    from openprogram.runtime.conversation.turn_runtime.finalize import record_left_running

    record_left_running(session_id, last=True)


def _kill_process(session_id: str, *, execution_id: str):
    from openprogram.runtime.conversation.process_runner import kill_active_subprocess

    return kill_active_subprocess(session_id, execution_id=execution_id)


def _unregister_cancel_event(session_id: str, cancel_event, *, execution_id: str) -> None:
    from openprogram.runtime.conversation.run_control import unregister_cancel_event

    unregister_cancel_event(session_id, cancel_event, execution_id=execution_id)


def _conversation_permission(session_id: str, **options):
    from openprogram.runtime.conversation.session_settings.session_config import conversation_permission

    return conversation_permission(session_id, **options)


def _freeze_branch_request(request):
    from openprogram.runtime.conversation.session_settings.branch_config import freeze_branch_request

    return freeze_branch_request(request)


def _branch_holding(session_id: str, message_id):
    from openprogram.runtime.conversation.session_settings.branch_config import branch_holding

    return branch_holding(session_id, message_id)


def _inbox():
    from openprogram.runtime.conversation.peer_agents import inbox

    return inbox


def _subscribe_idle(callback):
    from openprogram.runtime.conversation.run_control.idle import subscribe_idle

    return subscribe_idle(callback)


def _attach_card(db, session_id: str, node_id):
    from openprogram.runtime.conversation.peer_agents.sub_agent_run import _attach_node

    return _attach_node(db, session_id, node_id)


def _write_attach_placeholder(**card):
    from openprogram.runtime.conversation.peer_agents.sub_agent_run import write_attach_placeholder_for_spawn

    return write_attach_placeholder_for_spawn(**card)


# ── conversation.scheduler_link ──────────────────────────────────────────

def _run_ended(executions, execution, result) -> None:
    from openprogram.runtime.scheduler import run_finish

    run_finish.finish_resumed(executions, execution, result)


def _close_run_pages(execution_id: str) -> None:
    from openprogram.runtime.scheduler import run_finish

    run_finish.close_run_tabs(execution_id)


def _scheduled_tasks():
    from openprogram.runtime.scheduler import service

    return service.list_tasks()


def _notify_unless_shown(notice_id: str, title: str, message: str, unless=None) -> None:
    from openprogram.runtime.scheduler import reminders

    reminders.notify_unless_shown(notice_id, title, message, unless=unless)


def _stop_overdue(now: float):
    from openprogram.runtime.scheduler import time_limits

    return time_limits.stop_overdue(now)


def _limited_runs_open() -> bool:
    from openprogram.runtime.scheduler import time_limits

    return time_limits.limited_runs_open()


# ── conversation.harness_link ────────────────────────────────────────────

def _turn_engine(req):
    from openprogram.runtime.harnesses.execution import external_turn

    return external_turn(req)


def _runs_in_harness(request) -> bool:
    from openprogram.runtime.harnesses import runs_in_harness

    return runs_in_harness(request)


def _is_harness_provider(provider) -> bool:
    from openprogram.runtime.harnesses import is_harness_provider

    return is_harness_provider(provider)


def _compact_thread(provider, *, session_id: str, branch_id: str,
                    history: list[dict], model_id, on_event, cancel_event):
    from openprogram.runtime.harnesses import engine_for
    from openprogram.runtime.harnesses.capabilities import ENGINES

    capabilities = ENGINES.get(provider)
    if capabilities is None or not capabilities.compact:
        return None
    return engine_for(provider).compact(
        session_id=session_id,
        branch_id=branch_id,
        history=history,
        model_id=model_id,
        on_event=on_event,
        cancel_event=cancel_event,
    )


def _harness_label(provider) -> str:
    from openprogram.runtime.harnesses import engine_for

    return getattr(engine_for(provider), "label", None) or str(provider or "")


def _reset_harness_branch(db, session_id: str, provider: str, branch_id: str) -> None:
    from openprogram.runtime.harnesses import handoff

    handoff.reset_branch(db, session_id, provider, branch_id)


# ── models.gateway.claude_code_port ──────────────────────────────────────

def _claude_binary():
    from openprogram.runtime.harnesses.claude_code import client

    return client.binary_path()


def _claude_command(exe: str) -> list[str]:
    from openprogram.runtime.harnesses.claude_code import client

    return client.command(exe)


def _claude_start_argv(argv, env):
    from openprogram.runtime.harnesses import launch

    return launch.start_argv(argv, env)


def _claude_process(argv, *, cwd, env):
    from openprogram.runtime.harnesses.claude_code import client

    return client.ClaudeProcess(argv, cwd=cwd, env=env)


def _claude_process_error():
    from openprogram.runtime.harnesses.claude_code import client

    return client.ClaudeError


async def _dispatch_trigger_swarm(
    *,
    project_id: str,
    session_id: str,
    workspace_id: str,
    tasks: list[dict],
    max_concurrency: int = 2,
    total_budget_usd: float | None = None,
    swarm_orchestrator=None,
    swarm_executor=None,
) -> str:
    from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
        SwarmTaskSpec,
        get_swarm_orchestrator,
    )

    orch = swarm_orchestrator or get_swarm_orchestrator()
    specs = [
        SwarmTaskSpec(
            task_id=str(item.get("task_id") or f"t_{idx + 1}"),
            title=str(item.get("title") or f"Trigger task {idx + 1}"),
            prompt=str(item.get("prompt") or ""),
            role=str(item.get("role") or "implementer"),
            depends_on=tuple(str(d) for d in (item.get("depends_on") or ())),
        )
        for idx, item in enumerate(tasks)
    ]
    swarm = orch.create_swarm(
        project_id=project_id,
        session_id=session_id,
        workspace_id=workspace_id,
        tasks=specs,
        max_concurrency=max_concurrency,
        total_budget_usd=total_budget_usd,
    )
    if swarm_executor is not None:
        await orch.run_swarm(swarm.swarm_id, executor=swarm_executor)
    return swarm.swarm_id


def _distill_speculative_run(
    search_id: str,
    workspace_id: str,
    org_id: str | None,
    speculative_store,
):
    from openprogram.runtime.evals.playbook_distiller import PlaybookDistiller

    return PlaybookDistiller().distill_from_speculative_run(
        search_id,
        workspace_id=workspace_id,
        org_id=org_id,
        speculative_store=speculative_store,
    )


def _make_speculative_repair_executor(paths: list[str], prior_reason: str):
    import asyncio
    import contextlib
    import os
    import subprocess
    from pathlib import Path
    from openprogram.models.providers.streaming.background_llm import background_model
    from openprogram.runtime.execution.speculative_agent_executor import (
        SpeculativeAgentExecutor,
        build_sandbox_winner_promoter,
        git_apply,
    )
    from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS

    def _git(folder: Path, *args: str, timeout: float = 5.0, check: bool = False) -> subprocess.CompletedProcess[bytes]:
        return run_with_deadline(
            ["git", *LONG_PATH_OPTIONS, *args],
            cwd=str(folder), timeout=timeout, check=check,
        )

    del prior_reason
    pair = background_model()
    if pair is None:
        return None
    provider, model_id = pair
    model_uri = f"{provider}:{model_id}"
    ws_root = Path(os.getcwd()).resolve()
    is_git = False
    try:
        top = _git(ws_root, "rev-parse", "--show-toplevel", timeout=2.0)
        if top.returncode == 0 and top.stdout.strip():
            ws_root = Path(os.fsdecode(top.stdout.strip())).resolve()
            is_git = True
    except Exception:
        is_git = False
    if not is_git:
        return None

    async def _model_caller(mid: str, prompt: str, temp: float, ctx: dict[str, Any]) -> dict[str, Any]:
        del mid, ctx
        from openprogram.runtime.agent.runtime import Runtime

        def _invoke() -> str:
            rt = Runtime(model=model_uri)
            try:
                res = rt.exec(
                    content=[{"type": "text", "text": prompt}],
                    toolset="none",
                    max_iterations=1,
                    temperature=temp,
                )
                return "" if res is None else str(res)
            finally:
                with contextlib.suppress(Exception):
                    rt.close()

        txt = await asyncio.to_thread(_invoke)
        return {"output_text": txt, "edited_files": list(paths)}

    def _safe_worktree_dir(sandbox_id: str) -> Path:
        import re

        sid = str(sandbox_id or "").strip()
        if not sid or sid in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._-]+", sid):
            raise ValueError(f"invalid speculative sandbox_id: {sandbox_id!r}")
        base_dir = (ws_root / ".git" / "op_spec_repair").resolve()
        wt = (base_dir / sid).resolve()
        if wt.parent != base_dir:
            raise ValueError(f"speculative worktree escapes base dir: {sandbox_id!r}")
        return wt

    def _worktree(sandbox_id: str) -> Path:
        wt_dir = _safe_worktree_dir(sandbox_id)
        if not wt_dir.exists():
            wt_dir.parent.mkdir(parents=True, exist_ok=True)
            _git(ws_root, "worktree", "add", "--detach", str(wt_dir), "HEAD", check=True)
        return wt_dir

    def _sandbox_patch(sandbox_id: str, patch: str, check: bool, workspace_id: str) -> dict[str, Any] | None:
        del workspace_id
        if os.name != "nt":
            return None
        try:
            return git_apply(_worktree(sandbox_id), patch, check)
        except Exception as exc:
            return {"exit_code": 1, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"}

    def _workspace_patch(_sandbox_id: str, patch: str, check: bool, _ws: str) -> dict[str, Any] | None:
        return git_apply(ws_root, patch, check) if os.name == "nt" else None

    def _sandbox_exec(sandbox_id: str, cmd: str, workspace_id: str) -> dict[str, Any]:
        del workspace_id
        try:
            proc = run_with_deadline(
                _shell_cmd(cmd),
                cwd=str(_worktree(sandbox_id)),
                encoding="utf-8", errors="replace",
                text=True,
                timeout=10.0,
            )
            return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        except Exception as exc:
            return {"exit_code": 1, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"}

    def _sandbox_diff(sandbox_id: str, workspace_id: str) -> dict[str, Any]:
        del workspace_id
        try:
            wt_dir = _safe_worktree_dir(sandbox_id)
        except ValueError:
            return {"diff_text": "", "lines_changed": 0, "files_changed": 0}
        if not wt_dir.exists():
            return {"diff_text": "", "lines_changed": 0, "files_changed": 0}
        # The files' own bytes, CRLF and other encodings included: ``git_apply``
        # turns the text back into the same bytes.
        dtxt = _git(wt_dir, "diff").stdout.decode("utf-8", "surrogateescape")
        return {
            "diff_text": dtxt,
            "lines_changed": len([ln for ln in dtxt.splitlines() if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))]),
            "files_changed": len({ln[6:].strip() for ln in dtxt.splitlines() if ln.startswith("+++ b/")}),
        }

    test_cmd = os.environ.get("OPENPROGRAM_SPECULATIVE_TEST_CMD", "").strip() or None
    executor = SpeculativeAgentExecutor(
        verify_paths=tuple(paths),
        execution_mode="live",
        allow_patch_apply=True,
        model_caller=_model_caller,
        sandbox_exec_fn=_sandbox_exec,
        sandbox_patch_fn=_sandbox_patch,
        sandbox_diff_fn=_sandbox_diff,
        test_command=test_cmd,
        workspace_root=ws_root,
    )
    base_promoter = build_sandbox_winner_promoter(
        sandbox_exec_fn=lambda _sbx, cmd, _ws: _local_exec(ws_root, cmd),
        sandbox_patch_fn=_workspace_patch,
    )

    def _cleanup_worktree_sync(sbx_id: str) -> None:
        wt_dir = _safe_worktree_dir(sbx_id)
        if wt_dir.exists():
            _git(ws_root, "worktree", "remove", "--force", str(wt_dir))
        _git(ws_root, "worktree", "prune")

    async def _cleanup_sandbox(sbx_id: str) -> None:
        if not sbx_id:
            return
        with contextlib.suppress(Exception):
            await asyncio.to_thread(_cleanup_worktree_sync, sbx_id)

    async def _promote_and_cleanup(run: dict[str, Any], branch: dict[str, Any]) -> dict[str, Any]:
        sbx_id = str(((run.get("config") or {}).get("base_sandbox_id") or "")).strip()
        try:
            return await base_promoter(run, branch)
        finally:
            await _cleanup_sandbox(sbx_id)

    executor.cleanup_sandbox = _cleanup_sandbox
    executor.winner_promoter = _promote_and_cleanup
    return executor


def _shell_cmd(cmd: str) -> list[str]:
    if sys.platform == "win32":
        return [os.environ.get("COMSPEC") or "cmd.exe", "/c", cmd]
    return ["/bin/sh", "-c", cmd]


def _local_exec(root: Any, cmd: str) -> dict[str, Any]:


    proc = run_with_deadline(_shell_cmd(cmd), cwd=str(root), encoding="utf-8", errors="replace", text=True, timeout=10.0)
    return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}


def _file_changes(tool_name: str, arguments: Any) -> Any:
    from openprogram.runtime.permissions import tool_profiles

    return tool_profiles.file_changes(tool_name, arguments)


def _rule_fits(rule: str, tool: str, arguments: Any, folder: str) -> bool | None:
    from openprogram.runtime.permissions import claude_rules

    return claude_rules.fits(rule, tool, arguments, folder)


def _recorded_files(tool: Any, args: Any) -> Any:
    from openprogram.runtime.tool_calls import unreported

    return unreported.recorded(tool, args)


def _card_fields(request: Any) -> dict[str, Any]:
    from openprogram.runtime.permissions.approvals import card_text

    return card_text.card_fields(request)


def _written_targets(tool_name: str, args: Any) -> list[str]:
    from openprogram.runtime.permissions import file_safety

    return file_safety.written_targets(tool_name, args)


def _skill_rules_allow(allowed_entries: Any, tool_name: str, args: Any = None) -> bool:
    from openprogram.runtime.permissions import claude_rules

    return claude_rules.skill_rules_allow(allowed_entries, tool_name, args)


def _register_runtime_parts() -> None:
    from openprogram.runtime import conversation_link, evals_link, harness_link, permission_link, scheduler_link
    from openprogram.runtime.verification.gates import register_file_changes, register_speculative_repair_factory

    evals_link.register(distill_speculative_run=_distill_speculative_run)
    permission_link.register(rule_fits=_rule_fits, recorded_files=_recorded_files,
                             card_fields=_card_fields, written_targets=_written_targets,
                             skill_rules_allow=_skill_rules_allow)
    register_speculative_repair_factory(_make_speculative_repair_executor)
    register_file_changes(_file_changes)

    conversation_link.register(
        agent_driver=_agent_driver,
        agent_capabilities=_agent_capabilities,
        agent_adapter=_agent_adapter,
        kill_process=_kill_process,
        unregister_cancel_event=_unregister_cancel_event,
        record_files_left=_record_files_left,
        conversation_permission=_conversation_permission,
        freeze_branch_request=_freeze_branch_request,
        branch_holding=_branch_holding,
        inbox=_inbox,
        subscribe_idle=_subscribe_idle,
        attach_card=_attach_card,
        write_attach_placeholder=_write_attach_placeholder,
        dispatch_trigger_swarm=_dispatch_trigger_swarm,
    )
    scheduler_link.register(
        run_ended=_run_ended,
        close_run_pages=_close_run_pages,
        scheduled_tasks=_scheduled_tasks,
        notify_unless_shown=_notify_unless_shown,
        stop_overdue=_stop_overdue,
        limited_runs_open=_limited_runs_open,
    )
    harness_link.register(
        turn_engine=_turn_engine,
        runs_in_harness=_runs_in_harness,
        is_harness_provider=_is_harness_provider,
        compact_thread=_compact_thread,
        harness_label=_harness_label,
        reset_branch=_reset_harness_branch,
    )


def register() -> None:
    from openprogram.models import part_ports
    from openprogram.models.gateway import claude_code_port

    # By the port's name: importing the capture module would load the
    # provider layer with every ``import openprogram.runtime``.
    part_ports.fill("openprogram.models.providers.recording.capture", system_sections=_system_prompt_parts)
    claude_code_port.register(
        binary=_claude_binary,
        command=_claude_command,
        process=_claude_process,
        process_error=_claude_process_error,
        start_argv=_claude_start_argv,
    )
    register_current_store_resolver(_current_store)
    execution_facts.register(
        current_session_id=_current_session_id,
        current_execution_id=_current_execution_id,
        turn_running=_turn_running,
        agent_registry=_agent_registry,
        session_chat_model=_session_chat_model,
        current_job_resource_context=_current_job_resource_context,
        current_job_operation_timeout=_current_job_operation_timeout,
        record_current_job_activity=_record_current_job_activity,
        forget_session_runs=_forget_session_runs,
        turn_branch=_turn_branch,
        unfinished_jobs=_unfinished_jobs,
        current_worktree=_current_worktree,
    )
    event_sink.register_event_sink(emit=_emit, emit_ws_frame=_emit_ws_frame)
    host_runtime_facts.register(
        execution=_execution,
        conversation_execution_ids=_conversation_execution_ids,
        sessions_above_execution=_sessions_above_execution,
        worker_stopping=_worker_stopping,
        foreground_turn=_foreground_turn,
        current_call_id=_current_call_id,
        current_tool_call_id=_current_tool_call_id,
        turn_request_source=_turn_request_source,
        session_workdir=_session_workdir,
        session_additional_working_dirs=_session_additional_working_dirs,
        surface_context=_surface_context,
        broadcast=_broadcast,
    )
    _register_runtime_parts()


__all__ = ["register"]
