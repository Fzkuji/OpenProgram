"""What the event log keeps of an event."""
from __future__ import annotations

import json

from openprogram.runtime.events import event_log
from openprogram.runtime.events.bus import make_event


def test_text_that_is_not_valid_unicode_is_kept(tmp_path, monkeypatch):
    log = tmp_path / "events.jsonl"
    monkeypatch.setattr(event_log, "_event_log_path", lambda _event: log)
    text = "a file named \udcff, 文件"

    event_log._write_event_sync(make_event("tool.after", "tool", {"result_text": text}))

    assert json.loads(log.read_text(encoding="utf-8"))["payload"]["result_text"] == text
