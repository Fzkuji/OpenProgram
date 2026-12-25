"""Building and storing a credential once a login method has produced it.

The login driver (web, TUI and ``openprogram providers keys <p> add``) calls
these: an API key becomes a credential, and an existing vendor-CLI login is
imported.
"""
from __future__ import annotations

from ..provider_port import sign_in_steps
from ..types import AuthConfigError, Credential, CredentialData


def api_key_credential(provider: str, api_key: str, *, source: str = "cli") -> Credential:
    """An ``api_key`` credential for ``provider``; refuses empty or unsupported keys."""
    from openprogram.models.auth.provider_policy import (
        UNSUPPORTED_PROVIDERS, API_KEY_REQUIRED, API_KEY_REQUIRED_ZH, require_api_key,
    )
    if provider in UNSUPPORTED_PROVIDERS:
        raise AuthConfigError(API_KEY_REQUIRED, zh=API_KEY_REQUIRED_ZH)
    key = (api_key or "").strip()
    if not key:
        raise AuthConfigError("empty API key — nothing to save", zh="API 密钥为空，未保存任何内容")
    require_api_key(key)
    return Credential(
        provider_id=provider,
        kind="api_key",
        payload=CredentialData(kind="api_key", auth_value=key),
        source=source,
    )


def import_from_cli(provider: str) -> Credential:
    """Delegate to the per-provider adapter's ``import_from_*`` helper.

    Adapters produce either writable OAuth (Codex — we rotate) or
    delegated read-only (Anthropic/Gemini/Qwen — external CLI rotates).
    The distinction is invisible here; we just hand off."""
    if provider == "openai-codex":
        auth_adapter = sign_in_steps("openai-codex")
        cred = auth_adapter.import_from_codex_file()
        if cred is None:
            raise AuthConfigError(
                f"{auth_adapter.codex_auth_path()} not found. "
                f"Run `codex login --device-auth` first, then re-run this command.",
                zh=f"找不到 {auth_adapter.codex_auth_path()}。请先运行 codex login --device-auth，然后重新运行这条命令。",
            )
        return cred
    if provider == "gemini-subscription":
        auth_adapter = sign_in_steps("gemini-subscription")
        cred = auth_adapter.import_from_gemini_cli()
        if cred is None:
            raise AuthConfigError(
                f"{auth_adapter.gemini_cli_credentials_path()} not found. "
                "Run `gemini` and choose \"Sign in with Google\" first, "
                "or sign in with Google directly.",
                zh=f"找不到 {auth_adapter.gemini_cli_credentials_path()}。请先运行 gemini 并选择“Sign in with Google”，或直接使用 Google 登录。",
            )
        return cred
    if provider == "xai-subscription":
        auth_adapter = sign_in_steps("xai-subscription")
        cred = auth_adapter.import_from_grok_cli()
        if cred is None:
            raise AuthConfigError(
                f"{auth_adapter.grok_cli_auth_path()} not found. "
                f"Run `grok login` first, or Sign in on the Grok Subscription card.",
                zh=f"找不到 {auth_adapter.grok_cli_auth_path()}。请先运行 grok login，或在 Grok Subscription 卡片中登录。",
            )
        return cred
    if provider == "qwen":
        from openprogram.models.auth.sources.qwen_cli import QwenCliSource
        from ..store import get_store
        creds = QwenCliSource().try_import(get_store().root)
        if not creds:
            raise AuthConfigError(
                "~/.qwen/oauth_creds.json not found. Run `qwen login` first.",
                zh="找不到 ~/.qwen/oauth_creds.json。请先运行 qwen login。",
            )
        return creds[0]
    raise AuthConfigError(f"no import-from-CLI adapter for {provider!r}", zh=f"{provider} 不支持从 CLI 导入登录")


__all__ = ["api_key_credential", "import_from_cli"]
