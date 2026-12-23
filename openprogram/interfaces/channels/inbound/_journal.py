"""Messages taken from a chat app and not yet answered for, one file each.

A platform hands a message out once: the poll cursor or the acknowledgement
confirms it. From then until its turn is admitted (the execution store owns
it after that) or it ends without a turn, the message exists only in the
adapter's thread pool, possibly behind a long turn. :meth:`Channel.handle_inbound`
writes it here first and removes it at that point; what a stopped or crashed
worker left is handled again when the adapter starts.

``<state>/channels/<channel>/accounts/<account_id>/inbox/<arrival>-<id>.message``

A file holds the parsed :class:`ChannelMessage`, readable by the owner only,
without the credentials an attachment is fetched with (``headers``): the
adapter adds those again (:meth:`Channel.restored`).
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from openprogram.interfaces.channels.inbound._message import Attachment, ChannelMessage

_log = logging.getLogger(__name__)

#: A message older than this is reported to its chat instead of answered.
MAX_AGE_SECONDS = 24 * 3600.0
#: So is the rest of a longer backlog; the newest messages are kept.
MAX_REPLAYED = 50
#: And one whose handling ended the worker this many times.
MAX_ATTEMPTS = 3

_SUFFIX = ".message"
_lock = threading.Lock()
#: Files whose message this process is handling. A second adapter for the same
#: account (after a new login) must not handle them again.
_held: set[Path] = set()


class LeftForNextStart(Exception):
    """The Worker stops, so a saved message is not begun: a turn admitted now
    would only be refused. Its file stays and the next start handles it."""


@dataclass(frozen=True)
class Entry:
    path: Path
    message: ChannelMessage
    #: Names the message at admission (``client_request_id``), so one that was
    #: admitted just before the worker ended is not run a second time.
    request_id: str
    received_at: float
    attempts: int = 0
    #: An earlier Worker took it: it waited behind what that Worker ran.
    left: bool = False

    def leave(self) -> None:
        """Keep the message for the next start. That it was not begun is no
        attempt that ended the Worker."""
        if self.attempts and self.path.exists():
            try:
                _write(replace(self, attempts=self.attempts - 1))
            except Exception:  # noqa: BLE001 - the message stays; only the count is off
                _log.warning("attempt of %s not taken back", self.path.name, exc_info=True)

    def remove(self) -> None:
        """The message is answered for. Safe to call twice."""
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            _log.warning("could not remove %s", self.path, exc_info=True)
        with _lock:
            _held.discard(self.path)


def _folder(channel: str, account_id: str) -> Path:
    from openprogram.interfaces.channels.accounts import account_dir
    return account_dir(channel, account_id) / "inbox"


def record(channel: str, account_id: str, message: ChannelMessage) -> Entry | None:
    """Save ``message``; None when it could not be, and it is handled anyway."""
    received_at = time.time()
    # A message without a platform id is told apart by its content and time.
    identity = message.message_id or f"{message.ts or time.time_ns()}\0{message.text}"
    digest = hashlib.sha256(
        "\0".join((channel, account_id, message.chat_id, identity)).encode("utf-8")).hexdigest()[:32]
    entry = Entry(
        path=_folder(channel, account_id) / f"{time.time_ns():020d}-{digest}{_SUFFIX}",
        message=message, request_id=f"channel-{digest}", received_at=received_at,
    )
    try:
        _write(entry)
    except Exception:  # noqa: BLE001 - a full disk must not stop the chat
        _log.warning("[%s:%s] inbound message not saved; a restart would lose it",
                     channel, account_id, exc_info=True)
        return None
    with _lock:
        _held.add(entry.path)
    return entry


def _write(entry: Entry) -> None:
    from openprogram.state.files.private import _atomic_write

    message = asdict(entry.message)
    for attachment in message["attachments"]:
        attachment.pop("headers", None)
    payload = json.dumps({
        "version": 1, "request_id": entry.request_id, "received_at": entry.received_at,
        "attempts": entry.attempts, "message": message,
    }, ensure_ascii=False).encode("utf-8")
    _atomic_write(entry.path, lambda handle: handle.write(payload))


def _read(path: Path) -> Entry:
    data = json.loads(path.read_text(encoding="utf-8"))
    values = _known(ChannelMessage, data["message"])
    values["attachments"] = tuple(
        Attachment(**_known(Attachment, item)) for item in values.get("attachments") or ())
    return Entry(
        path=path, message=ChannelMessage(**values), request_id=str(data["request_id"]),
        received_at=float(data["received_at"]), attempts=int(data.get("attempts") or 0))


def _known(kind: type, values: dict) -> dict:
    names = {field.name for field in fields(kind)}
    return {name: value for name, value in values.items() if name in names}


def take_left(channel: str, account_id: str) -> tuple[list[Entry], list[Entry]]:
    """What an earlier worker left, in arrival order: ``(to handle, to report)``."""
    folder = _folder(channel, account_id)
    left: list[Entry] = []
    for path in sorted(folder.glob(f"*{_SUFFIX}")) if folder.is_dir() else ():
        with _lock:
            if path in _held:
                continue
            _held.add(path)
        try:
            left.append(_read(path))
        except (OSError, ValueError, KeyError, TypeError):
            _log.warning("[%s:%s] unreadable inbound message %s dropped",
                         channel, account_id, path.name, exc_info=True)
            path.unlink(missing_ok=True)
            with _lock:
                _held.discard(path)
    oldest = time.time() - MAX_AGE_SECONDS
    newest = {entry.path for entry in left[-MAX_REPLAYED:]}
    again: list[Entry] = []
    given_up: list[Entry] = []
    for entry in left:
        if entry.received_at < oldest or entry.path not in newest or entry.attempts >= MAX_ATTEMPTS:
            given_up.append(entry)
            continue
        counted = replace(entry, attempts=entry.attempts + 1, left=True)
        try:
            _write(counted)
        except Exception:  # noqa: BLE001 - it is handled; only the count is lost
            _log.warning("[%s:%s] attempt not counted", channel, account_id, exc_info=True)
        again.append(counted)
    return again, given_up


def reset_state() -> None:
    """Forget what this process is handling (tests: a restarted worker)."""
    with _lock:
        _held.clear()
