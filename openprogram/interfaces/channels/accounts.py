"""Multi-account channel credential store.

Prior design had one account per platform stuffed into ``config.json``
under ``channels.<platform>``. The multi-agent model needs many
accounts per platform (e.g. one WhatsApp for personal, another for
work — each bound to different agents), and a dedicated storage
location per account so credentials don't collide.

Layout:

    <state>/channels/<channel>/accounts/<account_id>/
        account.json        # {channel, account_id, created_at, ...metadata}
        credentials.json    # bot token / ilink creds / etc. (0600)

For backward UX the ``account_id`` ``default`` is reserved for the
"the one account per platform" case — CLI / setup can pretend the
account dimension doesn't exist for single-account installs by always
resolving to ``default``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from functools import wraps
from pathlib import Path
from typing import Any, NamedTuple, Optional

from openprogram.host._platform.changes import signal
from openprogram.host._platform.language import Both


SUPPORTED_CHANNELS = ("wechat", "telegram", "discord", "slack", "feishu", "dingtalk")
DEFAULT_ACCOUNT_ID = "default"
_VALID_ID = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")

_lock = threading.RLock()
_log = logging.getLogger(__name__)


def _norm_channel(channel: Any) -> str:
    return str(channel or "").strip().lower()


def _norm_account_id(account_id: Any) -> str:
    return str(account_id or "").strip()


def _announces(fn):
    """Tell open windows the account's status may read differently now
    (``channels`` topic, keyed ``<channel>:<account>``; see _heartbeats)."""
    @wraps(fn)
    def wrapped(channel: str, account_id: str = DEFAULT_ACCOUNT_ID, *args, **kwargs):
        ch = _norm_channel(channel) or str(channel)
        acct = _norm_account_id(account_id) or str(account_id)
        try:
            return fn(channel, account_id, *args, **kwargs)
        finally:
            signal("channels", f"{ch}:{acct}")
    return wrapped


@dataclass
class ChannelAccount:
    channel: str  # "wechat" | "telegram" | ...
    account_id: str  # "default" | "personal" | ...
    name: str = ""  # optional human label
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChannelAccount":
        return cls(
            channel=str(raw.get("channel") or ""),
            account_id=str(raw.get("account_id") or ""),
            name=str(raw.get("name") or ""),
            created_at=float(raw.get("created_at") or 0.0),
            updated_at=float(raw.get("updated_at") or 0.0),
        )


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


_PATH_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _validate_path_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not _PATH_ID.fullmatch(value):
        raise ValueError(f"invalid channel {label}")
    return value


def _channels_root() -> Path:
    from openprogram.state.paths import get_state_dir

    root = get_state_dir() / "channels"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _account_path(channel: str, account_id: str) -> Path:
    from openprogram.state.paths import get_state_dir

    ch = _validate_path_id(channel, "name")
    acct = _validate_path_id(account_id, "account id")
    return get_state_dir() / "channels" / ch / "accounts" / acct


def channel_dir(channel: str) -> Path:
    d = _channels_root() / _validate_path_id(channel, "name")
    d.mkdir(parents=True, exist_ok=True)
    return d


def account_dir(channel: str, account_id: str) -> Path:
    d = channel_dir(channel) / "accounts" / _validate_path_id(account_id, "account id")
    d.mkdir(parents=True, exist_ok=True)
    return d


def account_meta_path(channel: str, account_id: str) -> Path:
    return _account_path(channel, account_id) / "account.json"


def account_credentials_path(channel: str, account_id: str) -> Path:
    return _account_path(channel, account_id) / "credentials.json"


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def list_channels() -> list[str]:
    root = _channels_root()
    if not root.is_dir():
        return []
    out = []
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and entry.name in SUPPORTED_CHANNELS:
            out.append(entry.name)
    return out


def list_accounts(channel: str) -> list[ChannelAccount]:
    accounts_root = channel_dir(channel) / "accounts"
    if not accounts_root.is_dir():
        return []
    out = []
    for entry in sorted(accounts_root.iterdir()):
        if not entry.is_dir():
            continue
        meta_path = entry / "account.json"
        if not meta_path.exists():
            continue
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
            out.append(ChannelAccount.from_dict(raw))
        except (OSError, json.JSONDecodeError):
            continue
    return out


def list_all_accounts() -> list[ChannelAccount]:
    """Every account across every channel."""
    out = []
    for ch in list_channels():
        out.extend(list_accounts(ch))
    return out


def get(channel: str, account_id: str) -> Optional[ChannelAccount]:
    ch = _norm_channel(channel)
    acct = _norm_account_id(account_id)
    if not ch or not acct:
        return None
    meta_path = account_meta_path(ch, acct)
    if not meta_path.exists():
        return None
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return ChannelAccount.from_dict(raw)


def _invalid_account_id(account_id: str) -> Both:
    return Both(f"Invalid account id {account_id!r} — must start with a letter, contain only [a-z0-9_-], ≤40 chars.",
                f"账号 ID {account_id!r} 无效：必须以字母开头，只能包含 [a-z0-9_-]，最多 40 个字符。")


@_announces
def create(
    channel: str, account_id: str = DEFAULT_ACCOUNT_ID, *, name: str = ""
) -> ChannelAccount:
    if channel not in SUPPORTED_CHANNELS:
        raise ValueError(Both(
            f"Unknown channel {channel!r}. Supported: {SUPPORTED_CHANNELS}",
            f"没有渠道 {channel!r}。支持：{SUPPORTED_CHANNELS}"))
    if not _VALID_ID.match(account_id):
        raise ValueError(_invalid_account_id(account_id))
    with _lock:
        if get(channel, account_id) is not None:
            raise ValueError(Both(f"Account {channel}:{account_id} already exists.", f"账号 {channel}:{account_id} 已存在。"))
        now = time.time()
        acct = ChannelAccount(
            channel=channel,
            account_id=account_id,
            name=name or account_id,
            created_at=now,
            updated_at=now,
        )
        meta = account_meta_path(channel, account_id)
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(
            json.dumps(acct.to_dict(), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        # Empty credentials.json with 0600 so later secrets don't
        # briefly live world-readable.
        cred_path = account_credentials_path(channel, account_id)
        from openprogram.state.files.private import (
            _private_atomic_write,
            _private_file_lock,
            _read_private_bytes,
            _revision,
        )
        from openprogram.state.paths import get_state_dir

        root = get_state_dir()
        with _private_file_lock(cred_path, root=root):
            raw = _read_private_bytes(cred_path, root=root)
            if raw is None:
                _private_atomic_write(
                    cred_path,
                    lambda handle: handle.write(b"{}\n"),
                    root=root,
                    expected_revision=_revision(None),
                )
        return acct


@_announces
def delete(channel: str, account_id: str) -> None:
    """Remove an account's directory, or raise if anything survives.

    ``ignore_errors`` used to hide a failed removal behind a successful
    return, so a caller could report "deleted" while the credential file
    was still on disk. Absence is now verified after the removal and a
    surviving path raises. This is a logical delete: it makes no claim
    about media-level erasure or copies already inside backups.
    """
    ch = _norm_channel(channel)
    acct = _norm_account_id(account_id)
    with _lock:
        folder = _account_path(ch, acct)
        if os.path.lexists(folder):
            shutil.rmtree(folder, ignore_errors=True)
        if os.path.lexists(folder):
            # Retry once loudly so the real errno reaches the caller.
            shutil.rmtree(folder)
        if os.path.lexists(folder):
            raise OSError(f"channel account directory survived deletion: {folder}")


def _decode_creds_bytes(raw: bytes | str, *, state_dir: Path) -> dict[str, Any]:
    from openprogram.state.secrets.envelope import decrypt_bytes, is_envelope

    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    parsed = json.loads(text) or {}
    if isinstance(parsed, dict) and is_envelope(parsed):
        opened = decrypt_bytes(parsed, state_dir=state_dir)
        parsed = json.loads(opened.decode("utf-8")) or {}
    return parsed if isinstance(parsed, dict) else {}


def _encode_creds_bytes(creds: dict[str, Any], *, state_dir: Path) -> bytes:
    from openprogram.state.secrets.envelope import encrypt_bytes, encrypt_secrets_enabled

    plain = json.dumps(creds, indent=2).encode("utf-8")
    if encrypt_secrets_enabled():
        env = encrypt_bytes(plain, state_dir=state_dir)
        return json.dumps(env, indent=2, ensure_ascii=False).encode("utf-8")
    return plain


def load_credentials(channel: str, account_id: str) -> dict[str, Any]:
    """Read credentials.json for an account. Returns {} if missing."""
    from openprogram.state.secrets.envelope import EnvelopeDecryptionError
    from openprogram.state.paths import get_state_dir

    path = account_credentials_path(channel, account_id)
    if not path.exists():
        return {}
    try:
        return _decode_creds_bytes(path.read_bytes(), state_dir=get_state_dir())
    except EnvelopeDecryptionError:
        _log.warning("failed decrypting channel credentials at %s", path, exc_info=True)
        return {}
    except (OSError, UnicodeDecodeError, ValueError):
        return {}


@_announces
def save_credentials(
    channel: str,
    account_id: str,
    creds: dict[str, Any],
    *,
    expected_revision: str | None = None,
):
    """Atomically replace credentials.json with ``creds``."""
    with _lock:
        path = account_credentials_path(channel, account_id)
        from openprogram.state.files.private import _private_atomic_write
        from openprogram.state.paths import get_state_dir

        state_dir = get_state_dir()
        payload = _encode_creds_bytes(creds, state_dir=state_dir)
        return _private_atomic_write(
            path,
            lambda handle: handle.write(payload),
            root=state_dir,
            expected_revision=expected_revision,
        )


@_announces
def update_credentials(
    channel: str, account_id: str, patch: dict[str, Any]
) -> dict[str, Any]:
    """Merge ``patch`` into credentials.json (shallow merge)."""
    with _lock:
        path = account_credentials_path(channel, account_id)
        updated: dict[str, Any] = {}
        from openprogram.state.secrets.envelope import EnvelopeDecryptionError
        from openprogram.state.files.private import _private_atomic_update
        from openprogram.state.paths import get_state_dir

        state_dir = get_state_dir()

        def update(raw: bytes | None) -> bytes:
            nonlocal updated
            try:
                value = _decode_creds_bytes(raw, state_dir=state_dir) if raw is not None else {}
            except EnvelopeDecryptionError:
                raise
            except (UnicodeDecodeError, ValueError):
                value = {}
            value.update(patch)
            updated = value
            return _encode_creds_bytes(value, state_dir=state_dir)

        _private_atomic_update(path, update, root=state_dir)
        return updated


class CredentialField(NamedTuple):
    """One value an account signs in with: what it is called and where to get it."""

    key: str
    label: Both
    hint: Both
    secret: bool = True
    alias: str = ""  # another name the stored value may have


#: What each channel signs in with. The command line, the terminal interface
#: and the web interface ask for these; WeChat signs in by QR code instead.
CREDENTIAL_FIELDS: dict[str, tuple[CredentialField, ...]] = {
    "telegram": (CredentialField(
        "bot_token", Both("Bot token", "Bot 令牌"),
        Both("Open Telegram, message @BotFather with /newbot, it will hand you a token.",
             "打开 Telegram，向 @BotFather 发送 /newbot，它会返回令牌。")),),
    "discord": (CredentialField(
        "bot_token", Both("Bot token", "Bot 令牌"),
        Both("Discord Developer Portal (discord.com/developers/applications) → your Application → Bot → Reset Token.",
             "Discord Developer Portal（discord.com/developers/applications）→ 你的 Application → Bot → Reset Token。")),),
    "slack": (CredentialField(
        "bot_token", Both("Bot token (xoxb-...)", "Bot 令牌（xoxb-...）"),
        Both("Your Slack app (api.slack.com/apps) → OAuth & Permissions → Bot User OAuth Token.",
             "你的 Slack 应用（api.slack.com/apps）→ OAuth & Permissions → Bot User OAuth Token。")),
        CredentialField(
        "app_token", Both("App-level token (xapp-...)", "应用级令牌（xapp-...）"),
        Both("Basic Information → App-Level Tokens → Generate, with the connections:write scope. "
             "Enable Socket Mode for the app as well.",
             "Basic Information → App-Level Tokens → Generate，勾选 connections:write 权限。还要为应用启用 Socket Mode。")),),
    "feishu": (CredentialField(
        "app_id", Both("App ID (cli_...)", "App ID（cli_...）"),
        Both("Developer console (open.feishu.cn/app, or open.larksuite.com/app for Lark) → create a custom app, "
             "add the Bot capability → Credentials & Basic Info.",
             "开发者后台（open.feishu.cn/app，Lark 为 open.larksuite.com/app）→ 创建企业自建应用，添加“机器人”能力 → 凭证与基础信息。"),
        secret=False),
        CredentialField(
        "app_secret", Both("App Secret", "App Secret"),
        Both("On the same page.", "在同一页面。")),),
    "dingtalk": (CredentialField(
        "app_key", Both("Client ID (AppKey)", "Client ID（AppKey）"),
        Both("Developer console (open-dev.dingtalk.com) → your internal app → Credentials & Basic Info.",
             "开发者后台（open-dev.dingtalk.com）→ 你的企业内部应用 → 凭证与基础信息。"),
        secret=False, alias="client_id"),
        CredentialField(
        "app_secret", Both("Client Secret (AppSecret)", "Client Secret（AppSecret）"),
        Both("On the same page.", "在同一页面。"), alias="client_secret"),),
}

#: What is left to do at the platform once the account is added.
CREDENTIAL_NOTES: dict[str, Both] = {
    "feishu": Both(
        "Once the account is added and running, open Events & Callbacks in the developer console: receive events "
        "through a long connection (it can be saved only while this account is connected), add the event "
        "im.message.receive_v1 and its permissions, then publish a version of the app.",
        "账号添加并运行后，在开发者后台打开“事件与回调”：订阅方式选“使用长连接接收事件”（只有此账号已连接时才能保存），"
        "添加事件 im.message.receive_v1 及其权限，然后发布应用版本。"),
    "dingtalk": Both(
        "In the app, add the Robot capability, set its message receiving mode to Stream, then publish a version.",
        "在应用中添加“机器人”能力，消息接收模式选 Stream 模式，然后发布版本。"),
}


def credential_forms() -> dict[str, dict[str, Any]]:
    """The fields and the note of each channel, in both languages, for a form."""
    def both(text: Both) -> list[str]:
        return [str(text), text.zh]

    return {channel: {
        "fields": [{"key": f.key, "label": both(f.label), "hint": both(f.hint), "secret": f.secret} for f in fields],
        **({"note": both(CREDENTIAL_NOTES[channel])} if channel in CREDENTIAL_NOTES else {}),
    } for channel, fields in CREDENTIAL_FIELDS.items()}


def missing_credentials(channel: str, creds: Mapping[str, Any]) -> list[CredentialField]:
    """The fields of ``channel`` that ``creds`` leaves empty."""
    return [f for f in CREDENTIAL_FIELDS.get(channel, ())
            if not (creds.get(f.key) or (f.alias and creds.get(f.alias)))]


def sign_in(channel: str, account_id: str, given: Any) -> None:
    """Save what was entered for an account, adding the account when it is new.

    A field left empty keeps its stored value. Raises :class:`ValueError` and
    saves nothing when the account could not start with the result.
    """
    ch, acct = _norm_channel(channel), _norm_account_id(account_id)
    fields = CREDENTIAL_FIELDS.get(ch)
    if not fields:
        raise ValueError(Both(f"{ch or 'This channel'} does not sign in with a token. WeChat signs in by QR code.",
                              f"{ch or '此渠道'}不使用令牌登录。微信用二维码登录。"))
    if not _VALID_ID.match(acct):
        raise ValueError(_invalid_account_id(acct))
    values = given if isinstance(given, Mapping) else {}
    entered = {f.key: value for f in fields
               if isinstance(values.get(f.key), str) and (value := values[f.key].strip())}
    missing = missing_credentials(ch, {**load_credentials(ch, acct), **entered}) if entered else list(fields)
    if missing:
        raise ValueError(Both(
            f"{ch}:{acct} still needs: {', '.join(f.label for f in missing)}. Nothing was saved.",
            f"{ch}:{acct} 还需要：{'、'.join(f.label.zh for f in missing)}。没有保存任何内容。"))
    if get(ch, acct) is None:
        create(ch, acct)
    update_credentials(ch, acct, entered)


def is_configured(channel: str, account_id: str) -> bool:
    """Whether this account has what it needs to start: every field of
    :data:`CREDENTIAL_FIELDS`, or for WeChat what the QR login stores."""
    ch = _norm_channel(channel)
    acct = _norm_account_id(account_id) or DEFAULT_ACCOUNT_ID
    creds = load_credentials(ch, acct)
    if ch == "wechat":
        return bool(creds.get("bot_token")) and bool(creds.get("ilink_bot_id"))
    return ch in CREDENTIAL_FIELDS and not missing_credentials(ch, creds)


def owner_peer_id(channel: str, account_id: str) -> str:
    """The direct-chat peer id of the person who owns this account, or "".

    A WeChat bot is talked to by the WeChat user who scanned its QR code:
    ``ilink_user_id`` in its credentials, the ``from_user_id`` of their
    messages. Other platforms have no single owner chat.
    """
    ch = _norm_channel(channel)
    if ch != "wechat":
        return ""
    creds = load_credentials(ch, _norm_account_id(account_id) or DEFAULT_ACCOUNT_ID)
    return str(creds.get("ilink_user_id") or "").strip()


# ---------------------------------------------------------------------------
# 账号行为设置 — 存在 account.json 的 "settings" 键下
# ---------------------------------------------------------------------------

#: 每个 channel 允许的 setting key → 合法取值. 只有平台确实存在的行为
#: 差异才登记 — telegram 群聊的会话归属和 @提及 门槛是显式配置而非
#: 隐式行为 (adapter 在 __init__ 读取, 改动后重启 worker 生效).
_GROUP_SETTINGS: dict[str, tuple[str, ...]] = {
    # 群聊默认是否只在 @bot (或回复 bot 消息) 时响应; 群里可用
    # /activation 覆盖 (见 _room)
    "require_mention": ("off", "on"),
    # 接手一条消息时给它加 👀
    "ack_reaction": ("off", "on"),
}

#: 这个账号的发信人拿什么权限. 绑定账号的人就是机主自己, 默认 ``owner``
#: (所有工具、批准, Bypass 模式下不询问); ``paired`` 把整个账号收窄成只能
#: 回复和用记忆, 私聊和群聊都算. 群里谁能说话另看名单, 见 :mod:`._access`.
SENDER_ACCESS = ("owner", "paired")

ACCOUNT_SETTINGS: dict[str, dict[str, tuple[str, ...]]] = {
    "telegram": {
        # 群聊会话归属: 全群共享一个会话 / 群内每人一个会话
        "group_sessions": ("shared", "per-user"),
        **_GROUP_SETTINGS,
        "sender_access": SENDER_ACCESS,
    },
    "discord": {**_GROUP_SETTINGS, "sender_access": SENDER_ACCESS},
    "slack": {**_GROUP_SETTINGS, "sender_access": SENDER_ACCESS},
    "wechat": {"sender_access": SENDER_ACCESS},
    "feishu": {**_GROUP_SETTINGS, "sender_access": SENDER_ACCESS},
    "dingtalk": {**_GROUP_SETTINGS, "sender_access": SENDER_ACCESS},
}


def sender_access(channel: str, account_id: str) -> str:
    value = get_settings(channel, account_id).get("sender_access", SENDER_ACCESS[0])
    return value if value in SENDER_ACCESS else SENDER_ACCESS[0]


#: 群权限现在按人列名单 (:mod:`._access`), 旧的账号级开关只从磁盘上清掉.
_RETIRED_SETTING = "group_access"


def _forget_retired_setting(raw_path: Path) -> None:
    """把 account.json 里的旧 key 删掉, 读到一次就没了."""
    with _lock:
        try:
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        settings = raw.get("settings")
        if isinstance(settings, dict) and settings.pop(_RETIRED_SETTING, None) is not None:
            raw_path.write_text(
                json.dumps(raw, indent=2, sort_keys=True),
                encoding="utf-8",
            )


def get_settings(channel: str, account_id: str) -> dict[str, str]:
    """账号 settings dict (只含显式设置过的 key, 缺省语义由读方给)."""
    ch = _norm_channel(channel)
    acct = _norm_account_id(account_id)
    raw_path = account_meta_path(ch, acct)
    try:
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    settings = raw.get("settings")
    if not isinstance(settings, dict):
        return {}
    if _RETIRED_SETTING in settings:
        _forget_retired_setting(raw_path)
    return {str(k): str(v) for k, v in settings.items() if k != _RETIRED_SETTING}


@_announces
def set_setting(channel: str, account_id: str, key: str, value: str) -> None:
    """设置一个账号行为开关. key/value 必须在 :data:`ACCOUNT_SETTINGS`
    里登记, 否则 ValueError (拒绝静默拼错)."""
    ch = _norm_channel(channel)
    acct = _norm_account_id(account_id)
    allowed = ACCOUNT_SETTINGS.get(ch, {})
    if key not in allowed:
        raise ValueError(Both(
            f"unknown setting {key!r} for {ch} — "
            f"available: {sorted(allowed) or '(none)'}",
            f"{ch} 没有设置 {key!r}，可用：{sorted(allowed) or '（无）'}"))
    if value not in allowed[key]:
        raise ValueError(Both(
            f"invalid value {value!r} for {ch}.{key} — "
            f"expected one of {allowed[key]}",
            f"{ch}.{key} 的值 {value!r} 无效，可用：{allowed[key]}"))
    with _lock:
        raw_path = account_meta_path(ch, acct)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        raw.setdefault("settings", {})[key] = value
        raw["updated_at"] = time.time()
        raw_path.write_text(
            json.dumps(raw, indent=2, sort_keys=True),
            encoding="utf-8",
        )


def is_enabled(channel: str, account_id: str) -> bool:
    """Account meta may have ``enabled: false`` to silence an account
    without deleting it. Missing/empty meta defaults to enabled."""
    ch = _norm_channel(channel)
    acct = _norm_account_id(account_id)
    acct_obj = get(ch, acct)
    if acct_obj is None:
        return False
    raw_path = account_meta_path(ch, acct)
    try:
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    return bool(raw.get("enabled", True))


@_announces
def set_enabled(channel: str, account_id: str, enabled: bool) -> None:
    ch = _norm_channel(channel)
    acct = _norm_account_id(account_id)
    with _lock:
        raw_path = account_meta_path(ch, acct)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        raw["enabled"] = bool(enabled)
        raw["updated_at"] = time.time()
        raw_path.write_text(
            json.dumps(raw, indent=2, sort_keys=True),
            encoding="utf-8",
        )
