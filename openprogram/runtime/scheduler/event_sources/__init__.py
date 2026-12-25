"""What a task started by events looks at: one module for each kind of event.

``mail``
    new mail in a mailbox (IMAP) or in a connected mail service;
``chat``
    a message in a connected chat channel, pushed by the channel;
``calendar``
    an entry about to begin, from a calendar's address or a connected service;
``folder``
    a new file in a folder;
``page``
    a web page whose text changed;
``repository``
    issues, pull requests, comments, releases, commits and failed runs of a
    GitHub or GitLab repository;
``service``
    new entries in what a tool of a connected service (MCP) answers.

A module has two functions. ``check(event, seen, now)`` compares with
``seen``, what the previous check left (``None`` for the first one, which
finds nothing new), and gives a :class:`Reading`. ``newest(event, now)``
gives what is there now, for the test in the form and for a run by hand.
Neither starts anything nor keeps anything: :mod:`..event_tasks` does.

What a source reads is written by other people. It reaches a run only as an
event's text, which is data (``worker.event_note``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import importlib
import json
import os
from typing import Any

#: How often each kind is checked when the task does not say (cron). A chat
#: message is pushed, so nothing is checked for it. A calendar and a folder
#: are looked at every minute: neither look asks a server each time.
DEFAULT_CRON: dict[str, str | None] = {
    "mail": "*/5 * * * *",
    "chat": None,
    "calendar": "* * * * *",
    "folder": "* * * * *",
    "page": "*/30 * * * *",
    "repository": "*/5 * * * *",
    "service": "*/10 * * * *",
}
KINDS = tuple(DEFAULT_CRON)

#: Runs one task may start in an hour, when it does not say.
DEFAULT_MOST_RUNS = 12
MOST_RUNS_LIMIT = 60
REPOSITORY_EVENTS = ("issue", "pull_request", "comment", "release", "push", "failed_run")

_TEXT = 300
_FIELDS: dict[str, frozenset[str]] = {
    "mail": frozenset({"account", "service", "mail_folder", "from", "subject", "contains"}),
    "chat": frozenset({"channel", "account", "chat", "from", "contains"}),
    "calendar": frozenset({"account", "service", "minutes_before", "contains", "all_day"}),
    "folder": frozenset({"path", "pattern", "subfolders", "task_files"}),
    "page": frozenset({"url", "contains"}),
    "repository": frozenset({"repository", "events", "account", "branch", "contains"}),
    "service": frozenset({"service", "contains"}),
}


class SourceError(Exception):
    """A check that could not be done, said to the user in English and in Chinese."""

    def __init__(self, en: str, zh: str) -> None:
        super().__init__(en)
        self.en, self.zh = en, zh


class EventError(ValueError):
    """A field of an event the user has to correct, said in English and in Chinese."""

    def __init__(self, en: str, zh: str) -> None:
        super().__init__(en)
        self.en, self.zh = en, zh


@dataclass(frozen=True)
class Item:
    """One thing that happened."""

    key: str
    title: str
    text: str
    #: When it happened; an event of long ago starts nothing. ``None`` when the source cannot tell.
    at: float | None = None
    #: The same key can happen again (a page that changes back): it is compared with what waits, not with the past.
    again: bool = False
    #: Who did it, where the source says so.
    by: str = ""


@dataclass
class Reading:
    """What one look found."""

    #: What the next check is compared with.
    seen: Any = None
    items: list[Item] = field(default_factory=list)
    #: What was new and did not fit the filter: (title, why in English, why in Chinese).
    passed_over: list[tuple[str, str, str]] = field(default_factory=list)
    #: A remark for the user, in English and Chinese.
    note: tuple[str, str] = ("", "")
    #: What was known could not be compared with, so what is there now became the baseline; ``note`` says why.
    begun_again: bool = False
    #: The source could not be asked, and the look went on with what it knew: why, in English and Chinese.
    problem: tuple[str, str] | None = None
    #: Whether this look asked the source. One that did not says nothing new about ``problem``.
    asked: bool = True


def _line(event: dict[str, Any], name: str, limit: int = _TEXT) -> str:
    value = event.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"event.{name} must be text")
    value = value.strip()
    if len(value) > limit or any(ord(char) < 32 for char in value):
        raise ValueError(f"event.{name} must be one line of at most {limit} characters")
    return value


def _service(event: dict[str, Any]) -> dict[str, Any] | None:
    value = event.get("service")
    if value in (None, "", {}):
        return None
    if not isinstance(value, dict) or set(value) - {"server", "tool", "arguments"}:
        raise ValueError("event.service has server, tool and arguments")
    server, tool = _line(value, "server"), _line(value, "tool")
    arguments = value.get("arguments") or {}
    if not server or not tool:
        raise ValueError("event.service needs a connected server and one of its tools")
    if not isinstance(arguments, dict) or len(json.dumps(arguments, ensure_ascii=False)) > 8000:
        raise ValueError("event.service.arguments must be an object of at most 8000 characters")
    return {"server": server, "tool": tool, "arguments": arguments}


def normalized(event: Any) -> dict[str, Any]:
    """The event a task waits for, checked and without empty fields. ``ValueError`` says what is wrong."""
    if not isinstance(event, dict):
        raise ValueError("event must be an object with a kind")
    kind = str(event.get("kind") or "").strip().lower()
    if kind not in _FIELDS:
        raise ValueError(f"event.kind must be one of {', '.join(KINDS)}")
    unknown = set(event) - _FIELDS[kind] - {"kind", "most_runs"}
    if unknown:
        raise ValueError(f"an event of kind {kind} has no field {sorted(unknown)[0]!r}")
    out: dict[str, Any] = {"kind": kind}
    for name in sorted(_FIELDS[kind] - {"service", "minutes_before", "all_day", "subfolders", "task_files", "events"}):
        value = _line(event, name, 2000 if name in ("path", "url") else _TEXT)
        if value:
            out[name] = value
    if "service" in _FIELDS[kind]:
        service = _service(event)
        if service:
            out["service"] = service
    if kind in ("mail", "calendar") and ("account" in out) == ("service" in out):
        raise EventError(f"an event of kind {kind} needs an account or a connected service", "请选择一个账号或已连接的服务")
    if kind == "service" and "service" not in out:
        raise EventError("an event of kind service needs service.server and service.tool", "请选择已连接的服务和其中的工具")
    if kind == "calendar":
        try:
            minutes = int(event.get("minutes_before") if event.get("minutes_before") is not None else 10)
        except (TypeError, ValueError):
            minutes = -1
        if not 0 <= minutes <= 1440:
            raise EventError("event.minutes_before must be a number from 0 to 1440", "提前的分钟数应为 0 到 1440 之间的数字")
        out["minutes_before"] = minutes
        if event.get("all_day"):
            out["all_day"] = True
    if kind == "folder":
        # The Explorer's "Copy as path" puts the path in quotation marks.
        path = os.path.expanduser((out.get("path") or "").strip('"'))
        if not path or not os.path.isabs(path):
            raise EventError("event.path must be the full path of a folder", "请填写文件夹的完整路径")
        out["path"] = os.path.normpath(path)
        for name in ("subfolders", "task_files"):
            if event.get(name):
                out[name] = True
    if kind == "page":
        from urllib.parse import urlsplit

        url = out.get("url") or ""
        if url and "://" not in url:
            url = "https://" + url
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise EventError("event.url must be the address of a web page", "请填写网页地址")
        out["url"] = url
    if kind == "repository":
        from . import repository

        out["repository"] = repository.normalized(out.get("repository") or "")
        events = event.get("events") or ["issue", "pull_request"]
        if isinstance(events, str):
            events = [part.strip() for part in events.split(",") if part.strip()]
        if not isinstance(events, (list, tuple)) or not events or set(events) - set(REPOSITORY_EVENTS):
            raise ValueError(f"event.events must be some of {', '.join(REPOSITORY_EVENTS)}")
        out["events"] = [name for name in REPOSITORY_EVENTS if name in events]
    if event.get("most_runs") not in (None, ""):
        try:
            most = int(event["most_runs"])
        except (TypeError, ValueError):
            most = 0
        if not 1 <= most <= MOST_RUNS_LIMIT:
            raise EventError(f"event.most_runs must be a number from 1 to {MOST_RUNS_LIMIT}", f"每小时运行次数应为 1 到 {MOST_RUNS_LIMIT} 之间的数字")
        out["most_runs"] = most
    return out


def looked_at(event: dict[str, Any]) -> str:
    """The part of an event that says where to look, as text: when it changes, the first check is made anew.

    The words of a filter are not in it: what came before stays known."""
    return json.dumps({key: value for key, value in event.items()
                       if key not in ("most_runs", "from", "subject", "contains", "minutes_before", "all_day", "pattern", "task_files")},
                      sort_keys=True, ensure_ascii=False)


def told(event: dict[str, Any], zh: bool = False) -> str:
    """What a task waits for, in a few words: the schedule column of the command line and the agent's tool."""
    kind = event.get("kind")
    service = event.get("service") or {}
    names = {
        "mail": ("new mail arrives", "收到新邮件"),
        "chat": ("a chat message arrives", "收到聊天消息"),
        "calendar": (f"a calendar entry begins in {event.get('minutes_before')} minutes", f"日程开始前 {event.get('minutes_before')} 分钟"),
        "folder": (f"a file appears in {event.get('path')}", f"{event.get('path')} 中出现新文件"),
        "page": (f"{event.get('url')} changes", f"{event.get('url')} 发生变化"),
        "repository": (f"something new in {event.get('repository')}", f"{event.get('repository')} 有新动态"),
        "service": (f"{service.get('server')} has something new", f"{service.get('server')} 有新内容"),
    }
    said = names.get(str(kind), ("something happens", "事件发生"))[1 if zh else 0]
    filters = [str(event[name]) for name in ("from", "subject", "contains", "pattern") if event.get(name)]
    return said + (f" ({' / '.join(filters)})" if filters else "")


def words(value: str) -> list[str]:
    """The alternatives of a filter: ``"invoice, receipt"`` fits either."""
    return [part.strip().casefold() for part in str(value or "").replace("，", ",").split(",") if part.strip()]


def fits(value: str, text: str) -> bool:
    """Whether ``text`` has one of the words of a filter; an empty filter fits all."""
    wanted = words(value)
    folded = str(text or "").casefold()
    return not wanted or any(word in folded for word in wanted)


def writable(text: Any) -> str:
    """``text`` as a file and a command's environment can hold it: no NUL, no half of a character pair.

    A file name of Linux that is not UTF-8 and the JSON of a server can have the latter."""
    return str(text or "").replace("\0", "").encode("utf-8", "replace").decode("utf-8")


def one_line(text: Any, limit: int = 160) -> str:
    line = " ".join(writable(text).split())
    return line if len(line) <= limit else line[:limit - 1] + "…"


def cut(text: str, limit: int) -> str:
    text = writable(text)
    return text if len(text) <= limit else text[:limit].rstrip() + "\n… (shortened)"


def _module(event: dict[str, Any]) -> Any:
    names = {"calendar": "calendars"}
    kind = event["kind"]
    return importlib.import_module(f"{__name__}.{names.get(kind, kind)}")


def refuse_denied(event: dict[str, Any], session_id: str, now: float) -> None:
    """Refuse to look with a tool that a deny rule of the task's conversation, its project or the settings names.

    A look has no approval to ask for, so this is asked before each one, whatever the permission mode;
    :class:`SourceError` names the rule."""
    if event.get("service"):
        from . import service

        service.refuse_denied(event, session_id, now)


def check(event: dict[str, Any], seen: Any, now: float) -> Reading:
    """What is new since ``seen``."""
    return _module(event).check(event, seen, now)


def newest(event: dict[str, Any], now: float) -> Reading:
    """What is there now, newest first, whether or not it was seen before."""
    return _module(event).newest(event, now)


__all__ = ["DEFAULT_CRON", "DEFAULT_MOST_RUNS", "KINDS", "MOST_RUNS_LIMIT", "REPOSITORY_EVENTS", "EventError", "Item", "Reading",
           "SourceError", "check", "cut", "fits", "looked_at", "newest", "normalized", "one_line", "refuse_denied", "told", "words", "writable"]
