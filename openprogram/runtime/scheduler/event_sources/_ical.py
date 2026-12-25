"""The entries of an iCalendar file (RFC 5545) that begin in a span of time.

Read here rather than with a package: a calendar's address is the only
thing in the product that needs it. Times are taken with the zones the file
describes itself (``VTIMEZONE``), since Windows has no zone list and
Outlook writes names of its own; the system's zones are the second choice.
Repeating entries follow ``DAILY``, ``WEEKLY``, ``MONTHLY`` and ``YEARLY``
rules, with their exceptions, additional dates and moved occurrences.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
import datetime as dt
import re
from typing import Any, Iterator

_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
#: Steps one rule is followed; a rule that matches nothing ends here.
_MOST_STEPS = 40_000
#: Steps all rules of one file are followed together, about three seconds of work: a file made to keep a check busy ends here.
_ALL_STEPS = 1_000_000


@dataclass(frozen=True)
class Property:
    value: str
    parameters: dict[str, str]


@dataclass
class _Block:
    name: str
    properties: dict[str, list[Property]] = field(default_factory=dict)
    blocks: list["_Block"] = field(default_factory=list)

    def one(self, name: str) -> Property | None:
        found = self.properties.get(name)
        return found[0] if found else None

    def text(self, name: str) -> str:
        found = self.one(name)
        return re.sub(r"\\([nN,;\\])", lambda match: "\n" if match[1] in "nN" else match[1], found.value).strip() \
            if found else ""


@dataclass(frozen=True)
class Entry:
    """One occurrence: when it begins and ends (seconds since 1970), and what is said about it."""

    uid: str
    begins: float
    ends: float
    all_day: bool
    title: str
    place: str
    notes: str
    organizer: str


def _lines(text: str) -> Iterator[str]:
    held = ""
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in " \t" and held:
            held += line[1:]
            continue
        if held:
            yield held
        held = line
    if held:
        yield held


# Each character fits one way only: anyone who can write into a shared calendar writes these lines.
_LINE = re.compile(r'([A-Za-z0-9-]+)((?:;[^=:;"]+=(?:"[^"]*"|[^;:"])*)*):(.*)\Z', re.S)
_PARAMETER = re.compile(r';([^=:;"]+)=((?:"[^"]*"|[^;:"])*)')


def _parsed(text: str) -> _Block:
    root = _Block("")
    stack = [root]
    for line in _lines(text):
        found = _LINE.match(line)
        if not found:
            continue
        name, value = found[1].upper(), found[3]
        if name == "BEGIN":
            block = _Block(value.strip().upper())
            stack[-1].blocks.append(block)
            stack.append(block)
        elif name == "END":
            if len(stack) > 1:
                stack.pop()
        else:
            parameters = {key.upper(): held.strip('"') for key, held in _PARAMETER.findall(found[2])}
            stack[-1].properties.setdefault(name, []).append(Property(value, parameters))
    return root


def _naive(value: str) -> tuple[dt.datetime, bool, bool]:
    """(date and time as written, whether it is in UTC, whether it is a day)."""
    value = value.strip()
    if len(value) == 8:
        return dt.datetime.strptime(value, "%Y%m%d"), False, True
    utc = value.endswith("Z")
    return dt.datetime.strptime(value.rstrip("Z")[:15], "%Y%m%dT%H%M%S"), utc, False


def _offset(value: str) -> dt.timedelta:
    found = re.fullmatch(r"([+-])(\d{2})(\d{2})(\d{2})?", value.strip())
    if not found:
        return dt.timedelta(0)
    size = dt.timedelta(hours=int(found[2]), minutes=int(found[3]), seconds=int(found[4] or 0))
    return -size if found[1] == "-" else size


def _numbers(rule: dict[str, str], name: str) -> list[int]:
    return [int(part) for part in rule.get(name, "").split(",") if re.fullmatch(r"[+-]?\d+", part.strip())]


def _week_days(rule: dict[str, str]) -> list[tuple[int, int]]:
    """(which one in the month or year, day of the week); 0 for every one."""
    found = (re.fullmatch(r"([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)", part.strip().upper())
             for part in rule.get("BYDAY", "").split(","))
    return [(int(match[1] or 0), _DAYS.index(match[2])) for match in found if match]


def _of_month(year: int, month: int, rule: dict[str, str], start: dt.datetime) -> set[dt.date]:
    last = calendar.monthrange(year, month)[1]
    days, month_days = _week_days(rule), _numbers(rule, "BYMONTHDAY")
    if month_days:
        chosen = {number if number > 0 else last + 1 + number for number in month_days}
        out = {dt.date(year, month, number) for number in chosen if 1 <= number <= last}
        if days:
            out = {day for day in out if any(day.weekday() == week_day for _which, week_day in days)}
        return out
    if not days:
        return {dt.date(year, month, start.day)} if start.day <= last else set()
    out = set()
    for which, week_day in days:
        same = [dt.date(year, month, number) for number in range(1, last + 1)
                if dt.date(year, month, number).weekday() == week_day]
        if which == 0:
            out.update(same)
        elif abs(which) <= len(same):
            out.add(same[which - 1] if which > 0 else same[which])
    return out


def _of_step(rule: dict[str, str], start: dt.datetime, step: int) -> list[dt.date]:
    """The days of the rule's ``step``-th period."""
    frequency = rule.get("FREQ", "").upper()
    months = _numbers(rule, "BYMONTH")
    if frequency == "DAILY":
        day = start.date() + dt.timedelta(days=step)
        fits = (not months or day.month in months) \
            and (not _week_days(rule) or any(day.weekday() == number for _which, number in _week_days(rule))) \
            and (not _numbers(rule, "BYMONTHDAY") or day in _of_month(day.year, day.month, rule, start))
        out = {day} if fits else set()
    elif frequency == "WEEKLY":
        first = _DAYS.index(rule["WKST"].upper()) if rule.get("WKST", "").upper() in _DAYS else 0
        monday = start.date() - dt.timedelta(days=(start.weekday() - first) % 7) + dt.timedelta(weeks=step)
        wanted = [number for _which, number in _week_days(rule)] or [start.weekday()]
        out = {monday + dt.timedelta(days=(number - first) % 7) for number in wanted}
        out = {day for day in out if not months or day.month in months}
    elif frequency == "MONTHLY":
        index = start.year * 12 + start.month - 1 + step
        year, month = index // 12, index % 12 + 1
        out = _of_month(year, month, rule, start) if not months or month in months else set()
    else:
        year = start.year + step
        if not months and not _numbers(rule, "BYMONTHDAY") and any(which for which, _day in _week_days(rule)):
            out = set()  # the n-th such day of the year
            for which, week_day in _week_days(rule):
                days = [day for month in range(1, 13) for day in _of_month(year, month, {"BYDAY": _DAYS[week_day]}, start)]
                days.sort()
                if which and abs(which) <= len(days):
                    out.add(days[which - 1] if which > 0 else days[which])
        else:
            out = {day for month in (months or [start.month]) if 1 <= month <= 12
                   for day in _of_month(year, month, rule, start)}
    days = sorted(out)
    positions = _numbers(rule, "BYSETPOS")
    if positions and days:
        days = sorted({days[at - 1 if at > 0 else at] for at in positions if at and abs(at) <= len(days)})
    return days


def _repeated(start: dt.datetime, rule: dict[str, str], after: dt.datetime, until: dt.datetime,
              left: list[int] | None = None) -> Iterator[dt.datetime]:
    """The times of a rule from ``after`` to ``until``, as written on a clock of its zone."""
    frequency = rule.get("FREQ", "").upper()
    if frequency not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        if after <= start <= until:
            yield start
        return
    every = max(1, next(iter(_numbers(rule, "INTERVAL")), 1))
    count = next(iter(_numbers(rule, "COUNT")), 0)
    step = 0
    if not count and after > start:  # without a count, the periods before the span need no look
        passed = (after - start).days
        periods = {"DAILY": passed, "WEEKLY": passed // 7, "YEARLY": after.year - start.year}.get(
            frequency, (after.year - start.year) * 12 + after.month - start.month)
        step = max(0, periods // every - 1) * every
    found = 0
    for _ in range(_MOST_STEPS):
        if left is not None:
            left[0] -= 1
            if left[0] < 0:
                return
        try:
            days = _of_step(rule, start, step)
        except (ValueError, OverflowError):  # past the last year there is
            return
        for day in days:
            moment = dt.datetime.combine(day, start.time())
            if moment < start:
                continue
            found += 1
            if moment > until or count and found > count:
                return
            if moment >= after:
                yield moment
        step += every
        if frequency == "YEARLY" and start.year + step > until.year + 1:
            return
        if not days and start + dt.timedelta(days=step * {"DAILY": 1, "WEEKLY": 7, "MONTHLY": 28}.get(frequency, 365)) > until:
            return


def _rule(value: str) -> dict[str, str]:
    return {key.strip().upper(): held.strip() for key, _, held in (part.partition("=") for part in value.split(";")) if key}


class _Zones:
    """Turns times as written into seconds since 1970."""

    def __init__(self, root: _Block) -> None:
        self._described = {zone.text("TZID"): [
            block for block in zone.blocks if block.name in ("STANDARD", "DAYLIGHT") and block.one("DTSTART")]
            for calendar_block in root.blocks for zone in calendar_block.blocks if zone.name == "VTIMEZONE"}
        self._onsets: dict[tuple[str, int], list[tuple[dt.datetime, dt.timedelta]]] = {}
        self._default = next((calendar_block.text("X-WR-TIMEZONE") for calendar_block in root.blocks), "")

    def _changes(self, name: str, year: int) -> list[tuple[dt.datetime, dt.timedelta]]:
        """When the zone's offset changes up to the end of ``year``, and to what."""
        if (name, year) not in self._onsets:
            rows: list[tuple[dt.datetime, dt.timedelta]] = []
            for block in self._described.get(name) or []:
                start = _naive(block.one("DTSTART").value)[0]  # type: ignore[union-attr]
                offset = _offset(block.text("TZOFFSETTO"))
                rows.append((start, offset))
                rows += [(_naive(part)[0], offset) for held in block.properties.get("RDATE", [])
                         for part in held.value.split(",")]
                rule = block.one("RRULE")
                if rule:
                    parts = _rule(rule.value)
                    end = dt.datetime(year, 12, 31, 23, 59)
                    if parts.get("UNTIL"):
                        end = min(end, _naive(parts["UNTIL"])[0] + dt.timedelta(days=1))
                    rows += [(moment, offset) for moment in
                             _repeated(start, parts, dt.datetime(max(year - 1, start.year), 1, 1), end)]
            self._onsets[(name, year)] = sorted(rows)
        return self._onsets[(name, year)]

    def seconds(self, moment: dt.datetime, zone: str, utc: bool) -> float:
        if utc:
            return moment.replace(tzinfo=dt.timezone.utc).timestamp()
        zone = zone or self._default
        rows = self._changes(zone, moment.year) if zone in self._described else []
        if rows:
            offset = next((offset for onset, offset in reversed(rows) if onset <= moment), rows[0][1])
            return moment.replace(tzinfo=dt.timezone(offset)).timestamp()
        if zone:
            from zoneinfo import ZoneInfo

            try:
                return moment.replace(tzinfo=ZoneInfo(zone.lstrip("/"))).timestamp()
            except (ValueError, OSError, LookupError):
                pass  # neither the file nor this computer knows the zone: the computer's own time
        return moment.astimezone().timestamp()

    @staticmethod
    def clock(seconds: float) -> dt.datetime:
        """The UTC time at ``seconds``: right to a day in any zone, enough for the ends of a span."""
        return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).replace(tzinfo=None)


def _duration(value: str) -> dt.timedelta:
    found = re.fullmatch(r"[+-]?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value.strip().upper())
    weeks, days, hours, minutes, seconds = (int(part or 0) for part in found.groups()) if found else (0,) * 5
    return dt.timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def _moments(event: _Block, zones: _Zones, start: dt.datetime, zone: str, utc: bool,
             after: float, until: float, left: list[int]) -> Iterator[dt.datetime]:
    """The occurrences of one entry in the span, with a day to spare on either side."""
    day = dt.timedelta(days=1)
    low, high = zones.clock(after) - day, zones.clock(until) + day
    left_out = {_naive(part)[0] if not _naive(part)[1] or utc else zones.seconds(_naive(part)[0], "", True)
                for held in event.properties.get("EXDATE", []) for part in held.value.split(",") if part.strip()}
    rule = event.one("RRULE")
    moments: set[dt.datetime] = set()
    if rule:
        parts = _rule(rule.value)
        if parts.get("UNTIL"):
            ends, in_utc, whole_day = _naive(parts["UNTIL"])
            if whole_day:
                ends += dt.timedelta(hours=23, minutes=59, seconds=59)
            limit = zones.seconds(ends, zone, in_utc)
            moments.update(moment for moment in _repeated(start, parts, low, high, left)
                           if zones.seconds(moment, zone, utc) <= limit)
        else:
            moments.update(_repeated(start, parts, low, high, left))
    elif low <= start <= high:
        moments.add(start)
    for held in event.properties.get("RDATE", []):
        moments.update(_naive(part.partition("/")[0])[0] for part in held.value.split(",") if part.strip())
    for moment in sorted(moments):
        if moment not in left_out and zones.seconds(moment, zone, utc) not in left_out:
            yield moment


def entries(text: str, after: float, until: float) -> list[Entry]:
    """What begins from ``after`` to ``until``, in order. ``ValueError`` when it is no calendar."""
    if "BEGIN:VCALENDAR" not in text[:2000].upper():
        raise ValueError("not an iCalendar file")
    root = _parsed(text)
    zones = _Zones(root)
    events = [block for calendar_block in root.blocks for block in calendar_block.blocks
              if block.name == "VEVENT" and block.one("DTSTART")]
    moved: dict[str, set[float]] = {}
    for event in events:
        again = event.one("RECURRENCE-ID")
        if again:
            try:
                moment, utc, _day = _naive(again.value)
                at = zones.seconds(moment, again.parameters.get("TZID", ""), utc)
            except (ValueError, OverflowError):
                continue
            moved.setdefault(event.text("UID"), set()).add(at)
    out: list[Entry] = []
    left = [_ALL_STEPS]
    for event in events:
        if event.text("STATUS").upper() == "CANCELLED":
            continue
        begin: Any = event.one("DTSTART")
        try:
            start, utc, all_day = _naive(begin.value)
        except ValueError:
            continue
        zone = begin.parameters.get("TZID", "")
        length = dt.timedelta(days=1) if all_day else dt.timedelta(0)
        ending = event.one("DTEND")
        try:
            if ending:
                stop, stop_utc, _day = _naive(ending.value)
                length = dt.timedelta(seconds=zones.seconds(stop, ending.parameters.get("TZID", zone), stop_utc)
                                      - zones.seconds(start, zone, utc))
            elif event.one("DURATION"):
                length = _duration(event.text("DURATION"))
            moments = list(_moments(event, zones, start, zone, utc, after, until, left))
        except (ValueError, OverflowError):
            continue
        own = event.one("RECURRENCE-ID") is not None
        for moment in moments:
            begins = zones.seconds(moment, zone, utc)
            if not after <= begins <= until or not own and begins in moved.get(event.text("UID"), ()):
                continue
            out.append(Entry(
                uid=event.text("UID"), begins=begins, ends=begins + max(0.0, length.total_seconds()), all_day=all_day,
                title=event.text("SUMMARY"), place=event.text("LOCATION"), notes=event.text("DESCRIPTION"),
                organizer=(event.one("ORGANIZER").parameters.get("CN", "")  # type: ignore[union-attr]
                           if event.one("ORGANIZER") else "")))
    return sorted(out, key=lambda entry: entry.begins)


__all__ = ["Entry", "entries"]
