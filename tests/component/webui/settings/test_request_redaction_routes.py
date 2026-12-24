"""/api/request-redaction and /api/session/{id}/hidden-secrets: the owner's
alone, and no answer holds a value. The secret is hidden by a model call as
every turn makes it."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from openprogram.interfaces.server.routes.settings import request_redaction as routes
from openprogram.models.providers.request_hygiene import redaction
from openprogram.state.secrets import choices, hidden

PASSWORD = "kX83hHs73hsQz"


@pytest.fixture(autouse=True)
def profile(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    for name in ("_state", "_compiled", "_key"):
        monkeypatch.setattr(choices, name, None)
    held = (hidden._private, hidden._once, hidden._missed, redaction._seen, redaction._recalled)
    for kept in held:
        kept.clear()
    yield tmp_path
    hidden.flush()
    for kept in held:
        kept.clear()


def _client(monkeypatch, *, owner: bool = True) -> TestClient:
    from fastapi.responses import JSONResponse

    refused = None if owner else JSONResponse({"error": "forbidden"}, status_code=403)
    monkeypatch.setattr(routes, "require_owner_route", lambda request, scope: ({}, refused))
    app = FastAPI()
    routes.register(app)
    return TestClient(app)


def _ask(monkeypatch, *, turn: str = "turn-1", session: str = "chat", sealed: bool = False, fields=None) -> str:
    """One model call of ``session``; what the provider got."""
    from types import SimpleNamespace

    from openprogram.models.providers import usage_port
    from openprogram.models.providers.types import AssistantMessage, Context, TextContent, ThinkingContent, ToolResultMessage, Usage

    monkeypatch.setitem(usage_port._providers, "request_context",
                        lambda _=None: SimpleNamespace(session_id=session, execution_id=turn))
    monkeypatch.setattr(redaction, "_session_field", lambda _session, name: (fields or {}).get(name))
    messages = [ToolResultMessage(tool_call_id="c", tool_name="read", timestamp=1,
                                  content=[TextContent(text=f"DB_PASSWORD={PASSWORD}")])]
    if sealed:
        messages.append(AssistantMessage(content=[ThinkingContent(thinking="", thinking_signature="sealed")], api="a",
                                         provider="p", model="m", usage=Usage(), timestamp=2))
    sent, vault = redaction.prepared(Context(messages=messages))
    if vault is not None:
        assert vault.restore(sent.messages[0].content[0].text) == f"DB_PASSWORD={PASSWORD}"
    hidden.flush()
    return str(sent.model_dump())


def test_only_the_owner_asks(monkeypatch) -> None:
    client = _client(monkeypatch, owner=False)
    for method, path in (("GET", "/api/request-redaction"), ("POST", "/api/request-redaction/own"),
                         ("DELETE", "/api/request-redaction/own/x"), ("DELETE", "/api/request-redaction/allowed/x"),
                         ("POST", "/api/request-redaction/allowed"), ("POST", "/api/request-redaction/check"),
                         ("POST", "/api/request-redaction/forget"), ("GET", "/api/session/s/hidden-secrets"),
                         ("POST", "/api/session/s/hidden-secrets/x")):
        assert client.request(method, path).status_code == 403, path


def test_a_hidden_password_is_shown_allowed_and_hidden_again(monkeypatch) -> None:
    client = _client(monkeypatch)
    assert client.get("/api/session/chat/hidden-secrets").json()["secrets"] == []
    assert PASSWORD not in _ask(monkeypatch)
    answer = client.get("/api/session/chat/hidden-secrets")
    (row,) = answer.json()["secrets"]
    assert (row["label"], row["name"], row["place"], row["allowed"]) == ("Password", "DB_PASSWORD", "tool_result", "")
    path = f"/api/session/chat/hidden-secrets/{row['id']}"

    assert client.post(path, json={"allow": "always"}).json()["secrets"][0]["allowed"] == "always"
    assert PASSWORD in _ask(monkeypatch) and PASSWORD in _ask(monkeypatch, session="other")
    assert client.post(path, json={"allow": ""}).json()["secrets"][0]["allowed"] == ""
    assert PASSWORD not in _ask(monkeypatch)

    client.post(path, json={"allow": "once"})
    assert PASSWORD not in _ask(monkeypatch, session="other", turn="turn-2")
    assert PASSWORD in _ask(monkeypatch, turn="turn-2") and PASSWORD in _ask(monkeypatch, turn="turn-2")
    assert PASSWORD not in _ask(monkeypatch, turn="turn-3")

    assert client.post(path, json={"allow": "project"}).json()["code"] == "no_project"
    assert client.post("/api/session/chat/hidden-secrets/ffffffff", json={"allow": "always"}).status_code == 404
    assert PASSWORD not in answer.text + client.get("/api/request-redaction").text


def test_an_entry_of_ones_own_hides_from_the_next_request_on(monkeypatch) -> None:
    client = _client(monkeypatch)
    refused = client.post("/api/request-redaction/own", json={"name": "x", "kind": "value", "text": "123"})
    assert refused.status_code == 400 and refused.json()["code"] == "too_short"
    view = client.post("/api/request-redaction/own", json={"name": "File", "kind": "value", "text": "DB_PASS"}).json()
    assert view["own"][0]["name"] == "File" and "DB_PASS" not in json.dumps(view)
    assert view["added"] == view["own"][0]["id"]
    assert client.post("/api/request-redaction/own", json={"kind": "value", "text": "DB_PASS"}).json()["added"] == ""
    assert "DB_PASS" not in _ask(monkeypatch)
    # The later choice counts: shown always, then hidden as an entry again.
    row = next(row for row in client.get("/api/session/chat/hidden-secrets").json()["secrets"] if row["kind"] == "own")
    client.post(f"/api/session/chat/hidden-secrets/{row['id']}", json={"allow": "always"})
    assert "DB_PASS" in _ask(monkeypatch)
    again = client.post("/api/request-redaction/own", json={"kind": "value", "text": "DB_PASS"}).json()
    assert again["allowed"] == [] and "DB_PASS" not in _ask(monkeypatch)
    found = client.post("/api/request-redaction/check", json={"text": f"a\nDB_PASSWORD={PASSWORD}"}).json()["found"]
    assert [(row["line"], row["kind"]) for row in found] == [(2, "own"), (2, "password")]
    assert client.delete(f"/api/request-redaction/own/{view['own'][0]['id']}").json()["own"] == []
    assert client.delete(f"/api/request-redaction/own/{view['own'][0]['id']}").status_code == 404
    assert "DB_PASS" in _ask(monkeypatch)


def test_sealed_reasoning_survives_a_restart_and_is_forgotten_on_request(monkeypatch) -> None:
    client = _client(monkeypatch)
    shown = _ask(monkeypatch, sealed=True).split("DB_PASSWORD=")[1][:19]
    assert client.get("/api/request-redaction").json()["summary"]["kept"] == 1
    redaction._seen.clear()  # another process
    redaction._recalled.clear()
    assert redaction.Vault().restore(shown) == PASSWORD
    assert client.post("/api/request-redaction/forget").json()["summary"]["kept"] == 0
    redaction._seen.clear()
    hidden._missed.clear()
    assert redaction.Vault().restore(shown) == shown


def test_a_private_chat_leaves_nothing_but_the_count(monkeypatch, profile) -> None:
    client = _client(monkeypatch)
    _ask(monkeypatch, session="private-chat", sealed=True, fields={"private": True})
    assert len(client.get("/api/session/private-chat/hidden-secrets").json()["secrets"]) == 1
    view = client.get("/api/request-redaction").json()
    assert view["summary"]["values"] == 1 and view["summary"]["kept"] == 0 and view["recent"] == []
    stored = b"".join(path.read_bytes() for path in profile.rglob("*") if path.is_file())
    assert b"private-chat" not in stored and PASSWORD.encode() not in stored


def test_an_agent_on_the_gateway_is_listed_by_its_name(monkeypatch) -> None:
    from openprogram.models.gateway.masking import masked_json

    client = _client(monkeypatch)
    monkeypatch.setattr(redaction, "_session_field", lambda *_: None)
    asyncio.run(masked_json({"input": f"DB_PASSWORD={PASSWORD}"}, "codex", note="responses"))
    hidden.flush()
    (row,) = client.get("/api/request-redaction").json()["recent"]
    assert (row["agent"], row["agent_name"], row["place"]) == ("codex", "Codex", "request")
    view = client.post("/api/request-redaction/allowed", json={"id": row["id"]}).json()
    assert view["recent"] == [] and view["allowed"][0]["scope"] == "always"
    sent, vault = asyncio.run(masked_json({"input": f"DB_PASSWORD={PASSWORD}"}, "codex", note="responses"))
    assert PASSWORD in str(sent) and not vault
    assert client.delete(f"/api/request-redaction/allowed/{view['allowed'][0]['id']}").json()["allowed"] == []
