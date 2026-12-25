"""New mail in a mailbox read with IMAP, or in a connected mail service.

The mailbox is opened read-only and messages are fetched with ``PEEK``, so
nothing in it is marked as read. What is known is the number of the last
message (its UID), so mail that came while the computer was off is found at
the next check, and nothing is found twice. Attachments are named, not read.
"""
from __future__ import annotations

import base64
import contextlib
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
import imaplib
import re
import socket
import ssl
import time
from typing import Any, Iterator
from urllib.parse import unquote, urlsplit

from . import Item, Reading, SourceError, cut, fits, one_line, words
from ._html import text_of

_TIMEOUT_S = 30.0
#: Messages taken in one check; the others are taken in the next one.
_AT_ONCE = 50
_NEWEST = 20
#: Bytes of a message that are fetched: its head and the text, not the attachments.
_FETCHED = 96 * 1024
_TEXT = 4000
_PLAIN_PORTS = (143, 1143)
_LOOPBACK = ("localhost", "127.0.0.1", "::1")


class _Mailbox(imaplib.IMAP4):
    """IMAP over TLS, through the proxy the other requests use when it is an HTTP proxy."""

    def __init__(self, host: str, port: int, context: ssl.SSLContext | None, proxy: str) -> None:
        self._context, self._proxy = context, proxy
        super().__init__(host, port, timeout=_TIMEOUT_S)

    def _create_socket(self, timeout: float | None) -> socket.socket:
        if self._proxy:
            plain = _tunnel(self._proxy, self.host, self.port, timeout)
        else:
            plain = socket.create_connection((self.host, self.port), timeout)
        if self._context is None:
            return plain
        try:
            return self._context.wrap_socket(plain, server_hostname=self.host)
        except BaseException:
            plain.close()
            raise


def _tunnel(proxy: str, host: str, port: int, timeout: float | None) -> socket.socket:
    parts = urlsplit(proxy)
    plain = socket.create_connection((parts.hostname or "", parts.port or 8080), timeout)
    try:
        login = ""
        if parts.username:
            pair = f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode()
            login = f"Proxy-Authorization: Basic {base64.b64encode(pair).decode()}\r\n"
        plain.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n{login}\r\n".encode())
        answer = b""
        while b"\r\n\r\n" not in answer and len(answer) < 16384:
            piece = plain.recv(1)  # not more: what follows belongs to the server
            if not piece:
                break
            answer += piece
        status = answer.split(b" ", 2)[1:2]
        if status != [b"200"]:
            raise ConnectionError("the proxy refused the connection to the mail server")
        return plain
    except BaseException:
        plain.close()
        raise


def _proxy(host: str) -> str:
    from openprogram.host.security.http_proxy import proxy_for_url

    found = proxy_for_url(f"https://{host}/") or ""
    return found if found.startswith("http://") else ""


def _context(host: str) -> ssl.SSLContext:
    import httpx

    from openprogram.host.security.outbound_settings import load_outbound_security_config

    bundle = load_outbound_security_config("runtime.event_source.page").ca_bundle
    if bundle:
        return ssl.create_default_context(cafile=bundle)
    return httpx.create_ssl_context(verify=True, trust_env=False)


def folder_code(name: str) -> str:
    """A folder's name as IMAP writes it (modified UTF-7, RFC 3501)."""
    out, run = [], ""

    def close() -> None:
        nonlocal run
        if run:
            coded = base64.b64encode(run.encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
            out.append(f"&{coded}-")
            run = ""

    for char in name:
        if " " <= char <= "~":
            close()
            out.append("&-" if char == "&" else char)
        else:
            run += char
    close()
    return "".join(out)


def folder_name(code: str) -> str:
    """The folder a coded name stands for."""
    def plain(match: re.Match[str]) -> str:
        coded = match.group(1)
        if not coded:
            return "&"
        padded = coded.replace(",", "/") + "=" * (-len(coded) % 4)
        try:
            return base64.b64decode(padded).decode("utf-16-be")
        except ValueError:
            return match.group(0)

    return re.sub(r"&([A-Za-z0-9+,]*)-", plain, code)


def _quoted(name: str) -> str:
    return '"' + folder_code(name).replace("\\", "\\\\").replace('"', '\\"') + '"'


@contextlib.contextmanager
def opened(account: dict[str, Any]) -> Iterator[_Mailbox]:
    """The mailbox, signed in. Failures come as :class:`SourceError`."""
    host, port, user = str(account["host"]), int(account["port"]), str(account["user"])
    here = host in _LOOPBACK
    box: _Mailbox | None = None
    try:
        try:
            if port in _PLAIN_PORTS:
                box = _Mailbox(host, port, None, "" if here else _proxy(host))
                if "STARTTLS" in box.capabilities:
                    context = _context(host)
                    if here:  # a mail program on this computer, whose certificate it made itself
                        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
                    box.starttls(context)
                elif not here:
                    raise SourceError(f"{host} offers no encrypted connection on port {port}; use port 993.",
                                      f"{host} 的端口 {port} 不支持加密连接，请使用端口 993。")
            else:
                box = _Mailbox(host, port, _context(host), _proxy(host))
        except ssl.SSLError as exc:
            raise SourceError(f"The certificate of {host} was not accepted, or the port speaks no TLS.",
                              f"{host} 的证书未通过验证，或该端口不使用 TLS。") from exc
        except (OSError, imaplib.IMAP4.error) as exc:
            raise SourceError(f"The mail server {host} could not be reached.", f"无法连接到邮件服务器 {host}。") from exc
        try:
            box.login(user, str(account["secret"]))
        except (imaplib.IMAP4.error, UnicodeEncodeError) as exc:
            if isinstance(exc, imaplib.IMAP4.abort):
                raise
            answer = exc.args[0] if exc.args and isinstance(exc, imaplib.IMAP4.error) else b""
            said = one_line(answer.decode("utf-8", "replace") if isinstance(answer, bytes) else answer, 200)
            raise SourceError(
                f"{host} refused the sign-in of {user}. Use an app password, not the password of the account, "
                "and check that IMAP is turned on in the mailbox's settings." + (f" The server says: {said}" if said else ""),
                f"{host} 拒绝了 {user} 的登录。请使用应用专用密码（授权码），而不是账号密码，并确认邮箱设置中已开启 IMAP。"
                + (f"服务器返回：{said}" if said else "")) from exc
        if "ID" in box.capabilities:
            # NetEase's servers open no folder for a program that does not name itself (RFC 2971).
            imaplib.Commands.setdefault("ID", ("NONAUTH", "AUTH", "SELECTED"))
            with contextlib.suppress(imaplib.IMAP4.error):
                box._simple_command("ID", '("name" "OpenProgram" "version" "1")')
        yield box
    except (OSError, imaplib.IMAP4.error) as exc:
        raise SourceError(f"The mail server {host} broke the connection off.", f"与邮件服务器 {host} 的连接中断。") from exc
    finally:
        if box is not None:
            with contextlib.suppress(Exception):
                box.logout()


def folders(account: dict[str, Any]) -> list[str]:
    """The folders of the mailbox that can be opened, the inbox first."""
    with opened(account) as box:
        status, rows = box.list()
        if status != "OK":
            return ["INBOX"]
        names: list[str] = []
        for row in rows:
            literal = row[1].decode("ascii", "replace") if isinstance(row, tuple) else None
            text = (row[0] if isinstance(row, tuple) else row or b"").decode("ascii", "replace")
            found = re.match(r'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.*)\Z', text)
            if not found or "\\noselect" in found["flags"].lower():
                continue
            name = literal if literal is not None else found["name"].strip()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            names.append(folder_name(name))
    names = list(dict.fromkeys(names))
    return sorted(names, key=lambda name: (name.upper() != "INBOX", name))[:300]


def _account(event: dict[str, Any]) -> dict[str, Any]:
    from openprogram.state import event_accounts

    account = event_accounts.with_secret(event["account"])
    if account is None or account.get("kind") != "mail":
        raise SourceError("The mailbox of this task was removed. Choose another one.", "此任务使用的邮箱已被移除，请另选一个。")
    return account


def _select(box: _Mailbox, event: dict[str, Any]) -> tuple[str, int, int]:
    """(UID validity, last UID, number of messages) of the task's folder, opened read-only."""
    name = event.get("mail_folder") or "INBOX"
    status, answer = box.select(_quoted(name), readonly=True)
    if status != "OK":
        raise SourceError(f"The mailbox has no folder {name}, or does not open it.", f"邮箱中没有文件夹 {name}，或无法打开它。")
    count = int(answer[0] or 0)

    def number(what: str) -> str:
        value = (box.response(what)[1] or [None])[-1]
        return value.decode("ascii", "replace") if isinstance(value, bytes) else ""

    following = number("UIDNEXT")
    if following.isdigit():
        last = int(following) - 1
    else:
        found = (box.uid("SEARCH", "ALL")[1] or [b""])[0] or b""
        last = max((int(part) for part in found.split()), default=0)
    return number("UIDVALIDITY"), last, count


def _body(message: Any) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, ValueError, KeyError):
        raw = part.get_payload(decode=True)
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else ""
    if part.get_content_type() == "text/html":
        text = text_of(text)[1]
    return "\n".join(line.rstrip() for line in str(text).strip().splitlines())


def _header(message: Any, name: str) -> str:
    try:
        return " ".join(str(message.get(name) or "").split())
    except (ValueError, IndexError, AttributeError):  # a header the parser cannot read
        return ""


def _parsed(raw: bytes) -> dict[str, Any]:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    at = None
    with contextlib.suppress(ValueError, TypeError, OverflowError, OSError):
        at = parsedate_to_datetime(_header(message, "date")).timestamp()
    try:
        body = _body(message)
    except (AttributeError, TypeError, AssertionError):  # a message whose parts do not hold together
        body = ""
    names = []
    with contextlib.suppress(AttributeError, KeyError, TypeError, ValueError):
        names = [one_line(part.get_filename() or part.get_content_type(), 100) for part in message.iter_attachments()]
    # As it was sent: a name that is encoded could read as an address once it is decoded.
    sender = next((str(value) for name, value in message.raw_items() if name.lower() == "from"), "")
    addresses = [address for _name, address in getaddresses([sender])]
    return {"from": _header(message, "from"), "addresses": addresses, "to": _header(message, "to"), "subject": _header(message, "subject"),
            "date": _header(message, "date"), "body": body, "attachments": names, "at": at}


def _fetched(box: _Mailbox, uids: list[int], *, by_uid: bool = True) -> list[tuple[int, dict[str, Any]]]:
    if not uids:
        return []
    numbers, what = ",".join(map(str, uids)), f"(UID INTERNALDATE BODY.PEEK[]<0.{_FETCHED}>)"
    status, rows = box.uid("FETCH", numbers, what) if by_uid else box.fetch(numbers, what)
    if status != "OK":
        raise SourceError("The mail server did not give the new messages.", "邮件服务器没有返回新邮件。")
    found: list[tuple[int, dict[str, Any]]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, tuple):
            continue
        after = rows[index + 1] if index + 1 < len(rows) and isinstance(rows[index + 1], bytes) else b""
        uid = re.search(rb"UID (\d+)", row[0]) or re.search(rb"UID (\d+)", after)
        if uid:
            mail = _parsed(row[1])
            # When the server took it. The date in the message is the sender's: a wrong clock there loses no mail.
            taken = imaplib.Internaldate2tuple(row[0]) or imaplib.Internaldate2tuple(after)
            if taken:
                mail["at"] = time.mktime(taken)
            found.append((int(uid.group(1)), mail))
    return sorted(found, key=lambda pair: pair[0])


def sender_fits(value: str, sender: str, addresses: list[str]) -> bool:
    """Whether the sender has one of the words of a filter.

    A word with an ``@`` is a whole address, or with nothing before it a whole
    domain, and is compared with ``addresses`` alone: the name beside them is
    whatever the sender wrote. Every address of a mail with several has to fit.
    """
    wanted = words(value)
    if any("@" not in word and word in sender.casefold() for word in wanted):
        return True
    exact = {word if word.startswith("@") else parseaddr(word)[1] or word for word in wanted if "@" in word}
    found = [address.casefold() for address in addresses]
    return not wanted or bool(found) and all(one in exact or "@" + one.rpartition("@")[2] in exact for one in found)


def why_not(event: dict[str, Any], sender: str, addresses: list[str], subject: str, body: str) -> tuple[str, str] | None:
    """Why a message does not fit the filter, in English and Chinese; ``None`` when it does."""
    if not sender_fits(event.get("from") or "", sender, addresses):
        return f"the sender does not fit {event['from']}", f"发件人不符合 {event['from']}"
    if not fits(event.get("subject") or "", subject):
        return f"the subject does not have {event['subject']}", f"主题中没有 {event['subject']}"
    if not fits(event.get("contains") or "", f"{subject}\n{body}"):
        return f"the text does not have {event['contains']}", f"正文中没有 {event['contains']}"
    return None


def _take(event: dict[str, Any], reading: Reading, validity: str, uid: int, mail: dict[str, Any]) -> None:
    title = one_line(f"{mail['subject'] or '(no subject)'} — {mail['from']}")
    reason = why_not(event, mail["from"], mail["addresses"], mail["subject"], mail["body"])
    if reason:
        reading.passed_over.append((title, *reason))
        return
    lines = [f"From: {mail['from']}", f"To: {mail['to']}", f"Date: {mail['date']}", f"Subject: {mail['subject']}"]
    if mail["attachments"]:
        lines.append(f"Attachments: {', '.join(mail['attachments'])}")
    reading.items.append(Item(key=f"{validity}:{uid}", title=title, at=mail["at"],
                              text=cut("\n".join(lines) + "\n\n" + mail["body"], _TEXT)))


def check(event: dict[str, Any], seen: Any, now: float) -> Reading:
    if "service" in event:
        from . import service

        return service.check_mail(event, seen, now)
    with opened(_account(event)) as box:
        validity, last, count = _select(box, event)
        if not isinstance(seen, dict) or seen.get("validity") != validity:
            return Reading(seen={"validity": validity, "last": last}, begun_again=isinstance(seen, dict),
                           note=("The mail server numbered the folder anew.", "邮件服务器为该文件夹重新编号。") if isinstance(seen, dict)
                           else (f"{count} messages are already there.", f"已有 {count} 封邮件。"))
        known = int(seen.get("last") or 0)
        reading = Reading(seen={"validity": validity, "last": max(known, last)})
        if last <= known:
            return reading
        status, answer = box.uid("SEARCH", "UID", f"{known + 1}:*")
        uids = sorted(uid for uid in map(int, (answer[0] or b"").split()) if uid > known) if status == "OK" else []
        if len(uids) > _AT_ONCE:
            uids = uids[:_AT_ONCE]
            reading.seen["last"] = uids[-1]
        for uid, mail in _fetched(box, uids):
            _take(event, reading, validity, uid, mail)
    return reading


def newest(event: dict[str, Any], now: float) -> Reading:
    if "service" in event:
        from . import service

        return service.newest_mail(event, now)
    reading = Reading()
    with opened(_account(event)) as box:
        validity, _last, count = _select(box, event)
        if not count:
            reading.note = ("The folder has no messages yet.", "该文件夹中还没有邮件。")
            return reading
        for uid, mail in reversed(_fetched(box, list(range(max(1, count - _NEWEST + 1), count + 1)), by_uid=False)):
            _take(event, reading, validity, uid, mail)
    del reading.items[5:], reading.passed_over[5:]
    return reading


__all__ = ["check", "folder_code", "folder_name", "folders", "newest", "opened", "sender_fits", "why_not"]
