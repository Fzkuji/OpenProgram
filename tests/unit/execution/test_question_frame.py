"""One client view of an open question for live, reload and REST."""
from __future__ import annotations

import json
import types

from openprogram.host._platform.language import _HAN
from openprogram.runtime.execution.waits import question_frame_data


def test_question_frame_shows_reviewed_args_and_creation_time():
    wait = types.SimpleNamespace(
        wait_id="w1", kind="approval", execution_id="e1", claim_generation=2,
        policy_snapshot={"allowed_scopes": ["once"]},
        request={
            "prompt": "Run it?", "tool": "bash",
            "args": {"command": "rm -rf build"},
            "shown_args": {"command": "rm -rf build  # retry candidate"},
        },
        created_at=10.0, expires_at=0,
    )

    data = question_frame_data(wait, session_id="s1", expected_version=7)

    assert data["args"] == {"command": "rm -rf build  # retry candidate"}
    assert data["created_at"] == 10.0
    assert (data["id"], data["session_id"], data["expected_version"]) == ("w1", "s1", 7)
    assert data["allowed_scopes"] == ["once"]


def test_question_frame_falls_back_to_call_args():
    wait = types.SimpleNamespace(
        wait_id="w1", kind="approval", execution_id="e1", claim_generation=0,
        policy_snapshot={}, request={"args": {"path": "a.txt"}},
        created_at=1.0, expires_at=0,
    )

    assert question_frame_data(wait, session_id=None, expected_version=0)["args"] == {"path": "a.txt"}


def _card(**request):
    wait = types.SimpleNamespace(wait_id="w1", kind="approval", execution_id="e1", claim_generation=0,
                                 policy_snapshot={}, request=request, created_at=1.0, expires_at=0)
    return question_frame_data(wait, session_id="s1", expected_version=0)


def test_an_approval_is_worded_from_its_facts_once_in_each_language():
    card = _card(tool="bash", args={"command": "make"}, kept_rules=["bash(make)"], reason="needs a build",
                 asked_sites=[["a.test", "payment"]], write_root="/w", view_of="shop")
    assert (card["prompt"], card["prompt_zh"]) == ("Run this command?", "允许执行这条命令？")
    assert (card["options"], card["options_zh"]) == (["Allow", "Deny"], ["允许", "拒绝"])
    assert not _HAN.search(card["reason"]) and "a payment page" in card["reason"]
    assert "付款页面" in card["reason_zh"] and "rules ask" not in card["reason_zh"]
    for said in (card["reason"], card["reason_zh"]):
        assert all(said.count(fact) == 1 for fact in ("shop", "needs a build", "a.test", "/w", "bash(make)"))
    assert json.loads(card["detail"].removeprefix("bash\n")) == {"command": "make"}


def test_what_is_asked_is_read_from_the_tool():
    assert _card(tool="program", runs="report", args={"program": "report"})["prompt"] == "Run report?"
    assert _card(tool="permissions", args={"network": True})["prompt"] == "Allow more access?"
    beyond = _card(tool="bash:sandbox-escalation", args={"command": "curl x", "justification": "Needs the network"})
    assert (beyond["prompt"], beyond["reason"]) == ("Run this command outside the sandbox?", "Needs the network")
    plan = _card(tool="exit_plan_mode", args={"plan": "1. Build"})
    assert (plan["prompt"], plan["detail"], plan["args"]) == ("Approve this plan?", "1. Build", {})


def test_a_wait_stored_by_an_earlier_version_is_worded_the_same():
    card = _card(tool="bash", args={"command": "ls"}, prompt="允许执行 bash？", options=["允许", "拒绝"], detail="bash")
    assert (card["prompt"], card["prompt_zh"]) == ("Run this command?", "允许执行这条命令？")
    assert _card(tool="exit_plan_mode", args={}, prompt="批准这个计划？", detail="1. Build")["detail"] == "1. Build"
    assert _card(prompt="Allow?")["prompt"] == "Allow?"
