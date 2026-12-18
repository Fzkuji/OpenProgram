"""The import ledger when its file is damaged, and archiving followed per conversation."""
from __future__ import annotations

import json

import pytest

from openprogram.state.store.session.external_import import app_removals
from openprogram.state.store.session.external_import.ledger import Ledger, LedgerUnreadable, locked


def test_an_unreadable_ledger_is_not_read_as_empty(tmp_path) -> None:
    ledger = Ledger(tmp_path)
    assert ledger.load().entries == {}  # no file yet: nothing synced
    ledger.path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(LedgerUnreadable):
        Ledger(tmp_path).load()
    with pytest.raises(LedgerUnreadable):
        with locked(tmp_path):
            pass
    assert ledger.path.read_text(encoding="utf-8") == "{ not json"  # left for repair, not overwritten


def test_a_damaged_ledger_is_read_from_its_backup(tmp_path) -> None:
    ledger = Ledger(tmp_path)
    ledger.put("codex", "t1", {"session_id": "s1"})
    ledger.save()
    ledger.put("codex", "t2", {"session_id": "s2"})
    ledger.save()  # the first save's file is kept as the backup
    ledger.path.write_text("", encoding="utf-8")
    assert Ledger(tmp_path).load().entries == {"codex:t1": {"session_id": "s1"}}


def test_the_ledger_is_saved_when_a_pass_fails(tmp_path) -> None:
    with pytest.raises(RuntimeError):
        with locked(tmp_path) as ledger:
            ledger.put("codex", "t1", {"session_id": "s1"})
            raise RuntimeError("the pass failed after writing a conversation")
    assert json.loads((tmp_path / "external_sessions.json").read_text())["sources"] == {
        "codex:t1": {"session_id": "s1"}}


class _Store:
    def __init__(self) -> None:
        self.row = {"id": "s1", "archived": False, "imported_from": {"agent": "codex"}}
        self.updates = 0

    def get_session(self, session_id):
        return dict(self.row) if session_id == "s1" else None

    def update_session(self, session_id, **fields):
        self.updates += 1
        self.row.update(fields)


def test_a_conversation_with_one_thread_still_shown_is_not_archived(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(app_removals, "in_trash", lambda: set())
    ledger = Ledger(tmp_path)
    ledger.put("codex", "gone", {"session_id": "s1"})
    ledger.put("codex", "shown", {"session_id": "s1"})
    ledger.save()
    store = _Store()
    verdicts = {"codex": lambda source_id, entry: source_id == "gone"}

    for _ in range(3):  # judged thread by thread it was archived and restored on every pass
        assert app_removals.follow(store, tmp_path, verdicts) == set()
    assert store.row["archived"] is False and store.updates == 0

    everything_gone = {"codex": lambda source_id, entry: True}
    assert app_removals.follow(store, tmp_path, everything_gone) == {"s1"}
    assert store.row["archived"] is True and store.row["imported_from"][app_removals.FLAG] is True
    assert app_removals.follow(store, tmp_path, verdicts) == {"s1"}  # one shown again: it comes back
    assert store.row["archived"] is False


def test_a_native_conversation_is_not_archived_when_an_engine_thread_leaves_its_app(tmp_path):
    """A turn of OpenProgram's own conversation ran on Hermes; Hermes no longer lists that thread."""
    from openprogram.state.store.session.external_import import app_removals
    from openprogram.state.store.session.external_import.ledger import Ledger

    rows = {"native": {"id": "native"}, "synced": {"id": "synced", "imported_from": {"agent": "hermes"}}}

    class Store:
        def get_session(self, session_id):
            return rows.get(session_id)

        def update_session(self, session_id, **fields):
            rows[session_id].update(fields)

    ledger = Ledger(tmp_path)
    ledger.load()
    ledger.put("hermes", "t-native", {"engine": True, "session_id": "native"})
    ledger.put("hermes", "t-synced", {"session_id": "synced"})
    ledger.save()

    changed = app_removals.follow(Store(), tmp_path, {"hermes": app_removals.listed({"something-else"})})

    assert changed == {"synced"}
    assert not rows["native"].get("archived")
    assert rows["synced"]["archived"] is True


def test_the_sync_setting_turns_the_live_loop_off(monkeypatch):
    from openprogram.state.store.session.external_import import live
    from openprogram.state.user import config

    monkeypatch.setattr(config, "read_config_value", lambda key: {"sync_sessions": False} if key == "harnesses" else None)
    assert live.sync_enabled() is False
    monkeypatch.setattr(config, "read_config_value", lambda key: None)
    assert live.sync_enabled() is True


def test_a_pass_that_changes_no_entry_does_not_write_the_ledger(tmp_path) -> None:
    with locked(tmp_path) as ledger:
        ledger.put("codex", "t1", {"session_id": "s1"})
    path = tmp_path / "external_sessions.json"
    written = path.stat().st_mtime_ns, path.stat().st_ino
    with locked(tmp_path) as ledger:
        ledger.put("codex", "t1", {"session_id": "s1"})
    assert (path.stat().st_mtime_ns, path.stat().st_ino) == written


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
