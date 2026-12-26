"""Another agent's message never fills in the protected form a person has to fill in."""
from types import SimpleNamespace

import pytest

from openprogram.interfaces.a2a.runtime_adapter import _coerce_wait_answer


@pytest.mark.parametrize("text, data", [("hunter2", None), ("yes", {"values": {"f1": "hunter2"}}), ("", {"status": "filled"})])
def test_a_message_over_a2a_declines_the_form(text, data):
    wait = SimpleNamespace(kind="secure_input", request={"secure_form": {"fields": [{"name": "f1"}]}})
    declined, reason = _coerce_wait_answer(wait, text, data)
    assert declined and "hunter2" not in str(reason)


@pytest.mark.parametrize("text, data, answer", [
    ("yes", None, (False, {"answer": "yes", "scope": "once"})),
    ("", {"answer": "approve", "scope": "session"}, (False, {"answer": "approve", "scope": "session"})),
    ("what does it delete?", None, (True, "what does it delete?")),
    ("", {"answer": "deny", "reason": "keep it"}, (True, "keep it")),
    ("yes", {"answer": False}, (True, "yes")),
])
def test_only_an_explicit_yes_over_a2a_allows_a_tool_call(text, data, answer):
    assert _coerce_wait_answer(SimpleNamespace(kind="approval", request={}), text, data) == answer


@pytest.mark.parametrize("text, data, answer", [
    ("Yes", None, "yes"), ("确认", None, "yes"), ("", {"answer": "approve"}, "yes"), ("", True, "yes"),
    ("no", None, "no"), ("deny", None, "no"), ("拒绝", None, "no"), ("don't", None, "no"), ("what does it delete?", None, "no"),
    ("", None, "no"), ("yes", False, "no"), ("yes", {"answer": False}, "no"),
])
def test_only_an_explicit_yes_over_a2a_confirms(text, data, answer):
    assert _coerce_wait_answer(SimpleNamespace(kind="confirm", request={}), text, data) == (False, answer)
