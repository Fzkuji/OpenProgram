"""Generic PKCE + localhost-callback OAuth login.

Most ChatGPT / Anthropic / Google OAuth flows fit the same mold:

  1. Generate PKCE verifier + challenge
  2. Open the authorize URL in the user's browser with ``code_challenge``
  3. Start a local HTTP server on a known port
  4. The browser redirects back with ``?code=...``
  5. Exchange ``code`` + ``verifier`` → access_token + refresh_token

We implement the flow generically and accept a :class:`PkceConfig` that
captures the per-provider differences (client_id, authorize URL, token
URL, redirect URI, scopes, optional audience). Provider plugins
instantiate ``PkceLoginMethod(cfg)`` at registration time; the methods
registry ends up holding one configured method per provider that
supports PKCE.

Two optional fallbacks match the Hermes / openclaw UX:

  * Manual code paste — if the localhost callback can't bind (firewall,
    remote SSH session), the user pastes the redirect URL; we parse
    ``code`` out of it.
  * VPS hint — :class:`LoginUi` implementations can decide to show
    "open this URL on your local machine" instead of auto-opening.

The HTTP exchange uses ``httpx`` but doesn't import it at module load —
tests of the state machine don't need the network.
"""
from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import os
import secrets
import sys
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlparse, parse_qs

from openprogram.host._platform.language import explained, said, tr

from ..types import (
    Credential,
    CredentialData,
    LoginMethod,
    LoginUi,
)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class PkceConfig:
    """Everything that varies per-provider for a PKCE flow.

    ``callback_port`` determines the ``REDIRECT_URI``. Providers are
    picky about that URI being pre-registered on the OAuth app server
    side, so we surface both the port and the path in config rather
    than hard-coding.

    ``extra_authorize_params`` holds provider-specific things like
    ``"audience"`` (Auth0-style) or ``"originator"`` (ChatGPT) that
    aren't part of the OAuth 2.0 core. Adding a new provider never
    means modifying this module — just a new config record.
    """

    authorize_url: str
    token_url: str
    client_id: str
    scopes: list[str] = field(default_factory=list)
    callback_port: int = 1455              # openclaw / pi-ai default for Codex
    callback_path: str = "/auth/callback"
    extra_authorize_params: dict[str, str] = field(default_factory=dict)
    extra_token_params: dict[str, str] = field(default_factory=dict)
    state_length_bytes: int = 16
    # The hostname that appears in the OAuth redirect_uri we send to the
    # authorization server. OAuth 2.0 matches this as a LITERAL STRING
    # against the redirect registered on the OAuth app side — changing
    # it to "127.0.0.1" would make OpenAI reject the authorize request
    # with unknown_error. Keep this as whatever the OAuth app owner
    # registered (almost always "localhost").
    callback_host: str = "localhost"
    # The IP the callback server actually listens on. We pin IPv4
    # loopback because browsers resolve `localhost` → 127.0.0.1 first
    # on most systems; binding the string "localhost" may resolve to
    # ::1 (IPv6) and miss the IPv4 request. Kept separate from
    # callback_host so the advertised redirect_uri stays literal.
    callback_bind_ip: str = "127.0.0.1"
    # Maximum time we wait for the browser to come back with a code.
    # Longer than you'd think — the user might get distracted, log in,
    # complete MFA, etc.
    timeout_seconds: float = 300.0
    # Some OAuth apps (Anthropic's Claude login) register a FIXED hosted
    # redirect that shows the user an authorization code to copy, rather
    # than redirecting to a loopback URL. There's no localhost callback to
    # bind — the user pastes the displayed ``code#state`` back. When set,
    # ``run()`` skips the callback server and the advertised redirect_uri
    # is ``redirect_uri_override`` verbatim (must match the app's
    # registered redirect exactly).
    manual_paste_only: bool = False
    redirect_uri_override: str = ""
    # Anthropic's token endpoint wants the body as JSON, not form-urlencoded.
    # When set, ``_exchange_code_for_tokens`` posts JSON directly instead of
    # trying form first.
    token_use_json: bool = False
    # xAI authorize requires a nonce claim on the request.
    include_nonce: bool = False
    # xAI token exchange re-validates the PKCE challenge; echo it back.
    token_echo_challenge: bool = False
    # Also show a paste box (web UI) so a missed loopback still works.
    also_prompt_paste: bool = False


class OAuthExchangeError(RuntimeError):
    """Safe, structured token-endpoint failure; never retain response bodies."""

    def __init__(self, status: int, category: str) -> None:
        self.status = status
        self.category = category
        hints = {
            "invalid_grant": "The authorization code expired or was already used. Start a new sign-in.",
            "access_denied": "The provider denied this sign-in. Check account or workspace access.",
            "unsupported_country_region_territory": "The provider does not support sign-in from this region.",
            "forbidden": "The token endpoint refused access. Check the application's network/proxy and account access; this status alone does not identify the cause.",
            "rate_limited": "Too many sign-in attempts. Wait before starting a new sign-in.",
            "unavailable": "The authentication service is unavailable. Try a new sign-in later.",
            "rejected": "The token endpoint rejected this sign-in. Start a new sign-in.",
        }
        hints_zh = {
            "invalid_grant": "授权码已过期或已使用。请重新登录。",
            "access_denied": "服务商拒绝了这次登录。请检查账号或工作区的访问权限。",
            "unsupported_country_region_territory": "服务商不支持在这个地区登录。",
            "forbidden": "令牌端点拒绝访问。请检查应用的网络或代理，以及账号的访问权限；仅凭这个状态码不能确定原因。",
            "rate_limited": "登录次数过多。请稍后再重新登录。",
            "unavailable": "认证服务不可用。请稍后重新登录。",
            "rejected": "令牌端点拒绝了这次登录。请重新登录。",
        }
        self.zh = f"换取令牌失败：{status}。{hints_zh[category]}"
        super().__init__(f"token exchange failed: {status}. {hints[category]}")


@dataclass
class PkceTokens:
    """Raw token-endpoint response; caller converts to :class:`Credential`."""

    access_token: str
    refresh_token: str
    expires_in: int
    id_token: str = ""
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# LoginMethod implementation
# ---------------------------------------------------------------------------

def _generate_pkce(length_bytes: int = 32) -> tuple[str, str]:
    """Generate (verifier, challenge) for PKCE S256.

    RFC 7636 permits 43-128 chars; 32 random bytes → 43 chars after
    base64url encoding (minus padding), which is the minimum. Minimum
    is fine — the challenge hashes to 32 bytes of SHA-256 either way.
    """
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(length_bytes)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class PkceLoginMethod(LoginMethod):
    """OAuth 2.0 authorization code + PKCE.

    Instances are typically built once per provider at plugin registration
    time. The method is re-usable across many logins — nothing per-user
    is stored on the instance.
    """

    method_id = "pkce_oauth"

    def __init__(
        self,
        provider_id: str,
        config: PkceConfig,
        *,
        metadata: dict | None = None,
    ) -> None:
        self.provider_id = provider_id
        self._cfg = config
        self._metadata = dict(metadata or {})

    async def run(self, ui: LoginUi) -> Credential:
        verifier, challenge = _generate_pkce()
        state = secrets.token_hex(self._cfg.state_length_bytes)
        if self._cfg.manual_paste_only:
            # Hosted-redirect flow (Anthropic): no loopback to bind; the
            # advertised redirect_uri must be the app's registered hosted
            # callback verbatim, and state is the PKCE verifier so the
            # exchange can echo it back.
            redirect_uri = self._cfg.redirect_uri_override
            state = verifier

        def _build_auth_url(uri: str) -> str:
            params = {
                "client_id": self._cfg.client_id,
                "redirect_uri": uri,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                **self._cfg.extra_authorize_params,
            }
            if self._cfg.include_nonce:
                params["nonce"] = secrets.token_hex(16)
            if self._cfg.scopes:
                params["scope"] = " ".join(self._cfg.scopes)
            return f"{self._cfg.authorize_url}?{urlencode(params)}"

        await ui.show_progress(tr("Opening browser for authentication…", "正在打开浏览器进行登录…"))
        if self._cfg.manual_paste_only:
            auth_url = _build_auth_url(redirect_uri)
            await ui.open_url(auth_url)
            # The hosted page shows a ``code#state`` string. Ask for it,
            # split on '#', and exchange. (No callback server to race.)
            raw = (await ui.prompt(
                tr("After authorizing, paste the code shown on the page "
                   "(looks like 'xxxxx#yyyyy')",
                   "授权后，粘贴页面上显示的代码（格式如“xxxxx#yyyyy”）"),
            )).strip()
            code = raw.split("#", 1)[0].strip()
            if not code:
                raise explained(ValueError("no authorization code pasted"), "没有粘贴授权码")
            tokens = await _exchange_code_for_tokens(
                cfg=self._cfg, code=code, verifier=verifier,
                redirect_uri=redirect_uri, state=state, challenge=challenge,
            )
            return self._credential_from_tokens(tokens)

        # Web LoginUi.prompt is cancel-safe (a Future). CLI prompt uses
        # blocking input() and must not be raced. Race only on the web
        # session object (`_s`) or when the provider asked for paste.
        use_paste = self._cfg.also_prompt_paste and hasattr(ui, "_s")
        try:
            runner, code_future, actual_port = await _start_callback_server(self._cfg, state)
        except RuntimeError as exc:
            if not use_paste or "Can't bind" not in str(exc):
                raise
            redirect_uri = f"http://{self._cfg.callback_host}:{self._cfg.callback_port}{self._cfg.callback_path}"
            auth_url = _build_auth_url(redirect_uri)
            await ui.show_progress(said(exc))
            await ui.open_url(auth_url)
            code = await _ask_manual_paste(ui, state)
        else:
            redirect_uri = f"http://{self._cfg.callback_host}:{actual_port}{self._cfg.callback_path}"
            auth_url = _build_auth_url(redirect_uri)
            try:
                await ui.open_url(auth_url)
                if use_paste:
                    code = await _race_future_and_manual_paste(
                        ui=ui, cfg=self._cfg, expected_state=state, code_future=code_future,
                    )
                else:
                    try:
                        code = await asyncio.wait_for(code_future, timeout=self._cfg.timeout_seconds)
                    except asyncio.TimeoutError:
                        raise explained(TimeoutError(f"OAuth flow timed out after {self._cfg.timeout_seconds}s. "
                                                     "Browser didn't redirect back to the local callback. "
                                                     "If you're on SSH, forward the port with "
                                                     f"`ssh -L {actual_port}:{self._cfg.callback_host}:{actual_port} <host>` and retry."),
                                        f"登录在 {self._cfg.timeout_seconds} 秒内没有完成：浏览器没有返回本地回调地址。如果通过 SSH 连接，请用 "
                                        f"ssh -L {actual_port}:{self._cfg.callback_host}:{actual_port} <host> 转发该端口，然后重试。")
            finally:
                await runner.cleanup()

        await ui.show_progress(tr("Completing sign-in…", "正在完成登录…"))
        tokens = await _exchange_code_for_tokens(
            cfg=self._cfg, code=code, verifier=verifier, redirect_uri=redirect_uri,
            challenge=challenge,
        )
        return self._credential_from_tokens(tokens)

    def _credential_from_tokens(self, tokens: "PkceTokens") -> Credential:
        expires_at_ms = int(time.time() * 1000) + tokens.expires_in * 1000
        # Surface the account email into metadata so every surface can label
        # the account without re-decoding the token response. Anthropic nests
        # it under account.email_address; others may put it at top level.
        metadata = dict(self._metadata)
        acct = tokens.extra.get("account") if isinstance(tokens.extra, dict) else None
        email = ""
        if isinstance(acct, dict):
            email = acct.get("email_address") or acct.get("email") or ""
        if email and "email" not in metadata:
            metadata["email"] = email
        return Credential(
            provider_id=self.provider_id,
            kind="oauth",
            payload=CredentialData(
                kind="oauth",
                auth_value=tokens.access_token,
                data={
                    "refresh_token": tokens.refresh_token,
                    "expires_at_ms": expires_at_ms,
                    "scope": list(self._cfg.scopes),
                    "client_id": self._cfg.client_id,
                    "token_endpoint": self._cfg.token_url,
                    "id_token": tokens.id_token,
                    "extra": tokens.extra,
                },
            ),
            source="web",
            metadata=metadata,
        )


# ---------------------------------------------------------------------------
# Callback + manual-paste race
# ---------------------------------------------------------------------------

async def _race_future_and_manual_paste(
    *,
    ui: LoginUi,
    cfg: PkceConfig,
    expected_state: str,
    code_future: asyncio.Future[str],
) -> str:
    """Race an already-bound callback future against manual URL paste."""
    callback_task = asyncio.ensure_future(code_future)
    prompt_task = asyncio.create_task(_ask_manual_paste(ui, expected_state))

    try:
        done, _pending = await asyncio.wait(
            [callback_task, prompt_task],
            return_when=asyncio.FIRST_COMPLETED,
            timeout=cfg.timeout_seconds,
        )
    finally:
        for t in (callback_task, prompt_task):
            if not t.done():
                t.cancel()

    if not done:
        raise explained(TimeoutError(f"OAuth flow timed out after {cfg.timeout_seconds}s"), f"登录在 {cfg.timeout_seconds} 秒内没有完成")
    return done.pop().result()


async def _start_callback_server(
    cfg: PkceConfig, expected_state: str,
) -> tuple[object, asyncio.Future[str], int]:
    """Bind to loopback, returning ``(runner, code_future, actual_port)``."""
    try:
        from aiohttp import web  # type: ignore[import]
    except ImportError as e:
        raise explained(RuntimeError("aiohttp is required for the OAuth callback server. "
                                     "Reinstall the complete OpenProgram release."),
                        "登录回调服务器需要 aiohttp。请重新安装完整的 OpenProgram 发行版。") from e

    code_future: asyncio.Future[str] = asyncio.get_event_loop().create_future()

    async def handle(request):
        qs = request.query
        got_state = qs.get("state", "")
        code = qs.get("code", "")
        if got_state != expected_state:
            if not code_future.done():
                code_future.set_exception(
                    explained(RuntimeError("OAuth state mismatch — possible CSRF"), "OAuth state 不一致，可能是 CSRF")
                )
            return web.Response(
                status=400,
                text=tr("State mismatch. You can close this window.", "state 不一致。可以关闭这个窗口。"),
                content_type="text/plain",
            )
        if not code:
            err = qs.get("error") or "missing_code"
            if not code_future.done():
                code_future.set_exception(
                    explained(RuntimeError(f"OAuth flow failed: {err}"), f"登录失败：{err}")
                )
            return web.Response(
                status=400,
                text=tr(f"OAuth error: {err}. You can close this window.", f"登录错误：{err}。可以关闭这个窗口。"),
                content_type="text/plain",
            )
        if not code_future.done():
            code_future.set_result(code)
        return web.Response(
            text=tr("Authorization received. Return to OpenProgram to finish sign-in.", "已收到授权。请返回 OpenProgram 完成登录。"),
            content_type="text/plain",
        )

    app = web.Application()
    app.router.add_get(cfg.callback_path, handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, cfg.callback_bind_ip, cfg.callback_port)
    try:
        await site.start()
    except OSError as e:
        # EADDRINUSE — another process already owns 127.0.0.1:<port>
        # (stale codex-cli / pi-ai callback server, usually). Surface
        # this clearly so the user can kill the other process; don't
        # let the manual-paste arm be the only option without saying
        # why the callback won't fire.
        await runner.cleanup()
        reason, reason_zh = await asyncio.to_thread(_port_refused_reason, cfg.callback_port, e)
        raise explained(RuntimeError(f"Can't bind {cfg.callback_bind_ip}:{cfg.callback_port} for the OAuth "
                                     f"callback ({e.__class__.__name__}: {e}). {reason}"),
                        f"无法在 {cfg.callback_bind_ip}:{cfg.callback_port} 监听登录回调（{e.__class__.__name__}: {e}）。{reason_zh}") from e
    actual_port = cfg.callback_port
    if actual_port == 0 and getattr(site, "_server", None) is not None:
        sockets = getattr(site._server, "sockets", None) or ()
        if sockets:
            actual_port = int(sockets[0].getsockname()[1])
    return runner, code_future, actual_port


def _port_refused_reason(port: int, error: OSError) -> tuple[str, str]:
    """Why ``port`` could not be bound and what to do, with commands this system has, in English and in Chinese."""
    from openprogram.host.worker.ports import describe_port_owner

    windows = sys.platform == "win32"
    owner = describe_port_owner(port)
    if owner is not None and (os.getpid() in owner.pids or owner.kind == "openprogram"):
        # The holder can be the Worker: ending it would stop every conversation and job.
        holder = "" if os.getpid() in owner.pids else owner.detail
        holder, holder_zh = (f" ({holder})", f"（{holder}）") if holder else ("", "")
        return (f"Another sign-in in OpenProgram is waiting on that port{holder}. Finish or cancel it in the App, "
                "the Web UI or the terminal where it was started, then retry; a sign-in nobody finishes ends by "
                "itself after a few minutes.",
                f"OpenProgram 中的另一次登录正在使用该端口{holder_zh}。请在启动它的应用、Web 界面或终端中完成或取消它，然后重试；"
                "没有完成的登录会在几分钟后自动结束。")
    if owner is not None:
        end = "; ".join(f"`taskkill /PID {pid} /F`" if windows else f"`kill {pid}`" for pid in owner.pids)
        return (f"Another process is already listening there: {owner.detail}. End it with {end}, then retry.",
                f"另一个进程已在监听该端口：{owner.detail}。请用 {end} 结束它，然后重试。")
    if windows and error.errno == errno.EACCES:
        # Hyper-V, WSL and Docker reserve port ranges that nothing listens on.
        return ("Windows may have reserved that port; "
                "`netsh interface ipv4 show excludedportrange protocol=tcp` lists the reserved ranges.",
                "Windows 可能保留了该端口；`netsh interface ipv4 show excludedportrange protocol=tcp` 列出保留的端口范围。")
    find = f"netstat -ano -p TCP | findstr :{port}" if windows else f"lsof -iTCP:{port} -sTCP:LISTEN"
    return ("Another process is already listening there — likely a stale `codex login` or "
            f"`pi` process. Find it with `{find}` and end it, then retry.",
            f"另一个进程已在监听该端口，可能是没有结束的 `codex login` 或 `pi` 进程。请用 `{find}` 找到并结束它，然后重试。")


async def _run_callback_server(cfg: PkceConfig, expected_state: str, on_ready=None) -> str:
    """Bind to localhost:<port>, accept one request, return the ``code``
    parameter after validating state. Raises if the request doesn't
    match or the port can't be bound."""
    runner, code_future, _port = await _start_callback_server(cfg, expected_state)
    try:
        if on_ready is not None:
            await on_ready()
        return await code_future
    finally:
        await runner.cleanup()


async def _ask_manual_paste(ui: LoginUi, expected_state: str) -> str:
    """Prompt user to paste the redirect URL. Extract ``code`` out of it.

    Accepts three shapes:
      * a full redirect URL (``http://localhost:1455/auth/callback?code=…``)
      * just the query string (``code=…&state=…``)
      * just the code value

    URLs and query strings must carry this attempt's state. A bare code
    remains supported for providers that display only the code.
    """
    raw = await ui.prompt(
        tr("If the browser callback doesn't complete, paste the redirect URL here", "如果浏览器回调没有完成，请在这里粘贴重定向后的 URL"),
    )
    raw = raw.strip()
    if not raw:
        raise explained(ValueError("no redirect URL supplied"), "没有提供重定向后的 URL")
    if raw.startswith("http"):
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        if qs.get("state", [""])[0] != expected_state:
            raise explained(ValueError("This callback belongs to a different sign-in. Use the current sign-in URL."),
                            "这个回调属于另一次登录。请使用本次登录的 URL。")
        code_values = qs.get("code") or []
        if not code_values:
            raise explained(ValueError("No authorization code in the pasted callback URL."), "粘贴的回调 URL 中没有授权码。")
        return code_values[0]
    if "code=" in raw:
        qs = parse_qs(raw)
        if qs.get("state", [""])[0] != expected_state:
            raise explained(ValueError("This callback belongs to a different sign-in. Use the current sign-in URL."),
                            "这个回调属于另一次登录。请使用本次登录的 URL。")
        code_values = qs.get("code") or []
        if code_values:
            return code_values[0]
    return raw


async def _exchange_code_for_tokens(
    *, cfg: PkceConfig, code: str, verifier: str, redirect_uri: str,
    state: str = "", challenge: str = "",
) -> PkceTokens:
    """POST the auth code + PKCE verifier to the token endpoint.

    Most providers accept form-urlencoded; a few (Anthropic) accept JSON.
    We try form first — it's the RFC default — and fall back to JSON if
    we see a 400 that complains about content type.

    ``state`` is included when given — Anthropic's token endpoint requires
    it echoed back alongside the code.
    """
    from openprogram.host.security.safe_http import configured_safe_async_client
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    params = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "client_id": cfg.client_id,
        "redirect_uri": redirect_uri,
        **cfg.extra_token_params,
    }
    if state:
        params["state"] = state
    if cfg.token_echo_challenge and challenge:
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
    token_origin = normalize_origin(cfg.token_url)
    async with configured_safe_async_client(
        "provider.configured_api",
        token_origin,
        owner_exception=OwnerURLException(
            consumer="provider.configured_api", origin=token_origin
        ),
    ) as client:
        if cfg.token_use_json:
            resp = await client.post(cfg.token_url, json=params)
        else:
            resp = await client.post(
                cfg.token_url,
                data=params,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if resp.status_code == 400 and "content-type" in resp.text.lower():
                resp = await client.post(cfg.token_url, json=params)
        if resp.status_code != 200:
            category = {403: "forbidden", 429: "rate_limited"}.get(resp.status_code, "unavailable" if resp.status_code >= 500 else "rejected")
            try:
                error = resp.json().get("error")
                code = error.get("code") or error.get("type") if isinstance(error, dict) else error
                if code in {"invalid_grant", "access_denied", "unsupported_country_region_territory"}:
                    category = code
            except (ValueError, TypeError, AttributeError):
                pass
            raise OAuthExchangeError(resp.status_code, category)
        data = resp.json()

    for key in ("access_token", "refresh_token", "expires_in"):
        if key not in data:
            raise explained(RuntimeError(f"token response missing {key!r}"), f"令牌响应缺少 {key}")
    return PkceTokens(
        access_token=data["access_token"],
        refresh_token=data["refresh_token"],
        expires_in=int(data["expires_in"]),
        id_token=data.get("id_token", ""),
        extra={k: v for k, v in data.items()
               if k not in ("access_token", "refresh_token", "expires_in", "id_token")},
    )
