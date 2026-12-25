"""Auto: the model of one message, chosen from the enabled ones."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from openprogram.models.auto_ref import AUTO_PAIR, AUTO_REF
from openprogram.models.listing import auto_model
from openprogram.models.providers.catalog import last_used
from openprogram.models.providers.failures.errors import LLMError
from openprogram.models.providers.streaming.bandit_router import BanditModelRouter
from openprogram.models.providers.streaming.routing import AdaptiveModelRouter
from openprogram.models.providers.types import Model, ModelCost
from openprogram.runtime.conversation.session_settings import session_model
from openprogram.state.bandit_routing import BanditRoutingStore

HARD = ("Refactor the cache layer step by step: compare designs, analyse the race condition and the deadlock, "
        "verify the distributed consensus, audit security. ```python\nclass Pool:\n    async def get(self): return "
        "await raft.lock()\n``` ```sql\nSELECT * FROM wal\n``` 1. plan 2. optimise the mvcc attention kernel? ") * 2


def _model(provider, model_id, price=None, *, image=False, window=200_000):
    return Model(id=model_id, name=model_id, api="openai-completions", provider=provider, base_url="https://x.test",
                 cost=ModelCost(input=price[0], output=price[1]) if price else ModelCost(),
                 input=["text", "image"] if image else ["text"], context_window=window)


MINI = _model("acme", "acme-mini", (0.25, 2.0))
MID = _model("acme", "acme-one", (3.0, 15.0), image=True)
BIG = _model("other", "other-opus", (15.0, 75.0), image=True, window=1_000_000)


@pytest.fixture
def enabled(monkeypatch, tmp_path):
    """The enabled models and their providers' states, both settable."""
    from openprogram.models.listing import listing, provider_views
    from openprogram.models.providers.catalog import models as catalog
    world = SimpleNamespace(models=[MINI, MID, BIG], states={})
    monkeypatch.setattr(listing, "list_enabled_models", lambda: [
        {**listing._model_to_dict(m, True), "provider": m.provider} for m in world.models])
    monkeypatch.setattr(catalog, "get_model", lambda provider, model_id: next(
        (m for m in world.models if (m.provider, m.id) == (provider, model_id)), None))
    monkeypatch.setattr(provider_views, "picker_states", lambda ids: {
        provider: {"state": world.states.get(provider, "ready"), "quota": None} for provider in ids})
    store = BanditRoutingStore(tmp_path / "bandit.db")
    monkeypatch.setattr("openprogram.models.providers.streaming.bandit_router._DEFAULT_BANDIT_ROUTER",
                        BanditModelRouter(store))
    adaptive = AdaptiveModelRouter()
    monkeypatch.setattr("openprogram.models.providers.streaming.routing.get_adaptive_model_router", lambda: adaptive)
    monkeypatch.setattr("openprogram.models.providers.streaming.native_bandit.get_adaptive_model_router",
                        lambda: adaptive)
    monkeypatch.setattr(last_used, "record_auto_choice", lambda *_: None)
    world.store = store
    yield world
    store.close()


def test_the_class_comes_from_the_price_then_from_the_name():
    assert [auto_model.model_class(m)[0] for m in (MINI, MID, BIG)] == ["fast", "balanced", "frontier"]
    unpriced = [_model("plan", name) for name in ("claude-haiku-5", "claude-opus-5", "claude-sonnet-5")]
    assert [auto_model.model_class(m)[0] for m in unpriced] == ["fast", "frontier", "balanced"]


def test_a_hard_message_goes_to_a_stronger_model_than_an_ordinary_one(enabled):
    assert auto_model.choose("Rename this function", record=False) is not BIG
    assert auto_model.choose(HARD, record=False) is BIG


def test_an_image_or_a_long_conversation_leaves_out_models_that_cannot_take_it(enabled):
    assert MINI not in auto_model.candidates(images=True)
    assert auto_model.candidates(context_tokens=300_000) == [BIG]
    # Nothing fits: the message still goes out, and compaction makes room.
    enabled.models = [MINI, MID]
    assert auto_model.candidates(context_tokens=300_000) == [MINI, MID]


def test_only_providers_that_can_answer_now_are_asked(enabled):
    enabled.states = {"acme": "signed_out"}
    assert auto_model.choose("hello", record=False) is BIG
    enabled.states = {"acme": "rate_limited", "other": "no_credit"}
    assert auto_model.choose("hello", record=False).provider == "acme"
    enabled.states = {"acme": "signed_out", "other": "no_credit"}
    with pytest.raises(LLMError, match="Auto found no model"):
        auto_model.choose("hello", record=False)


def test_no_model_reads_the_image(enabled):
    enabled.models = [MINI]
    with pytest.raises(LLMError, match="reads images"):
        auto_model.choose("what is this", images=True, record=False)


def test_an_image_model_never_answers_a_chat(enabled):
    enabled.models = [MID, _model("acme", "gpt-image-1", (5.0, 40.0)), _model("acme", "text-embedding-3-small")]
    assert auto_model.candidates() == [MID]


def test_a_turn_teaches_the_router_once(enabled):
    picked = auto_model.choose("hello", session_id="s1")
    auto_model.learn("s1", answered=True)
    auto_model.learn("s1", answered=False)
    pulls = {arm.model: arm.pulls for arm in enabled.store.list_arms("default")}
    assert pulls[f"{picked.provider}/{picked.id}"] == 1 and sum(pulls.values()) == 1


def test_a_store_that_fails_still_gives_a_model(enabled, monkeypatch):
    monkeypatch.setattr(auto_model, "_decide", lambda *_, **__: 1 / 0)
    assert auto_model.choose("hello", record=False) is MID


def test_the_turn_keeps_one_model(enabled):
    req = SimpleNamespace(session_id=None, user_text="hello", attachments=None, model_override=AUTO_REF)
    ref = session_model.settle_auto_model(req, AUTO_REF)
    assert ref == req.model_override and ref != AUTO_REF
    assert session_model.settle_auto_model(req, ref) == ref


def test_a_resumed_turn_takes_the_model_of_its_checkpoint():
    req = SimpleNamespace(session_id=None, user_text="hello", attachments=None, model_override=AUTO_REF)
    saved = {"provider": "acme", "id": "acme-one"}
    assert session_model.settle_auto_model(req, AUTO_REF, saved_model=saved) == "acme/acme-one"
    assert session_model.settle_auto_model(req, "other/other-opus", saved_model=saved) == "other/other-opus"


def test_a_paused_turn_goes_on_with_its_model_when_its_agent_is_on_auto(enabled, monkeypatch):
    """The stored request names no model: the branch has none of its own."""
    from openprogram.models.providers.types import AgentTool
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation import turn_runtime as dispatcher
    from openprogram.runtime.conversation.turn_runtime import loop_runner
    from openprogram.runtime.execution.admission_input.runtime_contract import validate_runtime_contract

    monkeypatch.setattr(session_model, "read_session_chat_model", lambda _sid: (None, None))
    monkeypatch.setattr(session_model, "new_session_chat_model", lambda _agent=None: AUTO_PAIR)
    monkeypatch.setattr(dispatcher, "_load_agent_profile", lambda *_: {})
    monkeypatch.setattr(dispatcher, "_resolve_model", lambda _profile, override: next(
        m for m in enabled.models if f"{m.provider}/{m.id}" == override))
    tool = AgentTool(name="read", label="read", description="read", parameters={"type": "object"}, execute=lambda *_: None)
    monkeypatch.setattr(loop_runner, "_resolve_tools", lambda *_, **__: [tool])
    monkeypatch.setattr("openprogram.runtime.context.prompt_assembly.components.build_system_prompt",
                        lambda *_, **__: "system")

    def turn(**fields):
        request = TurnRequest("paused", HARD, "main", "web", **fields)
        request._execution_revision_id = "test-revision"
        return request

    saved = loop_runner.resolve_agent_runtime(turn(model_override=AUTO_REF))[-1]
    assert saved["model"]["id"] == BIG.id
    again = turn()
    resumed = loop_runner.resolve_agent_runtime(again, saved_runtime_contract=saved)[-1]
    validate_runtime_contract(saved, resumed)
    assert again.model_override == "other/other-opus" and again.auto_choice["why"] == "begun"


def test_a_model_an_outside_agent_calls_auto_is_not_auto():
    from openprogram.models.auto_ref import is_auto_pick
    assert is_auto_pick(*AUTO_PAIR) and is_auto_pick(None, AUTO_REF)
    assert not is_auto_pick("cursor-harness", "auto") and not is_auto_pick("auto", "acme/acme-one")


def test_a_runtime_asked_for_auto_runs_a_named_model(enabled, monkeypatch):
    from openprogram.runtime.agent.runtime import factory
    from openprogram.runtime.agent_registry import runtime_registry
    monkeypatch.setattr(factory, "_api_routed_runtime", lambda provider, model, **_: (provider, model))
    monkeypatch.setattr("openprogram.models.providers.catalog.initialization.initialize_provider_runtime",
                        lambda: SimpleNamespace(mode="live"))
    named = {(model.provider, model.id) for model in (MINI, MID, BIG)}
    assert factory.create_runtime(*AUTO_PAIR) in named
    agent = SimpleNamespace(id="a", model=SimpleNamespace(provider="auto", id="auto"))
    assert runtime_registry._model_for(agent) in named


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text("{}", encoding="utf-8")
    os.chmod(path, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: path)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: path)
    monkeypatch.setattr("openprogram.state.user.config.read_config",
                        lambda: json.loads(path.read_text(encoding="utf-8")))
    monkeypatch.setattr("openprogram.state.user.config.write_config",
                        lambda cfg: path.write_text(json.dumps(cfg), encoding="utf-8"))
    monkeypatch.setattr(last_used, "_newest_session_model", lambda: None)
    monkeypatch.setattr(last_used, "_release_default_agent_model", lambda: None)
    return path


def test_new_conversations_start_on_auto_and_background_work_on_a_model(config):
    last_used.record_last_used_model("acme", "acme-one")
    last_used.record_last_used_model("auto", "auto")
    assert last_used.read_last_pick() == AUTO_PAIR
    assert last_used.read_last_used_model() == ("acme", "acme-one")
    # The same model picked by name again ends Auto.
    last_used.record_last_used_model("acme", "acme-one")
    assert last_used.read_last_pick() == ("acme", "acme-one")


def test_auto_before_any_model_was_picked_keeps_the_first_one_it_chose(config):
    last_used.record_last_used_model("auto", "auto")
    assert last_used.read_last_used_model() is None
    last_used.record_auto_choice("acme", "acme-one")
    last_used.record_auto_choice("other", "other-opus")
    assert last_used.read_last_used_model() == ("acme", "acme-one")
    assert last_used.read_last_pick() == AUTO_PAIR
    # Disabling that model leaves Auto in place.
    last_used.forget_last_used_model()
    assert last_used.read_last_used_model() is None and last_used.read_last_pick() == AUTO_PAIR


def test_the_reply_row_names_its_model():
    from openprogram.interfaces.server.transcript.rows import _assistant_row
    row = {"content": "hi", "provider": "acme", "model": "acme-one", "status": "completed"}
    assert _assistant_row(row, "r1", 1.0, False)["modelRef"] == "acme/acme-one"
    assert "modelRef" not in _assistant_row({"content": "hi", "model": "acme-one"}, "r1", 1.0, False)
