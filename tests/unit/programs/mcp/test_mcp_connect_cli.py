"""``openprogram mcp`` connects services and remote servers: what it asks for,
what it prints while it waits for a sign-in, and what it sends."""
from __future__ import annotations

import sys
import threading

import pytest

from openprogram.extensions.mcp.connectors import CONNECTORS
from openprogram.interfaces.cli import application as cli
from openprogram.interfaces.cli import terminal, worker_client
from openprogram.interfaces.cli.commands.capabilities import mcp as commands

SERVICES = "/api/mcp/catalog/suggested"
PAGE = "https://maker.example/authorize?state=s"


@pytest.fixture
def worker(monkeypatch):
    """The Worker's answers by ``(method, path)``, and what it was sent."""
    sent: list = []
    answers = {("GET", SERVICES): (200, {"connectors": CONNECTORS}), ("GET", "/api/mcp/servers"): (200, {"servers": []})}

    def request(_endpoint, method, path, body=None, **_named):
        if method != "GET":
            sent.append((method, path, body))
        answer = answers.get((method, path), (200, _server()))
        return answer() if callable(answer) else answer

    monkeypatch.setattr(commands, "_require_backend_endpoint", lambda: None)
    monkeypatch.setattr(worker_client, "request", request)
    return answers, sent


def _server(**fields):
    return {"name": "svc", "type": "http", "url": "https://svc.example/mcp", "enabled": True, "ready": True,
            "error": None, "tool_count": 2, **fields}


def _run(monkeypatch, *argv, typed=()):
    given = iter(typed)
    monkeypatch.setattr(terminal, "read_secret", lambda _prompt: next(given))
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(given))
    monkeypatch.setattr(sys, "argv", ["openprogram", "mcp", *argv])
    with pytest.raises(SystemExit) as ended:
        cli.main()
    assert list(given) == []
    return ended.value.code


def test_the_services_say_what_they_need(worker, monkeypatch, capsys):
    answers, _sent = worker
    linear = next(c for c in CONNECTORS if c["name"] == "linear")
    answers["GET", "/api/mcp/servers"] = (200, {"servers": [_server(name="mine", url=linear["url"] + "/")]})
    assert _run(monkeypatch, "services") == 0
    rows = {line.split()[0]: line for line in capsys.readouterr().out.splitlines() if line}
    assert "your own OAuth client" in rows["gmail"] and "a token" in rows["github"]
    assert "ready" in rows["linear"] and "a sign-in" in rows["linear"]


def test_a_service_with_an_own_client_says_where_it_is_made(worker, monkeypatch, capsys):
    _answers, sent = worker
    gmail = next(c for c in CONNECTORS if c["name"] == "gmail")
    assert _run(monkeypatch, "connect", "gmail", typed=("cid", "sec")) == 0
    shown = capsys.readouterr()
    assert gmail["client"]["page"] in shown.out and gmail["client"]["redirect_address"] in shown.out
    assert "sec" not in shown.out.split()
    ((method, path, body),) = sent
    assert (method, path) == ("POST", "/api/mcp/servers")
    assert (body["auth"]["client_id"], body["auth"]["client_secret"]) == ("cid", "sec")
    assert body["auth"]["scope"] == gmail["auth"]["scope"]
    assert _run(monkeypatch, "connect", "google-drive", "--client-of", "gmail") == 0
    assert sent[-1][2]["auth"]["client_of"] == "gmail"


@pytest.mark.parametrize(("held", "typed", "request_"), [
    ({"ready": False, "enabled": False, "error": "disabled"}, (), ("POST", "/enable")),
    ({"ready": False, "error": "x", "error_kind": "needs_reauth"}, (), ("POST", "/auth/reauth")),
    ({"ready": False, "error": "x", "error_detail": "HTTP 503"}, (), ("POST", "/restart")),
    ({"ready": False, "error": "x", "error_detail": "HTTP 401 Unauthorized"}, ("tok",), ("PATCH", "")),
])
def test_a_configured_service_is_connected_again(worker, monkeypatch, held, typed, request_):
    answers, sent = worker
    github = next(c for c in CONNECTORS if c["name"] == "github")
    answers["GET", "/api/mcp/servers"] = (200, {"servers": [_server(name="gh", url=github["url"], **held)]})
    assert _run(monkeypatch, "connect", "github", typed=typed) == 0
    assert sent[0][:2] == (request_[0], f"/api/mcp/servers/gh{request_[1]}")


def test_another_account_and_a_service_whose_name_is_taken(worker, monkeypatch, capsys):
    answers, sent = worker
    linear = next(c for c in CONNECTORS if c["name"] == "linear")
    answers["GET", "/api/mcp/servers"] = (200, {"servers": [_server(name="linear")]})
    assert _run(monkeypatch, "connect", "linear") == 0
    assert (sent[-1][2]["name"], sent[-1][2]["url"]) == ("linear-2", linear["url"])
    assert _run(monkeypatch, "signin", "linear") == 1, "it has no sign-in"
    answers["GET", "/api/mcp/servers/linear"] = (200, _server(auth={"kind": "oauth"}))
    answers["POST", "/api/mcp/servers/linear/auth/reauth"] = (200, _server(sign_in_error="the sign-in was refused"))
    assert _run(monkeypatch, "signin", "linear") == 1
    assert "the sign-in was refused. The present sign-in stays in use." in capsys.readouterr().err
    assert sent[-1][:2] == ("POST", "/api/mcp/servers/linear/auth/reauth")


def test_the_plain_terminal_interface_has_the_same_commands(worker, capsys):
    from openprogram.interfaces.cli.repl.handlers import _handle_mcp

    answers, sent = worker
    said: list = []
    console = type("Console", (), {"print": lambda _self, *text: said.extend(text)})()
    answers["GET", "/api/mcp/servers/svc"] = (200, _server(auth={"kind": "oauth"}))
    answers["POST", "/api/mcp/servers/svc/auth/cancel"] = (200, {"removed": "svc"})
    assert not _handle_mcp(["connect"], console) and "gmail" in capsys.readouterr().out
    for words in (["connect", "linear"], ["signin", "svc"], ["cancel", "svc"]):
        assert not _handle_mcp(words, console)
    assert [path.rsplit("/", 1)[1] for _method, path, _body in sent] == ["servers", "reauth", "cancel"]
    _handle_mcp(["nothing"], console)
    assert "signin <name>" in said[0]


def test_unknown_and_unanswered_services_change_nothing(worker, monkeypatch, capsys):
    _answers, sent = worker
    assert _run(monkeypatch, "connect", "nothing") == 1
    assert "openprogram mcp services" in capsys.readouterr().err
    assert _run(monkeypatch, "connect", "github", typed=("",)) == 1
    assert _run(monkeypatch, "connect", "gmail", typed=("",)) == 1
    assert "--client-id" in capsys.readouterr().err and sent == []


def test_the_sign_in_page_is_printed_while_the_request_waits(worker, monkeypatch, capsys):
    answers, _sent = worker
    looked = threading.Event()

    def waiting():
        looked.set()
        return 200, _server(ready=False, sign_in_url=PAGE)

    def adding():
        assert looked.wait(20)
        return 201, _server()

    answers["GET", "/api/mcp/servers/svc"], answers["POST", "/api/mcp/servers"] = waiting, adding
    assert _run(monkeypatch, "add", "svc", "https://svc.example/mcp") == 0
    shown = capsys.readouterr().out
    assert shown.count(PAGE) == 1 and "openprogram mcp finish svc" in shown and "ready" in shown


def test_interrupting_the_wait_cancels_it(worker, monkeypatch, capsys):
    answers, sent = worker
    held = threading.Event()

    def interrupted():
        raise KeyboardInterrupt

    answers["GET", "/api/mcp/servers/svc"] = interrupted
    answers["POST", "/api/mcp/servers"] = lambda: (held.wait(20), (409, {"detail": "changed"}))[1]
    answers["POST", "/api/mcp/servers/svc/auth/cancel"] = (200, {"removed": "svc"})
    try:
        assert _run(monkeypatch, "add", "svc", "https://svc.example/mcp") == 130
    finally:
        held.set()
    assert sent[-1][1].endswith("/auth/cancel") and "removed again" in capsys.readouterr().out


@pytest.mark.parametrize(("options", "typed", "auth"), [
    ((), (), {"kind": "oauth"}), (("--token",), ("tok",), {"kind": "bearer", "token": "tok"}),
    (("--no-auth",), (), {"kind": "none"}),
    (("--client-id", "c", "--client-secret", "--redirect-port", "8123", "--scope", "a b"), ("s",),
     {"kind": "oauth", "client_id": "c", "client_secret": "s", "redirect_port": 8123, "scope": "a b"}),
])
def test_a_remote_server_is_added_by_its_address(worker, monkeypatch, options, typed, auth):
    _answers, sent = worker
    assert _run(monkeypatch, "add", "svc", "https://svc.example/mcp", *options, typed=typed) == 0
    body = sent[0][2]
    assert (body["type"], body["url"]) == ("http", "https://svc.example/mcp") and auth.items() <= body["auth"].items()


def test_a_local_server_takes_no_options_of_a_remote_one(worker, monkeypatch, capsys):
    assert _run(monkeypatch, "add", "svc", "npx", "server", "--no-auth") == 1
    assert "--no-auth" in capsys.readouterr().err and worker[1] == []


def test_a_sign_in_is_finished_and_cancelled_by_name(worker, monkeypatch, capsys):
    answers, sent = worker
    assert _run(monkeypatch, "finish", "a/b", typed=("http://127.0.0.1:1/callback?code=c&state=s",)) == 0
    assert sent[0] == ("POST", "/api/mcp/servers/a%2Fb/auth/callback",
                       {"address": "http://127.0.0.1:1/callback?code=c&state=s"})
    answers["POST", "/api/mcp/servers/svc/auth/callback"] = (400, {"detail": "this sign-in has already ended"})
    assert _run(monkeypatch, "finish", "svc", typed=("x",)) == 1
    assert "already ended" in capsys.readouterr().err
    assert _run(monkeypatch, "cancel", "svc") == 0


def test_when_a_server_runs_is_set(worker, monkeypatch, capsys):
    _answers, sent = worker
    assert _run(monkeypatch, "set", "svc", "--idle-minutes", "5", "--keep-running", "off", "--tool-timeout",
                "default") == 0
    assert sent == [("PATCH", "/api/mcp/servers/svc",
                     {"keep_running": False, "idle_minutes": 5.0, "tool_timeout_seconds": None})]
    assert _run(monkeypatch, "set", "svc", "--idle-minutes", "soon") == 1
    assert _run(monkeypatch, "set", "svc") == 1
    assert "--help" in capsys.readouterr().err and len(sent) == 1


def test_a_waiting_server_shows_its_page():
    waiting = _server(ready=False, sign_in_url=PAGE)
    assert PAGE in commands._render_list([waiting]) and "sign-in" in commands._render_list([waiting])
    assert PAGE in commands._render_detail(waiting)
