"""An agent's plan-limit sentence is recognised, and its reset read from it."""
from __future__ import annotations

from datetime import datetime

import pytest

from openprogram.models.providers.failures.errors import CAUSE_QUOTA, ErrorReason, LLMError, failure_cause
from openprogram.models.providers.failures.limit_reset import is_for_the_person, is_plan_limit, limit_name, reset_from_text, reset_time

NOON = datetime(2026, 10, 8, 12, 0)  # a Thursday, this computer's time
NOW = NOON.timestamp()


@pytest.mark.parametrize("text, reset", [
    ("You've hit your limit · resets 3pm", datetime(2026, 10, 8, 15, 0)),
    ("5-hour limit reached ∙ resets 2am", datetime(2026, 10, 9, 2, 0)),
    ("You’ve hit your weekly limit · resets Oct 9 at 5pm", datetime(2026, 10, 9, 17, 0)),
    ("You've hit your weekly limit · resets Jan 2 at 5pm", datetime(2027, 1, 2, 17, 0)),
    ("You've hit your session limit · resets Mon 3:30pm", datetime(2026, 10, 12, 15, 30)),
    ("You've hit your usage limit. Upgrade, or try again in 3 days 4 hours 5 minutes.", datetime(2026, 10, 11, 16, 5)),
    ("You've hit your usage limit. Try again at Oct 21st, 2026 3:05 PM.", datetime(2026, 10, 21, 15, 5)),
    ("You have exhausted your capacity on this model. Your quota will reset after 3h46m55s.",
     datetime(2026, 10, 8, 15, 46, 55)),
    ("Individual quota reached. Resets in 2h15m", datetime(2026, 10, 8, 14, 15)),
    ("You've hit your usage limit", None),
])
def test_a_plan_limit_says_when_it_resets(text, reset):
    assert is_plan_limit(text)
    assert reset_from_text(text, NOW) == (reset.timestamp() if reset else None)


def test_a_reset_in_unix_seconds_or_utc_is_exact():
    assert reset_from_text("Claude AI usage limit reached|1791550800", NOW) == 1791550800.0
    regain = "You have reached your specified API usage limits. You will regain access on 2026-11-01 at 00:00 UTC."
    assert is_plan_limit(regain)
    assert reset_from_text(regain, NOW) == datetime.fromisoformat("2026-11-01T00:00:00+00:00").timestamp()


@pytest.mark.parametrize("text", [
    "exceeded the context limit", "You have reached the rate limit", "reached the maximum output limit",
    "connection reset by peer", "please try again 3 times", "",
])
def test_other_messages_are_not_a_plan_limit(text):
    assert not is_plan_limit(text)


def test_the_window_is_named_as_the_quota_rows_name_it():
    assert limit_name("You've hit your session limit") == "5h"
    assert limit_name("You've hit your weekly limit") == "Weekly"
    assert limit_name("You've hit your limit") is None


def test_an_agents_sentence_is_a_spent_quota_with_its_reset():
    exc = LLMError(message="Cursor: You've hit your usage limit. Try again in 2 hours.",
                   reason=ErrorReason.RATE_LIMIT, provider="cursor-harness")
    cause = failure_cause(exc, now=NOW)
    assert cause["cause"] == CAUSE_QUOTA and cause["provider"] == "cursor-harness"
    assert cause["resets_at"] == NOW + 7200


def test_a_limit_that_clears_in_seconds_stays_a_request_rate():
    exc = LLMError(message="You have exhausted your capacity on this model. Your quota will reset after 12s.",
                   reason=ErrorReason.RATE_LIMIT, provider="gemini-cli-harness")
    assert failure_cause(exc, now=NOW) is None


@pytest.mark.parametrize("cause, reset", [
    ({"cause": "credentials_unavailable", "credentials": [
        {"id": "a", "state": "quota", "back_at": 500.0}, {"id": "b", "state": "cooling", "back_at": 300.0}]}, 300.0),
    ({"cause": "credentials_unavailable", "pinned": "a", "credentials": [
        {"id": "a", "state": "quota", "back_at": 500.0}, {"id": "b", "state": "cooling", "back_at": 300.0}]}, 500.0),
    ({"cause": "credentials_unavailable", "credentials": [{"id": "a", "state": "no_credit", "back_at": None}]}, None),
    ({"cause": "quota_exhausted", "resets_at": None}, None),
])
def test_a_reply_without_a_reset_is_for_the_person(cause, reset):
    row = {"status": "error", "error_cause": cause}
    assert (reset_time(row, 0.0) or (None,))[0] == reset
    assert is_for_the_person(row) is (reset is None)
