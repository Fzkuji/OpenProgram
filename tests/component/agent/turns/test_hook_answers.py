"""What a hook answers reaches the model: on a message, at a conversation's start, and after a tool."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from openprogram.host.cancellation import Cancelled
from openprogram.models.providers.shared import tool_attachments
from openprogram.models.providers.types import (
    AssistantMessage, EventDone, EventStart, Model, TextContent, ToolCall, Usage,
)
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.conversation import turn_runtime
from openprogram.runtime.conversation.turn_runtime import hook_context
from openprogram.runtime.events import get_event_bus
from openprogram.runtime.events.claude_hooks import CLAUDE_EVENTS
from openprogram.runtime.events.shell_hooks import reload_config_hooks
from openprogram.runtime.permissions.authority import local_owner_authority


def _message(content, reason="stop") -> AssistantMessage:
    return AssistantMessage(content=content, api="completion", provider="openai", model="stub",
                            stop_reason=reason, usage=Usage(input=5, output=2), timestamp=int(time.time() * 1000))


def _said(message) -> str:
    content = message.content
    text = content if isinstance(content, str) else "\n".join(getattr(part, "text", "") for part in content)
    attached = tool_attachments.record(getattr(message, "details", None))
    return f"{text}\n{attached['text']}" if attached else text


@pytest.fixture
def conversation(tmp_path: Path, monkeypatch):
    """Turns of the conversation ``s``; ``requests`` holds what each request sent, ``replies`` what it is answered."""
    store = SessionDB(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: store)
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda profile, override=None: Model(
        id="stub", name="stub", api="completion", provider="openai", base_url="https://api.openai.com/v1"))
    monkeypatch.setattr(turn_runtime, "_load_agent_profile", lambda agent_id: {"id": agent_id, "system_prompt": "x"})
    requests: list[list[str]] = []
    replies: list[AssistantMessage] = []

    async def stream(_model, context, _options):
        requests.append([_said(message) for message in context.messages])
        reply = replies.pop(0) if replies else _message([TextContent(text="done")])
        yield EventStart(partial=_message([]))
        yield EventDone(reason=reply.stop_reason, message=reply)

    run_loop = turn_runtime._run_loop_blocking
    monkeypatch.setattr(turn_runtime, "_run_loop_blocking", lambda **given: run_loop(**given, stream_fn=stream))
    store.create_session("s", "main")

    class Turns:
        pass

    turns = Turns()
    turns.requests, turns.replies, turns.store = requests, replies, store

    def send(text="go", *, cancel_event=None, **fields):
        return turn_runtime.process_user_turn(TurnRequest(
            session_id="s", user_text=text, agent_id="main", source="web", permission_mode="bypass",
            **{**local_owner_authority(), **fields}), cancel_event=cancel_event)
    turns.send = send
    yield turns
    reload_config_hooks(hooks_config={})


def _hook(code: str, **fields) -> dict:
    return {"command": sys.executable, "args": ["-c", code], "timeout": 30, **fields}


def _install(**hooks) -> None:
    reload_config_hooks(hooks_config={CLAUDE_EVENTS[name]: [entry] for name, entry in hooks.items()})


def test_a_turn_reads_the_hooks_of_its_project_before_they_are_asked(conversation, monkeypatch):
    seen: list[str] = []

    def install(session_id, *, bus=None):
        seen.append(session_id)
        _install(UserPromptSubmit=_hook("print('from the project')"))

    monkeypatch.setattr("openprogram.runtime.events.install_hooks_of_conversation", install)
    conversation.send("one")
    assert seen == ["s"] and "from the project" in conversation.requests[0][-1]


def test_what_the_hooks_print_goes_beside_the_message_and_stays_there(conversation):
    _install(SessionStart=_hook("import json,sys; print('house rules, ' + json.load(sys.stdin)['source'])"),
             UserPromptSubmit=_hook("import json,sys; print('asked: ' + json.load(sys.stdin)['prompt'])"))
    assert not conversation.send("one").failed
    [first] = conversation.requests
    assert "house rules, startup" in first[-1] and "asked: one" in first[-1] and "house rules" in first[-1].split("asked:")[0]

    conversation.send("two")
    second = conversation.requests[1]
    assert second[0] == first[0], "a later request sends the same bytes"
    assert "asked: two" in second[-1] and "house rules" not in second[-1], "the session's hooks are asked once"


def test_a_refused_message_reaches_no_model_now_or_later(conversation):
    _install(UserPromptSubmit=_hook(
        "import json,sys\nif 'hunter2' in json.load(sys.stdin)['prompt']: sys.stderr.write('a password'); sys.exit(2)"))
    result = conversation.send("use hunter2")
    assert not result.failed and "a password" in result.final_text and conversation.requests == []

    conversation.send("what now")
    [request] = conversation.requests
    assert "hunter2" not in "\n".join(request) and any("a password" in text for text in request)
    # The person still reads the message in the chat.
    assert any("hunter2" in str(row.get("content")) for row in conversation.store.get_messages("s"))


def test_a_turn_nobody_typed_asks_no_hook(conversation):
    _install(UserPromptSubmit=_hook("import sys; sys.exit(2)"))
    conversation.send(automation="reminder")
    assert len(conversation.requests) == 1


def test_a_stop_does_not_wait_for_a_slow_hook():
    entered, stop = threading.Event(), threading.Event()

    def slow(_event):
        entered.set()
        time.sleep(3)

    dispose = get_event_bus().subscribe_gate("turn.before", slow)
    threading.Timer(0.2, stop.set).start()
    began = time.monotonic()
    try:
        with pytest.raises(Cancelled):
            hook_context.ask_about_message(TurnRequest(
                session_id="s", user_text="go", agent_id="main", source="web", **local_owner_authority()), stop)
    finally:
        dispose()
    assert entered.is_set() and time.monotonic() - began < 2


def _reads(path: Path) -> AssistantMessage:
    return _message([ToolCall(id="c1", name="read", arguments={"file_path": str(path)})], "toolUse")


@pytest.mark.parametrize(("code", "expected", "missing"), [
    ("import sys; sys.stderr.write('run the linter'); sys.exit(2)", ["run the linter", "the text"], []),
    ("""print('{"decision": "block", "reason": "not formatted"}')""", ["not formatted", "the text"], []),
    ("""print('{"hookSpecificOutput": {"additionalContext": "generated file"}}')""", ["generated file", "the text"], []),
    ("""print('{"hookSpecificOutput": {"updatedToolOutput": "[redacted]"}}')""", ["[redacted]"], ["the text"]),
])
def test_what_a_hook_says_of_a_result_is_read_with_it(conversation, tmp_path, code, expected, missing):
    path = tmp_path / "note.txt"
    path.write_text("the text", encoding="utf-8")
    _install(PostToolUse=_hook(code, matcher="Read"))
    conversation.replies.append(_reads(path))
    conversation.send()
    read = conversation.requests[1][-1]
    assert all(text in read for text in expected) and not any(text in read for text in missing), read


def test_a_hook_for_failures_hears_of_a_failed_call_alone(conversation, tmp_path):
    _install(PostToolUse=_hook("import sys; sys.stderr.write('after success'); sys.exit(2)"),
             PostToolUseFailure=_hook("import json,sys; e = json.load(sys.stdin)['error']; "
                                      "sys.stderr.write('after failure' if e else 'no error'); sys.exit(2)"))
    conversation.replies.append(_reads(tmp_path / "missing.txt"))
    conversation.send()
    read = conversation.requests[1][-1]
    assert "after failure" in read and "after success" not in read


def test_a_hook_can_end_the_run_after_a_tool(conversation, tmp_path):
    path = tmp_path / "note.txt"
    path.write_text("the text", encoding="utf-8")
    _install(PostToolUse=_hook("""print('{"continue": false, "stopReason": "enough"}')"""))
    conversation.replies.append(_reads(path))
    conversation.send()
    assert len(conversation.requests) == 1
