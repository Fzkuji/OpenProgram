"""Unit tests for Wave 9C: Signatures of inbound webhooks."""
from __future__ import annotations

import hashlib
import hmac

from openprogram.runtime.scheduler.hooks import verify_provider_signature


def test_multi_provider_signatures():
    # Verify Slack + Linear signature helpers.
    slack_ts = str(int(1_700_000_000))
    slack_body = b'{"event":{"type":"app_mention"}}'
    slack_sig = "v0=" + hmac.new(b"slk_sec", f"v0:{slack_ts}:".encode() + slack_body, hashlib.sha256).hexdigest()
    ok_slack, _ = verify_provider_signature(
        "slack", "slk_sec", {"x-slack-request-timestamp": slack_ts, "x-slack-signature": slack_sig}, slack_body, now=1_700_000_010.0
    )
    assert ok_slack is True
    bad_replay, _ = verify_provider_signature(
        "slack", "slk_sec", {"x-slack-request-timestamp": slack_ts, "x-slack-signature": slack_sig}, slack_body, now=1_700_001_000.0
    )
    assert bad_replay is False

    lin_body = b'{"action":"create"}'
    lin_sig = hmac.new(b"lin_sec", lin_body, hashlib.sha256).hexdigest()
    assert verify_provider_signature("linear", "lin_sec", {"linear-signature": lin_sig}, lin_body)[0] is True
