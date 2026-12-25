"""New entries in what a tool of a connected service (MCP server) answers.

This is how a mailbox or calendar whose maker takes no password is read
(Gmail, Outlook, Google Calendar), and any other service that has a tool
listing things. Only a tool that reads is called: one that says so
(``readOnlyHint``), or whose name says so and that does not deny it. The
servers are the ones OpenProgram is connected to; no sign-in is asked for
here.

A deny rule for the tool holds here as it does for a call of an agent
(:func:`refuse_denied`), in every permission mode.

An argument may hold ``{now}``, ``{now+24h}`` or ``{today}``, which become
the time of the call.
"""
from __future__ import annotations

import asyncio
import datetime as dt
from email.utils import getaddresses
import hashlib
import json
import re
from typing import Any

from . import Item, Reading, SourceError, cut, fits, one_line, writable

_LIMIT_S = 60.0
_KEEP = 1000
_TEXT = 3000
_NEWEST = 50
_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_READS = frozenset({"get", "list", "search", "read", "find", "fetch", "query", "recent", "upcoming"})
_CHANGES = frozenset({"create", "send", "delete", "update", "remove", "add", "set", "write", "move", "mark", "reply", "edit"})
_FITTING = {"mail": re.compile(r"(?i)mail|message|thread|inbox"), "calendar": re.compile(r"(?i)event|calendar|agenda|meeting")}
_IDS = ("id", "messageid", "message_id", "threadid", "thread_id", "eventid", "event_id", "uid", "ical_uid", "key",
        "url", "html_url", "web_url", "permalink", "link", "ts", "number")
_TITLES = ("subject", "title", "summary", "name", "text", "snippet", "body", "description", "preview")
_SENDERS = ("from", "sender", "author", "user", "username", "organizer", "creator")
_STARTS = ("start", "starttime", "start_time", "begin", "begins", "startdatetime", "start_date", "startdate")
_ENDS = ("end", "endtime", "end_time", "enddatetime", "end_date", "enddate")
_TIME = re.compile(r"\{(now|today)(?:([+-])(\d{1,4})([mhd]))?\}")


def reads(tool: dict[str, Any]) -> bool:
    """Whether a tool only reads, by its own statement or its name."""
    hints = tool.get("annotations") or {}
    said = hints.get("readOnlyHint")
    if said is not None:
        return bool(said)
    words = {word.lower() for word in _WORDS.findall(str(tool.get("name") or ""))}
    return not hints.get("destructiveHint") and bool(words & _READS) and not words & _CHANGES


def _suggested(tool: dict[str, Any], kind: str) -> dict[str, Any]:
    """Arguments to begin with: a span of time for a calendar, the inbox for mail."""
    schema = tool.get("inputSchema") or {}
    out: dict[str, Any] = {}
    for name, about in (schema.get("properties") or {}).items():
        plain = name.replace("_", "").lower()
        if not isinstance(about, dict):
            continue
        if kind == "calendar" and plain in ("timemin", "starttime", "startdate", "startdatetime", "start", "from", "after"):
            out[name] = "{now}"
        elif kind == "calendar" and plain in ("timemax", "endtime", "enddate", "enddatetime", "end", "to", "before"):
            out[name] = "{now+48h}"
        elif kind == "mail" and plain in ("query", "q", "search") and about.get("type") in (None, "string"):
            out[name] = "in:inbox newer_than:2d"
        elif "default" in about and name in (schema.get("required") or []):
            out[name] = about["default"]
    return out


def services(kind: str = "service") -> list[dict[str, Any]]:
    """The connected servers with the tools a task can ask, the fitting ones first."""
    from openprogram.models.gateway.mcp import port

    out = []
    for server in port.hub_servers():
        tools = [{"name": str(tool.get("name")), "title": str(tool.get("title") or tool.get("name")),
                  "about": one_line(tool.get("description"), 200),
                  "fits": bool(kind in _FITTING and _FITTING[kind].search(str(tool.get("name")))),
                  "arguments": _suggested(tool, kind)}
                 for tool in server["tools"] if reads(tool)]
        if tools:
            tools.sort(key=lambda tool: not tool["fits"])
            out.append({"name": server["name"], "title": server["title"] or server["name"], "tools": tools})
    return sorted(out, key=lambda server: not server["tools"][0]["fits"])


def _filled(value: Any, now: float) -> Any:
    if isinstance(value, dict):
        return {key: _filled(held, now) for key, held in value.items()}
    if isinstance(value, list):
        return [_filled(held, now) for held in value]
    if not isinstance(value, str):
        return value

    def moment(match: re.Match[str]) -> str:
        at = dt.datetime.fromtimestamp(now).astimezone()
        if match[1] == "today":
            at = at.replace(hour=0, minute=0, second=0)
        if match[2]:
            away = dt.timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[match[4]]: int(match[3])})
            at = at + away if match[2] == "+" else at - away
        return at.date().isoformat() if match[1] == "today" else at.replace(microsecond=0).isoformat()

    return _TIME.sub(moment, value)


def tool_call(event: Any, now: float | None = None) -> tuple[str, dict[str, Any]] | None:
    """The call a look makes, under the name agents and permission rules know the tool by.

    ``event`` may be one that nobody checked yet: the argument of a tool call."""
    from openprogram.models.gateway.mcp import port

    chosen = event.get("service") if isinstance(event, dict) else None
    if not isinstance(chosen, dict) or not chosen.get("server") or not chosen.get("tool"):
        return None
    arguments = chosen.get("arguments")
    arguments = arguments if isinstance(arguments, dict) else {}
    return (port.tool_name(str(chosen["server"]).strip(), str(chosen["tool"]).strip()),
            arguments if now is None else _filled(arguments, now))


def refuse_denied(event: dict[str, Any], session_id: str, now: float) -> None:
    """Raise :class:`SourceError` when a deny rule names the tool of ``event``."""
    from openprogram.runtime.permissions.policy import match_rule
    from openprogram.runtime.permissions.rule import load_merged_rules, rule_origin

    call = tool_call(event, now)
    if call is None:
        return
    try:
        verdict, rule = match_rule(load_merged_rules(session_id), *call, session_id=session_id)
        where = rule_origin(session_id, rule, "deny") if verdict == "deny" else ""
    except Exception as exc:  # noqa: BLE001 - rules that cannot be read allow nothing
        raise SourceError(f"The permission rules could not be read: {one_line(exc, 200)}", f"无法读取权限规则：{one_line(exc, 200)}") from exc
    if verdict == "deny":
        where_zh = {"this conversation": "此对话", "this project": "此项目"}.get(where, "全局设置")
        raise SourceError(f"The deny rule {rule} of {where} forbids {call[0]}, so it is not called.",
                          f"{where_zh}中的拒绝规则 {rule} 禁止使用 {call[0]}，因此不会调用它。")


def _asked(event: dict[str, Any], now: float) -> Any:
    """What the tool answers: its structured content, or its text read as JSON when it is that."""
    from openprogram.models.gateway.mcp import port

    chosen = event["service"]
    server = next((row for row in port.hub_servers() if row["name"] == chosen["server"]), None)
    if server is None:
        raise SourceError(f"The service {chosen['server']} is not connected. Look at it on the MCP page.",
                          f"服务 {chosen['server']} 未连接。请在 MCP 页面查看。")
    tool = next((row for row in server["tools"] if row.get("name") == chosen["tool"]), None)
    if tool is None:
        raise SourceError(f"{chosen['server']} has no tool {chosen['tool']}.", f"{chosen['server']} 没有工具 {chosen['tool']}。")
    if not reads(tool):
        raise SourceError(f"{chosen['tool']} can change something, so it is not called by a check. Choose a tool that only reads.",
                          f"{chosen['tool']} 可能会更改内容，因此检查时不会调用它。请选择只读取内容的工具。")

    async def call() -> dict[str, Any]:
        return await asyncio.wait_for(port.call_tool(chosen["server"], chosen["tool"],
                                                     _filled(chosen["arguments"], now)), _LIMIT_S)

    try:
        answer = asyncio.run(call())
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise SourceError(f"{chosen['server']} did not answer in time.", f"{chosen['server']} 没有及时响应。") from exc
    except Exception as exc:  # noqa: BLE001 - a server's failures have no common type
        said = one_line(exc, 200) or type(exc).__name__
        raise SourceError(f"{chosen['server']} could not be asked: {said}", f"无法查询 {chosen['server']}：{said}") from exc
    text = "\n".join(str(part.get("text") or "") for part in answer.get("content") or [] if isinstance(part, dict))
    if answer.get("isError"):
        raise SourceError(f"{chosen['tool']} refused: {one_line(text, 200)}", f"{chosen['tool']} 返回错误：{one_line(text, 200)}")
    if answer.get("structuredContent") is not None:
        return answer["structuredContent"]
    try:
        return json.loads(text)
    except ValueError:
        return text


def _listed(answer: Any) -> list[dict[str, Any]] | None:
    """The list of entries in an answer: the longest one of objects, at most three levels down."""
    best: list[dict[str, Any]] | None = None

    def look(value: Any, level: int) -> None:
        nonlocal best
        if isinstance(value, list):
            rows = [row for row in value if isinstance(row, dict)]
            if len(rows) == len(value) and (best is None or len(rows) > len(best)):
                best = rows
            return
        if isinstance(value, dict) and level < 3:
            for held in value.values():
                look(held, level + 1)

    look(answer, 0)
    return best


def _field(row: dict[str, Any], names: tuple[str, ...]) -> str:
    plain = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        value = plain.get(name)
        if isinstance(value, dict):
            value = next((value[key] for key in ("dateTime", "date", "email", "name", "displayName", "address", "login", "id")
                          if value.get(key)), None)
        if value not in (None, "", [], {}):
            return str(value)
    return ""


def _key(row: dict[str, Any]) -> str:
    return writable(_field(row, _IDS)) or _digest(json.dumps(row, sort_keys=True, default=str))


def _written(row: dict[str, Any]) -> str:
    return cut(json.dumps(row, ensure_ascii=False, indent=1, default=str), _TEXT)


def _title(row: dict[str, Any]) -> str:
    who = _field(row, _SENDERS)
    return one_line((_field(row, _TITLES) or _key(row)) + (f" — {who}" if who else ""))


def _addresses(value: Any) -> list[str]:
    """The mail addresses in the sender of an entry, never one that stands in its name."""
    if isinstance(value, list):
        return [address for one in value for address in _addresses(one)]
    if isinstance(value, dict):
        return _addresses(next((value[key] for key in ("emailAddress", "email", "address") if value.get(key)), None))
    return [address for _name, address in getaddresses([value])] if isinstance(value, str) else []


def _wrong(event: dict[str, Any], row: dict[str, Any]) -> tuple[str, str] | None:
    from .mail import why_not

    text = json.dumps(row, ensure_ascii=False, default=str)
    if event["kind"] == "mail":
        plain = {str(key).lower(): value for key, value in row.items()}
        addresses = _addresses(next((plain[name] for name in _SENDERS if plain.get(name)), None))
        return why_not(event, _field(row, _SENDERS) or text, addresses, _field(row, ("subject", "title", "summary")) or text, text)
    return None if fits(event.get("contains") or "", text) else (
        f"it does not have {event['contains']}", f"其中没有 {event['contains']}")


def _sorted(event: dict[str, Any], rows: list[dict[str, Any]], reading: Reading) -> None:
    for row in rows:
        wrong = _wrong(event, row)
        if wrong:
            reading.passed_over.append((_title(row), *wrong))
        else:
            reading.items.append(Item(key=_key(row), title=_title(row), at=None, text=_written(row)))


def check(event: dict[str, Any], seen: Any, now: float) -> Reading:
    answer = _asked(event, now)
    rows = _listed(answer)
    if rows is None:
        if isinstance(seen, dict) and isinstance(seen.get("known"), list):
            return Reading(seen=seen)  # a tool that lists says "none found" in words when there is nothing
        return _text_changed(event, answer, seen, now)
    keys = [_key(row) for row in rows]
    if isinstance(seen, dict) and isinstance(seen.get("lines"), list):
        seen = {"known": []}  # the first list after such words: all of it is new
    if not isinstance(seen, dict) or not isinstance(seen.get("known"), list):
        return Reading(seen={"known": keys[:_KEEP]}, note=(f"{len(rows)} entries are already there.", f"已有 {len(rows)} 个条目。"))
    known = set(seen["known"])
    reading = Reading(seen={"known": list(dict.fromkeys([*keys, *seen["known"]]))[:_KEEP]})
    # Such lists put the newest first; the run reads them in the order they came.
    _sorted(event, [row for row, key in reversed(list(zip(rows, keys))) if key not in known], reading)
    return reading


def _text_changed(event: dict[str, Any], answer: Any, seen: Any, now: float) -> Reading:
    """An answer that is no list: a change of its text is the event."""
    text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False, indent=1, default=str)
    lines = [line.rstrip() for line in writable(text).splitlines() if line.strip()]
    if not isinstance(seen, dict) or not isinstance(seen.get("lines"), list):
        return Reading(seen={"lines": lines[:_KEEP]}, note=("The answer is compared from now on.", "从现在起比较返回的内容。"))
    number = int(seen.get("number") or 0) + 1
    reading = Reading(seen={"lines": lines[:_KEEP], "number": number})
    before = set(seen["lines"])
    new = [line for line in lines[:_KEEP] if line not in before]
    if not new:
        return reading
    title, text = one_line(new[0]), "\n".join(new)
    wrong = _wrong_text(event, text)
    if wrong is None:
        reading.items.append(Item(key=f"{number}:{_digest(text)}", title=title, at=now, text=cut("New lines:\n" + text, _TEXT)))
    else:
        reading.passed_over.append((title, *wrong))
    return reading


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]


def _wrong_text(event: dict[str, Any], text: str) -> tuple[str, str] | None:
    """Why lines of text do not fit. Nothing in them says which one is a sender or a subject,
    so an address the sender must have is not found in them."""
    from .mail import sender_fits

    if not sender_fits(event.get("from") or "", text, []):
        return f"no new line has {event['from']} as its sender", f"新增的行中没有标明发件人为 {event['from']}"
    for name in ("subject", "contains"):
        if not fits(event.get(name) or "", text):
            return f"no new line has {event[name]}", f"新增的行中没有 {event[name]}"
    return None


def newest(event: dict[str, Any], now: float) -> Reading:
    answer = _asked(event, now)
    rows = _listed(answer)
    reading = Reading()
    if rows is None:
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False, indent=1, default=str)
        wrong = _wrong_text(event, text)
        if wrong:
            reading.passed_over.append((one_line(text) or "—", *wrong))
        else:
            reading.items.append(Item(key="now", title=one_line(text) or "—", at=now, text=cut(text, _TEXT)))
        return reading
    if not rows:
        reading.note = ("The service answered with an empty list.", "该服务返回了空列表。")
    _sorted(event, rows[:_NEWEST], reading)
    del reading.items[5:], reading.passed_over[5:]
    return reading


check_mail, newest_mail = check, newest


def _moment(value: str) -> tuple[float, bool] | None:
    try:
        if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
            return dt.datetime.fromisoformat(value).astimezone().timestamp(), True
        if re.fullmatch(r"\d{10}(\d{3})?(\.\d+)?", value):
            number = float(value)
            return (number / 1000 if number > 1e11 else number), False
        found = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (found if found.tzinfo else found.astimezone()).timestamp(), False
    except (ValueError, OverflowError, OSError):
        return None


def calendar_entries(event: dict[str, Any], after: float, until: float) -> list[Any]:
    """The entries a calendar service lists that begin in the span."""
    from ._ical import Entry

    rows = _listed(_asked(event, max(after, dt.datetime.now().timestamp())))
    if rows is None:
        raise SourceError("The tool did not answer with a list of entries. Choose another one.",
                          "该工具没有返回日程列表，请另选一个。")
    out = []
    for row in rows:
        start = _moment(_field(row, _STARTS))
        if start is None or not after <= start[0] <= until or str(row.get("status") or "").lower() == "cancelled":
            continue
        end = _moment(_field(row, _ENDS))
        out.append(Entry(uid=_key(row), begins=start[0], ends=end[0] if end else start[0], all_day=start[1],
                         title=one_line(_field(row, ("summary", "title", "subject", "name")), 200),
                         place=_field(row, ("location", "place", "where")), notes=_field(row, ("description", "notes", "body")),
                         organizer=_field(row, ("organizer", "creator"))))
    if rows and not any(_moment(_field(row, _STARTS)) for row in rows):
        raise SourceError("The entries of this tool have no start time. Choose another one.",
                          "该工具返回的条目没有开始时间，请另选一个。")
    return sorted(out, key=lambda entry: entry.begins)


__all__ = ["calendar_entries", "check", "check_mail", "newest", "newest_mail", "reads", "refuse_denied", "services", "tool_call"]
