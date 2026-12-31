"""Messages for a chat that wait until its platform can be reached.

:func:`deliver` sends a message now. What certainly did not reach the platform
(no connection was made, or the platform refused it for sending too fast) is
kept, one file each, and sent again in its order; a later message for the same
chat waits behind it. The Worker sends what waits (:func:`serve`): when a
message is kept, when an adapter says its platform answers again
(``Channel.connected``), and after a growing pause until then. The files are
read again by the next Worker, so a restart loses nothing.

A failure that sending again cannot mend, a request whose fate is unknown (it
may have arrived) and a message older than :data:`MAX_AGE_SECONDS` are final:
the App is told (:func:`report_failure`) and the account's status keeps the
last one until a message goes out.

``<state>/channels/<channel>/accounts/<account_id>/outbox/<kept at>-<chat>.message``
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from openprogram.host._platform import changes
from openprogram.interfaces.channels.delivery import _transport
from openprogram.interfaces.channels.delivery._transport import SendResult

_log = logging.getLogger(__name__)

#: A message that waited longer is reported instead of sent.
MAX_AGE_SECONDS = 24 * 3600.0
#: Pause before what waits is tried again, doubling up to the second value.
RETRY_FIRST_SECONDS = 5.0
RETRY_MAX_SECONDS = 60.0
RESYNC_SECONDS = 300.0
POLL_SECONDS = 30.0
#: Signalled when something was kept or a platform answers again.
TOPIC = "channels.outbox"

_SUFFIX = ".message"
#: Written after each kept message, under a fixed name file events can watch:
#: a scheduled task's own process keeps messages the Worker sends.
_NEWEST = "newest"
_UNDELIVERED = "undelivered.json"
_CONTINUED = "\n... (continued ↓)"


@dataclass(frozen=True)
class Message:
    """What one chat is to receive: text, in pieces, or a file."""

    channel: str
    account_id: str
    target: str
    thread_id: str = ""
    texts: tuple[str, ...] = ()
    #: The placeholder message the first text takes the place of.
    replaces: str = ""
    path: str = ""
    name: str = ""
    kept_at: float = 0.0

    @property
    def chat(self) -> str:
        return hashlib.sha256(f"{self.target}\0{self.thread_id}".encode("utf-8")).hexdigest()[:16]


def deliver(channel: str, account_id: str, target: str, text: str,
            thread_id: Optional[str] = None, *, replaces: str = "") -> SendResult:
    """Send ``text``, or keep it until the platform can be reached (``ok`` and ``kept``).

    ``replaces`` is the id of a placeholder message to edit into the text. One
    message holds only so much: the rest follows in new ones. A placeholder
    that cannot be edited is left and the whole text is sent.
    """
    if not text:
        return SendResult.fail("bad_target", "empty text")
    return _deliver(Message(channel, account_id, target, thread_id or "", texts=(text,), replaces=replaces))


def deliver_file(channel: str, account_id: str, target: str, path: str, name: str,
                 thread_id: Optional[str] = None) -> SendResult:
    """Send the file ``path``, shown as ``name``, or keep that for later."""
    return _deliver(Message(channel, account_id, target, thread_id or "", path=path, name=name))


#: One per chat, so a message does not pass one that is still being tried.
_sending: defaultdict[tuple[str, str, str], threading.Lock] = defaultdict(threading.Lock)


def _deliver(message: Message) -> SendResult:
    with _sending[(message.channel, message.account_id, message.chat)]:
        if _waits_for(message) and _keep(message):
            return SendResult(ok=True, kept=True)
        result, rest = _send(message)
        if rest is not None and _keep(rest):
            _log.info("[%s:%s] message kept until it can be sent: %s",
                      message.channel, message.account_id, result.error_kind)
            return SendResult(ok=True, kept=True)
    _note(message.channel, message.account_id, result)
    return result


def _send(message: Message) -> tuple[SendResult, Optional[Message]]:
    """Send ``message`` once: the result, and what of it can be sent again."""
    where = (message.channel, message.account_id, message.target)
    options = {"thread_id": message.thread_id} if message.thread_id else {}
    if message.path:
        def upload() -> SendResult:
            with named_copy(message.path, message.name) as path:
                return _transport.post_file(*where, path, **options)
        result = _attempt(upload)
        return result, message if _not_received(result) else None
    texts = list(message.texts)
    result = SendResult.success(message.replaces)
    if message.replaces:
        head, tail = _transport.split_for_edit(message.channel, texts[0], _CONTINUED)
        result = _attempt(lambda: _transport.patch_message(*where, message.replaces, head))
        if result.connect_failed:
            return result, message
        if result.ok:
            texts[:1] = [tail] if tail else []
        else:
            _log.warning("[%s:%s] placeholder edit failed (%s); sending the reply as a new message",
                         message.channel, message.account_id, result.error_kind)
    for position, text in enumerate(texts):
        result = _attempt(lambda text=text: _transport.post_message(*where, text, **options))
        if not result.ok:
            rest = result.unsent or ((text,) if _not_received(result) else ())
            return result, (replace(message, texts=(*rest, *texts[position + 1:]), replaces="")
                            if rest else None)
    return result, None


def _attempt(send: Callable[[], SendResult]) -> SendResult:
    try:
        return send()
    except Exception as exc:  # noqa: BLE001 - a send that raises is a failed send
        return SendResult.fail("unknown", f"{type(exc).__name__}: {exc}")


def _not_received(result: SendResult) -> bool:
    return not result.ok and (result.connect_failed or result.error_kind == "rate_limit")


@contextlib.contextmanager
def named_copy(path: str, name: str) -> Iterator[str]:
    """``path``, or a temporary copy called ``name`` for a file the conversation
    keeps under its hash, so the chat shows the file's own name."""
    from openprogram.state.store.record.files import is_stored_name
    if not is_stored_name(os.path.basename(path)) or not os.path.isfile(path):
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="openprogram-send-", ignore_cleanup_errors=True) as folder:
        copy = os.path.join(folder, re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name).strip(" .") or os.path.basename(path))
        shutil.copyfile(path, copy)
        yield copy


# -- Files -----------------------------------------------------------------


def _folder(channel: str, account_id: str) -> Path:
    from openprogram.interfaces.channels.accounts import account_meta_path
    return account_meta_path(channel, account_id).parent / "outbox"


def _entries(channel: str, account_id: str) -> list[Path]:
    try:
        return sorted(_folder(channel, account_id).glob(f"*{_SUFFIX}"))
    except (OSError, ValueError):
        return []


def _waits_for(message: Message) -> bool:
    return any(path.name.endswith(f"-{message.chat}{_SUFFIX}")
               for path in _entries(message.channel, message.account_id))


def _keep(message: Message) -> bool:
    """Save ``message``; False when it could not be, or its account is gone."""
    from openprogram.interfaces.channels import accounts
    from openprogram.state.files.private import _atomic_write
    try:
        if accounts.get(message.channel, message.account_id) is None:
            return False
        folder = _folder(message.channel, message.account_id)
        _write(folder / f"{time.time_ns():020d}-{message.chat}{_SUFFIX}",
               replace(message, kept_at=message.kept_at or time.time()))
        _atomic_write(folder / _NEWEST, lambda handle: handle.write(str(time.time_ns()).encode()))
    except Exception:  # noqa: BLE001 - the caller reports the failed send
        _log.warning("[%s:%s] message not kept", message.channel, message.account_id, exc_info=True)
        return False
    changes.signal(TOPIC)
    _status_changed(message.channel, message.account_id)
    return True


def _write(path: Path, message: Message) -> None:
    from openprogram.state.files.private import _atomic_write
    payload = json.dumps(asdict(message), ensure_ascii=False).encode("utf-8")
    _atomic_write(path, lambda handle: handle.write(payload))


def _read(path: Path) -> Message:
    data = json.loads(path.read_text(encoding="utf-8"))
    return Message(**{**data, "texts": tuple(data["texts"])})


def _status_changed(channel: str, account_id: str) -> None:
    changes.signal("channels", f"{channel}:{account_id}")


# -- The Worker's side -----------------------------------------------------


def serve(stop: threading.Event) -> threading.Thread:
    """Send what waits, for every account, until ``stop`` is set."""
    thread = threading.Thread(target=_serve, args=(stop,), name="channel-outbox", daemon=True)
    thread.start()
    return thread


def _serve(stop: threading.Event) -> None:
    from openprogram.state.paths import get_state_dir

    changes.watch(get_state_dir() / "channels", TOPIC, recursive=True, names={_NEWEST})
    pause = RETRY_FIRST_SECONDS
    with changes.listen(TOPIC) as listener:
        while not stop.is_set():
            try:
                left = send_waiting(stop)
            except Exception:  # noqa: BLE001 - what waits is tried again
                _log.exception("waiting channel messages not sent")
                left = True
            due = time.time() + pause if left else None
            changed = changes.wait_for(listener, resync=RESYNC_SECONDS, poll=POLL_SECONDS, due=due)
            pause = min(pause * 2, RETRY_MAX_SECONDS) if left and not changed else RETRY_FIRST_SECONDS


def send_waiting(stop: threading.Event) -> bool:
    """One try for everything that waits; whether something still does."""
    from openprogram.interfaces.channels import accounts
    return any([_send_waiting(account.channel, account.account_id, stop)
                for account in accounts.list_all_accounts()])


def _send_waiting(channel: str, account_id: str, stop: threading.Event) -> bool:
    from openprogram.interfaces.channels import _heartbeats, accounts

    entries = _entries(channel, account_id)
    if not entries:
        return False
    # A bot that is turned off or signed out sends nothing; its messages wait for it.
    sends = accounts.is_enabled(channel, account_id) and _heartbeats.get_stop(channel, account_id) is None
    oldest = time.time() - MAX_AGE_SECONDS
    blocked: set[str] = set()
    failed: dict[str, tuple[Message, SendResult]] = {}
    left = False
    for path in entries:
        try:
            message = _read(path)
        except (OSError, ValueError, KeyError, TypeError):
            if path.exists():
                _log.warning("[%s:%s] unreadable waiting message %s dropped",
                             channel, account_id, path.name, exc_info=True)
                path.unlink(missing_ok=True)
            continue
        if message.kept_at < oldest:
            result, rest = SendResult.fail("expired", "waited longer than a day"), None
        elif not sends or message.chat in blocked or stop.is_set():
            left = True
            continue
        else:
            result, rest = _send(message)
        if rest is not None:
            if rest != message:
                _write(path, rest)
            left = True
            blocked.add(message.chat)
            sends = not result.connect_failed
            continue
        path.unlink(missing_ok=True)
        _note(channel, account_id, result)
        if not result.ok:
            failed.setdefault(result.error_kind, (message, result))
        _status_changed(channel, account_id)
    for message, result in failed.values():
        report_failure(channel, account_id, message.target, result)
    return left


# -- What the App is told --------------------------------------------------


def report_failure(channel: str, account_id: str, target: str, result: SendResult) -> None:
    """Show in the App that a message for ``target`` will not arrive."""
    from openprogram.runtime.conversation.bound_reply import failure_frame
    from openprogram.runtime.events import emit_ws_frame
    _log.warning("[%s:%s] message not delivered: %s: %s", channel, account_id,
                 result.error_kind, result.error_detail)
    emit_ws_frame(failure_frame(
        session_id=_session_of(channel, account_id, target), assistant_msg_id="",
        channel=channel, account_id=account_id,
        error_kind=result.error_kind, error_detail=result.error_detail))


def _session_of(channel: str, account_id: str, target: str) -> str:
    from openprogram.runtime.agent_registry import session_aliases
    try:
        return next((str(row["session_id"]) for row in session_aliases.list_all()
                     if (row.get("channel"), row.get("account_id"), (row.get("peer") or {}).get("id"))
                     == (channel, account_id, target)), "")
    except Exception:  # noqa: BLE001 - the notice goes out without its conversation
        _log.debug("conversation of a failed delivery not found", exc_info=True)
        return ""


def _note(channel: str, account_id: str, result: SendResult) -> None:
    """Keep the last failure for the account's status until a message goes out."""
    from openprogram.interfaces.channels import accounts
    from openprogram.state.files.private import _atomic_write
    try:
        path = _folder(channel, account_id) / _UNDELIVERED
        if result.ok:
            if not path.exists():
                return
            path.unlink(missing_ok=True)
        else:
            if accounts.get(channel, account_id) is None:
                return
            payload = json.dumps({"error_kind": result.error_kind, "at": time.time()}).encode("utf-8")
            _atomic_write(path, lambda handle: handle.write(payload))
    except Exception:  # noqa: BLE001 - only the status lacks it
        _log.debug("[%s:%s] delivery state not saved", channel, account_id, exc_info=True)
        return
    _status_changed(channel, account_id)


def state(channel: str, account_id: str) -> dict[str, Any]:
    """How many messages wait, and the last one that did not arrive."""
    undelivered = None
    with contextlib.suppress(OSError, ValueError):
        undelivered = json.loads((_folder(channel, account_id) / _UNDELIVERED).read_text(encoding="utf-8"))
    return {"waiting": len(_entries(channel, account_id)), "undelivered": undelivered}
