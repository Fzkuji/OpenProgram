"""A sign-in whose token cannot be renewed for the network is not a rate limit."""
from __future__ import annotations

import asyncio
import dataclasses
import time

import httpx
import pytest

from openprogram.models.auth import credential_provider, selection
from openprogram.models.auth.credential_provider import (
    CredentialProvider, ProviderAuthConfig, register_provider_config, set_credential_provider_for_testing,
)
from openprogram.models.auth.store import AuthStore, set_store_for_testing
from openprogram.models.auth.types import AuthRefreshError, Credential, CredentialData
from openprogram.models.providers.catalog.register import _load_builtin_providers
from openprogram.models.providers.failures.errors import ErrorReason, taxonomy_fields
from openprogram.models.providers.streaming.stream import stream_simple
from openprogram.models.providers.streams import stream_retry
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage
from tests.component.providers import _sse_server as wire
from tests.component.providers._sse_server import sse_server  # noqa: F401 -- fixture

P = "refresh-test"
NO_NETWORK = httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known")
_OK = wire.responses_text("Answer.") + wire.responses_done("Answer.")


@pytest.fixture
def signed_in(tmp_path, monkeypatch):
    """A sign-in whose access token has expired, and the refreshes asked for it."""
    _load_builtin_providers()
    monkeypatch.setattr(stream_retry, "_BACKOFF_BASE_S", 0.01)
    store = AuthStore(root=tmp_path / "state")
    set_store_for_testing(store)
    set_credential_provider_for_testing(CredentialProvider(store=store))
    selection.forget_bindings()
    store.add_credential(Credential(
        provider_id=P, kind="oauth", label="sign-in",
        payload=CredentialData(kind="oauth", auth_value="old-token",
                               data={"refresh_token": "r", "expires_at_ms": int(time.time() * 1000) - 1000})))

    def refresh_with(*failures, always: bool = False):
        calls: list[str] = []

        def refresh(cred):
            calls.append(cred.id)
            if len(calls) <= len(failures) or always:
                raise failures[min(len(calls), len(failures)) - 1]
            return dataclasses.replace(cred, payload=CredentialData(
                kind="oauth", auth_value="new-token",
                data={"refresh_token": "r2", "expires_at_ms": int(time.time() * 1000) + 3600_000}))

        register_provider_config(ProviderAuthConfig(provider_id=P, refresh=refresh))
        return calls

    yield store, refresh_with
    credential_provider._provider_configs.pop(P, None)
    set_store_for_testing(None)
    set_credential_provider_for_testing(None)


def _send(server):
    model = Model(id="test-model", name="x", api="openai-responses", provider=P, base_url=server.url + "/v1",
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


@pytest.mark.parametrize("failure", [NO_NETWORK, RuntimeError("OAuth refresh failed 503")], ids=["network", "503"])
def test_the_request_is_sent_once_the_refresh_gets_through(signed_in, sse_server, failure):  # noqa: F811
    store, refresh_with = signed_in
    calls = refresh_with(failure, failure)
    server = sse_server(_OK)
    events, error = _send(server)
    assert error is None and len(calls) == 3 and server.requests == 1
    assert [event.reason for event in events if event.type == "retry"] == ["transport"] * 2
    assert store.get(P).credentials[0].status == "ready"


def test_an_unreachable_network_is_named_as_the_cause(signed_in, sse_server):  # noqa: F811
    store, refresh_with = signed_in
    calls = refresh_with(NO_NETWORK, always=True)
    server = sse_server(_OK)
    _events, error = _send(server)
    assert taxonomy_fields(error)[0] == ErrorReason.TRANSPORT.value and "nodename nor servname" in str(error)
    assert len(calls) == stream_retry.PROVIDER_STREAM_MAX_ATTEMPTS and server.requests == 0
    assert store.get(P).credentials[0].status == "ready"


def test_the_named_cause_holds_no_token(signed_in, sse_server):  # noqa: F811
    store, refresh_with = signed_in
    row = store.get(P).credentials[0]
    store.update(P, row.id, lambda r: r.payload.data.update(refresh_token="opaque-refresh-0001"))
    refresh_with(RuntimeError("OAuth refresh failed 503: opaque-refresh-0001 api_key=sk-abcdefghijklmnopqrstuvwx"),
                 always=True)
    events, error = _send(sse_server(_OK))
    said = [str(error), *(event.error for event in events if event.type == "retry")]
    assert len(said) == stream_retry.PROVIDER_STREAM_MAX_ATTEMPTS and all("failed 503" in text for text in said)
    assert not any("opaque-refresh" in text or "abcdefghijkl" in text for text in said)


def test_a_refused_refresh_asks_for_a_sign_in_after_one_call(signed_in, sse_server):  # noqa: F811
    store, refresh_with = signed_in
    calls = refresh_with(RuntimeError("OAuth refresh failed 400: invalid_grant"), always=True)
    _events, error = _send(sse_server(_OK))
    assert len(calls) == 1 and taxonomy_fields(error)[:2] == (ErrorReason.AUTHENTICATION.value, False)
    assert store.get(P).credentials[0].status == "needs_login"


def test_an_answer_without_a_token_is_neither_a_limit_nor_the_network(signed_in, sse_server):  # noqa: F811
    _store, refresh_with = signed_in
    calls = refresh_with(AuthRefreshError("OAuth refresh response missing 'access_token'"), always=True)
    _events, error = _send(sse_server(_OK))
    assert len(calls) == 1 and taxonomy_fields(error)[:2] == (ErrorReason.AUTHENTICATION.value, False)


def test_another_key_is_used_while_the_refresh_cannot_be_reached(signed_in, sse_server):  # noqa: F811
    store, refresh_with = signed_in
    calls = refresh_with(NO_NETWORK, always=True)
    store.add_credential(Credential(provider_id=P, kind="api_key", label="key",
                                    payload=CredentialData(kind="api_key", auth_value="sk-key-0000000000")))
    events, error = _send(sse_server(_OK))
    assert error is None and len(calls) == 1 and events[-1].message.credential_id == store.get(P).credentials[1].id


def test_a_refresh_lock_held_elsewhere_is_waited_for_once(signed_in, sse_server, monkeypatch):  # noqa: F811
    store, refresh_with = signed_in
    refresh_with()
    waits: list[int] = []

    def locked(self, cred):
        waits.append(1)
        raise TimeoutError("another process is refreshing credentials.json")

    monkeypatch.setattr(CredentialProvider, "prepare", locked)
    _events, error = _send(sse_server(_OK))
    assert len(waits) == 1 and taxonomy_fields(error)[0] == ErrorReason.TRANSPORT.value
    assert store.get(P).credentials[0].status == "ready"


def test_a_refused_token_that_cannot_be_renewed_now_keeps_its_sign_in(signed_in, sse_server):  # noqa: F811
    store, refresh_with = signed_in
    row = store.get(P).credentials[0]
    store.update(P, row.id, lambda r: r.payload.data.update(expires_at_ms=int(time.time() * 1000) + 3600_000))
    calls = refresh_with(NO_NETWORK)
    refused = (401, {"error": {"message": "token expired"}})
    server = sse_server(refused, refused, _OK)
    _events, error = _send(server)
    assert error is None and len(calls) == 2 and server.requests == 3
    assert store.get(P).credentials[0].status == "ready"
