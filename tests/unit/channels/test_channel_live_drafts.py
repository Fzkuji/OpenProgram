"""Unit tests for editable channel live text-delta draft streaming."""
from __future__ import annotations

import pytest

from openprogram.interfaces.channels.base import MessageHandle
from openprogram.interfaces.channels.delivery import _format, _transport
from openprogram.interfaces.channels.delivery._transport import SendResult
from openprogram.interfaces.channels.inbound import _conversation as conv


def test_close_open_code_fence_handles_backtick_tilde_and_empty_opener() -> None:
    # Unfinished fenced block gets closed cleanly.
    unclosed = "Here is code:\n```python\ndef add(a, b):\n    return a + b"
    assert conv._close_open_code_fence(unclosed) == f"{unclosed}\n```"

    # Tilde fence closed with matching tilde count.
    tilde = "Example:\n~~~~yaml\nkey: value"
    assert conv._close_open_code_fence(tilde) == f"{tilde}\n~~~~"

    # Dangling opener with no body yet is stripped rather than emitting an empty block.
    opener_only = "Starting code:\n```python\n"
    assert conv._close_open_code_fence(opener_only) == "Starting code:"

    # Already-closed fence stays untouched.
    closed = "Done:\n```py\nx = 1\n```\nAfter"
    assert conv._close_open_code_fence(closed) == closed


def test_format_live_draft_respects_platform_caps_and_closes_truncated_fences() -> None:
    long_code = "```python\n" + "\n".join(f"x_{i} = '{'<' * 10}'" for i in range(400))
    tg_draft = conv._format_live_draft("telegram", long_code)
    assert tg_draft.endswith("\n```\n…")
    assert len(_format.render("telegram", tg_draft)) <= _transport.HARD_CAPS["telegram"]

    dc_draft = conv._format_live_draft("discord", "word " * 800)
    assert len(dc_draft) <= _transport.MAX_CHARS["discord"]
    assert dc_draft.endswith("…")

    # Visual blocks are stripped before rendering live drafts.
    vis = "Hello\n```visual\n<svg></svg>\n```\nWorld"
    assert conv._format_live_draft("telegram", vis) == "Hello\nWorld"


def test_live_draft_controller_throttles_and_degrades_safely_on_429(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [10.0]
    edits: list[str] = []
    outcomes = [
        SendResult.success("m1"),
        SendResult.fail("rate_limit", "HTTP 429", retryable=True, retry_after=12.0),
    ]

    def fake_patch(platform, account_id, target, message_id, text):
        edits.append(text)
        return outcomes.pop(0) if outcomes else SendResult.success("m1")

    monkeypatch.setattr(_transport, "patch_message", fake_patch)
    handle = MessageHandle("telegram", "acct1", "42", "m1")
    ctrl = conv._LiveDraftController(
        handle,
        clock=lambda: now[0],
        draft_interval_s=1.5,
        min_draft_chars=16,
    )

    # Below min_draft_chars: no edit yet.
    ctrl.on_text_delta("Short text")
    assert edits == []

    # Reaching min_draft_chars emits the first draft edit.
    ctrl.on_text_delta("This is enough text to show live.")
    assert edits == ["This is enough text to show live."]

    # Within 1.5s throttle window: skipped.
    now[0] += 0.8
    ctrl.on_text_delta("This is enough text to show live. More words.")
    assert len(edits) == 1

    # After 1.5s: emits second draft edit, hits 429 -> silently disables further live edits.
    now[0] += 1.0
    ctrl.on_text_delta("This is enough text to show live. More words.\n```py\nx = 1")
    assert len(edits) == 2
    assert edits[1].endswith("\n```")
    assert ctrl.draft_disabled is True

    # Further deltas and tool events no longer hammer the rate-limited API.
    now[0] += 5.0
    ctrl.on_text_delta("Even more text after rate limit.")
    ctrl.on_tool_use("bash", "Even more text")
    assert len(edits) == 2


def test_written_text_preview_strips_partial_and_complete_markers() -> None:
    written = conv._WrittenText()
    written.observe({"type": "text", "text": "Here is the file [attachment: a.txt (txt, 1 KB) @json \"/tmp/a.txt\"] next"})
    assert written.preview() == "Here is the file  next"

    # Partial trailing attachment marker mid-stream is withheld from preview without mutating final text.
    written.observe({"type": "text", "text": " [attachment: report.pdf (pdf"})
    assert written.preview() == "Here is the file  next"

    # Retry restart rolls back the current response draft.
    written.observe({"type": "retry", "restart": True})
    assert written.preview() == ""


def test_live_draft_edits_fail_fast_without_retry_sleep_while_final_patch_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(_transport.time, "sleep", sleeps.append)

    # 1) Intermediate live draft hitting 429 must fail fast (1 attempt, 0 sleeps) and disable drafts.
    rate_limit_calls: list[str] = []

    def _patch_429(account_id, target, message_id, rendered):
        rate_limit_calls.append(rendered)
        return SendResult.fail("rate_limit", "HTTP 429", retryable=True, retry_after=25.0)

    monkeypatch.setitem(_transport._PATCHERS, "telegram", _patch_429)
    handle = MessageHandle("telegram", "acct1", "42", "m1")
    ctrl = conv._LiveDraftController(handle, clock=lambda: 10.0, draft_interval_s=1.5, min_draft_chars=16)
    ctrl.on_text_delta("Streaming draft long enough to trigger edit.")
    assert len(rate_limit_calls) == 1
    assert sleeps == []
    assert ctrl.draft_disabled is True

    # 2) Intermediate live draft hitting connect_failed also skips retry sleeps.
    connect_calls: list[str] = []

    def _patch_connect_fail(account_id, target, message_id, rendered):
        connect_calls.append(rendered)
        return SendResult.fail("network", "ConnectError", retryable=True, connect_failed=True)

    monkeypatch.setitem(_transport._PATCHERS, "telegram", _patch_connect_fail)
    ctrl2 = conv._LiveDraftController(handle, clock=lambda: 20.0, draft_interval_s=1.5, min_draft_chars=16)
    ctrl2.on_text_delta("Another streaming draft long enough to edit.")
    assert len(connect_calls) == 1
    assert sleeps == []

    # 3) Final _finish_placeholder uses default retry=True and still retries 429 / connect_failed.
    final_attempts = [
        SendResult.fail("rate_limit", "HTTP 429", retryable=True, retry_after=2.0),
        SendResult.success("m1"),
    ]
    final_calls: list[str] = []

    def _patch_final(account_id, target, message_id, rendered):
        final_calls.append(rendered)
        return final_attempts.pop(0)

    monkeypatch.setitem(_transport._PATCHERS, "telegram", _patch_final)
    fallback = conv._finish_placeholder(handle, "Final reply text.")
    # _finish_placeholder returns None when editing the placeholder succeeded.
    assert fallback is None
    assert len(final_calls) == 2
    assert sleeps == [2.0]
