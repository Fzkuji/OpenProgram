"""Token receipts must cover the complete Antigravity turn."""

from __future__ import annotations

import pytest

from .test_antigravity_agy import _request as _cli_request, agy_cli as agy_cli
from .test_antigravity_engine import _request, app as app
from .test_harness_capabilities import _run


@pytest.mark.parametrize(
    ("first", "last", "total", "known"),
    [
        ("5", None, 5, False),
        ("5", "0", 5, True),
        ("5", "7", 12, True),
        ("0", "0", 0, True),
        (None, "7", 7, False),
        ("5", "invalid", 5, False),
        ("5", -1, 5, False),
        ("5", True, 5, False),
        ("5", 2.7, 5, False),
    ],
)
def test_app_token_totals_require_every_model_step(app, first, last, total, known):
    app.reply = [
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "thinking": "Look first.", "input_tokens": "10",
         "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls", "Cwd": "/w"}}]},
        {"source": "MODEL", "type": "RUN_COMMAND", "content": "Created At: x\na.txt"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "There is a.txt.", "input_tokens": "20"},
    ]
    for step, value in ((app.reply[0], first), (app.reply[-1], last)):
        if value is not None:
            step["output_tokens"] = value
    text, usage, _ = _run(_request("what is here?"), assistant_msg_id="m1_reply")
    assert text == "There is a.txt."
    assert usage["input_tokens"] == 30 and usage.get("output_tokens") == total
    assert usage["tokens_known"] is known and usage["cost_known"] is False


@pytest.mark.parametrize(
    ("step", "receipt", "turns", "inputs", "outputs", "known"),
    [
        ({}, {"input_tokens": 10, "output_tokens": 5, "thinking_tokens": 2}, 1, 10, 7, True),
        ({}, {"prompt_tokens": "0", "completion_tokens": "0"}, 1, 0, 0, True),
        ({}, {"prompt_tokens": 10, "thinking_tokens": 2}, 1, 10, 2, False),
        ({}, {"input_tokens": 10, "output_tokens": True}, 1, 10, None, False),
        ({"input_tokens": 4, "output_tokens": 2}, {}, 1, 4, 2, True),
        ({"input_tokens": 4, "output_tokens": 2}, {}, 2, 4, 2, False),
        ({"input_tokens": 4, "output_tokens": 2}, {"input_tokens": 10, "output_tokens": 5}, 2, 10, 5, True),
    ],
)
def test_cli_round_usage_can_replace_but_never_add_to_the_transcript(agy_cli, step, receipt, turns, inputs, outputs,
                                                                   known):
    agy_cli.script([{
        "steps": [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done", **step}],
        "envelope": {"response": "Done", "num_turns": turns, "usage": receipt},
    }])
    text, usage, _ = _run(_cli_request(), assistant_msg_id="m1_reply")
    assert text == "Done"
    assert usage.get("input_tokens") == inputs and usage.get("output_tokens") == outputs
    assert usage["tokens_known"] is known and usage["cost_known"] is False


@pytest.mark.parametrize("prior_complete", [False, True])
def test_new_cli_round_preserves_the_earlier_receipts(prior_complete):
    from openprogram.runtime.harnesses.usage import antigravity_result, antigravity_step, external_usage

    usage = {"provider_request_count": 1}
    antigravity_step(usage, {"input_tokens": "10", "output_tokens": "5" if prior_complete else None})
    before = dict(usage)
    usage["provider_request_count"] += 1
    antigravity_step(usage, {"input_tokens": "30"})
    antigravity_result(usage, {"num_turns": 1, "usage": {"input_tokens": 30, "output_tokens": 2}}, base=before)
    evidence = external_usage("antigravity-harness", usage)
    assert evidence["input_tokens"] == 40 and evidence["output_tokens"] == (7 if prior_complete else 2)
    assert evidence["tokens_known"] is prior_complete
