"""What the Worker does with a conversation somebody opens or writes to before its turn to be converted has come."""
from __future__ import annotations

from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.interfaces.server import server
from openprogram.interfaces.server.websocket_actions.session import load
from openprogram.operations.convert_records import convert_some
from openprogram.operations.utility_host import conversations, service
from openprogram.state.store.record import old_form
from openprogram.state.store.session.external_import import bring
from openprogram.state.store.session.session_store import SessionStore
from tests.support.conversations import use_state


@pytest.fixture
def store(state: Path, monkeypatch: pytest.MonkeyPatch) -> SessionStore:
    """The store of a Worker that has just started, with the bulk process in this one."""
    def ask(name: str, args: dict[str, Any]) -> Future:
        assert name == "conversations.convert"
        done: Future = Future()
        done.set_result(convert_some(args["state"], first=args["first"], seconds=args["seconds"]))
        return done

    found = use_state(monkeypatch, state)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: found)
    monkeypatch.setattr(conversations, "get_state_dir", lambda: state)
    monkeypatch.setattr(conversations, "conversations_root", lambda: Path(found.conversations_path))
    monkeypatch.setattr(service, "bulk", SimpleNamespace(ask=ask))
    monkeypatch.setattr(server, "_sessions", {})
    return found


@pytest.mark.parametrize("begun", [False, True])
def test_nobody_makes_another_conversation_with_the_id_of_one_that_waits(store: SessionStore, state: Path, begun: bool) -> None:
    if begun:
        convert_some(state, first=["copied"], seconds=0)
    assert old_form.any_waits(store.conversations_path)
    with pytest.raises(old_form.StillOld):
        store.create_session("rewound", "main")
    store.create_session("another", "main")
    convert_some(state)
    assert not old_form.any_waits(store.conversations_path) and store.is_created("rewound")
    assert not old_form.is_old(store.conversations_path, "rewound")


@pytest.mark.parametrize("begun", [False, True])
def test_one_that_is_opened_is_converted_first(store: SessionStore, state: Path, begun: bool) -> None:
    if begun:
        convert_some(state, first=["copied"], seconds=0)
    assert load._is_there(store, "rewound") and store.get_messages("rewound")
    assert not store.is_created("everything") and not load._is_there(store, "nobody")


def test_a_message_to_one_that_waits_goes_into_it(store: SessionStore) -> None:
    held = server._get_or_create_session("rewound")
    assert held["head_id"] and held["head_id"] == store.get_session("rewound")["head_id"]
    assert not store.is_created("everything")


def test_nothing_is_brought_in_from_another_app_while_one_waits(store: SessionStore, state: Path) -> None:
    item = SimpleNamespace(agent="codex", id="thread", provider=None, engine=False)
    with pytest.raises(old_form.StillOld):
        bring.create(store, item, None, None, "new", "main", open_now=False)
    assert not store.is_created("new")


def test_a_new_installation_waits_for_nothing(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    assert not old_form.any_waits(root) and not old_form.is_old(root, "a")
