"""What the Worker does with a conversation somebody opens or writes to before its turn to be converted has come."""
from __future__ import annotations

import json
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.interfaces.server import server
from openprogram.operations.convert_records import conversion, convert_some
from openprogram.operations.utility_host import conversations, service, upkeep
from openprogram.state.facts import old_conversations
from openprogram.state.store.record import old_form
from openprogram.state.store.session.external_import import bring
from openprogram.state.store.session.session_store import SessionStore
from tests.support.conversations import use_state


@pytest.fixture
def store(state: Path, monkeypatch: pytest.MonkeyPatch) -> SessionStore:
    """The store of a Worker that has just started, with the process for opened conversations in this one."""
    def ask(lane: int, args: dict[str, Any]) -> Future:
        assert lane == 0
        done: Future = Future()
        done.set_result(upkeep.convert(**args))
        return done

    found = use_state(monkeypatch, state)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: found)
    monkeypatch.setattr(service, "converting", SimpleNamespace(ask=ask))
    monkeypatch.setattr(old_conversations, "_convert", lambda root, id: conversations.convert_now(id, root.parent))
    monkeypatch.setattr(server, "_sessions", {})
    return found


def _waits(store: SessionStore, id: str) -> bool:
    return old_form.is_old(store.conversations_path, id)


@pytest.mark.parametrize("begun", [False, True])
def test_nobody_makes_another_conversation_with_the_id_of_one_that_waits(store: SessionStore, state: Path, begun: bool) -> None:
    if begun:
        convert_some(state, first=["copied"], seconds=0)
    assert old_form.any_waits(store.conversations_path)
    store.create_session("rewound", "main")     # it gets its record, and that is the one written to
    assert store.is_created("rewound") and store.get_messages("rewound")
    store.create_session("another", "main")
    assert _waits(store, "everything")
    convert_some(state)
    assert not old_form.any_waits(store.conversations_path)


@pytest.mark.parametrize("begun", [False, True])
def test_one_that_is_opened_is_converted_and_no_other(store: SessionStore, state: Path, begun: bool) -> None:
    if begun:
        convert_some(state, first=["copied"], seconds=0)
    assert store.get_messages("rewound") and store.get_session("nobody") is None
    assert not _waits(store, "rewound") and _waits(store, "everything")


def test_a_message_to_one_that_waits_goes_into_it(store: SessionStore) -> None:
    held = server._get_or_create_session("rewound")
    assert held["id"] == "rewound" and not _waits(store, "rewound")
    assert store.get_session("rewound")["head_id"] and store.get_messages("rewound")
    assert _waits(store, "everything")


def test_nothing_is_brought_in_from_another_app_while_one_waits(store: SessionStore, state: Path) -> None:
    item = SimpleNamespace(agent="codex", id="thread", provider=None, engine=False)
    with pytest.raises(old_form.StillOld):
        bring.create(store, item, None, None, "new", "main", open_now=False)
    assert not store.is_created("new")


def test_what_a_refused_one_follows_goes_on_in_it_and_the_rest_is_brought_in(
        store: SessionStore, state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = state / "imports/external_sessions.json"
    ledger.parent.mkdir()
    ledger.write_text(json.dumps({"version": 5, "sources": {"codex:thread": {"session_id": "rewound", "path": "/p"}}}))
    monkeypatch.setattr(conversion.comparison, "differences", lambda view, _record: {"head": 1} if view.session_id == "rewound" else {})
    convert_some(state)
    monkeypatch.setattr(bring, "_write", lambda _store, item, *_args, **_how: item.id)
    news = SimpleNamespace(cwd=None, started_at=1.0)
    with pytest.raises(old_form.StillOld) as raised:
        bring.create(store, SimpleNamespace(agent="codex", id="thread"), news, None, "new", "main")  # type: ignore[arg-type]
    assert raised.value.session_id == "rewound"
    assert bring.create(store, SimpleNamespace(agent="codex", id="other"), news, None, "new", "main") == "other"  # type: ignore[arg-type]


def test_a_new_installation_waits_for_nothing(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    assert not old_form.any_waits(root) and not old_form.is_old(root, "a")
