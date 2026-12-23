"""A spent subscription quota must fail immediately, not ride the retry ladder.

Both a per-minute throttle and an exhausted plan arrive as HTTP 429, but they
want opposite handling: the throttle clears in seconds, while a spent quota
resets hours or days out (codex reports ``resets_in_seconds`` in the hundreds
of thousands). Retrying the latter can only fail — it turns an instant error
into a 40-second one and reports "rate limit" when the real answer is "your
plan is out".

Guards both halves so they can't drift apart: ``is_retryable_status`` decides
whether the stream layer retries, ``classify_error`` decides what the user is
told.
"""
from __future__ import annotations

import json

import pytest

from openprogram.models.providers.failures.errors import ErrorReason, classify_error
from openprogram.models.providers.streams.stream_retry import ProviderStreamError, is_retryable_status


# Verbatim from a real codex 429 (the body that prompted this).
CODEX_QUOTA = (
    '{"error":{"type":"usage_limit_reached","message":"The usage limit has '
    'been reached","plan_type":"pro","resets_at":1786159984,'
    '"eligible_promo":null,"resets_in_seconds":241439}}'
)

QUOTA_BODIES = [
    CODEX_QUOTA,
    '{"error":{"code":"insufficient_quota","message":"You exceeded your '
    'current quota, please check your plan and billing details."}}',
    '{"type":"error","error":{"type":"invalid_request_error","message":'
    '"Your credit balance is too low to access the Anthropic API."}}',
    '{"error":{"message":"Quota exceeded for this project."}}',
    '{"error":{"code":"billing_hard_limit_reached"}}',
]

# Ordinary throttling — must stay retryable, or a transient blip becomes a
# hard failure.
THROTTLE_BODIES = [
    '{"error":{"message":"Rate limit reached for requests","type":'
    '"rate_limit_error"}}',
    '{"error":{"message":"Too many requests, please slow down."}}',
    "",
]


@pytest.mark.parametrize("body", QUOTA_BODIES)
def test_quota_is_not_retryable(body):
    assert is_retryable_status(429, body) is False


@pytest.mark.parametrize("body", QUOTA_BODIES)
def test_quota_classified_as_plan_problem(body):
    reason, retryable = classify_error(
        Exception(body), http_status=429, error_text=body,
    )
    # AUTHORIZATION is "scope / plan error" — the caller surfaces a plan
    # message rather than scheduling another attempt.
    assert reason is ErrorReason.AUTHORIZATION
    assert retryable is False


@pytest.mark.parametrize("body", THROTTLE_BODIES)
def test_plain_throttling_still_retries(body):
    assert is_retryable_status(429, body) is True
    reason, retryable = classify_error(
        Exception(body), http_status=429, error_text=body,
    )
    assert reason is ErrorReason.RATE_LIMIT
    assert retryable is True


def _google_429(quota_id: str | None, delay: str | None, *, as_repr: bool = False) -> str:
    """Google's body: the same sentence for every limit, the difference in ``details``."""
    details: list[dict] = []
    if quota_id:
        details.append({"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
            {"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
             "quotaId": quota_id, "quotaValue": "10"}]})
    if delay:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay})
    body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": details, "message": (
        "You exceeded your current quota, please check your plan and billing details. "
        "* Quota exceeded for metric: generate_content_free_tier_requests, limit: 10")}}
    return str(body) if as_repr else json.dumps(body)


_PER_MINUTE = "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"
_PER_DAY = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"


@pytest.mark.parametrize("body, kind, wait_s", [
    (_google_429(_PER_MINUTE, "12s"), "rate_limit", 12.0),
    (_google_429(_PER_MINUTE, "12s", as_repr=True), "rate_limit", 12.0),
    (_google_429(_PER_MINUTE, None), "rate_limit", None),
    (_google_429(None, "12s"), "rate_limit", 12.0),
    (_google_429(_PER_DAY, "12s"), "quota", None),
    (_google_429(_PER_DAY, "12s", as_repr=True), "quota", None),
    (_google_429(None, "34074s"), "quota", None),
    (QUOTA_BODIES[1], "quota", None),
    ("Rate limit reached for gpt-5 on tokens per min (TPM). Please try again in 6m0s.", "rate_limit", 360.0),
    ("Rate limit reached for gpt-5. Please try again in 850ms.", "rate_limit", 0.85),
    ("insufficient_quota. Please try again in 20s.", "quota", None),
], ids=["google-minute", "google-minute-repr", "google-minute-no-delay", "google-delay-only", "google-day",
        "google-day-repr", "google-long-delay", "openai-spent", "openai-minutes", "openai-ms", "openai-spent-delay"])
def test_a_limit_that_clears_in_seconds_is_told_from_a_spent_plan(body, kind, wait_s):
    from openprogram.models.providers.streaming.credential_failover import classify

    failure = ProviderStreamError(f"HTTP 429: {body}", http_status=429, error_text=body)
    outcome = classify(failure)
    assert outcome.kind == kind
    if kind == "rate_limit":
        assert outcome.retry_after_s == wait_s
    assert is_retryable_status(429, body) is (kind == "rate_limit")
    assert classify_error(failure, http_status=429, error_text=body)[1] is (kind == "rate_limit")


def test_a_daily_quota_does_not_name_the_request_delay_as_its_reset():
    from openprogram.models.providers.failures.errors import CAUSE_QUOTA, failure_cause
    from openprogram.models.providers.streaming.credential_failover import classify

    body = _google_429(_PER_DAY, "12s")
    failure = ProviderStreamError(f"HTTP 429: {body}", http_status=429, error_text=body, retry_after_s=12.0)
    assert classify(failure).resets_at is None
    cause = failure_cause(failure)
    assert cause["cause"] == CAUSE_QUOTA and cause["resets_at"] is None


def test_quota_wording_survives_case_and_nesting():
    """The marker is matched against the whole lowered body, so casing and
    JSON nesting don't matter — only that the phrase is present."""
    assert is_retryable_status(429, '{"E":{"T":"USAGE_LIMIT_REACHED"}}') is False


def test_5xx_unaffected_by_quota_check():
    """A quota phrase can't appear in a 500, but the guard runs before the
    status check — make sure an ordinary 500 still retries."""
    assert is_retryable_status(500, "internal server error") is True


_BLOCK_PAGE = ('<html>\n  <head>\n    <meta name="viewport" content="width=device-width" />\n'
               "    <style global>body{font-family:Arial}</style>\n  </head>\n  <body><h1>Unable to load site</h1>"
               "<p>If you are using a VPN, try turning it off. [IP:203.0.113.7 | Ray ID:abc]</p></body></html>")


def test_a_web_page_for_403_is_a_network_block_not_the_account():
    """The API answers in JSON; a page comes from the network edge in front of it."""
    from openprogram.models.providers.failures.errors import ErrorReason, classify_error, web_page_text
    from openprogram.models.providers.streams.stream_retry import ProviderStreamError

    error = ProviderStreamError(f"HTTP 403: {_BLOCK_PAGE}", http_status=403, error_text=_BLOCK_PAGE)
    assert str(error) == ("HTTP 403: Unable to load site If you are using a VPN, try turning it off. "
                          "[IP:203.0.113.7 | Ray ID:abc]")
    assert error.error_text == _BLOCK_PAGE
    assert classify_error(error, http_status=403, error_text=_BLOCK_PAGE) == (ErrorReason.NETWORK_BLOCK, False)
    assert classify_error(error, http_status=403) == (ErrorReason.NETWORK_BLOCK, False)
    assert classify_error(RuntimeError(f"HTTP 403: {_BLOCK_PAGE}"), http_status=403) == (
        ErrorReason.NETWORK_BLOCK, False)

    plain = ProviderStreamError('HTTP 403: {"error": "no access to this model"}', http_status=403,
                                error_text='{"error": "no access to this model"}')
    assert classify_error(plain, http_status=403) == (ErrorReason.AUTHORIZATION, False)
    assert web_page_text("plain words") is None and web_page_text("") is None
    assert len(web_page_text("<html><body>" + "word " * 500 + "</body></html>")) == 400
