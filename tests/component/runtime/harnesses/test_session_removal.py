"""The sessions outside agents kept for a private chat are removed in the way each agent has."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openprogram.runtime.harnesses import handoff, session_removal
from tests.component.runtime.harnesses.fake_program import install
from tests.component.runtime.harnesses.test_acp_engine import _run, _say, acp  # noqa: F401


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    path = tmp_path / "offers.json"
    monkeypatch.setattr(session_removal, "_cache_file", lambda: path)
    return path


def _ask(msg="m1"):
    return SimpleNamespace(session_id="s1", user_msg_id=msg, user_text="hello", model_override="opencode-harness/default",
                           permission_mode="bypass", thinking_effort=None, attachments=None, branch_id=None,
                           agent_id="main", source="web")


def test_an_agent_that_offers_it_deletes_its_session(acp):  # noqa: F811
    acp.script([_say("hi")], capabilities={"loadSession": True, "sessionCapabilities": {"delete": {}}})
    _run(_ask())
    (thread,) = handoff.threads_of(acp.sessions.get_session("s1"))
    assert thread["provider"] == "opencode-harness" and thread["cwd"] and thread["machine"] == ""
    assert session_removal.remove("opencode-harness", thread["id"], thread["cwd"]) is True
    assert [row["params"] for row in acp.log("session/delete")] == [{"sessionId": thread["id"]}]


def test_an_agent_without_a_way_keeps_its_copy_and_says_so(acp):  # noqa: F811
    acp.script(capabilities={"loadSession": True})
    assert session_removal.keeps_copy("goose-harness"), "not known before one of its servers started"
    assert session_removal.remove("goose-harness", "g-1") is True
    assert acp.log("session/delete") == [] and session_removal.keeps_copy("goose-harness")
    acp.script(capabilities={"sessionCapabilities": {"delete": {}}})
    from openprogram.runtime.harnesses.acp import agents, client
    client.start_acp_server(agents.find("grok")).kill()
    assert not session_removal.keeps_copy("grok-harness")
    assert session_removal.keeps_copy("cursor-harness") and not session_removal.keeps_copy("codex-harness")


@pytest.mark.parametrize("harness, expected", [
    ("opencode-harness", ["session", "delete", "x-1"]),
    ("gemini-cli-harness", ["--delete-session", "x-1"]),
    ("hermes-harness", ["sessions", "delete", "x-1", "--yes"]),
    ("grok-harness", ["sessions", "delete", "x-1"]),
])
def test_the_agents_own_command_removes_it(tmp_path, monkeypatch, cache, harness, expected):
    script = tmp_path / "record.py"
    said = tmp_path / "said.json"
    script.write_text("import json, os, sys\n"
                      f"json.dump([sys.argv[1:], os.getcwd()], open({str(said)!r}, 'w'))\n", encoding="utf-8")
    program = install(tmp_path / "agent", script)
    cache.write_text(json.dumps({harness: False}), encoding="utf-8")
    monkeypatch.setattr(session_removal, "_program", lambda _harness: str(program))
    work = tmp_path / "work"
    work.mkdir()
    assert session_removal.remove(harness, "x-1", str(work)) is True
    arguments, folder = json.loads(said.read_text(encoding="utf-8"))
    assert arguments == expected and folder.lower().endswith("work")
    assert not session_removal.keeps_copy(harness)


def test_a_command_that_fails_is_tried_again_and_a_missing_session_is_done(tmp_path, monkeypatch, cache):
    script = tmp_path / "fail.py"
    script.write_text("import sys\nprint(sys.argv[-1] == 'gone' and 'Session not found' or 'database is locked')\n"
                      "sys.exit(1)\n", encoding="utf-8")
    program = install(tmp_path / "agent", script)
    cache.write_text(json.dumps({"opencode-harness": False}), encoding="utf-8")
    monkeypatch.setattr(session_removal, "_program", lambda _harness: str(program))
    assert session_removal.remove("opencode-harness", "held") is False
    assert session_removal.remove("opencode-harness", "gone") is True


def test_a_thread_a_branch_left_is_still_named(acp):  # noqa: F811
    db = acp.sessions
    handoff.write_record(db, "s1", "goose-harness", "main", {"thread_id": "a", "cwd": "/w"})
    handoff.write_record(db, "s1", "goose-harness", "main", {"thread_id": "b", "cwd": "/w"})
    handoff.reset_branch(db, "s1", "goose-harness", "main")
    handoff.write_record(db, "s1", "goose-harness", "main", {"thread_id": "c", "cwd": "/w", "seen": "m"})
    assert sorted(row["id"] for row in handoff.threads_of(db.get_session("s1"))) == ["a", "b", "c"]
    # The person's own session in the app is not one the conversation made.
    handoff.write_record(db, "s1", "codex-harness", "x", {"thread_id": "own", "shared": True})
    assert "own" not in {row["id"] for row in handoff.threads_of(db.get_session("s1"))}


def test_a_thread_left_behind_keeps_its_own_machine_and_folder(acp):  # noqa: F811
    """The conversation was compacted, or its project moved: the thread is still where it ran."""
    db = acp.sessions
    handoff.write_record(db, "s1", "goose-harness", "main", {"thread_id": "a", "cwd": "/w", "machine": "box"})
    handoff.reset_branch(db, "s1", "goose-harness", "main")
    assert handoff.threads_of(db.get_session("s1")) == [
        {"provider": "goose-harness", "id": "a", "cwd": "/w", "machine": "box"}]
    handoff.write_record(db, "s1", "goose-harness", "main", {"thread_id": "b", "cwd": "C:/w"})
    handoff.write_record(db, "s1", "goose-harness", "main", {"thread_id": "c", "cwd": "/v", "machine": "other"})
    assert {row["id"]: (row["cwd"], row["machine"]) for row in handoff.threads_of(db.get_session("s1"))} == {
        "a": ("/w", "box"), "b": ("C:/w", ""), "c": ("/v", "other")}


def test_the_thread_after_a_compaction_is_continued(acp):  # noqa: F811
    db = acp.sessions
    handoff.write_record(db, "s1", "goose-harness", "main", {"thread_id": "a", "cwd": "/w", "seen": "m0"})
    handoff.reset_branch(db, "s1", "goose-harness", "main")
    history = [{"id": "m1", "role": "user", "content": "one"}, {"id": "m1_reply", "role": "assistant", "content": "two"}]

    def plan():
        return handoff.plan_thread(handoff.read_records(db, "s1", "goose-harness"), "main", history)

    assert plan().action == "start"
    handoff.write_record(db, "s1", "goose-harness", "main", {"thread_id": "b", "cwd": "/w"})
    handoff.write_record(db, "s1", "goose-harness", "main", {"thread_id": "b", "seen": "m1_reply"})
    assert (plan().action, plan().thread_id, plan().missed) == ("resume", "b", [])
