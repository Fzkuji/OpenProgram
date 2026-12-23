from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.models.auth.account.aliases import known_aliases
from openprogram.models.auth.account.aliases import resolve
from openprogram.models.auth import env_api_keys


@pytest.fixture(autouse=True)
def _no_auth_store(monkeypatch):
    """Blank out the AuthStore by default so the developer's real
    ~/.openprogram/auth credentials can't leak into assertions; tests
    that want a stored key re-monkeypatch it themselves."""
    import openprogram.models.auth.resolver as _resolver
    monkeypatch.setattr(
        _resolver, "resolve_store_api_key_sync", lambda *a, **k: None
    )


def test_resolve_maps_common_aliases_to_canonical_ids() -> None:
    assert resolve("codex") == "openai-codex"
    assert resolve("claude") == "anthropic"
    assert resolve("gemini") == "gemini-subscription"
    assert resolve("copilot") == "github-copilot"
    assert resolve("unknown-provider") == "unknown-provider"


def test_known_aliases_returns_copy() -> None:
    aliases = known_aliases()
    aliases["codex"] = "mutated"

    assert resolve("codex") == "openai-codex"


def test_resolve_provider_key_ignores_env_vars(monkeypatch) -> None:
    # Keys live in the AuthStore only. Shell vars — including ones other
    # tools repoint (ANTHROPIC_API_KEY aimed at DeepSeek, GH tokens) —
    # must never leak into provider auth.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "api-key")
    monkeypatch.setenv("ANTHROPIC_OAUTH_TOKEN", "oauth-token")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "copilot-token")

    assert env_api_keys.resolve_provider_key("anthropic") is None
    assert env_api_keys.resolve_provider_key("github-copilot") is None


def test_resolve_provider_key_supports_google_vertex_adc_via_explicit_credentials(monkeypatch, tmp_path: Path) -> None:
    creds = tmp_path / "adc.json"
    creds.write_text("{}")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")

    assert env_api_keys.resolve_provider_key("google-vertex") == "<authenticated>"


def test_resolve_provider_key_supports_google_vertex_default_adc_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(env_api_keys.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.delenv("CLOUDSDK_CONFIG", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv("GCLOUD_PROJECT", "demo-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "asia-east1")

    def signed_in(platform: str) -> bool:
        monkeypatch.setattr(env_api_keys, "sys", SimpleNamespace(platform=platform))
        return env_api_keys.resolve_provider_key("google-vertex") == "<authenticated>"

    for platform, folder in (("linux", tmp_path / ".config" / "gcloud"), ("win32", tmp_path / "Roaming" / "gcloud")):
        assert not signed_in(platform)
        folder.mkdir(parents=True)
        (folder / "application_default_credentials.json").write_text("{}")
        assert signed_in(platform)
    # gcloud's own variable names the folder on every system
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "own"))
    for platform in ("linux", "win32"):
        assert not signed_in(platform)
    (tmp_path / "own").mkdir()
    (tmp_path / "own" / "application_default_credentials.json").write_text("{}")
    assert signed_in("linux") and signed_in("win32")


def test_resolve_provider_key_returns_none_when_google_vertex_context_is_incomplete(monkeypatch, tmp_path: Path) -> None:
    creds = tmp_path / "adc.json"
    creds.write_text("{}")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project")
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)

    assert env_api_keys.resolve_provider_key("google-vertex") is None


def test_resolve_provider_key_detects_bedrock_credentials(monkeypatch, tmp_path) -> None:
    credentials = tmp_path / "credentials"
    credentials.write_text("[default]\naws_access_key_id = AKID\naws_secret_access_key = s\n")
    config = tmp_path / "config"
    config.write_text("[profile sso]\nsso_start_url = https://example.awsapps.com/start\n")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_BEARER_TOKEN_BEDROCK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_PROFILE", "default")

    assert env_api_keys.resolve_provider_key("amazon-bedrock") == "<authenticated>"
    # a profile Bedrock refuses (SSO) is no credential
    monkeypatch.setenv("AWS_PROFILE", "sso")
    assert env_api_keys.resolve_provider_key("amazon-bedrock") is None


def test_resolve_provider_key_reads_the_auth_store(monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "router-key")  # inert
    import openprogram.models.auth.resolver as _resolver
    monkeypatch.setattr(
        _resolver, "resolve_store_api_key_sync",
        lambda provider, *a, **k: "store-key" if provider == "openrouter" else None,
    )

    assert env_api_keys.resolve_provider_key("openrouter") == "store-key"
