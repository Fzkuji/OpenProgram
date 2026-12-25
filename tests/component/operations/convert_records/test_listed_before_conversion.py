"""Conversations of the old form are in every list from the first moment, and whatever is asked of one happens to it."""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.interfaces.server.server_runtime import old_conversations as waiting_requests
from openprogram.interfaces.server.websocket_actions.session import listing
from openprogram.operations.convert_records import conversion, convert_some
from openprogram.state.store.catalog import Catalog, open_catalog
from openprogram.state.store.catalog import catalog as catalog_module
from openprogram.state.store.project import project_store
from openprogram.state.store.record import close_all, old_form
from openprogram.state.store.session.session_store import SessionStore
from tests.support.conversations import use_state
from tests.support.old_conversations import folder, unpack

#: What the last program's list had of them, newest first.
INDEX = {
    "helpers": {"title": "Helpers", "updated_at": 60.5, "created_at": 1.0, "unread": True, "agent_id": "main", "source": "web"},
    "rewound": {"title": "Rewound", "updated_at": 50.0, "created_at": 2.0, "pinned": True, "status": "running"},
    "copied": {"title": "A copy", "updated_at": 40.0, "created_at": 3.0, "archived": True, "harness": "codex", "model_override": "m"},
    "summarized": {"title": "", "preview": "what it says", "updated_at": 30.0, "created_at": 4.0, "origin": "codex"},
    "at-work": {"title": "At work", "updated_at": 20.0, "created_at": 5.0},
}
PROJECTS = {"p1": {"id": "p1", "name": "Notes", "path": "/x", "session_ids": ["helpers", "copied"], "created_at": 1}}


@pytest.fixture
def state(state: Path) -> Path:
    (state / "projects/.chats-index.json").write_text(json.dumps({id: {"id": id, **row} for id, row in INDEX.items()}))
    (state / "projects/projects.json").write_text(json.dumps(PROJECTS))
    return state


@pytest.fixture
def store(state: Path, monkeypatch: pytest.MonkeyPatch) -> SessionStore:
    found = use_state(monkeypatch, state)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: found)
    return found


def refuse(monkeypatch: pytest.MonkeyPatch, id: str) -> None:
    differences = conversion.comparison.differences
    monkeypatch.setattr(conversion.comparison, "differences", lambda view, record: {
        **differences(view, record), **({"message": 1} if record.session_id == id else {})})


def test_all_of_them_are_listed_before_anything_is_converted(store: SessionStore, state: Path) -> None:
    rows = store.list_sessions(limit=None, include_archived=True)
    assert [row["id"] for row in rows] == ["helpers", "rewound", "copied", "summarized", "at-work"]
    by_id = {row["id"]: row for row in rows}
    assert {row["old_form"] for row in rows} == {"waiting"}
    for id, told in INDEX.items():
        now = by_id[id]
        assert (now["title"], now["updated_at"], now["created_at"]) == (told["title"], told["updated_at"], told["created_at"])
        assert [bool(now.get(name)) for name in ("pinned", "archived", "unread")] == [
            bool(told.get(name)) for name in ("pinned", "archived", "unread")]
    assert by_id["rewound"]["status"] != "running"      # what ran in the last program is over
    assert (by_id["copied"]["harness"], by_id["summarized"]["origin"], by_id["summarized"]["preview"]) == ("codex", "codex", "what it says")
    assert [row["id"] for row in store.list_sessions(limit=None)] == ["helpers", "rewound", "summarized", "at-work"]
    assert store.count_sessions() == 4
    owned = project_store.conversations_by_project()
    assert sorted(owned["p1"]) == ["copied", "helpers"] and "rewound" in owned["default"]
    assert project_store.project_for_session("helpers").name == "Notes"
    assert not (state / "conversations").exists() or not any(
        path.name[0] != "." for path in (state / "conversations").iterdir())       # and nothing was converted for it


def test_the_page_has_them_with_their_project(store: SessionStore) -> None:
    page = listing.build_sessions_page(local_only=True, limit=3)
    assert page["rows"][0]["project"] == "Notes" and {row["id"] for row in page["rows"]} >= {"rewound", "helpers"}
    assert (page["counts"]["archived"], page["counts"]["active"], page["counts"]["projects"]["p1"]) == (1, 4, 1)
    assert [row["id"] for row in listing.build_sessions_page(local_only=True, project_id="p1")["rows"]] == ["helpers", "copied"]


def test_the_real_row_replaces_it_and_none_is_there_twice(store: SessionStore, state: Path) -> None:
    assert len(store.list_sessions(limit=None, include_archived=True)) == 5
    convert_some(state, first=["rewound"], seconds=0)
    rows = {row["id"]: row for row in store.list_sessions(limit=None, include_archived=True)}
    assert "old_form" not in rows["rewound"] and rows["helpers"]["old_form"] == "waiting"
    assert [row["id"] for row in store.list_sessions(limit=None, include_archived=True, with_record=True)] == ["rewound"]
    assert set(open_catalog(state / "conversations").stamps()) == {"rewound"}      # what the search index is made from
    convert_some(state)
    rows = store.list_sessions(limit=None, include_archived=True)
    assert len({row["id"] for row in rows}) == len(rows) and not any("old_form" in row for row in rows)


def test_a_catalog_that_is_made_again_has_them_too(store: SessionStore, state: Path) -> None:
    convert_some(state, first=["rewound"], seconds=0)
    close_all()
    for path in state.glob("catalog.sqlite*"):
        path.unlink()
    catalog_module._noted.clear()
    catalog = Catalog.at(state / "conversations")
    catalog.compare()
    assert catalog.conversation("rewound") is not None and catalog.conversation("helpers").title == "Helpers"
    assert set(catalog.compare().changed) == set()       # a row without a record is not one that was lost
    assert catalog.conversation("helpers") is not None


@pytest.mark.parametrize("change", [{"title": "New name"}, {"pinned": True}, {"archived": True}, {"unread": False}, {"project_id": "p1"}])
def test_a_change_is_made_to_the_conversation_itself(store: SessionStore, state: Path, change: dict[str, Any]) -> None:
    store.update_session("at-work", **change)
    row = store.get_session("at-work")
    assert {name: row.get(name) for name in change} == change and store.get_messages("at-work")
    listed, = [row for row in store.list_sessions(limit=None, include_archived=True) if row["id"] == "at-work"]
    assert "old_form" not in listed
    convert_some(state)
    assert {name: store.get_session("at-work").get(name) for name in change} == change


def test_one_that_is_deleted_is_gone_for_good(store: SessionStore, state: Path) -> None:
    ledger = state / "imports/external_sessions.json"
    ledger.parent.mkdir()
    ledger.write_text(json.dumps({"version": 5, "sources": {"codex:4": {"session_id": "helpers", "turns": 3, "path": "/p"}}}))
    store.delete_session("helpers")
    assert store.get_session("helpers") is None and not folder(state, "helpers").exists()
    mark = json.loads((state / "conversations/.deleted/helpers").read_text())
    assert mark["id"] == "helpers" and list(mark["sources"]) == ["codex:4"]       # it is not brought in again
    convert_some(state)
    assert "helpers" not in {row["id"] for row in store.list_sessions(limit=None, include_archived=True)}
    assert not (state / "conversations-before/helpers").exists()


def test_a_refused_one_stays_in_the_list_with_the_reason_and_can_be_deleted(
        store: SessionStore, state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refuse(monkeypatch, "helpers")
    convert_some(state)
    row, = [row for row in store.list_sessions(limit=None) if row["id"] == "helpers"]
    assert (row["title"], row["old_form"], row["old_form_reason"]) == ("Helpers", "refused", "its new form would differ")
    page_row, = [row for row in listing.build_sessions_page(local_only=True)["rows"] if row["id"] == "helpers"]
    assert page_row["not_converted"] == "its new form would differ"
    for asked in (lambda: store.get_session("helpers"), lambda: store.update_session("helpers", pinned=True),
                  lambda: store.create_session("helpers", "main")):
        with pytest.raises(old_form.StillOld, match="its new form would differ"):
            asked()
    assert folder(state, "helpers").is_dir()
    store.delete_session("helpers")
    assert store.get_session("helpers") is None and not folder(state, "helpers").exists()
    assert "helpers" not in {row["id"] for row in store.list_sessions(limit=None)}


@pytest.mark.parametrize("way", ["one", "several", "all"])
def test_deleting_from_the_list_converts_none_and_takes_a_refused_one_too(
        store: SessionStore, state: Path, monkeypatch: pytest.MonkeyPatch, way: str) -> None:
    from openprogram.interfaces.server.websocket_actions.session import batch, lifecycle
    refuse(monkeypatch, "helpers")
    convert_some(state, first=["helpers"], seconds=0)
    monkeypatch.setattr(conversion, "_one", lambda *args, **kwargs: pytest.fail("converted"))
    root = store.conversations_path
    monkeypatch.setattr("openprogram.state.store.record.record.conversations_root", lambda: Path(root))
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)
    asked = {"one": lambda: lifecycle.delete_session_now("helpers"),
             "several": lambda: batch.delete_sessions_batch(["helpers", "rewound"]),
             "all": lambda: lifecycle.handle_clear_sessions(SimpleNamespace(send_text=send), {})}[way]
    asyncio.run(asked())
    gone = {"one": {"helpers"}, "several": {"helpers", "rewound"}, "all": set(INDEX)}[way]
    assert {row["id"] for row in store.list_sessions(limit=None, include_archived=True)} == set(INDEX) - gone
    assert not any(folder(state, id).exists() for id in gone)


def test_several_are_archived_at_once(store: SessionStore, state: Path) -> None:
    from openprogram.interfaces.server.websocket_actions.session import batch
    assert asyncio.run(batch.archive_sessions_batch(["rewound", "at-work"], sync_external=False)) == ["rewound", "at-work"]
    assert {row["id"] for row in store.list_sessions(limit=None)} == {"helpers", "summarized"}
    assert store.get_session("at-work")["archived"] and store.get_messages("at-work")


def test_a_request_waits_for_the_record_and_a_refused_one_says_why(
        store: SessionStore, state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    refuse(monkeypatch, "helpers")
    heard: list[Any] = []

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        heard.append(((state / "conversations/rewound/record.sqlite").exists(), (await receive()).get("body")))

    async def ask(path: str, body: bytes = b"") -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []
        given = [{"type": "http.request", "body": body[:9], "more_body": True}, {"type": "http.request", "body": body[9:]}]

        async def receive() -> dict[str, Any]:
            return given.pop(0)

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)
        middle = waiting_requests.OldConversationMiddleware(app)
        await middle({"type": "http", "path": path, "method": "POST", "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]}, receive, send)
        return sent
    root = store.conversations_path
    monkeypatch.setattr(waiting_requests, "conversations_root", lambda: Path(root))
    assert asyncio.run(ask("/api/chat", b'{"session_id": "rewound"}')) == []
    assert heard == [(True, b'{"session')]       # converted before the route, which reads the whole body itself
    start, told = asyncio.run(ask("/api/sessions/helpers/export"))
    assert start["status"] == 409 and "its new form would differ" in json.loads(told["body"])["message"] and len(heard) == 1
    asyncio.run(waiting_requests.before_command({"action": "delete_session", "session_id": "helpers"}))
    with pytest.raises(old_form.StillOld):
        asyncio.run(waiting_requests.before_command({"action": "load_session", "session_id": "helpers"}))


def test_a_new_installation_pays_one_look(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    assert old_form.listed(root) == {} and not old_form.needs_a_pass(root) and not old_form.any_left(root)
    unpack(tmp_path, "helpers")
    assert old_form.needs_a_pass(root) and old_form.any_left(root)


@pytest.mark.parametrize("where", ["the page", "a terminal", "a terminal beside a Worker"])
def test_a_refused_one_is_deleted_from_everywhere(store: SessionStore, state: Path, monkeypatch: pytest.MonkeyPatch, as_owner: Any,
                                                  capsys: pytest.CaptureFixture[str], where: str) -> None:
    from fastapi import FastAPI

    from openprogram.interfaces.cli.commands.conversations import sessions
    from openprogram.interfaces.server.routes import chat
    refuse(monkeypatch, "helpers")
    convert_some(state, first=["helpers"], seconds=0)
    root = Path(store.conversations_path)
    monkeypatch.setattr("openprogram.state.store.record.record.conversations_root", lambda: root)
    monkeypatch.setattr(waiting_requests, "conversations_root", lambda: root)
    app = FastAPI()
    chat.register(app)
    app.add_middleware(waiting_requests.OldConversationMiddleware)
    page = as_owner(app)
    if where == "a terminal":
        monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: None)
    else:
        def request(_endpoint: Any, method: str, path: str, body: Any, **_how: Any) -> tuple[int, Any]:
            answer = page.request(method, path, json=body)
            return answer.status_code, answer.json()
        monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: object())
        monkeypatch.setattr(sessions, "_worker_http", request)
    if where == "the page":
        answer = page.post("/api/sessions/delete", json={"session_id": "helpers"})
        assert (answer.status_code, answer.json()) == (200, {"deleted": True, "session_id": "helpers"})
        assert page.post("/api/sessions/delete", json={"session_id": "helpers"}).status_code == 404
    else:
        monkeypatch.setattr(sessions.terminal, "is_tty", lambda _stream: True)
        monkeypatch.setattr("builtins.input", lambda *_args: "yes")
        assert sessions._cmd_session_delete("helpers") == 0
        assert '"Helpers"' in capsys.readouterr().out       # it is asked about by its title
    assert not folder(state, "helpers").exists() and not old_form.is_old(root, "helpers")


def test_a_terminal_says_why_one_cannot_be_read(store: SessionStore, state: Path, monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    from openprogram.interfaces.cli import application
    refuse(monkeypatch, "helpers")
    convert_some(state, first=["helpers"], seconds=0)
    monkeypatch.setattr(application, "_COMMAND_DISPATCH", {"sessions": lambda _args: store.get_session("helpers")})
    monkeypatch.setattr(application, "_parse_arguments", lambda: (None, SimpleNamespace(command="sessions", json=False)))
    monkeypatch.setattr(application, "_agent_passthrough", lambda _args: None)
    monkeypatch.setattr(application, "_prepare_environment", lambda _args: None)
    monkeypatch.setattr("openprogram.host._platform.runtime_layout.apply_base_environment", lambda: None)
    monkeypatch.setattr("openprogram.operations.worker.lifecycle.use_named_runtime_for_cli", lambda: None)
    monkeypatch.setattr("openprogram.host.process_logging.configure_process_logging", lambda _level: None)
    with pytest.raises(SystemExit) as ended:
        application.main()
    assert ended.value.code == 1 and "its new form would differ" in capsys.readouterr().err


def test_clearing_all_takes_those_that_are_in_no_list(store: SessionStore, state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.interfaces.server.websocket_actions.session import lifecycle
    monkeypatch.setattr("openprogram.state.store.record.record.conversations_root", lambda: Path(store.conversations_path))
    assert "everything" not in {row["id"] for row in store.list_sessions(limit=None, include_archived=True)}

    async def send(_text: str) -> None:
        pass
    asyncio.run(lifecycle.handle_clear_sessions(SimpleNamespace(send_text=send), {}))
    convert_some(state)
    assert store.list_sessions(limit=None, include_archived=True) == [] and not folder(state, "everything").exists()


def test_to_open_a_copy_does_not_convert_what_it_was_copied_from(
        store: SessionStore, state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.interfaces.server.websocket_actions.session.load import _branched_from
    row = {"branched_from": {"session_id": "helpers", "forked": True, "msg_id": "m"}}
    found = _branched_from(row)
    assert found is not None and (found["title"], found["exists"]) == ("Helpers", True)
    assert old_form.is_old(store.conversations_path, "helpers")
    refuse(monkeypatch, "everything")       # in no list, and refused
    convert_some(state, first=["everything"], seconds=0)
    found = _branched_from({"branched_from": {"session_id": "everything"}})
    assert found is not None and found["exists"]
    found = _branched_from({"branched_from": {"session_id": "nobody"}})
    assert found is not None and not found["exists"]


def test_the_upkeep_takes_out_the_row_of_one_whose_folder_went(store: SessionStore, state: Path) -> None:
    from openprogram.operations.utility_host import upkeep
    convert_some(state, first=["rewound"], seconds=0)
    assert len(store.list_sessions(limit=None, include_archived=True)) == 5
    shutil.rmtree(folder(state, "helpers"))
    upkeep.keep(str(store.conversations_path), 0)
    assert "helpers" not in {row["id"] for row in store.list_sessions(limit=None, include_archived=True)}
