"""What a trial's data may contain, and that nothing in it can repeat."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3

import pytest

from openprogram.operations.self_update.trial import data_copy
from openprogram.operations.self_update.trial.fake_model import MODEL_ID, PROVIDER_ID
from openprogram.runtime.execution._schema import TABLES
from openprogram.state.store.record import Record, copy
from tests.support.conversation_record import reply, user

SECRET = "sk-live-secret"
MODEL_URL = "http://127.0.0.1:9/v1"


CHAT = "chat-4"

def _row(table: str, **values) -> dict:
    """A whole row, the way the worker keeps one."""
    row = {name: "{}" if name.endswith("_json") else "x" for name in TABLES[table].required}
    row.update(created_at=1.0, updated_at=1.0, **values)
    return {name: value for name, value in row.items() if name in TABLES[table].columns}


def _execution(execution_id: str, status: str) -> dict:
    return _row("executions", execution_id=execution_id, session_id=CHAT, status=status, status_version=1,
                current_attempt_id=None if status == "completed" else "attempt-1")


def _keep(state: Path, *rows: tuple[str, dict]) -> None:
    """Put run rows into the conversation."""
    record = Record(state / "conversations" / CHAT)
    with record.write() as w:
        for table, row in rows:
            w.put(f"run.{table}", str(row[TABLES[table].key[0]]), row)
    record.close()


def _change(table: str, **values) -> tuple[str, dict]:
    return table, _row(table, **values)


def _kept(state: Path, table: str) -> dict[str, dict]:
    record = Record(state / "conversations" / CHAT)
    try:
        return record.items(f"run.{table}")
    finally:
        record.close()


@pytest.fixture
def live(tmp_path: Path) -> Path:
    state = tmp_path / "live"
    state.mkdir()
    (state / "config.json").write_text(json.dumps({
        "hooks": {"session.start": []},
        "providers": {"openai": {"enabled": True, "api_key": SECRET, "max_tokens": 5}},
        "ui": {"web_port": 18100},
        "channels": {"wechat": {"token": SECRET}},
    }))
    for name, content in {
        "auth/profile.json": SECRET, "mcp_tokens/server.json": SECRET, "mcp_servers.json": SECRET,
        "channels/wechat/state.json": SECRET, "chrome-profile/Cookies": SECRET, "runtime/current": SECRET,
        "self-updates/active.json": SECRET, "worktrees/x/file": SECRET, "logs/worker.log": SECRET,
        "recordings/a.wav": SECRET, "programs/.runtime/files/i/recordings/m/mic/00000.webm": SECRET, "worker.pid": "1", "worker.port": "18100",
        "owner.json": json.dumps({"version": 1, "principal_id": "owner/install/real"}),
        "programs/mine/program.py": "x = 1\n", "skills/s/SKILL.md": "skill\n", "program-sources.json": "{}\n",
        "agents.json": "{}\n", "projects/default/project.json": "{}\n", "projects/default/settings.json": "{}\n",
        "projects/default/secret-project-file.txt": SECRET,
    }.items():
        path = state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    agent = state / "agents" / "main" / "agent.json"
    agent.parent.mkdir(parents=True)
    agent.write_text(json.dumps({"id": "main", "model": {"provider": "openai", "id": "gpt"}, "api_key": SECRET}))
    for index in range(5):
        record = Record(state / "conversations" / f"chat-{index}", create=True)
        user(record, "m1", f"chat {index}")
        if index == 4:
            with record.write() as w:
                w.put("document", "jobs.json", json.dumps({"version": 1, "jobs": {"a": {"status": "running"}, "b": {"status": "completed"}}}))
                for execution in (_execution("running-1", "running"), _execution("finished-1", "completed")):
                    w.put("run.executions", execution["execution_id"], execution)
            node = reply(record, "m2")
            with record.write() as w:
                w.add_text(node, w.open_part(node, "text"), "So f", 0)
        record.rest()
        record.close()
        moment = 1000 + index
        os.utime(state / "conversations" / f"chat-{index}" / "record.sqlite", (moment, moment))
    for name in ("catalog.sqlite", "search.sqlite"):
        sqlite3.connect(state / name).execute("CREATE TABLE t (x)").connection.close()
    connection = sqlite3.connect(state / "processes.db")
    connection.execute("CREATE TABLE processes (id TEXT, pid INTEGER)")
    connection.execute("INSERT INTO processes VALUES ('p', 123)")
    connection.commit()
    connection.close()
    return state


def test_credentials_and_live_state_are_never_copied(live, tmp_path):
    target = tmp_path / "copy"
    data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    for name in ("auth", "mcp_tokens", "mcp_servers.json", "channels", "chrome-profile", "runtime", "self-updates",
                 "worktrees", "logs", "recordings", "programs/.runtime/files", "worker.pid", "worker.port"):
        assert not (target / name).exists(), name
    assert not (target / "catalog.sqlite").exists() and not (target / "search.sqlite").exists()     # the trial makes them
    everything = "".join(path.read_text(errors="replace") for path in target.rglob("*")
                         if path.is_file() and not path.name.endswith(".db"))
    assert SECRET not in everything
    assert {name.name for name in (target / "projects" / "default").iterdir()} == {"project.json", "settings.json"}
    assert not (target / "projects" / "default" / "secret-project-file.txt").exists()


def test_the_config_has_no_hooks_and_one_loopback_model_as_default(live, tmp_path):
    target = tmp_path / "copy"
    data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    config = json.loads((target / "config.json").read_text())
    assert "hooks" not in config and "ui" not in config
    assert config["providers"]["openai"] == {"enabled": True, "max_tokens": 5}
    assert config["providers"][PROVIDER_ID]["base_url"] == MODEL_URL
    assert config["last_used_model"] == {"provider": PROVIDER_ID, "model": MODEL_ID}
    assert config["execution"]["auto_resume_window_seconds"] == 0
    agent = json.loads((target / "agents" / "main" / "agent.json").read_text())
    assert agent["model"] == {"provider": PROVIDER_ID, "id": MODEL_ID} and "api_key" not in agent


def test_only_the_last_three_conversations_are_copied(live, tmp_path):
    target = tmp_path / "copy"
    report = data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    assert set(report.conversations) == {"chat-2", "chat-3", "chat-4"}
    assert {path.name for path in (target / "conversations").iterdir()} == {"chat-2", "chat-3", "chat-4"}


def test_a_fresh_owner_is_generated(live, tmp_path):
    target = tmp_path / "copy"
    data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    owner = json.loads((target / "owner.json").read_text())
    assert owner["principal_id"].startswith("owner/install/") and owner["principal_id"] != "owner/install/real"


def _everything_in(folder: Path) -> dict[str, tuple[bytes, int]]:
    return {path.relative_to(folder).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns) for path in folder.rglob("*") if path.is_file()}


def test_a_running_row_in_the_source_is_never_resumed(live, tmp_path):
    target = tmp_path / "copy"
    before = _everything_in(live)
    report = data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    assert report.sanitized["executions"] == 1
    rows = _kept(target, "executions")
    assert rows["running-1"]["status"] == "interrupted" and rows["running-1"]["current_attempt_id"] is None
    assert rows["finished-1"]["status"] == "completed"
    # The source keeps running; only the copy changed, and no file was left beside the original.
    assert _everything_in(live) == before


def test_a_reply_that_was_being_written_ends_in_the_copy_with_what_had_arrived(live, tmp_path):
    target = tmp_path / "copy"
    assert data_copy.copy_state(live, target, model_base_url=MODEL_URL).sanitized["messages"] == 1
    record = Record(target / "conversations" / CHAT)
    node, part = record.node("m2"), record.parts("m2")[0]
    assert (node.status, part.text, part.open) == ("interrupted", "So f", False)
    record.close()


def test_what_only_the_journal_of_a_conversation_in_use_holds_is_copied_too(live, tmp_path):
    record = Record(live / "conversations" / CHAT)
    with record.write() as w:
        w.put("field", "title", "in the journal only")
    assert os.path.getsize(record.path + "-wal")
    data_copy.copy_state(live, tmp_path / "copy", model_base_url=MODEL_URL)
    copied = Record(tmp_path / "copy/conversations" / CHAT)
    assert copied.item("field", "title") == "in the journal only" and copied.is_whole()
    copied.close(), record.close()


def test_the_files_of_a_conversation_are_copied_and_its_other_records_are_not(live, tmp_path):
    folder = live / "conversations" / CHAT
    for name in ("files/ab.txt", "work/attachments/n.txt", "file-undo/blobs/ff", "record.damaged-1.sqlite"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(name)
    copied = Path(data_copy.copy_state(live, tmp_path / "copy", model_base_url=MODEL_URL).state_dir) / "conversations" / CHAT
    assert {path.relative_to(copied).as_posix() for path in copied.rglob("*") if path.is_file()} == {
        "record.sqlite", "record.lock", "files/ab.txt", "work/attachments/n.txt", "file-undo/blobs/ff"}


def test_every_kind_of_unfinished_run_row_ends(live, tmp_path):
    _keep(live,
              _change("attempts", attempt_id="a1", execution_id="running-1", generation=1, status="active"),
              _change("execution_waits", wait_id="w1", execution_id="running-1", status="open", generation=1),
              _change("commands", command_id="c1", execution_id="running-1", status="accepted"),
              _change("effects", effect_id="f1", execution_id="running-1", status="dispatched"),
              _change("execution_resource_intents", intent_id="i1", execution_id="running-1", state="pending"),
              _change("job_admissions", admission_id="d1", job_id="running-1", session_id=CHAT, state="queued"),
              _change("job_finalizations", job_id="running-1", session_id=CHAT, state="pending"),
              _change("usage_reservations", reservation_id="r1", job_id="running-1", session_id=CHAT, state="reserved"))
    target = tmp_path / "copy"
    report = data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    for name in ("attempts", "waits", "commands", "effects", "resource_intents", "admissions", "finalizations",
                 "reservations"):
        assert report.sanitized[name] == 1, name
    assert _kept(target, "attempts")["a1"]["status"] == "ended"
    assert _kept(target, "execution_waits")["w1"]["status"] == "cancelled"
    assert _kept(target, "commands")["c1"]["status"] == "rejected"
    assert _kept(target, "effects")["f1"]["status"] == "not_committed"
    assert _kept(target, "execution_resource_intents")["i1"]["state"] == "applied"
    assert _kept(target, "job_admissions")["d1"]["state"] == "released"
    assert _kept(target, "job_finalizations")["running-1"]["state"] == "completed"
    assert _kept(target, "usage_reservations")["r1"]["state"] == "released"


def _event(sequence: int, kind: str, payload: dict) -> tuple[str, dict]:
    return "execution_events", {
        "sequence": sequence, "execution_id": "running-1", "execution_sequence": sequence, "execution_version": 1,
        "kind": kind, "payload_json": json.dumps(payload), "created_at": 1.0, "schema_version": 1}


def test_only_an_unsettled_restart_intent_is_removed(live, tmp_path):
    _keep(live, _event(1, "execution.restart.requested", {}),
          _event(2, "execution.restart.settled", {"request_sequence": 1}),
          _event(3, "execution.restart.requested", {}))
    target = tmp_path / "copy"
    report = data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    assert report.sanitized["restart_intents"] == 1
    assert sorted(_kept(target, "execution_events")) == ["1", "2"]


def test_run_state_that_stays_unfinished_stops_the_trial(live, tmp_path, monkeypatch):
    from openprogram.state.store.record import write

    put = write.Write.put
    monkeypatch.setattr(write.Write, "put", lambda w, space, key, value, **more: (
        None if space == "run.executions" else put(w, space, key, value, **more)))
    with pytest.raises(data_copy.DataCopyError, match="executions"):
        data_copy.copy_state(live, tmp_path / "copy", model_base_url=MODEL_URL)


def test_the_revisions_beside_the_conversations_are_copied(live, tmp_path):
    (live / "revisions.jsonl").write_text(json.dumps({"rows": []}) + "\n")
    target = tmp_path / "copy"
    data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    assert (target / "revisions.jsonl").read_text() == (live / "revisions.jsonl").read_text()


def test_a_damaged_conversation_stops_the_trial(live, tmp_path):
    (live / "conversations" / CHAT / "record.sqlite").write_bytes(b"not a record" * 1000)
    with pytest.raises(data_copy.DataCopyError, match=CHAT):
        data_copy.copy_state(live, tmp_path / "copy", model_base_url=MODEL_URL)


def test_what_is_no_conversation_does_not_count_as_one(live, tmp_path):
    for name in (".deleted", ".trash/chat-9", ".converting/chat-8", "leftover"):
        (live / "conversations" / name).mkdir(parents=True)
    for name in (".trash/chat-9", ".converting/chat-8"):
        copy(Record(live / "conversations/chat-0"), live / "conversations" / name / "record.sqlite")
    report = data_copy.copy_state(live, tmp_path / "copy", model_base_url=MODEL_URL)
    assert set(report.conversations) == {"chat-2", "chat-3", "chat-4"}


def test_queued_jobs_and_live_processes_end_in_the_copy(live, tmp_path):
    target = tmp_path / "copy"
    report = data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    assert report.sanitized["jobs"] == 1 and report.sanitized["processes"] == 1
    record = Record(target / "conversations" / CHAT)
    jobs = json.loads(record.item("document", "jobs.json"))["jobs"]
    record.close()
    assert jobs["a"]["status"] == "cancelled" and jobs["b"]["status"] == "completed"
    connection = sqlite3.connect(target / "processes.db")
    assert connection.execute("SELECT COUNT(*) FROM processes").fetchone() == (0,)
    connection.close()


def test_run_state_in_a_form_that_is_not_known_stops_the_trial(live, tmp_path):
    record = Record(live / "conversations" / CHAT)
    with record.write() as w:
        w.put("run.change", "1", [{"t": "executions", "r": _execution("running-2", "running")}])
    record.close()
    with pytest.raises(data_copy.DataCopyError, match="run.change"):
        data_copy.copy_state(live, tmp_path / "copy", model_base_url=MODEL_URL)


def test_the_owners_live_browser_pages_end_in_the_copy_so_the_trials_start_rewrites_nothing(live, tmp_path,
                                                                                           monkeypatch):
    from openprogram.operations.self_update.trial import schema_guard
    import openprogram.programs.applications.browser.pages as pages

    store = pages.BrowserResourceStore(live / "session-resources.db")
    store.retain(page_key="page:owner:1", window_id="win", tab_id="tab", title="Docs", target="https://example.com/",
                 connection_generation=3, session_id="chat", conversation_session_id="chat", live=True)
    target = tmp_path / "copy"
    report = data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    assert report.sanitized["browser_pages"] == 1
    before = schema_guard.snapshot(target / "session-resources.db")
    monkeypatch.setattr(pages, "_PROCESS_INCARNATION", "trialworker1")
    page = pages.BrowserResourceStore(target / "session-resources.db").get_resource("page:owner:1")
    assert page["lifecycle"] == "unavailable" and not int(page["live"])
    assert schema_guard.compare_database("session-resources.db", target / "session-resources.db", before) == []


def test_a_database_past_the_limit_is_sampled_and_reported(live, tmp_path):
    big = sqlite3.connect(live / "usage.db")
    big.execute("CREATE TABLE usage (id INTEGER PRIMARY KEY, payload TEXT)")
    big.executemany("INSERT INTO usage (payload) VALUES (?)", [("x" * 100,) for _ in range(5000)])
    big.commit()
    big.close()
    target = tmp_path / "copy"
    limit = sum(path.stat().st_size for path in live.glob("*.db") if path.name != "usage.db")
    report = data_copy.copy_state(live, target, model_base_url=MODEL_URL, database_limit=limit)
    assert report.sampled == ["usage.db"]
    connection = sqlite3.connect(target / "usage.db")
    assert connection.execute("SELECT COUNT(*) FROM usage").fetchone() == (data_copy.SAMPLE_ROWS,)
    connection.close()
    usage = next(item for item in report.databases if item.name == "usage.db")
    assert usage.scale == 5000 / data_copy.SAMPLE_ROWS


def test_a_database_that_cannot_be_sampled_stops_with_a_reason(live, tmp_path):
    (live / "broken.db").write_bytes(b"this is not a database")
    target = tmp_path / "copy"
    with pytest.raises(data_copy.DataCopyError):
        data_copy.copy_state(live, target, model_base_url=MODEL_URL, database_limit=0)


def test_nested_non_sqlite_db_file_copies_as_ordinary_file(live, tmp_path):
    nested = live / "programs" / "ext" / "cache.db"
    nested.parent.mkdir(parents=True, exist_ok=True)
    nested.write_bytes(b"leveldb-manifest-bytes")
    target = tmp_path / "copy"

    data_copy.copy_state(live, target, model_base_url=MODEL_URL)
    assert (target / "programs" / "ext" / "cache.db").read_bytes() == b"leveldb-manifest-bytes"
