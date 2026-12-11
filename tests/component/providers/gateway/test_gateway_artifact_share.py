"""A page the user shares, served from this computer to anyone with its link.

After yetone/magpie ``internal/artifact/share_test.go``, ``site/shares.test.mjs``,
``site/live.test.mjs`` and ``site/livedb.test.mjs`` (MIT License, Copyright (c)
yetone): the link at this computer's public address (Anywhere, stood in for),
the link's page and the page in its sandbox, visitors by name, the owner's
one-time link, the page's data as each viewer may read and write it, the names
of ids, the room, a shared page's asset at its own address, and the owner
authentication that lets these in with no key and nothing else.
"""
from __future__ import annotations

import base64
import json

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

ADDRESS = "https://openprogram-box.tail1234.ts.net"
BASE = "http://127.0.0.1:18100"
PAGE = b"<!doctype html><html><head><title>Lunch poll</title></head><body>hi</body></html>"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
CAPS = {"db": {"rules": [{"path": "votes", "read": "view", "write": "interact"},
                         {"path": "config", "read": "view", "write": "owner"}]},
        "room": {"topics": {"cheer": "interact"}}, "user": {"scopes": ["profile"]}, "tts": {}}


@pytest.fixture
def share_mod(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.models.gateway.artifacts import share as artifact_share
    monkeypatch.setattr(artifact_share, "address", lambda: ADDRESS)
    artifact_share._codes.clear()
    artifact_share._signins.clear()
    return artifact_share


@pytest.fixture
def store(share_mod):
    from openprogram.models.gateway.artifacts import store as artifact_store
    return artifact_store


@pytest.fixture
def client(share_mod):
    from openprogram.interfaces.server.routes import artifact_shares, gateway
    app = FastAPI()
    artifact_shares.register(app)
    gateway.register(app)
    return TestClient(app, base_url=BASE, client=("203.0.113.9", 50000))


def _publish(store, caps=CAPS):
    return store.publish(page=PAGE, capabilities=caps, agent="claude-code")


def _session(client, sid, **body):
    reply = client.post(f"/gateway/shared/{sid}/_api/session", json=body)
    assert reply.status_code == 200, reply.text
    return reply.json()


def _db(client, sid, token, **call):
    return client.post(f"/gateway/shared/{sid}/_api/rt/db", content=json.dumps({"t": token, **call}),
                       headers={"Content-Type": "text/plain"})


# The rules (livedb.js parseRules, can, canRead)

def test_the_rules_start_from_the_defaults_and_keep_each_viewers_own(share_mod) -> None:
    rules = share_mod.parse_rules({"rules": [{"path": "config", "read": "view", "write": "owner"}]})
    view, guest, owner = {"id": "", "level": 0}, {"id": "v1", "level": 1}, {"id": "u_me", "level": 3}
    assert share_mod.can(rules, view, ["votes", "a"], False) and not share_mod.can(rules, view, ["votes", "a"], True)
    assert share_mod.can(rules, guest, ["votes", "a"], True)
    assert not share_mod.can(rules, guest, ["config", "a"], True) and share_mod.can(rules, owner, ["config", "a"], True)
    # data/users/<id>/ is that viewer's alone, the owner's too
    assert share_mod.can(rules, guest, ["data", "users", "v1", "x"], True)
    assert not share_mod.can(rules, guest, ["data", "users", "u_me", "x"], False)
    assert not share_mod.can(rules, owner, ["data", "users", "v1", "x"], False)
    assert share_mod.can_read(rules, guest, "data/users/v1/notes")
    assert not share_mod.can_read(rules, view, "data/users/v1/notes")
    for bad in ({"rules": "x"}, {"rules": [{"path": "a", "read": "boss"}]},
                {"rules": [{"path": "a", "read": "owner", "write": "view"}]},
                {"rules": [{"path": "{self}", "read": "view"}]}):
        with pytest.raises(ValueError):
            share_mod.parse_rules(bad)
    assert share_mod.rules_of({"db": {"rules": "x"}}) == share_mod.DEFAULT_RULES


# Sharing (share.go ShareLatest, Unshare, OwnerLink)

def test_sharing_needs_this_computers_public_address(client, share_mod, store, monkeypatch) -> None:
    a = _publish(store)
    monkeypatch.setattr(share_mod, "address", lambda: "")
    refused = client.post("/api/artifacts/share", json={"id": a.id})
    assert refused.status_code == 409 and "Anywhere" in refused.json()["error"]
    assert client.post("/api/artifacts/share", json={"id": "nope"}).status_code == 404


def test_a_shared_page_is_its_link_and_each_version_after(client, store) -> None:
    a = _publish(store)
    first = client.post("/api/artifacts/share", json={"id": a.id}).json()
    sid = first["url"].removeprefix(ADDRESS + "/gateway/shared/").rstrip("/")
    assert first == {"url": f"{ADDRESS}/gateway/shared/{sid}/", "version": 1}
    store.publish(ident=a.id, page=PAGE.replace(b"hi", b"two"), capabilities=CAPS, agent="claude-code", base=1)
    again = client.post("/api/artifacts/share", json={"id": a.id}).json()
    assert again == {"url": first["url"], "version": 2}
    listed = client.get("/api/artifacts/shares").json()
    assert listed["address"] == ADDRESS
    assert [(s["artifact"], s["id"], s["version"]) for s in listed["shares"]] == [(a.id, sid, 2)]
    # the link's page frames the newest version, with its script for a page with a session
    page = client.get(f"/gateway/shared/{sid}/")
    assert page.status_code == 200
    csp = page.headers["content-security-policy"]
    nonce = csp.split("'nonce-", 1)[1].split("'", 1)[0]
    assert "frame-src 'self'" in csp and f'<script nonce="{nonce}">' in page.text
    assert f'src="/gateway/shared/{sid}/_page/#openprogram-share=' in page.text and "Lunch poll" in page.text
    frame = client.get(f"/gateway/shared/{sid}/_page/", headers={"Sec-Fetch-Dest": "iframe"})
    assert frame.status_code == 200 and b"two" in frame.content
    assert frame.headers["content-security-policy"].startswith("sandbox allow-scripts")
    # a shared copy's runtime: data, room and user alone, no page token
    assert '"shared":true' in frame.text and '"tts"' not in frame.text and store.page_token(a.id) not in frame.text
    top = client.get(f"/gateway/shared/{sid}/_page/", headers={"Sec-Fetch-Dest": "document"},
                     follow_redirects=False)
    assert top.status_code == 302 and top.headers["location"] == f"/gateway/shared/{sid}/"
    # stopped: the link is down
    assert client.post("/api/artifacts/unshare", json={"id": a.id}).json() == {"unshared": True}
    assert client.get(f"/gateway/shared/{sid}/").status_code == 404
    assert client.post(f"/gateway/shared/{sid}/_api/session", json={}).status_code == 404


def test_a_page_with_nothing_live_has_no_script(client, store) -> None:
    a = _publish(store, caps=None)
    url = client.post("/api/artifacts/share", json={"id": a.id}).json()["url"]
    page = client.get(url.removeprefix(ADDRESS))
    assert "<script" not in page.text and "#openprogram-share" not in page.text


# Who is viewing (live.js visitors, session)

def test_nobody_a_visitor_and_the_owner_each_get_their_level(client, share_mod, store) -> None:
    a = _publish(store)
    url = client.post("/api/artifacts/share", json={"id": a.id}).json()["url"]
    sid = url.rstrip("/").rsplit("/", 1)[1]
    nobody = _session(client, sid)
    assert nobody["viewer"] == {"id": "", "name": "", "level": "view", "guest": False, "owner": False}
    assert nobody["api"] == f"/gateway/shared/{sid}/_api/rt" and set(nobody["caps"]) == {"db", "room", "user"}
    made = client.post("/gateway/shared/_visitors", json={"name": " Ada​  Lovelace\n"})
    assert made.status_code == 201
    v = made.json()
    assert v["name"] == "Ada Lovelace"
    assert client.get("/gateway/shared/_visitors/me", headers={"Authorization": f"Bearer {v['key']}"}).json() \
        == {"id": v["id"], "name": "Ada Lovelace"}
    renamed = client.patch("/gateway/shared/_visitors/me", json={"name": "Ada"},
                           headers={"Authorization": f"Bearer {v['key']}"})
    assert renamed.json() == {"id": v["id"], "name": "Ada"}
    assert client.get("/gateway/shared/_visitors/me", headers={"Authorization": "Bearer nope"}).status_code == 401
    guest = _session(client, sid, visitor=v["key"])
    assert guest["viewer"] == {"id": v["id"], "name": "Ada", "level": "interact", "guest": True, "owner": False}
    # the owner's link: a one-time code, traded for a key
    link = client.post("/api/artifacts/owner-link", json={"id": a.id}).json()["url"]
    assert link.startswith(url + "#owner=")
    code = link.split("#owner=", 1)[1]
    owner = _session(client, sid, code=code)
    assert owner["viewer"]["owner"] and owner["viewer"]["id"] == store.viewer_id() and owner["ownerKey"]
    assert not _session(client, sid, code=code)["viewer"]["owner"]  # spent
    assert _session(client, sid, owner=owner["ownerKey"])["viewer"]["level"] == "owner"
    assert share_mod.claims_of(owner["token"], sid)["l"] == 3
    assert share_mod.claims_of(owner["token"], "a" * 16) is None
    assert share_mod.claims_of(owner["token"] + "x", sid) is None


def test_sign_ins_from_one_place_are_held_to_the_hours_rate(client, share_mod) -> None:
    for _ in range(share_mod.VISITOR_RATE):
        assert client.post("/gateway/shared/_visitors", json={"name": "x"}).status_code == 201
    assert client.post("/gateway/shared/_visitors", json={"name": "x"}).status_code == 429
    assert client.post("/gateway/shared/_visitors", json={"name": "​"}).status_code == 400


# The page's data (livedb.js Store.call as a viewer)

def test_each_viewer_reads_and_writes_what_the_rules_let_them(client, store) -> None:
    a = _publish(store)
    sid = client.post("/api/artifacts/share", json={"id": a.id}).json()["url"].rstrip("/").rsplit("/", 1)[1]
    me = store.viewer_id()
    store.batch(a.id, [{"op": "set", "path": f"data/users/{me}/notes", "data": {"secret": 1}},
                       {"op": "set", "path": "config/main", "data": {"title": "Lunch"}}])
    nobody = _session(client, sid)["token"]
    v = client.post("/gateway/shared/_visitors", json={"name": "Ada"}).json()
    guest = _session(client, sid, visitor=v["key"])["token"]
    code = client.post("/api/artifacts/owner-link", json={"id": a.id}).json()["url"].split("#owner=", 1)[1]
    owner = _session(client, sid, code=code)["token"]

    refused = _db(client, sid, nobody, op="set", path="votes/ada", data={"n": 1})
    assert refused.status_code == 400 and refused.json()["error"]["code"] == "invalid_argument"
    assert refused.headers["access-control-allow-origin"] == "*"
    assert _db(client, sid, guest, op="set", path="votes/ada", data={"n": 1}).json() == {}
    assert store.doc(a.id, "votes/ada")["data"] == {"n": 1}
    assert _db(client, sid, guest, op="set", path="config/main", data={}).status_code == 400
    assert _db(client, sid, owner, op="update", path="config/main", data={"title": "Dinner"}).status_code == 200
    # data/users/<id>/ is theirs alone
    assert _db(client, sid, guest, op="get", path=f"data/users/{me}/notes").json() == {"doc": None}
    assert _db(client, sid, owner, op="get", path=f"data/users/{me}/notes").json()["doc"]["data"] == {"secret": 1}
    assert _db(client, sid, guest, op="set", path=f"data/users/{v['id']}/notes", data={"mine": True}).json() == {}
    votes = _db(client, sid, nobody, op="query", collection="votes").json()["docs"]
    assert [d["id"] for d in votes] == ["ada"]
    lease = _db(client, sid, guest, op="acquire", path="votes/lock", holder="ada", ttlMs=5000).json()
    assert lease["lease"]["acquired"] is True
    assert _db(client, sid, "forged.token", op="get", path="votes/ada").status_code == 401
    names = client.post(f"/gateway/shared/{sid}/_api/rt/profiles",
                        content=json.dumps({"t": nobody, "ids": [v["id"], me, "u_other"]})).json()["profiles"]
    assert names[v["id"]] == {"id": v["id"], "name": "Ada", "guest": True}
    assert names[me]["guest"] is False and names["u_other"]["name"] == ""


# The room (live.js ShareLive)

def test_the_room_ranks_its_viewers_and_tells_them_what_changed(client, store) -> None:
    a = _publish(store)
    sid = client.post("/api/artifacts/share", json={"id": a.id}).json()["url"].rstrip("/").rsplit("/", 1)[1]
    v = client.post("/gateway/shared/_visitors", json={"name": "Ada"}).json()
    guest = _session(client, sid, visitor=v["key"])["token"]
    nobody = _session(client, sid)["token"]
    with client.websocket_connect(f"/gateway/shared/{sid}/_api/rt/live?t={guest}") as ada, \
            client.websocket_connect(f"/gateway/shared/{sid}/_api/rt/live?t={nobody}") as reader:
        assert ada.receive_json()["t"] == "hi" and reader.receive_json()["t"] == "hi"
        ada.send_json({"t": "join", "room": "~"})
        bar = ada.receive_json()
        assert bar["t"] == "joined" and bar["room"] == "~" and bar["peers"][0]["presence"] == {"name": "Ada",
                                                                                             "owner": False}
        reader.send_json({"t": "join", "room": "", "ref": 1})
        assert reader.receive_json() == {"t": "error", "code": "not_granted", "message": "sign in to be in the room",
                                         "ref": 1}
        ada.send_json({"t": "join", "room": "", "ref": 2})
        assert ada.receive_json()["t"] == "joined"
        ada.send_json({"t": "emit", "room": "", "topic": "boss", "ref": 3})
        assert ada.receive_json()["code"] == "not_permitted"
        ada.send_json({"t": "emit", "room": "", "topic": "cheer", "data": {"x": 1}})
        heard = ada.receive_json()
        assert heard["t"] == "msg" and heard["from"]["by"] == v["id"] and heard["data"] == {"x": 1}
        # a write is told to each page that can read it
        assert _db(client, sid, guest, op="set", path="votes/ada", data={"n": 2}).status_code == 200
        assert ada.receive_json() == {"t": "changed", "paths": ["votes/ada"]}
        assert reader.receive_json() == {"t": "changed", "paths": ["votes/ada"]}
    with pytest.raises(Exception):
        with client.websocket_connect(f"/gateway/shared/{sid}/_api/rt/live?t=forged"):
            pass


# A shared page's asset at its own address (shares.js blobContent)

def test_a_shared_pages_asset_is_served_to_anyone_while_it_is_shared(client, store, monkeypatch) -> None:
    from openprogram.models.gateway.artifacts import assets as artifact_assets
    from openprogram.models.gateway.mcp import serve as mcp_serve
    monkeypatch.setattr(mcp_serve, "local", lambda request: False)
    a = _publish(store)
    aid = artifact_assets.upload(a.id, PNG, "image/png")["id"]
    assert client.get(f"/gateway/artifacts/_blob/{aid}").status_code == 403
    client.post("/api/artifacts/share", json={"id": a.id})
    got = client.get(f"/gateway/artifacts/_blob/{aid}")
    assert got.status_code == 200 and got.content == PNG
    client.post("/api/artifacts/unshare", json={"id": a.id})
    assert client.get(f"/gateway/artifacts/_blob/{aid}").status_code == 403


# Owner authentication: these alone, with no key, through the public address

def test_the_public_address_reaches_the_shared_page_and_no_owner_api(share_mod) -> None:
    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState

    app = FastAPI()

    @app.api_route("/gateway/shared/{rest:path}", methods=["GET", "POST", "PATCH"])
    def shared(rest: str):
        return {"shared": rest}

    @app.get("/gateway/artifacts/{rest:path}")
    def artifacts(rest: str):
        return {"artifact": rest}

    @app.get("/gateway/openai/v1/models")
    def models():
        return {"data": []}

    @app.post("/api/artifacts/share")
    def owner_only():
        return {"ok": True}

    state = OwnerAuthState.from_raw_token(bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
                                          bind_host="127.0.0.1", port=18100, allowed_origins=())
    state.allow_origins(added=[ADDRESS])
    guarded = OwnerAuthMiddleware(app, auth_state=state)
    # as Funnel's proxy hands it on: from loopback, the public Host, forwarded
    funnel = {"X-Forwarded-For": "198.51.100.7", "X-Forwarded-Proto": "https"}
    with TestClient(guarded, base_url=ADDRESS.replace("https", "http"), client=("127.0.0.1", 50000)) as c:
        assert c.get("/gateway/shared/abcdefghijklmnop/", headers=funnel).json() == {
            "shared": "abcdefghijklmnop/"}
        # the page in its sandbox, and its runtime's calls, come from an opaque origin
        assert c.get("/gateway/shared/abcdefghijklmnop/_page/", headers={
            **funnel, "Sec-Fetch-Site": "cross-site"}).status_code == 200
        assert c.post("/gateway/shared/abcdefghijklmnop/_api/rt/db", headers={
            **funnel, "Origin": "null", "Sec-Fetch-Site": "cross-site"}).status_code == 200
        assert c.post("/gateway/shared/_visitors", headers={**funnel, "Origin": ADDRESS}).status_code == 200
        # another site's page is still refused
        assert c.post("/gateway/shared/_visitors", headers={**funnel, "Origin": "https://evil.example"}
                      ).status_code == 403
        # an asset at its own address, read alone; nothing else of an artifact
        assert c.get("/gateway/artifacts/_blob/" + "a" * 32, headers=funnel).status_code == 200
        assert c.get("/gateway/artifacts/" + "a" * 26 + "/", headers=funnel).status_code == 401
        assert c.get("/gateway/openai/v1/models", headers=funnel).status_code == 401
        assert c.post("/api/artifacts/share", headers={**funnel, "Origin": ADDRESS}).status_code == 401
        assert c.delete("/gateway/shared/abcdefghijklmnop/", headers=funnel).status_code == 401
