"""Component route tests for Live Control task handoff endpoints (Work Order D7)."""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.server.routes.execution import live_control as lc_routes
from openprogram.programs.applications.live_control import handoff as handoff_mod
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.handoff import HandoffManager


class _FakeSessionStore:
    def __init__(self, metas: dict[str, dict[str, Any]]) -> None:
        self.metas = dict(metas)

    def get_session_meta(self, session_id: str) -> dict[str, Any] | None:
        return self.metas.get(session_id)

    def create_session(self, session_id: str, agent_id: str, *, title: str = "", project_id: str | None = None, **_extra: Any) -> None:
        self.metas[session_id] = {"id": session_id, "agent_id": agent_id, "title": title, "project_id": project_id or "default"}


class _FakeLiveSession:
    def __init__(self, session_id: str = "lc_route_1") -> None:
        self.id = session_id
        self.state = "idle"
        self.ring = FrameRing()
        self.ring.push(jpeg=b"\xff\xd8img\xff\xd9", width=640, height=400)
        self.signals: list[tuple[str, dict[str, Any]]] = []

    def _signal(self, event_type: str, **data: Any) -> None:
        self.signals.append((event_type, data))


def test_handoff_routes_enforce_physical_click_and_allow_post_close_polling(monkeypatch):
    store = _FakeSessionStore({"conv_1": {"id": "conv_1", "agent_id": "agent_a", "title": "Main Chat"}})
    live = _FakeLiveSession(session_id="lc_route_1")
    allow_click = {"ok": False}

    def fake_checker(_sess: Any, _created_at: float) -> tuple[bool, str, str]:
        if allow_click["ok"]:
            return True, "", ""
        return False, "physical_input_required", "Please click Send with your mouse to confirm."

    def fake_turn(session_id: str, agent_id: str, text: str, **kwargs: Any) -> str:
        on_done = kwargs.get("on_done")
        if on_done is not None:
            on_done({"text": "All done from route!"})
        return "exec_route_1"

    mgr = HandoffManager(
        turn_starter=fake_turn,
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=fake_checker,
    )
    monkeypatch.setattr(handoff_mod, "get_handoff_manager", lambda: mgr)

    class _FakeSvc:
        __module__ = "openprogram.programs.applications.live_control.service"

        @staticmethod
        def get(sid: str):
            return live if sid == live.id else None

    monkeypatch.setattr(lc_routes, "_local_owner", lambda _req: None)

    async def _fake_async_svc():
        return _FakeSvc

    monkeypatch.setattr(lc_routes, "_async_service", _fake_async_svc)

    app = FastAPI()
    lc_routes.register(app)
    client = TestClient(app)

    # 1. Propose draft card
    r_prop = client.post(
        f"/api/live-control/sessions/{live.id}/handoffs",
        json={"task": "Run tests", "target_session_id": "conv_1", "with_screenshot": True},
    )
    assert r_prop.status_code == 200
    hid = r_prop.json()["handoff_id"]
    assert r_prop.json()["status"] == "draft"
    assert r_prop.json()["has_screenshot"] is True

    # 2. Submit without physical click -> 403 physical_input_required
    r_denied = client.post(
        f"/api/live-control/sessions/{live.id}/handoffs/{hid}/submit",
        json={"task": "Run tests"},
    )
    assert r_denied.status_code == 403
    assert r_denied.json()["code"] == "physical_input_required"

    # 3. Submit with verified physical click -> starts and finishes
    allow_click["ok"] = True
    r_ok = client.post(
        f"/api/live-control/sessions/{live.id}/handoffs/{hid}/submit",
        json={"task": "Run tests"},
    )
    assert r_ok.status_code == 200
    mgr.join(hid, timeout=1.0)

    # 4. Poll global handoff endpoint even after Live Control session closes
    live.state = "stopped"
    r_poll = client.get(f"/api/live-control/handoffs/{hid}")
    assert r_poll.status_code == 200
    assert r_poll.json()["status"] == "done"
    assert r_poll.json()["result_preview"] == "All done from route!"


def test_handoff_routes_enforce_session_scoping_and_allow_empty_draft(monkeypatch):
    store = _FakeSessionStore({"conv_1": {"id": "conv_1", "agent_id": "agent_a", "title": "Main Chat"}})
    live_a = _FakeLiveSession(session_id="lc_sess_a")
    live_b = _FakeLiveSession(session_id="lc_sess_b")
    mgr = HandoffManager(
        turn_starter=lambda *_a, **_kw: "exec_scoped",
        session_store_getter=lambda: store,
        default_agent_getter=lambda: {"id": "agent_default"},
        physical_checker=lambda _s, _t: (True, "", ""),
    )
    monkeypatch.setattr(handoff_mod, "get_handoff_manager", lambda: mgr)

    class _FakeSvc:
        __module__ = "openprogram.programs.applications.live_control.service"

        @staticmethod
        def get(sid: str):
            return {"lc_sess_a": live_a, "lc_sess_b": live_b}.get(sid)

    monkeypatch.setattr(lc_routes, "_local_owner", lambda _req: None)

    async def _fake_async_svc():
        return _FakeSvc

    monkeypatch.setattr(lc_routes, "_async_service", _fake_async_svc)

    app = FastAPI()
    lc_routes.register(app)
    client = TestClient(app)

    # 1. Propose editable empty draft card on session A
    r_empty = client.post(
        "/api/live-control/sessions/lc_sess_a/handoffs",
        json={"task": "", "target_session_id": "conv_1", "allow_empty": True},
    )
    assert r_empty.status_code == 200
    hid = r_empty.json()["handoff_id"]
    assert r_empty.json()["status"] == "draft"
    assert r_empty.json()["live_session_id"] == "lc_sess_a"

    # 2. Session B must NOT be able to submit or cancel Session A's handoff
    r_cross_submit = client.post(
        f"/api/live-control/sessions/lc_sess_b/handoffs/{hid}/submit",
        json={"task": "Hijack"},
    )
    assert r_cross_submit.status_code == 404

    r_cross_cancel = client.post(f"/api/live-control/sessions/lc_sess_b/handoffs/{hid}/cancel")
    assert r_cross_cancel.status_code == 404

    # 3. Session A can submit with edited task
    r_ok = client.post(
        f"/api/live-control/sessions/lc_sess_a/handoffs/{hid}/submit",
        json={"task": "Actual task"},
    )
    assert r_ok.status_code == 200
    mgr.join(hid, timeout=1.0)

