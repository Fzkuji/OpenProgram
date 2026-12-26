"""Adding a Google account to Antigravity CLI's: Google's sign-in under Antigravity's own OAuth client.

After yetone/magpie ``internal/provider/google.go`` (``antigravityApp``,
``startGoogleSignIn``, ``googleExchange``, ``AntigravityRisk``) and
``signin.go`` (``signInFlow``: ``begin``, ``callback``, ``claim``,
``pastedCallback``, ``ownCallback``, ``finish``) (MIT License, Copyright (c)
yetone).

The browser is sent to Google's sign-in page with Antigravity's client, its
scopes, PKCE and a state, and comes back to a listener of this sign-in's own
on ``localhost`` (``/oauth-callback``, a port of its own). The code is traded
for tokens at Google's token endpoint with the PKCE verifier, Google says
whose account it is (its ``tokeninfo``), and the sign-in is kept as agy
stores it, in a home of the account's own (``agy_accounts.add_signed_in``).
A browser that can't reach the listener ends on a page that won't load: the
address it ended on, pasted, finishes the sign-in (:func:`paste`). Tokens go
to Google's own endpoints alone and are never logged.
"""
from __future__ import annotations

import base64
import hashlib
import html
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

from openprogram.host._platform.language import current, said, speaking, tr

from . import agy_accounts

_log = logging.getLogger(__name__)

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
#: Google's word on whose account an access token is: its own endpoint, beside the token's.
TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
SCOPES = ("https://www.googleapis.com/auth/cloud-platform", "https://www.googleapis.com/auth/userinfo.email",
          "https://www.googleapis.com/auth/userinfo.profile", "https://www.googleapis.com/auth/cclog",
          "https://www.googleapis.com/auth/experimentsandconfigs")
CALLBACK = "/oauth-callback"
LOOPBACK = "localhost"
#: How long a sign-in waits for the browser.
WAIT = 600.0
#: What is said before an account is added (magpie ``AntigravityRisk``).
RISK = ("Google may suspend an Antigravity account it sees used from another agent. Use one you can afford to "
        "lose.")
RISK_ZH = "Google 可能会停用被其他 Agent 使用的 Antigravity 账号。请使用即使失去也没有关系的账号。"


@dataclass
class Flow:
    """One sign-in: its id, state and PKCE verifier, the address the browser
    comes back to, and how it stands (``waiting``, ``done``, ``failed``,
    ``canceled``)."""

    id: str
    state: str
    verifier: str
    redirect: str = ""
    url: str = ""
    status: str = "waiting"
    user: str = ""
    message: str = ""
    error: str = ""
    claimed: bool = False
    language: str = field(default_factory=current)  # of the person signing in
    server: Optional[ThreadingHTTPServer] = field(default=None, repr=False)
    done: threading.Event = field(default_factory=threading.Event, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def view(self) -> dict[str, Any]:
        return {"id": self.id, "state": self.status, "url": self.url, "user": self.user,
                "message": self.message, "error": self.error, "pasteCallback": True}


_flows: dict[str, Flow] = {}
_flows_lock = threading.Lock()


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def authorize_url(redirect: str, state: str, challenge: str) -> str:
    """Google's sign-in page's link under Antigravity's client (magpie ``startGoogleSignIn``)."""
    client_id, _ = agy_accounts.oauth_client()
    if not client_id:
        raise agy_accounts.SwitchRefused(
            "Antigravity OAuth client credentials are not configured; install agy or set "
            "OPENPROGRAM_AGY_CLIENT_ID and OPENPROGRAM_AGY_CLIENT_SECRET",
            zh="没有配置 Antigravity OAuth 客户端凭据；请安装 agy，或设置 OPENPROGRAM_AGY_CLIENT_ID 和 OPENPROGRAM_AGY_CLIENT_SECRET",
        )
    query = {"client_id": client_id, "redirect_uri": redirect, "response_type": "code",
             "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": state,
             "code_challenge": challenge, "code_challenge_method": "S256"}
    return AUTHORIZE_URL + "?" + urlencode(query)


def start(*, open_browser: bool = False) -> dict[str, Any]:
    """Start a sign-in: its listener on a port of its own, and the link to
    Google's page (opened in the browser with ``open_browser``)."""
    client_id, client_secret = agy_accounts.oauth_client()
    if not client_id or not client_secret:
        raise agy_accounts.SwitchRefused(
            "Antigravity OAuth client credentials are not configured; install agy or set "
            "OPENPROGRAM_AGY_CLIENT_ID and OPENPROGRAM_AGY_CLIENT_SECRET",
            zh="没有配置 Antigravity OAuth 客户端凭据；请安装 agy，或设置 OPENPROGRAM_AGY_CLIENT_ID 和 OPENPROGRAM_AGY_CLIENT_SECRET",
        )
    flow = Flow(id=secrets.token_urlsafe(12), state=secrets.token_urlsafe(24), verifier=secrets.token_urlsafe(48))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(flow))
    server.daemon_threads = True
    flow.server = server
    flow.redirect = f"http://{LOOPBACK}:{server.server_address[1]}{CALLBACK}"
    flow.url = authorize_url(flow.redirect, flow.state, _challenge(flow.verifier))
    with _flows_lock:
        _flows[flow.id] = flow
    threading.Thread(target=server.serve_forever, name="agy-sign-in", daemon=True).start()
    late = tr("the sign-in waited too long; start it again", "登录等待时间过长，请重新开始")
    timer = threading.Timer(WAIT, lambda: _finish(flow, "canceled", error=late))
    timer.daemon = True
    timer.start()
    if open_browser:
        from .applink import system_open
        try:
            system_open(flow.url)
        except OSError as exc:
            _log.info("agy: opening Google's sign-in: %s", exc)
    return flow.view()


def status(flow_id: str) -> Optional[dict[str, Any]]:
    with _flows_lock:
        flow = _flows.get(flow_id)
    return flow.view() if flow is not None else None


def cancel(flow_id: str) -> Optional[dict[str, Any]]:
    with _flows_lock:
        flow = _flows.get(flow_id)
    if flow is None:
        return None
    _finish(flow, "canceled")
    return flow.view()


def _finish(flow: Flow, state: str, *, user: str = "", message: str = "", error: str = "") -> bool:
    """Record the outcome once and let the listener go."""
    with flow.lock:
        if flow.status != "waiting":
            return False
        flow.status, flow.user, flow.message, flow.error = state, user, message, error
    flow.done.set()
    server = flow.server
    if server is not None:
        def stop() -> None:
            time.sleep(1.0)  # after the browser has had its page
            server.shutdown()
            server.server_close()
        threading.Thread(target=stop, daemon=True).start()
    return True


def _claim(flow: Flow) -> bool:
    """Take the sign-in's callback for one caller: the browser's own and a
    pasted address can both arrive, and a code is traded only once."""
    with flow.lock:
        if flow.status != "waiting" or flow.claimed:
            return False
        flow.claimed = True
        return True


def exchange(code: str, verifier: str, redirect: str) -> tuple[str, str]:
    """Trade the code for tokens and find whose account it is (magpie
    ``googleExchange``, ``googleWho``): the email and the sign-in as agy stores it."""
    client_id, client_secret = agy_accounts.oauth_client()
    if not client_id or not client_secret:
        raise agy_accounts.SwitchRefused(
            "Antigravity OAuth client credentials are not configured; install agy or set "
            "OPENPROGRAM_AGY_CLIENT_ID and OPENPROGRAM_AGY_CLIENT_SECRET",
            zh="没有配置 Antigravity OAuth 客户端凭据；请安装 agy，或设置 OPENPROGRAM_AGY_CLIENT_ID 和 OPENPROGRAM_AGY_CLIENT_SECRET",
        )
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect,
            "client_id": client_id, "client_secret": client_secret,
            "code_verifier": verifier}
    try:
        status_code, body = agy_accounts.post_form(agy_accounts.TOKEN_URL, form)
    except Exception as exc:  # noqa: BLE001 - said, never the tokens
        raise agy_accounts.SwitchRefused(f"Google couldn't be reached ({type(exc).__name__})",
                                         zh=f"无法连接 Google（{type(exc).__name__}）") from exc
    if status_code != 200:
        raise agy_accounts.SwitchRefused(f"the sign-in was refused ({status_code}): {agy_accounts._refusal(body)}",
                                         zh=f"登录被拒绝（{status_code}）：{agy_accounts._refusal(body)}")
    access, refresh = body.get("access_token"), body.get("refresh_token")
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
        raise agy_accounts.SwitchRefused("Google sent back no token", zh="Google 没有返回令牌")
    try:
        who_status, who = agy_accounts.post_form(TOKENINFO_URL, {"access_token": access})
    except Exception as exc:  # noqa: BLE001
        raise agy_accounts.SwitchRefused("Google didn't say whose account this is", zh="Google 没有说明这是谁的账号") from exc
    email = who.get("email") if who_status == 200 else None
    if not isinstance(email, str) or not email:
        raise agy_accounts.SwitchRefused("Google didn't say whose account this is", zh="Google 没有说明这是谁的账号")
    expires = body.get("expires_in")
    expires_in = int(expires) if isinstance(expires, (int, float)) else 3600
    return email, agy_accounts.stored_json(access, refresh, expires_in, email)


def _page(ok: bool, title: str, message: str) -> bytes:
    color = "#1a7f37" if ok else "#b42318"
    return (f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
            f"<body style=\"font-family:system-ui;margin:3em\"><h2 style=\"color:{color}\">{html.escape(title)}</h2>"
            f"<p>{html.escape(message)}</p></body>").encode("utf-8")


def _answer(flow: Flow, path: str, query: dict[str, list[str]]) -> tuple[int, bytes]:
    """The callback (magpie ``signInFlow.callback``): the code traded and the account kept."""
    if path != CALLBACK:
        return 404, b"not found"
    one = {key: values[0] for key, values in query.items() if values}
    if flow.status != "waiting":
        return 200, _page(False, tr("This sign-in is over", "这次登录已经结束"), tr("Start it again from OpenProgram.", "请在 OpenProgram 中重新开始。"))
    if one.get("error"):
        message = one.get("error_description") or one["error"]
        _finish(flow, "failed", error=message)
        return 200, _page(False, tr("Sign-in didn't finish", "登录没有完成"), message)
    if one.get("state") != flow.state or not one.get("code"):
        # not ours: someone else's page, or a stale tab
        return 200, _page(False, tr("This link isn't from OpenProgram's sign-in",
                                    "这个链接不属于 OpenProgram 的登录"), tr("Start it again from OpenProgram.",
                                                                                  "请在 OpenProgram 中重新开始。"))
    if not _claim(flow):
        return 200, _page(False, tr("This sign-in is already finishing",
                                    "这次登录正在完成"), tr("OpenProgram shows the account when it's done.",
                                                                         "完成后，OpenProgram 会显示这个账号。"))
    try:
        email, stored = exchange(one["code"], flow.verifier, flow.redirect)
        added = agy_accounts.add_signed_in(email, stored)
    except (agy_accounts.SwitchRefused, OSError) as exc:
        _finish(flow, "failed", error=said(exc))
        return 200, _page(False, tr("Sign-in didn't finish", "登录没有完成"), said(exc))
    _finish(flow, "done", user=email, message=added)
    return 200, _page(True, tr("You're signed in", "登录完成"), f"{added} {tr('You can close this tab.', '可以关闭这个标签页。')}")


def _handler(flow: Flow) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            parts = urlsplit(self.path)
            with speaking(flow.language):
                code, body = _answer(flow, parts.path, parse_qs(parts.query))
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: Any) -> None:  # the address carries the code: never logged
            pass
    return Handler


def paste(flow_id: str, address: str) -> dict[str, Any]:
    """Finish a sign-in from the address its browser tab ended on (magpie
    ``pastedCallback``): it must be this sign-in's own (host, port, path and
    state). The sign-in as it stands after."""
    with _flows_lock:
        flow = _flows.get(flow_id)
    if flow is None:
        raise agy_accounts.SwitchRefused("no such sign-in", zh="没有这次登录")
    if flow.status != "waiting":
        raise agy_accounts.SwitchRefused("this sign-in is over; start it again", zh="这次登录已经结束，请重新开始")
    parts = urlsplit((address or "").strip())
    want = urlsplit(flow.redirect)
    if parts.scheme != "http" or not parts.query:
        raise agy_accounts.SwitchRefused("paste the whole address the browser ended on, starting with http://",
                                         zh="请粘贴浏览器最后所在页面的完整地址，以 http:// 开头")
    query = parse_qs(parts.query)
    if (parts.port != want.port or (parts.hostname or "").lower() not in ("localhost", "127.0.0.1", "::1")
            or parts.path != want.path or (query.get("state") or [""])[0] != flow.state):
        raise agy_accounts.SwitchRefused("that address isn't from this sign-in: paste the one its browser tab ended on",
                                         zh="这个地址不属于这次登录：请粘贴这次登录的浏览器标签页最后所在的地址")
    _answer(flow, parts.path, query)
    if flow.status == "failed":
        raise agy_accounts.SwitchRefused(flow.error)
    return flow.view()
