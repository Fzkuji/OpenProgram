"""A turn budgets its recorded prompt, and one branch's usage cannot erase another's."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from openprogram.models.providers.types import AssistantMessage, EventDone, Model, TextContent, UserMessage
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.context.engine import DefaultContextEngine
from openprogram.runtime.context.prompt_assembly import components
from openprogram.runtime.context.token_accounting.usage import UsageTracker
from openprogram.runtime.conversation import turn_runtime
from openprogram.runtime.conversation.turn_runtime import loop_runner

MAP = "<repo-map>\n" + "src/example.py\n" * 300 + "</repo-map>"


def test_budget_counts_the_exact_supplied_prompt(monkeypatch):
    engine = DefaultContextEngine()
    monkeypatch.setattr(engine, "_build_messages_from_dag", lambda **kw: [])
    prompt = "prefix\n" + MAP
    prep = engine.prepare(agent={}, session={}, history=[], model={"context_window": 8192},
                          tools=[], system_prompt=prompt)
    assert prep.system_prompt == prompt
    assert prep.budget.system_prompt == engine.budgets.allocate(
        context_window=8192, system_prompt=prompt, history=[], tools=[]).system_prompt


@pytest.mark.parametrize("window", [8192, 16384, 32768])
def test_new_turn_fits_only_the_generated_map_before_freezing_the_prompt(monkeypatch, window):
    model = Model(id="small", name="small", api="openai-completions", provider="test",
                  base_url="https://example.test", context_window=window)
    monkeypatch.setattr(turn_runtime, "_load_agent_profile", lambda *_: {})
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda *_: model)
    monkeypatch.setattr(loop_runner, "_resolve_tools", lambda *a, **kw: [])
    monkeypatch.setattr(components, "assemble_sections", lambda *a, **kw: [
        ("agents_md", "Literal " + MAP), ("repo_map", MAP), ("plan_mode", "end")])
    monkeypatch.setattr("openprogram.runtime.context.prompt_assembly.rollout_port.get_active_rollout_template",
                        lambda: None)

    def turn():
        req = TurnRequest("budget", "hello", "main", "web", model_override="test/small")
        req._execution_revision_id = "test-revision"
        return req

    _, _, recorded, sent, _, contract = loop_runner.resolve_agent_runtime(turn())
    blocks = dict(components.split_sections(recorded, components.prompt_sections(recorded)))
    assert blocks["agents_md"] == "Literal " + MAP
    assert blocks["plan_mode"] == "end"
    if window <= 16384:
        assert blocks["repo_map"].endswith("\n...\n</repo-map>")
        assert len(blocks["repo_map"]) < 1640
    else:
        assert blocks["repo_map"] == MAP
    assert sent == contract["system_prompt"]
    assert recorded in sent

    engine = DefaultContextEngine()
    monkeypatch.setattr(engine, "_build_messages_from_dag", lambda **kw: [])
    prepared = engine.prepare(agent={}, session={}, history=[], model=model, tools=[], system_prompt=sent)
    outgoing = []

    async def stream(_model, context, _options):
        outgoing.append(context.system_prompt)
        yield EventDone(reason="stop", message=AssistantMessage(
            content=[TextContent(text="ok")], api=model.api, provider=model.provider, model=model.id, timestamp=0))

    async def run():
        await agent_loop(
            [UserMessage(content="hello", timestamp=0)],
            AgentContext(system_prompt=sent, messages=[], tools=[], memory_prefetch=""),
            AgentLoopConfig(model=model, max_tokens=128, convert_to_llm=lambda m: m),
            stream_fn=stream,
        ).result()

    asyncio.run(run())
    assert outgoing == [prepared.system_prompt]
    saved = {**contract, "system_prompt": "prefix\n" + MAP}
    resumed = loop_runner.resolve_agent_runtime(turn(), saved_runtime_contract=saved)
    assert resumed[3] == saved["system_prompt"]


@pytest.mark.parametrize("next_operation", ["branch", "reset", "compaction"])
def test_a_late_write_cannot_erase_a_newer_usage_snapshot(monkeypatch, next_operation):
    started, release = Event(), Event()
    stored = {}

    class DB:
        def get_session(self, sid):
            return {"active_branch_id": "a", **stored.get(sid, {})}

        def update_session(self, sid, **values):
            if sid == "s" and not started.is_set():
                started.set()
                if not release.wait(5):
                    return
            stored[sid] = values

    monkeypatch.setattr(UsageTracker, "_db_for", staticmethod(lambda _: DB()))
    tracker = UsageTracker()

    def record(sid, branch, count):
        tracker.record_turn(sid, usage={"input_tokens": count}, branch_id=branch)

    with ThreadPoolExecutor(max_workers=3) as threads:
        first = threads.submit(record, "s", "a", 10)
        try:
            assert started.wait(2)
            threads.submit(record, "other", "a", 42).result(timeout=2)
            assert UsageTracker().get("other", "a").last_prompt_tokens == 42
            threads.submit(record, "s", "b", 20).result(timeout=2)
            if next_operation == "reset":
                threads.submit(tracker.reset, "s").result(timeout=2)
            if next_operation == "compaction":
                threads.submit(tracker.record_compaction, "s").result(timeout=2)
        finally:
            release.set()
        first.result(timeout=2)

    restored = UsageTracker()
    state = restored.get("s", "b")
    assert state.compaction_count == int(next_operation == "compaction")
    if next_operation == "reset":
        assert (state.turn_count, state.cumulative_prompt_tokens, state.last_prompt_tokens) == (0, 0, 0)
    else:
        assert (state.turn_count, state.cumulative_prompt_tokens, state.last_prompt_tokens) == (2, 30, 20)
        assert restored.get("s", "a").last_prompt_tokens == 10


def test_failed_write_still_flushes_a_new_snapshot(monkeypatch):
    stored = {}
    tracker = UsageTracker()

    class DB:
        def get_session(self, sid):
            return stored

        def update_session(self, sid, **values):
            if not stored:
                stored["retried"] = True
                tracker.record_turn(sid, usage={"input_tokens": 20}, branch_id="b")
                raise OSError("first write failed")
            stored.update(values)

    monkeypatch.setattr(UsageTracker, "_db_for", staticmethod(lambda _: DB()))
    tracker.record_turn("s", usage={"input_tokens": 10}, branch_id="a")
    assert UsageTracker().get("s", "b").cumulative_prompt_tokens == 30
    tracker.record_turn("s", usage={"input_tokens": 30}, branch_id="a")
    assert UsageTracker().get("s", "a").cumulative_prompt_tokens == 60


def test_a_reset_while_loading_does_not_restore_old_branch_counts(monkeypatch):
    tracker = UsageTracker()

    class DB:
        def get_session(self, sid):
            tracker.reset(sid)
            return {"_usage": {"context_usage_version": 2, "branches": {"b": {"last_prompt_tokens": 77}}}}

        def update_session(self, sid, **values):
            pass

    monkeypatch.setattr(UsageTracker, "_db_for", staticmethod(lambda _: DB()))
    assert tracker.get("s", "b").last_prompt_tokens == 0


@pytest.mark.parametrize("change", ["reset", "turn"])
def test_usage_read_keeps_the_branch_and_totals_from_one_snapshot(monkeypatch, change):
    from openprogram.models.usage import context

    started, release = Event(), Event()

    class DB:
        def get_session(self, sid):
            return {"active_branch_id": "a"}

        def update_session(self, sid, **values):
            pass

    def current():
        started.set()
        release.wait(5)
        return context.UsageContext(session_id="s", branch_id="b")

    monkeypatch.setattr(UsageTracker, "_db_for", staticmethod(lambda _: DB()))
    tracker = UsageTracker()
    tracker.record_turn("s", branch_id="a", usage={"input_tokens": 77})
    tracker.record_turn("s", branch_id="b", usage={"input_tokens": 15})
    monkeypatch.setattr(context, "current_usage_context", current)
    with ThreadPoolExecutor(max_workers=2) as threads:
        reading = threads.submit(tracker.get, "s")
        try:
            assert started.wait(2)
            if change == "reset":
                threads.submit(tracker.reset, "s").result(timeout=2)
                after = (0, 0, 0)
            else:
                threads.submit(tracker.record_turn, "s", branch_id="b", usage={"input_tokens": 21}).result(timeout=2)
                after = (3, 113, 21)
        finally:
            release.set()
        state = reading.result(timeout=2)
    assert (state.turn_count, state.cumulative_prompt_tokens, state.last_prompt_tokens) in {(2, 92, 15), after}
