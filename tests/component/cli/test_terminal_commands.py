"""The commands as a person at a terminal sees them, over a temp store."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import time
from types import SimpleNamespace

import pytest

from openprogram.interfaces.cli import terminal, usage
from openprogram.interfaces.cli.commands.conversations import listing, sessions, targets, watch
from openprogram.interfaces.cli.parser import build_parser
from openprogram.state.store.session.session_store import SessionStore

NOW = time.time()


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Ages are told from ``NOW``, however late in a long run a test comes."""
    monkeypatch.setattr(terminal, "time", SimpleNamespace(time=lambda: NOW, monotonic=time.monotonic))
IDS = {"rain": "local_7c1e0000-aa", "notes": "local_b9300000-aa", "reply": "local_b9310000-aa"}


@pytest.fixture()
def store(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    store.create_session(IDS["rain"], "main", title="画出逐小时降水图", updated_at=NOW - 60)
    store.create_session(IDS["notes"], "main", title="Check the release notes", updated_at=NOW - 7200)
    store.create_session(IDS["reply"], "main", title="Draft the reply", updated_at=NOW - 10)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: None)
    return store


@pytest.fixture()
def tty(monkeypatch):
    """A terminal that shows every character; without colour, so lines read plainly."""
    monkeypatch.setattr(terminal, "is_tty", lambda _stream: True)
    monkeypatch.setattr(terminal, "can_animate", lambda _stream: False)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("COLUMNS", "90")


def rows(*states):
    names = list(IDS.values())
    return {sid: {"id": sid, "title": title, "state": state, "updated_at": NOW - 60 * (n + 1), "project": "Weather",
                  "agent": "claude-code"}
            for n, (sid, title, state) in enumerate(zip(names, ("画出逐小时降水图", "Check the release notes", "Draft"), states))}


# -- Which conversation -----------------------------------------------------------

def test_a_short_id_is_as_long_as_it_must_be_and_resolves_back(store):
    shorts = targets.short_ids(IDS.values())
    assert shorts == {IDS["rain"]: "7c1e", IDS["notes"]: "b930", IDS["reply"]: "b931"}
    assert [targets.full_id(short) for short in shorts.values()] == list(shorts)
    assert targets.full_id("7c1e:head") == IDS["rain"] + ":head"
    assert targets.full_id("latest") == "latest"
    # Two that differ late need more of the id; one the other begins with has no short form.
    assert targets.short_ids(["a_12345", "b_12346"]) == {"a_12345": "12345", "b_12346": "12346"}
    assert targets.short_ids(["a_1234", "b_12345"]) == {"a_1234": "a_1234", "b_12345": "12345"}


def test_an_unknown_and_an_ambiguous_target_say_what_is_near(store, capsys):
    args = build_parser().parse_args(["sessions", "show", "7c1f"])
    assert targets.resolve_arguments(args) == 1
    said = capsys.readouterr().err
    assert 'No conversation has the id or title "7c1f".' in said and "Closest: 7c1e  画出逐小时降水图" in said
    args = build_parser().parse_args(["sessions", "show", "the"])
    assert targets.resolve_arguments(args) == 2
    said = capsys.readouterr().err
    assert '"the" matches 2 conversations. Use an id:' in said and "b930" in said and "b931" in said
    # Only a command that reads takes a part of a title.
    assert targets.resolve_arguments(build_parser().parse_args(["sessions", "delete", "the"])) == 1
    args = build_parser().parse_args(["sessions", "rename", "b930", "New"])
    assert targets.resolve_arguments(args) is None and args.session_id == IDS["notes"]


# -- The list -----------------------------------------------------------------------

def test_the_list_lines_up_in_cells_and_counts_what_needs_you(store, tty, monkeypatch, capsys):
    monkeypatch.setattr(listing, "_states", lambda: (rows("working", "needs_input", "idle"), True))
    assert listing._cmd_chat_sessions(limit=2) == 0
    head, _, _, first, second, _, more = capsys.readouterr().out.splitlines()
    assert head == "3 conversations   ◐ 1 running   ! 1 needs you"
    assert first.startswith("◐ 画出逐小时降水图 ") and first.endswith("  7c1e")
    assert terminal.cells(first) == terminal.cells(second) and "Claude Code" in second
    assert more.strip() == "1 more: --all"
    listing._cmd_chat_sessions(show="attention")
    assert capsys.readouterr().out.splitlines()[0] == "! 1 needs you"


def test_the_list_fits_narrow_ascii_pipes_and_screen_readers(store, tty, monkeypatch, capsys):
    monkeypatch.setattr(listing, "_states", lambda: (rows("working", "failed", "idle"), True))
    monkeypatch.setenv("COLUMNS", "46")
    listing._cmd_chat_sessions()
    out = capsys.readouterr().out
    assert "Weather" not in out and max(map(terminal.cells, out.splitlines())) <= 46
    terminal.set_screen_reader(True)
    try:
        listing._cmd_chat_sessions()
    finally:
        terminal.set_screen_reader(False)
    assert capsys.readouterr().out.splitlines()[1] == "Running: 画出逐小时降水图, Weather, 1m, id 7c1e"
    monkeypatch.setattr(terminal, "is_tty", lambda _stream: False)
    ascii_out = io.TextIOWrapper(io.BytesIO(), encoding="latin-1", errors="replace")
    monkeypatch.setattr(sys, "stdout", ascii_out)
    listing._cmd_chat_sessions()
    ascii_out.flush()
    lines = ascii_out.buffer.getvalue().decode("latin-1").splitlines()
    assert [line.split()[-1] for line in lines] == ["7c1e", "b930", "b931"] and lines[1].startswith("x ")


def test_the_json_list_keeps_its_fields_and_adds_the_state(store, monkeypatch, capsys):
    monkeypatch.setattr(listing, "_states", lambda: (rows("working", "idle", "idle"), True))
    assert listing._cmd_chat_sessions(as_json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["total"], payload["running"], payload["attention"]) == (3, 1, 0)
    row = next(row for row in payload["sessions"] if row["id"] == IDS["rain"])
    assert (row["short"], row["state"], row["project"]) == ("7c1e", "working", "Weather") and "harness" in row


def test_no_conversation_yet_says_how_to_start_one(store, tty, monkeypatch, capsys):
    monkeypatch.setattr(listing, "_states", lambda: ({}, True))
    assert listing._cmd_chat_sessions() == 0
    assert capsys.readouterr().out.startswith("No conversations yet.\n  → openprogram -p ")


# -- Deleting -------------------------------------------------------------------------

@pytest.mark.parametrize(("typed", "code", "kept"), [("yes", 0, False), ("", 1, True), ("y", 1, True)])
def test_delete_asks_a_person_and_only_yes_deletes(store, tty, monkeypatch, capsys, typed, code, kept):
    monkeypatch.setattr("builtins.input", lambda _prompt: typed)
    assert sessions._cmd_session_delete(IDS["rain"]) == code
    assert (store.get_session_meta(IDS["rain"]) is not None) is kept
    out = capsys.readouterr().out
    assert 'Delete "画出逐小时降水图"' in out and "openprogram sessions archive 7c1e" in out
    assert out.endswith("· Kept. Nothing was deleted.\n" if kept else "✓ Deleted.\n")


def test_delete_refuses_where_nobody_can_answer(store, capsys):
    assert sessions._cmd_session_delete(IDS["rain"]) == 2
    assert "--yes" in capsys.readouterr().err
    assert sessions._cmd_session_delete(IDS["rain"], as_json=True) == 2
    assert "--yes" in json.loads(capsys.readouterr().out)["error"]
    assert store.get_session_meta(IDS["rain"]) is not None
    assert sessions._cmd_session_delete(IDS["rain"], yes=True) == 0
    assert store.get_session_meta(IDS["rain"]) is None


def test_deleting_a_private_one_without_a_worker_takes_its_traces_and_what_it_started(store, monkeypatch, capsys):
    from openprogram.interfaces.server.server_runtime import private_chats

    forgotten: list[str] = []
    monkeypatch.setattr(private_chats, "forget_traces", lambda sid, _sessions: forgotten.append(sid))
    store.create_session("local_p", "main", **private_chats.session_fields(True))
    store.create_session("local_child", "main", title="child", private=True, private_of="local_p")
    assert sessions._cmd_session_delete("local_p", yes=True) == 0
    assert forgotten == ["local_p", "local_child"] and store.private_sessions() == []


# -- Waiting --------------------------------------------------------------------------

def watched(monkeypatch, payload, **options):
    asked = []
    payload = {"ok": True, "kind": "session", "timed_out": False, **payload}
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: object())
    monkeypatch.setattr(sessions, "_worker_http",
                        lambda _end, _method, _path, body, timeout: asked.append(body) or (200, payload))
    return watch._cmd_session_watch(SimpleNamespace(target=IDS["reply"], timeout=1, json=False, **options)), asked


def test_watch_ends_at_once_with_3_when_the_conversation_needs_an_answer(store, tty, monkeypatch, capsys):
    code, asked = watched(monkeypatch, {"session_id": IDS["reply"], "status": "needs_input", "timed_out": False,
                                        "question": "Keep the old figure?"})
    assert code == 3 and asked[0]["until_needs_input"] is True
    assert capsys.readouterr().out.splitlines() == [
        "! Draft the reply   b931", "  Keep the old figure?", "", '  → openprogram sessions send b931 "..."']


def test_watch_tells_a_reply_and_a_wait_that_was_too_short(store, tty, monkeypatch, capsys):
    code, _ = watched(monkeypatch, {"session_id": IDS["reply"], "status": "idle", "timed_out": False, "reply": "Done it."})
    assert code == 0 and capsys.readouterr().out == "✓ Draft the reply   b931\n\nDone it.\n"
    monkeypatch.setattr(watch.time, "monotonic", iter(range(100)).__next__)
    code, _ = watched(monkeypatch, {"session_id": IDS["reply"], "status": "timeout", "timed_out": True, "reply": "half"})
    out = capsys.readouterr().out
    assert code == 1 and "Still running after 1s, so this stopped waiting. The run goes on." in out and "half" not in out


def test_watch_in_a_pipe_prints_what_it_always_did(store, monkeypatch, capsys):
    code, _ = watched(monkeypatch, {"session_id": IDS["reply"], "head_id": "h", "status": "idle", "reply": "Done it."})
    assert code == 0 and capsys.readouterr().out == f"[idle] {IDS['reply']}:h\nDone it.\n"


def test_the_worker_ends_a_wait_for_a_question_only_when_asked_to(store, monkeypatch, as_owner):
    from fastapi import FastAPI

    from openprogram.interfaces.server.routes import sessions as routes
    from openprogram.interfaces.server.websocket_actions.session import glance

    app = FastAPI()
    routes.register(app)
    monkeypatch.setattr(routes, "_is_target_busy", lambda *_a, **_k: True)
    monkeypatch.setattr(glance, "_question", lambda _sid: "Which one?")
    client = as_owner(app)
    body = {"target": IDS["reply"], "timeout": 1}
    plain = client.post("/api/sessions/cross/watch", json=body).json()
    assert plain["status"] == "timeout" and "question" not in plain and "tool" not in plain
    asked = client.post("/api/sessions/cross/watch", json={**body, "until_needs_input": True}).json()
    assert (asked["status"], asked["timed_out"], asked["question"]) == ("needs_input", False, "Which one?")


# -- A line that cannot run -------------------------------------------------------------

def refused(capsys, *words):
    with pytest.raises(SystemExit) as stop:
        build_parser().parse_args(words)
    return stop.value.code, capsys.readouterr().err


def test_an_unknown_command_names_the_closest_ones(capsys, monkeypatch):
    code, said = refused(capsys, "schedule")
    assert code == 2 and 'There is no command "schedule".' in said
    assert "scheduler " in said and "scheduler-worker " in said and "usage:" not in said
    assert said.index(" scheduler ") < said.index("scheduler-worker "), "the everyday command comes first"
    monkeypatch.setattr(sys, "argv", ["openprogram", "--profile", "dev", "sessions", "list", "--runing"])
    code, said = refused(capsys, "--profile", "dev", "sessions", "list", "--runing")
    assert code == 2 and "unrecognized arguments: --runing" in said
    assert "Closest: --running" in said and "openprogram sessions list --help" in said


def test_a_command_without_its_verb_lists_the_verbs(capsys):
    usage.print_commands(build_parser().parse_args(["sessions"])._cmd_parser)
    out = capsys.readouterr().out
    assert [line.split()[0] for line in out.splitlines()[:4]] == ["See", "Talk", "Change", "Remove"]
    assert "What one does: openprogram sessions list --help" in out
    code, said = refused(capsys, "versions")  # argparse itself asks for this one's verb
    assert code == 2 and "required" not in said


# -- Settings, providers, status, steps --------------------------------------------------

def test_config_set_tells_the_old_and_the_new_value(tty, tmp_path, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.maintenance.config import set_value

    row = {"key": "ui.web_port", "label": "Frontend port", "value": 18100}
    monkeypatch.setattr("openprogram.state.settings.set_setting", lambda _k, v: (
        {"error": "Frontend port: must be a number"} if v == "abc" else {"applied": "next_start", "value": int(v)}))
    monkeypatch.setattr("openprogram.host.worker.ports.with_port_owner_note", lambda _k, result: result)
    monkeypatch.setattr("openprogram.state.settings.get_settings", lambda: [{**row, "value": 18300}])
    assert set_value("ui.web_port", "18300", {"ui.web_port": row}) == 0
    assert capsys.readouterr().out == "✓ Frontend port: 18100 → 18300\n  From the next start on: openprogram restart\n"
    assert set_value("ui.web_port", "abc", {"ui.web_port": row}) == 2
    assert "It is still 18100." in capsys.readouterr().err
    secret = {"key": "ui.web_port", "label": "Key", "set": True}
    monkeypatch.setattr(terminal, "is_tty", lambda _stream: False)
    assert set_value("ui.web_port", "18300", {"ui.web_port": secret}) == 0
    assert "18300" not in capsys.readouterr().out


def test_providers_are_one_line_each_trouble_first():
    from openprogram.interfaces.cli.commands.providers.quota_status import render_lines

    def provider(name, state, left=None, reset=None):
        limits = [] if left is None else [{"label": "5h", "unit": "percent", "left_fraction": left, "resets_at": reset}]
        return {"id": name.lower(), "label": name, "health": {"state": state}, "quota": {"limits": limits},
                "spend": {"included": False, "cost_usd": 14.2, "calls": 1, "unpriced_calls": 0, "cache_share": None, "total_tokens": 5}}

    pen = terminal.Style(90, color=False, unicode=True)
    lines = render_lines({"providers": [provider("OpenAI", "ready", 0.41), provider("Anthropic", "ready", 0.08, NOW + 7800),
                                        provider("Grok", "signed_out")]}, pen, now=NOW).splitlines()
    assert [line.split()[:2] for line in lines[:3]] == [["✕", "Grok"], ["!", "Anthropic"], ["✓", "OpenAI"]]
    assert "low, back in 2h 10m" in lines[1] and "█░░░░░░░░░ 8% left" in lines[1] and "30d $14.20" in lines[1]
    assert lines[-1] == "  → openprogram providers login grok"


def test_steps_stand_there_from_the_start_and_are_ticked_in_place(monkeypatch):
    monkeypatch.setattr(terminal, "TICK", 60)
    class Out(io.StringIO):
        encoding = "utf-8"

    out = Out()
    with terminal.Steps(["Download", "Build", "Restart"], out, animate=True) as steps:
        steps.start("Download", "18 of 64 MB")
        steps.start("Build")
        steps.end("Build", False, "out of memory")
        steps.finish(False)
    last = out.getvalue().rpartition("\x1b[3A")[2].split("\n")
    assert [line.split()[:2] for line in last[:3]] == [["✓", "Download"], ["✕", "Build"], ["·", "Restart\x1b[K"]]
    assert "out of memory" in last[1]
    plain = io.StringIO()
    with terminal.Steps(["Download", "Build"], plain, animate=False) as steps:
        steps.start("Download")
        steps.finish(True)
    assert len(plain.getvalue().splitlines()) == 1 and "\x1b" not in plain.getvalue()


def test_an_upgrade_in_place_says_what_is_true_when_it_stops(tty, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.updates import upgrade

    result = {"ok": False, "reason": "build-failed", "from_sha": "a" * 40, "to_sha": "b" * 40,
              "steps": [{"name": "preflight", "ok": True}]}
    upgrade._tell_result(result, "npm ran out of memory", "51s")
    assert "Nothing changed." in capsys.readouterr().out
    result["steps"].append({"name": "checkout", "ok": True})
    upgrade._tell_result(result, "npm ran out of memory", "51s")
    out = capsys.readouterr().out
    assert "the checkout is at bbbbbbbbbbbb" in out and "npm ran out of memory" in out


@pytest.mark.parametrize("error", [
    "No conversation is titled '9c03' and no Agent has that name or id. list_agents scope=\"all\" shows more.",
    "Target '9c03' not found",
])
def test_a_target_the_worker_does_not_know_reads_as_everywhere_else(monkeypatch, capsys, error):
    """The Worker's wording is for an Agent's tool call; a person gets the near conversations."""
    from openprogram.interfaces.cli.commands.conversations import targets

    monkeypatch.setattr(targets, "find", lambda typed, **_: targets.Found(typed))
    assert targets.missing("9c03", error) == 1
    said = capsys.readouterr().err
    assert 'No conversation has the id or title "9c03".' in said and "list_agents" not in said


@pytest.mark.parametrize("stops", [False, True])
def test_an_official_update_shows_its_phases_as_steps(tty, monkeypatch, capsys, stops):
    """The updater only calls the screen it is given; the words are the CLI's."""
    from openprogram.interfaces.cli.commands.updates import upgrade

    monkeypatch.setattr(terminal, "can_animate", lambda _stream: False)
    with pytest.raises(OSError) if stops else contextlib.nullcontext():
        with upgrade._UpdateScreen() as screen:
            screen.phase("checking")
            screen.phase("an-unknown-phase")
            screen.phase("downloading", 5 * 1024 ** 2, 10 * 1024 ** 2)
            if stops:
                raise OSError("no space")
            screen.finish(True)
    lines = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert lines[0][0] == "✓" and lines[0][1:5] == ["Look", "for", "an", "update"]
    assert (lines[1][0], lines[1][1]) == ("✕" if stops else "✓", "Download")
