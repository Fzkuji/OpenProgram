"""What a followed source is known by when a file is lost or damaged, and archiving followed per conversation."""
from __future__ import annotations

import pytest

from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import import app_removals, app_sync
from openprogram.state.store.session.external_import.followed import Followed
from openprogram.state.store.session.external_import.model import CURSOR, ExternalSession, Turn
from tests.support.sources import entry_of, put_entry


@pytest.fixture
def store(tmp_path):
    made = SessionStore(tmp_path / "sessions")
    yield made
    made.close()


def _sync(store, root, turns=1):
    session = ExternalSession(agent=CURSOR, source_id="c1", path=root / "c1.db", turns=[
        Turn(user_text=f"question {n}", timestamp=100.0 + n, blocks=[{"type": "text", "text": f"answer {n}"}])
        for n in range(turns)])
    item = app_sync.Item(agent=CURSOR, id="c1", title="c1", cwd=None, updated_at=100.0 + turns, read=lambda: session,
                         engine=False)
    return app_sync.sync(store=store, agent_id="main", found=[item])


def test_a_conversation_whose_record_is_damaged_is_not_made_a_second_time(store, tmp_path) -> None:
    [created] = _sync(store, tmp_path)
    path = store._open(created["session_id"])[0].record.path
    store.close()
    with open(path, "wb") as file:
        file.write(b"{ not a database" * 500)
    store = SessionStore(tmp_path / "sessions")
    _sync(store, tmp_path, turns=2)
    assert [folder.name for folder in (store.conversations_path).iterdir() if folder.name[0] != "."] == [created["session_id"]]
    store.close()


def test_a_lost_catalog_does_not_bring_a_source_in_a_second_time(store, tmp_path) -> None:
    [created] = _sync(store, tmp_path)
    store.catalog.note(lambda w: w.sql("DELETE FROM source"))
    [row] = _sync(store, tmp_path, turns=2)
    assert (row["status"], row["session_id"]) == ("appended", created["session_id"])
    assert entry_of(store, CURSOR, "c1")["turns"] == 2


def test_a_pass_that_finds_nothing_new_writes_nothing(store, tmp_path) -> None:
    [created] = _sync(store, tmp_path)
    conversation = store._open(created["session_id"])[0]

    def written():
        return conversation.ask(lambda db: db.execute("SELECT max(changed) FROM item").fetchone()[0])

    stamp = written()
    assert _sync(store, tmp_path) == [] and written() == stamp


def test_what_each_file_in_the_apps_folders_is(tmp_path) -> None:
    from openprogram.state.store.session.external_import import antigravity, cursor
    from openprogram.state.store.session.external_import.app_files import AppFiles, Kind

    real = tmp_path / "elsewhere"
    real.mkdir()
    codex = tmp_path / "codex"
    codex.symlink_to(real, target_is_directory=True)
    files = AppFiles(claude_homes=[tmp_path / "claude"], claude_apps=[tmp_path / "Claude"], dsh_home=tmp_path / "dsh",
                     codex_home=codex, antigravity_homes=[tmp_path / "ag"], cursor_homes=[tmp_path / "cursor"],
                     hermes_homes=[tmp_path / "hermes", tmp_path / "hermes" / "profiles" / "work"])

    def kind(path):
        found = files.of(str(path))
        return found and found[:2]

    assert kind(tmp_path / "claude" / "projects" / "-repo" / "a.jsonl") == ("claude-code", Kind.FILE)
    assert kind(tmp_path / "claude" / "projects" / "-repo" / "a" / "subagents" / "b.jsonl") is None
    assert kind(tmp_path / "claude" / "sessions" / "12.json") == ("claude-code", Kind.RUNNING)
    assert kind(tmp_path / "Claude" / "claude-code-sessions" / "a" / "o" / "local_x.json") == ("claude-code", Kind.LIST)
    assert kind(tmp_path / "ag" / "brain" / "c" / antigravity.TRANSCRIPT) == ("antigravity", Kind.FILE)
    assert kind(tmp_path / "ag" / "conversation_summaries.db-wal") == ("antigravity", Kind.LIST)
    assert kind(tmp_path / "cursor" / cursor.EDITOR_DB) == ("cursor", Kind.LIST)
    assert kind(tmp_path / "hermes" / "profiles" / "work" / "state.db") == ("hermes", Kind.LIST)
    assert kind(codex / "state_5.sqlite-shm") is None
    # A change is told by its real path; it is known by the path of the app's folder.
    rollout = ("sessions", "2026", "10", "01", "rollout-1.jsonl")
    assert files.of(str(real.resolve().joinpath(*rollout))) == ("codex", Kind.FILE, str(codex.joinpath(*rollout)))


def test_current_listing_beats_obsolete_path_but_not_explicit_archive(tmp_path) -> None:
    entry = {"path": str(tmp_path / "moved.jsonl")}
    assert app_removals.marked({"id"}, set())("id", entry) is False
    assert app_removals.marked({"id"}, {"id"})("id", entry) is True
    assert app_removals.marked(set(), set())("id", entry) is True
    assert app_removals.marked(set(), set())("id", {"path": str(tmp_path)}) is None


def test_a_source_followed_all_the_time_is_found_where_it_went(store) -> None:
    followed = Followed(store)
    for name in ("native", "first", "second"):
        store.append_message(name, {"id": f"{name}-1", "role": "user", "content": "hello"})
    put_entry(store, "native", CURSOR, "c1", {"engine": True})
    assert followed.entry(CURSOR, "c1")["session_id"] == "native"
    put_entry(store, "first", CURSOR, "c1", {"turns": 1})       # another conversation takes it from an engine's
    assert followed.entry(CURSOR, "c1") == {"turns": 1, "session_id": "first"}
    put_entry(store, "second", CURSOR, "c1", {"turns": 2})
    with store._open("first")[0].writing() as w:
        w.put("source", f"{CURSOR}:c1", None)
    assert followed.entry(CURSOR, "c1") == {"turns": 2, "session_id": "second"}
    store.delete_session("second")
    assert followed.entry(CURSOR, "c1").get("deleted")
