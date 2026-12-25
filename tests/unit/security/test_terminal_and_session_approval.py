"""Text typed into a terminal is judged as the command it amounts to; polling a command session never asks."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


def _decided(decision):
    return decision.outcome, decision.code

# These cases cover Auto with a model review (``tools.auto_mode_review`` = ``model``).
pytestmark = pytest.mark.usefixtures("auto_reviews_by_model")


@pytest.fixture
def decide(monkeypatch):
    from openprogram.runtime.permissions import tool_authority
    from openprogram.runtime.permissions import identity, policy
    from openprogram.programs._host.runtime import get
    monkeypatch.setattr(identity, "scope_violation", lambda *a, **k: None)
    monkeypatch.setattr(policy, "can_approve", lambda req: True)
    monkeypatch.setattr(tool_authority, "decide_tool_authority",
                        lambda *a, **k: SimpleNamespace(allowed=True, reason_code="", capability=""))

    def run(tool, args, *, mode="bypass", allow=(), deny=()):
        rules = SimpleNamespace(allow=list(allow), ask=[], deny=list(deny))
        req = SimpleNamespace(permission_mode=mode, permission_rules=rules, session_id="s-test",
                              source="web", surface_context=None)
        return _decided(policy.permission_decision(get(tool), req, args))
    return run


@pytest.mark.parametrize("terminal_id", ["terminal:desktop:shell", "terminal-resource:" + "0" * 32])
def test_terminal_input_follows_the_permission_mode(decide, terminal_id):
    args = {"action": "input", "terminal_id": terminal_id, "data": "ls\r"}
    assert decide("terminal_use", args) == ("allow", "MODE_UNRESTRICTED")
    assert decide("terminal_use", args, mode="auto") == ("auto", "AUTO_CLASSIFY")
    assert decide("terminal_use", args, mode="default") == ("ask", "MODE_APPROVAL")


@pytest.mark.parametrize("chars", ["", "\x03"])
def test_polling_or_interrupting_a_command_session_does_not_ask(decide, chars):
    assert decide("write_stdin", {"session_id": "abc", "chars": chars}, mode="default") == ("allow", "SESSION_POLL")


def test_typing_into_a_command_session_follows_the_mode(decide):
    assert decide("write_stdin", {"session_id": "abc", "chars": "y\n"}, mode="default") == ("ask", "MODE_APPROVAL")
    assert decide("write_stdin", {"session_id": "abc", "chars": "y\n"}, mode="auto") == ("auto", "AUTO_CLASSIFY")


@pytest.mark.parametrize("tool,args", [
    ("bash", {"command": "rm -rf ~\n"}),
    ("write_stdin", {"session_id": "abc", "chars": "rm -rf ~\n"}),
    ("write_stdin", {"session_id": "abc", "chars": "\x03rm -rf ~\r"}),
    ("terminal_use", {"action": "input", "data": "rm -rf ~\r"}),
])
def test_a_typed_command_has_the_danger_and_the_rules_of_the_command(decide, tool, args):
    assert decide(tool, args, mode="auto") == ("ask", "AUTO_HIGH_RISK")
    assert decide(tool, args, deny=["bash(rm:*)"]) == ("deny", "RULE_DENY")


def test_only_the_tool_itself_is_allowed_to_type(decide):
    typed = {"session_id": "abc", "chars": "ls\n"}
    assert decide("write_stdin", typed, mode="default", allow=["bash"]) == ("ask", "MODE_APPROVAL")
    assert decide("write_stdin", typed, mode="default", allow=["write_stdin"]) == ("allow", "RULE_ALLOW")


@pytest.mark.parametrize("tool,args", [
    ("write_stdin", {"session_id": "abc", "chars": ""}), ("write_stdin", {"session_id": "abc", "chars": "\x03"}),
    ("terminal_use", {"action": "observe"}), ("terminal_use", {"action": "interrupt"}),
])
def test_a_call_that_types_no_text_is_no_command(decide, tool, args):
    assert decide(tool, args, deny=["bash"])[0] == "allow"


@pytest.mark.parametrize("tool,args,asks", [
    ("plugin", {"action": "install", "path": "/x"}, True), ("plugin", {"action": "enable", "name": "x"}, True),
    ("plugin", {"action": "uninstall", "name": "x"}, True), ("plugin", {"action": "list"}, False),
    ("worktree_discard", {"worktree_id": "x"}, True),
    ("framework", {"action": "invoke", "operation": "DELETE /api/x/{id}"}, True), ("framework", {"action": "describe"}, False),
])
def test_a_tool_states_the_danger_of_its_calls(decide, monkeypatch, tool, args, asks):
    from openprogram.runtime.permissions import policy
    monkeypatch.setattr(policy, "auto_review_by_model", lambda: False)
    assert decide(tool, args, mode="auto") == (("ask", "AUTO_HIGH_RISK") if asks else ("allow", "AUTO_RULES"))
