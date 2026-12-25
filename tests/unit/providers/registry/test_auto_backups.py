"""Auto: which models it may use, why it chose one, and who answers when that one fails."""
from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace

import pytest

from openprogram.models.auto_ref import AUTO_REF
from openprogram.models.listing import auto_model
from openprogram.models.providers.catalog.api_registry import ApiProviderSnapshot
from openprogram.models.providers.failures.errors import LLMError
from openprogram.models.providers.streaming.routing import AdaptiveModelRouter
from openprogram.models.providers.streams.stream_retry import ProviderStreamError
from openprogram.models.providers.structured_output import StructuredOutputCapabilities
from openprogram.models.providers.types import AssistantMessage, EventDone, EventStart, TextContent
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.conversation.session_settings import session_model
from tests.unit.providers.registry.test_auto_model import BIG, HARD, MID, MINI, enabled  # noqa: F401


@pytest.fixture
def left_out(monkeypatch):
    """The stored list of models Auto does not use."""
    stored: list[str] = []
    monkeypatch.setattr("openprogram.state.settings.setting_value", lambda key: list(stored))
    monkeypatch.setattr("openprogram.state.settings.set_setting", lambda key, value: stored.__setitem__(slice(None), value))
    return stored


def test_a_model_left_out_is_never_chosen(enabled, left_out):  # noqa: F811
    left_out[:] = ["other/other-opus"]
    assert auto_model.choose(HARD, record=False) is not BIG
    assert BIG not in auto_model.candidates()
    left_out[:] = ["other/other-opus", "acme/acme-mini", "acme/acme-one"]
    with pytest.raises(LLMError, match="models Auto may use"):
        auto_model.choose("hello", record=False)


def test_the_person_changes_what_auto_uses(enabled, left_out):  # noqa: F811
    auto_model.set_allowed(["acme/acme-one"], False)
    assert left_out == ["acme/acme-one"]
    listed = {row["id"]: row for row in auto_model.overview()}
    assert [listed[name]["class"] for name in ("acme-mini", "acme-one", "other-opus")] == ["fast", "balanced", "frontier"]
    assert listed["acme-mini"]["price_per_million"] == pytest.approx(0.6875)
    assert [row["id"] for row in auto_model.overview() if row["allowed"]] == ["acme-mini", "other-opus"]
    auto_model.set_allowed(["acme/acme-one"], True)
    assert left_out == []


def test_a_choice_says_why(enabled, left_out):  # noqa: F811
    assert auto_model.choice_for(HARD, record=False).why == "hard"
    assert auto_model.choice_for("hello", record=False).why == "easy"
    enabled.models = [MINI, BIG]
    assert auto_model.choice_for("what is this", images=True, record=False).why == "images"
    assert auto_model.choice_for("hello", context_tokens=300_000, record=False).why == "long"
    enabled.models = [MINI]
    assert auto_model.choice_for("hello", record=False).why == "only"


def _said(prompt, *, branch="main", context=0, monkeypatch=None):
    """Settle the model of a message on Auto, as a turn does."""
    monkeypatch.setattr(session_model, "_last_prompt_tokens", lambda *_: context)
    req = SimpleNamespace(session_id="s", branch_id=branch, user_text=prompt, attachments=None, model_override=AUTO_REF)
    session_model.settle_auto_model(req, AUTO_REF)
    return req


def _ended(req, status="completed", switch=None):
    """The turn's end as ``finalize_turn`` tells Auto of it."""
    from openprogram.runtime.conversation.turn_runtime.finalize import _tell_auto
    req.model_switch = switch
    _tell_auto(req, status)


def test_a_long_conversation_stays_on_a_stronger_model_that_has_it_cached(enabled, left_out, monkeypatch):  # noqa: F811
    assert _said(HARD, monkeypatch=monkeypatch).model_override == "other/other-opus"
    # The balanced model has done well: its score for an easy message is far above the strong one's.
    arm = enabled.store.get_or_init_arm("default", "auto:acme/acme-one", model="acme/acme-one", tier="balanced", dim=8)
    for _ in range(200):
        enabled.store.update_arm_posterior("default", arm.arm_id, model=arm.model, tier=arm.tier,
                                           features=[0.0] * arm.dim, reward=1.0, success=True)
    follow_up = _said("yes, do it", context=150_000, monkeypatch=monkeypatch)
    assert follow_up.model_override == "other/other-opus" and follow_up.auto_choice["why"] == "kept"
    # With nothing worth keeping in the cache, the message alone decides.
    assert _said("yes, do it", monkeypatch=monkeypatch).model_override == "acme/acme-one"


def test_a_conversation_does_not_move_between_two_models_of_a_class(enabled, left_out, monkeypatch):  # noqa: F811
    twin = MID.model_copy(update={"id": "acme-two"})
    enabled.models = [MID, twin]
    first = _said("Rename this function", monkeypatch=monkeypatch).model_override
    other = next(m for m in enabled.models if f"{m.provider}/{m.id}" != first)
    # The other one has done better since.
    for _ in range(20):
        arm = next(a for a in enabled.store.list_arms("default") if a.model == first)
        enabled.store.update_arm_posterior("default", arm.arm_id, model=arm.model, tier=arm.tier,
                                           features=[0.0] * arm.dim, reward=0.0, success=False)
    assert auto_model.choose("Rename that function too", record=False) is other
    assert _said("Rename that function too", monkeypatch=monkeypatch).model_override == first


@pytest.mark.parametrize("status, kept", [("completed", True), ("error", False)])
def test_a_model_that_wrote_no_reply_is_not_kept(enabled, left_out, monkeypatch, status, kept):  # noqa: F811
    enabled.models = [MID, MID.model_copy(update={"id": "acme-two"})]
    announced = []
    monkeypatch.setattr("openprogram.models.usage.prefix_fingerprint.expect_break",
                        lambda session, cause: announced.append((session, cause)))
    turn = _said("Rename this function", monkeypatch=monkeypatch)
    first = turn.model_override
    arm = next(a for a in enabled.store.list_arms("default") if a.model == first)
    for _ in range(40):
        enabled.store.update_arm_posterior("default", arm.arm_id, model=arm.model, tier=arm.tier,
                                           features=[0.0] * arm.dim, reward=0.0, success=False)
    _ended(turn, status)
    # The turn's end reaches the next message at once, not when the cache would have expired.
    assert (auto_model._last_model("s", "main") == first) is kept
    assert (auto_model._last_model("s", "main") is None) is not kept
    again = _said("Rename this function", context=20_000, monkeypatch=monkeypatch)
    assert (again.model_override == first) is kept and (again.auto_choice["why"] == "kept") is kept
    assert announced == ([] if kept else [("s", "model_switch")])


def test_a_failed_turn_leaves_the_model_of_another_branch(enabled, left_out, monkeypatch):  # noqa: F811
    main = _said("Rename this function", monkeypatch=monkeypatch)
    side = _said(HARD, branch="side", monkeypatch=monkeypatch)
    _ended(main, "error")
    assert auto_model._last_model("s", "side") == side.model_override != main.model_override
    # The branch reads what it shares with the conversation's last message.
    assert auto_model._last_model("s", "main") == side.model_override


@pytest.mark.parametrize("context, stays", [(2_000, False), (150_000, True)])
def test_an_easy_message_leaves_a_stronger_model_when_that_costs_less(enabled, left_out, monkeypatch, context, stays):  # noqa: F811
    """At 2,000 tokens the reply decides the cost, at 150,000 the conversation."""
    from openprogram.models.providers.types import ModelCost
    strong = BIG.model_copy(update={"cost": ModelCost(input=5.0, output=25.0, cache_read=0.5)})
    quick = MINI.model_copy(update={"cost": ModelCost(input=1.0, output=5.0, cache_read=0.1)})
    enabled.models = [quick, strong]
    assert _said(HARD, monkeypatch=monkeypatch).model_override == "other/other-opus"
    for ref, tier in (("acme/acme-mini", "fast"), ("other/other-opus", "frontier")):
        arm = enabled.store.get_or_init_arm("default", f"auto:{ref}", model=ref, tier=tier, dim=8)
        for _ in range(200):
            enabled.store.update_arm_posterior("default", arm.arm_id, model=ref, tier=tier,
                                               features=[0.0] * arm.dim, reward=1.0, success=True)
    assert auto_model.choose("yes, do it", record=False) is quick
    follow_up = _said("yes, do it", context=context, monkeypatch=monkeypatch)
    assert (follow_up.model_override == "other/other-opus") is stays


def test_a_hard_message_leaves_the_weaker_model(enabled, left_out, monkeypatch):  # noqa: F811
    assert _said("Rename this function", monkeypatch=monkeypatch).model_override != "other/other-opus"
    assert _said(HARD, context=50_000, monkeypatch=monkeypatch).model_override == "other/other-opus"


@pytest.mark.parametrize("status, kept", [("completed", True), ("cancelled", True), ("error", False)])
def test_the_cache_is_warm_from_the_end_of_the_turn(enabled, left_out, monkeypatch, status, kept):  # noqa: F811
    from openprogram.models.providers.streaming.routing import get_adaptive_model_router
    now = [1000.0]
    router = get_adaptive_model_router()
    router._clock = lambda: now[0]
    req = _said(HARD, monkeypatch=monkeypatch)
    now[0] += 360  # the turn ran tools for six minutes
    _ended(req, status)
    now[0] += 10
    assert (auto_model._last_model("s", "main") == "other/other-opus") is kept
    now[0] += 300
    assert auto_model._last_model("s", "main") is None


def test_a_refreshed_cache_keeps_the_model(enabled, left_out, monkeypatch):  # noqa: F811
    from openprogram.models.providers.streaming.routing import get_adaptive_model_router
    now = [1000.0]
    get_adaptive_model_router()._clock = lambda: now[0]
    _said(HARD, monkeypatch=monkeypatch)
    now[0] += 270
    auto_model.cache_read("s", "main", BIG)
    auto_model.cache_read("s", "main", MID)  # not the conversation's model: nothing changes
    now[0] += 200
    assert auto_model._last_model("s", "main") == "other/other-opus"
    now[0] += 200
    auto_model.cache_read("s", "main", BIG)
    assert auto_model._last_model("s", "main") is None


def test_two_branches_answer_for_their_own_model(enabled, left_out, monkeypatch):  # noqa: F811
    told = []
    from openprogram.models.providers.streaming import bandit_router
    router = bandit_router.get_bandit_model_router()
    monkeypatch.setattr(router, "record_outcome", lambda decision, **outcome: told.append(
        (decision.selected_arm.model, outcome["quality_score"])))
    main = _said("Rename this function", monkeypatch=monkeypatch)
    side = _said(HARD, branch="side", monkeypatch=monkeypatch)
    assert main.model_override != side.model_override
    assert auto_model._last_model("s", "main") == main.model_override
    _ended(main, "error")
    _ended(side)
    assert told == [(main.model_override, 0.1), (side.model_override, 0.9)]
    assert auto_model._last_model("s", "side") == side.model_override
    # A new branch reads the cache of the conversation it leaves.
    assert auto_model._last_model("s", "new") == side.model_override


def test_a_model_at_its_limit_is_not_chosen_again(enabled, left_out, monkeypatch):  # noqa: F811
    from openprogram.models.providers.streaming import bandit_router
    limits = AdaptiveModelRouter()
    monkeypatch.setattr(bandit_router, "get_adaptive_model_router", lambda: limits)
    limits.record_rate_limit(BIG.provider, BIG.id, 60)  # as ``failover`` records it
    assert auto_model.choose(HARD, record=False) is not BIG


@pytest.mark.parametrize("backup, tier, effort", [
    ({"fast": False, "thinking_levels": []}, None, None),
    ({"fast": True, "thinking_levels": ["low", "high"]}, "priority", "high"),
])
def test_a_backup_is_asked_with_its_own_speed_and_effort(monkeypatch, backup, tier, effort):
    monkeypatch.setattr("openprogram.models.providers.settings.fast.fast_capability", lambda _provider, _id, *, model: {
        "status": "supported" if model.fast else "unsupported", "source": "test"})
    chosen = MID.model_copy(update={"fast": True, "thinking_levels": []})
    other = BIG.model_copy(update=backup)
    sent = []
    _turn(monkeypatch, {MID.id: ProviderStreamError("overloaded", http_status=529, retryable=True)},
          model=chosen, backups=(other,), sent=sent, service_tier="priority", reasoning="medium")
    assert [(model, options.service_tier, options.reasoning) for model, options in sent] == [
        (MID.id, "priority", None), (BIG.id, tier, effort)]


def test_another_provider_comes_first_among_the_backups(enabled, left_out):  # noqa: F811
    assert auto_model._backups(MID, {"a": MINI, "b": MID, "c": BIG}) == [BIG, MINI]
    many = [BIG.model_copy(update={"id": f"m{number}", "provider": f"p{number}"}) for number in range(5)]
    backups = auto_model._backups(MID, {model.id: model for model in [MID, MINI, *many]})
    assert len(backups) == auto_model.MAX_BACKUPS and backups[-1] is MINI


def _turn(monkeypatch, answers, *, model=MID, backups=(BIG, MINI), rounds=1, breaker=None, sent=None, **options):
    """Stream ``rounds`` responses of one turn on Auto; ``answers`` maps a model id to its failure."""
    loop = importlib.import_module("openprogram.runtime.agent.loop")
    stream = importlib.import_module("openprogram.models.providers.streaming.stream")
    registry = importlib.import_module("openprogram.models.providers.catalog.api_registry")
    from openprogram.models.providers.failures import circuit_breaker, failover
    snapshot = ApiProviderSnapshot(object(), StructuredOutputCapabilities(), False)
    monkeypatch.setattr(registry, "resolve_api_provider_snapshot", lambda _model: snapshot)
    monkeypatch.setattr(failover, "resolve_fallback_models", lambda _model: [])
    shared = breaker or circuit_breaker.ProviderCircuitBreaker()
    monkeypatch.setattr(failover, "get_circuit_breaker", lambda: shared)
    monkeypatch.setattr(failover, "_record_switch", lambda *_: None)
    health = AdaptiveModelRouter()
    monkeypatch.setattr(failover, "get_adaptive_model_router", lambda: health)
    asked = []

    async def answer(_provider, candidate, _context, candidate_options, get_api_key=None):
        asked.append(candidate.id)
        if sent is not None:
            sent.append((candidate.id, candidate_options))
        failure = answers.get(candidate.id)
        if failure is not None:
            raise failure
        message = AssistantMessage(content=[TextContent(text="ok")], api=candidate.api, provider=candidate.provider,
                                   model=candidate.id, timestamp=1)
        yield EventStart(partial=message)
        yield EventDone(reason="stop", message=message)

    monkeypatch.setattr(stream, "stream_simple_with_provider", answer)
    config = AgentLoopConfig(model=model, backup_models=list(backups), convert_to_llm=lambda messages: messages,
                             **options)

    async def run():
        replies = []
        for _ in range(rounds):
            replies.append(await loop._stream_assistant_response(
                AgentContext(messages=[], tools=[]), config, None, loop._create_agent_stream(), None, None, snapshot))
        return replies

    return asyncio.run(run()), asked


@pytest.mark.parametrize("failure", [
    ProviderStreamError("overloaded", http_status=529, retryable=True),
    ProviderStreamError("invalid api key", http_status=401, retryable=False),
    ProviderStreamError("model not found", http_status=404, retryable=False),
])
def test_the_next_candidate_answers_without_the_fallback_setting(monkeypatch, failure):
    (reply,), asked = _turn(monkeypatch, {MID.id: failure})
    assert (reply.provider, reply.model) == (BIG.provider, BIG.id) and asked == [MID.id, BIG.id]
    assert [item["model"] for item in reply.failover] == [MID.id]


def test_the_rest_of_the_turn_starts_with_the_model_that_answered(monkeypatch):
    (_first, second), asked = _turn(
        monkeypatch, {MID.id: ProviderStreamError("overloaded", http_status=529, retryable=True)}, rounds=2)
    assert asked == [MID.id, BIG.id, BIG.id] and second.model == BIG.id and not second.failover


def test_a_model_that_failed_just_before_is_named_when_another_is_asked_first(monkeypatch):
    from openprogram.models.providers.failures.circuit_breaker import ProviderCircuitBreaker
    breaker = ProviderCircuitBreaker()
    for _ in range(3):
        breaker.record_failure(MID.provider, MID.id)
    (reply,), asked = _turn(monkeypatch, {}, breaker=breaker)
    assert MID.id not in asked and reply.model == asked[0]
    assert reply.failover == [{"provider": MID.provider, "model": MID.id, "reason": "circuit_open"}]


def test_a_reply_that_failed_on_every_model_names_each(monkeypatch):
    from openprogram.runtime.conversation.turn_runtime.error_path import _models_tried
    limit = ProviderStreamError("overloaded", http_status=529, retryable=True)
    refused = ProviderStreamError("invalid api key", http_status=401, retryable=False)
    with pytest.raises(Exception) as failed:
        _turn(monkeypatch, {MID.id: limit, BIG.id: refused, MINI.id: refused})
    req = SimpleNamespace(model_override="acme/acme-one", auto_choice={"tier": "balanced", "why": "ordinary"}, model_switch=None)
    said = _models_tried(req, failed.value)
    assert [item["reason"] for item in said["model_switch"]] == ["overloaded", "auth", "auth"]
    assert f"{said['provider']}/{said['model']}" == said["model_switch"][-1]["model"] != req.model_override
    # A model picked by name that failed alone says nothing more than its error.
    alone = ProviderStreamError("invalid api key", http_status=401, retryable=False)
    assert _models_tried(SimpleNamespace(model_override="acme/acme-one"), alone) == {}


def test_a_failed_choice_is_no_success_and_the_next_message_stays_with_the_one_that_answered(enabled, left_out, monkeypatch):  # noqa: F811
    told = []
    from openprogram.models.providers.streaming import bandit_router
    router = bandit_router.get_bandit_model_router()
    monkeypatch.setattr(router, "record_outcome", lambda _decision, **outcome: told.append(outcome["quality_score"]))
    monkeypatch.setattr(bandit_router, "get_bandit_model_router", lambda: router)
    auto_model.choice_for("Rename this function", session_id="moved")
    auto_model.learn("moved", answered=True, by="other/other-opus")
    assert told == [0.1] and auto_model._last_model("moved") == "other/other-opus"
    assert auto_model.answered_choice({"tier": "fast", "why": "easy"}, "other/other-opus")["why"] == "backup"
    assert auto_model.answered_choice({"tier": "fast", "why": "easy"}, None) == {"tier": "fast", "why": "easy"}


def test_a_turn_that_goes_on_keeps_its_model_and_has_backups(enabled, left_out):  # noqa: F811
    req = SimpleNamespace(session_id=None, user_text="x", attachments=None, model_override=AUTO_REF)
    session_model.settle_auto_model(req, AUTO_REF, saved_model={"provider": "acme", "id": "acme-one"})
    assert req.model_override == "acme/acme-one" and req.auto_choice["why"] == "begun"
    assert req.auto_choice["backups"] == ["other/other-opus", "acme/acme-mini"]


def test_a_model_call_inside_the_turn_has_the_same_backups(monkeypatch):
    from openprogram.runtime.agent.runtime import Runtime
    from openprogram.runtime.agent.turns import request
    runtime = Runtime(call=lambda *_a, **_k: "x")
    runtime.backup_models = [BIG, MINI]
    session, _ = runtime._open_agent_session(
        session_model=runtime.api_model, agent_tools=None, system_prompt="", loop_opts={}, model_call_budget=None,
        web_search_option=None, structured_format=None, stream_fn=None, context_transform=None)
    assert session.agent.backup_models == [BIG, MINI] and session.agent.answering_model is None
    monkeypatch.setattr(request, "get_turn_request", lambda: SimpleNamespace(
        model_switch={"answered": f"{MINI.provider}/{MINI.id}", "tried": []}))
    assert runtime._answering_backup() is MINI


def test_a_refused_message_is_not_offered_to_other_models(monkeypatch):
    from openprogram.models.providers.failures.failover import another_pick_helps
    assert not another_pick_helps(RuntimeError("blocked by content policy"))
    assert not another_pick_helps(RuntimeError("maximum context length is 200000 tokens"))


def test_the_turn_carries_the_choice_to_its_loop_and_its_reply(enabled, left_out, monkeypatch):  # noqa: F811
    from openprogram.interfaces.server.transcript.rows import _assistant_row
    from openprogram.runtime.conversation.turn_runtime.turn_tally import _note_switch
    req = SimpleNamespace(session_id=None, user_text=HARD, attachments=None, model_override=AUTO_REF)
    session_model.settle_auto_model(req, AUTO_REF)
    assert req.model_override == "other/other-opus" and req.auto_choice["why"] == "hard"
    assert [model.id for model in session_model.auto_backups(req, BIG)] == ["acme-one", "acme-mini"]
    # Another model runs the turn (a harness, a nested call): the backups are not its own.
    assert session_model.auto_backups(req, MID) == []
    _note_switch(req, SimpleNamespace(provider="acme", model="acme-one", failover=[
        {"provider": "other", "model": "other-opus", "reason": "overloaded"}]))
    _note_switch(req, SimpleNamespace(provider="acme", model="acme-one", failover=[]))
    assert req.model_switch == {"tried": [{"model": "other/other-opus", "reason": "overloaded"}], "answered": "acme/acme-one"}
    drawn = _assistant_row({"content": "hi", "provider": "acme", "model": "acme-one", "status": "completed",
                            "auto_choice": {"tier": "frontier", "why": "hard"},
                            "model_switch": req.model_switch["tried"]}, "r", 1.0, False)
    assert drawn["autoChoice"] == {"tier": "frontier", "why": "hard"}
    assert drawn["modelSwitch"] == [{"model": "other/other-opus", "reason": "overloaded"}]


def test_the_context_in_use_is_that_of_the_model_that_answered(monkeypatch):
    from openprogram.models.providers.catalog import models as catalog
    from openprogram.models.providers.types import Usage
    from openprogram.runtime.conversation import turn_runtime
    from openprogram.runtime.conversation.turn_runtime.turn_tally import _record_turn_end, _TurnTally
    monkeypatch.setattr(catalog, "get_model", lambda provider, model_id: next(
        (m for m in (MINI, MID, BIG) if (m.provider, m.id) == (provider, model_id)), None))
    monkeypatch.setattr("openprogram.runtime.context.token_accounting.tokens.known_context_window",
                        lambda model: model.context_window)
    sent = []
    req = SimpleNamespace(session_id="s", user_msg_id="u", model_override="other/other-opus", model_switch=None,
                          profile_snapshot={}, agent_id="main")

    def answered(model, failover):
        message = AssistantMessage(content=[TextContent(text="ok")], api="x", provider=model.provider, model=model.id,
                                   timestamp=1, usage=Usage(input=150_000, output=5), failover=failover)
        _record_turn_end(SimpleNamespace(message=message), _TurnTally(), req=req, on_event=sent.append,
                         ordered_blocks_out=None, model=BIG)
        return sent[-1]["data"]["model"], sent[-1]["data"]["context_window"]

    assert answered(BIG, []) == ("other/other-opus", 1_000_000)
    assert answered(MID, [{"provider": "other", "model": "other-opus", "reason": "overloaded"}]) == (
        "acme/acme-one", 200_000)
    # The turn's later responses name no failure: they started with the model that answered.
    assert answered(MID, []) == ("acme/acme-one", 200_000)
    # What the turn leaves behind: the conversation's model, and the window its next request is measured by.
    from openprogram.runtime.conversation.turn_runtime.finalize import model_that_answered
    assert model_that_answered(req) == "acme/acme-one"
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda _profile, ref: MID if ref == "acme/acme-one" else BIG)
    assert turn_runtime._resolve_finalize_context(req)[1] < 200_001
    # Outside Auto every round asks the chosen model first: when it writes the last response, the reply is its own.
    assert answered(BIG, []) == ("other/other-opus", 1_000_000)
    assert model_that_answered(req) == "other/other-opus" and turn_runtime._resolve_finalize_context(req)[1] > 200_001


@pytest.mark.parametrize("last, named, passed", [
    (BIG, "other-opus", None),  # the chosen model wrote the reply after all: it was not passed over
    (MID, "acme-one", [{"model": "other/other-opus", "reason": "overloaded"}]),
])
def test_a_reply_after_a_backup_names_the_model_that_wrote_its_last_response(last, named, passed):
    """A is picked by name and overloaded in the first round, where B answers with a tool call."""
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.turn_runtime.persistence import persist_assistant_message
    from openprogram.runtime.conversation.turn_runtime.turn_tally import _note_switch
    req = TurnRequest(session_id="s", user_text="x", agent_id="main", source="web", model_override="other/other-opus")
    _note_switch(req, SimpleNamespace(provider="acme", model="acme-one", failover=[
        {"provider": "other", "model": "other-opus", "reason": "overloaded"}]), BIG)
    _note_switch(req, SimpleNamespace(provider=last.provider, model=last.id, failover=[]), BIG)
    rows = []
    db = SimpleNamespace(append_message=lambda _session, row: rows.append(row))
    persist_assistant_message(
        db=db, req=req, session={}, usage={"input_tokens": 5, "output_tokens": 1}, final_text="done", history=[],
        tool_calls=[], _ordered_blocks=[], _agentic_tool_names={}, _placeholder_inserted=False, cancel_event=None,
        assistant_msg_id="a", user_msg_id="u")
    assert (rows[0]["model"], rows[0].get("model_switch")) == (named, passed)


def test_the_command_lists_and_changes_them(enabled, left_out, capsys):  # noqa: F811
    from openprogram.interfaces.cli.commands.providers.models import _cmd_auto
    assert _cmd_auto() == 0
    assert "frontier" in capsys.readouterr().out
    assert _cmd_auto(exclude=["other/other-opus"]) == 0 and left_out == ["other/other-opus"]
    assert _cmd_auto(exclude=["other/unknown"]) == 2 and left_out == ["other/other-opus"]
    assert _cmd_auto(allow_all=True) == 0 and left_out == []
