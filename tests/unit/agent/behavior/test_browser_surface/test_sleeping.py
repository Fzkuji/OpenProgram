"""Unit tests for listing and waking sleeping built-in browser tabs (Work Order B6)."""
from __future__ import annotations

import asyncio
import queue

import pytest

from ._support import _WS


def test_capture_pages_all_sleeping_returns_sleeping_pages_without_error_or_bindings(monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions import webtab
    from openprogram.runtime.conversation import surface_context

    owner = _WS()
    monkeypatch.setattr(server, "_ws_connections", [owner])
    asyncio.run(webtab.handle_webtab_register(owner, {
        "action": "webtab_register", "window_id": "window-1",
    }))
    monkeypatch.setattr(webtab, "request_on_ws", lambda ws, command, timeout=5.0: {
        "ok": True,
        "window_id": "window-1",
        "pages": [
            {
                "tab_id": "tab-sleep-1",
                "target_id": None,
                "url": "https://a.example/page?token=secret",
                "title": "Sleep A",
                "asleep": True,
                "visible": False,
                "focused": False,
                "region": "background",
            },
            {
                "tab_id": "tab-sleep-2",
                "target_id": "",
                "url": "https://b.example/doc",
                "title": "Sleep B",
                "opener_tab_id": "tab-sleep-1",
                "visible": False,
                "focused": False,
                "region": "background",
            },
        ],
    })
    registered_bindings = []
    monkeypatch.setattr(
        webtab,
        "register_binding",
        lambda *args, **kwargs: registered_bindings.append((args, kwargs)) or "b-unexpected",
    )
    try:
        captured = surface_context.capture_pages()
        assert captured["surfaces"] == []
        assert registered_bindings == []
        assert captured["sleeping_pages"] == [
            {
                "window_id": "window-1",
                "tab_id": "tab-sleep-1",
                "title": "Sleep A",
                "origin": "https://a.example",
                "opener_tab_id": "",
            },
            {
                "window_id": "window-1",
                "tab_id": "tab-sleep-2",
                "title": "Sleep B",
                "origin": "https://b.example",
                "opener_tab_id": "tab-sleep-1",
            },
        ]
        assert captured["window_id"] == "window-1"
    finally:
        webtab.release_connection(owner)


def test_capture_pages_mixed_live_and_sleeping_returns_both(monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions import webtab
    from openprogram.runtime.conversation import surface_context

    owner = _WS()
    monkeypatch.setattr(server, "_ws_connections", [owner])
    asyncio.run(webtab.handle_webtab_register(owner, {
        "action": "webtab_register", "window_id": "window-1",
    }))
    monkeypatch.setattr(webtab, "request_on_ws", lambda ws, command, timeout=5.0: {
        "ok": True,
        "window_id": "window-1",
        "pages": [
            {
                "tab_id": "tab-live",
                "target_id": "target-live",
                "url": "https://live.example/app",
                "title": "Live",
                "visible": True,
                "focused": True,
                "region": "center",
            },
            {
                "tab_id": "tab-asleep",
                "target_id": None,
                "url": "https://sleep.example/page",
                "title": "Asleep",
                "asleep": True,
                "visible": False,
                "focused": False,
                "region": "background",
            },
        ],
    })
    try:
        captured = surface_context.capture_pages()
        assert [item["tab_id"] for item in captured["surfaces"]] == ["tab-live"]
        assert [item["tab_id"] for item in captured["sleeping_pages"]] == ["tab-asleep"]
        assert captured["sleeping_pages"][0]["origin"] == "https://sleep.example"
        assert "binding_id" not in captured["sleeping_pages"][0]
        surface_context.release_bindings(captured)
    finally:
        webtab.release_connection(owner)


def test_capture_pages_skips_abnormal_window_and_returns_healthy_window(monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions import webtab
    from openprogram.runtime.conversation import surface_context

    bad_ws = _WS()
    good_ws = _WS()
    monkeypatch.setattr(server, "_ws_connections", [bad_ws, good_ws])
    asyncio.run(webtab.handle_webtab_register(bad_ws, {
        "action": "webtab_register", "window_id": "window-bad",
    }))
    asyncio.run(webtab.handle_webtab_register(good_ws, {
        "action": "webtab_register", "window_id": "window-good",
    }))

    def fake_request(ws, command, timeout=5.0):
        if ws is bad_ws:
            return {
                "ok": True,
                "window_id": "window-bad",
                "pages": [{"tab_id": "", "target_id": None}],
            }
        return {
            "ok": True,
            "window_id": "window-good",
            "pages": [{
                "tab_id": "tab-ok",
                "target_id": "target-ok",
                "url": "https://ok.example/",
                "title": "OK",
                "visible": True,
                "focused": True,
                "region": "center",
            }],
        }

    monkeypatch.setattr(webtab, "request_on_ws", fake_request)
    try:
        captured = surface_context.capture_pages()
        assert [w["window_id"] for w in captured["windows"]] == ["window-good"]
        assert [s["tab_id"] for s in captured["surfaces"]] == ["tab-ok"]
        surface_context.release_bindings(captured)
    finally:
        webtab.release_connection(bad_ws)
        webtab.release_connection(good_ws)


def test_capture_pages_all_windows_abnormal_still_raises(monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions import webtab
    from openprogram.runtime.conversation import surface_context

    bad_ws = _WS()
    monkeypatch.setattr(server, "_ws_connections", [bad_ws])
    asyncio.run(webtab.handle_webtab_register(bad_ws, {
        "action": "webtab_register", "window_id": "window-bad",
    }))
    monkeypatch.setattr(webtab, "request_on_ws", lambda ws, command, timeout=5.0: {
        "ok": True,
        "window_id": "window-bad",
        "pages": [{"tab_id": "", "target_id": ""}],
    })
    try:
        with pytest.raises(RuntimeError, match="has no valid Page"):
            surface_context.capture_pages()
    finally:
        webtab.release_connection(bad_ws)


def test_capture_pages_wake_tab_id_resolves_only_that_tab_then_lists(monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions import webtab
    from openprogram.runtime.conversation import surface_context

    owner = _WS()
    monkeypatch.setattr(server, "_ws_connections", [owner])
    asyncio.run(webtab.handle_webtab_register(owner, {
        "action": "webtab_register", "window_id": "window-1",
    }))
    commands = []
    awake = {"tab-sleep-1": False, "tab-sleep-2": False}

    def fake_request(ws, command, timeout=5.0):
        commands.append(command)
        if command["op"] == "resolve":
            tab_id = command["tab_id"]
            awake[tab_id] = True
            return {
                "ok": True,
                "window_id": "window-1",
                "tab_id": tab_id,
                "target_id": f"target-{tab_id}",
                "url": f"https://{tab_id}.example/",
            }
        return {
            "ok": True,
            "window_id": "window-1",
            "pages": [
                {
                    "tab_id": tid,
                    "target_id": f"target-{tid}" if is_awake else None,
                    "url": f"https://{tid}.example/",
                    "title": tid,
                    "asleep": not is_awake,
                    "visible": False,
                    "focused": False,
                    "region": "background",
                }
                for tid, is_awake in awake.items()
            ],
        }

    monkeypatch.setattr(webtab, "request_on_ws", fake_request)
    try:
        captured = surface_context.capture_pages(
            surface_context.window_context("window-1"),
            wake_tab_id="tab-sleep-1",
        )
        assert commands == [
            {"op": "resolve", "window_id": "window-1", "tab_id": "tab-sleep-1"},
            {"op": "list", "window_id": "window-1"},
        ]
        assert [s["tab_id"] for s in captured["surfaces"]] == ["tab-sleep-1"]
        assert [s["tab_id"] for s in captured["sleeping_pages"]] == ["tab-sleep-2"]
        surface_context.release_bindings(captured)
    finally:
        webtab.release_connection(owner)


def test_subprocess_capture_pages_forwards_wake_tab_id_and_parent_confines_to_window(monkeypatch):
    from openprogram.interfaces.server.websocket_actions import webtab
    from openprogram.runtime.conversation import process_webtab_bridge, surface_context

    # Child side sends wake_tab_id in capture_pages command.
    sent = []
    monkeypatch.setenv("OPENPROGRAM_IN_AGENTIC_SUBPROCESS", "1")
    monkeypatch.setattr(
        webtab,
        "_request",
        lambda command, timeout: sent.append((command, timeout)) or {
            "ok": True,
            "context": {
                "window_id": "window-1",
                "surfaces": [],
                "sleeping_pages": [],
            },
        },
    )
    surface_context.capture_pages(
        surface_context.window_context("window-1"),
        wake_tab_id="tab-sleep-1",
    )
    assert sent == [({
        "op": "capture_pages",
        "window_id": "window-1",
        "wake_tab_id": "tab-sleep-1",
    }, 5.0)]

    # Parent side forwards wake_tab_id only for allowed_window_id and rejects other windows.
    monkeypatch.delenv("OPENPROGRAM_IN_AGENTIC_SUBPROCESS", raising=False)
    parent_calls = []

    def fake_capture(source, *, wake_tab_id=""):
        parent_calls.append((source, wake_tab_id))
        return {
            "window_id": "window-1",
            "windows": [{"window_id": "window-1"}],
            "surfaces": [],
            "sleeping_pages": [{
                "window_id": "window-1",
                "tab_id": "tab-sleep-2",
                "title": "Sleep 2",
                "origin": "https://sleep2.example",
                "opener_tab_id": "",
            }],
        }

    monkeypatch.setattr(surface_context, "capture_pages", fake_capture)
    answers: queue.Queue = queue.Queue()
    tracked: dict[str, dict] = {}
    allowed_bindings: set[str] = set()
    res = process_webtab_bridge._bridge_webtab_to_parent(
        {
            "req_id": "req-wake",
            "command": {
                "op": "capture_pages",
                "window_id": "window-1",
                "wake_tab_id": "tab-sleep-1",
            },
        },
        answers,
        tracked,
        allowed_window_id="window-1",
        allowed_bindings=allowed_bindings,
        session_id="sess-1",
    )
    assert res["ok"] is True
    assert len(parent_calls) == 1
    assert parent_calls[0][0]["origin_window_id"] == "window-1"
    assert parent_calls[0][1] == "tab-sleep-1"

    # Cross-window wake request must be rejected.
    rejected = process_webtab_bridge._bridge_webtab_to_parent(
        {
            "req_id": "req-cross",
            "command": {
                "op": "capture_pages",
                "window_id": "window-other",
                "wake_tab_id": "tab-sleep-1",
            },
        },
        answers,
        tracked,
        allowed_window_id="window-1",
        allowed_bindings=allowed_bindings,
        session_id="sess-1",
    )
    assert rejected["ok"] is False
    assert rejected["reason_code"] == "page_context_stale"
