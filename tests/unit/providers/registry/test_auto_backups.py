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


def test_the_last_model_is_kept_while_its_cache_is_warm(enabled, left_out):  # noqa: F811
    first = auto_model.choice_for("Rename this function", session_id="s")
    again = auto_model.choice_for("Rename that function too", session_id="s")
    assert first.why != "kept"
    if again.model is first.model:
        assert again.why == "kept"


def test_another_provider_comes_first_among_the_backups(enabled, left_out):  # noqa: F811
    assert auto_model._backups(MID, {"a": MINI, "b": MID, "c": BIG}) == [BIG, MINI]
    many = [BIG.model_copy(update={"id": f"m{number}", "provider": f"p{number}"}) for number in range(5)]
    backups = auto_model._backups(MID, {model.id: model for model in [MID, MINI, *many]})
    assert len(backups) == auto_model.MAX_BACKUPS and backups[-1] is MINI


def _turn(monkeypatch, answers, *, model=MID, backups=(BIG, MINI), rounds=1, breaker=None):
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
    asked = []

    async def answer(_provider, candidate, _context, _options, get_api_key=None):
        asked.append(candidate.id)
        failure = answers.get(candidate.id)
        if failure is not None:
            raise failure
        message = AssistantMessage(content=[TextContent(text="ok")], api=candidate.api, provider=candidate.provider,
                                   model=candidate.id, timestamp=1)
        yield EventStart(partial=message)
        yield EventDone(reason="stop", message=message)

    monkeypatch.setattr(stream, "stream_simple_with_provider", answer)
    config = AgentLoopConfig(model=model, backup_models=list(backups), convert_to_llm=lambda messages: messages)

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


def test_the_command_lists_and_changes_them(enabled, left_out, capsys):  # noqa: F811
    from openprogram.interfaces.cli.commands.providers.models import _cmd_auto
    assert _cmd_auto() == 0
    assert "frontier" in capsys.readouterr().out
    assert _cmd_auto(exclude=["other/other-opus"]) == 0 and left_out == ["other/other-opus"]
    assert _cmd_auto(exclude=["other/unknown"]) == 2 and left_out == ["other/other-opus"]
    assert _cmd_auto(allow_all=True) == 0 and left_out == []
