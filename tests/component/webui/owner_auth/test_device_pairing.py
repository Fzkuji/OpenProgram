"""Another device pairs once and stays signed in across Web restarts."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.server.device_access import (
    IDLE_LIMIT_SECONDS,
    PAIRING_TTL_SECONDS,
    DeviceRegistry,
    label_from_user_agent,
)
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState


RAW_TOKEN = bytes(range(32))
OWNER_PRINCIPAL_ID = "owner/install/0123456789abcdef"
LAN_ORIGIN = "http://192.168.1.20:18100"


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def _state(devices: DeviceRegistry | None = None) -> OwnerAuthState:
    state = OwnerAuthState.from_raw_token(
        RAW_TOKEN,
        owner_principal_id=OWNER_PRINCIPAL_ID,
        bind_host="0.0.0.0",
        port=18100,
        allowed_origins=(LAN_ORIGIN,),
    )
    if devices is not None:
        state.devices = devices
    return state


def _app(state: OwnerAuthState):
    async def api(request: Request):
        return JSONResponse({
            "tier": request.scope["state"]["authority"].get("authority_tier"),
            "device": request.scope["state"].get("device_id"),
        })

    async def socket(ws):
        await ws.accept()
        await ws.send_text("hello")
        try:
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            return

    app = Starlette(routes=[
        Route("/api/x", api, methods=["GET", "POST"]),
        WebSocketRoute("/ws", socket),
    ])
    return OwnerAuthMiddleware(app, auth_state=state)


def _owner(state):
    return {"Authorization": f"Bearer {state.token}"}


def test_browser_pairs_with_a_code_and_keeps_a_device_cookie():
    state = _state()
    code, _expires = state.devices.create_pairing()
    # A real Safari User-Agent, comma and all.
    iphone = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")
    with TestClient(_app(state), base_url=LAN_ORIGIN) as client:
        response = client.post(
            "/api/auth/pair",
            headers={"origin": LAN_ORIGIN, "user-agent": iphone},
            json={"code": code},
        )
        assert response.status_code == 204
        cookie = response.headers["set-cookie"]
        assert cookie.startswith(f"{state.device_cookie_name}=opd1.")
        assert "HttpOnly" in cookie and "samesite=strict" in cookie.lower()
        assert "Max-Age=34560000" in cookie and "Domain=" not in cookie
        assert code not in cookie

        body = client.get("/api/x").json()
        assert body["tier"] == "owner"
        assert body["device"] is not None
        assert client.get("/api/auth/session").status_code == 204
        # Cookie mutations still need the exact Origin.
        assert client.post("/api/x").status_code == 403

    [device] = state.devices.list()
    assert device["label"] == "Safari on iPhone"


def test_a_code_works_once_and_never_after_it_expires():
    clock = Clock()
    state = _state(DeviceRegistry(clock=clock))
    code, _ = state.devices.create_pairing()
    stale, _ = state.devices.create_pairing()
    with TestClient(_app(state), base_url=LAN_ORIGIN) as client:
        assert client.post("/api/auth/pair", json={"code": code}).status_code == 200
        again = client.post("/api/auth/pair", json={"code": code})
        assert again.status_code == 401
        assert again.json() == {"error": "pairing_rejected"}
        clock.now += PAIRING_TTL_SECONDS + 1
        assert client.post("/api/auth/pair", json={"code": stale}).status_code == 401


@pytest.mark.parametrize("body", [
    b"{}",
    b'{"code":"short"}',
    b'{"code":"x","extra":1}',
    b"x" * 513,
])
def test_bad_pair_requests_are_refused_alike(body):
    state = _state()
    state.devices.create_pairing()
    with TestClient(_app(state), base_url=LAN_ORIGIN) as client:
        response = client.post(
            "/api/auth/pair",
            headers={"content-type": "application/json"},
            content=body,
        )
        assert response.status_code == 401
        assert response.json() == {"error": "pairing_rejected"}


def _wrong(credential: str) -> str:
    """``credential`` with one character of its secret changed. The last
    character of base64 can carry unused bits, so the one before it changes."""
    kept = credential[-2]
    return credential[:-2] + ("B" if kept == "A" else "A") + credential[-1]


def test_native_client_gets_a_bearer_that_survives_a_new_owner_token(tmp_path: Path):
    path = tmp_path / "web" / "devices.json"
    first = _state(DeviceRegistry(path))
    code, _ = first.devices.create_pairing(label="Work laptop")
    with TestClient(_app(first), base_url=LAN_ORIGIN) as client:
        paired = client.post("/api/auth/pair", json={"code": code}).json()
    credential = paired["token"]
    assert credential.startswith("opd1.")
    assert paired["name"]
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    stored = path.read_text(encoding="utf-8")
    assert credential.rsplit(".", 1)[1] not in stored

    # A restart: new owner token, registry read back from disk.
    restarted = OwnerAuthState.from_raw_token(
        bytes(reversed(range(32))),
        owner_principal_id=OWNER_PRINCIPAL_ID,
        bind_host="0.0.0.0",
        port=18100,
        allowed_origins=(LAN_ORIGIN,),
    )
    restarted.devices = DeviceRegistry(path)
    with TestClient(_app(restarted), base_url=LAN_ORIGIN) as client:
        body = client.get("/api/x", headers={"Authorization": f"Bearer {credential}"}).json()
        assert body == {"tier": "owner", "device": paired["device_id"]}
        # A wrong bearer never falls back to anything.
        assert client.get(
            "/api/x", headers={"Authorization": f"Bearer {_wrong(credential)}"}
        ).status_code == 401
    assert restarted.devices.list()[0]["label"] == "Work laptop"


def test_the_phone_app_socket_names_its_credential_as_a_subprotocol():
    """apps/mobile: a page at openprogram://app cannot set WebSocket headers."""
    from openprogram.interfaces.server.owner_auth import APP_ORIGIN, APP_SUBPROTOCOL, APP_BEARER_PREFIX

    state = _state()
    code, _ = state.devices.create_pairing()
    seen: dict = {}

    async def socket(ws):
        seen["subprotocols"] = list(ws.scope.get("subprotocols") or [])
        seen["headers"] = [value for key, value in ws.scope["headers"] if key == b"sec-websocket-protocol"]
        seen["device"] = ws.scope["state"].get("device_id")
        await ws.accept()
        await ws.send_text("hello")

    app = OwnerAuthMiddleware(Starlette(routes=[WebSocketRoute("/ws", socket)]), auth_state=state)
    with TestClient(app, base_url=LAN_ORIGIN) as client:
        credential = client.post("/api/auth/pair", json={"code": code}).json()["token"]
        offered = [APP_SUBPROTOCOL, APP_BEARER_PREFIX + credential]
        host = {"host": "192.168.1.20:18100"}
        with client.websocket_connect("/ws", headers={"origin": APP_ORIGIN, **host}, subprotocols=offered) as ws:
            assert ws.accepted_subprotocol == APP_SUBPROTOCOL
            assert ws.receive_text() == "hello"
        assert seen["subprotocols"] == [APP_SUBPROTOCOL]
        assert credential.encode() not in b"".join(seen["headers"])
        assert seen["device"] is not None

        refused = [
            # The credential from any other page origin.
            ({"origin": LAN_ORIGIN}, offered),
            # Without the app's own subprotocol, or with a wrong credential.
            ({"origin": APP_ORIGIN}, [APP_BEARER_PREFIX + credential]),
            ({"origin": APP_ORIGIN}, [APP_SUBPROTOCOL, APP_BEARER_PREFIX + _wrong(credential)]),
            # The app origin with no credential at all.
            ({"origin": APP_ORIGIN}, [APP_SUBPROTOCOL]),
        ]
        for headers, protocols in refused:
            with pytest.raises(WebSocketDenialResponse):
                with client.websocket_connect("/ws", headers={**headers, **host}, subprotocols=protocols) as ws:
                    ws.receive_text()
        # Plain HTTP from the app origin is refused: the app's requests go through its native proxy.
        assert client.get("/api/auth/session", headers={"origin": APP_ORIGIN,
                                                        "Authorization": f"Bearer {credential}"}).status_code == 403


def test_idle_devices_are_forgotten():
    clock = Clock()
    registry = DeviceRegistry(clock=clock)
    code, _ = registry.create_pairing()
    _device, credential = registry.redeem(code)
    clock.now += IDLE_LIMIT_SECONDS - 10
    assert registry.verify(credential) is not None
    clock.now += IDLE_LIMIT_SECONDS + 1
    assert registry.verify(credential) is None
    assert registry.list() == []


def test_revoking_a_device_refuses_it_and_closes_its_socket():
    state = _state()
    code, _ = state.devices.create_pairing()
    with TestClient(_app(state), base_url=LAN_ORIGIN) as client:
        paired = client.post("/api/auth/pair", json={"code": code}).json()
        bearer = {"Authorization": f"Bearer {paired['token']}"}
        with client.websocket_connect("/ws", headers={**bearer, "host": "192.168.1.20:18100"}) as ws:
            assert ws.receive_text() == "hello"
            assert state.devices.revoke(paired["device_id"])
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_text()
            assert closed.value.code == 4401
        assert client.get("/api/x", headers=bearer).status_code == 401
        # The owner's own clients are untouched.
        assert client.get("/api/x", headers=_owner(state)).status_code == 200


def test_device_routes_list_rename_revoke_and_mint_codes():
    from openprogram.interfaces.server.routes.identity.devices import router

    state = _state()
    app = FastAPI()
    app.state.owner_auth = state
    app.include_router(router)
    wrapped = OwnerAuthMiddleware(app, auth_state=state)
    with TestClient(wrapped, base_url=LAN_ORIGIN) as client:
        minted = client.post("/api/auth/pairings", headers=_owner(state), json={"label": "Phone"})
        assert minted.status_code == 200
        assert minted.json()["origins"] == [LAN_ORIGIN]
        paired = client.post("/api/auth/pair", json={"code": minted.json()["code"]}).json()

        listing = client.get("/api/auth/devices", headers={"Authorization": f"Bearer {paired['token']}"}).json()
        assert listing["current"] == paired["device_id"]
        assert [d["label"] for d in listing["devices"]] == ["Phone"]
        assert "secret_hash" not in json.dumps(listing)

        assert client.patch(
            f"/api/auth/devices/{paired['device_id']}",
            headers=_owner(state), json={"label": "My phone"},
        ).status_code == 204
        assert state.devices.list()[0]["label"] == "My phone"
        assert client.delete(f"/api/auth/devices/{paired['device_id']}", headers=_owner(state)).status_code == 204
        assert client.delete(f"/api/auth/devices/{paired['device_id']}", headers=_owner(state)).status_code == 404


@pytest.mark.parametrize("ua,label", [
    ("Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36", "Chrome on Android"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15", "Safari on Mac"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0 Safari/537.36 Edg/131.0", "Edge on Windows"),
    ("", "Device"),
])
def test_label_from_user_agent(ua, label):
    assert label_from_user_agent(ua) == label


@pytest.mark.parametrize("profile,expected", [
    (None, "my-mac"),
    ("dev", "my-mac (Dev)"),
    ("staging", "my-mac (staging)"),
])
def test_native_pairing_name_includes_active_profile(monkeypatch, profile, expected):
    import socket

    monkeypatch.setattr(socket, "gethostname", lambda: "my-mac.local")
    if profile is None:
        monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    else:
        monkeypatch.setenv("OPENPROGRAM_PROFILE", profile)
    state = _state()
    code, _ = state.devices.create_pairing()
    with TestClient(_app(state), base_url=LAN_ORIGIN) as client:
        paired = client.post("/api/auth/pair", json={"code": code}).json()
    assert paired["name"] == expected


def test_pair_accepts_json_charset_header():
    state = _state()
    code, _ = state.devices.create_pairing(label="Phone")
    with TestClient(_app(state), base_url=LAN_ORIGIN) as client:
        resp = client.post(
            "/api/auth/pair",
            headers={"content-type": "application/json; charset=utf-8"},
            content=json.dumps({"code": code}).encode("utf-8"),
        )
        assert resp.status_code == 200


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch):
    """Two Workers of one profile that share the codes."""
    from openprogram.state.backend_adapter import reset_state_backend_adapter

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    monkeypatch.setenv("OPENPROGRAM_MULTI_WORKER", "1")
    monkeypatch.setenv("OPENPROGRAM_STATE_BACKEND", "sqlite")
    reset_state_backend_adapter()
    devices_path = state_dir / "web" / "devices.json"
    yield DeviceRegistry(devices_path), DeviceRegistry(devices_path)
    reset_state_backend_adapter()


def test_multi_worker_pairing_code_cannot_be_redeemed_twice(cluster):
    worker1, worker2 = cluster
    code, _ = worker1.create_pairing(label="Tablet")
    # Worker 2 redeems the cluster-backed code first.
    first = worker2.redeem(code, label_hint="w2")
    assert first is not None
    # Worker 1 still has the code in its local _pairings dict, but must NOT redeem it again!
    assert worker1.redeem(code, label_hint="w1") is None


def _paired(registry: DeviceRegistry, **asked):
    return registry.redeem(registry.create_pairing(**asked)[0])


def test_a_code_ends_with_the_device_that_asked_for_it(tmp_path: Path):
    clock = Clock()
    registry = DeviceRegistry(tmp_path / "web" / "devices.json", clock=clock)
    phone, _ = _paired(registry)
    tablet, _ = _paired(registry)
    used, _ = _paired(registry, maker=phone.id)
    code, _ = registry.create_pairing(maker=phone.id)
    others = [registry.create_pairing()[0], registry.create_pairing(maker=tablet.id)[0]]
    assert registry.revoke(phone.id)
    assert registry.redeem(code) is None and registry.spend(code) is False
    assert all(registry.redeem(other) for other in others)
    assert used.id not in {device["id"] for device in registry.list()}, "what it had let in ends with it"

    # The same when it is forgotten for being unused.
    clock.now += IDLE_LIMIT_SECONDS - 10
    code, _ = registry.create_pairing(maker=tablet.id)
    clock.now += 20
    assert registry.redeem(code) is None


def test_what_a_device_let_in_ends_with_it_or_goes_on_with_its_newer_entry(tmp_path: Path):
    registry = DeviceRegistry(tmp_path / "web" / "devices.json", clock=Clock())
    phone, _ = _paired(registry, mine=True)
    tablet, _ = _paired(registry, maker=phone.id, mine=True)
    listed, _ = _paired(registry, maker=phone.id, mine=True)
    guest, _ = _paired(registry, maker=tablet.id, mine=True)
    known = "k" * 43
    assert registry.bind_key(listed.id, known) == "new"
    ended: list[str] = []
    registry.watch(guest.id, lambda: ended.append(guest.id))
    again, _ = _paired(registry, mine=True)
    assert registry.revoke(phone.id, heir=again.id)
    assert {row["maker"] for row in map(registry.row, (tablet.id, listed.id))} == {again.id}
    # Nobody has to be asked, as its maker is still here.
    assert registry.row(tablet.id)["mine"] is True

    assert registry.revoke(again.id, keep={known}) and ended == [guest.id]
    [left] = DeviceRegistry(tmp_path / "web" / "devices.json", clock=Clock()).list()
    assert (left["id"], left["mine"]) == (listed.id, None), "its maker is gone, so the owner is asked"
    assert registry.set_mine(listed.id, True) and registry.row(listed.id)["mine"] is True


def test_a_code_ends_with_its_device_in_every_worker(cluster):
    from openprogram.interfaces.server import device_access
    from openprogram.state.backend_adapter import get_state_backend_adapter

    worker1, worker2 = cluster
    phone, _ = _paired(worker1)
    code, _ = worker1.create_pairing(maker=phone.id, mine=True, kind="phone")
    other, _ = worker1.create_pairing(mine=False, member="a" * 32, kind="computer")
    assert worker2.revoke(phone.id)
    assert len(get_state_backend_adapter().list_prefix(device_access._CLUSTER_PAIRINGS_NS)) == 1
    assert worker1.redeem(code) is None and worker2.redeem(code) is None
    device, _ = worker2.redeem(other)
    row = worker1.row(device.id)
    assert (row["mine"], row["member"], row["kind"], row["maker"]) == (False, "a" * 32, "computer", None)


def test_a_code_asked_for_over_http_ends_with_that_device(monkeypatch):
    from openprogram.interfaces.server.routes.identity import remote_access
    from openprogram.interfaces.server.routes.identity.devices import router

    monkeypatch.setattr(remote_access, "pairing_warnings", lambda _request, _routes: [])
    state = _state()
    app = FastAPI()
    app.state.owner_auth = state
    app.include_router(router)
    phone, token = _paired(state.devices)
    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url=LAN_ORIGIN) as client:
        def code(headers):
            return client.post("/api/auth/pairings", headers=headers, json={}).json()["code"]

        of_phone, of_owner = code({"Authorization": f"Bearer {token}"}), code(_owner(state))
        assert state.devices.revoke(phone.id)
        assert client.post("/api/auth/pair", json={"code": of_phone}).status_code == 401
        assert client.post("/api/auth/pair", json={"code": of_owner}).status_code == 200


def test_a_code_never_gives_more_than_its_maker_has():
    registry = DeviceRegistry()

    def maker(mine, browser=False):
        code, _ = registry.create_pairing(mine=mine)
        return registry.redeem(code, browser=browser)[0].id

    makers = {"here": None, "mine": maker(True), "unasked": maker(None), "only here": maker(False),
              "browser": maker(True, browser=True)}
    given = {name: [_paired(registry, maker=device, mine=mine)[0].mine for mine in (True, None, False)]
             for name, device in makers.items()}
    assert given == {"here": [True, None, False], "mine": [True, None, False], "unasked": [None, None, False],
                     "only here": [False, False, False], "browser": [None, None, False]}
    # What the maker has when the code is used counts, not when it asked for it.
    code, _ = registry.create_pairing(maker=makers["mine"], mine=True)
    registry.set_mine(makers["mine"], False)
    assert registry.redeem(code)[0].mine is False


def test_a_device_of_the_list_is_removed_from_it_only_at_this_computer(tmp_path: Path, monkeypatch):
    from openprogram.host.my_devices import key, rules, store
    from openprogram.interfaces.server.routes.identity import remote_access
    from openprogram.interfaces.server.routes.identity.devices import router

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(remote_access, "pairing_warnings", lambda _request, _routes: [])
    state = _state()
    app = FastAPI()
    app.state.owner_auth = state
    app.include_router(router)
    mac = key.b64(b"m" * 32)
    inside = lambda: mac in rules.devices_in(store.load())  # noqa: E731
    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url=LAN_ORIGIN) as client:
        def row(**asked):
            code = client.post("/api/auth/pairings", headers=_owner(state), json=asked).json()["code"]
            device, token = state.devices.redeem(code)
            return device.id, {"Authorization": f"Bearer {token}"}

        def delete(device, headers):
            return client.delete(f"/api/auth/devices/{device}", headers=headers)

        (first, bearer), (second, _), (stranger, _) = row(mine=True), row(mine=False), row()
        assert [d["mine"] for d in state.devices.list()] == [True, False, None]
        for device in (first, second):
            assert state.devices.bind_key(device, mac) == "new"
        assert state.devices.bind_key(stranger, key.b64(b"s" * 32)) == "new"
        store.write(rules.make_add(store.load(), mac, "computer", key.public()))

        web, cookie = state.devices.redeem(state.devices.create_pairing()[0], browser=True)
        refused = delete(first, {"cookie": f"{state.device_cookie_name}={cookie}", "origin": LAN_ORIGIN})
        assert (refused.status_code, refused.json()) == (403, {"detail": "not_in_a_browser"})
        # A computer that has paired again ends its replaced credential.
        assert delete(first, bearer).status_code == 204 and inside()
        assert delete(stranger, _owner(state)).status_code == 204 and inside()
        # At this computer: it would join again, whatever this entry says. The others hear of it as it is written.
        monkeypatch.setattr(store, "_listeners", [lambda _changes: state.devices.revoke(second)])
        assert delete(second, _owner(state)).status_code == 204 and not inside()
        assert [d["id"] for d in state.devices.list()] == [web.id]


@pytest.fixture
def client_of(tmp_path, monkeypatch):
    """The sign-in of a computer and a client of its device routes."""
    from openprogram.interfaces.server.routes.identity import remote_access
    from openprogram.interfaces.server.routes.identity.devices import router

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(remote_access, "pairing_warnings", lambda _request, _routes: [])
    state, app = _state(), FastAPI()
    app.state.owner_auth = state
    app.include_router(router)
    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url=LAN_ORIGIN) as client:
        yield state, client


def test_a_device_that_ends_its_own_older_entry_keeps_what_it_let_in(client_of):
    state, client = client_of
    old, bearer = state.devices.redeem(state.devices.create_pairing(mine=True)[0])
    code = client.post("/api/auth/pairings", headers={"Authorization": f"Bearer {bearer}"}, json={}).json()["code"]
    tablet, _ = state.devices.redeem(code)
    new, bearer = state.devices.redeem(state.devices.create_pairing(mine=True)[0])
    assert client.delete(f"/api/auth/devices/{old.id}", headers={"Authorization": f"Bearer {bearer}"}).status_code == 204
    assert state.devices.row(tablet.id)["maker"] == new.id
    # At this computer it is the device that is removed, with all it let in.
    assert client.delete(f"/api/auth/devices/{new.id}", headers=_owner(state)).status_code == 204
    assert state.devices.list() == []


def test_the_owner_who_pairs_a_removed_computer_gets_the_new_token(client_of, monkeypatch):
    from openprogram.interfaces.server import my_devices_exchange

    state, client = client_of
    monkeypatch.setattr(my_devices_exchange, "exchange", SimpleNamespace(come_back=state.renew_token))
    _, bearer = state.devices.redeem(state.devices.create_pairing()[0])
    old = state.token
    asked = client.post("/api/auth/pairings", headers={"Authorization": f"Bearer {bearer}"}, json={}).json()
    assert "token" not in asked and state.token == old
    assert client.post("/api/auth/pairings", headers=_owner(state), json={}).json()["token"] == state.token != old


def test_a_browser_that_is_paired_stays_the_same_device():
    state = _state()
    with TestClient(_app(state), base_url=LAN_ORIGIN) as client:
        def pair(code):
            return client.post("/api/auth/pair", headers={"origin": LAN_ORIGIN}, json={"code": code})

        first = pair(state.devices.create_pairing()[0])
        [device] = state.devices.list()
        assert device["kind"] == "browser"
        code, _ = state.devices.create_pairing(label="Again")
        again = pair(code)
        assert again.status_code == 204
        assert again.headers["set-cookie"] == first.headers["set-cookie"]
        assert [d["id"] for d in state.devices.list()] == [device["id"]]
        assert pair(code).status_code == 401, "the code is used"
        assert client.get("/api/x").json()["device"] == device["id"]

        # A native client that names no origin is a new device, whatever cookie it has.
        assert client.post("/api/auth/pair", json={"code": state.devices.create_pairing()[0]}).status_code == 200
        assert len(state.devices.list()) == 2

        # With a cookie that is no longer good the browser is a new device.
        assert state.devices.revoke(device["id"])
        assert pair(state.devices.create_pairing()[0]).status_code == 204
        assert device["id"] not in {d["id"] for d in state.devices.list()}
        assert client.get("/api/x").status_code == 200


def test_a_browser_paired_with_an_earlier_version_is_known_by_its_cookie(tmp_path: Path):
    path = tmp_path / "devices.json"
    registry = DeviceRegistry(path)
    [(web, cookie), (phone, bearer)] = [registry.redeem(registry.create_pairing()[0]) for _ in range(2)]
    assert registry.verify(cookie, browser=True) == web.id and registry.verify(bearer) == phone.id
    assert [(d["id"], d["kind"]) for d in DeviceRegistry(path).list()] == [(web.id, "browser"), (phone.id, "")]


def test_idle_expiry_notifies_watchers_and_blocks_rename(tmp_path: Path):
    clock = Clock()
    path = tmp_path / "web" / "devices.json"
    registry = DeviceRegistry(path, clock=clock)
    code, _ = registry.create_pairing(label="OldPhone")
    device, _cred = registry.redeem(code)
    fired: list[str] = []
    registry.watch(device.id, lambda: fired.append(device.id))

    clock.now += IDLE_LIMIT_SECONDS + 1
    assert registry.rename(device.id, "Renamed") is False
    assert fired == [device.id]
    assert registry.list() == []


def test_watch_on_already_revoked_device_notifies_immediately():
    registry = DeviceRegistry()
    code, _ = registry.create_pairing()
    device, _cred = registry.redeem(code)
    assert registry.revoke(device.id) is True

    fired: list[str] = []
    unwatch = registry.watch(device.id, lambda: fired.append("revoked"))
    unwatch()
    assert fired == ["revoked"]


def test_unlinked_devices_file_clears_in_memory_devices_and_notifies_watchers(tmp_path: Path):
    path = tmp_path / "web" / "devices.json"
    registry = DeviceRegistry(path)
    code, _ = registry.create_pairing()
    device, cred = registry.redeem(code)
    fired: list[str] = []
    registry.watch(device.id, lambda: fired.append(device.id))

    path.unlink()
    assert registry.verify(cred) is None
    assert registry.list() == []
    assert fired == [device.id]


def test_corrupt_nan_timestamp_device_is_ignored_on_load(tmp_path: Path):
    path = tmp_path / "web" / "devices.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({
            "version": 1,
            "devices": [{
                "id": "0123456789abcdef",
                "label": "Bad",
                "created_at": 1.0,
                "last_used_at": float("nan"),
                "secret_hash": "a" * 64,
            }],
        }, allow_nan=True),
        encoding="utf-8",
    )
    registry = DeviceRegistry(path)
    assert registry.list() == []


def test_device_registry_save_uses_replace_file_retry(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from openprogram.host._platform import filesystem

    real = os.replace
    attempts: list[str] = []

    def flaky_replace(source, target, *args, **kwargs):
        attempts.append(os.fspath(target))
        if len(attempts) <= 2:
            err = PermissionError(13, "locked")
            err.winerror = 32
            raise err
        return real(source, target, *args, **kwargs)

    monkeypatch.setattr(filesystem, "_sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(os, "replace", flaky_replace)

    path = tmp_path / "web" / "devices.json"
    registry = DeviceRegistry(path)
    code, _ = registry.create_pairing(label="WinPhone")
    device, cred = registry.redeem(code)
    assert len(attempts) == 3
    assert registry.verify(cred) == device.id


def test_windows_ipconfig_skips_virtual_adapters_and_picks_physical_wifi(monkeypatch):
    from openprogram.host.security import remote_access as ways

    ipconfig_zh_with_vpn_and_wsl = """\
Windows IP 配置

未知适配器 Meta:

   连接特定的 DNS 后缀 . . . . . . . :
   IPv4 地址 . . . . . . . . . . . . : 198.18.0.1
   子网掩码  . . . . . . . . . . . . : 255.255.0.0
   默认网关. . . . . . . . . . . . . :

以太网适配器 vEthernet (WSL (Hyper-V firewall)):

   连接特定的 DNS 后缀 . . . . . . . :
   本地链接 IPv6 地址. . . . . . . . : fe80::1%42
   IPv4 地址 . . . . . . . . . . . . : 172.24.160.1
   子网掩码  . . . . . . . . . . . . : 255.255.240.0
   默认网关. . . . . . . . . . . . . :

以太网适配器 VirtualBox Host-Only Network:

   连接特定的 DNS 后缀 . . . . . . . :
   IPv4 地址 . . . . . . . . . . . . : 192.168.56.1
   子网掩码  . . . . . . . . . . . . : 255.255.255.0
   默认网关. . . . . . . . . . . . . :

以太网适配器 VMware Network Adapter VMnet8:

   连接特定的 DNS 后缀 . . . . . . . :
   IPv4 地址 . . . . . . . . . . . . : 192.168.159.1
   子网掩码  . . . . . . . . . . . . : 255.255.255.0
   默认网关. . . . . . . . . . . . . :

未知适配器 WireGuard Tunnel:

   连接特定的 DNS 后缀 . . . . . . . :
   IPv4 地址 . . . . . . . . . . . . : 10.8.0.2
   子网掩码  . . . . . . . . . . . . : 255.255.255.0
   默认网关. . . . . . . . . . . . . : 10.8.0.1

无线局域网适配器 WLAN:

   连接特定的 DNS 后缀 . . . . . . . : lan
   本地链接 IPv6 地址. . . . . . . . : fe80::abcd%9
   IPv4 地址 . . . . . . . . . . . . : 192.168.31.88
   子网掩码  . . . . . . . . . . . . : 255.255.255.0
   默认网关. . . . . . . . . . . . . : fe80::1%9
                                       192.168.31.1
"""
    ranked, virtual_ips = ways.parse_windows_ipconfig_lan_candidates(ipconfig_zh_with_vpn_and_wsl)
    assert ranked == ["192.168.31.88"]
    assert {"172.24.160.1", "192.168.56.1", "192.168.159.1", "10.8.0.2"} <= virtual_ips

    monkeypatch.setattr(ways.sys, "platform", "win32")
    monkeypatch.setattr(ways, "_windows_lan", None)
    asked = []
    monkeypatch.setattr(ways, "_windows_ipconfig_text", lambda: asked.append(1) or ipconfig_zh_with_vpn_and_wsl)
    # Even if UDP probes hit Clash TUN (198.18.0.1) and getaddrinfo returns WSL first, Wi-Fi wins.
    monkeypatch.setattr(ways, "_socket_lan_candidates", lambda include_hostname=True: ["198.18.0.1", "172.24.160.1"])
    assert [ways.lan_address() for _ in range(3)] == ["192.168.31.88"] * 3
    # It is asked every minute, so the program is run again only when an address has changed.
    assert len(asked) == 1
    monkeypatch.setattr(ways, "_socket_lan_candidates", lambda include_hostname=True: ["198.18.0.1"])
    assert ways.lan_address() == "192.168.31.88" and len(asked) == 2


def test_windows_lan_address_returns_empty_when_only_virtual_adapters_exist(monkeypatch):
    from openprogram.host.security import remote_access as ways

    only_virtual = """\
Windows IP Configuration

Ethernet adapter vEthernet (WSL):

   IPv4 Address. . . . . . . . . . . : 172.24.160.1
   Subnet Mask . . . . . . . . . . . : 255.255.240.0
   Default Gateway . . . . . . . . . :

Ethernet adapter vEthernet (Default Switch):

   IPv4 Address. . . . . . . . . . . : 172.22.144.1
   Subnet Mask . . . . . . . . . . . : 255.255.240.0
   Default Gateway . . . . . . . . . :
"""
    monkeypatch.setattr(ways.sys, "platform", "win32")
    monkeypatch.setattr(ways, "_windows_lan", None)
    monkeypatch.setattr(ways, "_windows_ipconfig_text", lambda: only_virtual)
    monkeypatch.setattr(ways, "_socket_lan_candidates", lambda include_hostname=True: ["172.24.160.1"])
    assert ways.lan_address() == ""


def test_create_pairing_refreshes_lan_listener_and_surfaces_diagnostics(monkeypatch):
    from openprogram.host.security import remote_access as ways
    from openprogram.interfaces.server import lan_listener
    from openprogram.interfaces.server.routes.identity.devices import router

    state = OwnerAuthState.from_raw_token(
        RAW_TOKEN,
        owner_principal_id=OWNER_PRINCIPAL_ID,
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(LAN_ORIGIN,),
    )
    app = FastAPI()
    app.state.owner_auth = state
    app.include_router(router)
    wrapped = OwnerAuthMiddleware(app, auth_state=state)

    monkeypatch.setattr(lan_listener, "configured", lambda: False)
    monkeypatch.setattr(lan_listener, "origin", lambda: "")
    monkeypatch.setattr(ways, "lan_firewall_warning", lambda port: f"blocked port {port}")

    with TestClient(wrapped, base_url=LAN_ORIGIN) as client:
        res = client.post("/api/auth/pairings", headers=_owner(state), json={"label": "iPhone"})
        assert res.status_code == 200
        body = res.json()
        assert body["origins"] == [LAN_ORIGIN]
        assert any("loopback (127.0.0.1:18100)" in w for w in body["warnings"])
        assert "blocked port 18100" in body["warnings"]

    refreshed: list[bool] = []

    async def fake_apply(auth_arg, app_arg):
        refreshed.append(True)
        auth_arg.allow_origins(added=["http://192.168.1.99:18100"])
        return "http://192.168.1.99:18100"

    monkeypatch.setattr(lan_listener, "configured", lambda: True)
    monkeypatch.setattr(lan_listener, "apply", fake_apply)
    monkeypatch.setattr(lan_listener, "origin", lambda: "http://192.168.1.99:18100")
    monkeypatch.setattr(ways, "lan_firewall_warning", lambda port: None)

    with TestClient(wrapped, base_url=LAN_ORIGIN) as client:
        res = client.post("/api/auth/pairings", headers=_owner(state), json={"label": "iPhone"})
        assert res.status_code == 200
        assert refreshed == [True]
        assert res.json()["origins"][0] == "http://192.168.1.99:18100"


def test_cli_web_pair_accepts_runtime_origin_preserves_via_and_prints_warnings(monkeypatch, capsys):
    from openprogram.interfaces.cli import worker_client
    from openprogram.interfaces.cli.commands.background_processes.web_devices import cmd_web_pair

    runtime_lan = "http://192.168.31.88:18100"
    tailnet = "https://win-pc.tailnet.ts.net"
    full_link = f"{runtime_lan}/#pair=abc123&via=https%3A%2F%2Fwin-pc.tailnet.ts.net"
    asked: list[dict] = []

    monkeypatch.setattr(worker_client, "require_backend_endpoint", lambda: object())
    monkeypatch.setattr(
        worker_client,
        "request",
        lambda endpoint, method, path, body: asked.append(body) or (
            200,
            {
                "code": "abc123",
                "expires_at": 9_999_999_999.0,
                "origins": [runtime_lan, tailnet],
                "links": {runtime_lan: full_link, tailnet: f"{tailnet}/#pair=abc123&via=http%3A%2F%2F192.168.31.88%3A18100"},
                "warnings": ["Windows Firewall is blocking inbound connections on TCP port 18100"],
            },
        ),
    )
    monkeypatch.setattr("openprogram.interfaces.cli.commands.background_processes.web_devices.print_qr", lambda url: None)

    rc = cmd_web_pair(runtime_lan, "Phone")
    captured = capsys.readouterr()
    assert rc == 0
    assert full_link in captured.out
    assert "Windows Firewall is blocking" in captured.err
    assert "every device you add later" in captured.out

    assert cmd_web_pair(runtime_lan, None, mine=False) == 0
    assert "Only for someone you trust completely" in capsys.readouterr().out
    assert asked == [{"mine": True, "label": "Phone"}, {"mine": False}]


NONCE = "A" * 43


def _proof(credential: str, nonce: str, state: str) -> str:
    """What the device computes: it holds the secret, the server its hash."""
    key = hashlib.sha256(credential.rsplit(".", 1)[1].encode("ascii")).digest()
    message = b"openprogram-device-challenge-v1\0" + base64.urlsafe_b64decode(nonce + "=") + b"\0" + state.encode("ascii")
    return base64.urlsafe_b64encode(hmac.digest(key, message, "sha256")).rstrip(b"=").decode("ascii")


def test_the_server_proves_itself_to_a_device_that_sends_no_credential(tmp_path: Path):
    path = tmp_path / "web" / "devices.json"
    clock = Clock()
    state = _state(DeviceRegistry(path, clock=clock))
    credentials = []
    for _ in range(2):
        code, _ = state.devices.create_pairing()
        credentials.append(state.devices.redeem(code)[1])
    revoked, idle = (credential.split(".")[1] for credential in credentials)

    with TestClient(_app(state), base_url=LAN_ORIGIN) as client:
        def ask(device: str, nonce: str = NONCE):
            return client.get("/api/auth/challenge", params={"nonce": nonce, "device": device})

        assert ask(revoked).json() == {"device": "paired", "proof": _proof(credentials[0], NONCE, "paired")}
        other = "B" * 42 + "A"
        assert ask(revoked, other).json()["proof"] == _proof(credentials[0], other, "paired")

        # Only this server can say that the device is no longer paired, and it still can after a restart.
        assert state.devices.revoke(revoked)
        clock.now += IDLE_LIMIT_SECONDS + 1
        for _ in range(2):
            assert ask(revoked).json() == {"device": "revoked", "proof": _proof(credentials[0], NONCE, "revoked")}
            assert ask(idle).json() == {"device": "revoked", "proof": _proof(credentials[1], NONCE, "revoked")}
            assert state.devices.verify(credentials[1]) is None
            state.devices = DeviceRegistry(path, clock=clock)

        assert ask("0" * 16).status_code == 401, "a device of another server"
        assert ask(revoked, "short").status_code == 400
        assert client.get("/api/auth/challenge", params={"nonce": NONCE, "device": revoked, "revision": ""}).status_code == 400
    assert state.devices.list() == []


def test_a_pairing_that_gives_no_rights_opens_nothing(monkeypatch):
    from openprogram.interfaces.server import owner_auth

    state = _state()
    _, token = state.devices.redeem(state.devices.create_pairing()[0])
    bearer = {"Authorization": f"Bearer {token}"}
    with TestClient(_app(state), base_url=LAN_ORIGIN) as client:
        assert client.get("/api/x", headers=bearer).status_code == 200 and state.verify_bearer(token)
        # Less than the owner's: it acts with that, and not where only the owner may.
        monkeypatch.setattr(owner_auth, "rights_of", lambda _row, _owner: {"authority_tier": "paired"})
        assert client.get("/api/x", headers=bearer).json()["tier"] == "paired" and not state.verify_bearer(token)
        monkeypatch.setattr(owner_auth, "rights_of", lambda _row, _owner: None)
        assert client.get("/api/x", headers=bearer).status_code == 401
        assert client.get("/api/auth/session", headers=bearer).status_code == 401
        with pytest.raises(WebSocketDenialResponse):
            with client.websocket_connect("/ws", headers={**bearer, "host": "192.168.1.20:18100"}):
                pass
        assert client.get("/api/x", headers=_owner(state)).status_code == 200


def test_the_server_remembers_a_bounded_number_of_revoked_devices(tmp_path: Path):
    path = tmp_path / "web" / "devices.json"
    registry = DeviceRegistry(path)
    devices = []
    for _ in range(66):
        code, _ = registry.create_pairing()
        devices.append(registry.redeem(code)[0].id)
        registry.revoke(devices[-1])
    known = [device for device in devices if DeviceRegistry(path).prove(device, NONCE)]
    assert known == devices[2:]
