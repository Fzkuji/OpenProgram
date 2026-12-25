"""The entries of an iCalendar file, and when a calendar entry starts a task."""
from __future__ import annotations

import datetime as dt

import pytest

from openprogram.runtime.scheduler.event_sources import SourceError, _ical, calendars

BERLIN = """BEGIN:VTIMEZONE
TZID:W. Europe Standard Time
BEGIN:STANDARD
DTSTART:16010101T030000
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:16010101T020000
TZOFFSETFROM:+0100
TZOFFSETTO:+0200
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3
END:DAYLIGHT
END:VTIMEZONE
"""


def _calendar(*events: str) -> str:
    body = "".join(f"BEGIN:VEVENT\n{event.strip()}\nEND:VEVENT\n" for event in events)
    return f"BEGIN:VCALENDAR\nVERSION:2.0\n{BERLIN}{body}END:VCALENDAR\n".replace("\n", "\r\n")


def _utc(*parts: int) -> float:
    return dt.datetime(*parts, tzinfo=dt.timezone.utc).timestamp()


def _begins(text: str, after: float, until: float) -> list[str]:
    return [dt.datetime.fromtimestamp(entry.begins, dt.timezone.utc).strftime("%m-%d %H:%M")
            for entry in _ical.entries(text, after, until)]


def test_a_weekly_entry_follows_the_zone_the_file_describes():
    text = _calendar("UID:a\nDTSTART;TZID=W. Europe Standard Time:20260105T090000\nDURATION:PT30M\n"
                     "RRULE:FREQ=WEEKLY;BYDAY=MO,WE\nSUMMARY:Stand-up")
    # Summer time begins on 29 March 2026: the same nine o'clock is an hour earlier in UTC.
    assert _begins(text, _utc(2026, 3, 25), _utc(2026, 4, 1, 23)) == ["03-25 08:00", "03-30 07:00", "04-01 07:00"]
    entry = _ical.entries(text, _utc(2026, 3, 25), _utc(2026, 3, 26))[0]
    assert entry.ends - entry.begins == 1800 and entry.title == "Stand-up"


@pytest.mark.parametrize("rule, expected", [
    ("FREQ=MONTHLY;BYDAY=-1FR", ["01-30 10:00", "02-27 10:00", "03-27 10:00"]),
    ("FREQ=MONTHLY;BYMONTHDAY=31", ["01-31 10:00", "03-31 10:00"]),
    ("FREQ=DAILY;INTERVAL=30;COUNT=3", ["01-02 10:00", "02-01 10:00", "03-03 10:00"]),
    ("FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=1", ["02-02 10:00", "03-02 10:00"]),
    ("FREQ=WEEKLY;UNTIL=20260116T100000Z", ["01-02 10:00", "01-09 10:00", "01-16 10:00"]),
    ("FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=-1", ["02-28 10:00"]),
])
def test_repeating_rules(rule, expected):
    text = _calendar(f"UID:a\nDTSTART:20260102T100000Z\nRRULE:{rule}\nSUMMARY:x")
    found = _begins(text, _utc(2026, 1, 1), _utc(2026, 3, 31, 23))
    assert [when for when in found if when != "01-02 10:00" or when in expected] == expected


def test_an_old_daily_entry_is_found_without_walking_through_every_day():
    text = _calendar("UID:a\nDTSTART:19990101T100000Z\nRRULE:FREQ=DAILY\nSUMMARY:x")
    assert _begins(text, _utc(2026, 5, 1), _utc(2026, 5, 2, 23)) == ["05-01 10:00", "05-02 10:00"]


def test_exceptions_moved_cancelled_and_additional_occurrences():
    text = _calendar(
        "UID:a\nDTSTART:20260105T100000Z\nRRULE:FREQ=DAILY\nEXDATE:20260106T100000Z\nRDATE:20260107T180000Z\nSUMMARY:Daily",
        "UID:a\nRECURRENCE-ID:20260107T100000Z\nDTSTART:20260107T150000Z\nSUMMARY:Daily\\, moved",
        "UID:b\nSTATUS:CANCELLED\nDTSTART:20260105T120000Z\nSUMMARY:Off",
    )
    found = _ical.entries(text, _utc(2026, 1, 5), _utc(2026, 1, 7, 23))
    assert [(dt.datetime.fromtimestamp(entry.begins, dt.timezone.utc).strftime("%d %H"), entry.title) for entry in found] == [
        ("05 10", "Daily"), ("07 15", "Daily, moved"), ("07 18", "Daily")]


def test_folded_lines_and_quoted_parameters():
    text = _calendar('UID:a\nDTSTART:20260105T100000Z\nORGANIZER;CN="Smith; Ann":mailto:a@example.com\nSUMMARY:Long\n  title\nDESCRIPTION:one\\ntwo')
    entry = _ical.entries(text, _utc(2026, 1, 5), _utc(2026, 1, 6))[0]
    assert (entry.title, entry.notes, entry.organizer) == ("Long title", "one\ntwo", "Smith; Ann")


def test_a_page_is_no_calendar():
    with pytest.raises(ValueError):
        _ical.entries("<html>sign in</html>", 0, 1)


NOW = _utc(2026, 1, 5, 9, 0)
EVENT = {"kind": "calendar", "account": "c", "minutes_before": 10}


@pytest.fixture
def calendar(monkeypatch):
    reads = []

    def read(event, after, until):
        reads.append((after, until))
        return _ical.entries(calendar_text["text"], after, until)

    calendar_text = {"text": _calendar("UID:a\nDTSTART:20260105T100000Z\nDTEND:20260105T110000Z\nSUMMARY:Review\nLOCATION:Room 2",
                                       "UID:d\nDTSTART;VALUE=DATE:20260106\nSUMMARY:Holiday")}
    monkeypatch.setattr(calendars, "_read", read)
    return calendar_text, reads


def test_an_entry_starts_the_task_once_its_notice_is_reached(calendar):
    _text, reads = calendar
    first = calendars.check(EVENT, None, NOW)
    assert not first.items and first.note[0]
    before = calendars.check(EVENT, first.seen, NOW + 49 * 60)
    assert not before.items
    now = calendars.check(EVENT, before.seen, NOW + 50 * 60)
    assert [item.title.split(" — ")[0] for item in now.items] == ["Review"] and "Room 2" in now.items[0].text
    assert not calendars.check(EVENT, now.seen, NOW + 51 * 60).items
    assert len(reads) == 2  # the first look, and one more than ten minutes later


def test_an_entry_that_began_while_the_computer_was_off_is_listed_and_starts_nothing(calendar):
    first = calendars.check(EVENT, None, NOW)
    late = calendars.check(EVENT, first.seen, NOW + 3 * 3600)
    assert not late.items and [row[1] for row in late.passed_over] == ["it began before this check could be made"]


def test_without_a_connection_the_entries_already_read_still_count(calendar, monkeypatch):
    first = calendars.check(EVENT, None, NOW)
    tried = []

    def offline(event, after, until):
        tried.append(after)
        raise SourceError("No connection.", "无法连接。")

    monkeypatch.setattr(calendars, "_read", offline)
    now = calendars.check(EVENT, first.seen, NOW + 50 * 60)
    assert [item.title.split(" — ")[0] for item in now.items] == ["Review"]
    assert now.problem == ("No connection.", "无法连接。") and now.asked
    soon = calendars.check(EVENT, now.seen, NOW + 51 * 60)
    assert not soon.items and soon.problem and not soon.asked and len(tried) == 1
    with pytest.raises(SourceError):  # what was read a day ago says nothing of today
        calendars.check(EVENT, now.seen, NOW + 25 * 3600)


def test_between_two_reads_nothing_is_written_anew(calendar):
    first = calendars.check(EVENT, None, NOW)
    assert calendars.check(EVENT, first.seen, NOW + 60).seen == first.seen


def test_lines_somebody_wrote_to_do_harm_are_left_out_quickly():
    import time

    began = time.perf_counter()
    text = _calendar("UID:x\nDTSTART;X=" + "," * 60 + '"\nDTSTART:20260105T100000Z\nSUMMARY:Review',
                     "UID:x\nRECURRENCE-ID:never\nDTSTART:20260105T120000Z\nSUMMARY:Moved")
    assert "Review" in [entry.title for entry in _ical.entries(text, NOW, NOW + 86400)]
    assert time.perf_counter() - began < 1


def test_rules_made_to_take_long_share_a_limit(monkeypatch):
    monkeypatch.setattr(_ical, "_ALL_STEPS", 200)
    never = "DTSTART:19700105T100000Z\nRRULE:FREQ=DAILY;COUNT=999999;BYMONTH=2;BYMONTHDAY=30\nSUMMARY:never"
    text = _calendar("UID:r\nDTSTART:20260104T100000Z\nRRULE:FREQ=DAILY\nSUMMARY:Review",
                     *(f"UID:{number}\n{never}" for number in range(50)), "UID:a\nDTSTART:20260105T100000Z\nSUMMARY:Lunch")
    steps = []
    real = _ical._of_step
    monkeypatch.setattr(_ical, "_of_step", lambda *args: steps.append(1) or real(*args))
    assert {entry.title for entry in _ical.entries(text, NOW, NOW + 86400)} == {"Review", "Lunch"} and len(steps) <= 200


def test_all_day_entries_only_when_asked_for(calendar):
    midnight = dt.datetime(2026, 1, 6).astimezone().timestamp()
    first = calendars.check(EVENT, None, midnight - 3600)
    assert "it lasts all day" in [row[1] for row in calendars.check(EVENT, first.seen, midnight - 60).passed_over]
    asked = {**EVENT, "all_day": True}
    first = calendars.check(asked, None, midnight - 3600)
    assert [item.title for item in calendars.check(asked, first.seen, midnight - 60).items][0].startswith("Holiday")


def test_an_address_that_gives_a_page_is_refused_with_the_reason(monkeypatch):
    from openprogram.runtime.scheduler.event_sources import page

    monkeypatch.setattr(page, "fetch", lambda url, accept: ("text/html", b"<html>Sign in</html>", url))
    with pytest.raises(SourceError, match="iCalendar"):
        calendars.read_address("https://example.com/x.ics", 0, 1)
