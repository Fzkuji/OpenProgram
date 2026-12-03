"""Wave 2 RED->GREEN regression tests for agent loop, durability, concurrency & contracts."""
from __future__ import annotations

import asyncio
import contextvars
import json
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    EventDone,
    EventError,
    EventStart,
    Model,
    TextContent,
    UserMessage,
)
from openprogram.runtime.agent import Agent, Runtime, agent_async
from openprogram.runtime.agent.methods import _build_agent_tool_spec
from openprogram.runtime.agent.scopes.state import _update_function_call_exit
from openprogram.runtime.agent.decision import extract_action, make as decision_make, parse_args
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.text_tool_calls import read_written_calls
from openprogram.runtime.agent.loop.tool_epoch import epoch_for, epoch_key, forget as forget_epochs
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.agent.turns.request import INHERIT_PARENT, TurnRequest
from openprogram.runtime.context import Context
from openprogram.state.store import SessionNodeWriter, SessionStore, _store
from openprogram.state.store.session.nodes import Call, ROLE_CODE


def _stub_model() -> Model:
    return Model(
        id="stub",
        name="stub",
        api="openai-completions",
        provider="openai",
        base_url="https://example.invalid",
        context_window=32_000,
        max_tokens=512,
    )


def test_paused_function_exit_does_not_mark_completed_or_drop_resume_output(tmp_path):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main")
    writer = SessionNodeWriter(store, "s1")
    node = Call(id="fn_1", role=ROLE_CODE, name="my_wf", caller="ROOT", predecessor=None)
    writer.append(node)
    tok = _store.set(writer)
    try:
        _update_function_call_exit(
            pending_id="fn_1", output=None, error=None, status="paused", expose="io", started_at=1.0, ended_at=2.0
        )
        paused = writer.load().nodes["fn_1"]
        assert (paused.metadata or {}).get("status") == "paused"

        _update_function_call_exit(
            pending_id="fn_1", output={"ok": True}, error=None, status="completed", expose="io", started_at=1.0, ended_at=3.0
        )
        done = writer.load().nodes["fn_1"]
        assert done.output == {"ok": True}
        assert (done.metadata or {}).get("status") == "completed"
    finally:
        _store.reset(tok)
        store.close()


def test_durable_parallel_propagates_contextvars_and_pause_in_running_loop(tmp_path):
    from openprogram.runtime.agent import durable_steps
    from openprogram.runtime.agent.scopes.state import _current_runtime

    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main")
    writer = SessionNodeWriter(store, "s1")
    rt = Runtime(call=lambda *_a, **_k: "ok")
    ctx = Context({"k": "v"})

    t1 = _store.set(writer)
    t2 = _current_runtime.set(rt)
    b = ctx.bind()
    b.__enter__()
    try:
        seen: list[tuple] = []

        def branch_a():
            seen.append((_store.get(), _current_runtime.get(), Context.current()))
            return "a"

        def branch_b():
            seen.append((_store.get(), _current_runtime.get(), Context.current()))
            return "b"

        res = durable_steps.parallel({"a": (branch_a, (), {}), "b": (branch_b, (), {})})
        assert res == {"a": "a", "b": "b"}
        assert all(s[0] is writer and s[1] is rt and s[2] is ctx for s in seen)
    finally:
        b.__exit__(None, None, None)
        _current_runtime.reset(t2)
        _store.reset(t1)
        rt.close()
        store.close()

    # request_incompatible_pause inside an active asyncio event loop must not raise RuntimeError
    paused_calls = []

    class FakeControl:
        async def request_pause(self, **kwargs):
            paused_calls.append(kwargs)

    fake_store = SimpleNamespace(get_execution=lambda _eid: SimpleNamespace(status=SimpleNamespace(value="running"), status_version=1))

    async def call_inside_loop():
        durable_steps.request_incompatible_pause(fake_store, "exec_1", "att_1", service=FakeControl())

    asyncio.run(call_inside_loop())
    assert len(paused_calls) == 1


def test_agent_loop_caps_repeated_length_continuations_with_visible_text():
    model = _stub_model()
    calls = 0

    def stream_fn(_model, _context, _options):
        nonlocal calls
        calls += 1
        msg = AssistantMessage(
            content=[TextContent(text=f"chunk {calls}")],
            api=model.api, provider=model.provider, model=model.id,
            stop_reason="length", timestamp=calls,
        )

        async def events():
            yield EventStart(partial=msg)
            yield EventDone(reason="length", message=msg)

        return events()

    async def run():
        stream = agent_loop(
            [UserMessage(content="write long", timestamp=0)],
            AgentContext(tools=[], memory_prefetch=""),
            AgentLoopConfig(model=model, max_iterations=None, convert_to_llm=lambda m: m),
            stream_fn=stream_fn,
        )
        async for _ in stream:
            pass
        return await stream.result()

    with pytest.raises(RuntimeError, match="model_response_incomplete"):
        asyncio.run(asyncio.wait_for(run(), 5))
    assert calls <= 8


def test_agent_session_retry_sleep_does_not_swallow_cancelled_error(monkeypatch):
    from openprogram.runtime.agent.loop.session import AgentSession, RetrySettings

    model = _stub_model()
    prior = AssistantMessage(
        content=[TextContent(text="round 1")],
        api=model.api, provider=model.provider, model=model.id, stop_reason="stop", timestamp=1,
    )
    failing = AssistantMessage(
        content=[], api=model.api, provider=model.provider, model=model.id,
        stop_reason="error", error_message="rate limit", error_retryable=True, timestamp=2,
    )

    class FakeAgent:
        def __init__(self):
            self.state = SimpleNamespace(
                model=model,
                messages=[UserMessage(content="hi", timestamp=0), prior],
            )

        def replace_messages(self, msgs):
            self.state.messages = list(msgs)

        def subscribe(self, _fn):
            return lambda: None

        async def prompt(self, _msg):
            self.state.messages.append(failing)

        async def continue_from_context(self):
            pass

        def abort(self):
            pass

        async def wait_for_idle(self):
            pass

    sess = AgentSession(model=model, retry=RetrySettings(enabled=True, max_retries=3, base_delay_ms=5000))
    sess._agent = FakeAgent()
    entered_sleep = asyncio.Event()

    async def fake_sleep(_delay):
        entered_sleep.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("openprogram.runtime.agent.loop.session.asyncio.sleep", fake_sleep)

    async def run():
        task = asyncio.create_task(sess._run_with_retry(lambda: sess._agent.prompt("hi")))
        await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())


def test_runtime_exec_recovery_exhausted_no_sleep_and_provider_attr(monkeypatch):
    from openprogram.models.providers.failures.errors import LLMError
    from openprogram.models.providers.failures.recovery import RecoveryState, current_recovery

    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))

    attempts = 0

    def fake_call(content, model=None, response_format=None):
        nonlocal attempts
        attempts += 1
        rec = current_recovery.get()
        if rec is not None:
            while rec.reserve("transport"):
                pass
        raise TimeoutError("transient timeout")

    rt = Runtime(call=lambda *_a, **_k: "ok", max_retries=5)
    rt.provider_id = "openai"
    monkeypatch.setattr(rt, "_call", fake_call)
    try:
        with pytest.raises(LLMError) as exc_info:
            rt.exec("hello")
        assert exc_info.value.provider == "openai"
        # Exhausted recovery stops at attempt 2 without sleeping through max_retries=5
        assert attempts == 1
        assert exc_info.value.attempts == 2
        assert 1 <= len(sleeps) <= 8
        assert sum(sleeps) <= 2.0
    finally:
        rt.close()


def test_shared_state_isolation_and_turn_bindings_release(tmp_path):
    from openprogram.runtime.agent.loop.tool_dispatch import _execute_tool_calls
    from openprogram.runtime.agent.loop.lifecycle import _create_agent_stream
    from openprogram.runtime.agent.tool_execution import _cache, _cache_get, _cache_key, _cache_set
    from openprogram.runtime.conversation.turn_runtime.turn_context import TurnBindings
    from openprogram.models.providers.types import ToolCall
    from openprogram.runtime.agent.turns.request import current_turn_request, set_turn_request

    # 1. _preapproved_wait_id must NOT be mutated onto shared AgentTool
    tool = AgentTool(
        name="echo", label="echo", description="echo",
        parameters={"type": "object", "properties": {}},
        execute=lambda *_a: AgentToolResult(content=[TextContent(text="ok")]),
    )
    msg = AssistantMessage(
        content=[ToolCall(id="tc_1", name="echo", arguments={})],
        api="openai-completions", provider="openai", model="stub", timestamp=1,
    )

    async def hook(kind, payload):
        if kind == "tool.before":
            payload["preapproved_wait_id"] = "wait_123"
        return False

    stream = _create_agent_stream()
    asyncio.run(_execute_tool_calls([tool], msg, None, stream, None, {}, safe_point_hook=hook))
    assert not hasattr(tool, "_preapproved_wait_id")

    # 2. tool_execution cache keys are session/workdir scoped
    _cache.clear()
    k1 = _cache_key("read", {"path": "a.py"}, session_id="s1", workdir="/w1")
    k2 = _cache_key("read", {"path": "a.py"}, session_id="s2", workdir="/w1")
    assert k1 != k2
    _cache_set(k1, AgentToolResult(content=[TextContent(text="from s1")]), ttl=60.0)
    assert _cache_get(k2) is None

    # 3. tool_epoch does not share ("", key) across unrelated standalone calls
    forget_epochs()
    key = epoch_key(_stub_model(), [UserMessage(content="same prompt", timestamp=0)])
    t_submit = {"name": "submit_result", "description": "submit", "parameters": {"type": "object"}}
    rec1 = epoch_for(None, key, [tool], submit=t_submit)
    rec2 = epoch_for(None, key, [tool], submit=None)
    assert rec1.submit == t_submit
    assert rec2.submit is None

    # 4. TurnBindings.release() still resets later tokens if an earlier reset raises ValueError
    req_tok = set_turn_request(TurnRequest(session_id="s_leak", user_text="u", agent_id="main", source="web"))
    from openprogram.state.store import _current_turn_id
    foreign_turn_tok = None
    def make_foreign_turn():
        nonlocal foreign_turn_tok
        foreign_turn_tok = _current_turn_id.set("t_other")
    contextvars.copy_context().run(make_foreign_turn)
    bindings = TurnBindings()
    bindings._req_session_id = "s_leak"
    bindings._turn_id_token = foreign_turn_tok
    bindings._turn_request_token = req_tok
    bindings.release()
    assert current_turn_request.get() is None


def test_decision_pep563_text_tool_calls_provider_runtimes_and_resume_copy(monkeypatch):
    # 1. PEP 563 + PEP 604 annotation resolution in _build_agent_tool_spec
    def pep563_fn(count: int, limit: int | None = None) -> str:
        """Doc."""
        return "ok"

    spec = _build_agent_tool_spec(pep563_fn, {})
    assert spec["parameters"]["properties"]["count"]["type"] == "integer"
    assert spec["parameters"]["properties"]["limit"]["type"] == "integer"

    # 2. decision.make passes tools=[] and extract_action picks LAST valid JSON
    seen_calls: list[dict] = []

    class FakeRT:
        def exec(self, **kwargs):
            seen_calls.append(kwargs)
            return 'first {"call": "a"} then final {"call": "b"}'

    assert extract_action('first {"call": "a"}\nlast {"call": "b"}') == {"call": "b"}
    res = decision_make("pick one", {"a": 1, "b": 2}, runtime=FakeRT())
    assert res == 2
    assert seen_calls[0].get("tools") == []

    # 3. parse_args debits timeout_s across retries
    sleep_calls = 0
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    class SlowRetryRT:
        def exec(self, **kwargs):
            nonlocal sleep_calls
            sleep_calls += 1
            seen_calls.append(kwargs)
            if sleep_calls == 1:
                now[0] += 0.2
                return '{"call": "unknown"}'
            return '{"call": "opt_b"}'

    def opt_a(x: int = 1) -> int:
        """Pick a."""
        return x

    def opt_b() -> int:
        """Pick b."""
        return 9

    seen_calls.clear()
    parse_args("not json", [opt_a, opt_b], runtime=SlowRetryRT(), max_retries=2, timeout_s=1.0)
    assert len(seen_calls) >= 2
    assert seen_calls[0]["timeout_s"] == pytest.approx(1.0)
    assert seen_calls[1]["timeout_s"] == pytest.approx(0.8)

    # 4. text_tool_calls rejects fenced blocks and rejects mixed valid+invalid tool tags
    fenced = 'Example:\n```xml\n<tool_call>{"name": "bash", "arguments": {"command": "ls"}}</tool_call>\n```'
    assert read_written_calls(fenced, {"bash"}) is None
    mixed = '<tool_call>{"name": "bash", "arguments": {"command": "ls"}}</tool_call>\n<tool_call>{"name": "unknown_tool", "arguments": {}}</tool_call>'
    assert read_written_calls(mixed, {"bash"}) is None

    # 5. agent_async supports choices=
    import inspect
    from openprogram.runtime.agent.runtime.execution import ExecutionOperations
    assert "choices" in inspect.signature(ExecutionOperations.async_exec).parameters
    choice_rt = Runtime(call=lambda *_a, **_k: '{"call": "b"}')
    assert asyncio.run(agent_async("pick", choices={"a": 1, "b": 2}, runtime=choice_rt)) == 2
    choice_rt.close()

    # 6. Provider runtimes forward max_retries, strip gemini-subscription:, and attach Codex headers on override
    from openprogram.runtime.agent.provider_runtimes import openai_codex, google_gemini_cli
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
    from openprogram.models.providers.types import Model, ModelCost
    monkeypatch.setattr(openai_codex, "require_sign_in", lambda *_a: None)
    monkeypatch.setattr(google_gemini_cli, "require_sign_in", lambda *_a: None)
    monkeypatch.setitem(ENABLED_MODELS, "openai-codex/gpt-5.5", Model(
        id="gpt-5.5", name="GPT-5.5", api="openai-codex", provider="openai-codex",
        base_url="https://chatgpt.com/backend-api", reasoning=True, input=["text"],
        cost=ModelCost(input=0, output=0, cache_read=0, cache_write=0),
        context_window=128000, max_tokens=16384,
    ))
    monkeypatch.setitem(ENABLED_MODELS, "gemini-subscription/gemini-2.5-flash", Model(
        id="gemini-2.5-flash", name="Gemini 2.5 Flash", api="google-gemini-cli",
        provider="gemini-subscription", base_url="https://cloudcode-pa.googleapis.com",
        reasoning=True, input=["text"],
        cost=ModelCost(input=0, output=0, cache_read=0, cache_write=0),
        context_window=1048576, max_tokens=65536,
    ))
    codex_rt = openai_codex.OpenAICodexRuntime(model="gpt-5.5", max_retries=4)
    assert codex_rt.max_retries == 4
    codex_rt.close()
    gem_rt = google_gemini_cli.GeminiCLIRuntime(model="gemini-subscription:gemini-2.5-flash", max_retries=4)
    assert gem_rt.model == "gemini-subscription:gemini-2.5-flash"
    assert gem_rt.max_retries == 4
    gem_rt.close()

    # 7. Agent.resume_turn does not mutate continuation.request.branch_from in place (including frozen dataclasses)
    from dataclasses import dataclass
    from openprogram.runtime.agent import engine_link
    @dataclass(frozen=True)
    class FrozenCont:
        request: TurnRequest
    orig_req = TurnRequest(session_id="s1", user_text="u", agent_id="main", source="web", branch_from=INHERIT_PARENT)
    cont = FrozenCont(request=orig_req)
    a = Agent(context=Context(head_id=None))
    a_ctx = Context(head_id="h_custom")
    # Bind via monkeypatched _turn_scope? Let's test via resume_turn with engine_link mock
    recorded_reqs = []
    monkeypatch.setattr(engine_link, "resume_turn", lambda c, **_k: recorded_reqs.append(c.request) or "done")
    monkeypatch.setattr(Context, "bind", lambda self: __import__("contextlib").nullcontext())
    a.resume_turn(cont, context=a_ctx)
    assert orig_req.branch_from is INHERIT_PARENT
    assert recorded_reqs[0].branch_from == "h_custom"


def test_codex_review_extract_action_order_and_nested_runtime_usage():
    # 1. extract_action picks last valid action regardless of fenced vs bare placement
    from openprogram.runtime.agent.decision import extract_action

    assert extract_action('```json\n{"call": "example"}\n```\nFinal: {"call": "final"}') == {"call": "final"}
    assert extract_action('Earlier {"call": "early"}\n```json\n{"call": "final"}\n```') == {"call": "final"}
    assert extract_action('Broken { before fence:\n```json\n{"call": "final"}\n```') == {"call": "final"}
    assert extract_action('{"outer": {"call": "inner"}}') is None

    # 2. Nested Runtime.exec() keeps outer and inner last_usage/last_blocks isolated
    inner_rt = None
    observed_while_in_outer = {}

    def inner_call(*_a, **_k):
        inner_rt.last_blocks = ["inner-block"]
        return "inner-ok"

    inner_rt = Runtime(call=inner_call)

    def outer_call(*_a, **_k):
        outer_rt.last_usage = {"total_tokens": 10}
        outer_rt.last_blocks = ["outer-block"]
        res = inner_rt.exec("inner", tools=[])
        assert res == "inner-ok"
        observed_while_in_outer["inner_usage"] = inner_rt.last_usage
        observed_while_in_outer["inner_blocks"] = list(inner_rt.last_blocks)
        observed_while_in_outer["outer_usage"] = outer_rt.last_usage
        observed_while_in_outer["outer_blocks"] = list(outer_rt.last_blocks)
        return "outer-ok"

    outer_rt = Runtime(call=outer_call)
    try:
        assert outer_rt.exec("outer", tools=[]) == "outer-ok"
        assert observed_while_in_outer["inner_usage"] != {"total_tokens": 10}
        assert "breakdown" in observed_while_in_outer["inner_usage"]
        assert observed_while_in_outer["inner_blocks"] == ["inner-block"]
        assert observed_while_in_outer["outer_usage"] == {"total_tokens": 10}
        assert observed_while_in_outer["outer_blocks"] == ["outer-block"]
        assert inner_rt.last_blocks == ["inner-block"]
        assert outer_rt.last_blocks == ["outer-block"]
    finally:
        inner_rt.close()
        outer_rt.close()
