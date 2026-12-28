"""Test thinking_spec — loading thinking config and translating levels.

Since Task 6 the config lives under provider.json's ``thinking`` key
(folded from the old standalone thinking.json). These tests exercise the
primary in-tree path; the legacy standalone fallback + DeprecationWarning
is covered by ``test_legacy_standalone_fallback``.
"""

import pytest

from openprogram.models.providers.catalog.enabled_models import _build_model_from_row, default_fast
from openprogram.models.providers.catalog.models import supports_xhigh
from openprogram.models.providers.settings import cache_spec
from openprogram.models.providers.settings.thinking_spec import (
    apply_thinking_fields,
    derive_thinking_fields,
    derive_thinking_levels,
    get_default_effort,
    get_model_variant,
    get_thinking_spec,
    invalidate_cache,
    normalize_reasoning_level,
    off_wire_value,
    thinks_on_its_own,
    translate_reasoning,
)
from openprogram.models.providers.types import Model


@pytest.fixture(autouse=True)
def clear_cache():
    invalidate_cache()
    yield
    invalidate_cache()


def test_load_anthropic():
    spec = get_thinking_spec("anthropic")
    assert spec["wire_format"] == "effort_string"
    assert "effort_map" in spec
    assert spec["default_effort"] == "high"


def test_load_google():
    spec = get_thinking_spec("google")
    assert spec["wire_format"] == "budget_tokens"
    assert "budget_map" in spec


def test_load_github_copilot_no_thinking():
    spec = get_thinking_spec("github-copilot")
    assert spec["wire_format"] == "none"


def test_load_nonexistent_provider_uses_fallback():
    spec = get_thinking_spec("nonexistent-provider")
    assert spec.get("_fallback") is True
    assert spec["wire_format"] == "effort_string"
    assert "low" in spec["effort_map"]
    assert "medium" in spec["effort_map"]
    assert "high" in spec["effort_map"]


def test_hyphen_to_underscore():
    spec = get_thinking_spec("openai-codex")
    assert spec["wire_format"] == "effort_string"
    assert spec["effort_map"]["xhigh"] == "xhigh"


def test_translate_anthropic_effort():
    assert translate_reasoning("anthropic", "claude-opus-4-8", "high") == "high"
    assert translate_reasoning("anthropic", "claude-opus-4-8", "minimal") == "low"
    assert translate_reasoning("anthropic", "claude-opus-4-8", "max") == "max"


def test_translate_google_budget():
    val = translate_reasoning("google", "gemini-2.5-pro", "high")
    assert val == 24576
    assert isinstance(val, int)
    # Gemini 3 takes a thinking level instead of a budget.
    assert translate_reasoning("google", "gemini-3-pro", "high") == "high"


def test_translate_openai_codex_direct_pass():
    assert translate_reasoning("openai-codex", "gpt-5.5", "xhigh") == "xhigh"
    assert translate_reasoning("openai-codex", "gpt-5.5", "max") == "xhigh"
    assert translate_reasoning("openai-codex", "gpt-5.5", "ultra") == "xhigh"
    assert translate_reasoning("openai-codex", "gpt-5.5", "persistent") == "xhigh"
    assert translate_reasoning("openai-codex", "gpt-6-luna", "max") == "max"
    assert translate_reasoning("openai-codex", "gpt-6-luna", "ultra") == "max"
    assert translate_reasoning("openai-codex", "gpt-6-luna", "persistent") == "max"
    for ultra_only in ("gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol"):
        assert translate_reasoning("openai-codex", ultra_only, "ultra") == "ultra"
        assert translate_reasoning("openai-codex", ultra_only, "persistent") == "ultra"
    assert translate_reasoning("openai-codex", "gpt-6.3-astra", "max") == "max"
    assert translate_reasoning("openai-codex", "gpt-6.3-astra", "ultra") == "ultra"
    assert translate_reasoning("openai-codex", "gpt-6.3-astra", "persistent") == "persistent"
    assert translate_reasoning("openai-responses", "gpt-6.3-astra", "persistent") == "xhigh"
    assert translate_reasoning("google", "gemini-3-flash", "persistent") == "high"


def test_translate_openai_completions_clamp():
    assert translate_reasoning("openai-completions", "o3", "xhigh") == "high"
    assert translate_reasoning("openai-completions", "o3", "max") == "high"


def test_xai_subscription_uses_its_own_model_specific_efforts():
    assert derive_thinking_levels("xai-subscription", "grok-4.6", True) == [
        "low", "medium", "high", "xhigh",
    ]
    assert translate_reasoning("xai-subscription", "grok-4.6", "xhigh") == "xhigh"
    assert derive_thinking_levels("xai-subscription", "grok-4.5", True) == [
        "low", "medium", "high",
    ]
    assert translate_reasoning("xai-subscription", "grok-4.5", "xhigh") == "high"


def test_an_effort_the_model_lacks_becomes_the_nearest_it_has():
    model = type("M", (), {
        "thinking_levels": ["low", "medium", "high"],
        "default_thinking_level": "medium",
    })()
    assert normalize_reasoning_level(model, "minimal") == "low"
    assert normalize_reasoning_level(model, "low") == "low"
    assert normalize_reasoning_level(model, "max") == "high"
    assert normalize_reasoning_level(model, "ultra") == "high"
    assert normalize_reasoning_level(model, "persistent") == "high"
    max_only = type("M", (), {
        "thinking_levels": ["low", "medium", "high", "xhigh", "max"],
        "default_thinking_level": "medium",
    })()
    assert normalize_reasoning_level(max_only, "ultra") == "max"
    assert normalize_reasoning_level(max_only, "persistent") == "max"
    ultra_only = type("M", (), {
        "thinking_levels": ["low", "medium", "high", "xhigh", "max", "ultra"],
        "default_thinking_level": "medium",
    })()
    assert normalize_reasoning_level(ultra_only, "persistent") == "ultra"
    gap = type("M", (), {"thinking_levels": ["low", "high"],
                         "default_thinking_level": "low"})()
    assert normalize_reasoning_level(gap, "medium") == "high"
    assert normalize_reasoning_level(model, "turbo") == "medium"


def test_translate_no_thinking_provider():
    assert translate_reasoning("github-copilot", "copilot-chat", "high") is None


def test_model_variant():
    # opus-4-7 override no longer carries "variant" after auto-update
    assert get_model_variant("anthropic", "claude-opus-4-8") is None


def test_derive_levels_reasoning_true():
    levels = derive_thinking_levels("anthropic", "claude-opus-4-8", True)
    assert "high" in levels
    assert "max" in levels
    assert len(levels) == 5  # low,medium,high,xhigh,max (from API caps)


def test_derive_levels_reasoning_false():
    levels = derive_thinking_levels("anthropic", "claude-opus-4-8", False)
    assert levels == []


def test_derive_levels_no_thinking_provider():
    levels = derive_thinking_levels("github-copilot", "copilot", True)
    assert levels == []


def test_derive_levels_model_override():
    levels = derive_thinking_levels("anthropic", "claude-opus-4-7", True)
    # opus-4-7 has effort_map override from API caps: low,medium,high,xhigh,max
    assert len(levels) == 5
    assert "xhigh" in levels


def test_default_effort():
    assert get_default_effort("anthropic") == "high"
    assert get_default_effort("openai-codex") == "xhigh"
    assert get_default_effort("google") == "medium"
    assert get_default_effort("github-copilot") is None


def test_reads_from_provider_json():
    """In-tree providers read the provider.json['thinking'] and ['cache'] blocks."""
    assert get_thinking_spec("anthropic")["wire_format"] == "effort_string"
    assert cache_spec.get_cache_spec("anthropic")["mode"] == "explicit"


def test_minimax_thinks_on_its_own():
    # Measured: a budget, an effort and no thinking field at all give MiniMax
    # the same thinking, so it offers no levels and nothing is sent.
    for pid in ("minimax", "minimax-cn", "minimax-cn-coding-plan", "minimax-coding-plan"):
        assert thinks_on_its_own(pid)
        assert derive_thinking_fields(pid, "MiniMax-M4", True) == ([], None, None)
        assert translate_reasoning(pid, "MiniMax-M4", "high") is None
        assert translate_reasoning(pid, "MiniMax-M4", "off") is None
    assert not thinks_on_its_own("anthropic")


def test_a_coding_plan_without_a_directory_reads_its_region_sibling():
    assert get_thinking_spec("minimax-cn-coding-plan") is get_thinking_spec("minimax-cn")
    assert get_thinking_spec("nonexistent-coding-plan").get("_fallback") is True


def test_saved_levels_go_for_a_provider_that_thinks_on_its_own():
    def model(provider, model_id, levels, default):
        return Model(id=model_id, name=model_id, api="anthropic-messages", provider=provider,
                     base_url="https://example.invalid/anthropic", reasoning=True,
                     thinking_levels=levels, default_thinking_level=default)
    models = {
        "minimax": model("minimax-cn-coding-plan", "MiniMax-M4", ["low", "medium", "high"], "medium"),
        "claude": model("anthropic", "claude-opus-4-6", ["low", "high"], "high"),
    }
    apply_thinking_fields(models)
    assert models["minimax"].thinking_levels == []
    assert models["minimax"].default_thinking_level is None
    assert models["claude"].thinking_levels == ["low", "high"]


@pytest.mark.parametrize("model_id", ["gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.3-astra"])
def test_openai_uses_openai_responses_thinking_spec(model_id):
    expected = ["minimal", "low", "medium", "high", "xhigh", "max"]
    assert derive_thinking_levels("openai", model_id, True) == expected
    assert derive_thinking_fields("openai", model_id, True) == (expected, "xhigh", None)
    assert translate_reasoning("openai", model_id, "xhigh") == "xhigh"
    assert translate_reasoning("openai", model_id, "max") == "xhigh"
    assert translate_reasoning("openai", model_id, "ultra") == "xhigh"


def test_openai_off_wire_values_match_responses_contract():
    assert translate_reasoning("openai", "gpt-6.1-terra", "off") == "none"
    assert translate_reasoning("openai", "gpt-6.2-sol", "off") is None
    assert translate_reasoning("openai", "gpt-6.3-astra", "off") is None


def test_fallback_provider_reads_api_thinking_spec():
    expected = ["minimal", "low", "medium", "high", "xhigh", "max"]
    assert translate_reasoning("unknown-provider", "gpt-6.1-terra", "xhigh", api="openai-responses") == "xhigh"
    assert derive_thinking_levels("unknown-provider", "gpt-6.1-terra", True, api="openai-responses") == expected
    assert derive_thinking_fields("unknown-provider", "gpt-6.1-terra", True, api="openai-responses") == (
        expected, "xhigh", None,
    )
    assert get_default_effort("unknown-provider", api="openai-responses") == "xhigh"
    assert get_model_variant("unknown-provider", "claude-opus-4-5-20251101", api="anthropic") == "budget"


def test_xai_shares_xai_subscription_thinking_spec():
    assert derive_thinking_levels("xai", "grok-4.6", True) == ["low", "medium", "high", "xhigh"]
    assert derive_thinking_fields("xai", "grok-4.6", True) == (
        ["low", "medium", "high", "xhigh"], "high", None,
    )
    assert translate_reasoning("xai", "grok-4.6", "xhigh") == "xhigh"
    assert derive_thinking_levels("xai", "grok-4.5", True) == ["low", "medium", "high"]
    assert translate_reasoning("xai", "grok-4.5", "xhigh") == "high"


@pytest.mark.parametrize("pid", ["google", "gemini-subscription", "google-gemini-cli"])
def test_gemini_3_providers_share_levels_and_valid_pro_default(pid):
    assert derive_thinking_fields(pid, "gemini-3.1-pro-preview", True) == (["low", "high"], "high", None)
    assert get_default_effort(pid, "gemini-3.1-pro-preview") == "high"
    assert derive_thinking_fields(pid, "gemini-3-flash-preview", True) == (
        ["minimal", "low", "medium", "high"], "medium", None,
    )
    assert translate_reasoning(pid, "gemini-3-flash-preview", "ultra") == "high"
    assert translate_reasoning(pid, "gemini-3.1-pro-preview", "high") == "high"
    assert translate_reasoning(pid, "gemini-3.1-pro-preview", "off") is None


def test_deepseek_explicit_empty_effort_map_does_not_fall_through():
    assert derive_thinking_fields("deepseek", "deepseek-reasoner", True) == ([], None, None)
    assert derive_thinking_fields("deepseek", "deepseek-chat", True) == ([], None, None)
    assert derive_thinking_fields("deepseek", "deepseek-v4-pro", True) == (
        ["minimal", "low", "medium", "high", "max"], "medium", None,
    )
    assert translate_reasoning("deepseek", "deepseek-v4-pro", "xhigh") == "max"
    assert derive_thinking_fields("github-copilot", "copilot", True) == ([], None, None)


@pytest.mark.parametrize("model_id", ["claude-opus-5", "claude-opus-5-5", "claude-sonnet-5", "claude-sonnet-5-5"])
def test_anthropic_5_models_omit_minimal_from_picker(model_id):
    assert derive_thinking_levels("anthropic", model_id, True) == ["low", "medium", "high", "xhigh", "max"]
    assert translate_reasoning("anthropic", model_id, "minimal") == "low"


def test_default_fast_covers_gpt6_opus5_and_speed_modes():
    assert default_fast("gpt-6.1-terra") is True
    assert default_fast("gpt-6.2-sol") is True
    assert default_fast("gpt-6.3-astra") is True
    assert default_fast("claude-opus-5") is True
    assert default_fast("claude-opus-5-5") is True
    assert default_fast("claude-sonnet-5-5") is False
    assert default_fast("custom-fast", speed_modes=[{"id": "fast"}]) is True
    assert default_fast("gpt-6.1-terra", speed_modes=[{"id": "flex"}]) is False
    model = _build_model_from_row(
        {"id": "gpt-6.1-terra", "name": "GPT-6.1 Terra", "fast": None},
        "openai",
        {"default": {"api": "openai-responses", "base_url": "https://api.openai.com/v1"}},
    )
    assert model.fast is True


def test_supports_xhigh_covers_newer_gpt_and_opus_models():
    def _m(provider, model_id, api):
        return Model(id=model_id, name=model_id, provider=provider, api=api, base_url="https://example.invalid")

    for mid in ("gpt-5.6", "gpt-6-sol", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.3-astra"):
        assert supports_xhigh(_m("openai", mid, "openai-responses")) is True
    for mid in ("claude-opus-4-7", "claude-opus-4-8", "claude-opus-5", "claude-opus-5-5"):
        assert supports_xhigh(_m("anthropic", mid, "anthropic-messages")) is True
    assert supports_xhigh(_m("anthropic", "claude-haiku-4-5-20251001", "anthropic-messages")) is False


def test_openai_codex_off_wire_values():
    assert off_wire_value("openai-codex", "gpt-6-luna", "openai-codex") == "none"
    assert derive_thinking_levels("openai-codex", "gpt-6-luna", True) == [
        "low", "medium", "high", "xhigh", "max",
    ]
    for mid in ("gpt-6-sol", "gpt-6.1-terra"):
        assert off_wire_value("openai-codex", mid, "openai-codex") == "none"
        assert derive_thinking_levels("openai-codex", mid, True) == [
            "low", "medium", "high", "xhigh", "max", "ultra",
        ]
    for mid in ("gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol"):
        assert off_wire_value("openai-codex", mid, "openai-codex") is None
        assert derive_thinking_levels("openai-codex", mid, True) == [
            "low", "medium", "high", "xhigh", "max", "ultra",
        ]
    assert off_wire_value("openai-codex", "gpt-6.3-astra", "openai-codex") is None
    assert derive_thinking_levels("openai-codex", "gpt-6.3-astra", True) == [
        "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
    ]
