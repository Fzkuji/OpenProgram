"""Wave 3B unit tests: prompt-cache stability, micro-compaction checkpoints, and catalog context window."""
from __future__ import annotations

import asyncio
import base64

from openprogram.models.providers.catalog.models import ENABLED_MODELS
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    ImageContent,
    Model,
    SimpleStreamOptions,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from openprogram.runtime.context.compaction.request import RequestCompactor
from openprogram.runtime.context.prompt_assembly import components
from openprogram.runtime.context.prompt_assembly.turn_context import (
    MOVABLE_SECTIONS,
    _summarised_since,
    kept_sections,
)
from openprogram.runtime.context.session_dag.render import render_dag_messages
from openprogram.runtime.context.token_accounting.tokens import (
    _DEFAULT_WINDOW,
    known_context_window,
    real_context_window,
)
from openprogram.state.store.session.files import media
from openprogram.state.store.session.nodes import Call, Graph, ROLE_USER
from openprogram.state.store.session.session_store import SessionStore


def test_render_dag_messages_pinned_media_keeps_prefix_stable(tmp_path):
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 32).decode()
    first = media.records_for_attachments(tmp_path, [{"type": "image", "data": png, "media_type": "image/png"}], 1)
    second = media.records_for_attachments(tmp_path, [{"type": "image", "data": png, "media_type": "image/png"}], 1)
    graph = Graph()
    old = graph.add(Call(role=ROLE_USER, output="first", metadata={"media": first}))
    new = graph.add(Call(role=ROLE_USER, output="second", metadata={"media": second}))
    pinned = render_dag_messages(graph, [old.id, new.id], str(tmp_path), pinned_media_ids=[old.id])
    assert [type(b) for b in pinned[0].content] == [TextContent, ImageContent]
    assert [type(b) for b in pinned[1].content] == [TextContent, ImageContent]


def test_tool_sections_sorted_and_chat_surface_movable(tmp_path):
    assert "chat_surface" in MOVABLE_SECTIONS
    store = SessionStore(tmp_path / "projects")
    try:
        store.create_session("s1", "main")
        store.append_message("s1", {"id": "n1", "role": "user", "content": "hi", "predecessor": None, "timestamp": 1.0})
        store.append_message("s1", {
            "id": "sp1", "role": "assistant", "content": "sys1", "predecessor": "n1", "timestamp": 2.0,
            "metadata": {"system_prompt": True, "sections": [{"name": "base", "chars": 4}, {"name": "chat_surface", "chars": 3}]},
        })
        assert not _summarised_since(store, "s1", next(n for n in store.get_nodes("s1") if n.id == "sp1"), head_id="sp1")
    finally:
        store.close()

    # Registration order of tool sections does not affect assembled capabilities order
    saved = dict(components._TOOL_SECTIONS)
    try:
        components._TOOL_SECTIONS.clear()
        components.register_tool_section("zeta", lambda: "ZETA")
        components.register_tool_section("alpha", lambda: "ALPHA")
        t1 = type("T", (), {"name": "zeta"})()
        t2 = type("T", (), {"name": "alpha"})()
        tok_tools = components._tools_var.set([t1, t2])
        tok_beside = components._catalog_beside_var.set(False)
        try:
            rendered = components._build_tool_sections(None)
        finally:
            components._catalog_beside_var.reset(tok_beside)
            components._tools_var.reset(tok_tools)
        assert rendered == "ALPHA\n\nZETA"
    finally:
        components._TOOL_SECTIONS.clear()
        components._TOOL_SECTIONS.update(saved)


def test_request_compactor_memoizes_micro_compaction_prefix():
    model = Model(
        id="compact-micro", name="fixture", api="openai-completions", provider="openai",
        base_url="https://example.invalid", context_window=2000, max_tokens=256,
    )
    compactor = RequestCompactor()
    u0 = UserMessage(content="turn 0 " * 5, timestamp=1)
    a0 = AssistantMessage(
        content=[ToolCall(id="t1", name="read", arguments={"path": "a.py"})],
        api="openai-completions", provider="openai", model="compact-micro", timestamp=2,
    )
    r0 = ToolResultMessage(
        tool_call_id="t1", tool_name="read",
        content=[TextContent(text="line " * 3000)], timestamp=3,
    )
    u1 = UserMessage(content="now summarize cleanly", timestamp=4)
    a1 = AssistantMessage(
        content=[ToolCall(id="t2", name="read", arguments={"path": "b.py"})],
        api="openai-completions", provider="openai", model="compact-micro", timestamp=5,
    )
    r1 = ToolResultMessage(
        tool_call_id="t2", tool_name="read",
        content=[TextContent(text="short result")], timestamp=6,
    )

    first_msgs = [u0, a0, r0, u1]
    second_msgs = [u0, a0, r0, u1, a1, r1]
    out1 = asyncio.run(compactor.prepare(Context(messages=first_msgs), model, SimpleStreamOptions(max_tokens=256)))
    assert compactor._checkpoint is not None
    out2 = asyncio.run(compactor.prepare(Context(messages=second_msgs), model, SimpleStreamOptions(max_tokens=256)))
    d1 = [m.model_dump_json() for m in out1.messages]
    d2 = [m.model_dump_json() for m in out2.messages]
    assert d2[:len(d1)] == d1
    assert isinstance(kept_sections, object)


def test_known_context_window_supports_dicts_and_catalog_lookup(monkeypatch):
    sample = Model(
        id="gpt-custom-catalog", name="catalog", api="openai-completions",
        provider="openai", base_url="https://example.invalid",
        context_window=200_000, max_tokens=8192,
    )
    monkeypatch.setitem(ENABLED_MODELS, "openai/gpt-custom-catalog", sample)
    assert known_context_window({"context_window": 262144}) == 262144
    assert known_context_window({"provider": sample.provider, "id": sample.id, "max_tokens": 4096}) == 200_000
    stripped = sample.model_copy(update={"context_window": 0, "max_tokens": 4096})
    assert known_context_window(stripped) == 200_000
    unknown = Model(id="nonexistent-xyz", name="x", api="openai-completions", provider="custom", base_url="https://x", max_tokens=4096, context_window=0)
    assert known_context_window(unknown) is None
    assert real_context_window(unknown) == _DEFAULT_WINDOW


def test_request_compactor_step4_updates_checkpoint_after_multimsg_prefix(monkeypatch):
    # First turn produces a 3-message replacement via Step 1 (_without_media);
    # next turn overflows and hits Step 4 (_left_out_note), which must still update _checkpoint
    # using pre-replacement `stop` (>= prev_replacement_len) rather than post-replacement cut_idx=1.
    from openprogram.models.providers.types import ImageContent

    async def no_summary(*_args, **_kwargs):
        raise RuntimeError("the model for the summary cannot be reached")

    # With the providers loaded the request would go out, and a computer that cannot be reached is asked for minutes.
    monkeypatch.setattr("openprogram.runtime.context.compaction.bounded_summary.summarize_text", no_summary)
    model = Model(
        id="compact-step4", name="fixture", api="openai-completions", provider="openai",
        base_url="https://example.invalid", context_window=900, max_tokens=200,
    )
    compactor = RequestCompactor()
    u0 = UserMessage(content="turn 0 " * 120, timestamp=1)
    a0 = AssistantMessage(
        content=[ToolCall(id="t1", name="read", arguments={"path": "img.png"})],
        api="openai-completions", provider="openai", model="compact-step4", timestamp=2,
    )
    r0 = ToolResultMessage(
        tool_call_id="t1", tool_name="read",
        content=[TextContent(text="ok"), ImageContent(data="AA" * 500, mime_type="image/png")],
        timestamp=3,
    )
    u1 = UserMessage(content="turn 1 ask", timestamp=4)
    a1 = AssistantMessage(content=[TextContent(text="mid " * 550)], api="openai-completions", provider="openai", model="compact-step4", timestamp=5)
    u2 = UserMessage(content="turn 2 ask", timestamp=6)

    out1 = asyncio.run(compactor.prepare(Context(messages=[u0, a0, r0, u1]), model, SimpleStreamOptions(max_tokens=200)))
    assert compactor._checkpoint is not None
    assert len(compactor._checkpoint[2]) == 3  # prev_replacement_len == 3
    assert len(out1.messages) == 4

    out2 = asyncio.run(compactor.prepare(Context(messages=[u0, a0, r0, u1, a1, u2]), model, SimpleStreamOptions(max_tokens=200)))
    assert compactor._checkpoint is not None
    # Step 4 replaced the overflowing prefix with [note]; checkpoint retained should reflect that update
    assert len(compactor._checkpoint[2]) == 1
    assert out2.messages[-1].content == "turn 2 ask"
