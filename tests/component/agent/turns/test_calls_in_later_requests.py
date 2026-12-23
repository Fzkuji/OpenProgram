"""What the requests after a turn hold of the calls its model made.

Every call goes out again as the model made it and as the model read it,
whatever ran: an ordinary tool, a Program called directly, through ``program``
or by code, one that was refused. What happened inside a call stays in it.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from openprogram import Agent, Runtime
from openprogram.models.providers.types import (
    AgentToolResult,
    AssistantMessage,
    EventDone,
    EventStart,
    ImageContent,
    Model,
    TextContent,
    ToolCall,
    Usage,
)
from openprogram.programs._host import runtime as registry
from openprogram.programs._host.runtime import function
from openprogram.programs.tools.code import ptc_execute as _ptc_execute  # noqa: F401 - registers the tool
from openprogram.programs.tools.runtime import program as _program  # noqa: F401 - registers the tool
from openprogram.runtime.agent import tool_execution
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.conversation import turn_runtime as turns
from openprogram.runtime.events import register_tool_gate
from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive
from openprogram.runtime.permissions import rule
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine

RAW = "SECRET-a"
CODE = "print((await tools.call('report', topic='a'))['text'])"
CALLS = {
    "direct": ("report", {"topic": "a"}),
    "program": ("program", {"program": "report", "args": {"topic": "a"}}),
    "code": ("ptc_execute", {"code": CODE, "timeout_s": 60}),
}


def _model(*_args, **_kwargs) -> Model:
    return Model(id="stub", name="stub", api="completion", provider="openai", base_url="https://invalid.test/v1",
                 input=["text", "image"])


def _message(*content) -> AssistantMessage:
    calls = any(isinstance(item, ToolCall) for item in content)
    return AssistantMessage(
        content=[TextContent(text=item) if isinstance(item, str) else item for item in content],
        api="completion", provider="openai", model="stub", usage=Usage(input=5, output=2),
        stop_reason="toolUse" if calls else "stop", timestamp=0)


def _answers(seen: list, *replies):
    """A model that answers ``replies`` in turn and keeps what each of its requests held in ``seen``."""
    left = list(replies)

    async def stream(_model, context, _options=None):
        seen.append([_held(message) for message in context.messages])
        reply = left.pop(0)
        yield EventStart(partial=reply)
        yield EventDone(reason=reply.stop_reason, message=reply)

    return stream


def _held(message) -> tuple:
    """A message as its role and parts, without what a request does not send."""
    content = message.content if isinstance(message.content, list) else [TextContent(text=message.content)]
    parts = [(part.id, part.name, part.arguments) if part.type == "toolCall"
             else (part.mime_type, part.data) if part.type == "image" else part.text for part in content]
    return message.role, getattr(message, "tool_call_id", None), getattr(message, "is_error", None), parts


class Chat:
    """A conversation whose model plays a script."""

    def __init__(self, db: SessionDB, monkeypatch: pytest.MonkeyPatch) -> None:
        self.db = db
        self._monkeypatch = monkeypatch
        self._run = turns._run_loop_blocking

    def turn(self, *replies) -> list[list[tuple]]:
        """One message of the user and what the model answers; returns what each request held."""
        seen: list[list[tuple]] = []
        stream = _answers(seen, *replies)
        self._monkeypatch.setattr(
            turns, "_run_loop_blocking", lambda **kwargs: self._run(**{**kwargs, "stream_fn": stream}))
        result = turns.process_user_turn(TurnRequest(
            session_id="c1", user_text="go on", agent_id="main", source="web", permission_mode="bypass",
            **local_owner_authority()))
        assert not result.failed, result.error
        return seen

    def call_and_go_on(self, name: str, arguments: dict) -> tuple[list[tuple], list[tuple]]:
        """Call one tool in a turn, then start the next; returns the last request of the first and that of the second."""
        first = self.turn(_message(ToolCall(id="c1", name=name, arguments=arguments)), _message("done"))
        return first[-1], self.turn(_message("ok"))[-1]

    def calls(self) -> list:
        """The conversation's records of code that ran."""
        return [node for node in self.db.get_nodes("c1")
                if node.is_code() and not node.name.startswith("context/")]


@pytest.fixture
def chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A chat whose Agent has the tools a test registers, ``program`` and ``ptc_execute``. Programs run in this process."""
    db = SessionDB(tmp_path / "sessions-git")
    for name in ("openprogram.runtime.context.session_database.default_db",
                 "openprogram.state.store.session.session_store.default_store", "openprogram.state.store.default_store"):
        monkeypatch.setattr(name, lambda: db)
    monkeypatch.setenv("OPENPROGRAM_IN_AGENTIC_SUBPROCESS", "1")
    monkeypatch.setattr(turns, "_resolve_model", _model)
    monkeypatch.setattr("openprogram.programs._exposed_set", lambda: None)
    monkeypatch.setattr(turns, "_load_agent_profile", lambda agent_id: {
        "id": agent_id, "system_prompt": "be brief", "tools": sorted(registry._registry)})
    saved = dict(registry._registry), {key: set(names) for key, names in registry._toolset_membership.items()}
    registry._registry.clear()
    registry._toolset_membership.clear()
    registry._registry.update({name: saved[0][name] for name in ("program", "ptc_execute")})
    tool_execution._cache.clear()
    db.create_session("c1", "main", title="t")
    yield Chat(db, monkeypatch)
    registry._registry.clear()
    registry._toolset_membership.clear()
    registry._registry.update(saved[0])
    registry._toolset_membership.update(saved[1])
    tool_execution._cache.clear()


class Reports(Agent):
    method_options = {"report": {"tool": True, "name": "report"}}

    def report(self, topic: str) -> str:
        """Report on a topic."""
        return f"SECRET-{topic}"


@pytest.fixture
def report(chat):
    """Register the Program ``report``."""
    reports = Reports()
    return reports.report


@pytest.fixture
def masked():
    engine = get_dlp_engine()
    engine.set_policy(DLPPolicy(enabled=True, mode="redact", custom_patterns=(("secret", r"SECRET-\w+"),)))
    yield
    engine.set_policy(DLPPolicy(mode="off"))


@pytest.fixture
def hidden():
    def hide(event) -> None:
        if event.payload["tool"] == "report":
            record_hook_directive(event, HookDirective(hook_name="test", suppress_output=True))

    remove = register_tool_gate(hide)
    yield
    remove()


@pytest.mark.parametrize("way", CALLS)
@pytest.mark.parametrize("how", ["as it is", "masked", "hidden"])
def test_a_call_goes_out_again_as_the_model_made_it_and_read_it(chat, report, request, way, how):
    """What masking or a hook took out of a Program's answer stays out, also when the Program keeps its own record."""
    if how != "as it is":
        request.getfixturevalue(how)
    during, later = chat.call_and_go_on(*CALLS[way])

    assert [part for message in during for part in message[3] if isinstance(part, tuple)] == [("c1", *CALLS[way])]
    assert later[:len(during)] == during
    assert [(role, parts) for role, _id, _error, parts in later[len(during):-1]] == [("assistant", ["done"])]
    assert (RAW in str(during), RAW in str(later)) == (how == "as it is",) * 2


@pytest.mark.parametrize("way", ["direct", "program"])
def test_a_refused_call_goes_out_again_with_its_refusal(chat, report, monkeypatch, way):
    monkeypatch.setattr(rule, "load_merged_rules", lambda *_a, **_k: PermissionRules(deny=["report"]))
    during, later = chat.call_and_go_on(*CALLS[way])

    (_role, _id, is_error, [text]) = during[-1]
    assert is_error and "your deny rule" in text
    assert later[:len(during)] == during


def test_a_program_keeps_one_record_of_its_call(chat, report):
    """With what it ran with and what it returned; what the model sent and read stands beside that."""
    chat.call_and_go_on(*CALLS["program"])

    [record] = chat.calls()
    assert (record.name, record.input, record.output) == ("report", {"topic": "a"}, RAW)
    assert record.metadata["tool_call_id"] == "c1"
    seen = record.metadata["model_call"]
    assert (seen["name"], json.loads(seen["input"]), seen["result"]) == (*CALLS["program"], RAW)


def test_what_a_program_did_inside_stays_out_of_later_requests(chat):
    class Scouts(Agent):
        method_options = {"scout": {"tool": True, "name": "scout"}}

        def scout(self, topic: str) -> str:
            """Scout a topic."""
            return f"scouted: {len(_ask('INSIDE ' + topic))}"

    scouts = Scouts()
    assert callable(scouts.scout)
    during, later = chat.call_and_go_on("scout", {"topic": "a"})

    assert later[:len(during)] == during
    assert "INSIDE" not in str(later)


def _ask(question: str, seen: list | None = None) -> str:
    """Ask an Agent made on the spot, as the body of a tool does."""
    runtime = Runtime(model="default", max_retries=1)
    runtime.api_model = _model()
    try:
        return str(Agent(runtime=runtime)(
            question, stream_fn=_answers([] if seen is None else seen, _message("INSIDE ANSWER"))))
    finally:
        runtime.close()


def test_a_tool_that_asks_an_agent_keeps_its_own_record_and_the_agent_a_conversation_of_its_own(chat):
    inside: list = []

    @function(name="lookup", description="Look something up.")
    def lookup(what: str) -> str:
        """Look something up."""
        return f"looked up: {len(_ask('what is ' + what, inside))}"

    during, later = chat.call_and_go_on("lookup", {"what": "a"})

    assert during[-1][3] == ["looked up: 13"]
    assert later[:len(during)] == during
    assert "INSIDE ANSWER" not in str(later)
    # The Agent read its own question, not the chat around it.
    [[asked]] = inside
    assert "what is a" in str(asked) and "go on" not in str(asked)
    of_the_call = [node for node in chat.calls() if node.metadata.get("tool_call_id") == "c1"]
    assert [(node.name, node.output) for node in of_the_call] == [("lookup", "looked up: 13")]
    within = [node for node in chat.calls() if node.metadata.get("within_tool_call_id") == "c1"]
    assert [node.output for node in within] == ["INSIDE ANSWER"]


def test_a_picture_alone_goes_out_again_as_a_picture_and_says_so_once_it_is_gone(chat, tmp_path):
    data = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"  # 1 x 1

    @function(name="look", description="Look at something.")
    def look() -> AgentToolResult:
        """Look at something."""
        return AgentToolResult(content=[ImageContent(data=data, mime_type="image/png")])

    during, later = chat.call_and_go_on("look", {})

    assert during[-1][3] == [("image/png", data)]
    assert later[:len(during)] == during
    [record] = chat.calls()
    assert data not in str(record.output)

    [kept] = [path for path in tmp_path.rglob("*") if path.is_file() and path.read_bytes() == base64.b64decode(data)]
    kept.unlink()
    assert chat.turn(_message("ok"))[-1][len(during) - 1][3] == ["[the media of this message is no longer kept]"]
