"""Prefix fingerprint attribution for intentional CLM-Epoch v2 rollovers vs accidental breaks
(``models/usage/prefix_fingerprint.py``)."""
from __future__ import annotations

import pytest

from openprogram.models.providers.recording.capture import ANTHROPIC, RESPONSES, CapturedRequest
from openprogram.models.usage import prefix_fingerprint as prefix
from openprogram.models.usage.context import UsageContext
from openprogram.models.usage.ledger import UsageLedger
from openprogram.runtime.context.compaction.epoch import EpochPayload, VerifiedDirective, render_epoch_v2

MAIN = UsageContext(session_id="s1", call_kind="chat", agent_id="main")


@pytest.fixture
def ledger(tmp_path):
    lg = UsageLedger(db_path=tmp_path / "usage.db")
    yield lg
    lg.close()


def _epoch_text(epoch_seq: int = 1, working_state: str = "## Active Goal\nKeep prefix clean.") -> str:
    payload = EpochPayload(
        epoch_id=f"summary_ep{epoch_seq}",
        epoch_seq=epoch_seq,
        compaction_mode="clm_epoch",
        covered_turn_range=(1, 10 * epoch_seq),
        working_state=working_state,
        verified_directives=(VerifiedDirective(id="u1", text="Never push to remote."),),
        tokens_before=240_000,
        tokens_after=24_000,
    )
    return render_epoch_v2(payload)


def _wire_request(wire: str, *texts: str, tools: tuple[str, ...] = ("read", "context_manage"),
                  instructions: str = "You are helpful.") -> CapturedRequest:
    if wire == ANTHROPIC:
        body = {
            "model": "claude-opus-5-6",
            "system": [{"type": "text", "text": instructions}],
            "tools": [{"name": name, "input_schema": {"type": "object"}} for name in tools],
            "messages": [{"role": "user", "content": [{"type": "text", "text": text}]} for text in texts],
        }
        return CapturedRequest(wire=ANTHROPIC, provider="anthropic", api="anthropic-messages",
                               model_id="claude-opus-5-6", body=body)
    body = {
        "model": "gpt-6.1-terra",
        "instructions": instructions,
        "prompt_cache_key": "s1",
        "tools": [{"type": "function", "name": name, "parameters": {}} for name in tools],
        "input": [{"role": "user", "content": [{"type": "input_text", "text": text}]} for text in texts],
    }
    return CapturedRequest(wire=RESPONSES, provider="openai", api="openai-responses",
                           model_id="gpt-6.1-terra", body=body)


def _check(request: CapturedRequest, ledger: UsageLedger, now: float) -> prefix.PrefixCheck:
    check = prefix.check_request(request, context=MAIN, ledger=ledger, now=now)
    return prefix.settle_check(check, None, ledger=ledger)


@pytest.mark.parametrize("wire", [RESPONSES, ANTHROPIC])
def test_intentional_clm_epoch_commit_is_attributed_cleanly_and_stays_cache_stable(wire, ledger, caplog):
    prefix._texts.clear()
    assert prefix.EXPECTED_CLM_EPOCH_COMMIT == "clm_epoch_commit"
    assert prefix.EXPECTED_CLM_EPOCH_COMMIT in prefix.EXPECTED_BREAK_CAUSES

    # Turns before the epoch rollover build a normal prefix.
    assert _check(_wire_request(wire, "turn 1", "turn 2"), ledger, 1000.0).break_cause is None
    assert _check(_wire_request(wire, "turn 1", "turn 2", "turn 3"), ledger, 1005.0).break_cause is None

    # Intentional CLM epoch commit replaces prior turns with rendered schema_version=2 Epoch message.
    epoch_msg = _epoch_text(epoch_seq=1)
    prefix.expect_clm_epoch_commit("s1", ledger=ledger)
    with caplog.at_level("INFO", logger=prefix.__name__):
        rollover = _check(_wire_request(wire, epoch_msg, "turn 4"), ledger, 1010.0)

    assert rollover.break_cause == prefix.CLM_EPOCH_UNIT_LABEL == "history:clm_epoch"
    assert rollover.expected == "clm_epoch_commit"
    assert prefix.is_expected_break(rollover) is True
    assert prefix.is_expected_break(rollover, "clm_epoch_commit") is True
    assert prefix.is_expected_break(rollover, "compaction") is False
    assert "prompt prefix broke" not in caplog.text

    # Subsequent intra-epoch turns extend the byte-stable Epoch message with zero breaks.
    follow_up = _check(_wire_request(wire, epoch_msg, "turn 4", "turn 5"), ledger, 1015.0)
    assert (follow_up.break_at, follow_up.break_cause, follow_up.expected) == (None, None, None)
    assert prefix.is_expected_break(follow_up) is False


@pytest.mark.parametrize("wire", [RESPONSES, ANTHROPIC])
def test_accidental_epoch_mutation_without_announcement_is_flagged_unexpected(wire, ledger, caplog):
    prefix._texts.clear()
    epoch_v1 = _epoch_text(epoch_seq=1, working_state="## Active Goal\nOriginal notes.")
    epoch_mutated = _epoch_text(epoch_seq=1, working_state="## Active Goal\nSilently drifted notes.")

    _check(_wire_request(wire, epoch_v1, "turn 1"), ledger, 2000.0)
    with caplog.at_level("INFO", logger=prefix.__name__):
        accidental = _check(_wire_request(wire, epoch_mutated, "turn 1", "turn 2"), ledger, 2005.0)

    assert accidental.break_cause == "history:clm_epoch"
    assert accidental.expected is None
    assert prefix.is_expected_break(accidental) is False
    assert "prompt prefix broke" in caplog.text


@pytest.mark.parametrize("wire", [RESPONSES, ANTHROPIC])
def test_clm_epoch_commit_does_not_mask_accidental_tools_or_system_breaks(wire, ledger, caplog):
    """If tools[] or system prompt drifts on the same request as a CLM epoch commit,
    the head-unit break must stay unmasked (expected=None) so regressions like
    ``tools:web_fetch`` are surfaced instead of hidden behind ``clm_epoch_commit``."""
    prefix._texts.clear()
    _check(_wire_request(wire, "turn 1", "turn 2", tools=("read", "context_manage")), ledger, 3000.0)

    prefix.expect_clm_epoch_commit("s1", ledger=ledger)
    with caplog.at_level("INFO", logger=prefix.__name__):
        tool_drift = _check(
            _wire_request(wire, _epoch_text(1), "turn 3", tools=("read", "web_fetch", "context_manage")),
            ledger,
            3005.0,
        )
    assert tool_drift.break_cause == "tools:web_fetch"
    assert tool_drift.expected is None
    assert prefix.is_expected_break(tool_drift) is False
    assert "prompt prefix broke" in caplog.text

    # The pending clm_epoch_commit announcement was consumed and must not leak to the next turn.
    leaked = _check(
        _wire_request(wire, _epoch_text(1, working_state="drifted"), "turn 3",
                      tools=("read", "web_fetch", "context_manage")),
        ledger,
        3010.0,
    )
    assert leaked.break_cause == "history:clm_epoch"
    assert leaked.expected is None

    # When both tool_loaded and clm_epoch_commit were announced, only tool_loaded applies to tools:*.
    prefix.expect_break("s1", "tool_loaded", ledger=ledger)
    prefix.expect_clm_epoch_commit("s1", ledger=ledger)
    expected_tool = _check(
        _wire_request(wire, _epoch_text(2), "turn 4",
                      tools=("read", "web_fetch", "grep", "context_manage")),
        ledger,
        3015.0,
    )
    assert expected_tool.break_cause == "tools:grep"
    assert expected_tool.expected == "tool_loaded"
    assert prefix.is_expected_break(expected_tool, "tool_loaded") is True
    assert prefix.is_expected_break(expected_tool, "clm_epoch_commit") is False
