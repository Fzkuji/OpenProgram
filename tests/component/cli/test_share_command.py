"""``openprogram share``: what it asks the running Worker for, and what it prints."""
from __future__ import annotations

import io
import json
import sys
from unittest.mock import patch

import pytest

from openprogram.interfaces.cli.commands.conversations.shares import hours_of

SHARE = {"id": "ab12cd34ef567890", "kind": "conversation", "title": "Trip plan", "ways": ["lan"], "password": False,
         "links": [{"way": "lan", "url": "http://192.168.1.20:18190/share/" + "t" * 32 + "/"}], "messages": 4, "files": 0,
         "copied_at": 1_700_000_000, "expires_at": None, "secrets_removed": 2, "left_out": 0, "missing": [], "views": 3}


@pytest.fixture
def worker(monkeypatch):
    """The Worker's side: what it was asked, answered with one link."""
    asked: list[tuple] = []

    def request(method, path, body=None):
        asked.append((method, path, body))
        if path == "/api/shares" and method in ("GET", "DELETE"):
            return 200, {"shares": [SHARE] if method == "GET" else [], "reach": {"warning": ""}}
        if body and body.get("session_id") == "refused":
            return 409, {"error": "A private chat is not shared.", "code": "private"}
        return 200, {"share": SHARE, "reach": {"warning": "", "problem": ""}}

    monkeypatch.setattr("openprogram.host.security.backend_endpoint.resolve_backend_endpoint", lambda *a, **k: object())
    monkeypatch.setattr("openprogram.interfaces.cli.commands.conversations.execution._worker_request", request)
    return asked


def _cli(capsys, *argv):
    from openprogram.interfaces.cli import application

    with patch.object(sys, "argv", ["openprogram", "share", *argv]):
        with pytest.raises(SystemExit) as ended:
            application.main()
    said = capsys.readouterr()
    return int(ended.value.code or 0), said.out, said.err


@pytest.fixture
def conversation():
    from openprogram.runtime.context.session_database import default_db

    store = default_db()
    store.create_session("local_abcdef0123", "main", title="Trip plan")
    store.append_message("local_abcdef0123", {"id": "u1", "role": "user", "content": "one"})
    store.append_message("local_abcdef0123", {"id": "a1", "role": "assistant", "content": "two", "predecessor": "u1"})
    return "local_abcdef0123"


def test_a_conversation_is_shared_by_title_up_to_a_number(worker, conversation, capsys):
    code, out, _ = _cli(capsys, "conversation", "trip plan", "--up-to", "1", "--files", "--network", "both", "--for", "7d", "--language", "en")
    assert code == 0 and SHARE["links"][0]["url"] in out and "Nothing is put on the internet" in out and "2 values" in out
    assert worker == [("POST", "/api/shares", {
        "kind": "conversation", "session_id": conversation, "head_id": "u1", "files": True, "tools": False, "thinking": False,
        "language": "en", "ways": ["lan", "tailnet"], "hours": 168.0})]


def test_a_page_is_shared_by_its_full_path_with_a_password_from_the_input(worker, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("open sesame\n"))
    code, out, _ = _cli(capsys, "page", str(tmp_path / "a.html"), "--for", "forever", "--password", "--json")
    assert code == 0 and json.loads(out)["share"]["id"] == SHARE["id"]
    assert worker[0][2] == {"kind": "page", "path": str(tmp_path / "a.html"), "folder": False, "ways": ["lan"], "hours": None,
                            "password": "open sesame"}


def test_links_are_listed_changed_updated_and_ended_by_id_or_address(worker, capsys):
    code, out, _ = _cli(capsys, "list")
    assert code == 0 and "ab12cd34" in out and "Trip plan" in out and "you end it" in out
    assert _cli(capsys, "change", "ab12", "--for", "1h", "--no-password")[0] == 0
    assert _cli(capsys, "update", SHARE["links"][0]["url"])[0] == 0
    assert _cli(capsys, "end", "ab12")[0] == 0 and _cli(capsys, "end", "--all")[0] == 0
    changes = [call for call in worker if call[0] != "GET"]
    assert changes == [("PATCH", f"/api/shares/{SHARE['id']}", {"hours": 1.0, "password": ""}),
                       ("POST", f"/api/shares/{SHARE['id']}/update", None), ("DELETE", f"/api/shares/{SHARE['id']}", None),
                       ("DELETE", "/api/shares", None)]


def test_mistakes_and_refusals_are_said(worker, conversation, monkeypatch, capsys):
    assert _cli(capsys, "conversation", "Trip plan", "--up-to", "9")[2].count("There is no message 9") == 1
    assert _cli(capsys, "conversation", "Trip plan", "--for", "soon")[0] == 2
    assert _cli(capsys, "conversation", "no such title")[0] == 1
    assert _cli(capsys, "end", "ffff")[0] == 1 and _cli(capsys, "end")[0] == 2 and _cli(capsys, "change", "ab12")[0] == 2
    assert not [call for call in worker if call[0] != "GET"]

    from openprogram.host.security.backend_endpoint import OwnerAuthError

    def stopped(*_args, **_options):
        raise OwnerAuthError("no Worker")

    monkeypatch.setattr("openprogram.host.security.backend_endpoint.resolve_backend_endpoint", stopped)
    code, _, err = _cli(capsys, "list")
    assert code == 1 and "not running" in err and "openprogram worker start" in err


def test_times():
    assert [hours_of(said) for said in ("30m", "1h", "7d", "2w", "forever")] == [0.5, 1, 168, 336, None]
