"""The kept wire form of a conversation equals the one made from nothing.

``shared.wire_history`` converts only the messages a request adds. Here
conversations change the way they do in use (``tests.support.histories``)
and after every change each adapter's body, built from what is kept, is
compared byte for byte with the body built with nothing kept. The rule is
also checked in its limit: a step converts what it added.
"""
from __future__ import annotations

import base64
import json
import tracemalloc

import pytest

from openprogram.models.providers.recording import capture
from openprogram.models.providers.recording.capture import CapturedRequest
from openprogram.models.providers.shared import media_budget, wire_history
from openprogram.models.providers.shared.list_values import CHECK_ENV, KeptLists, shared_start
from openprogram.models.providers.shared.message_history import MESSAGES, history, message_bytes
from openprogram.models.providers.types import (
    AssistantMessage, Context, Model, TextContent, Tool, ToolCall, ToolResultMessage, UserMessage,
)
from openprogram.models.usage.prefix_fingerprint import fingerprint
from tests.support.histories import Story

SEQUENCES, STEPS = 150, 14


def _model(api, provider, model_id, **fields):
    return Model(**{"id": model_id, "name": "m", "api": api, "provider": provider, "base_url": "https://x.test",
                    "input": ["text", "image"], "context_window": 1_000_000, "max_tokens": 32_000,
                    "reasoning": True, **fields})


def _anthropic(model, context):
    from openprogram.models.providers.adapters.anthropic import anthropic

    control = {"type": "ephemeral"}
    messages, sent = anthropic._request_messages(
        model, context, is_oauth=False, cache_control=control,
        references=anthropic._uses_references(model, context), compact=False)
    system = anthropic._build_system(sent, False, control)
    tools = anthropic._build_tools(sent, model=model)
    anthropic._cap_breakpoints(system, tools, messages)
    return {"system": system, "tools": tools, "messages": messages}


def _completions(model, context):
    from openprogram.models.providers.adapters.openai_completions import openai_completions

    return {"messages": openai_completions._request_messages(model, context)}


def _responses(model, context):
    from openprogram.models.providers.shared.openai_responses import convert_responses_messages

    return {"input": convert_responses_messages(model, context)}


def _codex(model, context):
    from openprogram.models.providers.shared.openai_responses import carried_tool_names, convert_responses_messages

    items = convert_responses_messages(model, context, include_system_prompt=False, native_tool_search=True)
    return {"input": items, "carried": sorted(carried_tool_names(items))}


def _google(model, context):
    from openprogram.models.providers.adapters.google.google import _build_contents

    return {"contents": _build_contents(context, model)}


def _gemini_cli(model, context):
    from openprogram.models.providers.shared.google import convert_messages

    return {"contents": convert_messages(model, context)}


def _bedrock(model, context):
    from openprogram.models.providers.adapters.amazon_bedrock.amazon_bedrock import _convert_messages_bedrock

    return {"messages": _convert_messages_bedrock(context, model, "short")}


WIRES = {
    "anthropic": (_anthropic, ("anthropic-messages", "anthropic", "claude-sonnet-4-5")),
    "completions": (_completions, ("openai-completions", "openai", "gpt-4.1")),
    "responses": (_responses, ("openai-responses", "openai", "gpt-5")),
    "codex": (_codex, ("openai-codex", "openai-codex", "gpt-5-codex")),
    "google": (_google, ("google-generative-ai", "google", "gemini-2.5-pro")),
    "gemini-subscription": (_gemini_cli, ("gemini-subscription", "google", "gemini-3-pro")),
    "bedrock": (_bedrock, ("bedrock-converse-stream", "amazon-bedrock", "anthropic.claude-sonnet-4-5-v1:0")),
}
TOOLS = [Tool(name="read", description="r", parameters={"type": "object"}),
         Tool(name="tool_search", description="s", parameters={"type": "object"})]


def _bytes(body) -> bytes:
    return json.dumps(body, ensure_ascii=False, default=lambda data: base64.b64encode(data).decode()).encode()


@pytest.fixture(autouse=True)
def _nothing_kept(monkeypatch):
    # The comparison is made here, on the whole body.
    monkeypatch.delenv(CHECK_ENV, raising=False)
    wire_history.forget()
    MESSAGES.clear()
    yield
    wire_history.forget()
    MESSAGES.clear()


def _from_nothing(build, model, context) -> bytes:
    """The body with nothing kept, leaving what is kept as it was."""
    kept = dict(wire_history._starts), wire_history._order.copy()
    wire_history._starts.clear()
    wire_history._order.clear()
    try:
        return _bytes(build(model, context))
    finally:
        wire_history._starts.clear()
        wire_history._order.clear()
        wire_history._starts.update(kept[0])
        wire_history._order.update(kept[1])


@pytest.mark.parametrize("wire", WIRES)
def test_the_kept_request_is_the_one_made_from_nothing(wire, monkeypatch):
    # Small bounds, so that images leave a request many times in one story.
    monkeypatch.setattr(media_budget, "IMAGE_BYTES_TRIGGER", 200)
    monkeypatch.setattr(media_budget, "IMAGE_BYTES_TARGET", 90)
    monkeypatch.setattr(media_budget, "IMAGE_COUNT_TRIGGER", 5)
    monkeypatch.setattr(media_budget, "IMAGE_COUNT_TARGET", 2)
    build, (api, provider, model_id) = WIRES[wire]
    model = _model(api, provider, model_id)
    text_only = model.model_copy(update={"id": "other-model", "input": ["text"]})
    kept_items = 0
    for seed in range(SEQUENCES):
        story = Story(seed, api=api, provider=provider, model=model_id)
        changes = []
        for _ in range(STEPS):
            changes.append(story.change())
            sent_to = text_only if story.random.random() < 0.1 else model
            context = Context(system_prompt="You help.", messages=story.messages, tools=TOOLS)
            body = build(sent_to, context)
            items = body.get("messages") or body.get("input") or body.get("contents")
            kept_items += len(getattr(items, "kept", None) or ())
            assert _bytes(body) == _from_nothing(build, sent_to, context), (seed, changes)
            # What an adapter does to the body it sends must not reach the kept items.
            assert _bytes(build(sent_to, context)) == _bytes(body), (seed, changes)
    # The comparison is only worth something while the requests are built from kept items.
    assert kept_items > SEQUENCES * STEPS


@pytest.mark.parametrize("wire", WIRES)
def test_one_conversion_of_the_whole_equals_its_segments(wire, monkeypatch):
    """``WireForm.whole`` does not cut the conversation at all."""
    monkeypatch.setenv(CHECK_ENV, "1")
    build, (api, provider, model_id) = WIRES[wire]
    model = _model(api, provider, model_id)
    for seed in range(1000, 1040):
        story = Story(seed, api=api, provider=provider, model=model_id)
        for _ in range(STEPS):
            story.change()
            build(model, Context(system_prompt="You help.", messages=story.messages, tools=TOOLS))


@pytest.mark.parametrize("wire", WIRES)
def test_a_step_converts_what_it_added(wire, monkeypatch):
    build, (api, provider, model_id) = WIRES[wire]
    model = _model(api, provider, model_id)
    story = Story(3, api=api, provider=provider, model=model_id).grow(1200)
    build(model, Context(messages=story.messages, tools=TOOLS))
    converted = []
    transform = wire_history._prepare
    monkeypatch.setattr(wire_history, "_prepare", lambda messages, segment, form: (
        converted.append(segment.stop - segment.start + len(segment.late)), transform(messages, segment, form))[1])
    for _ in range(5):
        before = len(story.messages)
        story._step()
        converted.clear()
        build(model, Context(messages=story.messages, tools=TOOLS))
        # The step itself, and the segment before it, which was still open.
        assert sum(converted) <= len(story.messages) - before + 12


CAPTURED_AS = {"anthropic": capture.ANTHROPIC, "completions": capture.COMPLETIONS, "responses": capture.RESPONSES,
               "codex": capture.RESPONSES, "google": capture.GOOGLE, "gemini-subscription": capture.GOOGLE,
               "bedrock": capture.BEDROCK}


@pytest.mark.parametrize("wire", WIRES)
def test_what_is_read_of_a_kept_body_is_what_its_plain_body_says(wire):
    """The prefix check reads the kept items themselves; a copy of the whole
    body, as the wire has it, gives the same units, texts and settings."""
    build, (api, provider, model_id) = WIRES[wire]
    model = _model(api, provider, model_id)

    def captured(body):
        return CapturedRequest(wire=CAPTURED_AS[wire], provider=provider, api=api, model_id=model_id, body=body)

    for seed in range(40):
        story = Story(seed, api=api, provider=provider, model=model_id)
        for _ in range(STEPS):
            story.change()
            body = build(model, Context(system_prompt="You help.", messages=story.messages, tools=TOOLS))
            if wire == "gemini-subscription":
                body = {"model": model_id, "request": body}
            kept, plain = captured(capture._shared_body(body, CAPTURED_AS[wire])), captured(capture.wire_body(body))
            assert json.dumps(kept.body, default=capture._plain) == json.dumps(plain.body)
            assert [(u.digest, u.label, u.text) for u in kept.units()] == [
                (u.digest, u.label, u.text) for u in plain.units()]
            assert kept.settings() == plain.settings()
            assert fingerprint(kept) == fingerprint(plain)


def test_a_reused_call_id_is_answered_in_the_form_of_its_own_call():
    """A server that numbers the calls of every reply from zero gives a tool
    search and a later read one id: each result answers its own call."""
    model = _model("openai-codex", "openai-codex", "gpt-5-codex")
    told = {"name": "alpha", "definition": {"name": "alpha", "description": "d", "parameters": {"type": "object"}}}

    def step(name, details=None):
        return [AssistantMessage(content=[ToolCall(id="call_0", name=name, arguments={"q": name})],
                                 api=model.api, provider=model.provider, model=model.id, timestamp=1),
                ToolResultMessage(tool_call_id="call_0", tool_name=name, content=[TextContent(text=name)],
                                  details=details, timestamp=1)]

    from openprogram.models.providers.shared.openai_responses import convert_responses_messages
    items = convert_responses_messages(
        model, Context(messages=[UserMessage(content="go", timestamp=1),
                                 *step("tool_search", {"loads": [told]}), *step("read")], tools=TOOLS),
        include_system_prompt=False, native_tool_search=True)
    assert [item["type"] for item in items if item.get("type") not in (None, "message")] == [
        "tool_search_call", "tool_search_output", "function_call", "function_call_output"]


@pytest.mark.parametrize("wire", WIRES)
def test_a_late_result_finds_its_call_though_another_branch_used_the_id(wire):
    """The kept replies a branch does not hold say nothing about its calls."""
    build, (api, provider, model_id) = WIRES[wire]
    model = _model(api, provider, model_id)

    def step(call_id, said):
        return [AssistantMessage(content=[ToolCall(id=call_id, name="read", arguments={"q": said})],
                                 api=api, provider=provider, model=model_id, timestamp=1), result(call_id, said)]

    def result(call_id, said):
        return ToolResultMessage(tool_call_id=call_id, tool_name="read", content=[TextContent(text=said)], timestamp=1)

    shared = [UserMessage(content="go", timestamp=1), *step("c0", "one"), *step("c1", "two")]
    build(model, Context(messages=[*shared, *step("c0", "three"), *step("c2", "four")], tools=TOOLS))
    context = Context(messages=[*shared, UserMessage(content="instead", timestamp=1), result("c0", "again")],
                      tools=TOOLS)
    assert _bytes(build(model, context)) == _from_nothing(build, model, context)


def test_two_branches_of_one_conversation_are_both_kept():
    build, (api, provider, model_id) = WIRES["anthropic"]
    model = _model(api, provider, model_id)
    story = Story(5, api=api, provider=provider, model=model_id).grow(200)
    one = story.messages
    other = [*one[:120], UserMessage(content=[TextContent(text="instead")], timestamp=1)]
    for _ in range(3):
        for branch in (one, other):
            items = build(model, Context(messages=branch, tools=TOOLS))["messages"]
            assert len(items.kept) > len(branch) // 4


def test_the_kept_lists_stay_within_their_bounds():
    lists = KeptLists(message_bytes, max_bytes=100_000, max_lists=40)
    for number in range(100):
        story = Story(number, images=False).grow(60)
        for _ in range(3):
            story._step()
            lists.view(story.messages)
    assert len(lists) <= 40
    assert lists.held <= 100_000


def test_what_a_kept_message_takes_is_counted_whole():
    """Short tool steps are mostly objects: a limit on their text alone would
    let many long conversations take gigabytes."""
    build, (api, provider, model_id) = WIRES["codex"]
    model = _model(api, provider, model_id)
    from openprogram.runtime.context import request_history

    def keep(count):
        story = Story(1, images=False, api=api, provider=provider, model=model_id).grow(count)
        request_history.history_tokens(story.messages)
        body = build(model, Context(messages=story.messages, tools=TOOLS))
        fingerprint(CapturedRequest(wire=capture.RESPONSES, provider=provider, api=api, model_id=model_id,
                                    body={"input": body["input"]}))
    keep(20)  # what a first request loads
    wire_history.forget()
    MESSAGES.clear()
    tracemalloc.start()
    try:
        keep(2000)
        taken = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert taken < 1.5 * MESSAGES.held and MESSAGES.held < 1.5 * taken, (taken, MESSAGES.held)
    assert wire_history.held_bytes() >= 0.95 * MESSAGES.held


def test_a_value_changed_in_place_is_found(monkeypatch):
    monkeypatch.setenv(CHECK_ENV, "1")
    story = Story(7, images=False).grow(20)
    history(story.messages).total(message_bytes)
    story.messages[0].content = "something longer than it was before"
    with pytest.raises(AssertionError, match="altered in place"):
        history(story.messages).total(message_bytes)


def test_shared_start_compares_objects_not_values():
    one, other = UserMessage(content="a", timestamp=1), UserMessage(content="a", timestamp=1)
    assert one == other
    assert shared_start([one, one], [one, other]) == 1
