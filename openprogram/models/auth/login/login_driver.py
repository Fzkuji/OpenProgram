"""Surface-agnostic login driver.

Given ``(provider, method, LoginUi)`` it runs the login and returns a
``Credential``; :func:`persist` adds it to the provider's list (a sign-in of
an account already listed renews that row). Every surface — the CLI terminal, the web UI, the TUI — supplies
its OWN ``LoginUi`` (forwarding ``open_url`` / ``prompt`` / ``show_progress`` /
``show_code`` to its frontend), so the flow logic lives here exactly once.

This is the piece that lets web and TUI offer the same native logins the CLI
has, instead of punting to "use the other surface". The method ids come from
``openprogram/models/auth/login/login_method_registry.py``:

  api_key          paste a static key (prompted through the ui if not supplied)
  import_from_cli  copy/link an existing vendor-CLI credential (no interaction)
  pkce_oauth       browser PKCE OAuth via PkceLoginMethod (already LoginUi-based)
  device_code      browser device-code OAuth (bridged onto the ui below)
  paste_token      paste an access token (Grok; a GitHub token for Copilot)
"""
from __future__ import annotations

import contextlib
import logging

import asyncio
from typing import Optional

from openprogram.host._platform.language import tr

from ..provider_port import sign_in_steps, signed_in
from ..types import AuthConfigError
from ..types import Credential
from ..types import LoginUi

_log = logging.getLogger(__name__)


async def run_login(
    provider: str,
    method: str,
    ui: LoginUi,
    *,
    api_key: Optional[str] = None,
    label: str = "",
    source: str = "web",
) -> Credential:
    """Run ``method`` for ``provider`` through ``ui`` and return the credential."""
    from openprogram.models.auth.provider_policy import (
        UNSUPPORTED_PROVIDERS, API_KEY_REQUIRED, API_KEY_REQUIRED_ZH,
    )
    if provider in UNSUPPORTED_PROVIDERS or (provider == "anthropic" and method != "api_key"):
        raise AuthConfigError(API_KEY_REQUIRED, zh=API_KEY_REQUIRED_ZH)
    from .credential_login import api_key_credential, import_from_cli

    if method == "api_key":
        key = (api_key or "").strip() or (await ui.prompt(tr("Paste the API key", "粘贴 API 密钥"), secret=True)).strip()
        cred = api_key_credential(provider, key)

    elif method == "import_from_cli":
        await ui.show_progress(tr(f"Importing your existing {provider} login…", f"正在导入现有的 {provider} 登录…"))
        cred = import_from_cli(provider)

    elif method == "pkce_oauth":
        from ..methods.pkce_oauth import PkceLoginMethod
        cfg = _pkce_config(provider)
        store_provider = _credential_provider_id(provider)
        cred = await PkceLoginMethod(provider_id=store_provider, config=cfg).run(ui)

    elif method == "paste_token":
        if provider == "xai-subscription":
            import_pasted_token = sign_in_steps(provider).import_pasted_token
            prompt = tr("Paste the Grok access token", "粘贴 Grok 访问令牌")
        elif provider == "github-copilot":
            import_pasted_token = sign_in_steps(provider).import_pasted_token
            prompt = tr("Paste a GitHub token", "粘贴 GitHub 令牌")
        else:
            raise AuthConfigError(f"no paste-token login for {provider!r}", zh=f"{provider} 不支持粘贴令牌登录")
        token = (api_key or "").strip() or (await ui.prompt(prompt, secret=True)).strip()
        cred = import_pasted_token(token)

    elif method == "device_code":
        cred = await _run_device_code(provider, ui)

    else:
        raise AuthConfigError(f"unsupported login method: {method!r}", zh=f"不支持的登录方式：{method}")

    from ..account.account_labels import apply_account_label

    if cred.source != "import":
        cred.source = source
    if provider == "openai-codex" and cred.kind == "oauth":
        auth_adapter = sign_in_steps(provider)
        with contextlib.suppress(Exception):
            cred.identity.setdefault("account_id", auth_adapter.extract_account_id(cred.payload.auth_value))
        plan = auth_adapter.plan_of(str(cred.payload.data.get("id_token") or ""), cred.payload.auth_value)
        if plan:
            cred.identity.setdefault("plan", plan)
    return apply_account_label(cred, label)


def _credential_provider_id(provider: str) -> str:
    """The credential pool for this provider."""
    return provider


def _pkce_config(provider: str):
    """Build the provider's supported PKCE configuration."""
    if provider in ("openai-codex", "xai-subscription", "gemini-subscription"):
        return sign_in_steps(provider).build_pkce_config()
    raise AuthConfigError(f"no PKCE config registered for {provider!r}", zh=f"{provider} 不支持浏览器登录（PKCE）")


async def _run_device_code(provider: str, ui: LoginUi) -> Credential:
    """Device-code OAuth (GitHub Copilot today), run by the provider's own
    sign-in steps through ``ui``."""
    if provider != "github-copilot":
        raise AuthConfigError(f"no device-code login for {provider!r}", zh=f"{provider} 不支持设备代码登录")
    return await sign_in_steps(provider).device_code_login(ui)


def persist(cred: Credential) -> Credential:
    """Add a freshly obtained credential to the provider's list and return
    the row as stored: a sign-in of an account already listed (same email
    or account id) renews that row in place instead of adding another. A
    ChatGPT sign-in is handed to Codex too (``provider_port.signed_in``)."""
    from ..store import get_store
    kept = get_store().add_credential(cred)
    if kept.source != "import":
        # Codex is signed in to a ChatGPT account it has none of (magpie addLogin)
        try:
            signed_in(kept)
        except Exception as exc:  # noqa: BLE001 - the sign-in is stored; Codex keeps its own
            _log.info("a new sign-in wasn't handed on: %s", type(exc).__name__)
    return kept
