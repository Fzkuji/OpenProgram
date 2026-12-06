"""A search that loaded a tool announces the cache break its load makes,
whatever note the runtime put after its result (``streaming._note_tool_loaded``)."""
from __future__ import annotations

from types import SimpleNamespace

from openprogram.models.providers.types import TextContent, ToolResultMessage
from openprogram.runtime.agent.loop import streaming
from openprogram.runtime.agent.loop.message_context import RuntimeNote


def _search_result():
    definition = {"name": "image_analyze", "description": "d", "parameters": {"type": "object"}}
    return ToolResultMessage(tool_call_id="c1", tool_name="tool_search",
                             content=[TextContent(text="Loaded image_analyze")],
                             details={"loads": [{"name": "image_analyze", "definition": definition}]},
                             timestamp=0)


def test_the_load_is_announced_past_the_runtime_note(monkeypatch):
    announced = []
    monkeypatch.setattr("openprogram.models.usage.prefix_fingerprint.expect_break",
                        lambda session_id, cause, **_kw: announced.append((session_id, cause)))
    config = SimpleNamespace(session_id="s1", model=SimpleNamespace(provider="xai-subscription",
                                                                    api="openai-responses", id="grok-4.7"))
    note = RuntimeNote(content=[TextContent(text="[Runtime permission setting] bypass")], timestamp=0)
    streaming._note_tool_loaded(config, [_search_result(), note])
    assert announced == [("s1", "tool_loaded")]


def test_native_form_skips_tool_search_but_announces_guide_autoload(monkeypatch):
    announced = []
    monkeypatch.setattr("openprogram.models.usage.prefix_fingerprint.expect_break",
                        lambda session_id, cause, **_kw: announced.append((session_id, cause)))
    anthropic_model = SimpleNamespace(provider="anthropic", api="anthropic-messages", id="claude-fable-5-2")
    config = SimpleNamespace(session_id="s1", model=anthropic_model)

    definition = {"name": "worktree_create", "description": "d", "parameters": {"type": "object"}}
    guide_result = ToolResultMessage(
        tool_call_id="c2", tool_name="self_update",
        content=[TextContent(text="ok")],
        details={"loads": [{"name": "worktree_create", "definition": definition}]},
        timestamp=0,
    )
    guide_error = ToolResultMessage(
        tool_call_id="c3", tool_name="self_update",
        content=[TextContent(text="err")],
        details={"loads": [{"name": "worktree_create", "definition": definition}]},
        is_error=True,
        timestamp=0,
    )

    # Pure tool_search on a native-form model does not break the cached prefix.
    streaming._note_tool_loaded(config, [_search_result()])
    assert announced == []

    # Error results with loads never announce a break.
    streaming._note_tool_loaded(config, [guide_error])
    assert announced == []

    # Non-tool_search (guide autoload) result DOES break the cached prefix even
    # when native form is active (and even alongside a trailing tool_search).
    streaming._note_tool_loaded(config, [guide_result, _search_result()])
    assert announced == [("s1", "tool_loaded")]
