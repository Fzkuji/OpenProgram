"""An entry of a calendar that is about to begin.

The calendar is read from its iCalendar address, or through a connected
calendar service, every ten minutes; between two reads the entries already
read are compared with the clock. So an entry added less than ten minutes
before it begins can be found late. One that began while the computer was
off or asleep starts nothing and is listed with that reason. Without a
connection the entries read within the last day still count, and the task
shows why the calendar could not be read.
"""
from __future__ import annotations

from dataclasses import asdict
import datetime as dt
from typing import Any

from . import Item, Reading, SourceError, cut, fits, one_line
from ._ical import Entry, entries

_READ_EVERY_S = 600.0
#: How long the entries of an earlier read stand in for one that fails.
_STANDS_IN_S = 86400.0
#: How far ahead entries are read: the longest notice there is, and a day.
_AHEAD_S = 2 * 86400.0
#: Entries that began this long ago are still of interest: the task may have waited for the tick.
_LATE_S = 90.0
_KEEP = 400
_MOST = 500
_NOTES = 2000


def _address(event: dict[str, Any]) -> str:
    from openprogram.state import event_accounts

    account = event_accounts.with_secret(event["account"])
    if account is None or account.get("kind") != "calendar":
        raise SourceError("The calendar of this task was removed. Choose another one.", "此任务使用的日历已被移除，请另选一个。")
    return str(account["secret"])


def read_address(address: str, after: float, until: float) -> list[Entry]:
    """The entries of the calendar at an address."""
    from .page import decoded, fetch

    kind, body, _final = fetch(address, accept="text/calendar, text/plain;q=0.5")
    try:
        return entries(decoded(kind, body).lstrip("﻿"), after, until)
    except ValueError as exc:
        raise SourceError("The address does not lead to a calendar. Use the calendar's iCalendar (.ics) address.",
                          "该地址不是日历。请使用日历的 iCalendar（.ics）地址。") from exc


def _read(event: dict[str, Any], after: float, until: float) -> list[Entry]:
    if "service" in event:
        from . import service

        return service.calendar_entries(event, after, until)
    return read_address(_address(event), after, until)


def _key(entry: dict[str, Any]) -> str:
    return f"{entry['uid']}@{int(entry['begins'])}"


def _clock(seconds: float) -> str:
    return dt.datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M")


def _item(entry: dict[str, Any]) -> Item:
    when = _clock(entry["begins"])[:10] + " (all day)" if entry["all_day"] else f"{_clock(entry['begins'])} to {_clock(entry['ends'])}"
    lines = [f"Calendar entry: {entry['title'] or '(no title)'}", f"When: {when} (local time)"]
    lines += [f"{name}: {one_line(entry[field], 300)}" for name, field in
              (("Where", "place"), ("Organizer", "organizer")) if entry[field]]
    notes = f"\n\n{cut(entry['notes'], _NOTES)}" if entry["notes"] else ""
    return Item(key=_key(entry), title=one_line(f"{entry['title'] or '(no title)'} — {_clock(entry['begins'])}"),
                at=entry["begins"], text="\n".join(lines) + notes)


def _wrong(event: dict[str, Any], entry: dict[str, Any]) -> tuple[str, str] | None:
    if entry["all_day"] and not event.get("all_day"):
        return "it lasts all day", "这是全天日程"
    if not fits(event.get("contains") or "", f"{entry['title']}\n{entry['place']}\n{entry['notes']}"):
        return f"it does not have {event['contains']}", f"其中没有 {event['contains']}"
    return None


def check(event: dict[str, Any], seen: Any, now: float) -> Reading:
    kept = dict(seen) if isinstance(seen, dict) else {}
    read = float(kept.get("read") or now)
    tried = float(kept.get("tried") or kept.get("read") or 0)
    note = ("", "")
    asked = not kept or now - tried >= _READ_EVERY_S or now < tried
    if asked:
        kept["tried"] = now
        try:
            # From the last read on, so an entry that began meanwhile is listed too.
            found = _read(event, max(min(read, now) - _LATE_S, now - 86400), now + _AHEAD_S)
        except SourceError as exc:
            if not seen or not 0 <= now - read < _STANDS_IN_S:
                raise
            kept["problem"] = [exc.en, exc.zh]
        else:
            kept["coming"] = [{**asdict(entry), "notes": cut(entry.notes, _NOTES)} for entry in found[:_MOST]]
            kept["read"] = now
            kept.pop("problem", None)
            if not seen:
                note = (f"{len(found)} entries in the next two days.", f"未来两天有 {len(found)} 条日程。")
    done = list(kept.get("done") or [])
    known = set(done)
    problem = kept.get("problem")
    reading = Reading(note=note, asked=asked, problem=(problem[0], problem[1]) if problem else None)
    for entry in kept.get("coming") or []:
        key = _key(entry)
        if key in known or now < entry["begins"] - event["minutes_before"] * 60:
            continue
        if not seen and entry["begins"] <= now:  # it had begun before the task was there
            done.append(key)
            continue
        done.append(key)
        title = _item(entry).title
        wrong = _wrong(event, entry)
        if wrong:
            reading.passed_over.append((title, *wrong))
        elif now > entry["begins"] + _LATE_S:
            reading.passed_over.append((title, "it began before this check could be made", "它在本次检查之前已经开始"))
        else:
            reading.items.append(_item(entry))
    reading.seen = {**kept, "done": done[-_KEEP:]}
    return reading


def newest(event: dict[str, Any], now: float) -> Reading:
    reading = Reading()
    found = _read(event, now, now + 14 * 86400)
    for entry in map(asdict, found):
        wrong = _wrong(event, entry)
        if wrong is None and len(reading.items) < 5:
            reading.items.append(_item(entry))
        elif wrong and len(reading.passed_over) < 5:
            reading.passed_over.append((_item(entry).title, *wrong))
    if not found:
        reading.note = ("The calendar has no entries in the next two weeks.", "该日历未来两周没有日程。")
    return reading


__all__ = ["check", "newest", "read_address"]
