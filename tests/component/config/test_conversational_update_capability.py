"""Chat source updates must not reserve a request without a controller backend."""
import asyncio

import pytest

from openprogram.operations.self_update.control import backend
from openprogram.programs.tools.system import self_update as update_tools


def test_a_packaged_app_outside_the_version_store_is_refused_before_any_request():
    with pytest.raises(backend.BackendUnavailable, match="No update request was created") as refusal:
        backend.require_host(backend.PACKAGED)
    assert "openprogram upgrade" in str(refusal.value) and "Check for updates" in str(refusal.value)
    backend.require_host(backend.CHECKOUT)


def test_a_retry_outside_the_version_store_explains_itself(monkeypatch):
    from openprogram.runtime.agent.turns.request import TurnRequest

    monkeypatch.setattr(backend, "select", lambda: backend.PACKAGED)
    monkeypatch.setattr(update_tools, "_turn_context", lambda: (TurnRequest(session_id="s", user_text="u", agent_id="main", source="web"), "a"))

    def unexpected_state(*args, **kwargs):
        pytest.fail("the refusal must not create a manager, store or request")

    monkeypatch.setattr(update_tools, "SelfUpdateStore", unexpected_state)
    monkeypatch.setattr(update_tools, "get_manager", unexpected_state)
    result = asyncio.run(update_tools.self_update.execute(
        "capability-preflight", {"action": "retry", "update_id": "su_example", "candidate_sha": "a" * 40}, None, None))
    assert result.is_error
    message = "\n".join(part.text for part in result.content)
    assert "No update request was created" in message and "Check for updates" in message


def test_a_retry_in_a_developer_checkout_activates_nothing(monkeypatch):
    from openprogram.runtime.agent.turns.request import TurnRequest

    monkeypatch.setattr(backend, "select", lambda: backend.CHECKOUT)
    monkeypatch.setattr(update_tools, "_turn_context", lambda: (TurnRequest(session_id="s", user_text="u", agent_id="main", source="web"), "a"))
    result = asyncio.run(update_tools.self_update.execute(
        "capability-preflight", {"action": "retry", "update_id": "su_example", "candidate_sha": "a" * 40}, None, None))
    assert not result.is_error
    assert "activates nothing" in "\n".join(part.text for part in result.content)
