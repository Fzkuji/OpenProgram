from __future__ import annotations

from types import SimpleNamespace

from openprogram.interfaces.server.websocket_actions.chat import (
    _record_canonical_context_stats, _record_context_usage,
)


def test_canonical_ws_turn_publishes_measured_context_and_saves(monkeypatch):
    from openprogram.interfaces.server import server as srv

    sid = "canonical-context-test"
    conv = {"provider_name": "anthropic", "model_override": "example-model"}
    sent = []
    saved = []
    srv._sessions[sid] = conv
    monkeypatch.setattr(srv, "_broadcast_context_stats",
                        lambda _sid, _mid, chat_runtime=None:
                        sent.append((_sid, _mid, chat_runtime)))
    monkeypatch.setattr(srv, "_save_session", saved.append)
    try:
        _record_canonical_context_stats(sid, "user-id", conv, SimpleNamespace(
            usage={"input_tokens": 250, "cache_read_tokens": 750,
                   "output_tokens": 50, "context_tokens": 1000},
        ))
        assert sent[0][:2] == (sid, "user-id")
        assert sent[0][2].last_usage["context_tokens"] == 1000
        assert sent[0][2].running_turn is False
        assert saved == [sid]
    finally:
        srv._sessions.pop(sid, None)


def test_in_flight_usage_updates_badge_before_turn_finishes(monkeypatch):
    from openprogram.interfaces.server import server as srv

    sid = "live-context-test"
    conv = {"provider_name": "anthropic"}
    sent = []
    saved = []
    srv._sessions[sid] = conv
    monkeypatch.setattr(srv, "_broadcast_context_stats",
                        lambda _sid, _mid, chat_runtime=None:
                        sent.append(chat_runtime))
    monkeypatch.setattr(srv, "_save_session", saved.append)
    try:
        _record_context_usage(sid, "user-id", conv, {
            "input_tokens": 900, "cache_read_tokens": 100,
            "output_tokens": 20,
        })
        assert sent[0].last_usage["context_tokens"] == 1000
        assert sent[0].running_turn is True
        assert saved == [sid]
    finally:
        srv._sessions.pop(sid, None)
