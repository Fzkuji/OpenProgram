"""Another agent's message never fills in the protected form a person has to fill in."""
from types import SimpleNamespace

import pytest

from openprogram.interfaces.a2a.runtime_adapter import _coerce_wait_answer


@pytest.mark.parametrize("text, data", [("hunter2", None), ("yes", {"values": {"f1": "hunter2"}}), ("", {"status": "filled"})])
def test_a_message_over_a2a_declines_the_form(text, data):
    wait = SimpleNamespace(kind="secure_input", request={"secure_form": {"fields": [{"name": "f1"}]}})
    declined, reason = _coerce_wait_answer(wait, text, data)
    assert declined and "hunter2" not in str(reason)
