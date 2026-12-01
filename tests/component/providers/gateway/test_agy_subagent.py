"""agy's subagents and swarm workers, which name only agy's own Gemini models, on the
model picked for them in agy's row (after magpie ``agy_subagent_test.go``)."""
from __future__ import annotations

import pytest

from openprogram.models.gateway import agy_subagent

from .test_gateway_protocols import REF, client, provider  # noqa: F401 - fixtures


@pytest.fixture
def picked(monkeypatch):
    from openprogram.models.gateway import conversion, stash
    values: dict[str, str] = {"model": REF}
    monkeypatch.setattr(stash, "entry", lambda agent: {"values": values} if agent == "agy" else None)
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [{"id": REF}])
    return values


def test_only_agys_own_gemini_names_move(picked) -> None:
    picked["subagent"] = REF
    assert agy_subagent.move("gemini-4-hydrogen") == REF
    assert agy_subagent.move("models/gemini-3.8-flash") == REF
    assert agy_subagent.move("deepseek/deepseek-v4-flash") == "deepseek/deepseek-v4-flash"
    assert agy_subagent.move("claude-x") == "claude-x"


def test_nothing_moves_unless_a_served_model_is_picked_while_on_the_gateway(picked) -> None:
    assert agy_subagent.move("gemini-4-argon") == "gemini-4-argon"
    picked["subagent"] = "gone/model"
    assert agy_subagent.move("gemini-4-argon") == "gemini-4-argon"
    picked["subagent"] = REF
    del picked["model"]
    assert agy_subagent.move("gemini-4-argon") == "gemini-4-argon"


def test_a_swarm_worker_goes_on_the_picked_model_at_its_own_level(client, provider, picked, monkeypatch) -> None:  # noqa: F811
    from openprogram.interfaces.server.routes import gateway
    monkeypatch.setattr(gateway, "_agent", lambda request, protocol: "agy")
    body = {"contents": [{"role": "user", "parts": [{"text": "go"}]}],
            "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}}
    missing = client.post("/gateway/gemini/v1beta/models/gemini-4-hydrogen:generateContent", json=body)
    assert missing.status_code == 404
    picked["subagent"] = REF
    provider.replies.append([("text", "ok")])
    reply = client.post("/gateway/gemini/v1beta/models/gemini-4-hydrogen:generateContent", json=body)
    assert reply.status_code == 200
    _, options = provider.calls[-1]
    assert options.reasoning == "high"


def test_agys_row_has_a_subagents_line() -> None:
    from openprogram.models.gateway.agents.agy import agent
    field = agent().field("subagent")
    assert field is not None and field.quiet and field.options is None and not field.kept
