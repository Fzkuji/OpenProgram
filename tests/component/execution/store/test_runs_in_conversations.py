"""The rows of runs lie in the records of their conversations, and the catalog says where to look."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from openprogram.runtime.execution import ExecutionStore
from openprogram.runtime.execution._schema import TABLES
from openprogram.runtime.execution.model import TERMINAL_EXECUTION_STATUSES, CapabilitySet, ExecutionStatus
from openprogram.runtime.execution.store.run_tables import GLOBAL_TABLES, LOGGED_EVENT_KINDS, RunRecords, RunTables
from openprogram.state.store.catalog import purge
from openprogram.state.store.record import copy, open_record, put_in_place, run_rows, write as record_write
from tests.support.run_rows import read_at_a_start, read_run_rows, write_run_rows

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def records(tmp_path, monkeypatch) -> RunRecords:
    return ExecutionStore(tmp_path / "execution.sqlite3").tables.records


def _store(records: RunRecords) -> ExecutionStore:
    store = ExecutionStore(records.root.with_suffix(".sqlite3"))
    store.create_revision(revision_id="rev", manifest={"entrypoint": "agent"})
    return store


def _reads(monkeypatch) -> list[str]:
    """The conversations whose rows are read from the record, from now on.

    Windows gives commits that follow each other closely one time, so there the
    record is asked at each look for what changed since the last one: such a
    question counts when it finds a row."""
    read, found_in = RunRecords.read, []

    def reads(self, session_id, tables, after):
        found = read(self, session_id, tables, after)
        if os.name != "nt" or after == 0 or found is None or found[1]:
            found_in.append(session_id)
        return found

    monkeypatch.setattr(RunRecords, "read", reads)
    return found_in


def _started_anew(records: RunRecords) -> RunTables:
    return RunTables(RunRecords(records.root))


def test_the_session_store_is_compared_with_the_profile_once(tmp_path, monkeypatch):
    from openprogram.state.store import session

    mine, other = (type("Store", (), {"root_path": folder / "projects"})() for folder in (tmp_path / "mine", tmp_path / "other"))
    now = [mine]
    monkeypatch.setattr(session, "default_store", lambda: now[0])
    resolved, resolve = [], Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *args, **named: resolved.append(self) or resolve(self, *args, **named))
    records = RunRecords(tmp_path / "mine", of_profile=True)
    assert all(records.sessions is mine for _ in range(5)) and len(resolved) == 2
    now[0] = other      # a store of another profile is not taken for this one's
    own = records.sessions
    assert own is not other and own.root_path == tmp_path / "mine" / "projects"
    now[0] = mine
    assert records.sessions is mine


def _runs(records: RunRecords, session_id: str, status: str = "completed", number: int = 1) -> str:
    """One run of a conversation, written the way another process writes it."""
    if records.sessions.get_session(session_id) is None:
        records.sessions.create_session(session_id, "main")
    execution_id = f"{session_id}-e{number}"
    write_run_rows(records.sessions, session_id, [
        ("runs", {"run_id": f"{session_id}-r", "session_id": session_id, "created_at": 1.0, "updated_at": 1.0}),
        ("executions", {"execution_id": execution_id, "run_id": f"{session_id}-r", "session_id": session_id,
                        "revision_id": "rev", "status": status, "status_version": 1, "created_at": 1.0, "updated_at": 1.0,
                        **dict.fromkeys(("owner_lease_json", "safe_point_json", "effect_summary_json"), "{}"),
                        "capabilities_json": json.dumps(CapabilitySet().to_dict())}),
        ("execution_audit_events", {"audit_id": f"{execution_id}-audit", "execution_id": execution_id, "sequence": 1,
                                    "kind": "x", "payload_json": "{}", "occurred_at": 1.0}),
    ])
    return execution_id


# -- what the store below and the converter know of the run tables ------------


def test_the_record_and_the_converter_name_the_states_and_tables_of_the_execution_model():
    from openprogram.operations.convert_records.old_log import RUN_TABLES

    assert run_rows.ENDED == {status.value for status in TERMINAL_EXECUTION_STATUSES}
    assert {run_rows.RESTART_REQUESTED, run_rows.RESTART_SETTLED} == LOGGED_EVENT_KINDS
    assert {space.removeprefix(run_rows.PREFIX) for space in run_rows.UNFINISHED} <= set(TABLES) - GLOBAL_TABLES
    assert set(RUN_TABLES) == set(TABLES) - GLOBAL_TABLES
    assert {table: key for table, (key, _unique) in RUN_TABLES.items()} == {table: TABLES[table].key for table in RUN_TABLES}


# -- the start ----------------------------------------------------------------


@pytest.mark.parametrize("finished", [3, 30])
def test_a_start_reads_the_conversations_the_catalog_names_and_no_other(records, monkeypatch, finished):
    for number in range(finished):
        _runs(records, f"over{number}")
        assert not read_at_a_start(records, f"over{number}")
    _runs(records, "running", "running")
    asked = _reads(monkeypatch)
    fresh = _started_anew(records)
    assert asked == ["running"]
    # A finished one is found by its name, and read once.
    for _ in range(3):
        fresh.ensure_execution("over1-e1")
        assert fresh.handle.get("executions", "over1-e1")["status"] == "completed"
    assert asked == ["running", "over1"]


def test_a_conversation_the_catalog_does_not_name_is_found_by_the_comparison(records):
    execution_id = _runs(records, "lost", "running")
    read_at_a_start(records, "lost")
    catalog = records.sessions.catalog
    catalog.note(lambda w: [w.sql(f"DELETE FROM {table}") for table in ("unfinished", "execution", "open")])
    assert _started_anew(records).handle.get("executions", execution_id) is None
    catalog.compare()
    assert records.session_of(execution_id) == "lost"
    assert _started_anew(records).handle.get("executions", execution_id)["status"] == "running"


# -- conversations with other names -------------------------------------------


def test_the_runs_of_a_program_without_a_conversation_have_a_folder_every_system_can_make(records):
    store = _store(records)
    created = store.create_execution(session_id="app:Draw it", run_id="r", revision_id="rev")
    folder = Path(open_record("app:Draw it", root=records.sessions.conversations_path).folder)
    assert not set(folder.name) & set('<>:"/\\|?*') and folder.is_dir()
    assert _started_anew(records).handle.get("executions", created.execution_id)["session_id"] == "app:Draw it"


# -- what belongs to no conversation ------------------------------------------


def test_revisions_and_budgets_outlive_the_catalog(records):
    tables = RunTables(records)
    with tables.transaction() as handle:
        handle.insert("budget_scopes", {"budget_scope_id": "b", "scope_kind": "session", "session_id": "s", "created_at": 1.0})
        handle.insert("revisions", {**{column: "x" for column in TABLES["revisions"].required}, "revision_id": "one"})
    from openprogram.state.store.record import close_all
    close_all()
    folder = records.sessions.conversations_path
    gone = [path for path in (*folder.parent.glob("catalog*"), *folder.glob("catalog*"))]
    assert gone
    for path in gone:
        path.unlink()
    fresh = _started_anew(records)
    assert fresh.handle.get("budget_scopes", "b") and fresh.handle.get("revisions", "one")


# -- several processes --------------------------------------------------------

_ADDS = """
import sys
from openprogram.runtime.execution.store.run_tables import RunRecords, RunTables
tables = RunTables(RunRecords(sys.argv[1]))
for _ in range(int(sys.argv[2])):
    tables.ensure_session("s")
    with tables.transaction(durable=False) as handle:
        row = handle.get("executions", "s-e1")
        handle.update("executions", {"status_version": row["status_version"] + 1}, execution_id="s-e1")
"""


def test_two_processes_change_one_run_and_no_change_is_lost(records):
    _runs(records, "s", "running")
    running = [subprocess.Popen([sys.executable, "-c", _ADDS, str(records.root), "60"], cwd=ROOT, stderr=subprocess.PIPE,
                                env={**os.environ, "PYTHONPATH": str(ROOT)}) for _ in range(2)]
    for process in running:
        said = process.communicate(timeout=60)[1]
        assert process.returncode == 0, said.decode()[-3000:]
    [row] = read_run_rows(records.sessions, "s", "executions")
    assert row["status_version"] == 121


_NAMES_REVISIONS = """
import sys
from pathlib import Path
from openprogram.runtime.execution import ExecutionStore
from openprogram.runtime.execution.store.run_tables import RunRecords
store = ExecutionStore(Path(sys.argv[1]) / "executions.db", records=RunRecords(sys.argv[1]))
print("ready", flush=True)
sys.stdin.readline()
for number in range(int(sys.argv[2])):
    store.create_revision(manifest={"program": number})
"""


def test_two_processes_name_the_same_revision(records):
    """Two runs of a program start at once: whoever comes second finds the revision of the first."""
    running = [subprocess.Popen([sys.executable, "-c", _NAMES_REVISIONS, str(records.root), "150"], cwd=ROOT,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env={**os.environ, "PYTHONPATH": str(ROOT)}) for _ in range(2)]
    for process in running:
        assert process.stdout.readline().strip() == b"ready"
    for process in running:
        process.stdin.write(b"go\n")
        process.stdin.flush()
    for process in running:
        said = process.communicate(timeout=60)[1]
        assert process.returncode == 0, said.decode()[-3000:]
    assert len(_started_anew(records).handle.rows("revisions")) == 150


def test_who_expects_an_older_state_is_refused_after_another_process_changed_it(records):
    execution_id = _runs(records, "s", "running")
    store = _store(records)
    known = store.get_execution(execution_id)
    [row] = read_run_rows(records.sessions, "s", "executions")
    write_run_rows(records.sessions, "s", [("executions", {**row, "status": "cancelled", "status_version": 2})])
    with pytest.raises(Exception, match="version|status"):
        store.transition_execution(execution_id, expected_version=known.status_version, target=ExecutionStatus.FAILED)
    assert store.get_execution(execution_id).status is ExecutionStatus.CANCELLED


def test_audit_numbers_of_two_conversations_do_not_meet(records):
    for session_id in ("a", "b"):
        _runs(records, session_id, "running")
    fresh = _started_anew(records)
    assert [row["audit_id"] for row in fresh.handle.rows("execution_audit_events", order="audit_id")] == [
        "a-e1-audit", "b-e1-audit"]


# -- texts --------------------------------------------------------------------


def test_a_purged_message_takes_the_texts_its_run_was_asked_with(records):
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter

    store = _store(records)
    sessions = records.sessions
    sessions.create_session("s", "main")
    kept = {}
    for number, text in enumerate(("keep this", "forget zircon")):
        message = {"id": f"u{number}", "role": "user", "content": text, "predecessor": f"u{number - 1}" if number else "ROOT"}
        kept[f"u{number}"] = store.admit_execution(
            session_id="s", revision_id="rev", user_message_id=f"u{number}", assistant_message_id=f"u{number}_reply",
            input_ref="turn", input_hash="0", entrypoint="agent", trusted_actor={"subject": "owner"},
            config_snapshot_ref="session:s", agent_turn_payload=CanonicalAgentAdapter.payload_for(
                TurnRequest(session_id="s", user_text=text, agent_id="main", source="web", user_msg_id=f"u{number}")),
            write_message=lambda: sessions.append_message("s", message)).execution_id
    record = open_record("s", root=sessions.conversations_path)
    before = {table: len(read_run_rows(sessions, "s", table)) for table in ("executions", "execution_agent_turn_inputs")}
    purge(record, ["u1"])
    record.rest()
    assert before == {"executions": 2, "execution_agent_turn_inputs": 2}
    assert len(read_run_rows(sessions, "s", "executions")) == 2
    assert [row["execution_id"] for row in read_run_rows(sessions, "s", "execution_agent_turn_inputs")] == [kept["u0"]]
    for path in Path(record.folder).rglob("*"):
        assert not path.is_file() or b"zircon" not in path.read_bytes(), path


# -- the cost -----------------------------------------------------------------


def test_a_record_nobody_wrote_is_not_read_again(records, monkeypatch):
    _runs(records, "s", "running")
    tables = _started_anew(records)
    asked = _reads(monkeypatch)
    for _ in range(50):
        tables.ensure_session("s")
    assert asked == []
    _runs(records, "s", "running", number=2)
    for _ in range(50):
        tables.ensure_session("s")
    assert asked == ["s"]
    assert tables.handle.count("executions", session_id="s") == 2


@pytest.mark.skipif(os.name != "nt", reason="only there a record is asked at each look")
def test_changes_that_bear_the_same_time_are_all_seen(records, monkeypatch):
    """A journal that was folded is written over at the same size, and times on Windows move in steps."""
    _runs(records, "s", "running")
    tables = _started_anew(records)
    [row] = read_run_rows(records.sessions, "s", "executions")
    monkeypatch.setattr(RunRecords, "content_of", lambda self, _session_id: ((1, 1, 1), (2, 2, 2)))
    for version in (2, 3, 4):
        write_run_rows(records.sessions, "s", [("executions", {**row, "status_version": version})])
        tables.ensure_session("s")
        assert tables.handle.get("executions", "s-e1")["status_version"] == version


@pytest.mark.parametrize("read_only", [True, False])
def test_a_change_in_the_millisecond_of_a_transaction_here_is_seen(records, monkeypatch, read_only):
    """A transaction that changes no row leaves no stamp, and another process may write in the same millisecond."""
    _runs(records, "s", "running")
    tables = _started_anew(records)
    [row] = read_run_rows(records.sessions, "s", "executions")
    at = record_write.now() + 1000
    monkeypatch.setattr(record_write, "now", lambda: at)
    monkeypatch.setattr("openprogram.state.store.record.record.now", lambda: at)
    with tables.transaction() as handle:
        assert handle.get("executions", "s-e1")["status_version"] == 1
        if not read_only:
            handle.update("executions", {"status_version": 2}, execution_id="s-e1")
    write_run_rows(records.sessions, "s", [("executions", {**row, "status_version": 3})])
    tables.ensure_session("s")
    assert tables.handle.get("executions", "s-e1")["status_version"] == 3


@pytest.mark.parametrize("written_since", [False, True])
def test_the_runs_of_a_record_that_was_put_back_are_those_in_it(records, tmp_path, written_since):
    """A backup has older stamps than what was read here, and rows it lacks are gone."""
    _runs(records, "s", "running")
    tables = _started_anew(records)
    record = open_record("s", root=records.sessions.conversations_path)
    copy(record, tmp_path / "backup.sqlite")
    [row] = read_run_rows(records.sessions, "s", "executions")
    write_run_rows(records.sessions, "s", [("executions", {**row, "status": "completed", "status_version": 2})])
    _runs(records, "s", "running", number=2)
    tables.ensure_session("s")
    assert tables.handle.count("executions", session_id="s") == 2
    with tables.transaction() as handle:
        handle.insert("execution_events", {"execution_id": "s-e1", "execution_sequence": 1, "kind": "execution.live",
                                           "payload_json": "{}", "created_at": 1.0, "schema_version": 1})
    put_in_place(tmp_path / "backup.sqlite", record.path)
    if written_since:
        _runs(records, "s", "running", number=3)
    tables.ensure_session("s")
    found = {row["execution_id"]: row["status"] for row in tables.handle.rows("executions", session_id="s")}
    assert found == {"s-e1": "running", **({"s-e3": "running"} if written_since else {})}
    assert tables.handle.count("execution_audit_events", execution_id="s-e2") == 0
    assert tables.handle.count("execution_events", execution_id="s-e1") == 1      # the live feed is of this process


def test_a_change_writes_one_row_however_many_runs_the_conversation_had(records):
    for number in range(200):
        _runs(records, "s", number=number)
    tables = _started_anew(records)
    tables.ensure_session("s")
    stamp = records.sessions.read_run_rows("s", ("executions",))[0]
    with tables.transaction() as handle:
        handle.update("executions", {"status_version": 2}, execution_id="s-e7")
    assert [key for _table, key, _row in records.sessions.read_run_rows("s", tuple(TABLES), stamp)[1]] == ["s-e7"]


def test_a_reader_does_not_wait_for_a_long_write_of_another_conversation(records):
    _runs(records, "s")
    records.sessions.create_session("other", "main")
    tables = _started_anew(records)
    inside, release = threading.Event(), threading.Event()

    def hold():
        with records.sessions.writing_run_rows("other", [], wait=5):
            inside.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert inside.wait(10)
        tables.ensure_execution("s-e1")
        assert tables.handle.get("executions", "s-e1") is not None and thread.is_alive()
    finally:
        release.set()
        thread.join(10)
