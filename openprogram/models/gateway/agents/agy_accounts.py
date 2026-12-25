"""Antigravity CLI's Google accounts, and switching agy's own sign-in among them.

After yetone/magpie ``internal/provider/agy_switch.go`` (``switchAgyLogin``,
``agySwapAuth``, ``agySettleOwn``, ``agyRenew``, ``agyTurnWithin``,
``AgyOn``/``AgyOnHeld``), ``agy_switches.go`` (the record of switches) and the
account store of its agy-cli plugin (``plugin-auth.json``'s ``agy-cli``
entries, ``logins.json``'s records, ``magpie-agy-bridge/accounts/<id>``) (MIT
License, Copyright (c) yetone).

With "Only switch agy's sign-in" on for Antigravity CLI (the row's
``switch_only``, magpie ``Provider.SwitchOnly``), picking one of its accounts
signs agy, and the Antigravity app that reads the same keyring entry, in to
it. OpenProgram's gateway serves no request on these accounts (magpie
``KeptToAgent``): agy's requests on them go from agy straight to Google, and
the sign-ins are only ever sent to Google's own token endpoint.

The accounts are kept in ``<state>/gateway/agy-accounts/`` (``accounts.json``,
readable by the user alone). One account is agy's own (``home`` ""): it names
whoever agy's keyring holds (:mod:`agy_keyring`). Every other one has a home of
its own, ``accounts/<id>/``, whose ``.gemini/antigravity-cli/antigravity-oauth-token``
holds its sign-in as agy stores it, so ``HOME=<home> agy`` runs on it. A switch
to one of those trades the two sign-ins: the account picked goes into the
keyring, the one it replaces into the picked account's home, so both stay
signed in and the next switch can bring it back. Step by step, refused at the
first that fails (:func:`switch`):

1. the keyring is read: a read that fails says nothing of who is in it, so
   the switch is refused rather than taken for "no one";
2. a conversation agy or the Antigravity app is writing a turn to
   (:func:`turn_under_way`) is a turn under way: refused, so no turn changes
   account half-way, and so is anything running on agy's sign-in
   (``agy_pick.quit_first``);
3. the picked account's sign-in is renewed through Google with its own
   refresh token, through Antigravity's own OAuth client (:func:`renew`);
   Google refusing it means the account is signed out, and refused here;
4. what the keyring holds is kept in a 0600 file first (``keyring-backup.json``);
5. the keyring is written in place and read back: one whose
   ``id_token_email`` or refresh token isn't the account's is put back;
6. the replaced account goes into the picked one's home, and the store
   follows (:func:`_swap`): a step failing puts the keyring and the home back.

No device id is touched. agy and the Antigravity app read the keyring at
start, so each switch is dated (``switched-at``) and recorded one JSON line a
switch in ``switches.jsonl`` (:func:`note_switch`, :func:`signed_in_at`), which
names the account agy's own calls were made on at a time. A sign-in Google
refuses, or one that can't be read, is said as it is; tokens are never
logged. Accounts are added with Google's sign-in under Antigravity's client
(``agy_signin.py``).
"""
from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.language import tr

from ..edit import Explained
from . import agy_keyring
from .agy_keyring import FileStore, KeyringError, NoEntry, token_file, write_private

_log = logging.getLogger(__name__)

#: Google's token endpoint; a test points it elsewhere.
TOKEN_URL = "https://oauth2.googleapis.com/token"
#: Discovered at runtime from the locally installed `agy` binary or set via
#: OPENPROGRAM_AGY_CLIENT_ID / OPENPROGRAM_AGY_CLIENT_SECRET so no OAuth
#: client credentials live in source.
CLIENT_ID = ""
CLIENT_SECRET = ""
_AGY_CLIENT_ID_RE = re.compile(rb"([0-9]{10,16}-[a-z0-9]{16,40}\.apps\.googleusercontent\.com)")
_AGY_CLIENT_SECRET_RE = re.compile(rb"(GOCSPX-[A-Za-z0-9_-]{16,64})")


@functools.lru_cache(maxsize=8)
def _discover_agy_oauth_for_path(bin_path: str) -> tuple[str, str]:
    if not bin_path:
        return ("", "")
    try:
        resolved = Path(bin_path).resolve()
        # Scan the binary in bounded chunks for an installed-app client ID/secret pair.
        chunk_size = 4 * 1024 * 1024
        overlap = 2048
        with resolved.open("rb") as fh:
            buf = b""
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                data = buf + chunk
                for m in _AGY_CLIENT_ID_RE.finditer(data):
                    window = data[max(0, m.start() - 1024):m.end() + 1024]
                    sec = _AGY_CLIENT_SECRET_RE.search(window)
                    if sec:
                        return (m.group(1).decode("ascii"), sec.group(1).decode("ascii"))
                buf = data[-overlap:] if len(data) > overlap else data
    except OSError:
        return ("", "")
    return ("", "")


def oauth_client() -> tuple[str, str]:
    """Return ``(client_id, client_secret)`` from module overrides, env, or local ``agy``."""
    cid = CLIENT_ID or os.environ.get("OPENPROGRAM_AGY_CLIENT_ID") or ""
    csec = CLIENT_SECRET or os.environ.get("OPENPROGRAM_AGY_CLIENT_SECRET") or ""
    if cid and csec:
        return (cid, csec)
    disc_id, disc_sec = _discover_agy_oauth_for_path(shutil.which("agy") or "")
    return (cid or disc_id, csec or disc_sec)
#: How recently a conversation written to counts as a turn under way (magpie ``agyBusyWindow``).
BUSY_WINDOW = 60.0
#: How long a reading of agy's keyring is reused (magpie ``agyOnFor``).
ON_FOR = 15.0
#: An access token with more than this to run is taken as it is when Google can't be reached.
RENEW_GRACE = 300.0
#: The kept choice that turns the switch on (magpie ``SwitchOnly``) and the one that picks an account.
SWITCH_ONLY = "switch_only"
ACCOUNT = "account"

_HOME_ID = re.compile(r"^[a-z0-9]{8,32}$")
_lock = threading.RLock()


class SwitchRefused(Explained):
    """A switch that can't be made, in words for the row; nothing was changed."""


class TurnUnderWay(SwitchRefused):
    """A switch held back by a turn under way (magpie ``AgyTurnError``): ``file`` is the conversation written to."""

    def __init__(self, file: str) -> None:
        super().__init__("agy or the Antigravity app is in the middle of a turn; switch once it has finished",
                         zh="agy 或 Antigravity 应用正在处理一轮对话；请在结束后切换")
        self.file = file


@dataclass
class Account:
    """One of Antigravity CLI's accounts: its email, its slot in the store and
    its home's id (``""`` for agy's own, whoever the keyring holds)."""

    email: str
    slot: str
    home: str = ""
    first: bool = False

    def as_json(self) -> dict[str, Any]:
        return {"slot": self.slot, "email": self.email, "home": self.home, **({"first": True} if self.first else {})}


# Where it is kept

def state_dir() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "agy-accounts"


def _store_path() -> Path:
    return state_dir() / "accounts.json"


def backup_path() -> Path:
    """What the keyring held before OpenProgram last switched agy's account:
    the JSON as agy stores it, readable by the user alone."""
    return state_dir() / "keyring-backup.json"


def _seen_path() -> Path:
    """Who agy was on when its sign-in was last read or written, where it is
    reached only by an act of the person (:func:`seen`)."""
    return state_dir() / "seen.json"


def _switched_path() -> Path:
    return state_dir() / "switched-at"


def switches_path() -> Path:
    return state_dir() / "switches.jsonl"


def home_of(home_id: str) -> Optional[Path]:
    """The home of the account whose sign-in names ``home_id`` (the plugin's
    ``account.mjs homeOf``); ``None`` when it isn't one."""
    if not _HOME_ID.match(home_id or ""):
        return None
    return state_dir() / "accounts" / home_id


def kept_id(email: str) -> str:
    """The home a copy of agy's own account is kept in once agy holds another
    (the plugin's ``signin.mjs keptHome``): ``own`` and the first 24 hex digits
    of its email's SHA-256, trimmed and lower-cased."""
    e = (email or "").strip().lower()
    if not e:
        return ""
    return "own" + hashlib.sha256(e.encode("utf-8")).hexdigest()[:24]


def new_home_id() -> str:
    """A new account home's id, as the plugin makes one (``account.mjs newHome``): 8 random bytes in hex."""
    return secrets.token_hex(8)


def new_slot(taken: set[str] = frozenset()) -> str:  # type: ignore[assignment]
    """A new sign-in's slot, as the plugin host names one: six letters or digits."""
    abc = "abcdefghijklmnopqrstuvwxyz0123456789"
    while True:
        slot = "".join(secrets.choice(abc) for _ in range(6))
        if slot not in taken and slot != "own":
            return slot


def load() -> list[Account]:
    """The accounts, in their order; none when nothing is kept."""
    try:
        data = json.loads(_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for raw in data.get("accounts") or [] if isinstance(data, dict) else []:
        if not isinstance(raw, dict) or not isinstance(raw.get("slot"), str):
            continue
        out.append(Account(email=str(raw.get("email") or ""), slot=raw["slot"], home=str(raw.get("home") or ""),
                           first=bool(raw.get("first"))))
    return out


def _save(accounts: list[Account]) -> None:
    body = json.dumps({"accounts": [a.as_json() for a in accounts]}, indent=2) + "\n"
    write_private(_store_path(), body.encode("utf-8"))


def accounts() -> list[Account]:
    """The accounts as the row lists them."""
    with _lock:
        return load()


def _same(a: str, b: str) -> bool:
    return (a or "").strip().lower() == (b or "").strip().lower()


def switch_only() -> bool:
    """A switch of the accounts is a switch of agy's own sign-in: the user
    turned on Only switch agy's sign-in. Off, the keyring is neither read nor
    written (magpie ``agySwitchesKeyring``)."""
    from ..kept_picks import kept
    return kept("agy").get(SWITCH_ONLY) == "on"


# A sign-in as agy stores it (magpie agyStored)

@dataclass
class Stored:
    """A sign-in as agy stores it, decoded: the token, and the account it names."""

    token: dict[str, Any]
    email: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def refresh_token(self) -> str:
        value = self.token.get("refresh_token")
        return value if isinstance(value, str) else ""

    def expiry(self) -> Optional[datetime]:
        """When the access token ends, ``None`` when it doesn't say."""
        return parse_time(self.token.get("expiry"))


def _jwt_email(token: Any) -> str:
    if not isinstance(token, str) or token.count(".") < 2:
        return ""
    import base64
    part = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (ValueError, TypeError):
        return ""
    email = claims.get("email") if isinstance(claims, dict) else None
    return email if isinstance(email, str) else ""


def parse(raw: str) -> Stored:
    """``raw`` read as agy stores a sign-in; :class:`ValueError` when it isn't
    one. ``id_token_email`` names the account, or the ``id_token``'s email where
    that isn't kept (agy's own sign-in and the Antigravity app's hold
    ``auth_method``, ``id_token`` and ``token`` only)."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError("not a sign-in agy stores") from exc
    if not isinstance(data, dict) or not isinstance(data.get("token"), dict):
        raise ValueError("not a sign-in agy stores")
    email = data.get("id_token_email") if isinstance(data.get("id_token_email"), str) else ""
    return Stored(token=data["token"], email=email or _jwt_email(data.get("id_token")), raw=data)


def parse_time(value: Any) -> Optional[datetime]:
    """An RFC 3339 time as Go writes it (nanoseconds, ``Z``); ``None`` for none."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00").replace("z", "+00:00")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at if at.year >= 2 else None


def go_time(at: datetime) -> str:
    """``at`` as Go's RFC3339Nano writes it, in UTC."""
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def stored_json(access: str, refresh: str, expires_in: int, email: str) -> str:
    """A new sign-in as agy stores it."""
    token: dict[str, Any] = {"access_token": access, "token_type": "Bearer", "refresh_token": refresh}
    if expires_in > 0:
        token["expiry"] = go_time(datetime.now(timezone.utc) + timedelta(seconds=expires_in))
    return json.dumps({"token": token, "auth_method": "consumer", "id_token_email": email})


# Google's token endpoint

def _post_form(url: str, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
    from openprogram.host.security.safe_http import safe_client
    with safe_client("provider.oauth.fixed", timeout=30) as client:
        response = client.post(url, data=form, headers={"Accept": "application/json"})
        try:
            body = response.json()
        except ValueError:
            body = {}
    return response.status_code, body if isinstance(body, dict) else {}


#: Posts a form to Google and answers ``(status, JSON)``; raises ``OSError``
#: (or an httpx error) when Google can't be reached. A test stands in for it.
post_form = _post_form


def _refusal(body: dict[str, Any]) -> str:
    for key in ("error_description", "error", "message"):
        value = body.get(key)
        if isinstance(value, str) and value:
            return value
    return "refused"


class Renewal(Explained):
    """A sign-in that couldn't be renewed, said for the user."""


def renew(raw: str) -> str:
    """Google renews a sign-in's access token with its own refresh token,
    through Antigravity's client: the sign-in with the new token in it. Google
    turning the refresh token away means the account is signed out; failing to
    reach Google, the sign-in is taken as it is while its access token has a
    while to run (magpie ``agyRenew``)."""
    try:
        data = json.loads(raw)
        stored = parse(raw)
    except ValueError as exc:
        raise Renewal("its sign-in can't be read", zh="无法读取它的登录信息") from exc
    if not stored.refresh_token:
        raise Renewal("its sign-in can't be renewed: sign in to it again", zh="无法续期它的登录：请重新登录")
    client_id, client_secret = oauth_client()
    if not client_id or not client_secret:
        ends = stored.expiry()
        if ends is not None and (ends - datetime.now(timezone.utc)).total_seconds() > RENEW_GRACE:
            return raw
        raise Renewal(
            "Antigravity OAuth client credentials are not configured; install agy or set "
            "OPENPROGRAM_AGY_CLIENT_ID and OPENPROGRAM_AGY_CLIENT_SECRET",
            zh="没有配置 Antigravity OAuth 客户端凭据；请安装 agy，或设置 OPENPROGRAM_AGY_CLIENT_ID 和 OPENPROGRAM_AGY_CLIENT_SECRET",
        )
    form = {"grant_type": "refresh_token", "refresh_token": stored.refresh_token,
            "client_id": client_id, "client_secret": client_secret}
    try:
        status, body = post_form(TOKEN_URL, form)
    except Exception:  # noqa: BLE001 - Google not reached: the token as it is, while it runs
        status, body = 0, {}
    if 400 <= status < 500:
        raise Renewal(f"Google no longer takes its sign-in ({_refusal(body)}): sign in to it again",
                      zh=f"Google 不再接受它的登录（{_refusal(body)}）：请重新登录")
    access = body.get("access_token") if status == 200 else None
    if not isinstance(access, str) or not access:
        ends = stored.expiry()
        if ends is not None and (ends - datetime.now(timezone.utc)).total_seconds() > RENEW_GRACE:
            return raw
        raise Renewal("OpenProgram couldn't renew its sign-in with Google, and it has run out; try again",
                      zh="OpenProgram 无法向 Google 续期它的登录，而登录已过期；请重试")
    token = data["token"]
    token["access_token"] = access
    if isinstance(body.get("token_type"), str) and body["token_type"]:
        token["token_type"] = body["token_type"]
    expires = body.get("expires_in")
    if isinstance(expires, (int, float)) and expires > 0:
        token["expires_in"] = int(expires)
        token["expiry"] = go_time(datetime.now(timezone.utc) + timedelta(seconds=int(expires)))
    return json.dumps(data)


# A turn under way (magpie agyTurnWithin)

def turn_within(window: float, *homes: Path | str) -> str:
    """A conversation agy (in the user's home, or in one of ``homes``) or the
    Antigravity app wrote to within ``window`` seconds, ``""`` for none. agy
    and the app keep each conversation in an SQLite database in WAL mode, so a
    turn's steps are written to its ``-wal``: a ``-wal`` with something in it,
    written to within the window, is a turn under way. The ``.db`` itself is
    written as the last connection closes, and a read-only open makes an empty
    ``-wal``, so neither counts. A folder that can't be read tells nothing."""
    since = time.time() - window
    for home in (Path.home(), *map(Path, homes)):
        for app in ("antigravity", "antigravity-insiders", "antigravity-cli"):
            folder = home / ".gemini" / app / "conversations"
            try:
                entries = list(folder.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.name.endswith(".db-wal"):
                    continue
                try:
                    info = entry.stat()
                except OSError:
                    continue
                if info.st_size > 0 and info.st_mtime > since:
                    return str(entry)
    return ""


def turn_under_way(*homes: Path | str) -> str:
    return turn_within(BUSY_WINDOW, *homes)


# Who agy is signed in to (magpie AgyOn, AgyOnHeld)

def agy_on() -> tuple[str, str]:
    """The account agy is signed in to and where it is kept, read from agy's
    keyring, which the Antigravity app reads too: ``("", where)`` when none is
    stored. Read only with Only switch agy's sign-in on: off, ``("", "")``.
    :class:`KeyringError` when it can't be read."""
    if not switch_only():
        return "", ""
    try:
        keyring = agy_keyring.keyring_here()
    except KeyringError as exc:
        raise KeyringError(f"agy's keyring: {exc}", zh=f"agy 的密钥环：{getattr(exc, 'zh', '') or exc}") from exc
    try:
        live = keyring.read()
    except NoEntry:
        if by_act():
            _note_seen("")
        return "", keyring.where()
    except KeyringError as exc:
        raise KeyringError(f"{keyring.where()}: {exc}", zh=f"{keyring.where()}：{getattr(exc, 'zh', '') or exc}") from exc
    try:
        stored = parse(live)
    except ValueError as exc:
        raise KeyringError(f"{keyring.where()}: it isn't a sign-in OpenProgram can read",
                           zh=f"{keyring.where()}：OpenProgram 无法读取这种登录信息") from exc
    _note_own(stored.email, live)
    if by_act():
        _note_seen(stored.email)
    return stored.email, keyring.where()


# Who agy was seen on, where its sign-in is in macOS' keychain

def by_act() -> bool:
    """agy's sign-in is in macOS' keychain, which is reached only as the
    person turns on Only switch agy's sign-in or picks an account: the row
    shows who agy was seen on then."""
    try:
        return bool(getattr(agy_keyring.keyring_here(), "by_act", False))
    except KeyringError:
        return False


def seen() -> Optional[str]:
    """The account agy was last seen on, ``""`` when that couldn't be told,
    ``None`` when nobody has looked since the permission was given."""
    try:
        data = json.loads(_seen_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        # kept by an OpenProgram that read it for the row: agy's own account in the list
        return next((a.email for a in load() if not a.home and a.email), None)
    except (OSError, ValueError):
        return ""
    email = data.get("email") if isinstance(data, dict) else None
    return email if isinstance(email, str) else None


def _note_seen(email: Optional[str]) -> None:
    write_private(_seen_path(), (json.dumps({"email": email}) + "\n").encode("utf-8"))


def look() -> None:
    """Read who agy is on as the person gives the permission, once: another
    act on the row reads nothing."""
    from openprogram.host._platform.keychain import in_act
    if not in_act() or not by_act() or seen() is not None:
        return
    try:
        agy_on()
    except KeyringError as exc:
        _note_seen("")  # refused: not asked for again until an account is picked
        _log.info("agy: who it is signed in to wasn't read: %s", exc)


def withdraw() -> None:
    """The permission is taken back: the next time it is given is a new look."""
    if by_act() and seen() is not None:
        _note_seen(None)


_held: dict[str, Any] = {"at": 0.0, "on": "", "where": "", "err": None, "gen": 0}
_held_lock = threading.Lock()


def agy_on_held() -> tuple[str, str]:
    """:func:`agy_on`, read again once :data:`ON_FOR` has gone by: the row asks
    on every poll. In macOS' keychain it isn't read for the row: who agy was
    last seen on (:func:`seen`). A switch forgets it (:func:`forget_agy_on`), so one made here
    shows at once, one made elsewhere within :data:`ON_FOR`."""
    if not switch_only():
        return "", ""
    if by_act():
        return seen() or "", agy_keyring.keyring_here().where()
    with _held_lock:
        if _held["at"] and time.monotonic() - _held["at"] < ON_FOR:
            if _held["err"] is not None:
                raise KeyringError(str(_held["err"]), zh=_held["err"].zh)
            return _held["on"], _held["where"]
        gen = _held["gen"]
    on, where, err = "", "", None
    try:
        on, where = agy_on()
    except KeyringError as exc:
        err = exc
    with _held_lock:
        if _held["gen"] == gen:
            _held.update(at=time.monotonic(), on=on, where=where, err=err)
    if err is not None:
        raise KeyringError(str(err), zh=err.zh)
    return on, where


def forget_agy_on() -> None:
    with _held_lock:
        _held["at"] = 0.0
        _held["gen"] += 1


def _note_own(email: str, live: str) -> None:
    """What reading agy's sign-in keeps (the plugin's own sign-in, ``agy``):
    with none listed as agy's own, the account agy holds is listed as it,
    unless it is listed with a home already; and agy's own account keeps a
    copy of its sign-in (``keptHome``), so it can be given a home of its own
    should agy be signed in to another listed account outside OpenProgram
    (:func:`settle_own`)."""
    if not email:
        return
    with _lock:
        listed = load()
        own = next((a for a in listed if not a.home), None)
        if own is None and not any(_same(a.email, email) for a in listed):
            # agy's own goes first, as the plugin lists it
            own = Account(email=email, slot="own", first=not any(a.first for a in listed))
            _save([own] + listed)
        if own is None or not _same(own.email, email):
            return
        kept = home_of(kept_id(email))
        if kept is None:
            return
        try:
            same = FileStore(token_file(kept)).read() == live
        except (NoEntry, KeyringError):
            same = False
        if not same:
            try:
                FileStore(token_file(kept)).write(live)
            except KeyringError as exc:
                _log.warning("agy: keeping a copy of %s's sign-in: %s", email, exc)


# Switching (magpie switchAgyLogin)

def switch(user: str) -> None:
    """Sign agy, and the Antigravity app, in to ``user``, one of Antigravity
    CLI's accounts. :class:`SwitchRefused` (a :class:`TurnUnderWay`, or
    ``agy_pick.Running`` while something runs on agy's sign-in) when it can't
    be, with nothing changed."""
    from . import agy_pick
    if not switch_only():
        raise SwitchRefused("turn on Only switch agy's sign-in first: OpenProgram writes agy's sign-in only then; "
                            "nothing was changed",
                            zh="请先开启“只切换 agy 的登录”：OpenProgram 只在开启时写入 agy 的登录信息；未作更改")
    settle_own()
    with _lock:
        listed = load()
        entry = next((a for a in listed if _same(a.email, user)), None)
    if entry is None:
        raise SwitchRefused(f"no Antigravity CLI account {user}", zh=f"没有 Antigravity CLI 账号 {user}")
    if not entry.home:
        # agy's own already: only the order moves, unless agy was signed in to
        # another account since, outside OpenProgram, which kept no sign-in of
        # this one to give agy
        try:
            on, where = agy_on()
        except KeyringError as exc:
            raise SwitchRefused(f"OpenProgram couldn't read agy's sign-in ({exc}), so it doesn't know who agy is "
                                "signed in to; nothing was changed",
                                zh=f"OpenProgram 无法读取 agy 的登录信息（{getattr(exc, 'zh', '') or exc}），因此不知道 agy 登录了哪个账号；未作更改") from exc
        want = entry.email or user
        if on and not _same(on, want):
            raise SwitchRefused(f"agy is signed in to {on}, not {want}: it was signed in outside OpenProgram, which "
                                f"kept no sign-in of {want} to give it; sign in to {want} again (Add another Google "
                                "account); nothing was changed",
                                zh=(f"agy 登录的是 {on}，不是 {want}：它在 OpenProgram 之外登录，OpenProgram 没有保存 {want} 的登录信息；"
                                    f"请重新登录 {want}（添加其他 Google 账号）；未作更改"))
        _set_first(entry.slot)
        agy_pick.pick_done()
        return
    home = home_of(entry.home)
    if home is None:
        raise SwitchRefused(f"{user}'s sign-in names no home OpenProgram knows", zh=f"{user} 的登录信息所在的文件夹不是 OpenProgram 创建的")
    try:
        keyring = agy_keyring.keyring_here()
    except KeyringError as exc:
        raise SwitchRefused(str(exc)) from exc
    try:
        live = keyring.read()
    except NoEntry:
        live = ""
    except KeyringError as exc:
        raise SwitchRefused(f"OpenProgram couldn't read agy's sign-in in {keyring.where()}, so it doesn't know who "
                            f"agy is signed in to; nothing was changed ({exc})",
                            zh=f"OpenProgram 无法读取 {keyring.where()} 中 agy 的登录信息，因此不知道 agy 登录了哪个账号；未作更改（{getattr(exc, 'zh', '') or exc}）") from exc
    old: Optional[Stored] = None
    if live:
        try:
            old = parse(live)
        except ValueError as exc:
            raise SwitchRefused(f"agy's sign-in in {keyring.where()} isn't one OpenProgram can read; nothing was "
                                "changed",
                                zh=f"OpenProgram 无法读取 {keyring.where()} 中这种 agy 登录信息；未作更改") from exc
    busy = turn_under_way(home)
    if busy:
        raise TurnUnderWay(busy)
    # one running keeps its account and writes it back over the switch
    agy_pick.quit_first()
    file = FileStore(token_file(home))
    try:
        cur = file.read()
    except (NoEntry, KeyringError) as exc:
        raise SwitchRefused(f"{user}'s sign-in can't be read; sign in to it again", zh=f"无法读取 {user} 的登录信息；请重新登录") from exc
    try:
        held = parse(cur)
    except ValueError as exc:
        raise SwitchRefused(f"{user}'s sign-in can't be read; sign in to it again", zh=f"无法读取 {user} 的登录信息；请重新登录") from exc
    if held.email and entry.email and not _same(held.email, entry.email):
        raise SwitchRefused(f"{user}'s home holds another account's sign-in; nothing was changed",
                            zh=f"{user} 的文件夹中是另一个账号的登录信息；未作更改")
    try:
        fresh = renew(cur)
    except Renewal as exc:
        raise SwitchRefused(f"{user}: {exc}", zh=f"{user}：{exc.zh or exc}") from exc
    want = parse(fresh)
    if not want.email:
        want.email = entry.email
    if fresh != cur:
        file.write(fresh)
    if live:
        try:
            write_private(backup_path(), live.encode("utf-8"))
        except OSError as exc:
            raise SwitchRefused(f"OpenProgram couldn't keep a copy of agy's sign-in first; nothing was changed "
                                f"({exc})",
                                zh=f"OpenProgram 无法先保存 agy 登录信息的副本；未作更改（{exc}）") from exc

    def put_back() -> None:
        if not live:
            return
        try:
            keyring.write(live)
        except KeyringError as exc:
            _log.warning("agy: putting back the sign-in agy had: %s (a copy is in %s)", exc, backup_path())

    at = datetime.now(timezone.utc)
    try:
        keyring.write(fresh)
    except KeyringError as exc:
        put_back()
        raise SwitchRefused(f"{keyring.where()} didn't take {user}'s sign-in: {exc}",
                            zh=f"{keyring.where()} 没有接受 {user} 的登录信息：{getattr(exc, 'zh', '') or exc}") from exc
    try:
        got = parse(keyring.read())
    except (NoEntry, KeyringError, ValueError):
        got = None
    if got is None or not _same(got.email, want.email) or got.refresh_token != want.refresh_token:
        put_back()
        raise SwitchRefused(f"{keyring.where()} didn't keep {user}'s sign-in; agy is left on the account it had",
                            zh=f"{keyring.where()} 没有保存 {user} 的登录信息；agy 仍使用原来的账号")
    if live:
        try:
            file.write(live)
        except KeyringError as exc:
            put_back()
            was = old.email if old is not None and old.email else "the account agy had"
            raise SwitchRefused(f"OpenProgram couldn't keep {was}'s sign-in, so agy is left on it: {exc}",
                                zh=f"OpenProgram 无法保存 {old.email if old is not None and old.email else 'agy 原账号'} 的登录信息，因此 agy 仍使用它：{getattr(exc, 'zh', '') or exc}") from exc
    try:
        _swap(entry.slot, want.email, old.email if old is not None else "", entry.home)
    except (OSError, SwitchRefused) as exc:
        put_back()
        try:
            file.write(fresh)
        except KeyringError:
            pass
        raise SwitchRefused(str(exc)) from exc
    try:
        write_private(_switched_path(), (go_time(datetime.now(timezone.utc)) + "\n").encode("utf-8"))
    except OSError:
        pass
    if by_act():
        _note_seen(want.email)
    # with no line for this switch, the next one finds agy on an account the
    # record doesn't know, and the calls between go unnamed
    try:
        note_switch(at, old.email if old is not None else "", want.email)
    except OSError as exc:
        _log.warning("agy: noting the switch: %s", exc)
    _log.info("agy: signed in to %s (was %s)", want.email, (old.email if old is not None else "") or "no one")
    forget_agy_on()
    agy_pick.pick_done()  # a pick held for later is replaced by this one


def _set_first(slot: str) -> None:
    with _lock:
        listed = load()
        for account in listed:
            account.first = account.slot == slot
        _save(listed)


def _swap(slot: str, now: str, was: str, home_id: str) -> None:
    """The store follows a switch (magpie ``agySwapAuth``): the account at
    ``slot`` (home ``home_id``) is now agy's own, and the one agy had (``was``,
    "" for none) lives in ``home_id``. With an own account listed the two trade
    names, and places, so each account keeps where it is listed; with none,
    ``slot`` becomes agy's own and the one agy had a slot of its own, unless it
    is listed already. The account agy is now on is the one picked."""
    with _lock:
        listed = load()
        index = next((i for i, a in enumerate(listed) if a.slot == slot), -1)
        if index < 0:
            raise SwitchRefused("the account was signed out meanwhile", zh="该账号已在此期间退出登录")
        own = next((i for i, a in enumerate(listed) if not a.home and i != index), -1)
        named = next((i for i, a in enumerate(listed)
                      if i != index and a.home and was and _same(a.email, was)), -1)
        if own >= 0:
            listed[own].email = now
            first = listed[own]
            if not was or named >= 0 or _same(was, now):
                # its home holds no other account: it goes, with the copy it kept
                gone = listed.pop(index)
                folder = home_of(gone.home)
                if folder is not None:
                    shutil.rmtree(folder, ignore_errors=True)
            else:
                listed[index].email = was
                # each account keeps its place in the list
                listed[own], listed[index] = listed[index], listed[own]
        else:
            entry = listed[index]
            entry.email, entry.home = now, ""
            first = entry
            # agy was on the picked account already (signed in to it outside OpenProgram): listed once
            if was and named < 0 and not _same(was, now):
                listed.insert(index + 1, Account(email=was, slot=new_slot({a.slot for a in listed}), home=home_id))
            else:
                # the home holds no account listed by it: it goes, with the copy it kept
                folder = home_of(home_id)
                if folder is not None:
                    shutil.rmtree(folder, ignore_errors=True)
        for account in listed:
            account.first = account is first
        _save(listed)


def settle_own() -> bool:
    """agy's own account in the store names the account agy is on, before a
    switch (magpie ``agySettleOwn``): agy signed in to another listed account
    outside OpenProgram leaves the own account naming one agy no longer holds.
    A switch would then trade that name for the picked account's, as though
    agy had held it, dropping the account from the list or listing the one agy
    holds twice. Such an account gets a home of its own instead, with a copy of
    its kept sign-in (:func:`_note_own`); with none kept its home is empty and
    switching to it says to sign in to it again. The account agy holds is then
    the one picked. Done only when that account is listed with a home of its
    own; a keyring that can't be read changes nothing. Whether it moved any."""
    try:
        on, _ = agy_on()
    except KeyringError:
        return False
    if not on:
        return False
    with _lock:
        listed = load()
        if not any(a.home and _same(a.email, on) for a in listed):
            return False
        moved = False
        taken = {a.slot for a in listed}
        for account in listed:
            if account.home or not account.email or _same(account.email, on):
                continue
            home_id = new_home_id()
            home = home_of(home_id)
            kept = home_of(kept_id(account.email))
            copy = ""
            try:
                copy = FileStore(token_file(kept)).read() if kept is not None else ""
                if not _same(parse(copy).email, account.email):
                    copy = ""
            except (NoEntry, KeyringError, ValueError):
                copy = ""
            if not copy:
                _log.info("agy: %s, listed as agy's own while agy is signed in to %s, has no sign-in kept; it is "
                          "listed with none, to be signed in to again", account.email, on)
            else:
                try:
                    FileStore(token_file(home)).write(copy)
                except KeyringError as exc:
                    raise SwitchRefused(f"OpenProgram couldn't give {account.email} a home of its own; nothing was "
                                        f"changed ({exc})",
                                        zh=f"OpenProgram 无法为 {account.email} 创建单独的文件夹；未作更改（{exc}）") from exc
            account.home = home_id
            account.slot = new_slot(taken)
            taken.add(account.slot)
            moved = True
            _log.info("agy: %s was listed as agy's own while agy is signed in to %s; it has a home of its own now",
                      account.email, on)
        if moved:
            for account in listed:
                account.first = _same(account.email, on)
            _save(listed)
        return moved


# Adding and removing accounts

def add_signed_in(email: str, raw: str) -> str:
    """Keep a sign-in made with Google's sign-in under Antigravity's client
    (``agy_signin.py``): a new account gets a home of its own, one listed
    already has its sign-in renewed in its home. agy's own account, which the
    keyring holds, is left there. What was done, for the sign-in's page."""
    with _lock:
        listed = load()
        entry = next((a for a in listed if _same(a.email, email)), None)
        if entry is not None and not entry.home:
            try:
                on, _ = agy_on_held()
            except KeyringError:
                on = ""
            if not on or _same(on, email):
                return tr(f"agy is signed in to {email} already.", f"agy 已登录 {email}。")
            # agy holds another account now: this one gets a home of its own
            entry.home = new_home_id()
            entry.slot = new_slot({a.slot for a in listed})
        elif entry is None:
            entry = Account(email=email, slot=new_slot({a.slot for a in listed}), home=new_home_id())
            listed.append(entry)
        home = home_of(entry.home)
        if home is None:
            raise SwitchRefused(f"{email}'s sign-in names no home OpenProgram knows", zh=f"{email} 的登录信息所在的文件夹不是 OpenProgram 创建的")
        FileStore(token_file(home)).write(raw)
        _save(listed)
    forget_agy_on()
    return tr(f"{email} is added to Antigravity CLI's accounts in OpenProgram.",
              f"已把 {email} 添加到 OpenProgram 中 Antigravity CLI 的账号。")


def forget(email: str) -> bool:
    """Take an account out of the list, its home and the sign-in kept there
    with it; agy's own sign-in in the keyring is left as it is. Whether it was listed."""
    with _lock:
        listed = load()
        gone = [a for a in listed if _same(a.email, email)]
        if not gone:
            return False
        _save([a for a in listed if not _same(a.email, email)])
        for account in gone:
            folder = home_of(account.home) if account.home else home_of(kept_id(account.email))
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
    forget_agy_on()
    return True


# The record of switches (magpie agy_switches.go)

@dataclass
class Switch:
    """One switch of agy's sign-in in the record: when the keyring was written,
    from the account it held ("" for none) and to the one it holds since.
    ``after_gap``: a line before it couldn't be read."""

    at: datetime
    to: str
    frm: str = ""
    after_gap: bool = False


_switches_lock = threading.Lock()


def note_switch(at: datetime, frm: str, to: str) -> None:
    """Add a switch to the record, one JSON line, appended (0600). After a line
    a crash cut short, this one starts on a line of its own."""
    line = json.dumps({"at": go_time(at), **({"from": frm} if frm else {}), "to": to}).encode("utf-8")
    import os
    with _switches_lock:
        path = switches_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        try:
            size = os.fstat(fd).st_size
            if size > 0:
                os.lseek(fd, size - 1, os.SEEK_SET)
                if os.read(fd, 1) != b"\n":
                    line = b"\n" + line
            os.write(fd, line + b"\n")
        finally:
            os.close(fd)


def parse_switches(data: bytes) -> list[Switch]:
    """The record's lines, by time. A line that isn't a switch (one a crash cut
    short) is a gap: the account agy was on from the switch before it to the
    one after is unknown."""
    out: list[Switch] = []
    gap = False
    for line in data.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            at = parse_time(item.get("at")) if isinstance(item, dict) else None
            to = item.get("to") if isinstance(item, dict) else None
        except ValueError:
            at, to = None, None
        if at is None or not isinstance(to, str) or not to:
            gap = True
            continue
        frm = item.get("from") if isinstance(item.get("from"), str) else ""
        out.append(Switch(at=at, to=to, frm=frm, after_gap=gap))
        gap = False
    if gap:  # after the last switch
        out.append(Switch(at=datetime.max.replace(tzinfo=timezone.utc), to="", after_gap=True))
    out.sort(key=lambda s: s.at)
    return out


def switches() -> list[Switch]:
    """The record of the switches OpenProgram made of agy's own sign-in, oldest
    first: none when it never made one. ``OSError`` when it can't be read."""
    try:
        data = switches_path().read_bytes()
    except FileNotFoundError:
        return []
    return parse_switches(data)


def signed_in_at(record: list[Switch], at: datetime) -> str:
    """The account agy's own sign-in held at ``at``, by the record: the account
    the last switch at or before it went to. ``""`` when no switch was made
    before it, or when the next switch found agy on another account than the
    one this switch left it on (someone signed agy in themselves between)."""
    index = 0
    while index < len(record) and not record[index].at > at:
        index += 1
    if index == 0:
        return ""
    last = record[index - 1]
    if index < len(record) and (record[index].after_gap or not _same(record[index].frm, last.to)):
        return ""
    return last.to


def switched_at() -> Optional[datetime]:
    """When OpenProgram last switched agy's account, ``None`` for never: an
    Antigravity app started before it is still on the account it had."""
    try:
        return parse_time(_switched_path().read_text(encoding="utf-8").strip())
    except OSError:
        return None
