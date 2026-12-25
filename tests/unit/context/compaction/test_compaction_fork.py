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


@pytest.mark.parametrize("model_id, reasoning, output", [
    ("claude-opus-5-6", "high", 36_000),   # part of what Claude caches
    ("claude-haiku-4-5", None, 20_000),    # a budget follows the output cap, so it would differ
    ("m", None, 20_000),
])
def test_the_fork_keeps_the_thinking_the_cache_was_written_with(monkeypatch, model_id, reasoning, output):
    from openprogram.models.providers.types import SimpleStreamOptions

    model, sent = MODEL.model_copy(update={"id": model_id}), []

    async def reply(_model, _context, options):
        sent.append(options)
        return AssistantMessage(content=[TextContent(text=sectioned())], api=model.api,
                                provider=model.provider, model=model.id, timestamp=0)

    install_summary_reply(monkeypatch, reply)
    fork.remember_request("c", "u1", model, _request(), SimpleStreamOptions(reasoning="high"))
    source = fork.fork_source("c", ("u1",), model, prompt=SUMMARY_PROMPT, output_tokens=20_000)
    asyncio.run(fork.summarize_by_fork(source, model, prompt=SUMMARY_PROMPT, nudge=NUDGE,
                                       max_tokens=20_000, cancel_event=None))
    assert (sent[0].reasoning, sent[0].max_tokens) == (reasoning, output)


@pytest.mark.parametrize("api, sent_with, repeated", [
    ("anthropic-messages", {"web_search": True, "service_tier": "priority", "tool_choice": "none",
                            "parallel_tool_calls": False},
     {"web_search": True, "service_tier": "priority", "tool_choice": "none", "parallel_tool_calls": False}),
    # The speed is no part of what OpenAI caches: the summary does not pay for it.
    ("openai-responses", {"web_search": True, "service_tier": "priority"}, {"web_search": True, "service_tier": None}),
    # A forced tool call would leave no room for the summary.
    ("anthropic-messages", {"tool_choice": "required"}, {"tool_choice": None}),
    ("anthropic-messages", {}, {"web_search": None, "service_tier": None, "tool_choice": None}),
])
def test_the_fork_repeats_the_options_that_are_part_of_the_cached_prefix(monkeypatch, api, sent_with, repeated):
    from openprogram.models.providers.types import SimpleStreamOptions

    model, sent = MODEL.model_copy(update={"api": api}), []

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
    assert asked == [FORK_SUMMARY_PROMPT]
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
    from openprogram.operations.worker.idle_reaper import IdleResourceReaper

    clock = [1_000.0]
    monkeypatch.setattr(fork.time, "time", lambda: clock[0])
    fork.remember_request("c", "u1", MODEL, _request(), branch_id="main")
    clock[0] += fork._MAX_AGE_S + 1
    assert fork.fork_source("c", ["u1"], MODEL, prompt=SUMMARY_PROMPT, output_tokens=20_000) is None
    assert _kept() == []

    fork.remember_request("c", "u2", MODEL, _request(), branch_id="main")
    clock[0] += fork._MAX_AGE_S + 1
    none = lambda *_a, **_k: []  # noqa: E731
    report = IdleResourceReaper(
        lsp_reaper=none, mcp_reaper=none, docker_reaper=none, worktree_reaper=none,
        approval_escalator=lambda: 0, mcp_token_refresher=lambda: 0, sandbox_reaper=lambda: 0,
    ).run_once()
    assert report.errors == () and report.compaction_requests_dropped == 1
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
    from openprogram.interfaces.server.websocket_actions.session import batch, lifecycle
    from openprogram.interfaces.server import server as srv
    from openprogram.runtime.context.engine import DefaultContextEngine
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr(srv, "_broadcast", lambda *_a: None)
    for module in (batch, lifecycle):
        monkeypatch.setattr(module, "_close_browser_tabs", lambda _sid: None)
        monkeypatch.setattr(module, "_remove_conversation_instances", lambda *_sids: None)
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

        asyncio.run(lifecycle.delete_session_now("c"))
        assert _kept() == []
        fork.remember_request("d", "u1", MODEL, _request(), branch_id="main")
        asyncio.run(batch.delete_sessions_batch(["d"]))
        assert _kept("d") == []

        store.create_session("e", "main")
        fork.remember_request("e", "u1", MODEL, _request(), branch_id="main")

        class Socket:
            async def send_text(self, _text):
                return None

        asyncio.run(lifecycle.handle_clear_sessions(Socket(), {}))
        assert _kept("e") == []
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
