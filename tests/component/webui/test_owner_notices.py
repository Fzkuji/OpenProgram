"""Whether the owner is told that something happened, and in which one place."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from openprogram.host._platform.language import Both
from openprogram.interfaces.server import owner_notices, web_push
from openprogram.interfaces.server.routes import desktop_notices
from tests.support.owner_client import owner_client


@pytest.fixture
def told(monkeypatch, tmp_path):
    """Where each notice went; the tests set what is on screen, what phones take and what the App answers."""
    world = SimpleNamespace(on_screen=set(), phones=False, accepted=1, went=[], desktop=owner_notices._Desktop())
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(owner_notices, "desktop", world.desktop)
    monkeypatch.setattr(owner_notices, "_told", owner_notices.OrderedDict())
    monkeypatch.setattr(owner_notices, "ANSWER_SECONDS", 2.0)
    monkeypatch.setattr(owner_notices, "_on_screen", lambda session_id: session_id in world.on_screen)
    monkeypatch.setattr(owner_notices, "_conversation_title", lambda session_id: "Fix tests")
    monkeypatch.setattr(owner_notices, "_covered", lambda text: text)
    monkeypatch.setattr(web_push, "takes", lambda kind: world.phones)
    monkeypatch.setattr(web_push, "send", lambda kind, **_: world.went.append(("phones", kind)) or world.accepted)
    monkeypatch.setattr(owner_notices, "_system_notify",
                        lambda title, body, session_id: world.went.append(("worker", title, body, session_id)))
    monkeypatch.setenv("OPENPROGRAM_LANG", "zh")
    return world


def settle() -> None:
    for thread in threading.enumerate():
        if thread.name == "owner-notice":
            thread.join(10)


@pytest.fixture
def app(told, monkeypatch):
    """The desktop App: asks the Worker again and again, answering each notice with ``app.does``."""
    server = FastAPI()
    desktop_notices.register(server)
    assert owner_client(server).post("/api/desktop/notices/next", json={}).status_code == 403, "not on this computer"
    monkeypatch.setattr("openprogram.interfaces.server.owner_auth.require_local_owner_request", lambda *_a, **_k: None)
    running, state = threading.Event(), SimpleNamespace(does=lambda notice: "shown", notifications=True, heard=[])
    running.set()

    def run() -> None:
        client, did = owner_client(server), {}
        while running.is_set():
            answer = client.post("/api/desktop/notices/next", json={**did, "notifications": state.notifications})
            assert answer.status_code == 200, answer.text
            did = {}
            if (notice := (answer.json() or {}).get("notice")) is not None:
                state.heard.append(notice)
                did = {"id": notice["id"], "result": state.does(notice)}

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    until = time.monotonic() + 10
    while not told.desktop._waiting and time.monotonic() < until:
        time.sleep(0.01)
    yield state
    running.clear()
    told.desktop.close()
    thread.join(10)


def finished(told, key="k1"):
    owner_notices.tell("replies", key, Both("Finished", "已完成"), session_id="s1")
    settle()
    return told.went


def test_a_conversation_on_screen_tells_nobody_but_a_reminder_still_shows(told, app):
    told.on_screen.add("s1")
    assert finished(told) == [] and app.heard == []
    owner_notices.tell("reminder", "r1", "Stand up", title="Reminder", session_id="s1", urgent=True)
    settle()
    assert [(notice["body"]["en"], notice["urgent"]) for notice in app.heard] == [("Stand up", True)]


def test_the_app_that_runs_is_the_only_place(told, app):
    told.phones = True
    assert finished(told) == [] and finished(told) == []
    [notice] = app.heard  # once for the same key
    assert notice["title"]["en"] == "Fix tests" and notice["body"] == {"en": "Finished", "zh": "已完成"}
    assert notice["session_id"] == "s1" and notice["phones"] is True


def test_a_phone_takes_it_while_nobody_is_at_the_computer(told, app):
    told.phones = True
    app.does = lambda notice: "away" if notice["phones"] else "shown"
    assert finished(told) == [("phones", "replies")] and len(app.heard) == 1
    told.accepted = 0  # The push service refuses: it waits on the computer.
    finished(told, "k2")
    assert [notice["phones"] for notice in app.heard] == [True, True, False]


def test_without_the_app_the_phone_or_else_the_worker_tells(told):
    assert finished(told) == [("worker", "Fix tests", "已完成", "s1")]
    told.phones = True
    assert finished(told, "k2")[1:] == [("phones", "replies")]


def test_a_pairing_request_from_a_chat_app_reaches_the_owner(told, app):
    from openprogram.interfaces.server.server_runtime import interface_link

    interface_link.tell_owner("pairing", "pairing:telegram:a1:999:1", Both("Eve asks", "Eve 请求"),
                              title=Both("Telegram pairing request", "Telegram 配对请求"), session_id="", urgent=True)
    settle()
    [notice] = app.heard
    assert notice["title"] == {"en": "Telegram pairing request", "zh": "Telegram 配对请求"}
    assert notice["urgent"] is True and told.went == []


def test_an_app_that_says_nothing_shows_the_notice_no_more(told, app, monkeypatch):
    monkeypatch.setattr(owner_notices, "ANSWER_SECONDS", 0.1)
    app.does = lambda notice: time.sleep(0.3) or "shown"
    assert finished(told) == [("worker", "Fix tests", "已完成", "s1")]
    assert not told.desktop._asked


def test_notifications_switched_off_in_the_app_stay_off_when_it_closes(told, app):
    app.notifications, app.does = False, lambda notice: "off"
    owner_notices.desktop_switch(False)
    assert finished(told) == []
    told.desktop._closed = True
    assert finished(told, "k2") == []


def test_what_happens_to_a_conversation_is_told(told, monkeypatch):
    monkeypatch.setattr(owner_notices, "_owner_waits_for", lambda execution_id, kind: execution_id != "print")
    seen = []
    monkeypatch.setattr(owner_notices, "_deliver", lambda kind, key, title, body, *rest: seen.append((kind, str(body))))

    def run(status, reason=None, parent=None, execution="e1"):
        owner_notices.on_event(SimpleNamespace(type="ws.frame", payload={"frame": {
            "type": "execution.updated", "execution": {
                "execution_id": execution, "session_id": "s1", "status": status, "reason_code": reason,
                "parent_execution_id": parent, "status_version": 3}}}))
        settle()
        return seen[-1:] and seen.pop()

    owner_notices.on_event(SimpleNamespace(type="question.asked", payload={
        "id": "q1", "session_id": "s1", "prompt": "Deploy now?", "prompt_zh": "现在部署？"}))
    settle()
    assert seen.pop() == ("attention", "Needs your input: Deploy now?")
    assert run("paused", "system_access_required", execution="e2") == ("attention", "Waiting for system access")
    assert run("completed", execution="e3") == ("replies", "Finished")
    assert run("failed", execution="e4") == ("failures", "Stopped with an error")
    for quiet in (run("completed", execution="e3"), run("running", execution="e5"), run("cancelled", execution="e6"),
                  run("paused", "wait_open", execution="e7"), run("completed", parent="e0", execution="e8"),
                  run("completed", execution="print")):
        assert not quiet


@pytest.mark.parametrize("request_fields, kind, waits", [
    ({"source": "web"}, "replies", True),
    ({"source": "wechat"}, "replies", False),
    ({"source": "cli", "interaction": "non-interactive"}, "failures", False),
    ({"source": "scheduler", "scheduled_task": {"id": "t"}}, "replies", False),
    ({"source": "check_in", "background": True}, "failures", False),
    ({"source": "web", "quiet_finish": True}, "replies", False),
    ({"source": "web", "quiet_finish": True}, "failures", True),
])
def test_whose_end_the_owner_waits_for(monkeypatch, request_fields, kind, waits):
    store = SimpleNamespace(get_agent_turn_input=lambda _id: {"kind": "chat", "request": request_fields})
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: store)
    assert owner_notices._owner_waits_for("e1", kind) is waits


def test_a_notice_names_nobody_while_personal_information_is_hidden(monkeypatch):
    from openprogram.interfaces.server.routes.settings import interface_view

    monkeypatch.setattr("openprogram.state.settings.setting_value", lambda key: True)
    monkeypatch.setattr(interface_view, "personal_names", lambda: ["ANNA-PC", "Will", "王安"])
    assert owner_notices._covered("Send /Users/anna/x to anna@example.com on ANNA-PC?") \
        == "Send /Users/•••/x to ••• on •••?"
    assert owner_notices._covered("Ask Will about the willow, 问王安吧") == "Ask ••• about the willow, 问•••吧"


def test_only_a_window_that_is_not_hidden_has_a_conversation_on_screen(monkeypatch):
    from openprogram.interfaces.server import server

    windows = [SimpleNamespace(_focused_session_id="hidden", _window_hidden=True, text_sessions={"hidden"}),
               SimpleNamespace(_focused_session_id="open", _window_hidden=False, text_sessions={"open", "beside"}),
               SimpleNamespace(_focused_session_id="phone")]
    monkeypatch.setattr(server, "_ws_connections", windows)
    assert [name for name in ("open", "beside", "phone", "hidden", "other", "") if owner_notices._on_screen(name)] \
        == ["open", "beside", "phone"]


def test_post_desktop_notice_requires_local_owner_and_delivers_bilingual_urgent_notice(told, app):
    server = FastAPI()
    desktop_notices.register(server)
    client = owner_client(server)

    # Empty body rejected with 400
    assert client.post("/api/desktop/notices", json={"title": "OpenProgram", "body": "   "}).status_code == 400

    # Delivered urgently to the connected desktop App without diverting to phones
    told.phones = True
    response = client.post("/api/desktop/notices", json={
        "title": "OpenProgram v1.18.1",
        "body": {
            "en": "v1.18.1 is live; installed Apps will prompt to update within an hour.",
            "zh": "v1.18.1 已发布，用户的 App 一小时内会提示更新",
        },
        "kind": "report",
        "key": "release:announce:v1.18.1:published",
    })
    assert response.status_code == 200, response.text
    assert response.json() == {
        "ok": True,
        "key": "release:announce:v1.18.1:published",
        "desktop_connected": True,
    }
    settle()

    # Duplicate key is deduplicated
    dup = client.post("/api/desktop/notices", json={
        "title": "OpenProgram v1.18.1",
        "body": "Duplicate",
        "key": "release:announce:v1.18.1:published",
    })
    assert dup.status_code == 200
    settle()

    assert len(app.heard) == 1
    [notice] = app.heard
    assert notice["title"] == {"en": "OpenProgram v1.18.1", "zh": "OpenProgram v1.18.1"}
    assert notice["body"] == {
        "en": "v1.18.1 is live; installed Apps will prompt to update within an hour.",
        "zh": "v1.18.1 已发布，用户的 App 一小时内会提示更新",
    }
    assert notice["session_id"] == ""
    assert notice["urgent"] is True
    assert notice["phones"] is False
    assert told.went == []

    # Plain string body with empty key generates a unique key each call
    first = client.post("/api/desktop/notices", json={"body": "Build done"})
    second = client.post("/api/desktop/notices", json={"body": "Build done"})
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["key"] != second.json()["key"]
    settle()
    assert len(app.heard) == 3


def test_post_desktop_notice_rejects_remote_caller_and_never_uses_osascript_when_app_is_closed(
    told, monkeypatch, _no_system_notifications,
):
    from openprogram.runtime.scheduler import reminders

    server = FastAPI()
    desktop_notices.register(server)
    assert owner_client(server).post("/api/desktop/notices", json={"body": "Hello"}).status_code == 403

    monkeypatch.setattr("openprogram.interfaces.server.owner_auth.require_local_owner_request", lambda *_a, **_k: None)
    system_calls = []
    monkeypatch.setattr(
        owner_notices,
        "_system_notify",
        lambda title, body, session_id, *, allow_script_fallback=True: system_calls.append(
            (title, body, session_id, allow_script_fallback)
        ),
    )

    response = owner_client(server).post("/api/desktop/notices", json={
        "title": "OpenProgram v1.18.1",
        "body": "v1.18.1 已发布",
        "key": "release:closed-app",
    })
    assert response.status_code == 200
    assert response.json()["desktop_connected"] is False
    settle()
    assert system_calls == [("OpenProgram v1.18.1", "v1.18.1 已发布", "", False)]

    # Verify reminders.system_notify(..., allow_script_fallback=False) never invokes osascript on macOS
    monkeypatch.setattr(reminders.sys, "platform", "darwin")
    spawned = []
    monkeypatch.setattr(reminders.subprocess, "run", lambda *a, **kw: spawned.append((a, kw)))
    monkeypatch.setattr(reminders, "_bundle_notify", lambda title, message: False)
    assert _no_system_notifications.system_notify(
        "OpenProgram v1.18.1", "v1.18.1 已发布", allow_script_fallback=False,
    ) is False
    assert spawned == []

    monkeypatch.setattr(reminders, "_bundle_notify", lambda title, message: True)
    assert _no_system_notifications.system_notify(
        "OpenProgram v1.18.1", "v1.18.1 已发布", allow_script_fallback=False,
    ) is True
    assert spawned == []
