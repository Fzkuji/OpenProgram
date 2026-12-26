"""A chat turn on a conversation pinned to Codex runs through the real turn path.

The message is admitted as an execution, the turn hands off to the Codex
engine (no agent loop), Codex's approval request becomes a live approval
wait the person answers with ``execution.wait.answer``, and the reply is
stored with its cards.
"""
from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path

from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.state.store.session.reading.parts import call_states_of
from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401 - fixture
    _chat, _pending_question, _question_action, _wait, real_agent_chat,
)
from tests.component.runtime.harnesses.fake_program import install
from tests.support.bound_project import bind_project

FAKE = Path(__file__).with_name("fake_codex_app_server.py")

TURN = [
    {"send": {"method": "item/started", "params": {"item": {
        "type": "commandExecution", "id": "c1", "command": "/bin/zsh -lc 'touch x'", "cwd": "/w",
        "status": "inProgress"}}}},
    {"request": {"method": "item/commandExecution/requestApproval", "params": {
        "threadId": "$THREAD", "turnId": "$TURN", "itemId": "c1", "command": "/bin/zsh -lc 'touch x'",
        "cwd": "/w", "reason": "writes a file"}}},
    {"send": {"method": "item/completed", "params": {"item": {
        "type": "commandExecution", "id": "c1", "command": "/bin/zsh -lc 'touch x'", "cwd": "/w",
        "aggregatedOutput": "", "exitCode": 0, "status": "completed"}}}},
    {"send": {"method": "item/agentMessage/delta", "params": {"itemId": "a1", "delta": "Made x."}}},
]


@contextmanager
def _on_codex(harness, tmp_path, monkeypatch, turn):
    """The conversation runs on a stand-in Codex that plays ``turn``; gives the log of what was said."""
    import openprogram.runtime.conversation.turn_runtime as dispatcher
    from openprogram.runtime.harnesses.codex import client

    binary = install(tmp_path / "codex", FAKE)
    log = tmp_path / "codex.log"
    (tmp_path / "scenario.json").write_text(json.dumps([turn]))
    monkeypatch.setenv("OPENPROGRAM_CODEX_BINARY", str(binary))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_SCENARIO", str(tmp_path / "scenario.json"))
    monkeypatch.setenv("FAKE_CODEX_STATE", str(tmp_path / "turns"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    pool = client.ProcessPool()
    monkeypatch.setattr(client, "_pool", pool)
    harness.sessions.update_session(harness.session_id, provider_override="codex-harness",
                                    model_override="gpt-fake")
    model = harness.model

    def resolve(_profile, override):
        if override and str(override).startswith("codex-harness"):
            # As the real resolver does: no OpenProgram model has this id.
            from openprogram.models.providers.failures.errors import ErrorReason, LLMError
            raise LLMError("not an OpenProgram model", reason=ErrorReason.INVALID_REQUEST)
        return model

    monkeypatch.setattr(dispatcher, "_resolve_model", resolve)
    try:
        yield log
    finally:
        pool.close_all()


def _call_state(harness):
    """The state of the one call of the reply, as its row says it."""
    reply = harness.sessions.get_branch(harness.session_id)[-1]
    [state] = [state for state in call_states_of(reply) if state is not None]
    return state


def _completed(harness):
    _wait(lambda: harness.store.get_execution(harness.execution_id).status is ExecutionStatus.COMPLETED,
          detail=lambda: harness.store.get_execution(harness.execution_id).to_dict())
    return next(item for item in harness.sessions.get_branch(harness.session_id)
                if str(item.get("id", "")).endswith("_reply"))


def test_a_codex_conversation_turn_asks_and_stores_its_reply(real_agent_chat, tmp_path, monkeypatch):  # noqa: F811
    harness = real_agent_chat
    with _on_codex(harness, tmp_path, monkeypatch, TURN) as log:
        execution = _chat(harness, permission_mode="ask")
        assert execution.capabilities.names() == frozenset({"steer"})
        question = _pending_question(harness, kind="approval")
        assert question.prompt == "Run this command?"
        assert _call_state(harness) == {"state": "waiting", "reason": "approval"}
        _question_action(harness, "question_reply", question.id, answer="allow")
        reply = _completed(harness)

    rows = [json.loads(line) for line in log.read_text().splitlines()]
    answer = next(row for row in rows if row["dir"] == "in" and row.get("id") == 1000)
    assert answer["result"] == {"decision": "accept"}
    assert harness.provider.call_count == 0
    assert reply.get("content") == "Made x."
    assert _call_state(harness) == {"state": "done"}
    extra = reply.get("extra")
    blocks = json.loads(extra)["blocks"] if isinstance(extra, str) else (extra or {}).get("blocks")
    assert [block["type"] for block in blocks] == ["tool", "text"]
    assert blocks[0]["tool"] == "bash" and json.loads(blocks[0]["input"])["command"] == "touch x"


def test_a_command_the_person_declines_did_not_run(real_agent_chat, tmp_path, monkeypatch):  # noqa: F811
    refused = {"send": {"method": "item/completed", "params": {"item": {
        "type": "commandExecution", "id": "c1", "command": "/bin/zsh -lc 'touch x'", "cwd": "/w",
        "exitCode": -1, "status": "declined"}}}}
    own = [{"send": {"method": method, "params": {"item": {
        "type": "commandExecution", "id": "c2", "command": "curl x.test", "status": status}}}}
        for method, status in (("item/started", "inProgress"), ("item/completed", "declined"))]
    harness = real_agent_chat
    with _on_codex(harness, tmp_path, monkeypatch, [*TURN[:2], refused, *own, TURN[3]]):
        _chat(harness, permission_mode="ask")
        question = _pending_question(harness, kind="approval")
        _question_action(harness, "question_reject", question.id, reason="write y instead")
        reply = _completed(harness)
    assert [state for state in call_states_of(reply) if state is not None] == [
        {"state": "not_run", "reason": "declined", "note": "write y instead"},
        {"state": "not_run", "reason": "blocked"}]      # Codex refused it itself
    blocks = json.loads(reply["extra"])["blocks"]
    assert "you declined it" in blocks[0]["result"] and "Exit code" not in blocks[0]["result"]


def test_the_reply_lists_the_files_codex_changed(real_agent_chat, tmp_path, monkeypatch):  # noqa: F811
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "a.txt").write_bytes(b"one\n")
    bind_project(monkeypatch, folder)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr("openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
                        lambda *_a, **_k: {"workdir": str(folder)})
    change = {"run": [sys.executable, "-c", f"open({str(folder / 'a.txt')!r}, 'wb').write(b'one\\ntwo\\n')"]}
    with _on_codex(real_agent_chat, tmp_path, monkeypatch, [change]):
        _chat(real_agent_chat)
        reply = _completed(real_agent_chat)
    [node] = [node for node in real_agent_chat.sessions._open(real_agent_chat.session_id)[1].nodes_by_id.values()
              if node.id == reply["id"]]
    listed = node.metadata["turn_files"]
    assert [(Path(row["path"]).name, row["op"], row["added"], row["recoverability"]) for row in listed["files"]] == [
        ("a.txt", "modify", 1, "observed")]
