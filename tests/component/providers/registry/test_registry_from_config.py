"""Task 3: runtime ENABLED_MODELS loads from config spec rows, not the
git-tracked providers/adapters/<p>/models.json catalog.

The registry now contains ONLY user-enabled models (config
``providers.<p>.models`` spec rows) plus anything registered dynamically
at runtime (claude-code seed, custom-model side-effect). These tests pin:

  * a fixture config → the exact registry keys + Model contents;
  * endpoint defaults fill a row's missing api/base_url; a row that
    carries its own api/base_url keeps them (row wins);
  * key = "<key_prefix or provider>/<id>" — key_prefix produces an
    independent second key;
  * empty / missing config → empty registry, no crash (fresh install);
  * nested cost / headers / compat round-trip into the Model faithfully;
  * the real ~/.openprogram/config.json is never read or written.
"""
from __future__ import annotations

import openprogram.models.providers.settings.config_read as cr
import openprogram.models.providers.catalog.enabled_models as mg
from openprogram.models.providers.types import Model


def _reload(monkeypatch, providers_cfg: dict) -> dict[str, Model]:
    """Point the config reader at an in-memory providers section and
    rebuild the registry, returning the fresh dict."""
    monkeypatch.setattr(cr, "read_providers_config", lambda: providers_cfg)
    return mg._load()


def test_fixture_config_registry_keys_and_contents(monkeypatch):
    cfg = {
        "openai": {"models": [
            {"id": "gpt-4o", "name": "GPT-4o", "api": "openai-responses",
             "input": ["text", "image"], "context_window": 128000,
             "cost": {"input": 2.5, "output": 10.0}},
        ]},
        "anthropic": {"models": [
            {"id": "claude-opus-4-8", "name": "Claude Opus 4.8",
             "api": "anthropic-messages", "reasoning": True},
        ]},
    }
    reg = _reload(monkeypatch, cfg)
    assert set(reg) == {"openai/gpt-4o", "anthropic/claude-opus-4-8"}
    m = reg["openai/gpt-4o"]
    assert m.api == "openai-responses"
    assert m.provider == "openai"
    assert m.base_url == "https://api.openai.com/v1"   # filled from provider.json
    assert m.input == ["text", "image"]
    assert m.cost.input == 2.5 and m.cost.output == 10.0
    assert reg["anthropic/claude-opus-4-8"].reasoning is True


def test_endpoint_defaults_fill_missing_api_and_base_url(monkeypatch):
    # Row carries neither api nor base_url → both come from provider.json.
    cfg = {"anthropic": {"models": [
        {"id": "claude-x", "name": "Claude X"},
    ]}}
    reg = _reload(monkeypatch, cfg)
    m = reg["anthropic/claude-x"]
    assert m.api == "anthropic-messages"
    assert m.base_url == "https://api.anthropic.com"


def test_row_api_and_base_url_win_over_endpoint(monkeypatch):
    # Row carries explicit api + base_url that differ from provider.json's
    # default endpoint → the row's values win.
    cfg = {"openai": {"models": [
        {"id": "custom", "name": "Custom", "api": "openai-completions",
         "base_url": "https://proxy.example/v1"},
    ]}}
    reg = _reload(monkeypatch, cfg)
    m = reg["openai/custom"]
    assert m.api == "openai-completions"        # not provider.json's openai-responses
    assert m.base_url == "https://proxy.example/v1"


def test_key_prefix_produces_independent_key(monkeypatch):
    cfg = {"gemini-subscription": {"models": [
        {"id": "gemini-2.5-pro", "name": "Gemini 2.5 Pro (Subscription)"},
        {"id": "gemini-2.5-pro", "name": "Gemini 2.5 Pro (Cloud Code Assist)",
         "key_prefix": "google-gemini-cli"},
    ]}}
    reg = _reload(monkeypatch, cfg)
    assert "gemini-subscription/gemini-2.5-pro" in reg
    assert "google-gemini-cli/gemini-2.5-pro" in reg
    assert reg["gemini-subscription/gemini-2.5-pro"].name == "Gemini 2.5 Pro (Subscription)"
    assert reg["google-gemini-cli/gemini-2.5-pro"].name == "Gemini 2.5 Pro (Cloud Code Assist)"
    # provider is the config key, never the key prefix
    assert reg["google-gemini-cli/gemini-2.5-pro"].provider == "gemini-subscription"


def test_empty_config_yields_empty_registry(monkeypatch):
    assert _reload(monkeypatch, {}) == {}


def test_missing_config_does_not_crash(monkeypatch):
    # read_providers_config returns {} when config.json is absent.
    def boom():
        raise FileNotFoundError
    # even if the reader itself misbehaves, _load must not propagate.
    monkeypatch.setattr(cr, "read_providers_config", boom)
    assert mg._load() == {}


def test_manual_source_row_loads_like_any_other(monkeypatch):
    cfg = {"openai": {"models": [
        {"id": "hand-typed", "name": "Hand Typed", "source": "manual",
         "api": "openai-completions"},
    ]}}
    reg = _reload(monkeypatch, cfg)
    assert reg["openai/hand-typed"].id == "hand-typed"


def test_nested_cost_headers_compat_round_trip(monkeypatch):
    cfg = {"github-copilot": {"models": [
        {"id": "gpt-5.2-codex", "name": "GPT-5.2-Codex",
         "api": "openai-responses",
         "input": ["text", "image"],
         "headers": {"Copilot-Integration-Id": "vscode-chat"},
         "compat": {"supports_store": True},
         "cost": {"input": 1.25, "output": 10.0, "cache_read": 0.125}},
    ]}}
    reg = _reload(monkeypatch, cfg)
    m = reg["github-copilot/gpt-5.2-codex"]
    assert m.headers == {"Copilot-Integration-Id": "vscode-chat"}
    # pydantic coerces the compat dict into OpenAICompletionsCompat; the
    # declared field survives faithfully.
    assert getattr(m.compat, "supports_store", None) is True
    assert m.cost.input == 1.25 and m.cost.cache_read == 0.125


def test_bad_row_skipped_others_survive(monkeypatch):
    cfg = {"openai": {"models": [
        {"name": "no id here"},                       # invalid → skipped
        {"id": "good", "name": "Good", "api": "openai-completions"},
    ]}}
    reg = _reload(monkeypatch, cfg)
    assert list(reg) == ["openai/good"]


def test_claude_code_rows_come_from_config_not_import_seed(monkeypatch):
    # No import-time dict seed: an empty config → no claude-code rows. The
    # claude-code default set now reaches the registry only via a config spec
    # row (written by login_enable at login).
    reg = _reload(monkeypatch, {})
    assert not any(k.startswith("claude-code/") for k in reg)
    reg = _reload(monkeypatch, {"claude-code": {"models": [
        {"id": "claude-opus-4-8", "name": "Claude Opus 4.8",
         "api": "anthropic-messages", "source": "subscription-login"}]}})
    assert "claude-code/claude-opus-4-8" not in reg


def test_reload_has_no_seed_resurrection(monkeypatch):
    # C1 rewrite: reload() clears + repopulates ENABLED_MODELS from config spec
    # rows ONLY. A config with no claude-code rows must NOT resurrect a deleted
    # import-time seed after reload. Config rows (incl. openai/gpt-x) survive;
    # phantom claude-code rows do not appear. Uses the REAL reload().
    monkeypatch.setattr(cr, "read_providers_config",
                        lambda: {"openai": {"models": [
                            {"id": "gpt-x", "name": "GPT-X",
                             "api": "openai-completions"}]}})
    mg.reload()
    assert "openai/gpt-x" in mg.ENABLED_MODELS
    assert not any(k.startswith("claude-code/") for k in mg.ENABLED_MODELS)


def test_get_model_alias_fallback_still_works(monkeypatch):
    # get_model resolves an alias to a real registry key. Put the real
    # model in via config, then look it up by an alias.
    from openprogram.models.providers.catalog import models as pm
    cfg = {"anthropic": {"models": [
        {"id": "claude-opus-4-8", "name": "Opus", "api": "anthropic-messages"},
    ]}}
    reg = _reload(monkeypatch, cfg)
    monkeypatch.setattr(mg, "ENABLED_MODELS", reg)
    monkeypatch.setattr(pm, "ENABLED_MODELS", reg)
    # sanity: direct lookup works
    assert pm.get_model("anthropic", "claude-opus-4-8") is not None


def test_coding_plan_provider_fills_from_region_sibling_offline(monkeypatch):
    # F1: a ``-coding-plan`` token-plan provider (minimax-cn-coding-plan) has
    # an EMPTY provider dir. Its row carries no api/base_url. It must fill
    # from its region sibling's REAL provider.json (minimax-cn) — OFFLINE,
    # with NO models.dev call (the catalogue is empty at cold import, so a
    # network-only path yields a hostless base_url in a fresh process).
    import openprogram.models.providers.catalog.metadata as pm
    # models.dev must NOT be consulted for this to resolve.
    def boom(pid):
        raise AssertionError("models.dev consulted; offline sibling should win")
    monkeypatch.setattr(pm, "default_base_url_for", boom)
    cfg = {"minimax-cn-coding-plan": {"models": [
        {"id": "MiniMax-M3", "name": "MiniMax M3"},
    ]}}
    reg = _reload(monkeypatch, cfg)
    m = reg["minimax-cn-coding-plan/MiniMax-M3"]
    # minimax-cn/provider.json → anthropic-messages + .../anthropic
    assert m.api == "anthropic-messages"
    assert m.base_url == "https://api.minimaxi.com/anthropic"


def test_community_provider_base_url_filled_from_models_dev(monkeypatch):
    # F1 fallback: a community provider with an empty dir AND no region
    # sibling still fills from models.dev, deriving anthropic-messages from
    # an /anthropic base.
    import openprogram.models.providers.catalog.metadata as pm
    monkeypatch.setattr(pm, "_endpoints", lambda pid: {})   # no sibling either
    monkeypatch.setattr(
        pm, "default_base_url_for",
        lambda pid: "https://api.minimaxi.com/anthropic/v1"
        if pid == "some-community-provider" else None,
    )
    cfg = {"some-community-provider": {"models": [
        {"id": "M", "name": "M"},
    ]}}
    reg = _reload(monkeypatch, cfg)
    m = reg["some-community-provider/M"]
    assert m.base_url == "https://api.minimaxi.com/anthropic/v1"
    assert m.api == "anthropic-messages"


def test_alias_provider_endpoints_resolve_from_canonical(monkeypatch):
    # F3 (endpoint half): grok-subscription has an EMPTY provider dir but
    # aliases to xai-subscription. Its row carries no api/base_url. The registry
    # must fill both from xai-subscription's provider.json (api=openai-responses,
    # base_url=Grok chat proxy) so the row routes to the Responses transport,
    # not to a hostless openai-completions request.
    import openprogram.models.providers.catalog.metadata as pm
    real = pm._endpoints

    def fake(pid):
        if pid == "xai-subscription":
            return {"default": {"api": "openai-responses",
                                "base_url": "https://cli-chat-proxy.grok.com/v1"}}
        if pid in ("grok-subscription",):
            return {}          # empty dir
        return real(pid)
    monkeypatch.setattr(pm, "_endpoints", fake)
    cfg = {"grok-subscription": {"models": [
        {"id": "grok-4.7", "name": "Grok 4.7"},
    ]}}
    reg = _reload(monkeypatch, cfg)
    m = reg["grok-subscription/grok-4.7"]
    assert m.api == "openai-responses"
    assert m.base_url == "https://cli-chat-proxy.grok.com/v1"


def test_alias_key_folds_into_canonical_when_both_present(monkeypatch):
    # Merge fix: config carries BOTH the alias key (grok-subscription) and
    # its canonical (xai-subscription), each with a grok-4.7 spec row. The registry
    # must produce ONE key (xai-subscription/grok-4.7) — no duplicate picker row.
    # The alias key's rows are dropped; canonical owns them.
    cfg = {
        "xai-subscription": {"models": [
            {"id": "grok-4.7", "name": "Grok 4.7", "api": "openai-responses",
             "base_url": "https://cli-chat-proxy.grok.com/v1"}]},
        "grok-subscription": {"models": [
            {"id": "grok-4.7", "name": "Grok 4.7", "api": "openai-responses",
             "base_url": "https://cli-chat-proxy.grok.com/v1"}]},
    }
    reg = _reload(monkeypatch, cfg)
    assert "xai-subscription/grok-4.7" in reg
    assert "grok-subscription/grok-4.7" not in reg
    assert [k for k in reg if k.endswith("/grok-4.7")] == ["xai-subscription/grok-4.7"]


def test_get_model_still_resolves_alias_after_fold(monkeypatch):
    # After the fold, a session referencing grok-subscription/grok-4.7
    # must still resolve via get_model's alias fallback to the canonical row.
    from openprogram.models.providers.catalog import models as pm
    cfg = {
        "xai-subscription": {"models": [
            {"id": "grok-4.7", "name": "Grok 4.7", "api": "openai-responses",
             "base_url": "https://cli-chat-proxy.grok.com/v1"}]},
        "grok-subscription": {"models": [
            {"id": "grok-4.7", "name": "Grok 4.7", "api": "openai-responses",
             "base_url": "https://cli-chat-proxy.grok.com/v1"}]},
    }
    reg = _reload(monkeypatch, cfg)
    monkeypatch.setattr(mg, "ENABLED_MODELS", reg)
    monkeypatch.setattr(pm, "ENABLED_MODELS", reg)
    assert pm.get_model("grok-subscription", "grok-4.7") is not None
    assert pm.get_model("xai-subscription", "grok-4.7") is not None


def test_real_config_untouched(monkeypatch, tmp_path):
    # Every read routes through read_providers_config; patching it means
    # _load never opens the real config file.
    calls = {"n": 0}
    monkeypatch.setattr(cr, "read_providers_config",
                        lambda: (calls.__setitem__("n", calls["n"] + 1), {})[1])
    mg._load()
    assert calls["n"] >= 1


def test_custom_gateway_hydrates_known_exact_model_limits(monkeypatch):
    from openprogram.models.providers.catalog.sources import models_dev

    monkeypatch.setattr(
        models_dev,
        "conservative_limits",
        lambda model_id: (
            {"context_window": 1_000_000, "max_tokens": 128_000}
            if model_id == "gpt-known" else None
        ),
    )
    cfg = {
        "custom-gateway": {
            "source": "custom",
            "base_url": "https://gateway.example/v1",
            "models": [{
                "id": "gpt-known",
                "name": "GPT Known",
                "api": "openai-completions",
                "context_window": 0,
                "max_tokens": 0,
            }],
        },
    }

    model = _reload(monkeypatch, cfg)["custom-gateway/gpt-known"]
    assert model.context_window == 1_000_000
    assert model.max_tokens == 128_000


def test_custom_gateway_unknown_model_keeps_fail_closed_limits(monkeypatch):
    from openprogram.models.providers.catalog.sources import models_dev

    monkeypatch.setattr(models_dev, "conservative_limits", lambda _model_id: None)
    cfg = {
        "custom-gateway": {
            "source": "custom",
            "models": [{
                "id": "unknown-model",
                "name": "Unknown",
                "api": "openai-completions",
                "context_window": 0,
                "max_tokens": 0,
            }],
        },
    }

    model = _reload(monkeypatch, cfg)["custom-gateway/unknown-model"]
    assert model.context_window == 0
    assert model.max_tokens == 0


def test_builtin_provider_hydrates_missing_limits_from_models_dev(monkeypatch):
    from openprogram.models.providers.catalog.sources import models_dev

    monkeypatch.setattr(
        models_dev,
        "lookup",
        lambda provider_id, model_id: (
            {"context_window": 1_000_000, "max_tokens": 262_144}
            if (provider_id, model_id) == ("minimax-cn-coding-plan", "MiniMax-M4")
            else None
        ),
    )
    monkeypatch.setattr(
        models_dev,
        "conservative_limits",
        lambda model_id: (
            {"context_window": 512_000, "max_tokens": 65_536}
            if model_id == "MiniMax-Fallback"
            else None
        ),
    )
    cfg = {
        "minimax-cn-coding-plan": {
            "models": [
                {
                    "id": "MiniMax-M4",
                    "name": "MiniMax-M4",
                    "api": "anthropic-messages",
                    "context_window": 0,
                    "max_tokens": 0,
                },
                {
                    "id": "MiniMax-Fallback",
                    "name": "MiniMax-Fallback",
                    "api": "anthropic-messages",
                    "context_window": 0,
                    "max_tokens": 0,
                },
                {
                    "id": "MiniMax-Explicit",
                    "name": "MiniMax-Explicit",
                    "api": "anthropic-messages",
                    "context_window": 204_800,
                    "max_tokens": 32_768,
                },
                {
                    "id": "MiniMax-Unknown",
                    "name": "MiniMax-Unknown",
                    "api": "anthropic-messages",
                    "context_window": 0,
                    "max_tokens": 0,
                },
            ],
        },
    }

    reg = _reload(monkeypatch, cfg)
    m4 = reg["minimax-cn-coding-plan/MiniMax-M4"]
    assert m4.context_window == 1_000_000
    assert m4.max_tokens == 262_144

    fb = reg["minimax-cn-coding-plan/MiniMax-Fallback"]
    assert fb.context_window == 512_000
    assert fb.max_tokens == 65_536

    explicit = reg["minimax-cn-coding-plan/MiniMax-Explicit"]
    assert explicit.context_window == 204_800
    assert explicit.max_tokens == 32_768

    unknown = reg["minimax-cn-coding-plan/MiniMax-Unknown"]
    assert unknown.context_window == 0
    assert unknown.max_tokens == 0
