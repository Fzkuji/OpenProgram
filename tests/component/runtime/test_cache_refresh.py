"""A resting conversation's cache is kept only while that is worth its price
(runtime/conversation/cache_refresh.py)."""
from __future__ import annotations

import math
import time
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import (
    AssistantMessage, Context, Model, ModelCost, SimpleStreamOptions, TextContent, Usage, UserMessage,
)
from openprogram.models.usage import usage_scope
from openprogram.models.usage.context import current_usage_context
from openprogram.runtime.context.compaction import bounded_summary, fork
from openprogram.runtime.conversation import cache_refresh, side_work
from openprogram.state import settings

MODEL = Model(
    id="claude-opus-5-6", name="m", api="anthropic-messages", provider="anthropic",
    base_url="https://api.anthropic.com", context_window=1_000_000, max_tokens=64_000, reasoning=True,
    cost=ModelCost(input=4, output=20, cache_read=0.2, cache_write=5, source="model_catalog"),
)
OPTIONS = SimpleStreamOptions(reasoning="high", session_id="c", signal=object())


def _reply(prompt=100_000, read=90_000):
    return AssistantMessage(
        content=[TextContent(text="ok")], api=MODEL.api, provider=MODEL.provider, model=MODEL.id, timestamp=2,
        usage=Usage(input=0, output=1, cache_read=read, cache_write=prompt - read))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    fork.forget()
    monkeypatch.setattr(settings.user_config, "read_config", lambda: {})
    monkeypatch.setattr(cache_refresh, "_waiting", {})
    monkeypatch.setattr(cache_refresh, "_not_kept", set())
    # Users who came back after ten minutes: two refreshes are worth it.
    monkeypatch.setattr(cache_refresh, "_history", (time.time(), [600.0] * 30))
    # The waiting thread is not started: the tests take its steps.
    monkeypatch.setattr(cache_refresh, "_thread", object())
    yield
    fork.forget()


@pytest.fixture
def sent(monkeypatch):
    requests: list = []
    answer = [_reply()]

    async def reply(model, context, options, *, idle_s=0):
        requests.append((model, context, options, current_usage_context()))
        return answer[0]

    monkeypatch.setattr(bounded_summary, "summary_reply", reply)
    return SimpleNamespace(requests=requests, answer=answer)


def _turn(anchor="u1", *, model=MODEL, options=OPTIONS, prompt=100_000, req=None, kind="chat"):
    asked = Context(system_prompt="s", messages=[UserMessage(content="hi", timestamp=1)])
    fork.remember_request("c", anchor, model, asked, options, branch_id="b")
    whole = asked.model_copy(update={"messages": [*asked.messages, _reply(prompt)]})
    fork.remember_request("c", anchor, model, whole, options, branch_id="b", ended=True)
    with usage_scope(call_kind=kind, session_id="c", agent_id="a"):
        cache_refresh.turn_ended(req or SimpleNamespace(session_id="c"), anchor)
    return next(iter(cache_refresh._waiting.values()), None)


def test_the_request_is_sent_again_as_it_was_for_one_token(sent):
    rest = _turn()
    later = cache_refresh._refresh(rest)

    model, context, options, usage = sent.requests[0]
    assert model is MODEL
    assert [m.role for m in context.messages] == ["user"]  # without the reply
    assert options.max_tokens == 1 and options.reasoning == "high" and options.signal is None
    assert (usage.call_kind, usage.session_id, usage.agent_id) == ("cache_refresh", "c", "a")
    assert later.sent == 1 and later.refreshed_at >= rest.refreshed_at
    assert 0 < rest.due - rest.refreshed_at < 300


def test_a_refresh_tells_auto_that_the_cache_is_still_warm(sent, monkeypatch):
    from openprogram.models.listing import auto_model
    warm = []
    monkeypatch.setattr(auto_model, "cache_read", lambda *branch_and_model: warm.append(branch_and_model))
    rest = _turn(req=SimpleNamespace(session_id="c", branch_id="b"))
    assert cache_refresh._refresh(rest) is not None and warm == [("c", "b", MODEL)]
    sent.answer[0] = _reply(read=0)
    assert cache_refresh._refresh(rest) is None and len(warm) == 1


def test_successful_refresh_touches_fork_cache_ttl_so_fork_source_stays_fresh_past_5m(sent, monkeypatch):
    """A successful resting cache refresh calls ``fork.touch_cache`` so a 5-minute
    prompt cache stays fork-eligible past the original 5m TTL and expires accurately
    5m after the last successful refresh (and failed refreshes never extend TTL)."""
    clock = [10_000.0]
    monkeypatch.setattr(cache_refresh.time, "time", lambda: clock[0])
    monkeypatch.setattr(fork.time, "time", lambda: clock[0])
    monkeypatch.setattr(cache_refresh, "_history", (clock[0], [600.0] * 30))

    rest = _turn(req=SimpleNamespace(session_id="c", branch_id="b"))
    assert rest is not None
    assert fork.last_request("c", "u1").sent_at == 10_000.0
    assert fork.last_request("c", "u1").cache_refreshed_at == 0.0

    # Refresh succeeds at 4m30s (10_270.0), extending fork TTL without mutating sent_at.
    clock[0] = 10_270.0
    later = cache_refresh._refresh(rest)
    assert later is not None and later.refreshed_at == 10_270.0
    updated = fork.last_request("c", "u1")
    assert updated is not None
    assert updated.sent_at == 10_000.0
    assert updated.cache_refreshed_at == 10_270.0

    # Past original 5m (6m30s after turn end, 2m after refresh): fork_source stays fresh!
    clock[0] = 10_390.0
    source = fork.fork_source("c", ("u1",), MODEL, prompt="summarize", output_tokens=20_000)
    assert source is not None and source.anchor_id == "u1"

    # Past 5m after the last refresh (10_270 + 301 = 10_571): fork_source expires cleanly.
    clock[0] = 10_571.0
    assert fork.fork_source("c", ("u1",), MODEL, prompt="summarize", output_tokens=20_000) is None

    # A refused or cache-miss refresh must NOT touch fork TTL.
    fork.forget()
    cache_refresh._waiting.clear()
    cache_refresh._not_kept.clear()
    clock[0] = 20_000.0
    rest2 = _turn("u2", req=SimpleNamespace(session_id="c", branch_id="b"))
    sent.answer[0] = _reply(read=0)
    clock[0] = 20_270.0
    assert cache_refresh._refresh(rest2) is None
    assert fork.last_request("c", "u2").cache_refreshed_at == 0.0


def test_the_pauses_the_user_took_bound_the_refreshes(sent, monkeypatch):
    rest = _turn()
    while rest is not None:
        rest = cache_refresh._refresh(rest)
    assert len(sent.requests) == 2

    monkeypatch.setattr(cache_refresh, "_history", (time.time(), [math.inf] * 30))
    fork.forget()
    assert cache_refresh._refresh(_turn("u2")) is None
    assert len(sent.requests) == 2


def test_a_cache_that_was_not_kept_is_not_refreshed_again(sent):
    sent.answer[0] = _reply(read=0)
    assert cache_refresh._refresh(_turn()) is None
    cache_refresh._waiting.clear()
    assert _turn("u2") is None


def test_a_refresh_that_would_hide_other_values_is_not_sent(sent, monkeypatch):
    """A value allowed for the turn alone is hidden again in a refresh: the provider has no cache of that
    request, which says nothing about the model."""
    from openprogram.state.facts import execution
    from openprogram.state.secrets import choices, hidden
    running = ["turn-1"]
    monkeypatch.setitem(execution._providers, "current_execution_id", lambda *_: running[0])
    monkeypatch.setattr(hidden, "_once", {})
    hidden.allow_once("c", "digest")
    assert hidden.once_digests("c", "turn-1") == {"digest"}
    rest = _turn()
    running[0] = None
    assert rest is not None and cache_refresh._refresh(rest) is None
    assert sent.requests == [] and not cache_refresh._not_kept
    # An allowance the next turn takes changes nothing, and stays for that turn.
    cache_refresh._waiting.clear()
    hidden.end_once("c", "digest")
    hidden.allow_once("c", "later")
    rest = _turn("u2")
    assert cache_refresh._refresh(rest) is not None and hidden.once_digests("c", "turn-2") == {"later"}
    # The user hides a value of their own while the conversation rests.
    monkeypatch.setattr(choices, "own_entries", lambda: (("hi", "mine"),))
    assert cache_refresh._refresh(rest) is None and len(sent.requests) == 1


def test_a_later_turn_a_late_wake_and_the_setting_end_it(sent, monkeypatch):
    rest = _turn()
    from dataclasses import replace
    assert cache_refresh._refresh(replace(rest, refreshed_at=time.time() - 301)) is None
    fork.remember_request("c", "u2", MODEL, Context(messages=[UserMessage(content="next", timestamp=3)]),
                          OPTIONS, branch_id="b")
    assert cache_refresh._refresh(rest) is None
    cache_refresh._waiting.clear()
    monkeypatch.setattr(settings.user_config, "read_config",
                        lambda: {"models": {"prompt_cache_refresh": False}})
    assert _turn("u3") is None
    assert sent.requests == []


@pytest.mark.parametrize("changed", [
    {"prompt": 5_000},  # saves less than $0.05
    {"model": MODEL.model_copy(update={"provider": "openai"})},  # declares no lifetime
    {"model": MODEL.model_copy(update={"cost": ModelCost(input=4, output=20)})},  # no cache price
    {"model": MODEL.model_copy(update={"id": "claude-haiku-4-5"})},  # a thinking budget
    {"options": OPTIONS.model_copy(update={"cache_retention": "none"})},
    {"options": OPTIONS.model_copy(update={"cache_retention": "long"})},
    {"req": SimpleNamespace(session_id="c", spawn_caller="n1")},
    {"req": SimpleNamespace(session_id="c", scheduled_task={"id": "t"})},
    {"req": SimpleNamespace(session_id="c", background=True)},
    {"kind": "exec"},
])
def test_what_is_not_worth_it_or_nobody_comes_back_to_does_not_wait(changed):
    assert _turn(**changed) is None


def test_a_process_that_holds_side_work_refreshes_nothing():
    with side_work.held():
        assert _turn() is None


def test_the_thread_ends_when_no_conversation_waits(sent, monkeypatch):
    from openprogram.runtime.context.token_accounting import tuning
    monkeypatch.setattr(cache_refresh, "_thread", None)
    monkeypatch.setattr(tuning, "REFRESH_EVERY_S", 0)
    monkeypatch.setattr(tuning, "refreshes_for", lambda *_: 1)
    _turn()
    deadline = time.monotonic() + 10
    while cache_refresh._thread is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert cache_refresh._thread is None and len(sent.requests) == 1
