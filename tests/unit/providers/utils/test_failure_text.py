"""A failed reply is worded in one place, in both languages, the same live and read again."""
from __future__ import annotations

import re
import time

import pytest

from openprogram.interfaces.server.transcript.rows import project_rows
from openprogram.models.listing import auto_model
from openprogram.models.providers.failures import errors
from openprogram.models.providers.failures.errors import ErrorReason, LLMError, failure_cause, taxonomy_fields
from openprogram.state.messages.failure_text import headline, headline_fields, words_of
from openprogram.models.providers.failures.limit_reset import reset_time
from openprogram.runtime.harnesses import failure

HAN = re.compile(r"[\u4e00-\u9fff]")


def _kept(exc: BaseException) -> dict:
    reason, retryable, after = taxonomy_fields(exc)
    return {"error_reason": reason, "error_retryable": retryable, "error_retry_after_s": after,
            "error_cause": failure_cause(exc)}


def test_every_cause_and_reason_has_both_languages_except_the_two_whose_own_text_is_best():
    causes = [value for name, value in vars(errors).items() if name.startswith("CAUSE_")]
    said = {name: headline(None, {"cause": name}) for name in causes}
    said.update({reason.value: headline(reason.value) for reason in ErrorReason})
    assert {name for name, pair in said.items() if pair is None} == {"invalid", "unknown"}
    assert all(HAN.search(pair[1]) and not HAN.search(pair[0]) for pair in said.values() if pair)


def test_the_sentence_of_a_refusal_comes_before_the_cause_and_the_cause_before_the_reason():
    own = {"message": "No.", "message_zh": "不行。", "cause": "invalid_key"}
    assert headline("auth", own) == ("No.", "不行。")
    assert headline("auth", {"cause": "unreachable"}) == headline(None, {"cause": "unreachable"})
    assert headline("context", {"codex_error": "contextWindowExceeded"}) == headline("context")
    assert headline("rate_limit", None, 29.2)[0] == "Rate limited. Try again in 30s."


@pytest.mark.parametrize("harness_id,label,command", [
    ("cursor", "Cursor", "`cursor-agent login`"), ("antigravity", "Antigravity", "`agy`"),
    ("claude-code", "Claude Code", "`claude auth login`"), ("pi", "Pi", "`/login`"),
])
def test_an_agent_that_is_signed_out_names_its_own_sign_in(harness_id, label, command):
    en, zh = headline(*list(_kept(failure.agent_failed(label, harness_id, "x", "401 Unauthorized")).values())[::3])
    assert en.startswith(f"{label} is not signed in") and command in en
    assert zh.startswith(f"{label} 没有登录") and command in zh


@pytest.mark.parametrize("said, reason, cause", [
    ("API Error: Could not process src/login.tsx", "unknown", None),
    ("Reached maximum number of turns (1500)", "unknown", None),
    ("the test of run/login/index.tsx failed", "unknown", None),
    ("Not logged in \u00b7 Please run /login", "auth", None),
    ("Invalid API key \u00b7 Fix external API key", "auth", None),
    ("Authentication required. Please run 'agent login' first", "auth", None),
    ("\x1b[2J Press any key to sign in...", "auth", None),
    ("Error: not signed in. Run agy to sign in.", "auth", None),
    ("Gemini API key is missing or not configured.", "auth", None),
    ("No inference provider configured. Run 'hermes model' to choose one", "auth", None),
    ("API Error: Request rejected (429)", "rate_limit", None),
    ("Rate limit exceeded. Try again later.", "rate_limit", None),
    ("Insufficient Balance", "rate_limit", "quota_exhausted"),
    ("Credit balance is too low", "rate_limit", "quota_exhausted"),
    ("Claude usage limit reached", "rate_limit", "quota_exhausted"),
    ("Prompt is too long", "context", None),
    ("API Error: 529 overloaded_error", "provider", None),
])
def test_the_words_of_an_agent_are_read_as_a_providers_and_a_spent_plan_is_a_rate_limit(said, reason, cause):
    error = failure.agent_failed("Claude Code", "claude-code", "claude-code-harness", said)
    kept = _kept(error)
    assert (kept["error_reason"], (kept["error_cause"] or {}).get("cause")) == (reason, cause)
    assert not error.retryable and error.message.startswith("Claude Code: ") and said in error.message


def test_a_plan_limit_keeps_its_reset_and_is_continued():
    now = time.time()
    told = {"cause": "quota_exhausted", "limit": "5h", "resets_at": now + 9000}

    def reset(said, **known):
        row = _kept(failure.agent_failed("Claude Code", "claude-code", "claude-code-harness", said, **known))
        return reset_time(row, now)

    at, cause = reset("You've hit your weekly limit. Try again in 3 days.")
    assert abs(at - now - 3 * 86400) < 5 and cause["limit"] == "Weekly"
    assert reset("You've hit your session limit", spent=told) == (now + 9000, told)
    assert reset("Opus 4.5 limit reached", spent=told) == (now + 9000, told)
    # A limit that clears in seconds is a request rate, and is waited for as well.
    assert abs(reset("You have exhausted your capacity on this model. Your quota will reset after 45s.")[0] - now - 45) < 5


def test_a_plan_claude_code_reports_as_spent_is_continued_whatever_it_calls_the_limit():
    from openprogram.runtime.harnesses.claude_code.engine import _spent_plan

    info = {"status": "rejected", "resetsAt": 1900000000, "rateLimitType": "seven_day_opus"}
    assert _spent_plan("Opus 4.5 limit reached", info)["resets_at"] == 1900000000
    assert _spent_plan("Could not process src/login.tsx", info) is None
    assert _spent_plan("Opus 4.5 limit reached", {**info, "status": "allowed"}) is None


def test_the_first_error_that_says_why_decides_alone():
    spent = failure.agent_failed("Claude Code", "claude-code", "x", "stopped: Claude usage limit reached")
    spent.__cause__ = LLMError(message="Claude Code stopped", zh="Claude Code \u610f\u5916\u9000\u51fa")
    assert failure_cause(spent)["cause"] == "quota_exhausted" and "message" not in failure_cause(spent)


def test_a_reason_or_a_sentence_that_is_given_is_not_read_from_words():
    stated = failure.agent_failed("Codex", "codex", "x", "the box: Connection refused", reason=ErrorReason.INVALID_REQUEST)
    assert stated.reason is ErrorReason.INVALID_REQUEST and failure_cause(stated) is None
    worded = LLMError(message="Pi did not start: 401", zh="Pi \u6ca1\u6709\u542f\u52a8")
    kept = _kept(failure.agent_failed("Pi", "pi", "x", worded))
    assert kept["error_reason"] == "unknown" and headline("unknown", kept["error_cause"])[1] == worded.zh


def test_a_refusal_keeps_its_sentence_through_the_errors_that_wrap_it():
    from openprogram.runtime.agent.runtime.shared import _build_llm_error

    try:
        try:
            raise RuntimeError("no server") from LLMError(**auto_model.NO_MODEL, reason=ErrorReason.INVALID_REQUEST)
        except RuntimeError as inner:
            raise LLMError(message=f"Codex: {inner}") from inner
    except LLMError as outer:
        wrapped = _build_llm_error(cause=outer, attempts=1, elapsed_s=0.0, content=[], model=None, provider=None,
                                   history=[], permanent=True)
    pair = {"message": auto_model.NO_MODEL["message"], "message_zh": auto_model.NO_MODEL["zh"]}
    assert failure_cause(wrapped) == pair
    # A failed reply raised again from its message keeps what it carried.
    assert failure_cause(LLMError(message="again", failure=pair)) == pair


@pytest.mark.parametrize("path, field", [("/properties/args", "args"), ("/properties/a/items", "/properties/a/items")])
def test_a_rejected_tool_definition_is_read_from_the_text_and_names_the_tool(path, field):
    detail = (f"""[error] LLMError: Claude Code: API Error: 502 HTTP 400: {{"message": "Invalid schema for function 'Workflow': """
              f"""At schema path {path}, schema must specify a type"}}""")
    en, zh = headline("invalid", None, None, detail)
    assert en == f"The model rejected the definition of Workflow’s {field} parameter before it could reply."
    assert zh == f"模型未能开始回复，因为 Workflow 工具的参数 {field} 定义无效。"
    # An old reply without the details has the error as its text.
    assert words_of({"status": "error"}, detail) == words_of({"status": "failed", "error_detail": detail}, "") == (en, zh)


def test_one_line_of_a_failed_reply_is_its_sentence_and_never_the_raw_text():
    raw = "[error] LLMError: code: 401 - {'error': {'message': 'Incorrect API key'}}"
    kept = {"error_reason": "auth", "error_cause": {"cause": "invalid_key"}, "error_detail": raw}
    assert words_of({"status": "error", **kept}, raw) == words_of({"status": "failed", **kept}, raw) == headline(None, kept["error_cause"])
    unsaid = words_of({"type": "error", "error_detail": raw}, raw)
    assert unsaid == ("This reply could not be completed.", "本次回复未能完成。") == words_of({"status": "failed"}, None)
    assert words_of({"status": "completed", **kept}, "Done.") == ("Done.", "Done.")


def test_the_error_frame_and_the_row_read_again_say_the_same():
    kept = _kept(failure.agent_failed("Cursor", "cursor", "cursor-harness", "not logged in"))
    frame = headline_fields(kept)
    failed, done = project_rows([
        {"id": "a", "role": "assistant", "status": "error", "content": "x", "error_detail": "x", **kept},
        {"id": "b", "role": "assistant", "status": "completed", "content": "ok", **kept},
    ])
    assert (failed["errorHeadline"], failed["errorHeadlineZh"]) == (frame["error_headline"], frame["error_headline_zh"])
    assert "errorHeadline" not in done
