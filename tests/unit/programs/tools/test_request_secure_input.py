"""``request_secure_input``: who can be asked, what it accepts, and that its words carry no value."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openprogram.programs.tools.interaction import secure_input as tool
from openprogram.runtime.permissions.approvals import secure_input
from openprogram.runtime.permissions.approvals.secure_input import NoForm, NotFilled, Outcome
from openprogram.runtime.permissions.authority import owner_authority

SECRET = "hunter2-horse"
FIELDS = [{"element": "e3", "label": "Password"}]


def run(**args) -> tuple[str, bool]:
    """The tool called as an agent calls it: its text and whether it is an error."""
    result = asyncio.run(tool.request_secure_input.execute("call", args, None, None))
    return "\n".join(block.text for block in result.content), bool(result.is_error)


@pytest.fixture
def ask(monkeypatch):
    """The tool with a page of one field; ``state["outcome"]`` is what became of its form."""
    state = {"outcome": Outcome("filled"), "closed": 0, "asked": []}

    class Page:
        form = SimpleNamespace(tab=SimpleNamespace(id="tk3fa"))
        shown = {"target": "page", "site": "example.org", "fields": [{"name": "f1", "label": "Password", "kind": "password"}]}
        done = tool._Page.done

        def __init__(self, tab, rows):
            state["asked"].append((tab, rows))

        def look(self):
            return ""

        def deliver(self, values):
            state["values"] = values

        def close(self):
            state["closed"] += 1

    def asked(request, names, deliver, *, look, cancelled):
        state["request"] = request
        if isinstance(state["outcome"], Exception):
            raise state["outcome"]
        if state["outcome"].status == "filled":
            deliver(dict.fromkeys(names, SECRET))
        return state["outcome"]

    monkeypatch.setattr(tool, "_nobody", lambda: "")
    monkeypatch.setattr(tool, "_Page", Page)
    monkeypatch.setattr(secure_input, "ask", asked)

    return run, state


def test_the_model_learns_only_that_the_field_was_filled_in(ask):
    call, state = ask
    said, failed = call(fields=FIELDS, reason="  To read\n your invoices ")
    assert not failed and "Password on example.org" in said and SECRET not in said
    assert state["values"] == {"f1": SECRET} and state["closed"] == 1
    assert state["request"]["prompt"] == state["request"]["secure_form"]["reason"] == "To read your invoices"
    call(fields=FIELDS)
    assert state["request"]["prompt"] == "Password" and "reason" not in state["request"]["secure_form"]


@pytest.mark.parametrize("outcome, words, failed", [
    (Outcome("declined", "use the test account"), "declined to fill in the form and wrote: use the test account", False),
    (Outcome("timeout"), "within 10 minutes", False),
    (Outcome("closed", "the tab was closed"), "the form was not filled in: the tab was closed", True),
    (NoForm("this run is not in a conversation"), "the form was not shown, because this run is not in a conversation", True),
])
def test_every_other_end_is_said_and_closes_the_form(ask, outcome, words, failed):
    call, state = ask
    state["outcome"] = outcome
    said, is_error = call(fields=FIELDS)
    assert words in said and is_error is failed and state["closed"] == 1


@pytest.mark.parametrize("args", [
    {}, {"fields": []}, {"fields": ["e3"]}, {"fields": FIELDS * 7}, {"session_id": "ab", "tab": "t1"},
    {"session_id": "ab", "fields": FIELDS * 2}, {"fields": "e3"},
])
def test_a_wrong_call_is_an_error_and_shows_nothing(ask, args):
    call, state = ask
    said, failed = call(**args)
    assert failed and said.startswith("Error: ") and not state["asked"] and "request" not in state


def test_no_form_is_shown_while_the_window_is_recorded(ask, monkeypatch):
    call, state = ask
    monkeypatch.setattr(tool, "_recorded", lambda: True)
    said, failed = call(fields=FIELDS)
    assert failed and "stop_video_recording" in said and not state["asked"]


def test_a_run_without_a_person_is_declined_with_the_reason(monkeypatch):
    import openprogram.runtime.agent.turns.request as turns
    import openprogram.runtime.permissions.attended as attended
    import openprogram.state.facts.execution as facts

    monkeypatch.setattr(facts, "current_session_id", lambda: "")
    assert "no conversation" in run(fields=FIELDS)[0]
    monkeypatch.setattr(facts, "current_session_id", lambda: "s1")
    monkeypatch.setattr(attended, "stepped_away", lambda _session: True)
    monkeypatch.setattr(turns, "get_turn_request", lambda: None)
    said, failed = run(fields=FIELDS)
    assert failed and "Unattended" in said and "Go on without signing in" in said
    # ``openprogram --print``.
    request = SimpleNamespace(**{**owner_authority("owner/install/0123456789abcdef"), "interaction": "non-interactive"})
    monkeypatch.setattr(turns, "get_turn_request", lambda: request)
    assert "without a person" in run(fields=FIELDS)[0]


def test_the_form_kind_of_a_commands_prompt():
    asked = {"[sudo] password for ann:": "password", "ann@host's password:": "password", "Enter PIN:": "pin",
             "Verification code:": "code", "Enter one-time password (OTP):": "code", "Username for 'https://github.com':": "text",
             "Enter passphrase for key '/home/ann/.ssh/id_ed25519':": "password", "验证码：": "code", "": "password",
             "Password for 'https://ann@github.com':": "password", "Password for user ann:": "password"}
    assert {prompt: tool.kind_of(prompt) for prompt in asked} == asked


def test_a_failure_whose_text_may_hold_the_value_is_reported_without_it():
    def broken(_values):
        raise RuntimeError(f"cannot type {SECRET}")

    class Refused(Exception):
        code, closes = "secure_input_busy", False

    with pytest.raises(NotFilled) as refused:
        tool._as_not_filled(broken)({"f1": SECRET})
    assert SECRET not in str(refused.value) and refused.value.closes and refused.value.__cause__ is None
    with pytest.raises(NotFilled) as refused:
        tool._as_not_filled(lambda _values: (_ for _ in ()).throw(Refused("the page is in use")))({})
    assert refused.value.code == "secure_input_busy" and not refused.value.closes


def test_no_other_field_reaches_the_tool():
    """The schema has no place for a value, so a model cannot pass one on."""
    assert set(tool.SPEC["parameters"]["properties"]) == {"fields", "tab", "session_id", "reason"}
    assert set(tool._FIELD["properties"]) == {"element", "role", "name", "label"}
