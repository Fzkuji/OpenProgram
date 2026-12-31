from __future__ import annotations

import pytest

from openprogram.models.usage.reservation import plan_request_reservation
from openprogram.models.providers.types import Model, ModelCost
from openprogram.models.usage import recorder


class _Usage:
    input = 10
    output = 5
    cache_read = 0
    cache_write = 0
    cost = None


class _Message:
    usage = _Usage()


def _model(cost: ModelCost) -> Model:
    return Model(
        id="m", name="M", api="openai-completions", provider="community",
        base_url="https://example.invalid", cost=cost, max_tokens=100,
    )


def test_zero_catalog_price_is_known_and_unknown_price_is_not(monkeypatch) -> None:
    known_zero = _model(ModelCost(input=0, output=0, cache_read=0, cache_write=0,
                                  source="model_catalog"))
    unknown = _model(ModelCost())

    known_cost, known_source = recorder._cost_from_model(known_zero, _Usage())
    unknown_cost, unknown_source = recorder._cost_from_model(unknown, _Usage())

    assert known_source == "model_catalog"
    assert known_cost["cost_total"] == 0.0
    assert unknown_source == "unknown"
    assert unknown_cost["cost_total"] == 0.0


@pytest.mark.parametrize("dictionary", [False, True])
def test_cost_normalizes_streamed_usage_without_changing_counters(dictionary):
    from openprogram.models.providers.catalog.models import calculate_cost
    from openprogram.models.providers.types import Usage
    pricing = _model(ModelCost(input=2, output=4, cache_read=1, cache_write=3, source="configured"))
    counters = {"input": 10, "output": 5, "cache_read": 2, "cache_write": 3, "total_tokens": 20}
    usage = dict(counters) if dictionary else Usage(**counters)
    assert calculate_cost(pricing, usage) == pytest.approx(0.000051)
    actual = usage if dictionary else usage.model_dump()
    assert all(actual[key] == value for key, value in counters.items())
    assert actual["cost"]["total"] == pytest.approx(0.000051)


def test_request_reservation_uses_safe_input_bound_and_clamps_output() -> None:
    plan = plan_request_reservation(
        input_token_upper_bound=120,
        requested_max_output_tokens=100,
        remaining_token_budget=150,
        model=_model(ModelCost(input=2.0, output=4.0, cache_read=0, cache_write=0,
                               source="model_catalog")),
    )

    assert plan.input_token_upper_bound == 120
    assert plan.output_token_cap == 30
    assert plan.token_reservation == 150
    assert plan.cost_known is True
    assert plan.cost_reservation_microusd == 360


def test_an_unknown_price_refuses_no_request_and_a_plan_reserves_nothing() -> None:
    bounds = dict(input_token_upper_bound=10, requested_max_output_tokens=20, remaining_token_budget=None)
    unknown = plan_request_reservation(**bounds, model=_model(ModelCost()))
    assert unknown.allowed and not unknown.cost_known and unknown.cost_reservation_microusd is None

    priced = _model(ModelCost(input=8, output=40, cache_read=0, cache_write=0, source="model_catalog"))
    plan = plan_request_reservation(**bounds, model=priced.model_copy(update={"provider": "openai-codex"}))
    assert plan.allowed and plan.cost_known and plan.cost_reservation_microusd == 0


def test_a_call_is_charged_nothing_under_a_plan_and_unknown_without_a_price() -> None:
    from openprogram.models.providers.charges import charged_usd

    assert charged_usd("openai-codex", 12.5, "model_catalog") == 0
    assert charged_usd("xai-subscription", 0, "unknown") == 0
    assert charged_usd("openai", 0, "unknown") is None
    assert charged_usd("openai", 1.25, "model_catalog") == 1.25


def test_legacy_complete_price_without_source_is_known_but_partial_is_unknown() -> None:
    assert ModelCost(input=1, output=2, cache_read=0, cache_write=0).is_known()
    assert not ModelCost(input=1, output=2, cache_read=None, cache_write=0).is_known()


def test_request_reservation_rejects_zero_output_and_rounds_cost_up() -> None:
    priced = _model(ModelCost(input=0.1, output=0.1, cache_read=0, cache_write=0,
                              source="model_catalog"))
    empty = plan_request_reservation(input_token_upper_bound=10, requested_max_output_tokens=9,
                                     remaining_token_budget=10, model=priced)
    assert empty.allowed is False
    assert empty.reason_code == "quota.token_exhausted"
    plan = plan_request_reservation(input_token_upper_bound=1, requested_max_output_tokens=1,
                                    remaining_token_budget=None, model=priced)
    assert plan.cost_reservation_microusd == 1
