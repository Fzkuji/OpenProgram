"""Bedrock's credentials, its runtime's and Mantle's.

After yetone/magpie ``internal/provider/bedrock_sigv4_test.go``,
``bedrock_test.go`` and ``bedrock_mantle_test.go`` (MIT License, Copyright
(c) yetone): a Bedrock API key goes as a Bearer and nothing is signed; an
access key signs with SigV4 for the host's region and service, as botocore
signs; never both on one request; a session token only with its own key;
Mantle's models on the API that serves each; and a profile Bedrock refuses
counts as no credential.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import time

import httpx
import pytest

pytest.importorskip("boto3")

from openprogram.host.security.safe_http import AsyncManagedHTTPTransport, ManagedHTTPTransport  # noqa: E402
from openprogram.models.providers.shared import bedrock_auth  # noqa: E402

ID, SECRET, TOKEN = "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "FQoGZXIvYXdzEXAMPLETOKEN"
KEYS = {"aws_access_key_id": ID, "aws_secret_access_key": SECRET, "aws_session_token": TOKEN}
# magpie's botoChat: botocore 1.42.45's SigV4Auth at 2026-11-24T20:35:19Z
BOTO_CHAT = ("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20261124/eu-west-1/bedrock/aws4_request, "
             "SignedHeaders=host;x-amz-date;x-amz-security-token, "
             "Signature=9e43ae46521e59b3521125dc5ed327d424d6cba8f6af769466dd4ff6da00e824")
BOTO_INVOKE = ("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20261124/us-west-2/bedrock/aws4_request, "
               "SignedHeaders=host;x-amz-date;x-amz-security-token, "
               "Signature=2d4120d69f2a9f83f954ba680be35bf8a351420d792d65159e946e9297ee2e42")


@pytest.fixture
def aws(monkeypatch, tmp_path):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE",
                 "AWS_BEDROCK_SKIP_AUTH", "AWS_BEARER_TOKEN_BEDROCK", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    files = tmp_path / "aws"
    files.mkdir()
    (files / "credentials").write_text(
        "[keyed]\naws_access_key_id = AKIDPROFILE\naws_secret_access_key = p\naws_session_token = ptok\n")
    (files / "config").write_text(
        "[profile sso]\nsso_start_url = https://example.awsapps.com/start\nsso_region = us-east-1\n"
        "[profile role]\nrole_arn = arn:aws:iam::123456789012:role/r\nsource_profile = sso\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(files / "credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(files / "config"))
    monkeypatch.setenv("HOME", str(tmp_path))
    from openprogram.models.auth.store import AuthStore, set_store_for_testing
    set_store_for_testing(AuthStore(root=tmp_path / "profile"))
    yield monkeypatch
    set_store_for_testing(None)


@pytest.fixture
def held_clock(monkeypatch):
    import botocore.auth

    monkeypatch.setattr(botocore.auth, "get_current_datetime",
                        lambda *_a, **_k: datetime.datetime(2026, 11, 24, 20, 35, 19))


def test_a_bedrock_hosts_region_and_service():
    for host, want in {
        "bedrock-runtime.eu-west-1.amazonaws.com": ("eu-west-1", "bedrock"),
        "bedrock-runtime.us-west-2.amazonaws.com:443": ("us-west-2", "bedrock"),
        "bedrock-runtime-fips.us-east-1.amazonaws.com": ("us-east-1", "bedrock"),
        "bedrock-runtime.cn-north-1.amazonaws.com.cn": ("cn-north-1", "bedrock"),
        "bedrock-mantle.ap-southeast-2.api.aws": ("ap-southeast-2", "bedrock-mantle"),
        "BEDROCK-MANTLE.US-EAST-1.API.AWS": ("us-east-1", "bedrock-mantle"),
        "bedrock-runtime.eu-west-1.amazonaws.com.evil.com": ("", ""),
        "bedrock-runtime.amazonaws.com": ("", ""),
        "127.0.0.1:8080": ("", ""),
        "bedrock.us-east-1.amazonaws.com": ("", ""),
    }.items():
        assert bedrock_auth.bedrock_host_scope(host) == want, host
    # a host in front of Bedrock's is signed for the provider's own addresses' region
    assert bedrock_auth.aws_scope("127.0.0.1:9", ("https://bedrock-runtime.ap-northeast-1.amazonaws.com/anthropic",)) \
        == ("ap-northeast-1", "bedrock")
    assert bedrock_auth.aws_scope("127.0.0.1:9", mantle=True) == ("us-east-1", "bedrock-mantle")


def test_an_access_key_signs_as_botocore_does(held_clock):
    url = "https://bedrock-runtime.eu-west-1.amazonaws.com/openai/v1/chat/completions"
    body = b'{"model":"openai.gpt-oss-120b-1:0","stream":true}'
    got = bedrock_auth.signed("POST", url, body, KEYS, "eu-west-1", "bedrock")
    assert got == {"Authorization": BOTO_CHAT, "X-Amz-Date": "20261124T203519Z", "X-Amz-Security-Token": TOKEN}
    # a model id's escaped : in the path, escaped again
    invoke = "https://bedrock-runtime.us-west-2.amazonaws.com/model/anthropic.claude-v2%3A1/invoke-with-response-stream"
    assert bedrock_auth.signed("POST", invoke, b'{"prompt":"hi"}', KEYS, "us-west-2", "bedrock")["Authorization"] \
        == BOTO_INVOKE


def test_the_session_token_goes_only_with_its_own_key(aws):
    aws.setenv("AWS_ACCESS_KEY_ID", "AKIDENV")
    aws.setenv("AWS_SECRET_ACCESS_KEY", "e")
    aws.setenv("AWS_SESSION_TOKEN", "etok")
    assert bedrock_auth.access_key() == {"aws_access_key_id": "AKIDENV", "aws_secret_access_key": "e",
                                        "aws_session_token": "etok"}
    # a named profile: its own key and token, never the environment's token
    assert bedrock_auth.access_key("keyed") == {"aws_access_key_id": "AKIDPROFILE", "aws_secret_access_key": "p",
                                               "aws_session_token": "ptok"}
    aws.delenv("AWS_ACCESS_KEY_ID")
    aws.setenv("AWS_PROFILE", "keyed")
    assert bedrock_auth.access_key()["aws_session_token"] == "ptok"


def test_an_sso_or_role_profile_is_no_credential(aws):
    import botocore.credentials

    aws.setattr(botocore.credentials.CredentialResolver, "load_credentials",
                lambda *_a, **_k: pytest.fail("the credential chain was asked"))
    from openprogram.models.auth import env_api_keys

    for profile in ("sso", "role"):
        aws.setenv("AWS_PROFILE", profile)
        assert not bedrock_auth.has_access_key()
        assert env_api_keys.resolve_provider_key("amazon-bedrock") is None
        assert env_api_keys.resolve_provider_key("amazon-bedrock-mantle") is None
        assert not env_api_keys.is_configured("amazon-bedrock")
    aws.setenv("AWS_PROFILE", "keyed")
    assert env_api_keys.resolve_provider_key("amazon-bedrock") == "<authenticated>"
    # a Bedrock API key is the provider's key, and wins
    aws.setenv("AWS_BEARER_TOKEN_BEDROCK", "ABSKbedrock")
    assert env_api_keys.resolve_provider_key("amazon-bedrock") == "<authenticated>"
    from openprogram.models.listing.manage import add_api_key
    for provider in ("amazon-bedrock", "amazon-bedrock-mantle"):
        add_api_key(provider, "ABSKbedrock", validate=False)
        assert env_api_keys.resolve_provider_key(provider) == "ABSKbedrock"


def _sent_by_botocore(monkeypatch, **made):
    from botocore.config import Config

    from openprogram.models.providers.adapters.amazon_bedrock import managed_client
    from openprogram.host.security.url_policy import URLPolicyError, normalize_origin

    sent = []

    def handle(self, request):
        sent.append(dict(request.headers))
        raise URLPolicyError("PRIVATE_ADDRESS", normalize_origin(str(request.url)))

    monkeypatch.setattr(ManagedHTTPTransport, "handle_request", handle)
    client = managed_client.bedrock_client("bedrock-runtime", region_name="eu-west-1",
                                           config=Config(retries={"total_max_attempts": 1}), **made)
    with pytest.raises(URLPolicyError):
        client.converse(modelId="m", messages=[{"role": "user", "content": [{"text": "hi"}]}])
    return sent[0]


def test_a_bedrock_api_key_is_sent_and_nothing_signed(aws):
    import botocore.credentials

    aws.setattr(botocore.credentials.CredentialResolver, "load_credentials",
                lambda *_a, **_k: pytest.fail("the credential chain was asked"))
    aws.setenv("AWS_ACCESS_KEY_ID", "AKIDENV")
    aws.setenv("AWS_SECRET_ACCESS_KEY", "e")
    aws.setenv("AWS_SESSION_TOKEN", "etok")
    headers = _sent_by_botocore(aws, key="ABSKbedrock")
    assert headers["authorization"] == "Bearer ABSKbedrock"
    assert not {"x-amz-date", "x-amz-security-token", "x-amz-content-sha256"} & set(headers)
    aws.setenv("AWS_BEARER_TOKEN_BEDROCK", "ABSKignored")
    signed = _sent_by_botocore(aws)
    assert signed["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDENV/")
    assert "/eu-west-1/bedrock/aws4_request" in signed["authorization"]
    assert signed["x-amz-security-token"] == "etok"


def test_mantles_api_calls_are_signed_for_mantle_or_carry_the_key(aws):
    from openprogram.models.providers.http_transport.http_client import build_async_client

    aws.setenv("AWS_ACCESS_KEY_ID", "AKIDENV")
    aws.setenv("AWS_SECRET_ACCESS_KEY", "e")
    sent = []

    async def handle(self, request):
        await request.aread()
        sent.append(dict(request.headers))
        return httpx.Response(200, json={}, request=request)

    aws.setattr(AsyncManagedHTTPTransport, "handle_async_request", handle)

    async def ask(auth):
        client = build_async_client(consumer="provider.openai.sdk",
                                    configured_origin="https://bedrock-mantle.eu-west-1.api.aws")
        async with client:
            await client.post("https://bedrock-mantle.eu-west-1.api.aws/v1/chat/completions",
                              content=b'{"model":"openai.gpt-oss-120b"}', headers=auth)

    asyncio.run(ask({"Authorization": "Bearer <authenticated>"}))
    asyncio.run(ask({"x-api-key": "<authenticated>"}))
    asyncio.run(ask({"Authorization": "Bearer ABSKbedrock", "X-Amz-Date": "20261124T203519Z"}))
    for signed in sent[:2]:
        assert signed["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDENV/")
        assert "/eu-west-1/bedrock-mantle/aws4_request" in signed["authorization"]
        assert "x-api-key" not in signed
    assert sent[2]["authorization"] == "Bearer ABSKbedrock" and "x-amz-date" not in sent[2]
    # another host's client is left alone
    other = build_async_client(consumer="provider.openai.sdk", configured_origin="https://api.openai.com")
    assert bedrock_auth.sign_request not in other.event_hooks["request"]


def test_mantles_models_are_listed_signed_and_routed(aws):
    from openprogram.models.providers.adapters.amazon_bedrock_mantle import list_models
    from openprogram.models.providers.catalog.sources import models_dev

    # a cold models.dev catalogue is fetched through the same transport
    aws.setattr(models_dev, "_cache", {
        "data": {}, "fetched_at": time.time(), "last_attempt_at": 0.0, "refreshing": False})
    aws.setenv("AWS_ACCESS_KEY_ID", "AKIDENV")
    aws.setenv("AWS_SECRET_ACCESS_KEY", "e")
    aws.setenv("AWS_REGION", "ap-southeast-1")
    sent = []

    def handle(self, request):
        sent.append((str(request.url), dict(request.headers)))
        return httpx.Response(200, headers={"content-type": "application/json"}, request=request,
                              content=json.dumps({"data": [{"id": i} for i in (
                                  "anthropic.claude-opus-4-7", "openai.gpt-5.5", "openai.gpt-oss-120b",
                                  "xai.grok-4.3", "google.gemma-3-27b-it")]}).encode())

    aws.setattr(ManagedHTTPTransport, "handle_request", handle)
    rows = list_models.fetch("amazon-bedrock-mantle", 5.0)
    host = "https://bedrock-mantle.ap-southeast-1.api.aws"
    assert sent[0][0] == host + "/v1/models"
    assert "/ap-southeast-1/bedrock-mantle/aws4_request" in sent[0][1]["authorization"]
    assert {r["id"]: (r["api"], r["base_url"]) for r in rows} == {
        "anthropic.claude-opus-4-7": ("anthropic-messages", host + "/anthropic"),
        "openai.gpt-5.5": ("openai-responses", host + "/openai/v1"),
        "openai.gpt-oss-120b": ("openai-completions", host + "/v1"),
        "xai.grok-4.3": ("openai-responses", host + "/openai/v1"),
        "google.gemma-3-27b-it": ("openai-completions", host + "/v1"),
    }
    from openprogram.models.listing.manage import add_api_key
    add_api_key("amazon-bedrock-mantle", "ABSKbedrock", validate=False)
    list_models.fetch("amazon-bedrock-mantle", 5.0)
    assert sent[1][1]["authorization"] == "Bearer ABSKbedrock" and "x-amz-date" not in sent[1][1]


MANTLE_V1 = "https://bedrock-mantle.us-east-1.api.aws/v1"
MANTLE_OA = "https://bedrock-mantle.us-east-1.api.aws/openai/v1"


@pytest.mark.parametrize(("base", "model", "other", "want"), [
    (MANTLE_V1, "openai.gpt-oss-120b", False, MANTLE_V1),
    (MANTLE_V1, "google.gemma-3-27b-it", False, MANTLE_V1),
    (MANTLE_V1, "openai.gpt-5.5", False, MANTLE_OA),
    (MANTLE_V1, "openai.gpt-6-sol", False, MANTLE_OA),
    (MANTLE_V1, "xai.grok-4.3", False, MANTLE_OA),
    (MANTLE_OA, "openai.gpt-oss-120b", False, MANTLE_V1),
    (MANTLE_OA + "/", "xai.grok-4.3", False, MANTLE_OA),
    (MANTLE_V1, "newmaker.model-1", True, MANTLE_OA),
    (MANTLE_V1, "openai.gpt-5.5", True, MANTLE_V1),
    ("https://proxy.example.com/mantle", "openai.gpt-5.5", False, "https://proxy.example.com/mantle"),
])
def test_mantle_asks_each_model_at_its_prefix(base, model, other, want):
    assert bedrock_auth.mantle_base(base, model, other) == want


class FakeMantle:
    """Mantle serving some models at /v1, some at /openai/v1, and a model
    at neither; a model asked at the other prefix is refused as Mantle
    refuses it (magpie ``mantle_test.go``)."""

    v1 = {"openai.gpt-oss-120b"}
    openai = {"openai.gpt-5.5", "newmaker.model-1"}

    def __init__(self):
        self.paths: list[str] = []

    async def send(self, request, **kwargs):
        self.paths.append(request.url.path)
        model = json.loads(request.content)["model"]
        served = self.openai if request.url.path.startswith("/openai/v1/") else self.v1
        if model in served:
            return httpx.Response(200, json={"from": "chat"}, request=request)
        return httpx.Response(400, request=request, json={"error": {
            "code": "model_not_supported", "message": f"model `{model}` isn't supported on this route",
            "param": "model", "type": "invalid_request_error"}})


def test_mantle_learns_the_prefix_that_serves_a_model(monkeypatch):
    monkeypatch.setattr(bedrock_auth, "_learned", set())
    mantle = FakeMantle()

    def ask(path, model):
        request = httpx.Request("POST", "https://bedrock-mantle.us-east-1.api.aws" + path,
                                json={"model": model, "messages": []})
        before = len(mantle.paths)
        response = asyncio.run(bedrock_auth.mantle_send(mantle.send, request, stream=True))
        return response.status_code, mantle.paths[before:]

    assert ask("/v1/chat/completions", "openai.gpt-oss-120b") == (200, ["/v1/chat/completions"])
    assert ask("/openai/v1/responses", "openai.gpt-5.5") == (200, ["/openai/v1/responses"])
    assert ask("/v1/responses", "openai.gpt-5.5") == (200, ["/openai/v1/responses"])
    # a maker the rule doesn't know: asked at /v1, then /openai/v1, and from then on there
    assert ask("/v1/chat/completions", "newmaker.model-1") == (
        200, ["/v1/chat/completions", "/openai/v1/chat/completions"])
    assert ask("/v1/chat/completions", "newmaker.model-1") == (200, ["/openai/v1/chat/completions"])
    # learned per API: Responses still guesses first
    assert ask("/v1/responses", "newmaker.model-1") == (200, ["/v1/responses", "/openai/v1/responses"])
    # served at neither: the first refusal each time, nothing learned
    for _ in range(2):
        status, paths = ask("/v1/chat/completions", "ghost.model-1")
        assert status == 400 and paths == ["/v1/chat/completions", "/openai/v1/chat/completions"]


def test_mantle_keeps_another_refusal_and_leaves_others_alone(monkeypatch):
    monkeypatch.setattr(bedrock_auth, "_learned", set())
    seen: list[str] = []

    async def send(request, **kwargs):
        seen.append(str(request.url))
        if request.url.path.startswith("/openai/"):
            return httpx.Response(429, json={"error": {"message": "slow down"}}, request=request)
        return httpx.Response(400, json={"error": {"message": "model is not supported on this route"}},
                              request=request)

    request = httpx.Request("POST", MANTLE_V1 + "/chat/completions", json={"model": "newmaker.model-2"})
    assert asyncio.run(bedrock_auth.mantle_send(send, request)).status_code == 429
    assert ("bedrock-mantle.us-east-1.api.aws", "mantle-route:newmaker.model-2", "chat") in bedrock_auth._learned
    # a GET, and a host that isn't Mantle, go once, as they are
    seen.clear()
    other = httpx.Request("POST", "https://bedrock-runtime.us-east-1.amazonaws.com/v1/chat/completions",
                          json={"model": "x.y"})
    asyncio.run(bedrock_auth.mantle_send(send, other))
    asyncio.run(bedrock_auth.mantle_send(send, httpx.Request("GET", MANTLE_V1 + "/models")))
    assert seen == ["https://bedrock-runtime.us-east-1.amazonaws.com/v1/chat/completions", MANTLE_V1 + "/models"]


def test_a_mantle_client_asks_at_the_learned_prefix_signed(aws):
    from openprogram.models.providers.http_transport.http_client import build_async_client

    aws.setattr(bedrock_auth, "_learned", set())
    aws.setenv("AWS_ACCESS_KEY_ID", "AKIDENV")
    aws.setenv("AWS_SECRET_ACCESS_KEY", "e")
    sent = []

    async def handle(self, request):
        await request.aread()
        sent.append((request.url.path, request.headers.get("authorization", "")))
        if request.url.path.startswith("/openai/"):
            return httpx.Response(200, json={}, request=request)
        return httpx.Response(400, json={"error": {"message": "model isn't supported on this route"}},
                              request=request)

    aws.setattr(AsyncManagedHTTPTransport, "handle_async_request", handle)

    async def ask():
        client = build_async_client(consumer="provider.openai.sdk",
                                    configured_origin="https://bedrock-mantle.eu-west-1.api.aws")
        async with client:
            return (await client.post("https://bedrock-mantle.eu-west-1.api.aws/v1/chat/completions",
                                      json={"model": "newmaker.model-3"},
                                      headers={"Authorization": "Bearer <authenticated>"})).status_code

    assert asyncio.run(ask()) == 200 and asyncio.run(ask()) == 200
    assert [path for path, _ in sent] == ["/v1/chat/completions", "/openai/v1/chat/completions",
                                          "/openai/v1/chat/completions"]
    assert all(auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDENV/") for _, auth in sent)
