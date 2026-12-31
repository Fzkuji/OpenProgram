"""The jobs of the bulk process for the records, and what the Worker does with their answers."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Iterator
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import pytest

from openprogram.host._platform.filesystem import write_json_atomic
from openprogram.operations.convert_records import conversion, convert_some, waiting
from openprogram.operations.utility_host import conversations, jobs, service, upkeep
from openprogram.operations.utility_host.service import JobFailed, UtilityHost
from openprogram.state.store.catalog import catalog as catalog_module
from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.catalog.removal import delete
from openprogram.state.store.record import Record, close_all, old_form, open_record, removal
from openprogram.state.store.record.salvage import DAMAGED
from openprogram.state.store.session.session_store import SessionStore
from tests.support.conversation_record import raw, texts, user
from tests.support.old_conversations import folder, unpack


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    yield tmp_path / "state" / "conversations"
    close_all()


def _conversation(root: Path, id: str, *words: str) -> Record:
    record = open_record(id, create=True, root=root)
    with record.write() as w:
        w.put("field", "created", 1)
    for at, text in enumerate(words):
        user(record, f"{id}{at}", text)
    record.rest()
    open_catalog(root).update(record)
    return record


def _keep(root: Path, seconds: float = 60) -> list[str]:
    repaired = []
    while (answer := upkeep.keep(str(root), seconds))["more"]:
        repaired += answer["repaired"]
    return repaired + answer["repaired"]


def _later(monkeypatch: pytest.MonkeyPatch, milliseconds: int) -> None:
    now = upkeep._now
    monkeypatch.setattr(upkeep, "_now", lambda: now() + milliseconds)


def test_a_message_deleted_a_day_ago_is_purged_and_a_younger_one_can_come_back(root: Path) -> None:
    record = _conversation(root, "c", "keep this", "forget zircon", "perhaps topaz")
    day = 24 * 3600
    with record.write() as w:
        for id, key, age in (("c1", "one", day + 60), ("c2", "two", day - 600)):
            w.set(w.find(id), hidden=True)
            w.operation(f"deletion:{key}", "deletion", nodes=[w.find(id)], created_at=time.time() - age, deleted=[id])
    record.rest()
    said = json.dumps({"ts": 1.0, "type": "chat.before_send", "payload": {"text": "forget zircon"}}) + "\n"
    refused = json.dumps({"ts": 2.0, "type": "sandbox.violation", "metadata": {"session": "c"},
                          "payload": {"session_id": "c", "tool": "bash", "args": {"command": "echo zircon"}}}) + "\n"
    (root / "c" / "events.jsonl.1").write_text(said, encoding="utf-8")
    (root / "c" / "events.jsonl").write_text(refused + said, encoding="utf-8")
    _keep(root)
    log = root / "c" / "events.jsonl"
    assert [path.name for path in log.parent.glob("events.jsonl*")] == [log.name]
    assert json.loads(log.read_text(encoding="utf-8")) == {
        "ts": 2.0, "type": "sandbox.violation", "payload": {"session_id": "c", "tool": "bash", "reason_code": "SANDBOX_VIOLATION", "layer": "sandbox"}}
    record = open_record("c", root=root)
    assert record.node("c1").status == "purged" and record.node("c2").status == "done"
    assert {key: (op["state"], bool(op["facts"])) for key, op in record.items("op").items()} == {
        "deletion:one": ("purged", False), "deletion:two": ("done", True)}
    record.rest()
    assert b"zircon" not in raw(root / "c") and b"topaz" in raw(root / "c")


def test_a_deletion_that_was_undone_or_does_not_say_when_it_was_made_purges_nothing(root: Path) -> None:
    record = _conversation(root, "c", "keep this")
    with record.write() as w:
        w.operation("deletion:one", "deletion", nodes=[w.find("c0")], deleted=["c0"])
        w.operation("deletion:two", "deletion", created_at=1.0)
        w.settle("deletion:two", "undone")
    record.rest()
    _keep(root)
    assert open_record("c", root=root).node("c0").status == "done"


def test_what_a_killed_writer_or_purge_did_not_tell_the_catalog_is_in_it_within_the_hour(
        root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    written, purged = _conversation(root, "w", "said"), _conversation(root, "p", "forget zircon", "and topaz")
    _keep(root)     # the first time everything is compared
    _later(monkeypatch, upkeep.LOOK_EVERY)
    user(written, "later", "said later")
    removal.purge(purged, ["p0", "p1"])       # the record's own half only
    with purged.write() as w:
        w.put("clean", "files", [])
    for record in (written, purged):
        record.rest()
    _keep(root)
    catalog = open_catalog(root)
    assert catalog.conversation("w").messages == 2
    catalog.rest()
    assert b"topaz" not in (root.parent / "catalog.sqlite").read_bytes()
    assert catalog.compare().changed == []


def test_a_purge_that_a_reader_held_up_is_ended(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = _conversation(root, "c", "forget zircon", "keep this")
    monkeypatch.setattr(removal, "_clean", lambda _record: False)
    assert not removal.purge(record, ["c0"]) and record.items("clean")
    monkeypatch.undo()
    record.rest()
    _keep(root)
    assert b"zircon" not in raw(root / "c") and open_record("c", root=root).items("clean") == {}


def test_the_search_index_of_the_former_program_goes_when_no_old_conversation_waits(
        root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _conversation(root, "c", "keep this")
    projects = root.parent / "projects"
    projects.mkdir()
    index = [projects / f"search_index.sqlite{end}" for end in ("", "-wal", "-shm")]
    beside = projects / "somebody's search_index.sqlite"
    for path in (*index, beside):
        path.write_text("text of a message")
    with monkeypatch.context() as patch:
        patch.setattr(old_form, "due", lambda _root: 0.0)
        _keep(root)
    assert all(path.exists() for path in index)
    _keep(root)
    assert list(projects.iterdir()) == [beside]
    assert open_record("c", root=root).node("c0").status == "done"


def test_a_deletion_that_was_killed_is_ended(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = _conversation(root, "c", "forget zircon")
    monkeypatch.setattr(removal, "_empty", lambda _record: False)
    removal.delete(record)
    monkeypatch.undo()
    assert (root / "c").exists()
    _keep(root)
    assert not (root / "c").exists() and open_catalog(root).conversation("c") is None


def _damage(root: Path, id: str) -> None:
    path = root / id / "record.sqlite"
    with open(path, "r+b") as file:
        file.seek(4096 * 2)
        file.write(b"\xff" * 4096)


def test_a_file_is_checked_after_its_writer_was_killed_and_repaired(root: Path) -> None:
    record = _conversation(root, "c", *(f"message {at} " * 40 for at in range(40)))
    _conversation(root, "d", "whole")
    _keep(root)
    with open_catalog(root)._transaction(open_catalog(root)._begin_write) as w:
        w.sql("INSERT INTO open(conversation, process, since) VALUES('c', 'dead', 1)")
    open_catalog(root).settled(record, lambda process: process != "dead")
    record.close()
    close_all()
    _damage(root, "c")
    assert open_catalog(root).to_check() == ["c"]
    assert _keep(root) == ["c"]
    assert open_catalog(root).to_check() == [] and Record(root / "c").is_whole()
    assert list((root / "c").glob(f"{DAMAGED}*")) and texts(open_record("d", root=root)) == ["whole"]


def test_a_check_another_process_was_in_the_way_of_is_made_again(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _conversation(root, "c", "said")
    open_catalog(root).note(lambda w: catalog_module.set_state(w, "check/c", 1))
    visit = upkeep.visit
    monkeypatch.setattr(upkeep, "visit", lambda *_asked: (_ for _ in ()).throw(upkeep.Busy("held")))
    _keep(root)
    assert open_catalog(root).to_check() == ["c"]
    monkeypatch.setattr(upkeep, "visit", visit)
    _keep(root)
    assert open_catalog(root).to_check() == []


def test_every_file_is_checked_once_a_month_and_the_list_once_a_week(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for id in "abc":
        _conversation(root, id, "said")
    checked: list[str] = []
    compared: list[None] = []
    monkeypatch.setattr(upkeep._Upkeep, "_check", lambda self, _catalog, name: (checked.append(name), self.checked.update(
        {name: upkeep._now()})))
    compare = catalog_module.Catalog.compare
    monkeypatch.setattr(catalog_module.Catalog, "compare", lambda *asked: compared.append(None) or compare(*asked))
    _keep(root)
    assert (checked, len(compared)) == ([], 1)      # the list was just made; the files too
    _keep(root)
    assert (checked, len(compared)) == ([], 1)
    _later(monkeypatch, upkeep.COMPARE_EVERY)
    _keep(root)
    assert (checked, len(compared)) == ([], 2)
    _later(monkeypatch, upkeep.CHECK_EVERY)
    _keep(root)
    assert checked == ["a", "b", "c"]


def test_the_round_goes_on_where_a_step_or_a_kill_ended_it(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for id in "abcde":
        _conversation(root, id, "said")
    looked: list[str] = []
    look = upkeep._Upkeep._look
    monkeypatch.setattr(upkeep._Upkeep, "_look", lambda self, catalog, name: looked.append(name) or look(self, catalog, name))
    steps = 0
    while upkeep.keep(str(root), 0)["more"]:
        steps += 1
    assert looked == list("abcde") and steps == 5
    _keep(root)
    assert looked == list("abcde")      # not again within the hour


def test_a_look_at_records_at_rest_leaves_no_file_beside_them(root: Path) -> None:
    for id in "abc":
        _conversation(root, id, "said")
    close_all()
    before = {path: path.stat().st_mtime_ns for path in root.glob("*/record.sqlite")}
    _keep(root)
    assert {path: path.stat().st_mtime_ns for path in root.glob("*/record.sqlite")} == before
    assert sorted({path.name for path in root.glob("*/*")}) == ["record.lock", "record.sqlite"]


def test_upkeep_of_a_new_installation_makes_nothing(root: Path) -> None:
    assert upkeep.keep(str(root), 1) == {"repaired": [], "more": False} and not root.exists()


# -- the Worker's side ---------------------------------------------------------


class _Bulk:
    """Does the jobs at once, in this process."""

    in_child = True

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.fails = 0

    def ask(self, name: str, args: dict[str, Any]) -> Future:
        self.asked.append((name, args))
        future: Future = Future()
        if self.fails:
            self.fails -= 1
            future.set_exception(JobFailed(name, "crashed"))
        else:
            future.set_result(jobs.JOBS[name].function()(**args))
        return future


class _Converting(_Bulk):
    """The processes of the conversion, in this one. ``lanes`` tells which of them were asked."""

    def __init__(self) -> None:
        super().__init__()
        self.lanes: list[int] = []

    def ask(self, lane: int, args: dict[str, Any]) -> Future:  # type: ignore[override]
        self.lanes.append(lane)
        return super().ask("conversations.convert", args)

    def end(self) -> None:
        pass


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    state = unpack(tmp_path / "state")
    monkeypatch.setattr(conversations, "get_state_dir", lambda: state)
    monkeypatch.setattr(conversations, "conversations_root", lambda: state / "conversations")
    monkeypatch.setattr(conversations, "STEP_SECONDS", 0)
    yield state
    close_all()


async def _run_until(changed: list[str], count: int) -> None:
    stopping = asyncio.Event()
    running = asyncio.create_task(conversations.run(stopping, changed.extend))
    async with asyncio.timeout(60):
        while len(changed) < count:
            await asyncio.sleep(0.01)
    stopping.set()
    await running


def test_the_worker_hears_of_each_conversation_and_an_opened_one_is_next(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bulk, converting = _Bulk(), _Converting()
    monkeypatch.setattr(service, "bulk", bulk)
    monkeypatch.setattr(service, "converting", converting)
    monkeypatch.setattr(conversations, "RETRY_SECONDS", 0.01)
    monkeypatch.setattr(conversations, "CONVERT_SECONDS", 0)
    upkeep.convert(str(state), [], 0)
    assert conversations.open_next("nobody") is None
    waits = waiting(state)[-1]["id"]
    opened = conversations.open_next(waits)
    assert opened is not None and opened.result() == {"converted": [waits], "more": True}
    assert conversations.open_next(waits) is None
    assert converting.lanes == [0]      # a process that does nothing else
    bulk.fails = converting.fails = 2
    changed: list[str] = []
    asyncio.run(_run_until(changed, 4))
    assert len(set(changed)) == 4 and waiting(state) == []
    # That process is started ahead and converts nothing of the rest.
    assert all(args["first"] == [""] for lane, (_name, args) in zip(converting.lanes[1:], converting.asked[1:]) if lane == 0)
    assert set(converting.lanes[1:]) >= {0, 1}
    assert ("conversations.keep", {"root": str(state / "conversations"), "seconds": 0}) in bulk.asked


def test_a_deletion_ends_the_pause_of_the_upkeep(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its words stay in unused parts of the index until the bulk process cleaned it: not for an hour."""
    bulk = _Bulk()
    monkeypatch.setattr(service, "bulk", bulk)
    monkeypatch.setattr(service, "converting", _Converting())
    convert_some(state)

    def looks() -> int:
        return [name for name, _args in bulk.asked].count("conversations.keep")

    async def go() -> None:
        stopping = asyncio.Event()
        running = asyncio.create_task(conversations.run(stopping, lambda _ids: None))
        async with asyncio.timeout(60):
            while not looks():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.2)
            before, record = looks(), open_record("deleted soon", create=True, root=state / "conversations")
            user(record, "u1", "words that go")
            await asyncio.to_thread(delete, record)
            while looks() == before:
                await asyncio.sleep(0.01)
        stopping.set()
        await running
    asyncio.run(go())


def test_the_worker_opens_no_old_file(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With the real child processes: this one looks at the names of folders and at the old lists, and at no conversation."""
    opened: list[str] = []
    watching = [True]

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if watching and event in ("open", "sqlite3.connect") and "/chats/" in str(args[0]).replace("\\", "/"):
            opened.append(str(args[0]))
    monkeypatch.setenv(service.SWITCH, "on")
    host, converting = UtilityHost(), service._Converting()
    monkeypatch.setattr(service, "bulk", host)
    monkeypatch.setattr(service, "converting", converting)
    sys.addaudithook(hook)
    try:
        changed: list[str] = []
        asyncio.run(_run_until(changed, 6))
        assert set(changed) == {"everything", "rewound", "summarized", "at-work", "helpers", "copied"}
        assert waiting(state) == [] and opened == []
    finally:
        watching.clear()
        host.stop()
        converting.end()


def test_the_worker_converts_what_waits_when_it_may_start_no_process(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(service.SWITCH, "off")
    host, converting = UtilityHost(), service._Converting()
    monkeypatch.setattr(service, "bulk", host)
    monkeypatch.setattr(service, "converting", converting)
    monkeypatch.setattr(service, "_Child", lambda *_args: pytest.fail("a process was started"))
    try:
        assert conversations.convert_now("rewound") and not old_form.is_old(state / "conversations", "rewound")
        assert old_form.is_old(state / "conversations", "helpers")
        changed: list[str] = []
        asyncio.run(_run_until(changed, 5))
        assert waiting(state) == []
    finally:
        host.stop()
        converting.end()


def test_one_that_is_opened_is_converted_here_after_the_process_was_given_up(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(service.SWITCH, "on")
    converting = service._Converting()
    monkeypatch.setattr(service, "converting", converting)
    monkeypatch.setattr(service, "child_command", lambda _process: ["/nowhere/python"])
    monkeypatch.setattr(service, "START_TRIES", 1)
    try:
        assert conversations.convert_now("rewound") and not old_form.is_old(state / "conversations", "rewound")
        with pytest.raises(JobFailed, match="unavailable"):         # the background waits for the next start of the Worker
            converting.ask(0, {"state": str(state), "first": [], "seconds": 0}).result(30)
    finally:
        converting.end()


def test_one_that_is_opened_does_not_wait_for_another_one_that_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first may be a conversation of gigabytes. The same one asked twice is converted once."""
    asked: list[tuple[Any, list[str], Future]] = []

    class _Host:
        def __init__(self, _process: str) -> None:
            pass

        def ask(self, _name: str, args: dict[str, Any]) -> Future:
            asked.append((self, args["first"], Future()))
            return asked[-1][2]
    monkeypatch.setattr(service, "UtilityHost", _Host)
    converting = service._Converting()

    def opens(id: str) -> Future:
        return converting.ask(0, {"first": [id]})
    converting.ask(0, {"first": [""]})      # only starts the process, which the first one opened then finds
    first = opens("long")
    assert opens("long") is first
    opens("a")
    opens("b")
    assert [ids for _host, ids, _future in asked] == [[""], ["long"], ["a"], ["b"]]
    hosts = [host for host, _ids, _future in asked]
    assert hosts[0] is hosts[1] and len(set(hosts)) == service._Converting.OPENED
    asked[2][2].set_result({})
    opens("c")
    assert asked[-1][0] is hosts[2]         # the one that is free


def test_the_next_look_comes_when_one_that_failed_is_due(state: Path) -> None:
    root = state / "conversations"
    assert conversations._until_next() == conversations.RETRY_SECONDS       # they wait, and a step has just ended
    convert_some(state)
    assert conversations._until_next() is None
    unpack(state, "rewound")
    (root / ".deleted").mkdir(exist_ok=True)
    delete(open_record("rewound", root=root))
    (root / ".deleted/rewound").unlink()
    write_json_atomic(root / ".converting/list.json", {"refused": {}, "failed": {
        "rewound": {"times": 1, "again": time.time() + 90, "reason": "PermissionError"}}})
    seconds = conversations._until_next()
    assert seconds is not None and 60 < seconds <= 90 and not old_form.needs_a_pass(root)


def test_a_look_starts_no_process_when_nothing_can_be_converted(state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What stays for good is a conversation in the owner's own folder, and one that was refused."""
    place = tmp_path / "code/.openprogram/sessions/helpers"
    place.parent.mkdir(parents=True)
    folder(state, "helpers").rename(place)
    (state / "projects/.chats-locations.json").write_text(json.dumps({"helpers": str(place)}))
    differences = conversion.comparison.differences
    monkeypatch.setattr(conversion.comparison, "differences", lambda view, record: {
        **differences(view, record), **({"head": 1} if view.session_id == "rewound" else {})})
    convert_some(state)
    root = state / "conversations"
    assert place.is_dir() and folder(state, "rewound").is_dir() and old_form.is_old(root, "rewound")
    assert not old_form.needs_a_pass(root) and conversations._until_next() is None
    monkeypatch.setattr(old_form, "RULE", old_form.RULE + 1)
    assert old_form.needs_a_pass(root)


def _runs(root: Path, id: str, days: float) -> None:
    """A run that ended ``days`` ago and one that is not over."""
    ended = time.time() - days * 86_400
    with SessionStore(root.parent / "projects").writing_run_rows(id, [], wait=5) as rows:
        for execution, status in (("over", "completed"), ("open", "running")):
            key = f"{id}-{execution}"
            rows.put("executions", key, {"execution_id": key, "session_id": id, "status": status, "updated_at": ended,
                                         "terminal_at": ended if status == "completed" else None})
            rows.put("attempts", f"{key}-a", {"attempt_id": f"{key}-a", "execution_id": key})
            rows.put("effects", f"{key}-e", {"effect_id": f"{key}-e", "execution_id": key})


def test_of_a_run_that_ended_a_month_ago_only_the_execution_stays(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tables = ["executions", "attempts", "effects"]
    for id, days in (("old", 31), ("young", 29)):
        _conversation(root, id, "a word")
        _runs(root, id, days)
    read = SessionStore(root.parent / "projects").read_run_rows
    stamp = read("old", tables)[0]
    _keep(root)
    assert sorted(key for _table, key, _row in read("old", tables)[1]) == ["old-open", "old-open-a", "old-open-e", "old-over"]
    assert len(read("young", tables)[1]) == 6
    # Another process hears which rows went.
    assert sorted((key, row) for _table, key, row in read("old", tables, stamp)[1]) == [("old-over-a", None), ("old-over-e", None)]
    # The catalog still knows both, and nothing of the record is written again.
    assert open_catalog(root).conversation_of("old-over") == "old"
    stamp = read("old", tables)[0]
    _later(monkeypatch, 2 * upkeep.THIN_EVERY)
    _keep(root)
    assert read("old", tables)[0] == stamp


def test_runs_are_thinned_once_a_day_and_the_look_of_every_hour_does_not_read_them(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for id in ("a", "b", "c"):
        _conversation(root, id, "a word")
    asked = []
    monkeypatch.setattr(upkeep, "thin", lambda record, now: asked.append(Path(record.folder).name) or 0)
    _keep(root, 0)      # one conversation a step, and each step may be another process
    assert asked == ["a", "b", "c"]
    _later(monkeypatch, upkeep.LOOK_EVERY)
    _keep(root, 0)
    assert len(asked) == 3
    _later(monkeypatch, upkeep.THIN_EVERY)
    _keep(root, 0)
    assert len(asked) == 6


def test_the_file_of_the_revisions_is_written_anew_only_when_it_is_long_and_mostly_superseded(root: Path, monkeypatch) -> None:
    from openprogram.runtime.execution.store import thinning
    from openprogram.runtime.execution.store.run_records import RunRecords
    from openprogram.runtime.execution.store.run_tables import RunTables

    _conversation(root, "c", "a word")
    tables = RunTables(RunRecords(root.parent, of_profile=True))
    for used in range(20):
        with tables.transaction() as handle:
            handle.insert("budget_scopes", {"budget_scope_id": "b", "scope_kind": "session", "session_id": "c",
                                            "created_at": 1.0, "turns_used": used}, on_conflict="replace")

    def lines() -> int:
        return len((root.parent / "revisions.jsonl").read_text(encoding="utf-8").splitlines())

    _keep(root)
    assert lines() == 20
    monkeypatch.setattr(thinning, "GLOBAL_COMPACT_BYTES", 100)
    _later(monkeypatch, upkeep.THIN_EVERY)
    # A trial compares the file with what it was before.
    monkeypatch.setenv("OPENPROGRAM_TRIAL", "1")
    _keep(root)
    assert lines() == 20
    monkeypatch.delenv("OPENPROGRAM_TRIAL")
    _later(monkeypatch, upkeep.THIN_EVERY)
    _keep(root)
    assert lines() == 1
    assert tables.handle.get("budget_scopes", "b")["turns_used"] == 19
