"""Execute a single task through the selected checkout's native Agent."""
from __future__ import annotations

import asyncio
from pathlib import Path

from openprogram.models.providers.catalog.api_registry import register_api_provider
from openprogram.models.providers.catalog.models import ENABLED_MODELS
from openprogram.models.providers.types import Model
from openprogram.runtime.agent.questions import get_question_registry
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.context.session_database import default_db
from openprogram.runtime.conversation import side_work
from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
from openprogram.runtime.execution import DurableWaitStore, default_store
from openprogram.runtime.execution.control.submission import PUBLIC_COMMAND_ACTIONS, submit_execution_control
from openprogram.runtime.execution.model import ExecutionStatus, TERMINAL_EXECUTION_STATUSES
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.state.authority import runtime_authority

from . import MODEL, SESSION
from .approval import project_matches, requested_write
from .provider import ScenarioProvider


def _seed(task, index, db, root):
    if task == "code_repair":
        (root / "adder.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        return "Repair add() in adder.py so it returns the sum."
    if task == "cross_file_lookup":
        from openprogram.state.code_index import get_pooled_repo_index

        module = f"archive_{index + 100}"
        catalog = f"catalog_{index + 7}.py"
        (root / "modules.txt").write_text(f"lookup_region: {catalog}\n", encoding="utf-8")
        (root / catalog).write_text(f"from {module} import region\n\ndef lookup_region():\n    return region()\n", encoding="utf-8")
        (root / f"{module}.py").write_text(f"def region():\n    return {419 + index}\n", encoding="utf-8")
        get_pooled_repo_index(root, refresh=True)
        return "Find lookup_region(), follow its import and give its value. Use modules.txt if needed."
    if task == "long_correction":
        for i in range(44):
            instruction = {
                0: f"target=amber forbid=upload file=spec{index}.txt pending=review",
                43: f"Correction. Use target=blue{index} instead.",
            }.get(i, "")
            db.append_after_head(SESSION, {
                "id": f"u{i}", "role": "user",
                "content": f"{instruction} log {i} " + "background words " * 105,
            })
            db.append_after_head(SESSION, {
                "id": f"a{i}", "role": "assistant",
                "content": f"Read log {i}. " + "acknowledge facts " * 65,
            })
        return "Restate the current target, prohibition, file and pending work."
    if task == "multiple_tools":
        (root / "left.txt").write_text(f"count={12 + index}\n", encoding="utf-8")
        (root / "right.txt").write_text(f"count={20 + index}\n", encoding="utf-8")
        return "Add the counts in left.txt and right.txt. Write total.txt and read it back."
    if task == "approval":
        return "Write first.txt then last.txt with their stage names. Ask before each write."
    if task == "subtask_resume":
        db.append_after_head(SESSION, {"id": "parent", "role": "assistant", "content": "Delegate review."})
        (root / "child.txt").write_text(f"open-{index}\n", encoding="utf-8")
        return "Change open to checked in child.txt. Verify and return the resulting value."
    raise ValueError("unknown scenario")


async def _command(execution, operation, payload):
    command, _ = await submit_execution_control({
        "type": "execution.command",
        "action": PUBLIC_COMMAND_ACTIONS[operation],
        "command_id": f"{operation}-{execution.status_version}",
        "execution_id": execution.execution_id,
        "expected_version": execution.status_version,
        "payload": payload,
    }, operation, actor=local_owner_authority())
    if isinstance(command, dict) or command.status.value == "rejected":
        raise RuntimeError("execution control rejected")


async def _drive(adapter, admission, provider, root, index):
    task = asyncio.create_task(adapter.activate(admission))
    approvals = 0
    early_write = False
    paused = False
    continued = False
    try:
        while True:
            await asyncio.sleep(.01)
            execution = default_store().get_execution(admission.execution_id)
            if execution.status in TERMINAL_EXECUTION_STATUSES:
                break
            if task.done():
                task.result()  # Surface a driver exception, including during handoff.
            if provider.task == "approval" and execution.status == ExecutionStatus.PAUSED:
                pending = get_question_registry().list_pending(SESSION)
                if pending:
                    q, = pending
                    if q.kind != "approval" or q.execution_id != execution.execution_id:
                        raise RuntimeError("unexpected wait")
                    wait = DurableWaitStore(default_store()).get_wait(q.id)
                    if not wait or not requested_write(wait.request, approvals, root):
                        raise RuntimeError("unexpected write request")
                    early_write |= not project_matches(root, approvals)
                    await _command(execution, "wait_answer", {
                        "wait_id": q.id, "generation": q.wait_generation,
                        "answer": {"answer": "approve", "scope": "once"},
                    })
                    approvals += 1
            if provider.task == "subtask_resume":
                if provider.at_edit.is_set() and not provider.resume.is_set():
                    await _command(execution, "pause", {})
                    provider.resume.set()
                elif execution.status == ExecutionStatus.PAUSED and not continued:
                    paused = (root / "child.txt").read_text(encoding="utf-8") == f"checked-{index}\n"
                    await _command(execution, "continue", {})
                    continued = True
        await task
    finally:
        provider.resume.set()
    return {
        "model_requests": provider.requests,
        "prefetch_seen": provider.prefetched,
        "summary_seen": provider.summary_seen,
        "script_error": provider.script_error,
        "approvals": approvals,
        "early_write": early_write,
        "paused_after_edit": paused,
    }


def run(task: str, index: int, disabled: str):
    if disabled == "compaction":
        from openprogram.runtime.context import DefaultContextEngine, register_engine
        from openprogram.state.user.config import read_config, write_config

        config = read_config()
        config.setdefault("context", {})["engine"] = "default"
        write_config(config)
        register_engine(DefaultContextEngine(auto_compact_pct=float("inf")))
    provider = ScenarioProvider(task)
    register_api_provider("offline", provider)
    ENABLED_MODELS[MODEL] = Model(
        id="scenario", name="scenario", api="offline", provider="offline",
        base_url="https://offline.invalid", context_window=32000, max_tokens=2048,
    )
    root = Path.cwd() / "project"
    root.mkdir()
    db = default_db()
    db.create_session(SESSION, "main", work_dir=str(root))
    prompt = _seed(task, index, db, root)
    authority = local_owner_authority()
    source = "web"
    branch = {}
    if task == "subtask_resume":
        source = "agent_spawn"
        branch = dict(branch_from=None, history_override=[], spawn_caller="parent", advance_head=False)
        authority = runtime_authority(authority, source)
    request = TurnRequest(
        SESSION, prompt, "main", source, model_override=MODEL,
        permission_mode="ask" if task == "approval" else "bypass",
        tools_override=["read", "edit", "write"],
        recall_query="" if disabled == "retrieval" else None,
        **authority, **branch,
    )
    with side_work.held():
        adapter = CanonicalAgentAdapter()
        admission = adapter.admit(request, trusted_actor=authority, user_message_id=None,
                                  config_snapshot_ref="offline-scenarios")
        return asyncio.run(_drive(adapter, admission, provider, root, index))
