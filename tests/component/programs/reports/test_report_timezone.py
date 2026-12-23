"""Reports know their week on a machine without a time zone database, which Windows is."""
from __future__ import annotations

import sys
import zoneinfo
from datetime import datetime, timedelta, timezone

import pytest

from openprogram.programs._authoring.reports import sources


@pytest.fixture
def no_time_zones(monkeypatch):
    monkeypatch.setitem(sys.modules, "tzdata", None)
    zoneinfo.reset_tzpath(to=[])
    zoneinfo.ZoneInfo.clear_cache()
    with pytest.raises(zoneinfo.ZoneInfoNotFoundError):
        zoneinfo.ZoneInfo("Asia/Shanghai")
    yield
    zoneinfo.reset_tzpath()
    zoneinfo.ZoneInfo.clear_cache()


def test_the_current_week_is_known(no_time_zones, monkeypatch):
    from openprogram.programs._authoring.reports import tool_port
    from openprogram.programs._authoring.reports.evidence_gate import EvidenceGate

    monkeypatch.setattr(EvidenceGate, "_current_owner", lambda self: None)
    assert tool_port.read_conversation() is not None
    before = datetime.now(timezone(timedelta(hours=8))).strftime("%G-W%V")
    gate = EvidenceGate("write the weekly report", "team")
    after = datetime.now(timezone(timedelta(hours=8))).strftime("%G-W%V")
    assert gate.week in {before, after} and gate.explicit_week is None


def test_a_message_is_dated_in_beijing_time(no_time_zones, tmp_path, monkeypatch):
    from openprogram.runtime.context import session_database
    from openprogram.runtime.permissions.authority import owner_authority
    from openprogram.state.store import SessionStore

    db = SessionStore(tmp_path / "sessions")
    db.create_session("weekly", agent_id="main")
    owner = owner_authority("owner/install/" + "a" * 16)
    # 2026-09-06 23:30 and 2026-09-07 00:30 in Beijing: a Sunday and the Monday after it.
    for name, moment in (("sunday", datetime(2026, 9, 6, 15, 30, tzinfo=timezone.utc)),
                         ("monday", datetime(2026, 9, 6, 16, 30, tzinfo=timezone.utc))):
        db.append_message("weekly", {"id": name, "role": "user", "content": f"work done on {name}",
                                     "predecessor": "sunday" if name == "monday" else None,
                                     "timestamp": moment.timestamp(), **owner})
    monkeypatch.setattr(session_database, "default_db", lambda: db)
    [found] = sources.conversation_candidates("2026-W37")
    assert (found["source"], found["source_date"]) == ("conversation:weekly#monday", "2026-09-07")
