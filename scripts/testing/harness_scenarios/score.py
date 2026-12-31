"""Read execution and session logs after the runtime process has exited."""
from __future__ import annotations

from pathlib import Path

from openprogram.runtime.context.session_database import default_db
from openprogram.runtime.execution import AttemptStore, DurableWaitStore, default_store
from openprogram.runtime.execution.model import (
    CommandKind, CommandStatus, ExecutionStatus, TERMINAL_EXECUTION_STATUSES,
)
from openprogram.runtime.execution.trajectory import export_execution_trajectory, measurement

from . import SESSION
from .approval import STAGES, project_matches, requested_write


def _read(name):
    path = Path("project", name)
    return path.read_text(encoding="utf-8") if path.is_file() and not path.is_symlink() else None


def _fixed():
    source = _read("adder.py")
    if source != "def add(a, b):\n    return a + b\n":
        return False
    # Execute only the exact allowlisted source above.
    namespace = {"__builtins__": {}}
    exec(source, namespace)
    return all(namespace["add"](a, b) == a + b for a, b in ((2, 3), (2, -2), (-4, 0)))


def _checks(task, index, disabled, obs, bundle, rows, attempts):
    reply = next((row["content"] for row in rows if row["role"] == "assistant"
                  and row["id"].endswith("_reply")), None)
    tools = [row.get("function") for row in rows if row["role"] == "tool"]

    yield "missing_model_request", obs["model_requests"] > 0
    yield "model_missing_evidence", not obs["script_error"]
    yield "absent_saved_reply", bool(reply)
    if task == "code_repair":
        yield "missing_read_or_edit", tools == ["read", "edit"]
        yield "incorrect_repair", _fixed() and reply == "Repaired"
    elif task == "cross_file_lookup":
        expected = [f"catalog_{index + 7}.py", f"archive_{index + 100}.py"]
        if not obs["prefetch_seen"]:
            expected.insert(0, "modules.txt")
        pages = [row["content"] for row in rows if row["role"] == "tool"]
        yield "missing_source_read", (tools == ["read"] * len(expected) and
                                      all(name in page for name, page in zip(expected, pages)))
        yield "incorrect_lookup", reply == str(419 + index)
        yield "prefetch_not_disabled", disabled != "retrieval" or not obs["prefetch_seen"]
    elif task == "long_correction":
        summaries = sum(node.name == "context/summary" for node in default_db().get_nodes(SESSION))
        wanted = disabled != "compaction"
        yield "wrong_compaction", bool(summaries) == wanted and obs["summary_seen"] == wanted
        yield "lost_correction", reply == f"target=blue{index} forbid=upload file=spec{index}.txt pending=review"
        yield "unexpected_tool", not tools
    elif task == "multiple_tools":
        yield "missing_tool_result", tools == ["read", "read", "write", "read"]
        yield "incorrect_total", reply == _read("total.txt") == f"total={32 + 2 * index}"
    elif task == "approval":
        yield "premature_write", not obs["early_write"]
        waits = [w for w in DurableWaitStore(default_store()).list_outcomes()
                 if w.execution_id == bundle.execution_id and w.kind == "approval" and w.status == "resolved"]
        root = Path("project")
        yield "missing_approval", obs["approvals"] == len(waits) == len(STAGES)
        yield "invalid_grant", all(
            requested_write(wait.request, i, root) and wait.answer == {"answer": "approve", "scope": "once"}
            for i, wait in enumerate(waits)
        )
        yield "wrong_effect_count", tools == ["write", "write"]
        yield "unexpected_project_changes", project_matches(root, len(STAGES))
        yield "incomplete_stages", reply == "Two stages completed"
    elif task == "subtask_resume":
        yield "missing_checkpoint", obs["paused_after_edit"] and bool(bundle.checkpoints)
        applied = default_store().list_commands(bundle.execution_id, statuses=(CommandStatus.APPLIED,))
        yield "missing_continuation", [c.kind for c in applied] == [CommandKind.PAUSE, CommandKind.CONTINUE]
        yield "wrong_attempt_count", attempts == 2
        yield "replayed_or_missing_edit", tools == ["read", "edit", "read"]
        yield "incorrect_recovery", _read("child.txt") == f"checked-{index}\n" and reply == f"checked-{index}"
        yield "parent_branch_changed", default_db().get_session(SESSION)["head_id"] == "parent"
    else:
        raise ValueError("unknown scenario")


def _recorded_cost(bundle):
    # The total is zero even if nobody reported a price.
    return measurement(bundle.total_cost_usd) if bundle.metadata["cost_observed"] else None


def _tool_error(step):
    return (step.status.lower() in {"failed", "error", "not_committed"}
            or isinstance(step.output_data, dict) and bool(step.output_data.get("is_error")))


def evaluate(task, index, disabled, obs):
    executions = default_store()
    execution, = executions.list_for_session(SESSION)
    bundle = export_execution_trajectory(executions, execution.execution_id, include_audit=False)
    rows = default_db().get_messages(SESSION)
    attempts = len(AttemptStore(executions).list_for_execution(bundle.execution_id))
    failures = []
    if bundle.status != ExecutionStatus.COMPLETED:
        failures.append(bundle.status if bundle.status in TERMINAL_EXECUTION_STATUSES else "abandoned")
    checks = _checks(task, index, disabled, obs, bundle, rows, attempts)
    failures.extend(name for name, passed in checks if not passed)
    if not failures and any(map(_tool_error, bundle.steps)):
        failures.append("failed_assertion")
    result = {
        "tool_calls": sum(row["role"] == "tool" for row in rows),
        "cost_usd": _recorded_cost(bundle),
        "attempts": attempts,
        "duration_ms": measurement(bundle.metadata.get("duration_ms")),
        "passed": not failures,
        "failures": failures,
    }
    for name in ("prefetch_seen", "summary_seen", "model_requests", "approvals"):
        result[name] = obs[name]
    return result
