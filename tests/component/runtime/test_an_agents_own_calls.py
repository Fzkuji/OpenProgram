"""What an Agent called from Python keeps of its tool calls, and reads of them the next time it is called."""
from __future__ import annotations

import asyncio

import pytest

from openprogram import Agent, Context, Runtime
from openprogram.models.providers.types import (
    AssistantMessage, EventDone, EventStart, Model, TextContent, ToolCall, ToolResultMessage,
)
from openprogram.programs._host import runtime as registry
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.runtime import program as _program  # noqa: F401 - registers the tool
from openprogram.runtime.agent.scopes.state import tool_node_id
from openprogram.runtime.events import register_tool_gate
from openprogram.runtime.tool_calls.call import GuardedToolCall
from openprogram.state.store import SessionNodeWriter, _store
from openprogram.state.store.session.nodes import MODEL_CALL, ROLE_CODE, ROLE_LLM, Call, call_as_read
from openprogram.state.store.session.session_store import SessionStore


def _message(*content) -> AssistantMessage:
    calls = any(isinstance(item, ToolCall) for item in content)
    return AssistantMessage(
        content=[TextContent(text=item) if isinstance(item, str) else item for item in content],
        api="completion", provider="callable", model="fake", stop_reason="toolUse" if calls else "stop", timestamp=0)


def _answers(seen: list, *replies):
    left = list(replies)

    async def stream(_model, context, _options=None):
        seen.append(list(context.messages))
        reply = left.pop(0)
        yield EventStart(partial=reply)
        yield EventDone(reason=reply.stop_reason, message=reply)

    return stream


def _calls(request: list) -> list[tuple]:
    """Each call in a request, with the text of its result."""
    read = {message.tool_call_id: (message.is_error, "".join(part.text for part in message.content))
            for message in request if isinstance(message, ToolResultMessage)}
    return [(part.name, part.arguments, *read.pop(part.id)) for message in request
            if isinstance(message, AssistantMessage) for part in message.content if part.type == "toolCall"]


def _everything(request: list) -> str:
    return " ".join(str(message.content) for message in request)


@pytest.fixture
def runtime():
    value = Runtime(model="default", max_retries=1)
    value.api_model = Model(id="fake", name="fake", api="completion", provider="callable", base_url="")
    yield value
    value.close()


@pytest.fixture
def registered():
    """``measure``, and the tools a test registers itself, taken out again afterwards."""
    before = set(registry._registry)
    function(name="measure", description="Measure a topic.")(measure)
    yield
    for name in set(registry._registry) - before:
        registry.unregister(name)


class Conversation:
    """An Agent with a session of its own."""

    def __init__(self, tmp_path, runtime, tools: list) -> None:
        self.store = SessionStore(tmp_path / "sessions")
        self.store.create_session("s", "main")
        self.agent = Agent(tools=tools, runtime=runtime, context=Context.for_session(self.store, "s"))

    def say(self, *replies, text: str = "go") -> list[list]:
        seen: list[list] = []
        self.agent(text, stream_fn=_answers(seen, *replies))
        return seen

    def record(self, call_id: str = "c1"):
        [node] = [node for node in SessionNodeWriter(self.store, "s").load().nodes.values()
                  if node.metadata.get("tool_call_id") == call_id]
        return node


class Scouts(Agent):
    method_options = {"scout": {"tool": True, "name": "scout"}}

    def look(self, what: str) -> str:
        """Look at something."""
        return f"INSIDE {what}"

    def scout(self, topic: str) -> str:
        """Scout a topic."""
        return f"scouted {topic}, {len(self.look(topic))} letters"


def measure(topic: str) -> str:
    """Measure a topic."""
    return f"measured {topic}, {len(Scouts().look(topic))} letters"


@pytest.mark.parametrize("name, arguments, answer", [
    ("measure", {"topic": "a"}, "measured a, 8 letters"),
    ("scout", {"topic": "a"}, "scouted a, 8 letters"),
    ("program", {"program": "scout", "args": {"topic": "a"}}, "scouted a, 8 letters"),
], ids=["a tool that asks an Agent", "a Program", "a Program through program"])
def test_an_agent_reads_its_earlier_calls_as_it_read_them_then(tmp_path, runtime, registered, name, arguments, answer):
    """The call it made and its text. What happened inside is not part of it."""
    scouts = Scouts()
    assert callable(scouts.scout)
    conversation = Conversation(tmp_path, runtime, [name])
    during = conversation.say(_message(ToolCall(id="c1", name=name, arguments=arguments)), _message("done"))[-1]
    later = conversation.say(_message("ok"))[-1]

    assert _calls(during) == _calls(later) == [(name, arguments, False, answer)]
    assert "INSIDE" not in _everything(later)
    assert conversation.record().metadata["status"] == "completed"


def test_a_program_that_starts_while_its_call_is_put_on_record_keeps_what_the_model_sent(tmp_path, runtime):
    """The loop reads the conversation, finds no record and adds one; the Program's own came in between."""
    ids = {"parent_node_id": "reply", "tool_call_id": "c1", "occurrence_id": "c1"}
    sent = {"program": "scout", "args": {"topic": "a"}}
    own = Call(id=tool_node_id("reply", "c1"), role=ROLE_CODE, name="scout", input={"topic": "a"}, caller="reply",
               metadata={"status": "running", "tool_call_id": "c1", "tool_call_occurrence_id": "c1", MODEL_CALL: {}})

    class StartsMeanwhile(SessionNodeWriter):
        def load(self, **named):
            read = super().load(**named)
            self.append(own)
            return read

    store = SessionStore(tmp_path / "sessions")
    store.create_session("s", "main")
    writer = StartsMeanwhile(store, "s")
    writer.append(Call(id="reply", role=ROLE_LLM, output=""))
    token = _store.set(writer)
    try:
        assert runtime._ensure_nested_tool_node(**ids, tool_name="program", arguments=sent) == own.id
        runtime._finish_nested_tool_node(**ids, result="scouted a")
    finally:
        _store.reset(token)

    [record] = [node for node in SessionNodeWriter(store, "s").load().nodes.values() if node.id == own.id]
    assert record.name == "scout" and call_as_read(record) == ("program", sent, "scouted a")


def test_a_refused_call_keeps_its_refusal(tmp_path, runtime, registered):
    remove = register_tool_gate(lambda event: "not today")
    try:
        conversation = Conversation(tmp_path, runtime, ["measure"])
        during = conversation.say(
            _message(ToolCall(id="c1", name="measure", arguments={"topic": "a"})), _message("done"))[-1]
    finally:
        remove()
    later = conversation.say(_message("ok"))[-1]

    [(_name, _arguments, is_error, text)] = _calls(during)
    assert is_error and "not today" in text
    assert _calls(later) == _calls(during)
    record = conversation.record()
    assert (record.output, record.metadata["status"], record.metadata["outcome"]) == (text, "error", "not_started")


class Walled(Agent):
    """A Program whose model is told nothing of what came before it."""

    method_options = {"walled": {"tool": True, "name": "walled", "render_range": {"callers": 0}}}

    def walled(self, topic: str) -> str:
        """Look at the topic alone."""
        seen: list[list] = []
        answer = self._runtime.exec(f"about {topic}", tools=[], stream_fn=_answers(seen, _message("inside")))
        self._seen.extend(seen)
        return f"walled {answer}"


@pytest.mark.parametrize("first", ["the Program", "the loop"])
def test_a_program_declared_to_see_nothing_sees_nothing(tmp_path, runtime, registered, monkeypatch, first):
    """Whether the Program or the loop that called it was first to put the call on record."""
    if first == "the loop":
        admit = GuardedToolCall.admit

        async def late(call):
            for _ in range(50):
                await asyncio.sleep(0)
            return await admit(call)

        monkeypatch.setattr(GuardedToolCall, "admit", late)
    walled = Walled()
    walled._runtime, walled._seen = runtime, []
    assert callable(walled.walled)
    conversation = Conversation(tmp_path, runtime, ["walled"])
    during = conversation.say(_message(ToolCall(id="c1", name="walled", arguments={"topic": "a"})), _message("done"),
                              text="OUTSIDE")[-1]

    [inside] = walled._seen
    assert "about a" in _everything(inside) and "OUTSIDE" not in _everything(inside)
    assert _calls(during) == [("walled", {"topic": "a"}, False, "walled inside")]
