"""Auto: the model one message is answered by, chosen from the enabled ones.

The choice is the routing layer's (``providers.streaming.bandit_router``):
a complexity estimate of the message, each model's price and quality class,
and what earlier choices led to. This module gives it the models that can
answer now, with the class (``fast``, ``balanced``, ``frontier``) read from
the price in the model catalogue, or from the model's name when no price is
known, and turns the decision back into a ``Model``.

A turn keeps one model: tool rounds, compaction and nested calls run on the
model its message was given. Between turns a conversation stays on its last
model while the provider's prompt cache is warm and the scores are close.
"""
from __future__ import annotations

from collections import OrderedDict
import logging
import re
import threading
from typing import Any, Optional

_log = logging.getLogger(__name__)

WORKSPACE = "default"

#: The decision of each conversation's running turn, until the turn ends.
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

NO_MODEL = ("Auto found no model that can answer this message. Enable a model of a connected provider in "
            "Settings → Model Services, or pick a model.")
NO_IMAGE_MODEL = ("Auto found no enabled model that reads images. Enable one in Settings → Model Services, "
                  "or send the message without the image.")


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


def candidates(*, images: bool = False, context_tokens: int = 0) -> list[Any]:
    """The enabled chat models a message can go to now: of a provider that
    is signed in and within its limits, reading images when there are any,
    with a window the conversation fits. A provider at a limit counts only
    when no other can answer."""
    from openprogram.models.listing.listing import list_enabled_models
    from openprogram.models.listing.model_kinds import kind_of, serves_of
    from openprogram.models.listing.provider_views import picker_states
    from openprogram.models.providers.catalog.models import get_model

    rows = [row for row in list_enabled_models()
            if not kind_of(row) and not serves_of(row["id"]) and (row.get("vision") or not images)]
    states = picker_states([row["provider"] for row in rows])
    ready = [row for row in rows if _answers(states.get(row["provider"]))]
    if not ready:
        ready = [row for row in rows if (states.get(row["provider"]) or {}).get("state") == "rate_limited"]
    fitting = [row for row in ready
               if not context_tokens or not row["context_window"] or row["context_window"] > context_tokens * 1.1]
    found = (get_model(row["provider"], row["id"]) for row in fitting or ready)
    return [model for model in found if model is not None]


def _ref(model: Any) -> str:
    return f"{model.provider}/{model.id}"


def _decide(models: dict[str, Any], prompt: str, *, session_id: Optional[str], attachments: int, tools: int,
            turns: int, record: bool):
    from dataclasses import replace

    from openprogram.models.providers.streaming.bandit_router import get_bandit_model_router, make_policy_override
    from openprogram.models.providers.streaming.native_bandit import _apply_prefix_affinity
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
    if decision is None:
        # Thompson sampling keeps the whole penalty for a message above a
        # model's class however often the model has answered.
        policy = replace(make_policy_override(WORKSPACE, {"prefer_mesh_gpu": False, "algorithm": "thompson"}),
                         tiers=arms)
        decision = router.select_route(**fields, policy_override=policy)
    if decision is None:
        return None
    return _apply_prefix_affinity(decision, session_id=session_id, fallback_provider="")


def choose(prompt: str = "", *, session_id: Optional[str] = None, images: bool = False, attachments: int = 0,
           tools: int = 0, turns: int = 1, context_tokens: int = 0, record: bool = True) -> Any:
    """The ``Model`` that answers ``prompt``.

    ``record`` keeps the decision, so the turn's outcome teaches the next
    choice; without it nothing is stored (a title, a check). Raises
    ``LLMError`` when no enabled model can answer.
    """
    models = {_ref(model): model for model in candidates(images=images, context_tokens=context_tokens)}
    if not models:
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError
        raise LLMError(message=NO_IMAGE_MODEL if images and candidates() else NO_MODEL,
                       reason=ErrorReason.INVALID_REQUEST, retryable=False)
    decision = None
    try:
        decision = _decide(models, prompt, session_id=session_id, attachments=attachments, tools=tools,
                           turns=turns, record=record)
    except Exception:  # noqa: BLE001 - an unreadable routing store must not stop the message
        _log.warning("automatic model choice failed; using the first balanced model", exc_info=True)
    picked = models.get(decision.selected_arm.model) if decision is not None else None
    if picked is None:
        picked = next((model for model in models.values() if model_class(model)[0] == "balanced"),
                      next(iter(models.values())))
        decision = None
    if record:
        _remember(picked, decision, session_id)
    return picked


def _remember(picked: Any, decision: Any, session_id: Optional[str]) -> None:
    """Keep the choice for the turn's feedback and the next turn's choice."""
    try:
        from openprogram.models.providers.catalog.last_used import record_auto_choice
        from openprogram.models.providers.streaming.routing import get_adaptive_model_router

        record_auto_choice(picked.provider, picked.id)
        if not session_id:
            return
        router = get_adaptive_model_router()
        before = router.get_pinned_route(session_id)
        if before is not None and before != (picked.provider, picked.id):
            # Another model reads none of the cache the last one wrote.
            from openprogram.models.usage.prefix_fingerprint import expect_break
            expect_break(session_id, "model_switch")
        router.record_prefix_affinity(session_id, picked.provider, picked.id)
        with _awaiting_lock:
            _awaiting.pop(session_id, None)
            if decision is not None:
                _awaiting[session_id] = decision
                while len(_awaiting) > _MOST_AWAITING:
                    _awaiting.popitem(last=False)
    except Exception:  # noqa: BLE001 - the choice stands without its record
        _log.debug("automatic model choice not recorded", exc_info=True)


def learn(session_id: Optional[str], *, answered: bool) -> None:
    """Tell the router how the turn whose model it chose ended. Nothing for
    a turn on a model picked by name."""
    with _awaiting_lock:
        decision = _awaiting.pop(session_id, None) if session_id else None
    if decision is None:
        return
    try:
        from openprogram.models.providers.streaming.bandit_router import get_bandit_model_router
        cost = decision.est_tokens / 1000 * decision.selected_arm.unit_cost_per_1k
        get_bandit_model_router().record_outcome(decision, actual_cost_usd=cost, quality_score=0.9 if answered else 0.1)
    except Exception:  # noqa: BLE001 - the next choice is made without this outcome
        _log.debug("automatic model choice got no outcome", exc_info=True)


__all__ = ["candidates", "choose", "learn", "model_class"]
