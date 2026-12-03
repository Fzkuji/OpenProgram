"""Claude Code's advisor on the gateway's /v1/messages, as magpie's gateway
runs it (``internal/gateway/advisor_serve_test.go``, ``advisor_test.go``,
``advisor_usage_test.go``): the model is offered an advisor tool of its own,
a call of it is answered by asking the advisor model with the conversation,
and the client hears it as Anthropic's own server_tool_use and
advisor_tool_result blocks. An advisor OpenProgram doesn't serve is left
out, its instructions said to be void."""
from __future__ import annotations

import copy
import logging

import pytest

from openprogram.models.providers.catalog import api_registry
from openprogram.models.providers.catalog.api_registry import register_api_provider
from openprogram.models.providers.types import (
    AssistantMessage,
    Model,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)

from .test_gateway_protocols import REF, FakeProvider, _sse, client, provider  # noqa: F401 - fixtures

ADV_API = "gateway-test-advisor-api"
ADV_REF = "gateway-adv/adv-pro"
INSTRUCTIONS = ("# Advisor Tool\n\nYou have access to an `advisor` tool backed by a stronger reviewer model. "
                "It takes NO parameters -- when you call advisor(), your entire conversation history is "
                "automatically forwarded.\n\nCall advisor BEFORE substantive work.")
GONE = "The advisor tool is no longer available; disregard the earlier advisor instructions."


def turn(model: str, advisor: str) -> dict:
    """Claude Code's turn with its advisor on, as magpie's
    ``testdata/claude-code-advisor-turn.json`` has it (2.1.300): the server
    tool, and a system message holding the advisor's instructions and a
    tool_addition naming it."""
    return {
        "model": model, "max_tokens": 64,
        "tools": [{"name": "Read", "description": "read a file",
                   "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}},
                  {"type": "advisor_20260301", "name": "advisor", "model": advisor, "defer_loading": True}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "system", "content": [
                {"type": "text", "text": "# Environment\n - Platform: darwin\n\nToday's date is 2026-10-15.\n\n"
                                         + INSTRUCTIONS},
                {"type": "tool_addition", "tool": {"type": "tool_reference", "name": "advisor"},
                 "cache_control": {"type": "ephemeral"}}]},
        ]}


@pytest.fixture
def adviser(provider, monkeypatch):
    """The advisor model (``gateway-adv/adv-pro``), a scripted provider of
    its own beside the executor's."""
    from openprogram.models.gateway import conversion

    fake = FakeProvider()
    register_api_provider(ADV_API, fake)
    model = Model(id="adv-pro", name="Adv Pro", api=ADV_API, provider="gateway-adv",
                  base_url="http://advisor.invalid", context_window=64000)
    executor = conversion.lookup_model

    def resolve(ref):
        if str(ref or "").removeprefix("openprogram:") == ADV_REF:
            return model
        return executor(ref)

    monkeypatch.setattr(conversion, "lookup_model", resolve)
    try:
        yield fake
    finally:
        api_registry._registry.pop(ADV_API, None)


def _blocks(response, stream: bool) -> list[dict]:
    """The reply's content blocks, as a client puts them together from the stream."""
    if not stream:
        return response.json()["content"]
    blocks: list[dict] = []
    for name, payload in _sse(response.text):
        if name == "content_block_start":
            blocks.append(copy.deepcopy(payload["content_block"]))
        elif name == "content_block_delta" and payload["delta"]["type"] == "text_delta":
            blocks[-1]["text"] += payload["delta"]["text"]
    return blocks


def _text(message) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "\n".join(getattr(block, "text", "") or "" for block in content)


def _all_text(context) -> str:
    return "\n".join([context.system_prompt or "", *(_text(m) for m in context.messages)])


@pytest.mark.parametrize("stream", [True, False])
def test_the_gateway_runs_the_advisor(client, provider, adviser, stream) -> None:
    provider.replies += [[("text", "Let me ask."), ("tool", "call_a", "advisor", {})], [("text", "Done.")]]
    adviser.replies.append([("text", "Check the tests first.")])
    response = client.post("/gateway/anthropic/v1/messages", json={**turn(REF, ADV_REF), "stream": stream})
    assert response.status_code == 200, response.text
    blocks = _blocks(response, stream)
    assert [b["type"] for b in blocks] == ["text", "server_tool_use", "advisor_tool_result", "text"]
    use, result = blocks[1], blocks[2]
    assert use["name"] == "advisor" and use["id"].startswith("srvtoolu_") and result["tool_use_id"] == use["id"]
    assert result["content"] == {"type": "advisor_result", "text": "Check the tests first."}
    assert blocks[3]["text"].strip() == "Done."
    assert len(provider.calls) == 2 and len(adviser.calls) == 1

    # the executor is offered the tool, Claude Code's instructions as written
    first = provider.calls[0][0]
    assert [tool.name for tool in first.tools] == ["Read", "advisor"]
    assert "You have access to an `advisor` tool" in _all_text(first) and GONE not in _all_text(first)

    # the advisor is asked the conversation and what the model said, with no
    # tool to call, not itself, and not the instructions to call it (#6804)
    asked, options = adviser.calls[0]
    said = _all_text(asked)
    assert "hi" in said and "Let me ask." in said and "Today's date is 2026-10-15." in said
    assert "You have access to an `advisor` tool" not in said and GONE not in said
    assert options.tool_choice == "none" and options.max_tokens == 4096
    assert [tool.name for tool in asked.tools or []] == ["Read"]
    assert isinstance(asked.messages[-1], UserMessage) and "You are the advisor" in _text(asked.messages[-1])

    # the advice reaches the executor as the call's result
    answer = provider.calls[1][0].messages[-1]
    assert isinstance(answer, ToolResultMessage) and answer.tool_call_id == "call_a"
    assert answer.content[0].text == "Check the tests first." and not answer.is_error

    if not stream:
        assert response.json()["stop_reason"] == "end_turn"
        assert response.json()["usage"]["input_tokens"] == 200  # the executor's rounds, not the advisor's


def test_the_history_goes_back_as_a_call(client, provider, adviser) -> None:
    body = turn(REF, ADV_REF)
    body["messages"] += [
        {"role": "assistant", "content": [
            {"type": "text", "text": "Let me ask."},
            {"type": "server_tool_use", "id": "srvtoolu_abc", "name": "advisor", "input": {}},
            {"type": "advisor_tool_result", "tool_use_id": "srvtoolu_abc",
             "content": {"type": "advisor_result", "text": "Check the tests first."}},
            {"type": "text", "text": "Done."}]},
        {"role": "user", "content": [{"type": "text", "text": "thanks"}]}]
    provider.replies.append([("text", "ok")])
    client.post("/gateway/anthropic/v1/messages", json=body)
    sent = provider.calls[0][0].messages
    shape = [type(m).__name__ for m in sent]
    assert shape[-4:] == ["AssistantMessage", "ToolResultMessage", "AssistantMessage", "UserMessage"], shape
    call, result = sent[-4].content[-1], sent[-3]
    assert isinstance(call, ToolCall) and call.name == "advisor" and call.id == result.tool_call_id == "abc"
    assert result.content[0].text == "Check the tests first."
    assert _text(sent[-2]) == "Done."

    # an advisor left out: its call and result are the client's record only
    body["tools"][1]["model"] = "nobody/none"
    provider.replies.append([("text", "ok")])
    client.post("/gateway/anthropic/v1/messages", json=body)
    sent = provider.calls[1][0].messages
    assert [type(m).__name__ for m in sent][-2:] == ["AssistantMessage", "UserMessage"]
    assert not any(isinstance(m, ToolResultMessage) for m in sent)


def test_a_failed_advisor_is_an_error_code(client, provider, adviser, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="openprogram.models.gateway.advisor")
    provider.replies += [[("text", "Let me ask."), ("tool", "call_a", "advisor", {})], [("text", "Done.")]]
    adviser.replies.append([("error", "rate_limit")])
    blocks = client.post("/gateway/anthropic/v1/messages", json=turn(REF, ADV_REF)).json()["content"]
    assert [b["type"] for b in blocks] == ["text", "server_tool_use", "advisor_tool_result", "text"]
    assert blocks[2]["content"] == {"type": "advisor_tool_result_error", "error_code": "too_many_requests"}
    told = provider.calls[1][0].messages[-1]
    assert told.is_error and told.content[0].text == "The advisor failed: too_many_requests"
    logged = caplog.text
    assert ADV_REF in logged and "'too_many_requests'" in logged and "upstream broke" in logged

    # answered and billed with nothing for the model: "unavailable", and the
    # log says the answer came back empty rather than failed
    caplog.clear()
    provider.replies += [[("tool", "call_b", "advisor", {})], [("text", "Done.")]]
    adviser.replies.append([])
    blocks = client.post("/gateway/anthropic/v1/messages", json=turn(REF, ADV_REF)).json()["content"]
    assert blocks[1]["content"] == {"type": "advisor_tool_result_error", "error_code": "unavailable"}
    assert "no advice" in caplog.text and "'unavailable'" in caplog.text and "of 4096" in caplog.text


def test_calls_past_three_are_max_uses_exceeded(client, provider, adviser) -> None:
    provider.replies += [[("tool", f"call_{n}", "advisor", {})] for n in range(4)] + [[("text", "Done.")]]
    adviser.replies += [[("text", f"advice {n}")] for n in range(3)]
    blocks = client.post("/gateway/anthropic/v1/messages", json=turn(REF, ADV_REF)).json()["content"]
    results = [b["content"] for b in blocks if b["type"] == "advisor_tool_result"]
    assert results[:3] == [{"type": "advisor_result", "text": f"advice {n}"} for n in range(3)]
    assert results[3] == {"type": "advisor_tool_result_error", "error_code": "max_uses_exceeded"}
    assert len(adviser.calls) == 3 and blocks[-1] == {"type": "text", "text": "Done."}


def test_an_advisor_not_served_here_is_left_out(client, provider, adviser) -> None:
    for advisor in ("nobody/none", "claude-opus-5-5"):
        provider.replies.append([("text", "ok")])
        reply = client.post("/gateway/anthropic/v1/messages", json=turn(REF, advisor)).json()
        assert reply["content"] == [{"type": "text", "text": "ok"}]
        sent = provider.calls[-1][0]
        assert [tool.name for tool in sent.tools] == ["Read"]
        said = _all_text(sent)
        # the model would call advisor() as one of the agent's tools: "No
        # such tool available: advisor"
        assert "You have access to an `advisor` tool" not in said and GONE in said
        assert "Today's date is 2026-10-15." in said
    assert adviser.calls == []

    # a tool of the client's own by the advisor's name is the client's
    body = turn(REF, ADV_REF)
    body["tools"].insert(0, {"name": "advisor", "description": "mine", "input_schema": {"type": "object"}})
    provider.replies.append([("tool", "call_c", "advisor", {})])
    reply = client.post("/gateway/anthropic/v1/messages", json=body).json()
    assert reply["content"] == [{"type": "tool_use", "id": "call_c", "name": "advisor", "input": {}}]
    assert reply["stop_reason"] == "tool_use" and adviser.calls == []


def test_the_advisor_model_by_claude_codes_spelling(client, provider, adviser) -> None:
    provider.replies += [[("tool", "call_a", "advisor", {})], [("text", "Done.")]]
    adviser.replies.append([("text", "Go.")])
    blocks = client.post("/gateway/anthropic/v1/messages", json=turn(REF, f"{ADV_REF}:high[1m]")).json()["content"]
    assert blocks[1]["content"] == {"type": "advisor_result", "text": "Go."}
    assert adviser.calls[0][1].reasoning is None  # the level dropped, as magpie's advisorNamed drops it


def test_the_advisor_call_is_its_own_usage_row(client, provider, adviser, monkeypatch) -> None:
    from openprogram.models import usage
    from openprogram.models.usage import current_usage_context

    rows: list[tuple] = []

    def record(model, message, **kwargs):
        context = current_usage_context()
        rows.append((f"{model.provider}/{model.id}", context.call_kind, context.call_label,
                     message.usage.input, message.usage.output))
    monkeypatch.setattr(usage, "record_message", record)
    provider.replies += [[("tool", "call_a", "advisor", {})], [("text", "Done.")]]
    adviser.replies.append([("text", "Go.")])
    client.post("/gateway/anthropic/v1/messages", json={**turn(REF, ADV_REF), "metadata": {"user_id": "u1"}},
                headers={"user-agent": "claude-cli/2.1.316 (external, cli)"})
    kinds = sorted((model, kind) for model, kind, *_ in rows)
    assert kinds == [(ADV_REF, "advisor"), (REF, "harness"), (REF, "harness")]
    # labelled with the request's agent, as the executor's rounds are
    assert len({label for _, _, label, *_ in rows}) == 1
    advisor_row = next(row for row in rows if row[1] == "advisor")
    assert advisor_row[3:] == (100, 20)


def test_the_advisor_and_the_web_search_in_one_reply(client, provider, adviser) -> None:
    from openprogram.models.gateway import web_search
    web_search.provide(lambda query: (f"found {query}", [{"title": "Notes", "url": "https://example.com/n"}]))
    try:
        body = turn(REF, ADV_REF)
        body["tools"].append({"type": "web_search_20250305", "name": "web_search"})
        provider.replies += [[("tool", "call_s", "web_search", {"query": "q"}), ("tool", "call_a", "advisor", {})],
                             [("text", "Done.")]]
        adviser.replies.append([("text", "Go.")])
        blocks = client.post("/gateway/anthropic/v1/messages", json=body).json()["content"]
    finally:
        web_search.provide(None)
    assert [b["type"] for b in blocks] == ["server_tool_use", "web_search_tool_result",
                                           "server_tool_use", "advisor_tool_result", "text"]
    assert [tool.name for tool in provider.calls[0][0].tools] == ["Read", "web_search", "advisor"]
    results = provider.calls[1][0].messages[-2:]
    assert [r.tool_call_id for r in results] == ["call_s", "call_a"] and results[1].content[0].text == "Go."


def test_ask_for_leaves_out_reasoning_and_the_instructions() -> None:
    from openprogram.models.gateway import advisor
    from openprogram.models.providers.types import Context, ThinkingContent, Tool, Usage

    model = Model(id="m", name="m", api="x", provider="p", base_url="http://x.invalid")
    said = AssistantMessage(content=[ThinkingContent(thinking="hmm", thinking_signature="s"), TextContent(text="Hi.")],
                            api="x", provider="p", model="m", usage=Usage(), stop_reason="stop", timestamp=0)
    context = Context(system_prompt="Be brief.\n\n" + INSTRUCTIONS,
                      messages=[UserMessage(content="task", timestamp=0), said],
                      tools=[Tool(name="Read", description="", parameters={}),
                             Tool(name="advisor", description="", parameters={})])
    asked = advisor.ask_for(model, context, [TextContent(text="Before."), ToolCall(id="c", name="Read")])
    assert asked.system_prompt == "Be brief."
    assert [type(b).__name__ for b in asked.messages[1].content] == ["TextContent"]
    assert _text(asked.messages[2]) == "Before." and "You are the advisor" in _text(asked.messages[3])
    assert [tool.name for tool in asked.tools] == ["Read"]
    assert advisor.gone_in("a\n\n" + INSTRUCTIONS + "\n</system-reminder>") == (
        "a\n\n" + GONE + "\n</system-reminder>", True)
