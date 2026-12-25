"""The ChatGPT accounts OpenProgram remembers for Codex, and their tokens.

Signing Codex in to one of them, and handing it one signed in to in
OpenProgram.

After yetone/magpie ``internal/provider/logins.go`` (``savedLogin``,
``rememberLogins``, ``upsertLogin``, ``sortLogins``, ``loginsNow``,
``switchSavedLogin``, ``codexLoginIn``, ``codexHomeLogins``,
``codexHeldIn``), ``account.go`` (``codexTokenRenewing``,
``codexRefresh``), ``codex_access_only.go`` (``accessOnlyToken``) and
``signin.go`` (``addLogin``) (MIT License, Copyright (c) yetone).

Every ChatGPT account Codex is seen signed in to is remembered, so the user
can switch back to one without signing in again: in its own ``CODEX_HOME``
(the one Codex is on, :func:`live`) and in the user's other Codex folders
(``codex_accounts.homes``), each of those with its folder. They are kept in
``<state>/gateway/codex-logins.json``, readable by the user alone (0600),
written whole and renamed in, and never logged.

A switch (:func:`switch`) moves the saved sign-in into Codex's own store
(``codex_store.save``: its ``auth.json``) and saves the
one it replaced, so each account's refresh token lives in one place: OpenAI
rotates it on every refresh, and two holders of one would sign each other
out. The copy of the account Codex is on is a bookmark only: Codex keeps
refreshing its own, and a switch saves that fresher one first. An account
signed in in another Codex folder is Codex's there, never switched to:
Codex refreshes it in that folder.

An account is ``on`` when the user put it in turn (the Codex row's Accounts
in Turn, kept as the row's own choice, :func:`turn`), in the order they put
it (magpie's ``On`` and ``Order``): the gateway then sends Codex's turns on
ChatGPT's own models to it when the one Codex is on is spent, and Codex is
signed in to it in turn (``codex_accounts.py``). Switched off an account
in turn, the one it replaces takes its place there. The tokens of one in use go
to OpenAI alone: a turn to ``chatgpt.com``, a refresh to
``auth.openai.com`` as Codex itself asks it (:func:`sign`). One kept access
token only (the row's Access Token Only) is never renewed: its token serves
till its own ``exp``, then the account lapses, and Codex is never signed in
to it.

A ChatGPT account signed in to in OpenProgram (the ``openai-codex``
provider's sign-in) is handed to Codex (:func:`add`): Codex is signed in to
it where it keeps its sign-in when it is signed in to none, or to that
account; another sign-in of Codex's is left as it is.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..edit import Explained

_log = logging.getLogger(__name__)

#: Codex CLI's own OAuth client: its refresh tokens are refreshed by it.
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
TOKEN_ORIGIN = "https://auth.openai.com"
TOKEN_URL = TOKEN_ORIGIN + "/oauth/token"
#: How long before its expiry an access token is refreshed.
RENEW_BEFORE = 300.0
#: How often the accounts Codex is signed in to are looked at for remembering.
LOOK_EVERY = 30.0

_CONSUMER = "provider.configured_api"

_lock = threading.RLock()
_looked_at = 0.0


class SwitchRefused(Explained):
    """A switch that can't be made, in words for the row."""


class SignedOutError(Explained):
    """An account OpenAI refused to renew, or with no token left: signed in again before it is used."""


@dataclass
class Saved:
    """A remembered ChatGPT account (magpie ``savedLogin``)."""

    key: str
    email: str = ""
    plan: str = ""
    account: str = ""
    seen: float = 0.0
    home: str = ""
    lapsed: str = ""
    auth: dict[str, Any] = field(default_factory=dict, repr=False)

    def as_json(self) -> dict[str, Any]:
        out = {"key": self.key, "email": self.email, "plan": self.plan, "account": self.account,
               "seen": self.seen, "auth": self.auth}
        for name in ("home", "lapsed"):
            if getattr(self, name):
                out[name] = getattr(self, name)
        return out


@dataclass(frozen=True)
class Login:
    """A remembered account as the Codex row lists it (magpie ``Login``)."""

    key: str
    email: str
    plan: str
    account: str
    active: bool
    on: bool
    home: str
    lapsed: str
    order: int

    @property
    def label(self) -> str:
        name = self.email or self.account or self.key
        return f"{name} ({self.plan})" if self.plan else name

    @property
    def switchable(self) -> bool:
        return not self.home


def _path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "codex-logins.json"


def _read() -> list[Saved]:
    try:
        doc = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = doc.get("logins") if isinstance(doc, dict) else None
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("key"), str) or not isinstance(row.get("auth"), dict):
            continue
        out.append(Saved(row["key"], str(row.get("email") or ""), str(row.get("plan") or ""),
                         str(row.get("account") or ""), float(row.get("seen") or 0), str(row.get("home") or ""),
                         str(row.get("lapsed") or ""), row["auth"]))
    return out


def turn() -> list[str]:
    """The accounts in turn, in the user's order (the Codex row's Accounts in Turn)."""
    from ..kept_picks import kept
    return [line.strip() for line in kept("codex").get("turn", "").splitlines() if line.strip()]


def set_turn(keys: list[str]) -> None:
    """Put the accounts ``keys`` names in turn, in that order; the others out."""
    from ..kept_picks import keep
    keep("codex", {"turn": "\n".join(dict.fromkeys(k for k in keys if k))})


def _sorted(saved: list[Saved]) -> list[Saved]:
    """Those in turn first, in its order, the rest by name after (magpie ``sortLogins``)."""
    order = turn()
    return sorted(saved, key=lambda s: (s.key not in order, order.index(s.key) if s.key in order else 0,
                                        (s.email or s.key).lower()))


def _write(saved: list[Saved]) -> None:
    from ..edit import write_bytes_atomic
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"logins": [s.as_json() for s in _sorted(saved)]}, indent=1, ensure_ascii=False)
    write_bytes_atomic(path, text.encode("utf-8") + b"\n", keep_mode=False, mode=0o600)


def of_auth(auth: dict[str, Any]) -> Optional[Saved]:
    """The account an ``auth.json`` is signed in to, ``None`` for an API key
    or no ChatGPT token (magpie ``codexLoginIn``)."""
    if not isinstance(auth, dict) or auth.get("auth_mode") == "apikey":
        return None
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    if not tokens.get("access_token"):
        return None
    from .projects import _claims, identity_of
    user, account = identity_of(auth)
    if not user and not account:
        return None
    claims = _claims(tokens.get("id_token"))
    inner = claims.get("https://api.openai.com/auth") if isinstance(claims.get("https://api.openai.com/auth"), dict) else {}
    email = claims.get("email") if isinstance(claims.get("email"), str) else ""
    plan = inner.get("chatgpt_plan_type") if isinstance(inner.get("chatgpt_plan_type"), str) else ""
    return Saved(f"{user}|{account}" if user else account, email, plan, account, auth=auth)


def in_home(home: Path) -> Optional[Saved]:
    """The account Codex is signed in to under ``home``, from its ``auth.json``;
    ``None`` where Codex keeps it elsewhere."""
    from . import store as codex_store
    try:
        auth = json.loads(codex_store.read(home))
    except (codex_store.SignedOut, codex_store.StoreError, OSError, ValueError):
        return None
    return of_auth(auth)


def _main_home() -> Path:
    from ..agents.codex import home
    return home()


def live() -> Optional[Saved]:
    """The account Codex is signed in to now (magpie ``liveLogin``)."""
    return in_home(_main_home())


def _same_refresh(a: dict[str, Any], b: dict[str, Any]) -> bool:
    ta = a.get("tokens") if isinstance(a.get("tokens"), dict) else {}
    tb = b.get("tokens") if isinstance(b.get("tokens"), dict) else {}
    return bool(ta.get("refresh_token")) and ta.get("refresh_token") == tb.get("refresh_token")


def _upsert(saved: list[Saved], login: Saved) -> list[Saved]:
    """``login`` in place of the entry of its account (magpie ``upsertLogin``)."""
    for i, s in enumerate(saved):
        if s.key == login.key:
            saved[i] = login
            return saved
    saved.append(login)
    return saved


def _held_in(s: Saved) -> str:
    """The other Codex folder the saved account is signed in to now, ``""``
    for none (magpie ``codexHeldIn``)."""
    if not s.home:
        return ""
    there = in_home(Path(s.home))
    if there is not None and (there.key == s.key or _same_refresh(there.auth, s.auth)):
        return s.home
    return ""


def remember(force: bool = False) -> None:
    """Save the accounts Codex is signed in to now, in its own folder and the
    user's other Codex folders (magpie ``rememberLogins``), at most every
    :data:`LOOK_EVERY`."""
    global _looked_at
    now = time.monotonic()
    if not force and now - _looked_at < LOOK_EVERY:
        return
    with _lock:
        if not force and time.monotonic() - _looked_at < LOOK_EVERY:
            return
        _looked_at = time.monotonic()
        was = _read()
        saved = [Saved(**{**s.__dict__}) for s in was]
        current = live()
        from .accounts import homes
        found: set[str] = set()
        for folder in homes()[1:]:
            there = in_home(folder)
            # the account Codex is on is that one's, wherever else it is too,
            # and one in two other folders the first's
            if there is None or (current is not None and there.key == current.key) or there.key in found:
                continue
            found.add(there.key)
            there.home, there.seen = str(folder), time.time()
            saved = _upsert(saved, there)
        if current is not None:
            current.seen = time.time()
            saved = _upsert(saved, current)
        if [s.as_json() for s in saved] != [s.as_json() for s in was] and \
                not _only_seen_moved(was, saved):
            _write(saved)


def _only_seen_moved(was: list[Saved], now: list[Saved]) -> bool:
    if len(was) != len(now):
        return False
    for a, b in zip(sorted(was, key=lambda s: s.key), sorted(now, key=lambda s: s.key)):
        if {**a.as_json(), "seen": 0} != {**b.as_json(), "seen": 0} or abs(a.seen - b.seen) > 600:
            return False
    return True


def saved(key: str) -> Optional[Saved]:
    with _lock:
        return next((s for s in _read() if s.key == key), None)


def logins() -> list[Login]:
    """The remembered accounts in the user's order, the one Codex is on marked
    and in use (magpie ``loginsNow``)."""
    remember()
    current = live()
    order = turn()
    out = []
    with _lock:
        for s in _sorted(_read()):
            active = current is not None and s.key == current.key
            home = "" if active else (s.home if _held_in(s) else "")
            place = order.index(s.key) + 1 if s.key in order else 0
            out.append(Login(s.key, s.email, s.plan, s.account, active, active or bool(place), home,
                             "" if active else s.lapsed, place))
    if current is not None and not any(l.key == current.key for l in out):
        out.insert(0, Login(current.key, current.email, current.plan, current.account, True, True, "", "", 0))
    return out


def mark_lapsed(key: str, why: str) -> None:
    with _lock:
        saved_now = _read()
        for s in saved_now:
            if s.key == key:
                s.lapsed = why
        _write(saved_now)


# Switching (magpie switchSavedLogin)

def switch(key: str) -> Optional[str]:
    """Sign Codex in to the remembered account ``key``: its sign-in goes into
    Codex's own store, the one it replaces is saved; the key of the account
    Codex was on, ``None`` when it was on that one already or on none.
    Raises :class:`SwitchRefused` for one that can't be switched to."""
    from . import store as codex_store
    with _lock:
        saved_now = _read()
        target = next((s for s in saved_now if s.key == key), None)
        if target is None:
            raise SwitchRefused("OpenProgram has no such ChatGPT account saved for Codex",
                                zh="OpenProgram 没有为 Codex 保存这个 ChatGPT 账号")
        from . import policy as codex_policy
        if codex_policy.access_only(key):
            who = target.email or target.key
            raise SwitchRefused(codex_policy.ACCESS_ONLY_SWITCH.format(who=who), zh=codex_policy.ACCESS_ONLY_SWITCH_ZH.format(who=who))
        held = _held_in(target)
        if held:
            raise SwitchRefused(f"{target.email or target.key} is signed in to Codex in {held}: run Codex there "
                                f"(CODEX_HOME={held} codex) to use it, or put it in turn for OpenProgram's requests",
                                zh=(f"{target.email or target.key} 已在 {held} 中登录 Codex：在那里运行 Codex（CODEX_HOME={held} codex）即可使用，"
                                    "或把它加入轮换，用于 OpenProgram 的请求"))
        main = _main_home()
        try:
            current = of_auth(json.loads(codex_store.read(main)))
        except codex_store.SignedOut:
            current = None
        except (codex_store.StoreError, OSError, ValueError) as exc:
            raise SwitchRefused(f"Codex's own sign-in couldn't be read ({exc}); nothing was changed",
                                zh=f"无法读取 Codex 自己的登录信息（{exc}）；未作更改") from exc
        was = None
        if current is not None:
            if current.key == key:
                return None
            was = current.key
            current.seen = time.time()
            saved_now = _upsert(saved_now, current)
            _write(saved_now)
            # in turn still if the one taking over was: it is in its place now
            order = turn()
            if key in order and current.key not in order:
                order[order.index(key)] = current.key
                set_turn(order)
        try:
            codex_store.save(main, json.dumps(target.auth, indent=2, ensure_ascii=False).encode("utf-8"))
        except codex_store.StoreError as exc:
            raise SwitchRefused(str(exc)) from exc
    _log.info("Codex signed in to another of its remembered ChatGPT accounts")
    return was


# A ChatGPT account signed in to in OpenProgram (magpie addLogin)

def add(auth: dict[str, Any]) -> bool:
    """Hand Codex a ChatGPT account just signed in to in OpenProgram (magpie
    ``addLogin``): Codex is signed in to it where it keeps its sign-in
    (``codex_store.save``) when it is signed in to no account, or to this
    one, the new tokens in place of the old; one Codex keeps in another of
    its folders gets the new tokens there. A sign-in Codex has to another
    account, an API key, or one that can't be read is left as it is.
    Whether Codex is on the account now."""
    from . import store as codex_store
    login = of_auth(auth)
    if login is None:
        return False
    data = json.dumps(auth, indent=2, ensure_ascii=False).encode("utf-8")
    with _lock:
        main = _main_home()
        try:
            current = json.loads(codex_store.read(main))
        except codex_store.SignedOut:
            current = None
        except (codex_store.StoreError, OSError, ValueError):
            return False
        same = of_auth(current) if isinstance(current, dict) else None
        using = current is None or (same is not None and same.key == login.key)
        if using:
            codex_store.save(main, data)
        else:
            for s in _read():
                if s.key == login.key and _held_in(s):
                    codex_store.save(Path(s.home), data)
                    break
    from . import accounts as codex_accounts
    codex_accounts.stale(login.key)
    remember(force=True)
    if using and current is None:
        codex_accounts._switched(main)
    _log.info("a ChatGPT account signed in to in OpenProgram was handed to Codex" if using else
              "a ChatGPT account signed in to in OpenProgram; Codex stays on its own")
    return using


# Tokens (magpie codexTokenRenewing, codexRefresh)

def _exp(token: Any) -> float:
    from .projects import _claims
    exp = _claims(token).get("exp")
    return float(exp) if isinstance(exp, (int, float)) else 0.0


def _token_client():
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException
    return safe_http.configured_safe_client(_CONSUMER, TOKEN_ORIGIN, timeout=30,
                                            owner_exception=OwnerURLException(consumer=_CONSUMER, origin=TOKEN_ORIGIN))


def refreshed(auth: dict[str, Any], reason: str) -> dict[str, Any]:
    """``auth`` with its tokens renewed by OpenAI, as Codex asks it
    (``request_chatgpt_token_refresh``): every other field as it was.
    Raises :class:`SignedOutError` when OpenAI refuses it for good."""
    tokens = dict(auth.get("tokens") or {})
    refresh = tokens.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise SignedOutError("this ChatGPT account has no refresh token; sign in to it again", zh="这个 ChatGPT 账号没有刷新令牌；请重新登录")
    from .beside import client_headers
    body = {"client_id": CLIENT_ID, "grant_type": "refresh_token", "refresh_token": refresh,
            "refresh_reason": reason}
    with _token_client() as client:
        reply = client.post(TOKEN_URL, json=body, headers=client_headers(), follow_redirects=False)
    try:
        fresh = reply.json() if reply.status_code == 200 else None
    except ValueError:
        fresh = None
    if not isinstance(fresh, dict) or not fresh.get("access_token"):
        if reply.status_code in (400, 401):
            raise SignedOutError("OpenAI refused to renew this ChatGPT sign-in; sign in to it again",
                                 zh="OpenAI 拒绝续期这个 ChatGPT 登录；请重新登录")
        raise RuntimeError(f"the ChatGPT token refresh answered {reply.status_code}")
    tokens["access_token"] = fresh["access_token"]
    if fresh.get("id_token"):
        tokens["id_token"] = fresh["id_token"]
    if fresh.get("refresh_token"):
        tokens["refresh_token"] = fresh["refresh_token"]
    out = dict(auth)
    out["tokens"] = tokens
    out["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime())
    return out


_renew_lock = threading.Lock()


def _due(auth: dict[str, Any]) -> bool:
    exp = _exp((auth.get("tokens") or {}).get("access_token"))
    return bool(exp) and exp - time.time() <= RENEW_BEFORE


def _token_of(auth: dict[str, Any]) -> tuple[str, str]:
    from .projects import identity_of
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    return str(tokens.get("access_token") or ""), identity_of(auth)[1]


def _home_token(home: Path, stale: str) -> tuple[str, str]:
    """The token Codex keeps under ``home``, renewed when about to expire or
    called stale, written back only over the sign-in it started from."""
    from . import store as codex_store
    auth = json.loads(codex_store.read(home))
    token, account = _token_of(auth)
    if not token:
        raise SignedOutError("Codex is signed out; run codex login", zh="Codex 已退出登录；请运行 codex login")
    if stale and token != stale:
        return token, account
    if not stale and not _due(auth):
        return token, account
    fresh = refreshed(auth, "unauthorized_recovery" if stale else "proactive_expiry")
    try:
        unchanged = _same_refresh(json.loads(codex_store.read(home)), auth)
    except Exception:  # noqa: BLE001 - not known to be the same: left as it is
        unchanged = False
    if unchanged:
        try:
            codex_store.write_back(home, json.dumps(fresh, indent=2, ensure_ascii=False).encode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - the fresh token still serves this request
            _log.info("the refreshed Codex sign-in wasn't written back: %s", type(exc).__name__)
    return _token_of(fresh)


def _access_only(target: Saved, token: str, account: str, stale: str) -> tuple[str, str]:
    """The token of an account kept access token only (magpie
    ``accessOnlyToken``): its access token while it has time left by its own
    ``exp``, never a refresh; one run out, or called stale by the backend,
    lapses the account till it is signed in to again."""
    from . import policy as codex_policy
    if stale and token != stale:
        return token, account
    exp = _exp(token)
    if not stale and not (exp and time.time() >= exp):
        return token, account
    why = codex_policy.ACCESS_ONLY_LAPSE.format(who=target.email or target.key)
    mark_lapsed(target.key, why)
    raise SignedOutError(why)


def sign(key: str, stale: str = "") -> tuple[str, str]:
    """The access token and ChatGPT account for a turn on account ``key``:
    Codex's own sign-in for the account it is on, the folder's for one
    signed in in another Codex folder, the saved one else; renewed through
    OpenAI when about to expire, or when ``stale`` is the token the backend
    just called expired. Raises :class:`SignedOutError` for one that can't
    be used."""
    with _renew_lock:
        current = live()
        if current is not None and current.key == key:
            return _home_token(_main_home(), stale)
        target = saved(key)
        if target is None:
            raise SignedOutError("OpenProgram has no such ChatGPT account saved for Codex",
                                 zh="OpenProgram 没有为 Codex 保存这个 ChatGPT 账号")
        held = _held_in(target)
        if held:
            return _home_token(Path(held), stale)
        if target.lapsed:
            raise SignedOutError(target.lapsed)
        token, account = _token_of(target.auth)
        if not token:
            raise SignedOutError("this ChatGPT account has no token; sign in to it again", zh="这个 ChatGPT 账号没有令牌；请重新登录")
        from . import policy as codex_policy
        if codex_policy.access_only(key):
            return _access_only(target, token, account, stale)
        if (stale and token == stale) or (not stale and _due(target.auth)):
            from . import store as codex_store
            if codex_store.kept_elsewhere(_main_home()):
                # it may be the one Codex is on: renewed here, Codex's own would be signed out
                raise RuntimeError(f"Codex keeps its sign-in in {codex_store.setting(_main_home()).where()}, "
                                   "which isn't read, and may be on this account")
            try:
                fresh = refreshed(target.auth, "unauthorized_recovery" if stale else "proactive_expiry")
            except SignedOutError as exc:
                mark_lapsed(key, str(exc))
                raise
            with _lock:
                saved_now = _read()
                for s in saved_now:
                    if s.key == key and _same_refresh(s.auth, target.auth):
                        s.auth = fresh
                _write(saved_now)
            return _token_of(fresh)
        return token, account
