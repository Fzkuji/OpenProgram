"""Anthropic API-key authentication."""
from openprogram.models.auth.credential_provider import ProviderAuthConfig, register_provider_config
from openprogram.models.auth.types import Credential
from openprogram.models.auth.provider_policy import require_api_key

PROVIDER_ID = "anthropic"


def _anthropic_refresh(cred: Credential) -> Credential:
    require_api_key(cred.payload.auth_value, is_subscription=cred.kind != "api_key")
    return cred


def register_anthropic_auth() -> None:
    register_provider_config(ProviderAuthConfig(
        provider_id=PROVIDER_ID, refresh=_anthropic_refresh, async_refresh=None,
    ))


register_anthropic_auth()
