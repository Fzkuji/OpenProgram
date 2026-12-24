"""Auto: the model one message is answered by, chosen from the enabled ones.

The choice is the routing layer's (``providers.streaming.bandit_router``):
a complexity estimate of the message, each model's price and quality class,
and what earlier choices led to. This module gives it the models that can
answer now, with the class (``fast``, ``balanced``, ``frontier``) read from
the price in the model catalogue, or from the model's name when no price is
known, and turns the decision back into a ``Model``.

A turn keeps one model: tool rounds, compaction and nested calls run on the
model its message was given. Between turns a branch stays on its last model
while the provider's prompt cache is warm (:func:`_stay`). When
the model fails before it wrote anything, the next of its ``Choice.backups``
answers, whether or not fallback models are set up, and the rest of the turn
stays on the one that answered.

The person can leave models out (setting ``auto_model.exclude``); a model
enabled later may be used until it is left out too.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import logging
import re
import threading
from typing import Any, Optional

_log = logging.getLogger(__name__)

WORKSPACE = "default"

#: The decision of each branch's running turn (:func:`_lane`), until the turn ends.
_awaiting: OrderedDict[str, Any] = OrderedDict()
_awaiting_lock = threading.Lock()
_MOST_AWAITING = 512

#: Dollars per million tokens (three parts input, one part output) up to
#: which a model is in the class.
_FAST_UP_TO = 2.0
_BALANCED_UP_TO = 8.0

#: Per class: price per 1k tokens when none is known, quality prior, and the
#: highest complexity the class is meant for (``state.bandit_routing``). An
#: ordinary message goes to a balanced model and a hard one to a frontier
#: model; a fast one answers when it is what is enabled, or has done well.
_CLASS = {"fast": (0.0008, 0.68, 0.20), "balanced": (0.004, 0.82, 0.45), "frontier": (0.015, 0.94, 1.0)}

_FAST_WORDS = frozenset({"mini", "nano", "flash", "haiku", "lite", "small", "fast", "instant", "air", "turbo",
                         "tiny", "spark", "highspeed"})
_FRONTIER_WORDS = frozenset({"opus", "pro", "max", "ultra", "fable", "large", "heavy"})

#: The classes in order, cheapest first.
CLASSES = tuple(_CLASS)

#: How many other models a message goes on to when the chosen one fails.
MAX_BACKUPS = 3

#: The output an answer is counted with when two models' costs are compared.
_REPLY_TOKENS = 1_000

EXCLUDE_SETTING = "auto_model.exclude"

NO_MODEL = {
    "message": "Auto found no model that can answer this message. Enable a model of a connected provider in "
               "Settings → Model Services, or pick a model.",
    "zh": "“自动”没有找到能回答这条消息的模型。请在“设置 → 模型服务”中启用一个已连接服务商的模型，或直接选择模型。",
}
NO_IMAGE_MODEL = {
    "message": "Auto found no enabled model that reads images. Enable one in Settings → Model Services, "
               "or send the message without the image.",
    "zh": "“自动”没有找到能读图片的已启用模型。请在“设置 → 模型服务”中启用一个，或去掉图片再发送。",
}
NO_ALLOWED_MODEL = {
    "message": "None of the models Auto may use can answer now. Allow more in Settings → Model Services → "
               "Behavior, or pick a model.",
    "zh": "“自动”可以使用的模型现在都不能回答。请在“设置 → 模型服务 → 行为”中允许更多模型，或直接选择模型。",
}


@dataclass(frozen=True)
class Choice:
    """The model Auto gives a message, why, and which ones answer when it fails.

    ``why`` is one of: ``easy``, ``ordinary``, ``hard`` (how demanding the
    message looks), ``kept`` (the conversation's last model, whose prompt
    cache is warm), ``images`` or ``long`` (only some models can take the
    message), ``only`` (no other model may answer), ``begun`` (a turn that a
    restart or a pause interrupted goes on with its model). A reply that a
    backup wrote has ``backup`` instead (:func:`answered_choice`).
    """

    model: Any
    tier: str
    why: str
    backups: list[Any] = field(default_factory=list)


def model_class(model: Any) -> tuple[str, float]:
    """``(class, dollars per 1k tokens)`` of a model."""
    from openprogram.models.providers.catalog.local import is_local_provider
    if is_local_provider(model.provider):
        return "fast", 0.0
    price_in, price_out = model.cost.input, model.cost.output
    if price_in or price_out:
        blended = (3 * float(price_in or 0) + float(price_out or 0)) / 4
        name = "fast" if blended <= _FAST_UP_TO else "balanced" if blended <= _BALANCED_UP_TO else "frontier"
        return name, blended / 1000
    words = set(re.split(r"[^a-z0-9]+", model.id.lower()))
    name = "fast" if words & _FAST_WORDS else "frontier" if words & _FRONTIER_WORDS else "balanced"
    return name, _CLASS[name][0]


def _answers(state: Optional[dict]) -> bool:
    if state is None or state["state"] not in ("ready", "unknown"):
        return False
    quota = state.get("quota")
    return quota is None or quota["left_fraction"] is None or quota["left_fraction"] > 0


def _chat_rows() -> list[dict[str, Any]]:
    from openprogram.models.listing.listing import list_enabled_models
    from openprogram.models.listing.model_kinds import kind_of, serves_of
    return [row for row in list_enabled_models() if not kind_of(row) and not serves_of(row["id"])]


def excluded() -> frozenset[str]:
    """The models, as ``provider/model``, the person does not let Auto use."""
    from openprogram.state.settings import setting_value
    stored = setting_value(EXCLUDE_SETTING)
    return frozenset(str(ref) for ref in stored) if isinstance(stored, list) else frozenset()


def set_allowed(refs: list[str], allowed: bool) -> frozenset[str]:
    """Let Auto use these models, or not. Returns what is left out now."""
    from openprogram.state.settings import set_setting
    left_out = excluded() - set(refs) if allowed else excluded() | set(refs)
    set_setting(EXCLUDE_SETTING, sorted(left_out))
    return left_out


def overview() -> list[dict[str, Any]]:
    """Every enabled chat model with its class, for the person who decides
    which ones Auto may use: cheapest class first, then by price."""
    from openprogram.models.listing.provider_views import picker_states
    from openprogram.models.providers.catalog.models import get_model

    rows, left_out = _chat_rows(), excluded()
    states = picker_states([row["provider"] for row in rows])
    listed = []
    for row in rows:
        model = get_model(row["provider"], row["id"])
        if model is None:
            continue
        tier, price = model_class(model)
        priced = bool(model.cost.input or model.cost.output)
        listed.append({
            "provider": model.provider, "id": model.id, "name": row.get("name") or model.id, "class": tier,
            "price_per_million": round(price * 1000, 4) if priced else None,
            "allowed": _ref(model) not in left_out, "ready": _answers(states.get(model.provider)),
        })
    listed.sort(key=lambda row: (CLASSES.index(row["class"]), row["price_per_million"] or 0.0, row["provider"], row["id"]))
    return listed


def candidates(*, images: bool = False, context_tokens: int = 0) -> list[Any]:
    """The enabled chat models a message can go to now: allowed to Auto, of a
    provider that is signed in and within its limits, reading images when there
    are any, with a window the conversation fits. A provider at a limit, and a
    model that failed several times just before, count only when no other can
    answer."""
    from openprogram.models.listing.provider_views import picker_states
    from openprogram.models.providers.catalog.models import get_model
    from openprogram.models.providers.failures.circuit_breaker import get_circuit_breaker

    left_out = excluded()
    rows = [row for row in _chat_rows()
            if (row.get("vision") or not images) and f"{row['provider']}/{row['id']}" not in left_out]
    states = picker_states([row["provider"] for row in rows])
    ready = [row for row in rows if _answers(states.get(row["provider"]))]
    if not ready:
        ready = [row for row in rows if (states.get(row["provider"]) or {}).get("state") == "rate_limited"]
    fitting = [row for row in ready
               if not context_tokens or not row["context_window"] or row["context_window"] > context_tokens * 1.1]
    breaker = get_circuit_breaker()
    working = [row for row in fitting or ready if breaker.is_available(row["provider"], row["id"])]
    found = (get_model(row["provider"], row["id"]) for row in working or fitting or ready)
    return [model for model in found if model is not None]


def _ref(model: Any) -> str:
    return f"{model.provider}/{model.id}"


def _decide(models: dict[str, Any], prompt: str, *, before: Optional[str], context_tokens: int, attachments: int,
            tools: int, turns: int, record: bool):
    from dataclasses import replace

    from openprogram.models.providers.streaming.bandit_router import get_bandit_model_router, make_policy_override
    from openprogram.state.bandit_routing import CascadeTierArm

    arms = []
    for ref, model in models.items():
        tier, price = model_class(model)
        arms.append(CascadeTierArm(
            arm_id="auto:" + re.sub(r"[^A-Za-z0-9_.:/@-]", "-", ref)[:180], model=ref, tier=tier,
            unit_cost_per_1k=price, quality_prior=_CLASS[tier][1], max_complexity=_CLASS[tier][2],
            provider=model.provider,
        ))
    router = get_bandit_model_router()
    fields = dict(workspace_id=WORKSPACE, prompt_text=prompt, requested_model="auto", endpoint="native.auto",
                  tools_count=tools, attachments_count=attachments, conversation_turns=turns,
                  available_models=list(models), dry_run=not record)
    # The tiers the owner set for routing come first, where they name enabled models.
    saved = router.store().get_policy(WORKSPACE, fallback_global=True)
    decision = None
    if saved is not None and saved.enabled and saved.tiers:
        decision = router.select_route(**fields)
        if decision is not None and decision.selected_arm.model not in models:
            decision = None
        if decision is not None:
            arms = list(saved.tiers)
    if decision is None:
        # Thompson sampling keeps the whole penalty for a message above a
        # model's class however often the model has answered.
        policy = replace(make_policy_override(WORKSPACE, {"prefer_mesh_gpu": False, "algorithm": "thompson"}),
                         tiers=arms)
        decision = router.select_route(**fields, policy_override=policy)
    return None if decision is None else _stay(decision, models, arms, before, context_tokens)


def _input_price(model: Any) -> float:
    """Dollars per thousand tokens of a request's input, estimated from the class when the price is unknown."""
    return float(model.cost.input) / 1000 if model.cost.input else model_class(model)[1]


def _next_cost(model: Any, context_tokens: int, *, cached: bool) -> float:
    """About what the next message costs on ``model``, in dollars: the conversation read, from the
    prompt cache or anew, and a reply of :data:`_REPLY_TOKENS`."""
    read = _input_price(model)
    write = float(model.cost.output) / 1000 if model.cost.output else read * 5
    if cached:
        read = float(model.cost.cache_read) / 1000 if model.cost.cache_read else read / 10
    return (context_tokens * read + _REPLY_TOKENS * write) / 1000


def _stay(decision: Any, models: dict[str, Any], arms: list[Any], before: Optional[str], context_tokens: int) -> Any:
    """``decision`` moved to the model ``before``, whose prompt cache holds the conversation.

    Among models of one class it always moves there. To a stronger model it
    does when the next message costs no more there, with the conversation read
    from the cache, than on the chosen model, which reads it anew; while the
    conversation's size is not known, when the scores are close. To a weaker
    one only when the message is not too demanding for it and the scores are
    close. A model at its limit has no score here and is not kept.
    """
    from dataclasses import replace

    from openprogram.state.bandit_routing import TIER_RANK
    if before not in models or decision.selected_arm.model == before:
        return decision
    scored = next((row for row in decision.scored_candidates if row["model"] == before), None)
    arm = next((arm for arm in arms if scored and arm.arm_id == scored["arm_id"]), None)
    if arm is None:
        return decision
    stronger = TIER_RANK.get(arm.tier, 1) - TIER_RANK.get(decision.selected_arm.tier, 1)
    close = decision.score - scored["score"] <= abs(decision.score) * 0.10 + 0.05
    if stronger < 0:
        stays = close and decision.complexity.score <= arm.max_complexity + 0.05
    elif stronger > 0:
        chosen = models[decision.selected_arm.model]
        stays = close if not context_tokens else (
            _next_cost(models[before], context_tokens, cached=True) <= _next_cost(chosen, context_tokens, cached=False))
    else:
        stays = True
    return replace(decision, selected_arm=replace(arm, model=before), score=scored["score"]) if stays else decision


def _lane(session_id: str, branch_id: Optional[str]) -> str:
    """A branch of a conversation, whose turns follow each other."""
    return f"{session_id}@{branch_id}" if branch_id else session_id


def _last_model(session_id: Optional[str], branch_id: Optional[str] = None) -> Optional[str]:
    """The model whose prompt cache the branch's last message wrote, or for a
    branch without one the conversation's last message."""
    if not session_id:
        return None
    from openprogram.models.providers.streaming.routing import get_adaptive_model_router
    router = get_adaptive_model_router()
    pinned = router.get_pinned_route(_lane(session_id, branch_id)) or router.get_pinned_route(session_id)
    return "/".join(pinned) if pinned else None


def _cache_lifetime_s(provider: str) -> float:
    """How long the provider keeps a prompt cache that is not read."""
    from openprogram.models.providers.settings.cache_spec import cache_mode, get_cache_spec, with_lifetime_setting
    if cache_mode(provider) == "explicit" and with_lifetime_setting(None) == "long":
        return 3600.0
    return float(get_cache_spec(provider).get("lifetime_seconds") or 300)


def _cache_written(session_id: str, branch_id: Optional[str], provider: str, model_id: str) -> None:
    """The branch's cache is with this model, from now on for as long as the provider keeps one."""
    from openprogram.models.providers.streaming.routing import get_adaptive_model_router
    router = get_adaptive_model_router()
    for key in {_lane(session_id, branch_id), session_id}:
        router.record_prefix_affinity(key, provider, model_id, ttl_s=_cache_lifetime_s(provider))


def _let_go(session_id: str, branch_id: Optional[str], failed: set[str]) -> None:
    """The branch does not stay on a model that ended its turn without a reply: the next message is
    given a model by its score alone. ``failed`` holds ``provider/model`` names."""
    from openprogram.models.providers.streaming.routing import get_adaptive_model_router
    from openprogram.models.usage.prefix_fingerprint import expect_break
    router = get_adaptive_model_router()
    held = [key for key in {_lane(session_id, branch_id), session_id}
            if "/".join(router.get_pinned_route(key) or ()) in failed]
    for key in held:
        router.forget_prefix_affinity(key)
    if held:
        # The next message may go to another model, which reads none of this one's cache.
        expect_break(session_id, "model_switch")


def cache_read(session_id: str, branch_id: Optional[str], model: Any) -> None:
    """A resting conversation's cache was refreshed (``conversation/cache_refresh.py``): it stays warm longer."""
    if _last_model(session_id, branch_id) == _ref(model):
        _cache_written(session_id, branch_id, model.provider, model.id)


def _why(picked: Any, decision: Any, models: dict[str, Any], *, images: bool, context_tokens: int,
         before: Optional[str]) -> str:
    if len(models) == 1:
        if images and len(candidates(context_tokens=context_tokens)) > 1:
            return "images"
        if context_tokens and len(candidates(images=images)) > 1:
            return "long"
        return "only"
    if before == _ref(picked):
        return "kept"
    score = decision.complexity.score if decision is not None else None
    if score is None:
        return "ordinary"
    return "easy" if score <= _CLASS["fast"][2] else "ordinary" if score <= _CLASS["balanced"][2] else "hard"


def _backups(picked: Any, models: dict[str, Any]) -> list[Any]:
    """Who answers when ``picked`` fails: another provider first, since a limit
    or an outage is mostly the provider's, then the nearest class."""
    at = CLASSES.index(model_class(picked)[0])
    others = [model for model in models.values() if model is not picked]
    others.sort(key=lambda model: (model.provider == picked.provider,
                                   abs(CLASSES.index(model_class(model)[0]) - at), model_class(model)[1]))
    # One of its own provider stays in the list: only the model itself may be the trouble.
    kept = others[:MAX_BACKUPS]
    own = next((model for model in others if model.provider == picked.provider), None)
    if own is not None and own not in kept:
        kept[-1] = own
    return kept


def choose(prompt: str = "", **options: Any) -> Any:
    """The ``Model`` that answers ``prompt``; see :func:`choice_for`."""
    return choice_for(prompt, **options).model


def choice_for(prompt: str = "", *, session_id: Optional[str] = None, branch_id: Optional[str] = None,
               images: bool = False, attachments: int = 0, tools: int = 0, turns: int = 1, context_tokens: int = 0,
               record: bool = True) -> Choice:
    """The model that answers ``prompt``, why, and its backups.

    ``record`` keeps the decision, so the turn's outcome teaches the next
    choice; without it nothing is stored (a title, a check). Raises
    ``LLMError`` when no enabled model can answer.
    """
    models = {_ref(model): model for model in candidates(images=images, context_tokens=context_tokens)}
    if not models:
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError
        refusal = NO_IMAGE_MODEL if images and candidates() else NO_ALLOWED_MODEL if excluded() else NO_MODEL
        raise LLMError(**refusal, reason=ErrorReason.INVALID_REQUEST, retryable=False)
    before = _last_model(session_id, branch_id)
    decision = None
    try:
        decision = _decide(models, prompt, before=before, context_tokens=context_tokens, attachments=attachments,
                           tools=tools, turns=turns, record=record)
    except Exception:  # noqa: BLE001 - an unreadable routing store must not stop the message
        _log.warning("automatic model choice failed; using the first balanced model", exc_info=True)
    picked = models.get(decision.selected_arm.model) if decision is not None else None
    if picked is None:
        picked = next((model for model in models.values() if model_class(model)[0] == "balanced"),
                      next(iter(models.values())))
        decision = None
    if record:
        _remember(picked, decision, session_id, branch_id, before)
    return Choice(picked, model_class(picked)[0],
                  _why(picked, decision, models, images=images, context_tokens=context_tokens, before=before),
                  _backups(picked, models))


def choice_of(model: Any, *, images: bool = False) -> Choice:
    """The choice of a turn that goes on with the model it began with: its
    message is not looked at again, and its backups are the models that can
    answer now."""
    try:
        others = {_ref(other): other for other in candidates(images=images) if _ref(other) != _ref(model)}
    except Exception:  # noqa: BLE001 - the turn has its model; it goes on without backups
        _log.debug("backups of a resumed turn not read", exc_info=True)
        others = {}
    return Choice(model, model_class(model)[0], "begun", _backups(model, others) if others else [])


def answered_choice(choice: dict, answered: Optional[str]) -> dict:
    """``tier`` and ``why`` as the reply's row keeps them. ``answered`` is the
    ``provider/model`` that wrote it when the chosen one failed."""
    if answered:
        from openprogram.models.providers.catalog.models import get_model, split_model_ref
        model = get_model(*split_model_ref(answered))
        return {"tier": model_class(model)[0] if model is not None else choice.get("tier"), "why": "backup"}
    return {"tier": choice.get("tier"), "why": choice.get("why")}


def _remember(picked: Any, decision: Any, session_id: Optional[str], branch_id: Optional[str],
              before: Optional[str]) -> None:
    """Keep the choice for the turn's feedback and the next turn's choice."""
    try:
        from openprogram.models.providers.catalog.last_used import record_auto_choice

        record_auto_choice(picked.provider, picked.id)
        if not session_id:
            return
        if before is not None and before != _ref(picked):
            # Another model reads none of the cache the last one wrote.
            from openprogram.models.usage.prefix_fingerprint import expect_break
            expect_break(session_id, "model_switch")
        _cache_written(session_id, branch_id, picked.provider, picked.id)
        lane = _lane(session_id, branch_id)
        with _awaiting_lock:
            _awaiting.pop(lane, None)
            if decision is not None:
                _awaiting[lane] = decision
                while len(_awaiting) > _MOST_AWAITING:
                    _awaiting.popitem(last=False)
    except Exception:  # noqa: BLE001 - the choice stands without its record
        _log.debug("automatic model choice not recorded", exc_info=True)


def learn(session_id: Optional[str], *, answered: Optional[bool], model: Optional[str] = None,
          by: Optional[str] = None, branch_id: Optional[str] = None) -> None:
    """Tell the router how the turn whose model it chose ended. Nothing for
    a turn on a model picked by name.

    ``answered`` is None for a turn the person stopped, which says nothing
    about the model. ``model`` is the ``provider/model`` that was chosen and
    ``by`` the one that answered in its place, which counts as a failure of
    the choice. The branch stays on the model whose cache the turn wrote, and
    that cache's lifetime runs from the turn's end; after a turn that failed
    it stays on none."""
    with _awaiting_lock:
        decision = _awaiting.pop(_lane(session_id, branch_id), None) if session_id else None
    if session_id and (by or model):
        try:
            if answered is False:
                _let_go(session_id, branch_id, {ref for ref in (by, model) if ref})
            else:
                provider, _, model_id = (by or model).partition("/")
                if by:
                    from openprogram.models.providers.catalog.last_used import record_auto_choice
                    record_auto_choice(provider, model_id)
                _cache_written(session_id, branch_id, provider, model_id)
        except Exception:  # noqa: BLE001 - the next choice is made without it
            _log.debug("the model that answered was not recorded", exc_info=True)
    if by and answered:
        answered = False
    if decision is None or answered is None:
        return
    try:
        from openprogram.models.providers.streaming.bandit_router import get_bandit_model_router
        cost = decision.est_tokens / 1000 * decision.selected_arm.unit_cost_per_1k
        get_bandit_model_router().record_outcome(decision, actual_cost_usd=cost, quality_score=0.9 if answered else 0.1)
    except Exception:  # noqa: BLE001 - the next choice is made without this outcome
        _log.debug("automatic model choice got no outcome", exc_info=True)


__all__ = ["CLASSES", "Choice", "answered_choice", "cache_read", "candidates", "choice_for", "choice_of", "choose", "excluded", "learn",
           "model_class", "overview", "set_allowed"]
