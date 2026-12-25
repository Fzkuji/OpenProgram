"""A Worker killed at any point of a turn's ending leaves the next one a finished conversation.

Real processes: one ends a turn and is killed with SIGKILL inside the commit,
right after it or after one part of settling it, the next starts as a Worker
does. The reply is written in the commit that ends the turn, so a turn cut off
inside it has not ended: the next Worker finds it running.
See docs/reference/design/runtime/execution/control.html.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

_PROGRAM = r'''
import itertools, json, os, signal, subprocess, sys, traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Windows knows no SIGKILL: os.kill ends a process there at once with any other signal.
KILL = getattr(signal, "SIGKILL", signal.SIGTERM)

SESSION, USER, REPLY = "crash-session", "msg-1", "msg-1_reply"
# Loaded once here; every process below is a fork, or on Windows this program again.
import openprogram.runtime.conversation
from openprogram.runtime.conversation import turn_hooks
from openprogram.interfaces.server import server
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
from openprogram.runtime.execution import default_control_service, default_store, event_effects
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.execution.projections.dag import reconcile_interrupted_runs
from openprogram.runtime.execution.recovery.startup import recover_execution_startup
from openprogram.state.store.session import default_store as default_db
from tests.support.run_rows import read_at_a_start
from tests.support.claims import have
turn_hooks.handlers("execution_terminal")


def killed():
    os.kill(os.getpid(), KILL)


def killed_after(owner, name):
    run = getattr(owner, name)
    def call(*args, **kwargs):
        run(*args, **kwargs)
        killed()
    setattr(owner, name, call)


def kill_at(stage):
    from openprogram.runtime.execution import hooks
    from openprogram.runtime.execution.store.store import ExecutionStore
    projection = event_effects.EndingProjection
    if stage == "commit":
        event_effects._apply_ending = lambda *a, **k: killed()
    elif stage == "row":  # Inside the commit: a missing reply is written, the head not moved to it.
        projection._advance_head_to_reply = lambda *a, **k: killed()
    elif stage == "reply":  # Inside the commit, all of the reply written.
        killed_after(projection, "_project_row_status")
    elif stage == "status":
        killed_after(projection, "_settle_session_status")
    elif stage == "engines":
        killed_after(hooks, "settle_terminal")
    elif stage == "cleared":
        killed_after(ExecutionStore, "clear_ending_owed")


def start_worker(root):
    os.environ["OPENPROGRAM_DATA_DIR"] = root
    from openprogram.host.worker.lock import WorkerLock
    lock = WorkerLock()
    assert lock.try_acquire()
    return lock


def admit(message_id):
    return CanonicalAgentAdapter(store=default_store()).admit(
        TurnRequest(session_id=SESSION, user_text="hello", agent_id="main", source="web",
                    user_msg_id=message_id, user_already_persisted=True),
        trusted_actor={"subject": "user-1"}, user_message_id=message_id,
        assistant_message_id=f"{message_id}_reply", config_snapshot_ref=f"session:{SESSION}")


def end_a_turn(root, ending, reply, branch, stage):
    start_worker(root)
    db, store, control = default_db(), default_store(), default_control_service()
    db.create_session(SESSION, "main")
    db.append_message(SESSION, {"id": USER, "role": "user", "content": "hello"})
    admission = admit(USER)
    attempt, leased = control.attempts.lease(
        admission.execution_id, expected_version=admission.status_version, owner_id="turn")
    active, running = control.attempts.activate(
        attempt.attempt_id, generation=attempt.generation, expected_execution_version=leased.status_version)
    if reply == "open":
        db.append_message(SESSION, {"id": REPLY, "role": "assistant", "content": "partial", "status": "running",
                                    "predecessor": USER}, advance_head=False)
    db.update_session(SESSION, status="running")
    if branch == "other":
        db.append_message(SESSION, {"id": "other", "role": "user", "content": "elsewhere", "predecessor": USER})
        assert db.set_head(SESSION, "other") is not False
    kill_at(stage)
    if ending == "interrupted":
        control.recover_owner_loss(admission.execution_id, attempt_id=active.attempt_id,
                                   generation=active.generation, continuable=False)
        event_effects.settle_ending(store, admission.execution_id)
        return
    if ending == "cancelled":
        running = store.transition_execution(admission.execution_id, expected_version=running.status_version,
                                             target=ExecutionStatus.CANCELLING, reason_code="cancel.user")
    control.finish_attempt(
        attempt_id=active.attempt_id, generation=active.generation,
        expected_execution_version=running.status_version, target=ExecutionStatus(ending), outcome=ending,
        reason_code="cancel.user" if ending == "cancelled" else "agent_runner_error",
        failure_text="disk full" if ending == "failed" else None)


def restart(root):
    start_worker(root)
    db, store = default_db(), default_store()
    [execution] = store.list_for_session(SESSION)
    owed = store.ending_owed(execution.execution_id)
    recover_execution_startup()
    reconcile_interrupted_runs()
    rows = [row for row in db.get_messages(SESSION) if row["id"] != "other" and row["role"] != "user"]
    session = db.get_session(SESSION)
    found = {
        "ending": store.get_execution(execution.execution_id).status.value, "owed_before": owed,
        "owed": store.ending_owed(execution.execution_id),
        "rows": [[row["id"], row.get("status"), row.get("content")] for row in rows],
        "head": session["head_id"], "status": session["status"],
        "marked": read_at_a_start(store.tables.records, SESSION),
        "accepted": have(SESSION, "msg-2"),
    }
    db.append_message(SESSION, {"id": "msg-2", "role": "user", "content": "again", "predecessor": session["head_id"]})
    found["next"] = admit("msg-2").execution_id != execution.execution_id
    return found


def in_a_process(name, *case):
    """Run ``STAGES[name]`` in a process of its own; return its exit code, negative for a signal."""
    if sys.platform == "win32":
        code = subprocess.run([sys.executable, __file__, ending, str(folder), name, *case]).returncode
        return -code if code == KILL else code
    pid = os.fork()
    if pid:
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    in_this_process(name, *case)


def in_this_process(name, root, *case):
    code, out = 1, Path(root, name + ".json")
    try:
        found = STAGES[name](root, *case)
        Path(out).write_text(json.dumps(found))
        code = 0
    except BaseException:
        traceback.print_exc()
    finally:
        sys.stderr.flush()
        os._exit(code)


STAGES = {"first": end_a_turn, "second": restart}
ending, folder = sys.argv[1], Path(sys.argv[2])
if sys.argv[3:]:
    in_this_process(*sys.argv[3:])


def cut_off(case):
    reply, branch, stage = case
    root = folder / f"{reply}-{branch}-{stage}"
    root.mkdir()
    status = in_a_process("first", str(root), ending, reply, branch, stage)
    result = {"reply": reply, "branch": branch, "stage": stage, "killed": status == -KILL}
    assert in_a_process("second", str(root)) == 0, result
    result.update(json.loads((root / "second.json").read_text()))
    return result


cases = list(itertools.product(
    ("open", "missing"), ("own", "other"), ("commit", "row", "reply", "status", "engines", "cleared")))
if sys.platform == "win32":  # Every process loads the runtime anew there.
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(cut_off, cases))
else:
    results = list(map(cut_off, cases))
print(json.dumps(results))
'''


@pytest.mark.parametrize("ending, row_status, session_status", [
    ("failed", "error", "failed"),
    ("cancelled", "cancelled", "idle"),
    ("interrupted", "interrupted", "done"),
])
def test_an_ending_cut_off_anywhere_is_finished_by_the_next_worker(tmp_path, ending, row_status, session_status):
    program = tmp_path / "program.py"
    program.write_text(_PROGRAM, encoding="utf-8")
    root = Path(__file__).resolve().parents[3]
    run = subprocess.run(
        [sys.executable, str(program), ending, str(tmp_path)], cwd=root, capture_output=True, text=True, timeout=110,
        env={**os.environ, "PYTHONPATH": str(root), "OPENPROGRAM_DATA_DIR": str(tmp_path / "loading"),
             "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES"},
    )
    assert run.returncode == 0, run.stderr[-4000:]
    results = json.loads(run.stdout.splitlines()[-1])
    assert len(results) == 24
    for found in results:
        case = {key: found[key] for key in ("reply", "branch", "stage")}
        # An interrupted turn writes no head, so it has no such moment.
        assert found["killed"] or (ending == "interrupted" and found["stage"] == "row"), case
        inside = found["stage"] in ("row", "reply") and found["killed"]
        assert (found["owed_before"] is None) == (found["stage"] == "cleared" or inside or not found["killed"]), case
        if inside and ending != "cancelled":
            # Nothing of the ending is there, so the lost turn waits to be continued.
            reply = [["msg-1_reply", "paused", "partial"]] if found["reply"] == "open" else []
            assert (found["ending"], found["rows"], found["status"]) == ("paused", reply, "idle"), (case, found)
            assert found["head"] == ("other" if found["branch"] == "other" else "msg-1"), (case, found)
            assert found["owed"] is None and found["marked"], (case, found)
            assert found["accepted"] and found["next"], (case, found)
            continue
        assert found["ending"] == ending, case
        assert found["owed"] is None and not found["marked"], (case, found)
        if ending == "interrupted" and found["reply"] == "missing":
            assert found["rows"] == [], (case, found)
        else:
            [(reply_id, status, content)] = found["rows"]
            assert (reply_id, status) == ("msg-1_reply", row_status), (case, found)
            expected = {"open": "partial", "missing": "[error] disk full" if ending == "failed" else ""}
            assert (content or "") == expected[found["reply"]], (case, found)
        # Only the branch that waited for this reply moves onto it.
        assert found["head"] == ("other" if found["branch"] == "other"
                                 else "msg-1" if ending == "interrupted" else "msg-1_reply"), (case, found)
        assert found["status"] == session_status, (case, found)
        assert found["accepted"] and found["next"], (case, found)
