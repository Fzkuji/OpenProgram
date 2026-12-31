"""The board over HTTP: who may do what, the refusals, and the notice to the open windows."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI

from openprogram.interfaces.server.routes import project_board
from openprogram.programs.tools.planning.work_board import runs, tasks
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.store.project import project_store
from openprogram.state.store.project.work_board import close_work_boards
from tests.unit.webui.test_wave7_work_board_trajectory_workflow_routes import _call_asgi

OWNER = owner_authority("owner/install/0123456789abcdef")
KEY = {"authority_tier": "paired", "interaction": "non-interactive", "principal_id": "key-1", "speaker_kind": "oauth_client", "speaker_id": "key-1",
       "speaker_display": "key", "scopes": ["projects:read", "projects:write"], "workspace_id": "default", "role": "member"}


@pytest.fixture
def ask(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    close_work_boards()
    project_store.get_default_project()
    monkeypatch.setattr(runs, "pump_soon", lambda _project_id: None)
    monkeypatch.setattr(runs, "reconcile", lambda _project_id: None)
    app = FastAPI()
    project_board.register(app)

    def call(method: str, rest: str = "", body: dict | None = None, authority=OWNER, project: str = "default"):
        status, _headers, text = asyncio.run(
            _call_asgi(app, method, f"/api/projects/{project}/board{rest}", body=body, authority=authority))
        return status, json.loads(text)

    yield call
    close_work_boards()


def test_reading_needs_a_sign_in_and_makes_no_board(ask):
    assert ask("GET", authority=None)[0] == 401
    status, board = ask("GET")
    assert status == 200 and board["items"] == [] and not tasks.exists("default")
    assert ask("GET", project="nowhere")[0] == 404


def test_changes_answer_with_the_task_and_refusals_with_a_code(ask, monkeypatch):
    told: list[tuple] = []
    monkeypatch.setattr("openprogram.host._platform.changes.signal", lambda *topic: told.append(topic))
    status, made = ask("POST", "/add", {"title": "Cart"})
    assert status == 200 and made["item_id"].startswith("wi_") and ("project_board", "default") in told
    assert [row["state"] for row in ask("GET")[1]["items"]] == ["ready"]
    assert ask("POST", "/add", {})[1]["code"] == "title_missing"
    assert ask("POST", "/accept", {"item_id": made["item_id"]})[0] == 409
    assert ask("POST", "/start", {"item_id": "wi_nothing"})[0] == 404
    assert ask("POST", "/paint", {})[0] == 400
    status, answer = ask("GET", f"/tasks/{made['item_id']}/history")
    assert status == 200 and [event["kind"] for event in answer["events"]] == ["created"]


def test_a_key_changes_tasks_but_starts_and_accepts_nothing(ask):
    status, made = ask("POST", "/add", {"title": "From a key"}, authority=KEY)
    assert status == 200
    # It waits for the owner even when ready tasks start by themselves.
    assert tasks.board_of("default").get_item(made["item_id"]).metadata["hold"] is True
    for action in ("start", "plan", "accept", "stop_all", "settings"):
        status, answer = ask("POST", f"/{action}", {"item_id": made["item_id"], "goal": "x"}, authority=KEY)
        assert (status, answer["code"]) == (409, "owner_only"), action


def test_what_a_key_writes_waits_for_the_owner(ask):
    board = tasks.board_of("default")
    item = tasks.add(board, {"title": "The owner's"}).item_id
    board.edit_item(item, metadata={"queued": {"at": 1.0}})
    assert ask("POST", "/edit", {"item_id": item, "description": "something else"}, authority=KEY)[0] == 200
    assert board.get_item(item).metadata == {"hold": True}
    assert ask("POST", "/split", {"item_id": item, "parts": ["One"]}, authority=KEY)[0] == 200
    [part] = tasks.children(board.list_items(), item)
    assert part.metadata["hold"] is True


def test_a_refusal_is_said_in_chinese_too(ask):
    status, answer = ask("POST", "/accept", {"item_id": "wi_none"})
    assert status == 404 and answer["message_zh"] == "看板上没有任务“wi_none”。"


def test_the_routes_for_leases_do_not_go_around_the_board(tmp_path, monkeypatch):
    from openprogram.interfaces.server.routes import projects

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    close_work_boards()
    project_store.get_default_project()
    app = FastAPI()
    projects.register(app)

    def post(rest: str, body: dict, authority=KEY):
        status, _headers, text = asyncio.run(_call_asgi(
            app, "POST", f"/api/projects/default/work-board/items{rest}", body=body, authority=authority))
        return status, json.loads(text)

    try:
        for own in ("queued", "run", "hold"):
            status, answer = post("", {"title": "x", "metadata": {own: {"at": 0}}})
            assert status == 400 and own in answer["error"]
        status, made = post("", {"title": "x", "metadata": {"note": "mine"}})
        assert status == 201 and made["item"]["metadata"] == {"note": "mine", "hold": True}
        assert "hold" not in post("", {"title": "y"}, authority=OWNER)[1]["item"]["metadata"]
        item, board = made["item"]["item_id"], tasks.board_of("default")
        board.begin_run(item, from_statuses=("open",), owner_id=tasks.RUN_OWNER, limit=None)
        status, answer = post(f"/{item}/transition", {"status": "done"})
        assert status == 400 and "started from the board" in answer["error"]
        assert board.get_item(item).status == "in_progress"
    finally:
        close_work_boards()


def test_a_key_for_reading_changes_nothing(ask):
    reader = {**KEY, "scopes": ["projects:read"]}
    assert ask("GET", authority=reader)[0] == 200
    assert ask("POST", "/add", {"title": "x"}, authority=reader)[0] == 403
    assert not tasks.exists("default")


def test_the_topic_reaches_the_windows():
    from openprogram.host._platform import changes

    assert project_board.TOPIC == tasks.TOPIC and project_board.TOPIC in changes._published
