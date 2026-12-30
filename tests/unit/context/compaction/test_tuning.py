"""The compaction share and cache lifetime replayed on the user's own calls
(runtime/context/token_accounting/tuning.py) and the two settings they advise."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.runtime.context.token_accounting import tuning
from openprogram.runtime.context.engine import DefaultContextEngine
from openprogram.runtime.context.token_accounting.tuning import (
    ANTHROPIC_WEIGHTS,
    Call,
    Weights,
    advise_cache,
    advise_compaction,
    observe,
    replay_compaction,
    streams,
)
from openprogram.runtime.context.types import BudgetAllocation, TurnPrep
from openprogram.models.providers.settings.cache_spec import with_lifetime_setting
from openprogram.state import settings

WINDOW = 200_000


def _weigh(model, api):
    return ANTHROPIC_WEIGHTS


def _conversation(name, *, calls, start=8_000, grow=3_000, gap=30.0, compact_at=None,
                  api="anthropic-messages"):
    out, prompt = [], start
    for i in range(calls):
        out.append(Call(ts=i * gap, stream=name, model="anthropic/claude-x", api=api,
                        prompt=prompt, out=500))
        prompt += grow
        if compact_at and prompt > compact_at:
            prompt = start + 12_000
    return out


def test_observe_reads_compactions_growth_and_gaps():
    f = observe(streams(_conversation("a", calls=80, compact_at=150_000)))
    assert f.calls == 80 and f.conversations == 1
    assert f.compactions >= 1
    assert f.growth == 3_000
    assert f.after == 20_000
    assert f.quick == 1.0 and f.away == 0.0


def test_a_conversation_that_grows_long_is_advised_to_compact_sooner():
    calls = _conversation("a", calls=120, compact_at=180_000) + _conversation(
        "b", calls=120, compact_at=180_000)
    advice = advise_compaction(calls, window=WINDOW, current=95, weigh=_weigh)

    assert advice is not None
    assert [p.percent for p in advice.curve] == sorted(p.percent for p in advice.curve)
    assert advice.best < 95
    assert advice.low < advice.cost
    assert (advice.cost - advice.low) / advice.cost >= tuning.SAME_COST


def test_a_setting_that_saves_little_is_left_as_it_is():
    calls = _conversation("a", calls=60, grow=200)  # never near a window
    advice = advise_compaction(calls, window=WINDOW, current=80, weigh=_weigh)

    assert advice is not None and advice.best == 80 and advice.low == advice.cost


def test_too_few_calls_say_nothing():
    assert advise_compaction(_conversation("a", calls=10), window=WINDOW, current=80) is None
    assert advise_cache(_conversation("a", calls=10), current="5m") is None


def test_coming_back_after_a_pause_is_advised_an_hours_cache():
    away = _conversation("a", calls=80, grow=500, gap=20 * 60)
    advice = advise_cache(away, current="5m", weigh=_weigh)
    assert advice is not None and advice.best == "1h" and advice.one_hour < advice.five_minutes

    quick = _conversation("b", calls=80, grow=500, gap=20)
    advice = advise_cache(quick, current="5m", weigh=_weigh)
    assert advice is not None and advice.best == "5m"


def test_the_cache_lifetime_counts_only_calls_it_applies_to():
    other = _conversation("a", calls=80, gap=20 * 60, api="openai-responses")
    assert advise_cache(other, current="5m", weigh=_weigh) is None


def test_tune_reads_the_ledger_and_the_settings(monkeypatch, tmp_path):
    from openprogram.models.usage.event import UsageEvent
    from openprogram.models.usage.ledger import UsageLedger

    ledger = UsageLedger(tmp_path / "usage.db")
    events = [
        UsageEvent(ts=1_000 + c.ts, session_id=c.stream, call_kind="chat",
                   provider="anthropic", api=c.api, model_id="claude-x",
                   input_tokens=c.prompt, output_tokens=c.out)
        for c in _conversation("s1", calls=120, compact_at=180_000)
    ]
    events.append(UsageEvent(ts=1_000, session_id="s1", call_kind="compaction",
                             provider="anthropic", model_id="claude-x", input_tokens=99))
    ledger.append_many(events)
    monkeypatch.setattr(settings.user_config, "read_config",
                        lambda: {"context": {"auto_compact_percent": 95}})

    result = tuning.tune(days=1, ledger=ledger, now=2_000 + 120 * 30,
                         window_of=lambda model: WINDOW, weigh=_weigh)
    ledger.close()

    assert [a.model for a in result.compaction] == ["anthropic/claude-x"]
    assert result.compaction[0].current == 95
    assert result.compaction[0].facts.calls == 120  # the compaction call is not a turn
    assert result.cache is not None and result.cache.current == "5m"
    assert result.clm == tuning.CLMCompactionStats()
    assert result.to_dict()["compaction"][0]["model"] == "anthropic/claude-x"


@pytest.mark.parametrize(("stored", "expected"), [
    ({}, 80), ({"context": {"auto_compact_percent": 60}}, 60),
    ({"context": {"auto_compact_percent": 20}}, 80), ({"context": {"auto_compact_percent": "x"}}, 80),
])
def test_the_compaction_share_is_read_live_from_settings(monkeypatch, stored, expected):
    monkeypatch.setattr(settings.user_config, "read_config", lambda: stored)
    assert DefaultContextEngine().auto_compact_pct == expected / 100
    assert DefaultContextEngine(auto_compact_pct=0.5).auto_compact_pct == 0.5


def _limit(monkeypatch, **stored):
    monkeypatch.setattr(settings.user_config, "read_config", lambda: {"context": stored})
    return settings.setting_value("context.auto_compact_token_limit")


def _compacts(engine, used, window):
    return engine.should_auto_compact(TurnPrep(
        system_prompt="", budget=BudgetAllocation(context_window=window, history=used)))


def test_a_long_window_is_compacted_at_the_token_limit(monkeypatch):
    assert _limit(monkeypatch) == 400_000
    engine = DefaultContextEngine()
    for window in (1_000_000, 2_000_000, 1_048_576):
        assert not _compacts(engine, 399_999, window)
        assert _compacts(engine, 400_000, window)
    # a window whose 80% comes first is compacted there
    for window in (128_000, 200_000, 400_000, 500_000):
        assert not _compacts(engine, window * 8 // 10 - 1, window)
        assert _compacts(engine, window * 8 // 10, window)
    # a share given to the engine holds alone
    assert not _compacts(DefaultContextEngine(auto_compact_pct=0.8), 799_999, 1_000_000)


@pytest.mark.parametrize(("used", "window", "over"), [
    (380_000, 1_000_000, False), (390_000, 1_000_000, True),  # and a reserve of 16,384
    (140_000, 200_000, False), (150_000, 200_000, True),
])
def test_a_running_turn_follows_the_token_limit(monkeypatch, used, window, over):
    from openprogram.runtime.context import request_history
    from openprogram.runtime.context.token_accounting import measure
    from openprogram.runtime.conversation.turn_runtime.turn_compaction import TurnCompaction

    _limit(monkeypatch)
    monkeypatch.setattr(request_history, "history_tokens", lambda messages: used)
    monkeypatch.setattr(measure, "latest", lambda session_id, model: None)
    turn = TurnCompaction(
        engine=DefaultContextEngine(), req=SimpleNamespace(session_id="s"), db=None, agent_profile=None,
        model=SimpleNamespace(id="m", provider="p", context_window=window, max_tokens=8_000), tools=[],
        system_prompt="", render_kwargs={}, turn_tip="t", prefix_len=0, on_event=lambda event: None,
        cancel_event=None)
    assert turn.over_threshold([]) is over


def test_the_token_limit_is_off_or_moved_by_the_user(monkeypatch):
    assert _limit(monkeypatch, auto_compact_token_limit=0) == 0
    assert not _compacts(DefaultContextEngine(), 799_999, 1_000_000)
    assert _compacts(DefaultContextEngine(), 800_000, 1_000_000)
    assert _limit(monkeypatch, auto_compact_token_limit=250_000) == 250_000
    assert _compacts(DefaultContextEngine(), 250_000, 1_000_000)


@pytest.mark.parametrize(("stored", "limit", "at"), [
    ({"auto_compact_percent": 80}, 0, 800_000),
    ({"auto_compact_percent": 60}, 0, 600_000),
    ({"auto_compact_percent": "60"}, 0, 600_000),
    ({"auto_compact_percent": 60, "auto_compact_token_limit": 300_000}, 300_000, 300_000),
    ({"auto_compact_percent": 20}, 400_000, 400_000),  # not a valid share, so none of the user's
    ({"auto_compact_token_limit": 5_000}, 400_000, 400_000),  # not a valid limit
])
def test_a_share_of_the_users_own_holds_alone(monkeypatch, stored, limit, at):
    assert _limit(monkeypatch, **stored) == limit
    assert settings.auto_compact_tokens(1_000_000) == at
    row = {r["key"]: r for r in settings.get_settings(key_prefix="context.")}["context.auto_compact_token_limit"]
    if stored.get("auto_compact_token_limit") != 5_000:  # a row shows what is stored, valid or not
        assert row["value"] == limit


def test_the_token_limit_setting_takes_none_or_at_least_100000():
    check = next(s for s in settings.SETTINGS if s.key == "context.auto_compact_token_limit").validate
    assert check(0) is None and check(100_000) is None and check(1_000_000) is None
    assert check(-1) and check(99_999) and check(True) and check("400000")


def test_the_token_limit_costs_less_on_long_conversations():
    """Generated conversations on a window of 1M, against 80% of it alone."""
    uncached = Weights(read=1.25, write=1.25, write_hour=2.0, out=5.0)
    long = streams(_conversation("a", calls=257, start=30_000))  # to 800K
    short = streams(_conversation("a", calls=115, start=30_000))  # to 375K
    share, limit = tuning._threshold(80, 1_000_000), tuning._threshold(80, 1_000_000, 400_000)
    assert (share, limit) == (800_000 - 16_384, 400_000 - 16_384)
    assert tuning._threshold(80, WINDOW, 400_000) == tuning._threshold(80, WINDOW)
    for weights, saved in ((ANTHROPIC_WEIGHTS, 0.25), (uncached, 0.35)):
        def cost(conversations, at):
            return replay_compaction(conversations, at, 85_000, 30_000, 20_000, weights, weights.write)[0]
        assert cost(long, limit) < (1 - saved) * cost(long, share)
        assert cost(short, limit) == cost(short, share)


def test_the_replay_counts_the_token_limit_in_effect():
    calls = _conversation("a", calls=400, start=30_000)
    alone = advise_compaction(calls, window=1_000_000, current=80, weigh=_weigh)
    held = advise_compaction(calls, window=1_000_000, current=80, limit=400_000, weigh=_weigh)
    assert alone.limit == 0 and held.limit == 400_000
    assert held.cost < alone.cost
    assert held.curve == alone.curve  # a share the user sets holds without the default limit
    kept = advise_compaction(calls, window=1_000_000, current=80, limit=400_000, own_limit=400_000, weigh=_weigh)
    assert {p.cost for p in kept.curve} == {kept.cost}  # one of the user's own stays beside any share
    assert kept.best == 80


@pytest.mark.parametrize(("setting", "asked", "expected"), [
    ("5m", None, "short"), ("1h", None, "long"), ("1h", "short", "long"),
    ("1h", "none", "none"), ("5m", "long", "long"),
])
def test_the_cache_lifetime_setting_lengthens_only_a_plain_cache(monkeypatch, setting, asked, expected):
    monkeypatch.setattr(settings.user_config, "read_config",
                        lambda: {"models": {"prompt_cache_ttl": setting}})
    assert with_lifetime_setting(asked) == expected


def test_a_cache_is_refreshed_as_often_as_the_pauses_make_worthwhile():
    soon, never = [600.0] * 30, [float("inf")] * 30
    assert tuning.refreshes_for(soon, 0.1, 1.25) == 2
    assert tuning.refreshes_for(never, 0.1, 1.25) == 0
    assert tuning.refreshes_for([1800.0] * 30, 0.05, 1.25) == 6  # thirty minutes at most
    # one in five comes back: worth it only where reading the cache is cheap
    rare = [600.0] * 6 + [float("inf")] * 24
    assert tuning.refreshes_for(rare, 0.1, 1.25) == 2 and tuning.refreshes_for(rare[3:], 0.2, 1.25) == 0
    # with too few pauses, a quarter of what an expired cache costs
    assert tuning.refreshes_for([], 0.1, 1.25) == 2
    assert tuning.refreshes_for([], 1.0, 1.0) == 0


def test_a_long_tool_is_no_pause_and_an_open_conversation_not_a_lost_one():
    def call(ts, turn):
        return Call(ts=ts, stream="s", model="m", api="anthropic-messages", prompt=1, out=1, turn=turn)

    s = [call(0, "a"), call(900, "a"), call(1500, "b")]
    assert tuning.pauses([s], now=1600) == [600]
    assert tuning.pauses([s], now=9000) == [600, float("inf")]


def test_refreshed_caches_are_counted_in_the_five_minute_cost():
    away = _conversation("a", calls=80, grow=500, gap=10 * 60)
    now = away[-1].ts + 7200
    plain = advise_cache(away, current="5m", weigh=_weigh)
    kept = advise_cache(away, current="5m", weigh=_weigh, refreshed_until=now)
    assert kept.five_minutes < plain.five_minutes and kept.one_hour == plain.one_hour
