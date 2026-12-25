"""Which computers take part: only the person's own, only once the one at an address has proved itself, and keys only to
one of theirs."""
from __future__ import annotations

import http.server
import json
import threading

import pytest

from tests.component.operations.own_computers.test_moved_conversations import make_conversation
from tests.component.operations.own_computers.test_same_setup import add_server, by_itself, read, setting, write
from tests.support.own_computers import computers, pair, say_whose


@pytest.fixture
def two(tmp_path):
    with computers(tmp_path, "Studio", "Laptop") as (studio, laptop):
        yield studio, laptop


@pytest.fixture
def stranger():
    """Another program at an address that was given to somebody else; the address, and what it was sent."""
    heard: list[tuple[str, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            heard.append((self.path, self.headers.get("Authorization") or ""))
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", heard
    server.shutdown()
    server.server_close()


def at_address(machine_id: str, address: str) -> None:
    from openprogram.host.machines import change_entry
    change_entry(machine_id, lambda raw: raw.update(proves=True, connection={**raw["connection"], "url": address}))


def remove_machine(machine_id: str) -> None:
    from openprogram.host.machines import delete_machine
    delete_machine(machine_id)


def asked_after(machine_id: str, change: str) -> str:
    """How a request ends that comes after this computer heard a change, on a connection it had before."""
    from openprogram.operations.own_computers.computer import Away, Computer
    other = Computer(machine_id)
    remove_machine(machine_id) if change == "removed" else say_whose(machine_id, False)
    try:
        other.ask("POST", "/catalog", {"kinds": []})
    except Away as exc:
        return exc.code
    return "answered"


def test_a_stranger_at_an_old_address_is_sent_nothing(two, stranger):
    studio, laptop = two
    address, heard = stranger
    other = pair(studio, laptop)
    studio.call(at_address, other, address)
    status, said = studio.ask("POST", f"/machines/{other}/compare", {})
    assert (status, said["code"]) == (409, "offline")
    assert heard and all(path.startswith("/api/auth/challenge") and not credential for path, credential in heard), heard


@pytest.mark.parametrize(("mine", "code"), [(None, "not_asked"), (False, "not_mine")])
def test_only_the_persons_own_computers_take_part(two, mine, code):
    studio, laptop = two
    other = pair(studio, laptop, mine=mine)
    studio.call(make_conversation, "local_a", None, ["hello", "yes"])
    state = studio.ask("GET", "")[1]
    assert state["computers"] == [] and state["not_asked"] == ([{"id": other, "name": "Laptop"}] if mine is None else [])
    assert studio.ask("PATCH", f"/machines/{other}", {"on": True})[0] == 404
    for path, body in ((f"/machines/{other}/compare", {}), (f"/machines/{other}/sync", {"on": True}),
                       ("/moves/plan", {"session_id": "local_a", "machine_id": other})):
        status, said = studio.ask("POST", path, body)
        assert (status, said["code"]) == (409, code) and said["message_zh"], path
    studio.call(say_whose, other, True)
    assert [computer["id"] for computer in studio.ask("GET", "")[1]["computers"]] == [other]
    assert studio.ask("POST", f"/machines/{other}/compare", {})[0] == 200


@pytest.mark.parametrize(("change", "code"), [("removed", "unpaired"), ("not mine", "not_mine")])
def test_a_computer_that_is_removed_meanwhile_gets_nothing_more(two, change, code):
    studio, laptop = two
    assert studio.call(asked_after, pair(studio, laptop), change) == code


@pytest.mark.parametrize("there", [None, False])
def test_keys_go_only_to_a_computer_that_is_the_persons_own_there(two, there):
    studio, laptop = two
    other = pair(studio, laptop, there=there)
    laptop.call(add_server, "search", {"command": ["npx", "search"], "env": {"API_KEY": "s3cr3t-of-laptop"}})
    laptop.call(setting, "own_computers.give_keys", True)
    shown = studio.ask("POST", f"/machines/{other}/compare", {"kinds": ["mcp", "keys"]})[1]
    assert shown["notices"] == ["not_mine_there"] and [row["id"] for row in shown["rows"]] == ["mcp/search"]
    given = studio.call(contents_of, other, ["keys/mcp/search", "mcp/search"])
    assert list(given) == ["mcp/search"] and "s3cr3t" not in json.dumps(given)
    # The rest goes on without them.
    laptop.call(write, {"commands/plan.md": "Plan it."})
    studio.call(by_itself, other)
    assert studio.call(read, "commands/plan.md") == "Plan it."


def test_a_connection_for_one_conversation_is_answered_nothing(monkeypatch):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.identity import own_computers
    from openprogram.runtime.permissions.authority import owner_authority

    app, bound = FastAPI(), {}

    @app.middleware("http")
    async def signed_in(request: Request, call_next):
        request.scope.setdefault("state", {}).update(authority=owner_authority("owner/install/0123456789abcdef"), **bound)
        return await call_next(request)

    own_computers.register(app)
    monkeypatch.setattr("openprogram.operations.own_computers.answers.catalog", lambda *_a, **_k: {})
    app.state.owner_auth = None
    client = TestClient(app, client=("127.0.0.1", 1))
    assert client.post("/api/own-computers/catalog", json={}).status_code == 200
    bound["session_id"] = "local_a"
    assert client.post("/api/own-computers/catalog", json={}).status_code == 403
    assert client.get("/api/own-computers").status_code == 403


def test_the_development_version_asks_about_no_computer(monkeypatch):
    from types import SimpleNamespace

    from openprogram.operations.own_computers import computer

    laptop = SimpleNamespace(id="m1", name="Laptop", mine=None, enabled=True)
    monkeypatch.setattr(computer, "list_machines", lambda: [laptop])
    monkeypatch.setattr(computer.peer, "is_paired", lambda _machine: True)
    for profile, asked in (("", [{"id": "m1", "name": "Laptop"}]), ("dev", [])):
        monkeypatch.setattr("openprogram.state.paths.get_active_profile", lambda profile=profile: profile)
        assert computer.not_asked() == asked


def contents_of(machine_id: str, idents: list[str]) -> dict:
    from openprogram.operations.own_computers.computer import Computer
    return Computer(machine_id).ask("POST", "/contents", {"ids": idents, "keys": True})["items"]
