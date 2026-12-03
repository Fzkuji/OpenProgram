"""Unit tests for provider key resolution in
``openprogram/models/auth/env_api_keys.py``.

A provider's keys are its credentials: the keys added in Settings or with
``openprogram providers keys <provider> add``, and keys copied from the profile's initial environment. config.json is never
consulted. Bedrock/Vertex authenticate through the cloud SDK's chain (AWS
SigV4 / GCP ADC), so a satisfied chain yields the ``"<authenticated>"``
sentinel.
"""
from __future__ import annotations

import pytest

from openprogram.models.auth import env_api_keys as ek

_AWS = [
    "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
    "AWS_BEARER_TOKEN_BEDROCK", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_WEB_IDENTITY_TOKEN_FILE",
]
_VERTEX = [
    "GOOGLE_CLOUD_PROJECT", "GCLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_APPLICATION_CREDENTIALS",
]
def _all_key_names() -> list[str]:
    from openprogram.models.auth.login.login_method_registry import env_vars, listed_providers
    return sorted({n for p in listed_providers() for n in env_vars(p)} | {"ANTHROPIC_OAUTH_TOKEN"})


@pytest.fixture(autouse=True)
def _no_auth_store(monkeypatch):
    """Default the AuthStore step to empty so the developer's real
    ~/.openprogram/auth credentials can't leak into assertions. Tests
    that want a stored key monkeypatch resolve_store_api_key_sync
    themselves."""
    import openprogram.models.auth.resolver as _resolver
    monkeypatch.setattr(
        _resolver, "resolve_store_api_key_sync", lambda *a, **k: None
    )


@pytest.fixture
def env(monkeypatch):
    """Clear every key variable a provider reads."""
    for n in _all_key_names() + _AWS + _VERTEX:
        monkeypatch.delenv(n, raising=False)
    return monkeypatch


# env_vars_for (display labels / identifiers only)

def test_env_vars_for(monkeypatch):
    # This unit test checks the static labels. Keep the unknown-provider
    # fallback offline so a stale models.dev cache cannot start its refresh
    # thread during the unit runtime-boundary fixture.
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.metadata._models_dev_info",
        lambda _provider_id: {},
    )
    assert ek.env_vars_for("google") == ["GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY"]
    assert ek.env_vars_for("anthropic") == ["ANTHROPIC_API_KEY"]
    assert ek.env_vars_for("minimax-cn") == ["MINIMAX_CN_API_KEY", "MINIMAX_API_KEY"]
    assert ek.env_vars_for("kimi-coding") == ["KIMI_API_KEY", "MOONSHOT_API_KEY"]
    assert ek.env_vars_for("deepseek") == ["DEEPSEEK_API_KEY"]
    assert ek.env_vars_for("atlascloud") == ["ATLASCLOUD_API_KEY"]
    assert ek.env_vars_for("totally-unknown") == []


# resolve_provider_key: the provider's credentials

def test_store_key_resolves(env, monkeypatch):
    import openprogram.models.auth.resolver as _resolver
    monkeypatch.setattr(
        _resolver, "resolve_store_api_key_sync",
        lambda provider, *a, **k: "storekey" if provider == "deepseek" else None,
    )
    assert ek.resolve_provider_key("deepseek") == "storekey"
    assert ek.resolve_provider_key("openrouter") is None


@pytest.fixture
def real_store(tmp_path, monkeypatch, request):
    """The real resolver over an empty store (the autouse stub undone)."""
    from openprogram.models.auth.store import AuthStore, set_store_for_testing
    monkeypatch.undo()
    for n in _all_key_names() + _AWS + _VERTEX:
        monkeypatch.delenv(n, raising=False)
    name, value = request.param
    monkeypatch.setenv(name, value)
    set_store_for_testing(AuthStore(root=tmp_path / "state"))
    yield monkeypatch
    set_store_for_testing(None)


@pytest.mark.parametrize("real_store", [("OPENAI_API_KEY", "sk-initial-123456")], indirect=True)
def test_the_model_and_speech_use_the_saved_key_until_removed(real_store):
    from openprogram.interfaces.speech.text_to_speech import _api_key
    from openprogram.models.auth.store import get_store
    store = get_store()
    key, = store.get("openai").credentials
    real_store.setenv("OPENAI_API_KEY", "sk-later-999999")
    assert ek.resolve_provider_key("openai") == "sk-initial-123456"
    assert _api_key("OPENAI_API_KEY") == "sk-initial-123456"
    assert store.remove_credential("openai", key.id)
    assert ek.resolve_provider_key("openai") is None
    assert _api_key("OPENAI_API_KEY") is None


@pytest.mark.parametrize("real_store", [("DEEPSEEK_API_KEY", "sk-env-key-00001")], indirect=True)
def test_a_set_variable_is_one_of_the_provider_keys(real_store):
    assert ek.resolve_provider_key("deepseek") == "sk-env-key-00001"
    assert ek.is_configured("deepseek") is True


@pytest.mark.parametrize("real_store", [("ANTHROPIC_OAUTH_TOKEN", "oauth")], indirect=True)
def test_a_sign_in_token_variable_is_not_an_anthropic_key(real_store):
    assert ek.resolve_provider_key("anthropic") is None


def test_google_sdk_cannot_supply_a_key_missing_from_the_profile(monkeypatch):
    import asyncio
    from google import genai
    from openprogram.models.providers.adapters.google.google import stream_simple
    from openprogram.models.providers.types import Context, Model

    monkeypatch.setenv("GOOGLE_API_KEY", "sk-later-999999")
    monkeypatch.setattr(genai, "Client", lambda **opts: pytest.fail("SDK attempted ambient auth"))
    model = Model(id="gemini", name="Gemini", api="google-generative-ai", provider="google",
                  base_url="https://generativelanguage.googleapis.com")
    with pytest.raises(ValueError, match="No API key"):
        asyncio.run(anext(stream_simple(model, Context())))


def test_azure_sdk_sends_the_selected_key_when_an_ad_token_is_in_the_environment(monkeypatch):
    import asyncio
    import httpx
    import openai
    from openprogram.models.providers.adapters.azure_openai_responses.azure_openai_responses import _create_client
    from openprogram.models.providers.types import Model

    seen = []
    def receive(request):
        seen.append(request.headers)
        return httpx.Response(401, json={"error": {"message": "rejected"}})

    monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", "unselected-token")
    monkeypatch.setenv("AZURE_OPENAI_BASE_URL", "https://azure.example")
    model = Model(id="test", name="test", api="azure-openai-responses", provider="azure-openai-responses",
                  base_url="https://azure.example")
    async def send():
        async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as http:
            monkeypatch.setattr("openprogram.models.providers.http_transport.http_client.get_shared_async_client",
                                lambda *a, **kw: http)
            with pytest.raises(openai.AuthenticationError):
                await _create_client(model, "selected-key", {}).responses.create(model="test", input="test")

    asyncio.run(send())
    assert seen[0].get("api-key") == "selected-key"
    assert "authorization" not in seen[0]


def test_no_store_no_key(env):
    assert ek.resolve_provider_key("deepseek") is None
    assert ek.resolve_provider_key("openai") is None


# is_configured

def test_is_configured_follows_the_store(env, monkeypatch):
    assert ek.is_configured("deepseek") is False
    import openprogram.models.auth.resolver as _resolver
    monkeypatch.setattr(
        _resolver, "resolve_store_api_key_sync", lambda *a, **k: "k"
    )
    assert ek.is_configured("deepseek") is True


# Bedrock / Vertex cloud-credential chains

def test_bedrock_sentinel(env):
    assert ek.resolve_provider_key("amazon-bedrock") is None
    env.setenv("AWS_ACCESS_KEY_ID", "x")
    env.setenv("AWS_SECRET_ACCESS_KEY", "y")
    assert ek.resolve_provider_key("amazon-bedrock") == "<authenticated>"
    assert ek.is_configured("amazon-bedrock") is True


def test_vertex_needs_project_location_and_adc(env, tmp_path):
    assert ek.is_configured("google-vertex") is False
    env.setenv("GOOGLE_CLOUD_PROJECT", "p")
    env.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    adc = tmp_path / "adc.json"
    adc.write_text("{}")
    env.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc))
    assert ek.is_configured("google-vertex") is True


# provider_id_for_env_var (reverse label lookup)

@pytest.mark.parametrize("env_var,pid", [
    ("GEMINI_API_KEY", "google"),
    ("GOOGLE_API_KEY", "google"),
    ("GOOGLE_GENERATIVE_AI_API_KEY", "google"),
    ("ANTHROPIC_API_KEY", "anthropic"),
    ("ANTHROPIC_OAUTH_TOKEN", None),
    ("KIMI_API_KEY", "kimi"),
    ("OPENROUTER_API_KEY", "openrouter"),
    ("BRAVE_API_KEY", None),
    ("TOTALLY_UNKNOWN", None),
])
def test_provider_id_for_env_var(env_var, pid):
    assert ek.provider_id_for_env_var(env_var) == pid
