"""Unit tests for the unified credential validator.

``openprogram/models/listing/credentials.py`` is the single entry point
for "is this provider key valid?" across every surface (save-key verify, the
connectivity button, the batch status rows). It maps HTTP status codes to a
closed status enum per provider KIND, with a 60s cache and a layer-1 (auth-only)
vs layer-2 (named-model inference ping) split. A status->outcome regression
here ships silently everywhere, so the mapping is pinned by these tests.

No network: the layer-1 probe (``_http_get``) and the layer-2 safe client are
monkeypatched, and key/base resolution is stubbed.
"""
from __future__ import annotations

import pytest

from openprogram.models.listing import credentials as cr
from openprogram.models.listing import key_check
from openprogram.models.providers.settings import storage as st
import openprogram.models.auth.env_api_keys as ek


# pure classifiers

@pytest.mark.parametrize("pid,kind", [
    ("openrouter", "openrouter_key"),
    ("anthropic", "anthropic_native"),
    ("google", "google_query"),
    ("openai-codex", "oauth"),
    ("gemini-subscription", "oauth"),
    ("xai-subscription", "oauth"),
    ("github-copilot", "oauth"),
    ("amazon-bedrock", "cloud"),
    ("google-vertex", "google_vertex"),
    ("google-vertex-anthropic", "google_vertex"),
    ("azure-openai-responses", "cloud"),
    ("deepseek", "openai_bearer"),
    ("openai", "openai_bearer"),
    ("groq", "openai_bearer"),
    # Third-party Anthropic-wire provider: probed Anthropic-style against
    # its own base_url, not as openai_bearer (which 404s on its host).
    ("minimax-cn", "anthropic_compat"),
])
def test_kind_for(pid, kind):
    assert cr._kind_for(pid) == kind


@pytest.mark.parametrize("status,body,expected", [
    (429, "", True),
    (503, "", True),
    (500, "", True),
    (504, "", True),
    (404, "no endpoints available", True),
    (404, "your data policy blocks this", True),
    (404, "NO ENDPOINTS", True),          # body is lowercased -> uppercase ok
    (404, "model not found", False),
    (200, "", False),
    (401, "", False),
])
def test_is_model_unavailable(status, body, expected):
    assert cr._is_model_unavailable(status, body) is expected


@pytest.mark.parametrize("status,body,expected", [
    (402, "", True),
    (200, "insufficient_quota", True),
    (200, "Insufficient Balance", True),
    (200, "you have exceeded your current quota", True),
    (200, "all good", False),
    (401, "", False),
])
def test_is_no_balance(status, body, expected):
    assert cr._is_no_balance(status, body) is expected


@pytest.mark.parametrize("body,expected", [
    ('{"data":{"limit_remaining":0}}', True),
    ('{"data":{"limit_remaining":0.0}}', True),
    ('{"data":{"limit_remaining":5}}', False),
    ('{"data":{"limit_remaining":null}}', False),
    ('{"data":{}}', False),
    ("not json", False),
])
def test_openrouter_exhausted(body, expected):
    assert cr._openrouter_exhausted(body) is expected


@pytest.mark.parametrize("env,pid", [
    ("OPENROUTER_API_KEY", "openrouter"),
    ("DEEPSEEK_API_KEY", "deepseek"),
    ("GOOGLE_API_KEY", "google"),
    ("GEMINI_API_KEY", "google"),
    ("ANTHROPIC_API_KEY", "anthropic"),
    ("BRAVE_API_KEY", None),          # non-LLM search key -> skip validation
    ("TOTALLY_UNKNOWN_KEY", None),
])
def test_provider_id_for_env_var(env, pid):
    assert cr.provider_id_for_env_var(env) == pid


# validate_credential — layer 1 (auth-only), per outcome

@pytest.fixture
def stub_base(monkeypatch):
    """openai_bearer / openrouter need a base URL; stub it so no config is read."""
    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "https://api.example/v1")


def _patch_http_get(monkeypatch, result):
    calls = {"n": 0}

    def fake(
        url, *, headers=None, params=None, timeout=15.0, configured_url=None
    ):
        calls["n"] += 1
        return result

    monkeypatch.setattr(cr, "_http_get", fake)
    return calls


def test_openai_probe_rejects_html_success_page(monkeypatch, stub_base):
    _patch_http_get(monkeypatch, (200, "<html>website</html>", 12))
    result = cr._layer1_probe(
        "custom", "openai_bearer", "sk-test", "https://api.example/v1", 1
    )
    assert result.status == cr.UNKNOWN
    assert result.http_status == 200


@pytest.mark.parametrize("result,expected_status", [
    ((200, "[]", 12), cr.VALID),
    ((401, '{"error":"bad key"}', 12), cr.INVALID_CREDENTIAL),
    ((403, "forbidden", 12), cr.INVALID_CREDENTIAL),
    ((402, "payment required", 12), cr.VALID_NO_BALANCE),
    ((200, "insufficient_quota", 12), cr.UNKNOWN),  # /models success must be JSON
    ((429, "slow down", 12), cr.UNKNOWN),          # auth endpoint rate-limited = inconclusive
    ((404, "weird", 12), cr.UNKNOWN),
    (None, cr.UNKNOWN),                              # transport error
])
def test_validate_layer1_openai_bearer(monkeypatch, stub_base, result, expected_status):
    _patch_http_get(monkeypatch, result)
    r = cr.validate_credential("deepseek", api_key="k", use_cache=False)
    assert r.status == expected_status
    assert r.kind == "openai_bearer"
    if expected_status == cr.VALID:
        assert r.ok and r.via == "GET /models"


def test_validate_anthropic_compat_probes_own_host_v1_models(monkeypatch):
    # minimax-cn (api='anthropic-messages') must probe its OWN base_url with
    # the Anthropic GET /v1/models + x-api-key, NOT the openai_bearer
    # GET /models (which 404s on api.minimaxi.com/anthropic and would brand
    # a valid key invalid_credential).
    monkeypatch.setattr(
        st, "_resolve_base_url", lambda pid: "https://api.minimaxi.com/anthropic",
    )
    seen = {}

    def fake(
        url, *, headers=None, params=None, timeout=15.0, configured_url=None
    ):
        seen["url"] = url
        seen["headers"] = headers or {}
        seen["configured_url"] = configured_url
        return (200, '{"data":[{"id":"MiniMax-M2.5"}]}', 11)

    monkeypatch.setattr(cr, "_http_get", fake)
    r = cr.validate_credential("minimax-cn", api_key="k", use_cache=False)
    assert r.status == cr.VALID and r.ok and r.kind == "anthropic_compat"
    assert r.via == "GET /v1/models"
    assert seen["url"] == "https://api.minimaxi.com/anthropic/v1/models"
    assert seen["headers"].get("x-api-key") == "k"
    assert "anthropic-version" in seen["headers"]
    assert seen["configured_url"] == "https://api.minimaxi.com/anthropic"


def test_validate_anthropic_compat_rejects_bad_key(monkeypatch):
    monkeypatch.setattr(
        st, "_resolve_base_url", lambda pid: "https://api.minimaxi.com/anthropic",
    )
    monkeypatch.setattr(
        cr, "_http_get",
        lambda url, **kw: (401, '{"error":{"message":"invalid api key"}}', 9),
    )
    r = cr.validate_credential("minimax-cn", api_key="bad", use_cache=False)
    assert r.status == cr.INVALID_CREDENTIAL and not r.ok


def test_validate_openrouter_uses_key_endpoint_and_balance(monkeypatch, stub_base):
    # OpenRouter /models is public, so the probe must hit /key; a 0 remaining
    # limit in the body is reported as valid_no_balance.
    _patch_http_get(monkeypatch, (200, '{"data":{"limit_remaining":0}}', 9))
    r = cr.validate_credential("openrouter", api_key="k", use_cache=False)
    assert r.status == cr.VALID_NO_BALANCE and r.via == "GET /key"
    assert r.ok is False

    _patch_http_get(monkeypatch, (200, '{"data":{"limit_remaining":12.5}}', 9))
    r = cr.validate_credential("openrouter", api_key="k", use_cache=False)
    assert r.status == cr.VALID


def test_validate_missing_key(monkeypatch):
    monkeypatch.setattr(ek, "resolve_api_key_with_auth_store", lambda pid: None)
    r = cr.validate_credential("deepseek", use_cache=False)
    assert r.status == cr.MISSING and not r.ok


def test_validate_cloud_not_applicable():
    r = cr.validate_credential("amazon-bedrock", use_cache=False)
    assert r.status == cr.NOT_APPLICABLE and r.kind == "cloud"


def test_cache_hit_avoids_second_probe(monkeypatch, stub_base):
    calls = _patch_http_get(monkeypatch, (200, "[]", 5))
    r1 = cr.validate_credential("deepseek", api_key="k", use_cache=True)
    r2 = cr.validate_credential("deepseek", api_key="k", use_cache=True)
    assert r1.status == cr.VALID and r2.status == cr.VALID
    assert r2.cached is True
    assert calls["n"] == 1  # second call served from the 60s cache
    cr._cache.clear()


# validate_credential — layer 2 (named model -> inference ping)

class _FakeResp:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text


class _FakeClient:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def post(self, *_args, **_kwargs):
        return self.response


def _patch_layer2(monkeypatch, response):
    from openprogram.host.security import safe_http

    monkeypatch.setattr(
        safe_http,
        "configured_safe_client",
        lambda consumer, _base, **_kwargs: _FakeClient(response),
    )


def test_validate_layer2_model_unavailable(monkeypatch):
    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "https://openrouter.ai/api/v1")
    _patch_layer2(
        monkeypatch,
        _FakeResp(503, '{"error":{"message":"no healthy upstream"}}'),
    )
    r = cr.validate_credential("openrouter", model="x/y:free", api_key="k", use_cache=False)
    # key authenticated, that one model is just down right now — not usable
    assert r.status == cr.VALID_MODEL_UNAVAILABLE and not r.ok and r.model == "x/y:free"


def test_validate_layer2_ok(monkeypatch):
    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "https://api.example/v1")
    _patch_layer2(monkeypatch, _FakeResp(200, '{"choices":[]}'))
    r = cr.validate_credential("deepseek", model="deepseek-chat", api_key="k", use_cache=False)
    assert r.status == cr.VALID and r.model == "deepseek-chat"


def test_validate_legacy_shape(monkeypatch, stub_base):
    _patch_http_get(monkeypatch, (200, "[]", 7))
    d = cr.validate_credential("deepseek", api_key="k", use_cache=False).to_connectivity()
    assert d["ok"] is True and d["via"] == "GET /models" and "error" not in d
    assert d["status"] == cr.VALID


def test_ok_only_for_exact_valid():
    ok = cr._result("p", cr.VALID, kind="openai_bearer")
    no_bal = cr._result("p", cr.VALID_NO_BALANCE, kind="openrouter_key")
    down = cr._result("p", cr.VALID_MODEL_UNAVAILABLE, kind="openai_bearer")
    assert ok.ok is True
    assert no_bal.ok is False and down.ok is False
    legacy = no_bal.to_connectivity()
    assert legacy["ok"] is False and "error" in legacy


def test_oauth_check_reads_auth_value_and_valid_status(monkeypatch):
    """Auth v2 credentials use status='valid' + payload.auth_value, not
    the old access_token / 'fresh' pair the connectivity Check used to look for."""
    class _Payload:
        auth_value = "tok_abc"

    class _Cred:
        status = "valid"
        payload = _Payload()

    class _Provider:
        def acquire_sync(self, provider_id, account_id=None):
            return _Cred()

    monkeypatch.setattr(
        "openprogram.models.auth.credential_provider.get_credential_provider",
        lambda: _Provider(),
    )
    r = cr._oauth_check("openai-codex", "oauth")
    assert r.status == cr.VALID and r.ok
    assert r.via == "CredentialProvider"


def test_xai_subscription_check_hits_cli_proxy(monkeypatch):
    class _Payload:
        auth_value = "tok_abc"

    class _Cred:
        status = "valid"
        payload = _Payload()

    class _Provider:
        def acquire_sync(self, provider_id, account_id=None):
            return _Cred()

    monkeypatch.setattr(
        "openprogram.models.auth.credential_provider.get_credential_provider",
        lambda: _Provider(),
    )
    calls = {}

    def fake_get(url, *, headers=None, params=None, timeout=15.0, configured_url=None):
        calls["url"] = url
        calls["headers"] = headers or {}
        calls["configured_url"] = configured_url
        return (200, '{"data":[{"id":"grok-4.5"}]}', 12)

    monkeypatch.setattr(cr, "_http_get", fake_get)
    r = cr._oauth_check("xai-subscription", "oauth")
    assert r.status == cr.VALID and r.ok
    assert r.via == "GET /models"
    assert calls["url"] == "https://cli-chat-proxy.grok.com/v1/models"
    assert calls["headers"].get("X-XAI-Token-Auth") == "xai-grok-cli"
    assert calls["headers"].get("Authorization") == "Bearer tok_abc"


def test_probe_proves_usable_not_auth_only_models():
    auth_only = cr._result("openai", cr.VALID, kind="openai_bearer", via="GET /models")
    or_key = cr._result("openrouter", cr.VALID, kind="openrouter_key", via="GET /key")
    ping = cr._result("openai", cr.VALID, kind="openai_bearer", via="POST /chat/completions")
    oauth = cr._result("openai-codex", cr.VALID, kind="oauth", via="CredentialProvider")
    assert cr.probe_proves_usable(auth_only) is False
    assert cr.probe_proves_usable(or_key) is True
    assert cr.probe_proves_usable(ping) is True
    assert cr.probe_proves_usable(oauth) is True


@pytest.mark.parametrize("probe,usable,expected", [
    (cr.VALID, False, None),
    (cr.VALID, True, "ready"),
    (cr.VALID_NO_BALANCE, False, "quota"),
    (cr.INVALID_CREDENTIAL, False, "invalid_key"),
    (cr.VALID_MODEL_UNAVAILABLE, False, None),
    (cr.UNKNOWN, False, None),
    (cr.MISSING, False, None),
])
def test_the_status_a_check_sets(probe, usable, expected):
    assert cr.status_from_probe(probe, usable_proven=usable) == expected


def test_first_id_from_models_json():
    assert cr._first_id_from_models_json('{"data":[{"id":"gpt-4o"}]}') == "gpt-4o"
    assert cr._first_id_from_models_json('{"models":[{"name":"models/gemini-2.0-flash"}]}') == "gemini-2.0-flash"
    assert cr._first_id_from_models_json("not json") is None


def test_layer2_anthropic_ping_402(monkeypatch):
    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "https://api.anthropic.com")
    calls = {}

    def fake_post(url, *, headers, json_body, timeout, configured_url, params=None):
        calls["url"] = url
        calls["headers"] = headers
        return (402, '{"error":{"type":"insufficient_quota"}}', 11)

    monkeypatch.setattr(cr, "_layer2_post", fake_post)
    r = cr._layer2_ping(
        "anthropic", "anthropic_native", "k", None, "claude-3-haiku", 1,
    )
    assert r.status == cr.VALID_NO_BALANCE and not r.ok
    assert r.via == "POST /v1/messages"
    assert calls["url"] == "https://api.anthropic.com/v1/messages"
    assert calls["headers"].get("x-api-key") == "k"


def test_prove_usable_pings_auth_only_layer1(monkeypatch, stub_base):
    _patch_http_get(monkeypatch, (200, '{"data":[{"id":"deepseek-chat"}]}', 8))

    def fake_l2(provider_id, kind, api_key, base, model, timeout):
        return cr._result(
            provider_id, cr.VALID_NO_BALANCE, kind=kind,
            via="POST /chat/completions", model=model,
        )

    monkeypatch.setattr(cr, "_layer2_ping", fake_l2)
    monkeypatch.setattr(cr, "resolve_ping_model", lambda pid, **kw: "deepseek-chat")
    r = cr.validate_credential("deepseek", api_key="k", use_cache=False, prove_usable=True)
    assert r.status == cr.VALID_NO_BALANCE and r.model == "deepseek-chat"


def test_prove_usable_without_model_stays_unknown(monkeypatch, stub_base):
    _patch_http_get(monkeypatch, (200, "[]", 8))
    monkeypatch.setattr(cr, "resolve_ping_model", lambda pid, **kw: None)
    r = cr.validate_credential("deepseek", api_key="k", use_cache=False, prove_usable=True)
    assert r.status == cr.UNKNOWN and not r.ok
    assert "no model" in (r.detail or "").lower()


_CREDITS_401 = ('{"type":"error","error":{"type":"CreditsError",'
                '"message":"Insufficient balance. Manage your billing here: https://opencode.ai/billing"}}')


def test_layer1_401_credits_error_is_no_balance_not_rejected(monkeypatch, stub_base):
    """The body decides before the status: a 401 that says the balance is spent is no credit."""
    _patch_http_get(monkeypatch, (401, _CREDITS_401, 12))
    r = cr.validate_credential("deepseek", api_key="k", use_cache=False)
    assert r.status == cr.VALID_NO_BALANCE
    assert cr.status_from_probe(r.status) == "quota"


def test_layer2_401_credits_error_is_no_balance(monkeypatch):
    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "https://api.example/v1")
    _patch_layer2(monkeypatch, _FakeResp(401, _CREDITS_401))
    r = cr.validate_credential("deepseek", model="deepseek-chat", api_key="k", use_cache=False)
    assert r.status == cr.VALID_NO_BALANCE


def test_vertex_express_api_key_validation(monkeypatch):
    calls = {}
    expected_model = cr._vertex_ping_model("google-vertex", None)
    assert expected_model != "gemini-2.5-flash"

    def fake_post(url, *, headers, json_body, timeout, configured_url, params=None):
        calls["url"] = url
        calls["headers"] = headers
        return (200, '{"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}', 14)

    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "")
    monkeypatch.setattr(cr, "_layer2_post", fake_post)
    r = cr.validate_credential("google-vertex", api_key="AQ.test-vertex-key", use_cache=False)
    assert r.status == cr.VALID and r.ok and cr.probe_proves_usable(r)
    assert calls["url"] == f"https://aiplatform.googleapis.com/v1beta1/publishers/google/models/{expected_model}:generateContent"
    assert calls["headers"]["x-goog-api-key"] == "AQ.test-vertex-key"

    monkeypatch.setattr(
        cr, "_layer2_post",
        lambda *_a, **_kw: (400, '{"error":{"message":"API key not valid. Please pass a valid API key.","status":"INVALID_ARGUMENT"}}', 9),
    )
    bad = cr.validate_credential("google-vertex", api_key="AQ.bad", use_cache=False)
    assert bad.status == cr.INVALID_CREDENTIAL and not bad.ok

    monkeypatch.setattr(cr, "_layer2_post", lambda *_a, **_kw: (403, '{"error":{"message":"Permission denied"}}', 9))
    denied = cr.validate_credential("google-vertex", api_key="AQ.denied", use_cache=False)
    assert denied.status == cr.INVALID_CREDENTIAL and not denied.ok


def test_vertex_adc_validation_regional_and_global(monkeypatch):
    seen = []
    expected_model = cr._vertex_ping_model("google-vertex", None)

    def fake_post(url, *, headers, json_body, timeout, configured_url, params=None):
        seen.append((url, headers, json_body))
        return (200, '{"candidates":[]}', 12)

    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "")
    monkeypatch.setattr(ek, "resolve_provider_key", lambda pid: "<authenticated>")
    monkeypatch.setattr(cr, "_vertex_adc_token", lambda: ("ya29.adc", None))
    monkeypatch.setattr(cr, "_layer2_post", fake_post)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "proj-1")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")

    r = cr.validate_credential("google-vertex", use_cache=False)
    assert r.status == cr.VALID and r.ok
    assert seen[0][0] == f"https://us-central1-aiplatform.googleapis.com/v1beta1/projects/proj-1/locations/us-central1/publishers/google/models/{expected_model}:generateContent"
    assert seen[0][1]["Authorization"] == "Bearer ya29.adc"

    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    r2 = cr.validate_credential("google-vertex", use_cache=False)
    assert r2.status == cr.VALID and r2.ok
    assert seen[1][0] == f"https://aiplatform.googleapis.com/v1beta1/projects/proj-1/locations/global/publishers/google/models/{expected_model}:generateContent"


def test_vertex_anthropic_adc_validation(monkeypatch):
    calls = {}
    expected_model = cr._vertex_ping_model("google-vertex-anthropic", None)

    def fake_post(url, *, headers, json_body, timeout, configured_url, params=None):
        calls["url"] = url
        calls["headers"] = headers
        calls["body"] = json_body
        return (200, '{"content":[{"text":"pong"}]}', 15)

    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "")
    monkeypatch.setattr(ek, "resolve_provider_key", lambda pid: "<authenticated>")
    monkeypatch.setattr(cr, "_vertex_adc_token", lambda: ("ya29.adc", None))
    monkeypatch.setattr(cr, "_layer2_post", fake_post)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "proj-1")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-east5")

    r = cr.validate_credential("google-vertex-anthropic", use_cache=False)
    assert r.status == cr.VALID and r.ok
    assert calls["url"] == f"https://us-east5-aiplatform.googleapis.com/v1/projects/proj-1/locations/us-east5/publishers/anthropic/models/{expected_model}:rawPredict"
    assert calls["body"]["anthropic_version"] == "vertex-2023-10-16"


def test_vertex_missing_credentials_returns_missing(monkeypatch):
    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "")
    monkeypatch.setattr(ek, "resolve_provider_key", lambda pid: None)
    r = cr.validate_credential("google-vertex", use_cache=False)
    assert r.status == cr.MISSING and not r.ok


def test_vertex_ping_models_prefers_active_catalog_models(monkeypatch):
    import openprogram.models.providers as providers_mod
    import openprogram.models.listing.listing as listing_mod

    monkeypatch.setattr(providers_mod, "get_models", lambda pid: [])
    monkeypatch.setattr(
        listing_mod,
        "list_models_for_provider",
        lambda pid, cached_only=False: [
            {"id": "gemini-3-pro", "release_date": "2026-09-01"},
            {"id": "gemini-3-flash-preview", "release_date": "2025-12-17"},
            {"id": "gemini-2.5-flash-tts", "release_date": "2025-09-30"},
            {"id": "gemini-3.8-flash", "release_date": "2026-09-02"},
            {"id": "gemini-3.5-flash-lite", "release_date": "2026-07-21"},
            {"id": "gemini-2.5-flash-image", "release_date": "2025-10-02"},
        ],
    )
    assert cr._vertex_ping_models("google-vertex", None) == [
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
    ]


def test_vertex_express_retries_second_candidate_on_404(monkeypatch):
    urls = []

    def fake_post(url, *, headers, json_body, timeout, configured_url, params=None):
        urls.append(url)
        if len(urls) == 1:
            return (404, '{"error":{"message":"Publisher Model not found"}}', 8)
        return (200, '{"candidates":[]}', 11)

    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "")
    monkeypatch.setattr(cr, "_vertex_ping_models", lambda pid, m: ["gemini-3.5-flash-lite", "gemini-3.8-flash"])
    monkeypatch.setattr(cr, "_layer2_post", fake_post)
    r = cr.validate_credential("google-vertex", api_key="AQ.test", use_cache=False)
    assert r.status == cr.VALID and r.ok and r.model == "gemini-3.8-flash"
    assert len(urls) == 2


def test_vertex_404_publisher_model_maps_to_model_unavailable_only_on_vertex_host(monkeypatch):
    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "")
    monkeypatch.setattr(cr, "_vertex_ping_models", lambda pid, m: ["gemini-3.5-flash-lite"])
    monkeypatch.setattr(
        cr, "_layer2_post",
        lambda *_a, **_kw: (
            404,
            '{"error":{"code":404,"message":"Publisher Model `projects/123/locations/global/publishers/google/models/gemini-3.5-flash-lite` was not found."}}',
            10,
        ),
    )

    vertex = cr.validate_credential("google-vertex", api_key="AQ.test", use_cache=False)
    assert vertex.status == cr.VALID_MODEL_UNAVAILABLE and not vertex.ok
    assert key_check.result_of(vertex) == "works"

    custom = cr.validate_credential(
        "google-vertex", api_key="AQ.test", base_url="https://proxy.example.com/v1", use_cache=False
    )
    assert custom.status == cr.UNKNOWN and not custom.ok
    assert key_check.result_of(custom) == "unverified"


def test_vertex_transport_failure_maps_to_unreachable(monkeypatch):
    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "")
    monkeypatch.setattr(cr, "_layer2_post", lambda *_a, **_kw: None)

    r = cr.validate_credential("google-vertex", api_key="AQ.test", use_cache=False)
    assert r.status == cr.UNKNOWN and r.model is None
    assert key_check.result_of(r) == "unreachable"

    monkeypatch.setattr(ek, "resolve_provider_key", lambda pid: "<authenticated>")
    monkeypatch.setattr(cr, "_vertex_adc_token", lambda: ("ya29.adc", None))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "proj-1")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    r_adc = cr.validate_credential("google-vertex", use_cache=False)
    assert r_adc.status == cr.UNKNOWN and r_adc.model is None
    assert key_check.result_of(r_adc) == "unreachable"


def test_google_query_respects_custom_base_url(monkeypatch):
    seen = {}

    def fake_get(url, *, headers=None, params=None, timeout=15.0, configured_url=None):
        seen["url"] = url
        seen["configured_url"] = configured_url
        return (200, '{"models":[]}', 5)

    monkeypatch.setattr(st, "_resolve_base_url", lambda pid: "https://gemini-proxy.example/v1beta")
    monkeypatch.setattr(cr, "_http_get", fake_get)
    r = cr.validate_credential("google", api_key="AIza-test", use_cache=False)
    assert r.status == cr.VALID
    assert seen["url"] == "https://gemini-proxy.example/v1beta/models"
    assert seen["configured_url"] == "https://gemini-proxy.example/v1beta"
