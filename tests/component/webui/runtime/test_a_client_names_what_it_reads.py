"""A client that keeps the lists and shows few frames asks for those alone.

``?frames=`` in the address of the socket, ``since`` and ``fields`` on
``list_sessions``, ``fields`` and ``known`` on ``list_projects``, ``fields`` on
``load_session``. A client that names nothing gets everything, as before.
"""
from __future__ import annotations

import contextlib
import json
import uuid

import pytest
from websockets.sync.client import connect

from tests.support.live_worker import Say, live_worker


class Client:
    def __init__(self, worker, frames: str | None = None):
        address = worker.url.replace("http", "ws", 1) + "/ws" + (f"?frames={frames}" if frames else "")
        self.socket = connect(address, additional_headers={"Authorization": f"Bearer {worker.token}"},
                              max_size=None, proxy=None)
        self.seen: list[dict] = []

    def next(self) -> dict:
        frame = json.loads(self.socket.recv(timeout=20))
        self.seen.append(frame)
        return frame

    def until(self, match) -> dict:
        while not match(frame := self.next()):
            pass
        return frame

    def ask(self, action: str, answer: str, **fields) -> dict:
        request = str(uuid.uuid4())
        self.socket.send(json.dumps({"action": action, "request_id": request, **fields}))
        return self.until(lambda frame: frame["type"] == answer
                          and request in (frame.get("request_id"), (frame.get("data") or {}).get("request_id")
                                          if isinstance(frame.get("data"), dict) else None))

    def kinds(self) -> set[str]:
        """The types that came, each up to now: a ping is answered behind them."""
        self.socket.send("ping")
        self.until(lambda frame: frame["type"] == "pong")
        return {frame["type"] for frame in self.seen}


@pytest.fixture
def worker(tmp_path):
    with live_worker(tmp_path) as running:
        yield running


@contextlib.contextmanager
def _client(worker, frames: str | None = None):
    client = Client(worker, frames)
    with contextlib.closing(client.socket):
        yield client


def _turn(client: Client, worker, session: str, text: str) -> None:
    worker.model.reply(Say(f"answer to {text}"))
    client.socket.send(json.dumps({"action": "chat", "session_id": session, "text": text, "history_version": 3,
                                   "client_request_id": uuid.uuid4().hex}))
    client.until(lambda frame: frame["type"] == "running_task_clear")
    worker.wait_idle(session)


def _store():
    from openprogram.runtime.context.session_database import default_db

    return default_db()


def test_a_socket_gets_the_frames_it_names_and_the_answers_to_its_requests(worker):
    named = "chat_ack,running_task_clear,chat_response:stream_event:text"
    with _client(worker) as whole, _client(worker, named) as some:
        for client in (whole, some):
            client.ask("list_sessions", "sessions_list")
        _turn(some, worker, "local_named", "hello")
        whole.until(lambda frame: frame["type"] == "running_task_clear")
        assert some.kinds() == {"worker_capabilities", "pong", "sessions_list", "chat_ack", "running_task_clear", "chat_response"}
        assert {frame["data"]["event"]["type"] for frame in some.seen if frame["type"] == "chat_response"} == {"text"}
        assert {"provider_info", "session_updated", "context_stats"} & whole.kinds()


def test_a_kept_list_is_asked_only_for_what_changed(worker):
    with _client(worker) as client:
        _turn(client, worker, "local_first", "one")
        _turn(client, worker, "local_second", "two")

        def ask(since: str) -> dict:
            return client.ask("list_sessions", "sessions_list", local_only=True, include_archived=False, since=since,
                              fields=["title", "updated_at", "project_id"])

        whole = ask("")
        assert {row["id"] for row in whole["data"]} == {"local_first", "local_second"}
        assert {name for row in whole["data"] for name in row} == {"id", "title", "updated_at", "project_id"}
        assert "changes" not in whole

        nothing = ask(whole["stamp"])
        assert (nothing["changes"], nothing["data"], nothing["removed"]) == (True, [], [])
        assert len(json.dumps(nothing)) < 300

        _store().update_session("local_first", title="Renamed")
        renamed = ask(nothing["stamp"])
        assert [(row["id"], row["title"]) for row in renamed["data"]] == [("local_first", "Renamed")]

        _store().update_session("local_first", archived=True)
        _store().delete_session("local_second")
        gone = ask(renamed["stamp"])
        assert (gone["data"], sorted(gone["removed"])) == ([], ["local_first", "local_second"])

        for unusable in ("nonsense", "1:2", f"0:{whole['stamp'].partition(':')[2]}"):
            assert "changes" not in ask(unusable)


def test_projects_that_are_the_same_are_not_sent_again(worker):
    with _client(worker) as client:
        def ask(**known) -> dict:
            return client.ask("list_projects", "projects_list", local_only=True, fields=["name", "is_default"], **known)["data"]

        first = ask()
        assert first["projects"] and all(set(row) == {"id", "name", "is_default"} for row in first["projects"])
        again = ask(known=first["digest"])
        assert again["unchanged"] is True and "projects" not in again
        assert "projects" in ask(known="another")
        everything = client.ask("list_projects", "projects_list")["data"]
        assert "digest" not in everything and "session_ids" in everything["projects"][0]


def test_a_read_carries_the_fields_named_beside_the_transcript(worker):
    with _client(worker) as client:
        _turn(client, worker, "local_read", "hello")
        some = client.ask("load_session", "session_loaded", session_id="local_read", history_version=3,
                          fields=["settings", "run_active", "active_branch_id"])["data"]
        assert set(some) == {"request_id", "action", "id", "turns", "window", "settings", "run_active", "active_branch_id"}
        whole = client.ask("load_session", "session_loaded", session_id="local_read", history_version=3)["data"]
        assert whole["turns"] == some["turns"] and {"branches", "context_stats", "todos", "summary"} <= set(whole)


def test_the_machines_come_without_what_a_client_does_not_name(worker):
    with _client(worker) as client:
        some = client.ask("list_machines", "machines", fields=["items"])["data"]
        whole = client.ask("list_machines", "machines")["data"]
        assert whole["kinds"] and "kinds" not in some
        assert some["items"] == whole["items"]
