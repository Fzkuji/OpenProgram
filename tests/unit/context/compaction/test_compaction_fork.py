"""A summary request reuses the conversation's cached prefix
(context/compaction.html, "Summary request").

- The fork sends the last request's bytes again with one user message more:
  same system prompt, same tools, same cache key.
- Another model, a request that would not fit, a chain the request is not
  on, or an overflow recovery: the summary reads the text instead.
- A tool call in the reply is not run; it counts as a reply without the
  summary and is asked once more.
- The forked summary prompt arrives as a user message, so it says it comes
  from the system and is left out of the user's messages and the quoted
  latest request.
"""
from __future__ import annotations

import asyncio

import pytest

from openprogram.models.providers.types import (
    AssistantMessage, Context, Model, TextContent, Tool, ToolCall, UserMessage,
)
from openprogram.runtime.context.compaction import fork
from openprogram.runtime.context.compaction.prompts import (
    FORK_SUMMARY_PROMPT, NUDGE, SUMMARY_PROMPT, SUMMARY_SECTIONS,
)
from tests.support.summary_stream import install_summary_reply

MODEL = Model(id="m", name="m", api="openai-responses", provider="openai",
              base_url="https://example.invalid", context_window=200_000, max_tokens=64_000)
OTHER = MODEL.model_copy(update={"id": "other"})


def sectioned() -> str:
    return "\n".join(f"## {name}\nrecap" for name in SUMMARY_SECTIONS)


def _request(size: int = 10) -> Context:
    return Context(system_prompt="You are the agent.",
                   messages=[UserMessage(content="hello " * size, timestamp=1)],
                   tools=[Tool(name="read", description="read", parameters={"type": "object"})])


@pytest.fixture(autouse=True)
def _clean():
    fork.forget()
    yield
    fork.forget()


def _source(model=MODEL, chain=("u1",), size=10):
    fork.remember_request("c", "u1", MODEL, _request(size))
    return fork.fork_source("c", chain, model, prompt=SUMMARY_PROMPT, output_tokens=20_000)


def test_the_fork_sends_the_last_request_again_with_the_prompt(monkeypatch):
    sent: list = []

    async def reply(_model, context, options):
        sent.append((context, options))
        return AssistantMessage(content=[TextContent(text=sectioned())], api=MODEL.api,
                                provider=MODEL.provider, model=MODEL.id, timestamp=0)

    install_summary_reply(monkeypatch, reply)
    source = _source()
    assert source is not None
    text = asyncio.run(fork.summarize_by_fork(source, MODEL, prompt=SUMMARY_PROMPT, nudge=NUDGE,
                                              max_tokens=20_000, cancel_event=None))
    assert text == sectioned()
    context, options = sent[0]
    original = _request()
    assert context.system_prompt == original.system_prompt
    assert context.tools == original.tools
    assert context.messages[:-1] == original.messages
    assert context.messages[-1].content[0].text == SUMMARY_PROMPT
    assert options.session_id == "c", "the same cache key"
    assert options.max_tokens == 20_000


@pytest.mark.parametrize("model_updates, sent_reasoning, expected_reasoning, output", [
    ({"id": "claude-opus-5-6", "api": "anthropic-messages", "provider": "anthropic"}, "high", "high", 36_000),
    ({"id": "claude-haiku-4-5", "api": "anthropic-messages", "provider": "anthropic"}, "high", None, 20_000),
    ({"id": "m", "reasoning": False}, "high", None, 20_000),
    # OpenAI Responses, OpenAI Codex, and xAI reasoning models mirror effort strings.
    ({"id": "gpt-6.1-terra", "api": "openai-responses", "provider": "openai", "reasoning": True}, "high", "high", 36_000),
    ({"id": "gpt-6.1-terra", "api": "openai-responses", "provider": "openai", "reasoning": True}, "off", "off", 20_000),
    ({"id": "gpt-5.5", "api": "openai-codex", "provider": "openai-codex", "reasoning": True}, "xhigh", "xhigh", 36_000),
    ({"id": "grok-4.5", "api": "openai-responses", "provider": "xai-subscription", "reasoning": True}, "high", "high", 36_000),
    ({"id": "grok-4", "api": "openai-completions", "provider": "xai", "reasoning": True}, "medium", "medium", 36_000),
])
def test_the_fork_keeps_the_thinking_the_cache_was_written_with(
    monkeypatch, model_updates, sent_reasoning, expected_reasoning, output,
):
    from openprogram.models.providers.types import SimpleStreamOptions

    model, sent = MODEL.model_copy(update=model_updates), []

    async def reply(_model, _context, options):
        sent.append(options)
        return AssistantMessage(content=[TextContent(text=sectioned())], api=model.api,
                                provider=model.provider, model=model.id, timestamp=0)

    install_summary_reply(monkeypatch, reply)
    fork.remember_request("c", "u1", model, _request(), SimpleStreamOptions(reasoning=sent_reasoning))
    source = fork.fork_source("c", ("u1",), model, prompt=SUMMARY_PROMPT, output_tokens=20_000)
    asyncio.run(fork.summarize_by_fork(source, model, prompt=SUMMARY_PROMPT, nudge=NUDGE,
                                       max_tokens=20_000, cancel_event=None))
    assert (sent[0].reasoning, sent[0].max_tokens) == (expected_reasoning, output)


@pytest.mark.parametrize("model_updates, sent_with, repeated", [
    ({"api": "anthropic-messages", "provider": "anthropic"},
     {"web_search": True, "service_tier": "priority", "tool_choice": "none", "parallel_tool_calls": False},
     {"web_search": True, "service_tier": "priority", "tool_choice": "none", "parallel_tool_calls": False}),
    # OpenAI Responses, Codex, and xAI mirror tool_choice, parallel_tool_calls,
    # cache_retention, web_search, and session_id (prompt_cache_key), while
    # omitting service_tier (speed is not part of OpenAI's cached prefix).
    ({"api": "openai-responses", "provider": "openai"},
     {"web_search": True, "service_tier": "priority", "tool_choice": "auto", "parallel_tool_calls": False,
      "cache_retention": "long", "session_id": "custom-cache-key"},
     {"web_search": True, "service_tier": None, "tool_choice": "auto", "parallel_tool_calls": False,
      "cache_retention": "long", "session_id": "custom-cache-key"}),
    ({"api": "openai-codex", "provider": "openai-codex"},
     {"web_search": True, "service_tier": "priority", "tool_choice": "auto", "parallel_tool_calls": False,
      "session_id": "codex-conv-1"},
     {"web_search": True, "service_tier": None, "tool_choice": "auto", "parallel_tool_calls": False,
      "session_id": "codex-conv-1"}),
    ({"api": "openai-completions", "provider": "xai"},
     {"service_tier": "priority", "tool_choice": "none", "parallel_tool_calls": False},
     {"service_tier": None, "tool_choice": "none", "parallel_tool_calls": False}),
    ({"api": "openai-responses", "provider": "xai-subscription"},
     {"web_search": True, "service_tier": "priority", "tool_choice": "auto", "parallel_tool_calls": False},
     {"web_search": True, "service_tier": None, "tool_choice": "auto", "parallel_tool_calls": False}),
    # A forced tool call would leave no room for the summary on any wire.
    ({"api": "anthropic-messages", "provider": "anthropic"}, {"tool_choice": "required"}, {"tool_choice": None}),
    ({"api": "openai-responses", "provider": "openai"}, {"tool_choice": "required"}, {"tool_choice": None}),
    ({"api": "openai-codex", "provider": "openai-codex"},
     {"tool_choice": {"type": "function", "name": "read"}}, {"tool_choice": None}),
    ({"api": "anthropic-messages", "provider": "anthropic"}, {},
     {"web_search": None, "service_tier": None, "tool_choice": None}),
])
def test_the_fork_repeats_the_options_that_are_part_of_the_cached_prefix(
    monkeypatch, model_updates, sent_with, repeated,
):
    from openprogram.models.providers.types import SimpleStreamOptions

    model, sent = MODEL.model_copy(update=model_updates), []

    async def reply(_model, _context, options):
        sent.append(options)
        return AssistantMessage(content=[TextContent(text=sectioned())], api=model.api,
                                provider=model.provider, model=model.id, timestamp=0)

    install_summary_reply(monkeypatch, reply)
    fork.remember_request("c", "u1", model, _request(), SimpleStreamOptions(**sent_with))
    source = fork.fork_source("c", ("u1",), model, prompt=SUMMARY_PROMPT, output_tokens=20_000)
    asyncio.run(fork.summarize_by_fork(source, model, prompt=SUMMARY_PROMPT, nudge=NUDGE,
                                       max_tokens=20_000, cancel_event=None))
    assert {name: getattr(sent[0], name) for name in repeated} == repeated


def test_fork_source_respects_provider_cache_ttl_freshness(monkeypatch):
    """A remembered request past its provider's declared cache TTL (or sent
    with cache_retention='none') is skipped; cache refreshes via touch_cache
    or active prompt_cache_refresh keep warm caches fork-eligible."""
    from openprogram.models.providers.types import SimpleStreamOptions

    anthropic_model = MODEL.model_copy(update={
        "id": "claude-opus-5-6", "api": "anthropic-messages", "provider": "anthropic",
    })
    clock = [10_000.0]
    refresh_enabled = [False]
    monkeypatch.setattr(fork.time, "time", lambda: clock[0])
    monkeypatch.setattr(
        "openprogram.state.settings.setting_value",
        lambda key, *_a, **_k: refresh_enabled[0] if key == "models.prompt_cache_refresh" else None,
    )

    # Without prompt_cache_refresh: strict 300s TTL on short Anthropic cache.
    fork.remember_request("c", "u1", anthropic_model, _request(), SimpleStreamOptions(cache_retention="short"))
    clock[0] = 10_299.0
    assert fork.fork_source("c", ("u1",), anthropic_model, prompt=SUMMARY_PROMPT, output_tokens=20_000) is not None
    clock[0] = 10_301.0
    assert fork.fork_source("c", ("u1",), anthropic_model, prompt=SUMMARY_PROMPT, output_tokens=20_000) is None

    # touch_cache restarts the 300s TTL from refreshed_at without mutating sent_at.
    assert fork.touch_cache("c", "u1", refreshed_at=10_270.0) is True
    assert fork.last_request("c", "u1").sent_at == 10_000.0
    clock[0] = 10_569.0  # 299s after refresh -> fresh
    assert fork.fork_source("c", ("u1",), anthropic_model, prompt=SUMMARY_PROMPT, output_tokens=20_000) is not None
    clock[0] = 10_571.0  # 301s after refresh -> stale
    assert fork.fork_source("c", ("u1",), anthropic_model, prompt=SUMMARY_PROMPT, output_tokens=20_000) is None

    # With prompt_cache_refresh enabled (and no explicit touch_cache yet):
    # warm cache stays fork-eligible past 5m up to the 30m refresh window.
    refresh_enabled[0] = True
    clock[0] = 15_000.0
    fork.remember_request("c", "u1b", anthropic_model, _request(), SimpleStreamOptions(cache_retention="short"))
    clock[0] = 15_360.0  # 6m -> still eligible while refresh may keep it warm
    assert fork.fork_source("c", ("u1b",), anthropic_model, prompt=SUMMARY_PROMPT, output_tokens=20_000) is not None
    clock[0] = 16_801.0  # > 30m -> expired
    assert fork.fork_source("c", ("u1b",), anthropic_model, prompt=SUMMARY_PROMPT, output_tokens=20_000) is None

    # Explicit 1h cache_retention="long" stays fresh past 5m and expires past 1h.
    refresh_enabled[0] = False
    clock[0] = 20_000.0
    fork.remember_request("c", "u2", anthropic_model, _request(), SimpleStreamOptions(cache_retention="long"))
    clock[0] = 20_600.0
    assert fork.fork_source("c", ("u2",), anthropic_model, prompt=SUMMARY_PROMPT, output_tokens=20_000) is not None
    clock[0] = 23_601.0
    assert fork.fork_source("c", ("u2",), anthropic_model, prompt=SUMMARY_PROMPT, output_tokens=20_000) is None

    # Explicit cache_retention="none" disables forking on any provider.
    clock[0] = 30_000.0
    fork.remember_request("c", "u3", MODEL, _request(), SimpleStreamOptions(cache_retention="none"))
    assert fork.fork_source("c", ("u3",), MODEL, prompt=SUMMARY_PROMPT, output_tokens=20_000) is None


def test_openai_responses_fork_wire_params_match_original_prefix(monkeypatch):
    """End-to-end wire check: openai-responses fork preserves reasoning,
    tool_choice, parallel_tool_calls, prompt_cache_retention, and prompt_cache_key,
    while omitting priority service_tier so summaries do not pay 2x speed pricing."""
    from openprogram.models.providers.adapters.openai_responses.openai_responses import _build_params
    from openprogram.models.providers.types import SimpleStreamOptions

    model = MODEL.model_copy(update={
        "id": "gpt-6.1-terra", "api": "openai-responses", "provider": "openai", "reasoning": True,
    })
    orig_ctx = _request()
    orig_opts = SimpleStreamOptions(
        reasoning="high",
        service_tier="priority",
        tool_choice="auto",
        parallel_tool_calls=False,
        cache_retention="long",
        session_id="sess-cache-42",
    )
    orig_wire = _build_params(model, orig_ctx, {
        **orig_opts.model_dump(),
        "reasoning_effort": "high",
    })

    captured: list = []

    async def reply(_model, context, options):
        captured.append((context, options))
        return AssistantMessage(content=[TextContent(text=sectioned())], api=model.api,
                                provider=model.provider, model=model.id, timestamp=0)

    install_summary_reply(monkeypatch, reply)
    fork.remember_request("c", "u1", model, orig_ctx, orig_opts)
    source = fork.fork_source("c", ("u1",), model, prompt=SUMMARY_PROMPT, output_tokens=20_000)
    assert source is not None
    asyncio.run(fork.summarize_by_fork(source, model, prompt=SUMMARY_PROMPT, nudge=NUDGE,
                                       max_tokens=20_000, cancel_event=None))
    fork_ctx, fork_opts = captured[0]
    fork_wire = _build_params(model, fork_ctx, {
        **fork_opts.model_dump(),
        "reasoning_effort": fork_opts.reasoning,
    })
    for key in ("prompt_cache_key", "prompt_cache_retention", "reasoning",
                "tool_choice", "parallel_tool_calls", "tools"):
        assert fork_wire.get(key) == orig_wire.get(key), f"wire field {key!r} drifted on fork"
    assert fork_wire.get("service_tier") is None


@pytest.mark.parametrize("case", ["other model", "too big", "off the chain"])
def test_otherwise_the_summary_reads_the_text(case):
    if case == "other model":
        assert _source(model=OTHER) is None
    elif case == "too big":
        assert _source(size=200_000) is None
    else:
        assert _source(chain=("u7",)) is None


def test_an_overflow_recovery_never_forks(tmp_path, monkeypatch):
    from openprogram.runtime.context.compaction.persistence import Persister
    from openprogram.runtime.context.compaction.summarize import Summarizer
    from openprogram.runtime.context.engine import DefaultContextEngine
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    store.create_session("c", "main")
    prev = None
    for i in range(6):
        store.append_message("c", {"id": f"u{i}", "role": "user", "content": "q " * 2000, "predecessor": prev})
        store.append_message("c", {"id": f"a{i}", "role": "assistant", "content": "r " * 2000,
                                   "predecessor": f"u{i}", "status": "done"})
        prev = f"a{i}"
    store.set_head("c", prev)
    fork.remember_request("c", "u5", MODEL, _request())
    engine = DefaultContextEngine(summarizer=Summarizer(), persister=Persister())
    monkeypatch.setattr(engine, "_occupancy_tokens", lambda *_a, **_k: 50_000)
    seen: list = []
    original = engine.summarizer.summarise

    async def summarise(**kwargs):
        seen.append(kwargs.get("fork"))
        return await original(**kwargs)

    async def recap(**_kwargs):
        return sectioned()

    monkeypatch.setattr(engine.summarizer, "summarise", summarise)
    monkeypatch.setattr(engine.summarizer, "_llm_summary", recap)

    async def forked(*_a, **_k):
        return sectioned()

    monkeypatch.setattr("openprogram.runtime.context.compaction.fork.summarize_by_fork", forked)
    # Nothing is written, so both compactions read the same chain.
    monkeypatch.setattr(engine.persister, "insert_summary_node", lambda *_a, **_k: None)
    monkeypatch.setattr(engine.persister, "insert_epoch_node", lambda *_a, **_k: None)
    asyncio.run(engine.compact(agent=None, session_id="c", model=MODEL, keep_recent_tokens=10,
                               trigger="reactive"))
    asyncio.run(engine.compact(agent=None, session_id="c", model=MODEL, keep_recent_tokens=10,
                               user_initiated=True))
    assert seen[0] is None, "a reactive compaction reads the text"
    assert seen[1] is not None and seen[1].anchor_id == "u5"
    store.close()


def test_a_tool_call_in_the_reply_is_asked_once_more(monkeypatch):
    asked: list = []

    async def reply(_model, context, _options):
        asked.append(context.messages[-1].content[0].text)
        if len(asked) == 1:
            return AssistantMessage(content=[ToolCall(id="t", name="read", arguments={})],
                                    api=MODEL.api, provider=MODEL.provider, model=MODEL.id,
                                    stop_reason="toolUse", timestamp=0)
        return AssistantMessage(content=[TextContent(text=sectioned())], api=MODEL.api,
                                provider=MODEL.provider, model=MODEL.id, timestamp=0)

    install_summary_reply(monkeypatch, reply)
    text = asyncio.run(fork.summarize_by_fork(_source(), MODEL, prompt=SUMMARY_PROMPT, nudge=NUDGE,
                                              max_tokens=20_000, cancel_event=None))
    assert text == sectioned()
    assert len(asked) == 2 and NUDGE in asked[1]


def test_the_forked_prompt_says_it_is_not_the_users_request(monkeypatch):
    from openprogram.runtime.context.compaction.summarize import Summarizer

    asked: list = []

    async def forked(_source, _model, *, prompt, **_k):
        asked.append(prompt)
        return sectioned()

    monkeypatch.setattr("openprogram.runtime.context.compaction.fork.summarize_by_fork", forked)
    messages = [{"role": "user" if i % 2 == 0 else "assistant", "content": "word " * 2000}
                for i in range(10)]
    summary = asyncio.run(Summarizer(protect_first_n=0).summarise(
        messages=messages, model=MODEL, fork=_source(), keep_recent_tokens=10,
        context_window=200_000))
    assert summary.summary_text == sectioned()
    assert len(asked) == 1 and asked[0].startswith(FORK_SUMMARY_PROMPT)
    head = FORK_SUMMARY_PROMPT.split(SUMMARY_PROMPT)[0]
    assert "not from the user" in head
    assert "Leave this message out of every section" in head
    assert "last user message before it" in head
    assert FORK_SUMMARY_PROMPT.endswith(SUMMARY_PROMPT), "the same sections as the text path"


# --- what is kept, and for how long ------------------------------------


def _kept(session_id="c"):
    return [source.anchor_id for key, source in fork._requests.items() if key[0] == session_id]


@pytest.mark.parametrize("branch", ["main", None])
def test_a_branch_keeps_only_its_latest_request(branch):
    for turn in range(4):
        fork.remember_request("c", f"u{turn}", MODEL, _request(), branch_id=branch, ended=True)
    fork.remember_request("c", "s1", MODEL, _request(), branch_id="side")
    assert _kept() == ["u3", "s1"]
    chain = [f"u{turn}" for turn in range(4)]
    source = fork.fork_source("c", chain, MODEL, prompt=SUMMARY_PROMPT, output_tokens=20_000)
    assert source is not None and source.anchor_id == "u3"


def test_a_running_turn_leaves_the_turn_before_it_to_fork():
    """A compaction between a turn's steps covers the chain before the turn's
    message, so the request it can fork is that of the turn before."""
    for turn in ("u1", "u2"):
        fork.remember_request("c", turn, MODEL, _request(), branch_id="main", ended=True)
    for _step in range(3):
        fork.remember_request("c", "u3", MODEL, _request(), branch_id="main")
    source = fork.fork_source("c", ["u1", "a1", "u2", "a2"], MODEL, prompt=SUMMARY_PROMPT,
                              output_tokens=20_000, covered_ids=["u1", "a1"])
    assert source is not None and source.anchor_id == "u2"
    fork.remember_request("c", "u3", MODEL, _request(), branch_id="main", ended=True)
    assert _kept() == ["u3"]


def test_an_old_request_is_dropped_on_use_and_by_the_idle_reaper(monkeypatch):
    from openprogram.operations.worker import idle_reaper

    clock = [1_000.0]
    monkeypatch.setattr(fork.time, "time", lambda: clock[0])
    fork.remember_request("c", "u1", MODEL, _request(), branch_id="main")
    clock[0] += fork._MAX_AGE_S + 1
    assert fork.fork_source("c", ["u1"], MODEL, prompt=SUMMARY_PROMPT, output_tokens=20_000) is None
    assert _kept() == []

    fork.remember_request("c", "u2", MODEL, _request(), branch_id="main")
    clock[0] += fork._MAX_AGE_S + 1
    assert idle_reaper.PASSES["compaction requests"]() == 1
    assert _kept() == []


def test_the_bytes_kept_are_bounded_and_the_latest_request_stays(monkeypatch):
    from openprogram.models.providers.types import ImageContent

    def screenshot(size):
        return Context(messages=[UserMessage(timestamp=1, content=[
            ImageContent(data="x" * size, mime_type="image/png")])])

    monkeypatch.setattr(fork, "_MAX_BYTES", 1_000)
    for number in range(3):
        fork.remember_request(f"c{number}", "u1", MODEL, screenshot(400), branch_id="main")
    assert [key[0] for key in fork._requests] == ["c1", "c2"]
    fork.remember_request("big", "u1", MODEL, screenshot(5_000), branch_id="main")
    assert [key[0] for key in fork._requests] == ["big"]


def test_a_compacted_chain_and_a_deleted_conversation_drop_theirs(monkeypatch, tmp_path):
    from openprogram.interfaces.server.websocket_actions.session import deletion
    from openprogram.interfaces.server import server as srv
    from openprogram.runtime.context.engine import DefaultContextEngine
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr(srv, "_broadcast", lambda *_a: None)
    for sid in ("c", "d"):
        store.create_session(sid, "main")
    previous = None
    for i in range(6):
        store.append_message("c", {"id": f"u{i}", "role": "user", "predecessor": previous,
                                   "content": f"request {i} " + "detail " * 400})
        store.append_message("c", {"id": f"a{i}", "role": "assistant", "predecessor": f"u{i}",
                                   "content": f"answer {i} " + "finding " * 400, "status": "done"})
        previous = f"a{i}"
    store.set_head("c", previous)
    try:
        fork.remember_request("c", "u5", MODEL, _request(), branch_id="main")
        fork.remember_request("c", "s5", MODEL, _request(), branch_id="side")

        async def reply(*_args):
            return AssistantMessage(content=[TextContent(text=sectioned())], api=MODEL.api,
                                    provider=MODEL.provider, model=MODEL.id, timestamp=0)

        install_summary_reply(monkeypatch, reply)
        result = asyncio.run(DefaultContextEngine().compact(
            agent=None, session_id="c", model=MODEL, user_initiated=True, keep_recent_tokens=10))
        assert result.summary_id
        assert _kept() == ["s5"], "the other branch's request still serves it"

        fork.remember_request("d", "u1", MODEL, _request(), branch_id="main")
        assert asyncio.run(deletion.delete_sessions(["c", "d"])) == {"c": None, "d": None}
        assert _kept() == [] and _kept("d") == []
    finally:
        store.close()


@pytest.mark.parametrize("frozen", ["main", None], ids=["admitted-branch", "selected-branch"])
def test_a_turn_names_its_branch_with_the_request_it_sends(frozen):
    from types import SimpleNamespace

    from openprogram.models.providers.types import EventDone
    from openprogram.runtime.agent.loop import agent_loop
    from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
    from openprogram.runtime.conversation.turn_runtime.turn_compaction import TurnCompaction

    async def stream(model, _context, _options):
        yield EventDone(reason="stop", message=AssistantMessage(
            content=[TextContent(text="done")], api=model.api, provider=model.provider,
            model=model.id, timestamp=0))

    async def turn(user_id):
        compaction = TurnCompaction(
            engine=None, req=SimpleNamespace(session_id="c", user_msg_id=user_id, branch_id=frozen),
            db=SimpleNamespace(get_session=lambda _sid: {"active_branch_id": "main"}), agent_profile={}, model=MODEL, tools=[], system_prompt="", render_kwargs={},
            turn_tip=user_id, prefix_len=0, on_event=lambda _e: None, cancel_event=None)
        await agent_loop(
            [UserMessage(content="go", timestamp=0)], AgentContext(messages=[], tools=[], memory_prefetch=""),
            AgentLoopConfig(model=MODEL, session_id="c", max_tokens=512, convert_to_llm=lambda m: m,
                            compact_turn=compaction),
            stream_fn=stream).result()

    for user_id in ("u1", "u2"):
        asyncio.run(turn(user_id))
    assert list(fork._requests) == [("c", "main", "u2")]


def test_a_turn_s_request_is_the_last_one_until_its_branch_sends_another():
    fork.remember_request("c", "u1", MODEL, _request(), branch_id="main")
    begun = fork.last_request("c", "u1")
    fork.remember_request("c", "u1", MODEL, _request(), branch_id="main", ended=True)
    fork.remember_request("c", "s1", MODEL, _request(), branch_id="side")
    assert fork.last_request("c", "u1").sent_at == begun.sent_at
    fork.remember_request("c", "u2", MODEL, _request(), branch_id="main")
    assert fork.last_request("c", "u1") is None and fork.last_request("c", "s1") is not None
