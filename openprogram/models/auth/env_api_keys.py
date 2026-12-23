"""
Provider API-key resolution outside a model request.

A provider's keys are its credentials (``models/auth/store.py``): the
keys added in Settings or the CLI, and keys copied into the profile
from its initial environment. Model requests choose among them in
``models/auth/selection.py``; :func:`resolve_provider_key` gives the
callers outside a request (tools, probes, model listing) the key a
request would use now.

Amazon Bedrock (its runtime and Mantle) takes a Bedrock API key, which is
the provider's key like any other, or an AWS access key read locally
(``aws_access_key.py``). Google Vertex authenticates
through GCP's ADC instead of a bearer key.
"""
from __future__ import annotations

import os
from pathlib import Path
import logging
import sys

_log = logging.getLogger(__name__)


def resolve_provider_key(provider: str) -> str | None:
    """The key (API key, environment variable or helper command) a request
    of ``provider`` would send now, or the ``"<authenticated>"`` sentinel
    for a satisfied Bedrock / Vertex chain, or ``None``. Sign-in tokens are
    left out: the callers put this value in a key header."""
    if provider in _BEDROCK:
        # its Bedrock API key, else the sentinel for an access key that signs
        key = _store_key(provider)
        if key:
            return key
        return "<authenticated>" if _bedrock_access_key_ok() else None
    if provider == "google-vertex":
        key = _store_key(provider)
        if key:
            return key
        return "<authenticated>" if _vertex_adc_ok() else None
    if provider == "google-vertex-anthropic":
        return "<authenticated>" if _vertex_adc_ok() else None
    from openprogram.models.auth.resolver import resolve_store_api_key_sync
    from openprogram.models.auth.types import AuthCredentialProcessError
    try:
        return resolve_store_api_key_sync(provider)
    except AuthCredentialProcessError:
        # A configured helper that fails is an error the user must see.
        raise
    except Exception:
        _log.debug("key for %s not resolved", provider, exc_info=True)
        return None


# Providers whose credential is a cloud-credential chain (SigV4 / ADC), not a
# bearer key — resolve_provider_key returns the "<authenticated>" sentinel
# for them when the chain is satisfied.
_CLOUD_CRED_PROVIDERS = frozenset({
    "amazon-bedrock", "amazon-bedrock-mantle", "google-vertex", "google-vertex-anthropic",
})
_BEDROCK = frozenset({"amazon-bedrock", "amazon-bedrock-mantle"})


def _store_key(provider: str) -> str | None:
    from openprogram.models.auth.resolver import resolve_store_api_key_sync
    try:
        return resolve_store_api_key_sync(provider)
    except Exception:
        _log.debug("key for %s not resolved", provider, exc_info=True)
        return None


def env_vars_for(provider_id: str) -> list[str]:
    """The variables that hold ``provider_id``'s key, first preferred, from
    the provider's connection entry (``auth/login/login_method_registry.py``)."""
    from openprogram.models.auth.login.login_method_registry import env_vars
    return env_vars(provider_id)


def _bedrock_access_key_ok() -> bool:
    """An AWS access key Bedrock can sign with, read locally: the
    environment's, or a profile's in the AWS files. A profile that only
    names SSO, a role or a credential process is none, since Bedrock
    refuses those."""
    if not any(os.environ.get(name) for name in (
            "AWS_ACCESS_KEY_ID", "AWS_PROFILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE")) \
            and not (Path.home() / ".aws").is_dir():
        return False
    from openprogram.models.auth.aws_access_key import has_access_key
    return has_access_key()


def _gcloud_folder() -> Path:
    """Where ``gcloud`` keeps its settings and sign-ins, as google-auth looks for them."""
    named = os.environ.get("CLOUDSDK_CONFIG")
    if named:
        return Path(named)
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "gcloud"
    return Path.home() / ".config" / "gcloud"


def _vertex_adc_ok() -> bool:
    project = (
        os.environ.get("GOOGLE_CLOUD_PROJECT")
        or os.environ.get("GCLOUD_PROJECT")
        or os.environ.get("GOOGLE_VERTEX_PROJECT")
    )
    location = os.environ.get("GOOGLE_CLOUD_LOCATION") or os.environ.get("GOOGLE_VERTEX_LOCATION")
    if not project or not location:
        return False
    explicit = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if explicit and Path(explicit).is_file():
        return True
    return (_gcloud_folder() / "application_default_credentials.json").is_file()


def is_configured(provider_id: str) -> bool:
    """True when the provider has working credentials — an AuthStore key OR a
    satisfied cloud-credential chain (Bedrock AWS chain / Vertex ADC)."""
    return resolve_provider_key(provider_id) is not None


def provider_id_for_env_var(env_var: str) -> str | None:
    """The provider a key variable belongs to (the first listed owner)."""
    from openprogram.models.auth.login.login_method_registry import provider_for_env_var
    return provider_for_env_var(env_var)

def resolve_api_key_with_auth_store(provider_id: str) -> str | None:
    """The bearer value a request of ``provider_id`` would use now, of any
    credential kind, or ``None`` (for checks and model listing)."""
    try:
        from openprogram.models.auth.resolver import resolve_api_key_sync
        return resolve_api_key_sync(provider_id)
    except Exception as resolve_exc:
        # No traceback: it could carry key material.
        _log.debug("stored key resolution failed for %s (%s)", provider_id, type(resolve_exc).__name__)
        return None
