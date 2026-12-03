"""A Chat Completions model's reasoning goes back with its history.

Thinking models on Chat Completions (DeepSeek, Kimi, GLM, vLLM) stream
reasoning in ``reasoning_content`` (or ``reasoning``) with no signature.
Each later request sends it back in the field it came in, inside the turn
and in every later turn, so the model keeps its plan across tool calls and
each request starts with the bytes of the one before it (as Pi, KimiCode
and Maka do; Exo drops it).
"""
from __future__ import annotations

import json

from openprogram.models.providers.adapters.openai_completions.openai_completions import (
    _build_messages,
    _reasoning_delta,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    Model,
    TextContent,
    ThinkingContent,
    ToolCall,
    UserMessage,
)
from openprogram.runtime.agent.turns import request as agent_turn_request  # noqa: F401
from tests.support.codex_turns import (  # noqa: F401  (fixtures)
    _model,
    _model_and_profile,
    _reply,
    _scripted_stream,
    _turn,
    lookup_tool,
    tmp_db,
)


def _thought(text: str, field: str = "reasoning_content") -> ThinkingContent:
    return ThinkingContent(thinking=text, reasoning_field=field)


def _wire(context: Context, model: Model | None = None) -> list[str]:
    from openprogram.models.providers.shared.transform_messages import transform_messages
    model = model or _model()
    messages = transform_messages(context.messages, model)
    built = _build_messages(Context(system_prompt=context.system_prompt, messages=messages), model)
    return [json.dumps(item, ensure_ascii=False, sort_keys=True) for item in built]


def test_reasoning_replays_inside_the_turn_and_in_later_turns(tmp_db, lookup_tool, monkeypatch):
    requests: list[Context] = []
    stream = _scripted_stream(requests, [
        _reply(_thought("Look up a first."),
               ToolCall(id="call_1", name="lookup", arguments={"key": "a"}), stop="toolUse"),
        _reply(_thought("Now the answer."), TextContent(text="a is 42")),
        _reply(_thought("Say thanks."), TextContent(text="you're welcome")),
        _reply(TextContent(text="bye")),
    ])
    _turn("look up a", stream, monkeypatch)
    _turn("thanks", stream, monkeypatch)
    _turn("bye", stream, monkeypatch)
    wire = [_wire(context) for context in requests]
    assert len(wire) == 4

    assert any('"reasoning_content": "Look up a first."' in item for item in wire[1])
    for earlier, later in zip(wire, wire[1:]):
        assert later[:len(earlier)] == earlier
    assert any('"reasoning_content": "Now the answer."' in item for item in wire[3])


def test_reasoning_goes_back_in_the_field_it_came_in():
    model = Model(id="m", name="m", api="openai-completions", provider="openrouter",
                  base_url="https://openrouter.ai/api/v1")
    reply = AssistantMessage(content=[_thought("plan", "reasoning"), TextContent(text="done")],
                             api="openai-completions", provider="openrouter", model="m", timestamp=1)
    built = _build_messages(Context(messages=[UserMessage(content="hi", timestamp=0), reply]), model)
    assert built[-1] == {"role": "assistant", "content": "done", "reasoning": "plan"}


def test_deepseek_gets_reasoning_content_on_every_assistant_message():
    model = Model(id="deepseek-v4", name="d", api="openai-completions", provider="deepseek",
                  base_url="https://api.deepseek.com", reasoning=True)
    reply = AssistantMessage(content=[TextContent(text="hello")], api="openai-completions",
                             provider="deepseek", model="deepseek-v4", timestamp=1)
    built = _build_messages(Context(messages=[UserMessage(content="hi", timestamp=0), reply]), model)
    assert built[-1]["reasoning_content"] == ""


def test_another_model_gets_the_reasoning_as_text_not_as_a_field():
    model = Model(id="other", name="o", api="openai-completions", provider="kimi",
                  base_url="https://example.invalid/v1")
    reply = AssistantMessage(content=[_thought("plan"), TextContent(text="done")],
                             api="openai-completions", provider="deepseek", model="deepseek-v4",
                             timestamp=1)
    wire = _wire(Context(messages=[UserMessage(content="hi", timestamp=0), reply]), model)
    assert not any("reasoning_content" in item for item in wire)


def test_a_streamed_delta_names_its_reasoning_field():
    class Delta:
        reasoning_content = None
        reasoning = "thinking"

    assert _reasoning_delta(Delta()) == ("reasoning", "thinking")
