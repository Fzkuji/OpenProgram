"""The accounts that tasks started by events read: mailboxes, calendar addresses, repository tokens.

Each account is one of

``mail``
    a mailbox reached with IMAP: host, port, user and an app password;
``calendar``
    a calendar's iCalendar address (``https://…/basic.ics``), which is itself
    the secret, since whoever has it can read the calendar;
``repository``
    a token for GitHub or for a GitLab server at an address.

They are the owner's own: added in the App or with ``openprogram scheduler
accounts``, never by the agent. ``secret`` stays in ``event_accounts.json``
(private, encrypted where stored secrets are) and is given only to the
module that connects (``runtime.scheduler.event_sources``); lists carry the
rest. A task names an account by its id, so a renewed password needs no
change to the task.
"""
from __future__ import annotations

import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

FILE_NAME = "event_accounts.json"
KINDS = ("mail", "calendar", "repository")

_lock = threading.RLock()


class AccountError(ValueError):
    """A field the user has to correct, said in English and in Chinese."""

    def __init__(self, en: str, zh: str) -> None:
        super().__init__(en)
        self.en, self.zh = en, zh


#: IMAP servers by mail domain, and the page where the maker explains the
#: password a program uses. ``password`` False: the maker takes no password
#: over IMAP, so such a mailbox is reached through a connected service.
_GOOGLE_HELP = "https://support.google.com/accounts/answer/185833"
_NETEASE_HELP = "https://help.mail.163.com/"
_QQ_HELP = "https://service.mail.qq.com/detail/0/75"
_MICROSOFT = {"host": "outlook.office365.com", "port": 993, "password": False,
              "help": "https://support.microsoft.com/office/pop-imap-and-smtp-settings-for-outlook-com-d088b986-291d-42b8-9564-9c414e2aa040"}
MAIL_PROVIDERS: dict[str, dict[str, Any]] = {
    "gmail.com": {"host": "imap.gmail.com", "help": _GOOGLE_HELP},
    "googlemail.com": {"host": "imap.gmail.com", "help": _GOOGLE_HELP},
    "icloud.com": {"host": "imap.mail.me.com", "help": "https://support.apple.com/102654"},
    "me.com": {"host": "imap.mail.me.com", "help": "https://support.apple.com/102654"},
    "mac.com": {"host": "imap.mail.me.com", "help": "https://support.apple.com/102654"},
    "yahoo.com": {"host": "imap.mail.yahoo.com", "help": "https://help.yahoo.com/kb/SLN15241.html"},
    "aol.com": {"host": "imap.aol.com", "help": "https://help.aol.com/articles/Create-and-manage-app-password"},
    "fastmail.com": {"host": "imap.fastmail.com", "help": "https://www.fastmail.help/hc/en-us/articles/360058752854"},
    "zoho.com": {"host": "imap.zoho.com", "help": "https://www.zoho.com/mail/help/imap-access.html"},
    "gmx.com": {"host": "imap.gmx.com", "help": ""},
    "gmx.net": {"host": "imap.gmx.net", "help": ""},
    "web.de": {"host": "imap.web.de", "help": ""},
    "qq.com": {"host": "imap.qq.com", "help": _QQ_HELP},
    "foxmail.com": {"host": "imap.qq.com", "help": _QQ_HELP},
    "163.com": {"host": "imap.163.com", "help": _NETEASE_HELP},
    "126.com": {"host": "imap.126.com", "help": _NETEASE_HELP},
    "yeah.net": {"host": "imap.yeah.net", "help": _NETEASE_HELP},
    "sina.com": {"host": "imap.sina.com", "help": ""},
    "aliyun.com": {"host": "imap.aliyun.com", "help": ""},
    "outlook.com": _MICROSOFT,
    "hotmail.com": _MICROSOFT,
    "live.com": _MICROSOFT,
    "msn.com": _MICROSOFT,
}
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
_HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?\Z")


def mail_provider(address: str) -> dict[str, Any]:
    """What is known of the mail server of an address: ``{host, port, password, help}``; empty for others."""
    found = MAIL_PROVIDERS.get(str(address or "").rpartition("@")[2].strip().lower())
    return {"port": 993, "password": True, **found} if found else {}


def _path() -> Path:
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / FILE_NAME


def _read() -> list[dict[str, Any]]:
    from openprogram.state.files.private import read_encrypted_json

    path = _path()
    try:
        found = read_encrypted_json(path, root=path.parent)
    except ValueError as exc:
        raise RuntimeError(f"{FILE_NAME} cannot be read: {exc}") from exc
    rows = found.get("accounts") if isinstance(found, dict) else None
    return [row for row in rows or [] if isinstance(row, dict) and row.get("id")]


def _write(rows: list[dict[str, Any]]) -> None:
    from openprogram.state.files.private import write_encrypted_json

    path = _path()
    write_encrypted_json(path, {"accounts": rows}, root=path.parent)


def public(row: dict[str, Any]) -> dict[str, Any]:
    """An account without its secret; a calendar shows the server of its address."""
    shown = {key: value for key, value in row.items() if key != "secret"}
    if row.get("kind") == "calendar":
        shown["host"] = urlsplit(str(row.get("secret") or "")).hostname or ""
    return shown


def accounts(kind: str = "") -> list[dict[str, Any]]:
    """The accounts, without their secrets."""
    return [public(row) for row in _read() if not kind or row.get("kind") == kind]


def with_secret(account_id: str) -> dict[str, Any] | None:
    """One account with its secret, for the module that connects to it."""
    return next((row for row in _read() if row["id"] == account_id), None)


def _text(value: Any, name: str, limit: int = 300) -> str:
    text = str(value or "").strip()
    if len(text) > limit or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise AccountError(f"{name} is too long or has characters that do not belong in it", f"{name} 过长或包含不允许的字符")
    return text


def _host_and_port(fields: dict[str, Any], known: dict[str, Any]) -> tuple[str, int]:
    host = _text(fields.get("host"), "server") or str(known.get("host") or "")
    if not host:
        raise AccountError("server is required: the IMAP address your mail provider names", "请填写服务器：邮箱提供方给出的 IMAP 地址")
    if not (_HOST.fullmatch(host) or host == "::1"):
        raise AccountError("server must be a host name, for example imap.example.com", "服务器应为主机名，例如 imap.example.com")
    try:
        port = int(fields.get("port") or known.get("port") or 993)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise AccountError("port must be a number from 1 to 65535", "端口应为 1 到 65535 之间的数字")
    return host, port


def _same_server(host: str, fields: dict[str, Any], previous: dict[str, Any] | None) -> None:
    """A kept password or token goes to the server it was entered for, and to no other."""
    if previous and not str(fields.get("secret") or "").strip() and host.lower() != str(previous.get("host") or "").lower():
        raise AccountError("the server is another one: enter its password or token", "服务器已更改，请填写它的密码或令牌")


def normalized(fields: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """The account these fields describe, checked; an empty secret keeps the previous one."""
    if not isinstance(fields, dict):
        raise ValueError("an account is an object of fields")
    kind = str((previous or fields).get("kind") or "")
    if kind not in KINDS:
        raise ValueError("kind must be mail, calendar, or repository")
    secret = str(fields.get("secret") or "").strip() or str((previous or {}).get("secret") or "")
    if len(secret) > 4000 or any(ord(char) < 32 for char in secret):
        raise AccountError("the password, token or address is too long or has line breaks in it", "密码、令牌或地址过长，或包含换行")
    name = _text(fields.get("name"), "name", 100)
    if kind == "mail":
        user = _text(fields.get("user") or (previous or {}).get("user"), "address")
        if not user:
            raise AccountError("the mail address is required", "请填写邮箱地址")
        known = mail_provider(user)
        if known.get("password") is False and not fields.get("host"):
            raise AccountError(
                "this mail provider takes no password over IMAP; connect the mailbox as a service on the MCP page instead",
                "该邮箱提供方不支持通过 IMAP 使用密码；请在 MCP 页面把邮箱作为服务连接")
        if not secret:
            raise AccountError("the app password is required", "请填写应用专用密码（授权码）")
        same_place = previous if previous and not fields.get("host") else None
        host, port = _host_and_port(fields, same_place or known)
        _same_server(host, fields, previous)
        if known.get("host") in ("imap.gmail.com", "imap.mail.me.com", "imap.mail.yahoo.com"):
            secret = secret.replace(" ", "")  # their pages show the password in groups of four
        return {"kind": kind, "name": name or user, "user": user, "host": host, "port": port, "secret": secret}
    if kind == "calendar":
        address = secret
        if address.lower().startswith("webcal://"):
            address = "https://" + address[len("webcal://"):]
        parts = urlsplit(address)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise AccountError("the calendar's address must begin with https://, http:// or webcal://", "日历地址应以 https://、http:// 或 webcal:// 开头")
        return {"kind": kind, "name": name or parts.hostname, "secret": address}
    host = _text(fields.get("host") or (previous or {}).get("host"), "server").rstrip("/") or "https://github.com"
    if "://" not in host:
        host = "https://" + host
    parts = urlsplit(host)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.username:
        raise AccountError("server must be an address such as https://gitlab.example.com", "服务器应为地址，例如 https://gitlab.example.com")
    if parts.scheme == "http" and parts.hostname not in _LOOPBACK:
        raise AccountError("a token is sent over https only", "令牌只能通过 https 发送")
    if not secret:
        raise AccountError("the access token is required", "请填写访问令牌")
    _same_server(host, fields, previous)
    return {"kind": kind, "name": name or parts.hostname, "host": host, "secret": secret}


def add(fields: dict[str, Any]) -> dict[str, Any]:
    account = {"id": uuid.uuid4().hex[:10], **normalized(fields), "added_at": int(time.time())}
    with _lock:
        _write([*_read(), account])
    return public(account)


def update(account_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        rows = _read()
        for index, row in enumerate(rows):
            if row["id"] == account_id:
                rows[index] = {**row, **normalized(fields, row)}
                _write(rows)
                return public(rows[index])
    raise KeyError(account_id)


def remove(account_id: str) -> bool:
    with _lock:
        rows = _read()
        kept = [row for row in rows if row["id"] != account_id]
        if len(kept) == len(rows):
            return False
        _write(kept)
    return True


__all__ = ["AccountError", "FILE_NAME", "KINDS", "MAIL_PROVIDERS", "accounts", "add", "mail_provider", "normalized", "public",
           "remove", "update", "with_secret"]
