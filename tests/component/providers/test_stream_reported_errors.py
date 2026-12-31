"""A failure a provider reports inside an open stream is handled as its status says.

The response is a 200 whose stream carries an ``error`` event (Anthropic) or
``response.failed`` (Responses). An overload or a server error is sent again
within the shared bounds, before content by the credential layer and after
content by the stream's re-send, which voids what was shown. A refused
request is sent once, and a rate limit cools the key it was sent with.
"""
from __future__ import annotations

import asyncio

import pytest

from openprogram.models.auth import selection
from openprogram.models.auth.credential_provider import CredentialProvider, set_credential_provider_for_testing
from openprogram.models.auth.store import AuthStore, set_store_for_testing
from openprogram.models.auth.types import Credential, CredentialData
from openprogram.models.providers.catalog.register import _load_builtin_providers
from openprogram.models.providers.failures.errors import ErrorReason, taxonomy_fields
from openprogram.models.providers.streaming import credential_failover
from openprogram.models.providers.streaming.credential_failover import SERVER_RETRIES, classify
from openprogram.models.providers.streaming.stream import stream_simple
from openprogram.models.providers.streams import stream_retry
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage
from tests.component.providers import _sse_server as wire
from tests.component.providers._sse_server import sse_server  # noqa: F401 -- fixture

ANSWER = "The whole answer."
_CLAUDE_OK = wire.anthropic_start() + wire.anthropic_text(ANSWER) + wire.anthropic_stop()
_GPT_OK = wire.responses_text(ANSWER) + wire.responses_done(ANSWER)
_CREATED = wire.data({"type": "response.created", "response": {"id": "r", "status": "in_progress"}})


def _claude(kind: str, message: str, text: str = "") -> bytes:
    shown = wire.anthropic_text(text, stop=False) if text else b""
    return wire.anthropic_start() + shown + wire.anthropic_error(kind, message)


def _failed(code: str, message: str, text: str = "") -> bytes:
    return (wire.responses_text(text) if text else _CREATED) + wire.data({
        "type": "response.failed",
        "response": {"id": "r", "status": "failed", "error": {"code": code, "message": message}}})


def _error_event(code: str, message: str) -> bytes:
    """The nested form, which the OpenAI SDK raises itself."""
    return _CREATED + wire.data({"type": "error", "error": {"type": "server_error", "code": code,
                                                            "message": message}})


@pytest.fixture
def store(tmp_path, monkeypatch):
    _load_builtin_providers()
    monkeypatch.setattr(stream_retry, "_BACKOFF_BASE_S", 0.01)
    monkeypatch.setenv("OPENPROGRAM_PARTIAL_RECOVERY", "1")
    value = AuthStore(root=tmp_path / "state")
    set_store_for_testing(value)
    set_credential_provider_for_testing(CredentialProvider(store=value))
    selection.forget_bindings()
    for provider in ("anthropic", "openai", "openai-codex"):
        value.add_credential(Credential(
            provider_id=provider, kind="api_key",
            payload=CredentialData(kind="api_key", auth_value=f"sk-{provider}-0000000000")))
    yield value
    set_store_for_testing(None)
    set_credential_provider_for_testing(None)


WIRES = {
    "anthropic": ("anthropic-messages", "claude-sonnet-4-5", "", _CLAUDE_OK),
    "openai": ("openai-responses", "gpt-5", "/v1", _GPT_OK),
    "openai-codex": ("openai-codex", "gpt-5", "", _GPT_OK),
}


def _send(provider: str, server) -> tuple[list, Exception | None]:
    api, model_id, path, _ok = WIRES[provider]
    model = Model(id=model_id, name=model_id, api=api, provider=provider, base_url=server.url + path,
                  input=["text"], max_tokens=1000, context_window=200000)
    events: list = []

    async def go():
        async for event in stream_simple(model, Context(messages=[UserMessage(content="hi", timestamp=0)]),
                                         SimpleStreamOptions()):
            events.append(event)

    try:
        asyncio.run(go())
    except Exception as exc:
        return events, exc
    return events, None


def _text(events) -> list[str]:
    assert events[-1].type == "done"
    return [block.text for block in events[-1].message.content if block.type == "text"]


@pytest.mark.parametrize("provider, failure", [
    ("anthropic", _claude("overloaded_error", "Overloaded")),
    ("anthropic", _claude("api_error", "Internal server error")),
    ("openai", _failed("server_error", "An error occurred while processing your request.")),
    ("openai", _failed("slow_down", "Please slow down")),
    ("openai", _error_event("server_error", "An error occurred while processing your request.")),
    ("openai-codex", _failed("server_error", "An error occurred while processing your request.")),
    ("openai-codex", _error_event("server_error", "An error occurred while processing your request.")),
], ids=["claude-overloaded", "claude-api-error", "gpt-server-error", "gpt-slow-down", "gpt-error-event",
        "codex-server-error", "codex-error-event"])
def test_a_server_fault_before_content_is_sent_again(provider, failure, store, sse_server):  # noqa: F811
    server = sse_server(failure, WIRES[provider][3])
    events, error = _send(provider, server)
    assert error is None and server.requests == 2
    assert _text(events) == [ANSWER]
    assert store.get(provider).credentials[0].status == "ready"


@pytest.mark.parametrize("provider, failure", [
    ("anthropic", _claude("overloaded_error", "Overloaded", "The first ha")),
    ("openai", _failed("server_error", "An error occurred.", "The first ha")),
], ids=["claude", "gpt"])
def test_a_server_fault_after_content_is_sent_again_and_voids_it(provider, failure, store, sse_server):  # noqa: F811
    server = sse_server(failure, WIRES[provider][3])
    events, error = _send(provider, server)
    assert error is None and server.requests == 2
    assert [event.restart for event in events if event.type == "retry"] == [True]
    assert _text(events) == [ANSWER]


@pytest.mark.parametrize("provider, failure, requests", [
    ("anthropic", _claude("overloaded_error", "Overloaded"), 1 + SERVER_RETRIES),
    ("anthropic", _claude("overloaded_error", "Overloaded", "The first ha"), 1 + SERVER_RETRIES),
    ("openai-codex", _failed("server_error", "An error occurred."), stream_retry.PROVIDER_STREAM_MAX_ATTEMPTS),
], ids=["before-content", "after-content", "codex"])
def test_an_outage_is_not_retried_by_each_layer_in_turn(provider, failure, requests, store, sse_server):  # noqa: F811
    server = sse_server(failure)
    _events, error = _send(provider, server)
    assert server.requests == requests
    assert taxonomy_fields(error)[0] == ErrorReason.PROVIDER_INTERNAL.value


def test_codex_still_keeps_the_part_it_received(store, sse_server):  # noqa: F811
    server = sse_server(_failed("server_error", "An error occurred.", "The first ha"), _GPT_OK)
    events, error = _send("openai-codex", server)
    assert error is None and server.requests == 1
    assert _text(events) == ["The first ha"] and events[-1].message.stop_reason == "length"


@pytest.mark.parametrize("provider, failure, reason", [
    ("anthropic", _claude("invalid_request_error", "messages.0: bad"), ErrorReason.INVALID_REQUEST),
    ("anthropic", _claude("invalid_request_error", "prompt exceeds the context window"), ErrorReason.CONTEXT_LENGTH),
    ("openai", _failed("context_length_exceeded", "Your input exceeds the context window"), ErrorReason.CONTEXT_LENGTH),
], ids=["claude-invalid", "claude-context", "gpt-context"])
def test_a_refused_request_is_sent_once(provider, failure, reason, store, sse_server):  # noqa: F811
    server = sse_server(failure, WIRES[provider][3])
    _events, error = _send(provider, server)
    assert server.requests == 1
    assert taxonomy_fields(error)[0] == reason.value


@pytest.mark.parametrize("failure, status", [
    (_failed("rate_limit_exceeded", "Rate limit reached for your organization"), "cooling"),
    (_failed("insufficient_quota", "You exceeded your current quota"), "quota"),
], ids=["rate-limit", "spent"])
@pytest.mark.parametrize("provider", ["openai", "openai-codex"])
def test_a_limit_reported_in_the_stream_holds_the_key(
        provider, failure, status, store, sse_server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(credential_failover, "WAIT_FOR_RECOVERY_MS", 0)
    server = sse_server(failure, WIRES[provider][3])
    _events, error = _send(provider, server)
    assert error is not None and server.requests == 1
    assert store.get(provider).credentials[0].status == status


def test_a_successful_status_says_nothing_about_a_failure():
    class Reported(Exception):
        status_code = 200

    assert classify(Reported("{'type': 'error', 'error': {'message': 'Internal server error'}}")).kind == "server"


@pytest.mark.parametrize("frame, status", [
    ({"type": "error", "status": 400, "error": {"code": "previous_response_not_found", "message": "gone"}}, 400),
    ({"type": "error", "error": {"type": "server_error", "message": "An error occurred"}}, 500),
    ({"type": "error", "error": {"code": "unheard_of", "message": "?"}}, None),
], ids=["own-status", "known-code", "unknown"])
def test_a_websocket_error_frame_keeps_its_status(frame, status):
    from openprogram.models.providers.shared.responses_ws import _ResponsesWSTurnError, _turn_error

    for failure in (_turn_error(frame), _ResponsesWSTurnError(frame)):
        assert isinstance(failure, RuntimeError) and frame["error"]["message"] in str(failure)
        assert getattr(failure, "http_status", None) == status
