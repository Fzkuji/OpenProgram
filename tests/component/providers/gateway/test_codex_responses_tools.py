"""Codex's hosted tools, compactions, structured replies and side calls on
the gateway's /v1/responses, as magpie's gateway carries them
(``internal/gateway/responses.go``, ``toolsearch.go``, ``native_compaction.go``,
``codex_titles.go``, ``codex_follow.go``)."""
from __future__ import annotations

import json

import pytest

from openprogram.models.gateway import compact, responses
from openprogram.models.gateway.conversion import GatewayError
from openprogram.models.providers.types import Model, ThinkingContent

from .test_gateway_protocols import REF, _sse, client, provider  # noqa: F401 - fixtures

USER = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]}
NAMESPACE = {"type": "namespace", "name": "mcp__github", "description": "GitHub", "tools": [
    {"type": "function", "name": "get_issue", "description": "Read an issue",
     "parameters": {"type": "object", "properties": {"n": {"type": "integer", "encrypted": True}}}}]}
SEARCH = {"type": "tool_search", "execution": "client", "description": "Find tools",
          "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}


def _done(events):
    return [payload["item"] for name, payload in events if name == "response.output_item.done"]


def test_namespaced_tools_are_offered_flat_and_called_back_in_their_namespace(client, provider) -> None:
    provider.replies.append([("tool", "call_1", "mcp__github__get_issue", {"n": 7})])
    events = _sse(client.post("/gateway/openai/v1/responses", json={
        "model": REF, "stream": True, "tools": [NAMESPACE], "input": [USER]}).text)
    context, _ = provider.calls[0]
    [tool] = context.tools
    assert tool.name == "mcp__github__get_issue"
    assert tool.parameters == {"type": "object", "properties": {"n": {"type": "integer"}}}  # unsealed
    [item] = _done(events)
    assert item["type"] == "function_call" and item["name"] == "get_issue" and item["namespace"] == "mcp__github"
    assert item["encrypted_function_args"] == [] and item["id"].startswith("fc_")

    # Codex sends it back by its namespace: the model sees its flat name again.
    provider.replies.append([("text", "ok")])
    client.post("/gateway/openai/v1/responses", json={"model": REF, "tools": [NAMESPACE], "input": [
        USER, item, {"type": "function_call_output", "call_id": "call_1", "output": "open"}]})
    _, assistant, result = provider.calls[1][0].messages
    assert assistant.content[0].name == "mcp__github__get_issue" and result.tool_name == "mcp__github__get_issue"


def test_a_long_flat_name_is_cut_with_a_hash() -> None:
    name = responses.flat_name("n" * 40, "t" * 40)
    assert len(name) == 64 and name != responses.flat_name("n" * 40, "t" * 41)


def test_tool_search_runs_in_codex_and_what_it_found_is_offered(client, provider) -> None:
    provider.replies.append([("tool", "call_s", "tool_search", {"query": "issues"})])
    events = _sse(client.post("/gateway/openai/v1/responses", json={
        "model": REF, "stream": True, "tools": [SEARCH], "input": [USER]}).text)
    assert [t.name for t in provider.calls[0][0].tools] == ["tool_search"]
    [call] = _done(events)
    assert call["type"] == "tool_search_call" and call["execution"] == "client"
    assert call["arguments"] == {"query": "issues"} and call["id"].startswith("tsc_") and "name" not in call

    provider.replies.append([("text", "ok")])
    client.post("/gateway/openai/v1/responses", json={"model": REF, "tools": [SEARCH], "input": [
        USER, call, {"type": "tool_search_output", "call_id": "call_s", "tools": [NAMESPACE]}]})
    context = provider.calls[1][0]
    assert [t.name for t in context.tools] == ["tool_search", "mcp__github__get_issue"]
    _, assistant, result = context.messages
    assert assistant.content[0].name == "tool_search" and assistant.content[0].arguments == {"query": "issues"}
    assert result.content[0].text == "These tools are now available to call: mcp__github__get_issue"


def test_a_custom_tool_in_a_namespace_goes_back_as_its_custom_call(client, provider) -> None:
    provider.replies.append([("tool", "call_x", "code__exec", {"input": "print(1)"})])
    events = _sse(client.post("/gateway/openai/v1/responses", json={
        "model": REF, "stream": True, "input": [USER],
        "tools": [{"type": "namespace", "name": "code", "tools": [{"type": "custom", "name": "exec"}]}]}).text)
    [item] = _done(events)
    assert (item["type"], item["name"], item["namespace"], item["input"]) == ("custom_tool_call", "exec", "code", "print(1)")
    assert item["id"].startswith("ctc_")


def test_allowed_tools_keeps_only_those_named(client, provider) -> None:
    provider.replies.append([("text", "ok")])
    client.post("/gateway/openai/v1/responses", json={
        "model": REF, "input": [USER], "tools": [NAMESPACE, {"type": "function", "name": "shell"}],
        "tool_choice": {"type": "allowed_tools", "mode": "auto", "tools": [
            {"type": "function", "namespace": "mcp__github", "name": "get_issue"}]}})
    context, options = provider.calls[0]
    assert [t.name for t in context.tools] == ["mcp__github__get_issue"] and options.tool_choice == "auto"


def test_web_search_is_answered_by_openprograms_search_as_web_search_calls(client, provider) -> None:
    from openprogram.models.gateway import web_search
    web_search.provide(lambda query: (f"1. Notes - https://example.com ({query})",
                                      [{"title": "Notes", "url": "https://example.com"}]))
    try:
        provider.replies += [[("tool", "call_w", "web_search", {"query": "codex 0.172"})], [("text", "Shipped.")]]
        events = _sse(client.post("/gateway/openai/v1/responses", json={
            "model": REF, "stream": True, "tools": [{"type": "web_search"}], "input": [USER]}).text)
    finally:
        web_search.provide(None)
    items = _done(events)
    assert [i["type"] for i in items] == ["web_search_call", "message"]
    assert items[0]["action"] == {"type": "search", "query": "codex 0.172", "queries": ["codex 0.172"],
                                  "sources": [{"type": "url", "url": "https://example.com"}]}
    assert "response.web_search_call.completed" in [name for name, _ in events]
    # the second round read what the search found
    assert "Notes" in provider.calls[1][0].messages[-1].content[0].text


def test_a_compaction_goes_only_to_the_provider_that_sealed_it(client, provider, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(compact, "_store", lambda: tmp_path / "compactions.json")
    item = {"type": "compaction", "id": "cmp_1", "encrypted_content": "gAAAAsealed"}
    refused = client.post("/gateway/openai/v1/responses", json={"model": REF, "input": [USER, item]})
    assert refused.status_code == 400 and "compacted" in refused.json()["error"]["message"]

    sealer = Model(id="gpt-test", name="GPT", api="openai-responses", provider="openai", base_url="")
    other = Model(id="gpt-test", name="GPT", api="openai-responses", provider="relay", base_url="")
    compact.remember({"output": [item]}, sealer)
    assert compact.sealer_of("gAAAAsealed") == "openai/gpt-test"
    block = responses._compaction(sealer, item)
    assert isinstance(block, ThinkingContent)
    assert json.loads(block.thinking_signature) == {"type": "compaction", "encrypted_content": "gAAAAsealed"}
    with pytest.raises(GatewayError, match="openai/gpt-test"):
        responses._compaction(other, item)


def test_a_json_schema_reply_is_asked_in_the_prompt_and_cut_to_its_json(client, provider) -> None:
    provider.replies.append([("text", 'Here it is:\n```json\n{"title": "Fix the build"}\n```')])
    schema = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
    events = _sse(client.post("/gateway/openai/v1/responses", json={
        "model": REF, "stream": True, "input": [USER],
        "text": {"format": {"type": "json_schema", "name": "title", "schema": schema}}}).text)
    context, options = provider.calls[0]
    assert "JSON Schema" in context.system_prompt and options.response_format is None
    deltas = [p["delta"] for name, p in events if name == "response.output_text.delta"]
    assert deltas == ['{"title": "Fix the build"}']
    assert _done(events)[0]["content"][0]["text"] == '{"title": "Fix the build"}'


def test_codex_side_calls_on_its_own_models_follow_the_conversation(client, provider, monkeypatch) -> None:
    monkeypatch.setattr(responses, "_config_model", lambda: "")
    monkeypatch.setattr(responses, "_leads", {})
    monkeypatch.setattr(responses, "_last_lead", [])
    lost = client.post("/gateway/openai/v1/responses", json={"model": "codex-auto-review", "input": "hi"})
    assert lost.status_code == 404

    provider.replies += [[("text", "turn")], [("text", "reviewed")]]
    client.post("/gateway/openai/v1/responses", json={"model": REF, "prompt_cache_key": "thread-9",
                                                      "tools": [{"type": "function", "name": "shell"}],
                                                      "input": [USER]})
    side = client.post("/gateway/openai/v1/responses", json={"model": "codex-auto-review",
                                                            "prompt_cache_key": "thread-9", "input": "review"})
    assert side.status_code == 200 and side.json()["model"] == REF


def test_spawn_agent_names_every_enabled_model(monkeypatch) -> None:
    from openprogram.models.gateway import conversion
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-v4", "name": "DeepSeek V4"}, {"id": "openai/gpt-test", "name": "GPT"}])
    description = responses._spawn_models("Spawn.\nAvailable model overrides:\n- `openai/gpt-test`: GPT")
    assert description.endswith(f"{responses.SPAWN_MORE}\n- `deepseek/deepseek-v4`: DeepSeek V4")
    assert responses._spawn_models(description) == description
