"""A process killed at any moment leaves a turn and its messages in step.

Real processes: each runs turns as fast as it can until it is killed with
SIGKILL. The records it leaves are then read as they are, before any recovery.
See docs/reference/design/runtime/session/storage.html.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_PROGRAM = r'''
import json, os, random, signal, sys, time, traceback
from pathlib import Path

SESSION = "killed-session"
# Loaded once here; every process below is a fork.
import openprogram.runtime.conversation
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
from openprogram.runtime.execution import default_control_service, default_store
from openprogram.runtime.execution.model import ExecutionStatus, TERMINAL_EXECUTION_STATUSES
from openprogram.runtime.execution.run_control import (
    mark_execution_terminal, reset_current_execution_id, set_current_execution_id)
from openprogram.state.store.record import open_record
from openprogram.state.store.session import default_store as default_db
from tests.support.run_rows import read_run_rows

ENDINGS = [ExecutionStatus.COMPLETED, ExecutionStatus.FAILED, ExecutionStatus.CANCELLED]


def one_turn(name, ending):
    db, store, control = default_db(), default_store(), default_control_service()
    message, reply = f"u{name}", f"u{name}_reply"
    before = db.get_session(SESSION).get("head_id") or "ROOT"
    admission = CanonicalAgentAdapter(store=store).admit(
        TurnRequest(session_id=SESSION, user_text="hello", agent_id="main", source="web",
                    user_msg_id=message, user_already_persisted=True),
        trusted_actor={"subject": "user-1"}, user_message_id=message, assistant_message_id=reply,
        config_snapshot_ref=f"session:{SESSION}",
        write_message=lambda: db.append_message(SESSION, {"id": message, "role": "user", "content": "hello",
                                                             "predecessor": before}))
    attempt, leased = control.attempts.lease(
        admission.execution_id, expected_version=admission.status_version, owner_id="turn")
    active, running = control.attempts.activate(
        attempt.attempt_id, generation=attempt.generation, expected_execution_version=leased.status_version)
    db.append_message(SESSION, {"id": reply, "role": "assistant", "content": "partial", "status": "running",
                                "predecessor": message})
    token = set_current_execution_id(admission.execution_id)
    try:
        db.update_node(SESSION, reply, output="the whole answer")
        mark_execution_terminal(reply, {"failed": "error"}.get(ending.value, ending.value), store=db)
    finally:
        reset_current_execution_id(token)
    if ending is ExecutionStatus.CANCELLED:
        running = store.transition_execution(admission.execution_id, expected_version=running.status_version,
                                             target=ExecutionStatus.CANCELLING, reason_code="cancel.user")
    control.finish_attempt(attempt_id=active.attempt_id, generation=active.generation,
                           expected_execution_version=running.status_version, target=ending, outcome=ending.value,
                           reason_code=None if ending is ExecutionStatus.COMPLETED else "test")


def turns(started):
    default_db().create_session(SESSION, "main")
    one_turn(f"{os.getpid()}-first", ExecutionStatus.COMPLETED)  # It loads what the others have loaded.
    open(started, "w").close()
    for number in range(10_000):
        one_turn(f"{os.getpid()}-{number}", ENDINGS[number % 3])


def as_left():
    """What the killed process left out of step."""
    db = default_db()
    executions = {row["execution_id"]: row for row in read_run_rows(db, SESSION, "executions")}
    inputs = read_run_rows(db, SESSION, "execution_inputs")
    rows = {row["id"]: row for row in db.get_messages(SESSION)}
    over = {status.value for status in TERMINAL_EXECUTION_STATUSES}
    wrong = []
    for item in inputs:
        run, reply = executions[item["execution_id"]], rows.get(item["assistant_message_id"])
        ended = {"error": "failed"}.get((reply or {}).get("status"), (reply or {}).get("status"))
        if item["user_message_id"] not in rows:
            wrong.append(["a run without its message", run["status"]])
        if (ended if ended in over else None) != (run["status"] if run["status"] in over else None):
            wrong.append(["the ends differ", run["status"], (reply or {}).get("status")])
    known = {item["user_message_id"] for item in inputs}
    wrong += [["a message without its run", id] for id in rows if id.startswith("u") and "_" not in id and id not in known]
    return {"turns": len(inputs), "wrong": wrong,
            "unfinished": sum(run["status"] not in over for run in executions.values())}


def forked(work, out=None):
    pid = os.fork()
    if pid:
        return pid
    code = 1
    try:
        found = work()
        if out is not None:
            Path(out).write_text(json.dumps(found))
        code = 0
    except BaseException:
        traceback.print_exc()
    finally:
        sys.stderr.flush()
        os._exit(code)


folder, kills, chance = Path(sys.argv[1]), int(sys.argv[2]), random.Random(int(sys.argv[3]))
os.environ["OPENPROGRAM_DATA_DIR"] = str(folder)
results = []
for number in range(kills):
    started, found = folder / f"started-{number}", folder / f"found-{number}.json"
    pid = forked(lambda: turns(started))
    while not started.exists():
        time.sleep(0.002)
    time.sleep(chance.uniform(0.0, 0.25))
    os.kill(pid, signal.SIGKILL)
    assert os.WIFSIGNALED(os.waitpid(pid, 0)[1]), "a turn failed by itself"
    assert os.waitpid(forked(as_left, found), 0)[1] == 0
    results.append(json.loads(found.read_text()))
print(json.dumps(results))
'''


def _killed(tmp_path: Path, kills: int, seed: int) -> list[dict]:
    program, state = tmp_path / "program.py", tmp_path / "state"
    program.write_text(_PROGRAM, encoding="utf-8")
    state.mkdir()
    root = Path(__file__).resolve().parents[3]
    run = subprocess.run(
        [sys.executable, str(program), str(state), str(kills), str(seed)], cwd=root, capture_output=True, text=True,
        timeout=20 + 5 * kills, env={**os.environ, "PYTHONPATH": str(root), "OPENPROGRAM_DATA_DIR": str(state),
                                     "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES"})
    assert run.returncode == 0, run.stderr[-4000:]
    return json.loads(run.stdout.splitlines()[-1])


@pytest.mark.skipif(sys.platform == "win32", reason="kills forked processes with SIGKILL")
@pytest.mark.parametrize("kills", [12, pytest.param(100, marks=[pytest.mark.slow, pytest.mark.timeout(600)])])
def test_a_killed_turn_and_its_messages_say_the_same(tmp_path, kills):
    results = _killed(tmp_path, kills, seed=kills)
    assert [found["wrong"] for found in results if found["wrong"]] == []
    assert results[-1]["turns"] > kills
    # Some were cut off inside a turn; otherwise nothing was tried.
    assert results[-1]["unfinished"] > 0
