"""A failed reply is worded in one place, in both languages, the same live and read again."""
from __future__ import annotations

import re

import pytest

from openprogram.interfaces.server.transcript.rows import project_rows
from openprogram.models.listing import auto_model
from openprogram.models.providers.failures import errors
from openprogram.models.providers.failures.errors import ErrorReason, LLMError, failure_cause, taxonomy_fields
from openprogram.models.providers.failures.failure_text import headline, headline_fields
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
    en, zh = headline(*list(_kept(failure.sign_in_error(label, harness_id, "x", said="401")).values())[::3])
    assert en.startswith(f"{label} is not signed in") and command in en
    assert zh.startswith(f"{label} 没有登录") and command in zh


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


def test_the_error_frame_and_the_row_read_again_say_the_same():
    kept = _kept(failure.sign_in_error("Cursor", "cursor", "cursor-harness"))
    frame = headline_fields(kept)
    failed, done = project_rows([
        {"id": "a", "role": "assistant", "status": "error", "content": "x", "error_detail": "x", **kept},
        {"id": "b", "role": "assistant", "status": "completed", "content": "ok", **kept},
    ])
    assert (failed["errorHeadline"], failed["errorHeadlineZh"]) == (frame["error_headline"], frame["error_headline_zh"])
    assert "errorHeadline" not in done
