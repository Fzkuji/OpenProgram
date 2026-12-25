"""``openprogram execution wait-fill``: what it shows, reads and sends."""
from __future__ import annotations

import sys
from unittest.mock import patch

import pytest

SECRET = "hunter2-horse"
WAIT = {"id": "w1", "kind": "secure_input", "session_id": "s1", "execution_id": "e1", "expected_version": 4, "wait_generation": 1,
        "prompt": "To read \x1b[31myour invoices", "secure_form": {
            "target": "page", "site": "accounts.example.org", "address": "http://accounts.example.org/login", "title": "Sign in",
            "insecure": True, "local": True, "embedded_in": "https://shop.example.org/pay", "reason": "To read \x1b[31myour invoices",
            "fields": [{"name": "f1", "label": "User", "kind": "text"}, {"name": "f2", "label": "", "kind": "password"}]}}


@pytest.fixture
def worker(monkeypatch):
    state = {"asked": [], "open": [WAIT], "answer": (200, {"command": {"status": "applied"}}), "typed": ["ann", SECRET]}

    def request(_endpoint, method, path, body=None, **_):
        state["asked"].append((method, path, body))
        return (200, {"questions": state["open"]}) if method == "GET" else state["answer"]

    def read(prompt):
        state.setdefault("prompts", []).append(prompt)
        if not state["typed"]:
            raise EOFError
        return state["typed"].pop(0)

    monkeypatch.setattr("openprogram.interfaces.cli.worker_client.require_backend_endpoint", lambda: object())
    monkeypatch.setattr("openprogram.interfaces.cli.worker_client.request", request)
    monkeypatch.setattr("openprogram.interfaces.cli.terminal.read_secret", read)
    return state


def _cli(capsys, *argv):
    from openprogram.interfaces.cli import application

    with patch.object(sys, "argv", ["openprogram", "execution", "wait-fill", *argv]):
        with pytest.raises(SystemExit) as ended:
            application.main()
    said = capsys.readouterr()
    return int(ended.value.code or 0), said.out, said.err


def test_it_names_the_page_and_sends_what_was_typed_once(worker, capsys):
    code, out, err = _cli(capsys, "s1")
    assert code == 0 and "accounts.example.org" in out and "not encrypted" in out and "\x1b" not in out
    assert "In a frame of: https://shop.example.org/pay" in out and "program on this computer" in out
    assert "The agent's reason: To read" in out
    assert worker["prompts"] == ["User (not shown): ", "Password (not shown): "]
    assert SECRET not in out + err
    method, path, body = worker["asked"][-1]
    assert (method, path) == ("POST", "/api/execution/wait/secure-input")
    assert body["values"] == {"f1": "ann", "f2": SECRET} and "answer" not in body["payload"]
    assert body["payload"] == {"wait_id": "w1", "generation": 1} and body["expected_version"] == 4


def test_a_refusal_says_why(worker, capsys):
    worker["answer"] = (409, {"command": {"status": "rejected", "rejection_code": "secure_input_moved_on"}})
    code, out, err = _cli(capsys, "s1", "--wait-id", "w1")
    assert code == 1 and "nothing was filled in" in err and SECRET not in out + err


def test_nothing_is_sent_when_input_ends_or_no_form_is_open(worker, capsys):
    worker["typed"] = ["ann"]
    code, _, err = _cli(capsys, "s1")
    assert code == 130 and "still open" in err
    worker["open"] = [{**WAIT, "kind": "ask"}]
    code, _, err = _cli(capsys, "s1")
    assert code == 1 and "No protected form" in err
    assert all(method == "GET" for method, _, _ in worker["asked"])
