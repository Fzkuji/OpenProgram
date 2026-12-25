"""The arguments of a tool call as a model wrote them: read, repaired where they can mean one
thing, and otherwise answered with what was written, while the tool does not run."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from openprogram.models.gateway import chat_completions, conversion, gemini, messages, ollama, responses
from openprogram.models.gateway.web_search import SearchCall
from openprogram.models.providers.request_hygiene.redaction import Vault, map_strings
from openprogram.models.providers.schema.validation import validate_tool_arguments
from openprogram.models.providers.shared.openai_responses import process_responses_stream
from openprogram.models.providers.streaming.cascade_executor import _extract_valid_tool_calls
from openprogram.models.providers.streams.event_stream import AssistantMessageEventStream, EventStream
from openprogram.models.providers.streams.tool_arguments import read_tool_arguments, repaired_arguments
from openprogram.models.providers.types import AgentTool, AgentToolResult, AssistantMessage, Model, TextContent, Tool, ToolCall
from openprogram.runtime.agent.loop.tool_dispatch import _execute_tool_calls
from openprogram.runtime.events import get_event_bus

ARGUMENTS = {"path": "a b.py", "content": 'print("hi")\n# C:\\new'}
WRITTEN = json.dumps(ARGUMENTS)
BROKEN = '{"path": "a.py", "content": "print("hi")"}'


@pytest.mark.parametrize("text", [
    WRITTEN,
    json.dumps(WRITTEN),                    # a string that holds the object
    json.dumps(json.dumps(WRITTEN)),
    json.dumps(WRITTEN)[1:-1],              # escaped once too often
    f"```json\n{WRITTEN}\n```", f"```{WRITTEN}```", json.dumps(f"```json\n{WRITTEN}\n```"),
    "{}" + WRITTEN, WRITTEN + WRITTEN,      # what some servers send before or after it
    WRITTEN + "}", WRITTEN[:-1],
])
def test_text_that_can_mean_one_object_is_that_object(text: str) -> None:
    read = read_tool_arguments(text)
    assert (read.arguments, read.unreadable) == (ARGUMENTS, None)


@pytest.mark.parametrize("text", [None, "", "  ", "{}", "null", "[]", '""'])
def test_a_call_without_arguments_has_none(text) -> None:
    assert read_tool_arguments(text) == ({}, None)


def test_a_line_break_in_a_string_is_that_line_break() -> None:
    assert read_tool_arguments('{"content": "one\n\ttwo"}').arguments == {"content": "one\n\ttwo"}


@pytest.mark.parametrize(("text", "said"), [
    (BROKEN, ["line 1, column 37", "expecting ',' delimiter", 'up to there:\n{"path": "a.py", "content": "print("\n',
              'from there:\nhi")"}']),
    ('{"command": "rm -rf build', ["no closing quote", '"rm -rf build', "split the work into several calls"]),
    ('{"timeout": 1', ["the text ends before the object is complete"]),  # 1, 10 or 100
    ('{"path": "a"}{"path": "b"}', ["a second JSON object begins here"]),
    ('"ls -la"', ["a JSON string, not an object"]), ("[1]", ["a JSON array, not an object"]),
    ("ls -la", ["You wrote:\nls -la"]),
    ('```json\n{"a": oops}\n```', ["line 2, column 7"]),
    ('{"a":' * 100_000, ["nested too deeply", "characters left out"]),
])
def test_what_cannot_be_read_is_told_with_its_place(text: str, said: list[str]) -> None:
    read = read_tool_arguments(text)
    assert read.arguments == {} and read.unreadable.text == text
    for part in said:
        assert part in read.unreadable.reading_error
    assert len(read.unreadable.reading_error) < 1200


KEY = "sk-ant-api03-" + "aB3xK9" * 8


@pytest.mark.parametrize(("text", "hidden"), [
    ('{"command": "curl -H \\"x-api-key: ' + KEY + '\\"" oops}', KEY[-12:]),
    # the shown part would begin or end inside the key
    ('{"a": "' + "x" * 5 + '" oops "' + "y" * 215 + " " + KEY + '"}', "sk-ant"),
    ('{"password": "hun"ter2!x", "b": 1}', "ter2"),
    ('{\\"db_password\\": \\"Summer"2024!\\", b}', "2024"),
    ('{"path": "id", "content": "-----BEGIN PRIVATE KEY-----\\nMIIEvQIBADANBgkqhk', "MIIE"),
])
def test_the_text_shows_no_secret(text: str, hidden: str) -> None:
    told = read_tool_arguments(text).unreadable.reading_error
    assert hidden not in told and "[secret removed]" in told


def test_a_placeholder_stays_in_what_the_model_is_told_and_becomes_the_value_for_an_agent() -> None:
    vault = Vault()
    vault.add("Summer2024!xyz")
    placeholder = vault.hide("Summer2024!xyz")
    call = ToolCall(id="c", name="bash", **read_tool_arguments(f'{{"command": "login {placeholder}" oops}}').fields())
    restored = map_strings(call, vault.restore)
    assert "Summer2024!xyz" in restored.unreadable.text
    assert placeholder in restored.unreadable.reading_error
    assert "Summer2024!xyz" not in restored.model_dump_json()  # nor is the text recorded


# The tool does not run


def _call(text: str = BROKEN, name: str = "note") -> ToolCall:
    return ToolCall(id="c", name=name, **read_tool_arguments(text).fields())


def _run(*calls: ToolCall, failures: dict | None = None, results: dict | None = None):
    ran: list = []

    async def execute(_id, args, *_rest):
        ran.append(args)
        return AgentToolResult(content=[TextContent(text="ok")], details={})

    # Every argument is optional, so the empty ones would pass the schema.
    tool = AgentTool(name="note", label="note", description="", execute=execute,
                     parameters={"type": "object", "properties": {"path": {"type": "string"}}})
    message = AssistantMessage(content=list(calls), api="x", provider="x", model="x", stop_reason="toolUse", timestamp=0)
    out = asyncio.run(_execute_tool_calls([tool], message, None, EventStream(), None,
                                          {} if failures is None else failures, failure_results=results))
    return ran, out["tool_results"]


def test_the_tool_does_not_run_and_the_model_reads_what_it_wrote() -> None:
    ran, (answer,) = _run(_call())
    assert ran == [] and answer.is_error
    assert 'hi")"}' in answer.content[0].text and "nothing was run" in answer.content[0].text


def test_a_placeholder_of_no_known_value_is_named_too() -> None:
    call = map_strings(_call('{"path": "[[SECRET_0badc0de]]" oops}'), Vault().restore)
    ran, (answer,) = _run(call)
    assert ran == [] and "Reading stopped" in answer.content[0].text
    assert "[[SECRET_0badc0de]] stands for no value" in answer.content[0].text


def test_no_hook_is_asked_about_arguments_nobody_could_read() -> None:
    asked: list = []

    async def gate(event):
        asked.append(event)
        return "a hook's reason"
    leave = get_event_bus().subscribe_gate("tool.before", gate)
    try:
        _ran, (refused, unread) = _run(_call("{}"), _call().model_copy(update={"id": "d"}))
    finally:
        leave()
    assert len(asked) == 1 and "a hook's reason" in refused.content[0].text
    assert "Reading stopped" in unread.content[0].text


def test_a_call_without_arguments_still_runs_after_unreadable_ones() -> None:
    failures: dict = {}
    results: dict = {}
    for _ in range(2):
        _run(_call(), failures=failures, results=results)
    ran, (answer,) = _run(_call(), failures=failures, results=results)
    assert ran == [] and "already failed 2 times" in answer.content[0].text
    ran, (answer,) = _run(_call("{}"), failures=failures, results=results)
    assert ran == [{}] and not answer.is_error


def test_checking_the_arguments_outside_the_loop_fails_too() -> None:
    with pytest.raises(ValueError, match="nothing was run"):
        validate_tool_arguments(Tool(name="note", description="", parameters={}), _call())


def test_a_draft_with_unreadable_arguments_is_no_answer() -> None:
    assert _extract_valid_tool_calls([_call()]) == []
    assert len(_extract_valid_tool_calls([_call("{}")])) == 1


# Responses events


def _responses(*events):
    async def items():
        for event in events:
            yield event

    async def run():
        model = Model(id="m", name="m", api="openai-responses", provider="openai", base_url="https://api.openai.com/v1")
        output = AssistantMessage.empty(model)
        await process_responses_stream(items(), output, AssistantMessageEventStream(), model)
        return AssistantMessage.model_validate(output.model_dump(exclude={"content"}) | {"content": [
            {k: v for k, v in block.items() if k != "partial_json"} if isinstance(block, dict) else block
            for block in output.content]})
    return asyncio.run(run()).content[0]


_ADDED = {"type": "response.output_item.added", "output_index": 0,
          "item": {"type": "function_call", "call_id": "c", "id": "fc_1", "name": "note", "arguments": ""}}
_DELTA = {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": BROKEN}
_DONE = {"type": "response.function_call_arguments.done", "output_index": 0, "arguments": BROKEN}
_ITEM = {"type": "response.output_item.done", "output_index": 0, "item": {**_ADDED["item"], "arguments": BROKEN}}
_END = {"type": "response.completed", "response": {"status": "completed"}}


@pytest.mark.parametrize("events", [
    (_ADDED, _DELTA, _DONE, _ITEM, _END), (_ADDED, _DELTA, _DONE, _END), (_ADDED, _DELTA, _END), (_ITEM, _END),
], ids=["whole", "no item", "deltas only", "item only"])
def test_a_responses_reply_says_that_its_arguments_were_not_read(events) -> None:
    call = _responses(*events)
    assert call.arguments == {} and "Reading stopped" in call.unreadable.reading_error


# The model gateway


@pytest.fixture
def reply():
    model = Model(id="m", name="m", api="openai-completions", provider="x", base_url="https://x.test")
    message = AssistantMessage(content=[_call()], api="x", provider="x", model="m", stop_reason="toolUse", timestamp=0)

    async def events():
        yield SimpleNamespace(type="toolcall_end", content_index=0, tool_call=message.content[0], partial=message)
        yield SimpleNamespace(type="done", message=message)

    return SimpleNamespace(model=model, message=message, events=events)


def _stream(chunks) -> str:
    async def read():
        return b"".join([chunk async for chunk in chunks]).decode()
    return asyncio.run(read())


def test_an_agent_whose_protocol_sends_text_gets_the_text(reply) -> None:
    body = chat_completions.completion_body(reply.model, reply.message)
    assert body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] == BROKEN
    assert json.dumps(BROKEN)[1:-1] in _stream(chat_completions.stream_events(reply, False))
    item = responses._call_item(reply.message.content[0], "fc_1", {}, model=reply.model)
    assert item["arguments"] == BROKEN


def test_an_agent_whose_protocol_sends_an_object_never_gets_empty_arguments(reply) -> None:
    call = messages.message_body(reply.model, reply.message)["content"][0]["input"]
    assert call["_raw"] == BROKEN and "Reading stopped" in call["_error"]
    streamed = next(json.loads(line[6:])["delta"]["partial_json"] for line in _stream(
        messages.stream_events(reply)).splitlines() if "input_json_delta" in line)
    assert json.loads(streamed) == call  # valid JSON: Anthropic's SDKs end the reply otherwise
    assert gemini._call_part(reply.model, reply.message.content[0])["functionCall"]["args"] == call
    assert ollama._calls(reply.message)[0]["function"]["arguments"] == call


def test_an_agents_own_history_is_read_the_same_way() -> None:
    assert conversion.json_arguments(json.dumps(WRITTEN)) == ARGUMENTS
    assert conversion.json_arguments(BROKEN) == {"_raw": BROKEN}
    assert conversion.json_arguments("[1]") == {"_value": [1]}
    assert repaired_arguments(BROKEN) is None


def test_the_gateways_own_web_search_answers_the_model(reply) -> None:
    answer, shown = asyncio.run(SearchCall._search(None, _call(name="web_search"), 1))
    assert answer.is_error and "Reading stopped" in answer.content[0].text and shown is None
