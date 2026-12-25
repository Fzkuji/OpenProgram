"""What a provider's refusal means, one line per message: its reason, its cause,
whether the same request may be sent again, whether another model may answer,
and what it says about the credential that sent it. The stream retry, the agent
retry and exec say the same as the table."""
from __future__ import annotations

import errno

import pytest

from openprogram.models.providers.failures.errors import (
    CAUSE_INVALID_KEY as KEY, CAUSE_NOT_AVAILABLE as NOT_SERVED, CAUSE_QUOTA as QUOTA,
    CAUSE_UNREACHABLE as UNREACHABLE, LLMError, classify_error, failure_cause, taxonomy_fields,
)
from openprogram.models.providers.failures.failover import failover_category
from openprogram.models.providers.failures.overflow import is_context_overflow, is_overflow_error
from openprogram.models.providers.streaming.credential_failover import classify
from openprogram.models.providers.streams.stream_retry import (
    ProviderStreamError, is_network_unreachable, is_retryable_status,
)
from openprogram.models.providers.types import AssistantMessage
from openprogram.runtime.agent.loop.retry import is_retryable_error
from openprogram.runtime.agent.runtime import _is_permanent_error


def _failure(status, said) -> BaseException:
    if isinstance(said, BaseException):
        return said
    return RuntimeError(said) if status is None else ProviderStreamError(
        f"HTTP {status}: {said}", http_status=status, error_text=said)


GOOGLE_KEY = '{"error": {"status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}], "message": "API key not valid."}}'
GOOGLE_LEAKED = '{"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "Your API key was reported as leaked."}}'


@pytest.mark.parametrize("status, said, reason, cause, retryable, fallback, credential", [
    (400, "Your credit balance is too low to access the Anthropic API.", "authz", QUOTA, False, "none", "quota"),
    (401, "CreditsError: Insufficient balance.", "authz", QUOTA, False, "none", "quota"),
    (429, "insufficient_quota", "authz", QUOTA, False, "none", "quota"),
    (None, "You've hit your weekly limit. Try again in 3 days.", "authz", QUOTA, False, "none", "quota"),
    (401, "Unauthorized", "auth", KEY, False, "none", "auth"),
    (400, GOOGLE_KEY, "auth", KEY, False, "none", "auth"),
    (403, GOOGLE_LEAKED, "auth", KEY, False, "none", "auth"),
    (403, "Your account has been disabled", "auth", KEY, False, "none", "auth"),
    (403, "The token has expired", "auth", KEY, False, "none", "auth"),
    (403, "This organization has been deactivated", "auth", KEY, False, "none", "auth"),
    (None, "No API key", "auth", KEY, False, "none", "auth"),
    (None, "Login expired", "auth", None, False, "none", "auth"),
    (None, "GitHub Copilot token is missing; please sign in again.", "auth", None, False, "none", "auth"),
    (403, "Forbidden", "authz", NOT_SERVED, False, "none", "other"),
    (403, "unsupported_country_region_territory", "authz", NOT_SERVED, False, "none", "other"),
    (403, "Project does not have access to model gpt-x", "authz", NOT_SERVED, False, "none", "model"),
    (403, "PERMISSION_DENIED: no access to model gemini-x", "authz", NOT_SERVED, False, "none", "model"),
    (403, "permission_denied: not supported in your country", "authz", NOT_SERVED, False, "none", "other"),
    (404, "model not available on your plan", "authz", NOT_SERVED, False, "none", "model"),
    (404, "The model `x` does not exist or you do not have access to it.", "invalid", None, False, "none", "model"),
    (404, "model 'llama3' not found, try pulling it first", "invalid", None, False, "none", "other"),
    (403, "<html><body>Access denied</body></html>", "blocked", None, False, "none", "other"),
    (400, "prompt is too long: 250000 tokens > 200000 maximum", "context", None, False, "none", "other"),
    (400, "The input token count (1200000) exceeds the maximum number of tokens", "context", None, False, "none", "other"),
    (400, "too many tokens", "context", None, False, "none", "other"),
    (429, "too many tokens", "rate_limit", None, True, "rate_limit", "rate_limit"),
    (413, "Request too large", "context", None, False, "none", "other"),
    (400, "Refused by our content policy", "policy", None, False, "none", "other"),
    (400, "messages.0: bad", "invalid", None, False, "none", "other"),
    (400, "Parameter 'top_k' is not supported for this model", "invalid", None, False, "none", "other"),
    (429, "Too many requests", "rate_limit", None, True, "rate_limit", "rate_limit"),
    (None, "Your quota will reset after 45s.", "rate_limit", None, True, "rate_limit", "rate_limit"),
    (400, "Rate limit reached", "rate_limit", None, True, "rate_limit", "rate_limit"),
    (403, "rateLimitExceeded: Rate Limit Exceeded", "rate_limit", None, True, "rate_limit", "rate_limit"),
    (400, "Overloaded", "provider", None, True, "overloaded", "server"),
    (400, "The model is temporarily unavailable", "provider", None, True, "overloaded", "server"),
    (408, "Request Timeout", "transport", None, True, "network", "network"),
    (400, "60 images, which exceeds the limit of 50", "invalid", None, False, "none", "other"),
    (400, "prompt token count of 135218 exceeds the limit of 128000", "context", None, False, "none", "other"),
    (529, "Overloaded", "provider", None, True, "overloaded", "server"),
    (503, "The model is overloaded", "provider", None, True, "overloaded", "server"),
    (502, "Bad gateway", "provider", None, True, "server", "server"),
    (None, "API Error: 529 overloaded_error", "provider", None, True, "overloaded", "server"),
    (None, "ProviderStreamError: HTTP 429: Too many requests", "rate_limit", None, True, "rate_limit", "rate_limit"),
    (None, "502 Bad Gateway", "provider", None, True, "server", "server"),
    (None, "ECONNRESET by peer", "transport", None, True, "network", "network"),
    (None, "Internal error during token generation", "provider", None, True, "server", "server"),
    (None, ConnectionRefusedError("Connection refused"), "transport", UNREACHABLE, True, "network", "network"),
    (None, "ConnectError: getaddrinfo failed", "transport", UNREACHABLE, True, "network", "network"),
    (None, "RemoteProtocolError: peer closed", "transport", None, True, "network", "network"),
    (None, TimeoutError("timed out"), "transport", None, True, "network", "network"),
    (None, KeyError("timeout"), "unknown", None, False, "none", "other"),
    (None, FileNotFoundError(errno.ENOENT, "No such file", "timeout.json"), "unknown", None, False, "none", "other"),
    (None, "something else", "unknown", None, False, "none", "other"),
])
def test_a_message_has_one_meaning(status, said, reason, cause, retryable, fallback, credential):
    exc = _failure(status, said)
    assert classify(exc).kind == credential
    read, again = classify_error(exc)
    assert (read.value, (failure_cause(exc) or {}).get("cause"), again, failover_category(exc).value) == (
        reason, cause, retryable, fallback)
    assert is_overflow_error(exc) is (reason == "context")
    if status is not None:
        assert is_retryable_status(status, said) is retryable
    if isinstance(said, str):
        assert _is_permanent_error(RuntimeError(str(exc))) is (not retryable and reason != "unknown")
        assert is_retryable_error(AssistantMessage(
            content=[], api="a", provider="p", model="m", stop_reason="error", timestamp=1,
            error_message=str(exc))) is retryable


@pytest.mark.parametrize("behind, unreachable", [("ConnectError", True), ("RemoteProtocolError", False)])
def test_an_sdk_connection_error_waits_for_the_network_only_when_the_host_was_not_reached(behind, unreachable):
    failure = type("APIConnectionError", (Exception,), {})("Connection error.")
    failure.__cause__ = type(behind, (Exception,), {})("x")
    assert is_network_unreachable(failure) is unreachable
    assert classify_error(failure)[0].value == "transport"


def test_an_error_of_the_program_stays_unknown_through_exec():
    """The words of a KeyError name a key, however often they are put in another error."""
    from openprogram.runtime.agent.runtime import Runtime

    calls = []

    async def stream(*_args, **_kwargs):
        calls.append(True)
        raise KeyError("connection refused")
        yield  # Async generator without a provider event.

    from openprogram.models.providers.types import Model
    with Runtime(model="default", max_retries=1) as runtime:
        runtime.api_model = Model(id="m", name="M", provider="openai", api="openai-completions",
                                  base_url="https://example.invalid")
        runtime.model, runtime.provider_id, runtime._stream_fn = "openai:m", "openai", stream
        with pytest.raises(LLMError, match="connection refused") as caught:
            runtime.exec(content="test", tools=[], max_iterations=1)
    assert calls and taxonomy_fields(caught.value)[:2] == ("unknown", False)
    assert failure_cause(caught.value) is None


def test_a_failure_that_was_read_is_not_read_again_from_other_words():
    read = _failure(500, "permission_error in the upstream")
    assert classify_error(read)[0].value == "provider"
    try:
        raise RuntimeError("401 Unauthorized") from read
    except RuntimeError as exc:
        assert classify_error(exc)[0].value == "provider"
    reply = AssistantMessage(content=[], api="a", provider="p", model="m", stop_reason="error", timestamp=1,
                             error_message="permission_error in the upstream", error_reason="provider",
                             error_retryable=True)
    again = LLMError.of_reply(reply, reply.error_message)
    assert (again.reason.value, again.retryable, failure_cause(again)) == ("provider", True, None)


@pytest.mark.parametrize("reason, overflow", [("rate_limit", False), ("context", True), (None, True)])
def test_a_reply_is_an_overflow_by_its_reason_and_by_its_words_only_without_one(reason, overflow):
    reply = AssistantMessage(content=[], api="a", provider="p", model="m", stop_reason="error", timestamp=1,
                             error_message="too many tokens", error_reason=reason)
    assert is_context_overflow(reply) is overflow
