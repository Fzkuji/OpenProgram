"""``openprogram computers`` without a running worker: what differs, one setup on both, undo, and a conversation that moves."""
from __future__ import annotations

import json
import re

import pytest

from tests.component.operations.own_computers.test_moved_conversations import make_conversation, seen
from tests.component.operations.own_computers.test_same_setup import read, write
from tests.support.own_computers import computers, pair, say_whose


def cli(*words: str) -> list:
    """The exit code, the output and the error output of ``openprogram computers``."""
    import contextlib
    import io

    from openprogram.interfaces.cli.commands.conversations.computers import dispatch
    from openprogram.interfaces.cli.parser import build_parser

    out, err = io.StringIO(), io.StringIO()
    arguments = build_parser().parse_args(["computers", *words])
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = dispatch(arguments)
    return [code, out.getvalue(), err.getvalue()]


@pytest.fixture
def two(tmp_path):
    with computers(tmp_path, "Studio", "Laptop") as (studio, laptop):
        yield studio, laptop


def test_alone_then_the_same_setup_and_back(two):
    studio, laptop = two
    assert studio.call(cli)[:2] == [0, "No other computer of yours is paired. Pair one in Settings > Devices.\n"]
    code, _out, err = studio.call(cli, "share")
    assert code == 1 and "no other computer of yours is paired" in err

    other = pair(studio, laptop, mine=None)
    assert "whether Laptop is yours" in studio.call(cli)[1] and "whether Laptop is yours" in studio.call(cli, "share")[2]
    studio.call(say_whose, other, True)
    studio.call(write, {"commands/plan.md": "Plan it.", "commands/both.md": "of the studio"})
    laptop.call(write, {"commands/both.md": "of the laptop"})
    code, out, _err = studio.call(cli, "compare", "laptop")
    assert code == 0 and re.search(r"\?\? both\.md: different on both.*-> plan\.md: goes to Laptop", out, re.S), out
    code, _out, err = studio.call(cli, "share", "--all", "there")
    assert code == 1 and "add --yes" in err and laptop.call(read, "commands/plan.md") is None
    code, _out, err = studio.call(cli, "share", "--share", "everything", "--yes")
    assert code == 1 and "--share takes some of" in err

    code, out, err = studio.call(cli, "share", "--all", "there", "--yes")
    assert code == 0, err
    assert laptop.call(read, "commands/plan.md") == "Plan it."
    assert studio.call(read, "commands/both.md") == "of the laptop"
    run = re.search(r"computers undo (\S+)`", out)[1]
    code, out, _err = studio.call(cli, "undo", run, "--yes")
    assert code == 0 and laptop.call(read, "commands/plan.md") is None and studio.call(read, "commands/both.md") == "of the studio", out
    assert studio.call(cli, "off")[0] == 0
    code, out, _err = studio.call(cli, "list", "--json")
    assert code == 0 and json.loads(out)["computers"][0]["on"] is False


def test_a_conversation_goes_there_and_comes_back(two):
    studio, laptop = two
    pair(studio, laptop)
    session_id = "local_trip"
    studio.call(make_conversation, session_id, None, ["Where to?", "To the sea."])
    code, _out, err = studio.call(cli, "move", "local_missing", "--yes")
    assert code == 1 and err
    code, _out, err = studio.call(cli, "move", session_id)
    assert code == 1 and "add --yes" in err

    code, out, err = studio.call(cli, "move", session_id, "--yes", "--json")
    assert code == 0, err
    moved = json.loads(out)
    assert moved["state"] == "done" and moved["new_session_id"] != session_id
    assert studio.call(cli, "stay", session_id)[0] == 0 and not studio.call(seen, session_id)["archived"]
    code, _out, err = studio.call(cli, "stay", "local_missing")
    assert code == 1 and "no such conversation" in err
    code, _out, err = studio.call(cli, "fetch", moved["new_session_id"], "--ignored", ".env", "--yes")
    assert code == 1 and "cannot go along" in err
    code, out, err = studio.call(cli, "fetch", moved["new_session_id"], "Laptop", "--yes")
    assert code == 0 and "It is the conversation" in out and out.rstrip().endswith("here."), err


def test_a_running_worker_does_the_work(two, monkeypatch):
    from types import SimpleNamespace

    from openprogram.interfaces.cli.commands.conversations import sessions

    studio, laptop = two
    pair(studio, laptop)
    studio.call(make_conversation, "local_trip", None, ["Where to?", "To the sea."])
    studio.call(write, {"commands/plan.md": "Plan it."})
    endpoint = SimpleNamespace(base_url=studio.url, authorization_header="Bearer secret", host=f"127.0.0.1:{studio.port}", scheme="http")
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: endpoint)
    code, out, err = cli("share", "Laptop", "--yes")
    assert code == 0 and "1 sent, 0 received" in out, err
    assert laptop.call(read, "commands/plan.md") == "Plan it."
    code, out, err = cli("move", "local_trip", "--yes")
    assert code == 0 and "on Laptop." in out, err
    code, _out, err = cli("again", "20260101-000000-000000")
    assert code == 1 and err.strip()
