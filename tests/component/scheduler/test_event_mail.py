"""New mail read with IMAP, from a server in this process."""
from __future__ import annotations

from email.message import EmailMessage
import re
import socketserver
import threading

import pytest

from openprogram.runtime.scheduler import event_sources as sources
from openprogram.runtime.scheduler.event_sources import SourceError, mail


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Session)
        self.messages: list[tuple[int, bytes]] = []
        self.validity, self.said = "7", []
        self.password = "right"


class _Session(socketserver.StreamRequestHandler):
    def say(self, line: str) -> None:
        self.wfile.write(line.encode() + b"\r\n")

    def _messages(self, numbers: str, by_uid: bool):
        first, _, last = numbers.partition(":")
        for at, (uid, raw) in enumerate(self.server.messages, 1):
            number = uid if by_uid else at
            if "," in numbers or not last:
                wanted = str(number) in numbers.split(",")
            else:  # n:* always has the last message, as RFC 3501 says
                wanted = number >= int(first) or (last == "*" and at == len(self.server.messages))
            if wanted:
                yield at, uid, raw

    def handle(self) -> None:
        self.say("* OK [CAPABILITY IMAP4REV1 ID] ready")
        for raw in self.rfile:
            line = raw.decode().strip()
            self.server.said.append(line)
            tag, _, rest = line.partition(" ")
            word = rest.split(" ", 1)[0].upper()
            if word == "CAPABILITY":
                self.say("* CAPABILITY IMAP4REV1 ID")
            elif word == "LOGIN" and self.server.password not in rest:
                self.say(f"{tag} NO [AUTHENTICATIONFAILED] wrong")
                continue
            elif word == "LIST":
                self.say('* LIST (\\HasNoChildren) "/" "&XfJT0ZAB-"')
                self.say('* LIST (\\Noselect) "/" "[Gmail]"')
                self.say('* LIST () "/" INBOX')
            elif word == "EXAMINE":
                if "missing" in rest:
                    self.say(f"{tag} NO no such folder")
                    continue
                self.say(f"* {len(self.server.messages)} EXISTS")
                self.say(f"* OK [UIDVALIDITY {self.server.validity}] valid")
                self.say(f"* OK [UIDNEXT {max((uid for uid, _raw in self.server.messages), default=0) + 1}] next")
            elif rest.upper().startswith("UID SEARCH"):
                found = [str(uid) for _at, uid, _raw in self._messages(rest.split()[-1], True)]
                self.say("* SEARCH " + " ".join(found))
            elif "FETCH" in rest.upper():
                numbers = re.search(r"FETCH (\S+)", rest)[1]
                for at, uid, message in self._messages(numbers, rest.upper().startswith("UID")):
                    self.wfile.write(f"* {at} FETCH (UID {uid} INTERNALDATE \"06-Jan-2026 10:00:00 +0000\" BODY[]<0> {{{len(message)}}}\r\n".encode() + message + b")\r\n")
            elif word == "LOGOUT":
                self.say("* BYE")
                self.say(f"{tag} OK bye")
                return
            self.say(f"{tag} OK done")


def _mail(subject: str, sender: str, body: str = "Hello", **more) -> bytes:
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = subject, sender, "me@example.com"
    message["Date"] = "Mon, 05 Jan 2026 09:00:00 +0000"
    message.set_content(body)
    if more.get("html"):
        message.add_alternative(more["html"], subtype="html")
    if more.get("file"):
        message.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename=more["file"])
    return message.as_bytes()


@pytest.fixture
def box(monkeypatch):
    server = _Server()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    port = server.server_address[1]
    monkeypatch.setattr(mail, "_PLAIN_PORTS", (port,))
    account = {"id": "a", "kind": "mail", "host": "127.0.0.1", "port": port, "user": "me", "secret": "right"}
    monkeypatch.setattr("openprogram.state.event_accounts.with_secret", lambda account_id: account if account_id == "a" else None)
    yield server, account
    server.shutdown()
    server.server_close()


def test_only_mail_after_the_baseline_that_fits(box):
    server, _account = box
    server.messages = [(4, _mail("Old", "a@example.com"))]
    event = sources.normalized({"kind": "mail", "account": "a", "from": "boss", "contains": "发票, invoice"})
    first = mail.check(event, None, 0)
    assert not first.items and "1 messages" in first.note[0]
    assert not mail.check(event, first.seen, 0).items
    server.messages += [(5, _mail("你好，发票", "Boss <boss@example.com>", file="账单.pdf")), (9, _mail("Invoice", "spam@example.com")),
                        (10, _mail("Lunch", "boss@example.com"))]
    second = mail.check(event, first.seen, 0)
    [item] = second.items
    assert item.title == "你好，发票 — Boss <boss@example.com>" and "Attachments: 账单.pdf" in item.text
    assert item.at == 1767693600  # when the server took it, whatever date the sender wrote
    assert [why for _title, why, _zh in second.passed_over] == ["the sender does not fit boss", "the text does not have 发票, invoice"]
    assert second.seen == {"validity": "7", "last": 10} and not mail.check(event, second.seen, 0).items
    # Nothing is changed in the mailbox, and the program names itself, as NetEase's servers require.
    said = "\n".join(server.said)
    assert "EXAMINE" in said and "SELECT" not in said and "BODY.PEEK" in said and "ID (" in said and "STORE" not in said


def test_a_rebuilt_mailbox_is_a_new_baseline(box):
    server, _account = box
    server.messages = [(1, _mail("a", "a@example.com"))]
    event = {"kind": "mail", "account": "a"}
    first = mail.check(event, None, 0)
    server.validity, server.messages = "8", [(50, _mail("a", "a@example.com"))]
    assert not mail.check(event, first.seen, 0).items


def test_many_messages_are_taken_in_parts(box, monkeypatch):
    server, _account = box
    monkeypatch.setattr(mail, "_AT_ONCE", 2)
    event = {"kind": "mail", "account": "a"}
    first = mail.check(event, None, 0)
    server.messages = [(uid, _mail(f"m{uid}", "a@example.com")) for uid in range(1, 6)]
    counts, seen = [], first.seen
    for _ in range(4):
        reading = mail.check(event, seen, 0)
        counts.append(len(reading.items))
        seen = reading.seen
    assert counts == [2, 2, 1, 0]


def test_the_newest_and_the_folders(box):
    server, account = box
    server.messages = [(1, _mail("first", "a@example.com")),
                       (2, _mail("second", "a@example.com", body=" ", html="<style>x</style><p>Rich <b>text</b></p>"))]
    assert [item.title for item in mail.newest({"kind": "mail", "account": "a"}, 0).items] == [
        "second — a@example.com", "first — a@example.com"]
    assert mail.folders(account) == ["INBOX", "已发送"]
    assert mail.folder_code("已发送") == "&XfJT0ZAB-"


def test_what_goes_wrong_is_said(box):
    server, account = box
    with pytest.raises(SourceError, match="no folder missing"):
        mail.check({"kind": "mail", "account": "a", "mail_folder": "missing"}, None, 0)
    with pytest.raises(SourceError, match="was removed"):
        mail.check({"kind": "mail", "account": "gone"}, None, 0)
    server.password = "other"
    with pytest.raises(SourceError, match="app password.*AUTHENTICATIONFAILED"):
        mail.check({"kind": "mail", "account": "a"}, None, 0)
    server.shutdown()
    server.server_close()
    with pytest.raises(SourceError, match="could not be reached"):
        mail.check({"kind": "mail", "account": "a"}, None, 0)


def test_an_account_and_its_secret(tmp_path, monkeypatch):
    from openprogram.state import event_accounts

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    added = event_accounts.add({"kind": "mail", "user": "me@gmail.com", "secret": "abcd efgh ijkl mnop"})
    assert (added["host"], added["port"]) == ("imap.gmail.com", 993) and "secret" not in added
    assert event_accounts.with_secret(added["id"])["secret"] == "abcdefghijklmnop"
    assert event_accounts.update(added["id"], {"name": "Private"})["host"] == "imap.gmail.com"
    # A kept password is not sent to a server it was not entered for.
    with pytest.raises(event_accounts.AccountError, match="another one"):
        event_accounts.update(added["id"], {"host": "imap.evil.example"})
    assert event_accounts.update(added["id"], {"host": "imap.new.example", "secret": "n"})["host"] == "imap.new.example"
    calendar = event_accounts.add({"kind": "calendar", "secret": "webcal://calendar.example.com/private-x/basic.ics"})
    assert calendar["host"] == "calendar.example.com" and "private-x" not in str(calendar)
    for fields, wrong in (({"kind": "mail", "user": "me@outlook.com", "secret": "x"}, "takes no password"),
                          ({"kind": "mail", "user": "me@own.example", "secret": "x"}, "server is required"),
                          ({"kind": "repository", "host": "http://git.example.com", "secret": "x"}, "https only"),
                          ({"kind": "calendar", "secret": "calendar"}, "must begin with")):
        with pytest.raises(event_accounts.AccountError, match=wrong) as refused:
            event_accounts.add(fields)
        assert re.search("[一-鿿]", refused.value.zh)


@pytest.mark.parametrize("sender, fits", [
    (b"Boss <boss@corp.com>", True),
    (b"BOSS@Corp.com", True),
    (b'"boss@corp.com" <x@evil.example>', False),
    (b"boss@corp.com <x@evil.example>", False),
    (b"=?utf-8?q?boss=40corp=2Ecom=2C?= <x@evil.example>", False),
    (b"boss@corp.com, x@evil.example", False),
    (b"boss@corp.com.evil.example", False),
    (b"", False),
])
@pytest.mark.parametrize("wanted", ["boss@corp.com", "@corp.com", "nobody, @corp.com"])
def test_a_filter_with_an_address_is_compared_with_the_real_one(sender, fits, wanted):
    found = mail._parsed(b"From: " + sender + b"\r\nSubject: from boss@corp.com\r\n\r\nHello")
    wrong = mail.why_not({"from": wanted}, found["from"], found["addresses"], found["subject"], found["body"])
    assert (wrong is None) is fits
