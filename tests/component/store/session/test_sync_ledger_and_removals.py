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
        assert app_removals.follow(store, tmp_path, verdicts) is False
    assert store.row["archived"] is False and store.updates == 0

    everything_gone = {"codex": lambda source_id, entry: True}
    assert app_removals.follow(store, tmp_path, everything_gone) is True
    assert store.row["archived"] is True and store.row["imported_from"][app_removals.FLAG] is True
    assert app_removals.follow(store, tmp_path, verdicts) is True  # one shown again: it comes back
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

    assert changed is True
    assert not rows["native"].get("archived")
    assert rows["synced"]["archived"] is True


def test_the_sync_setting_turns_the_live_loop_off(monkeypatch):
    from openprogram.state.store.session.external_import import live
    from openprogram.state.user import config

    monkeypatch.setattr(config, "read_config_value", lambda key: {"sync_sessions": False} if key == "harnesses" else None)
    assert live.sync_enabled() is False
    monkeypatch.setattr(config, "read_config_value", lambda key: None)
    assert live.sync_enabled() is True
