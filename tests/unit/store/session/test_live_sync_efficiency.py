"""Focused unit tests for adaptive hot polling, idle reconcile cadence, and no-op commit skipping."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

from openprogram.host._platform import file_events
from openprogram.state.store.session.external_import import bring, feed, live
from openprogram.state.store.session.external_import.model import CLAUDE_CODE


def test_adaptive_hot_polling_tiers_and_reset_on_change(tmp_path: Path) -> None:
    target = tmp_path / "chat.jsonl"
    target.write_text('{"a": 1}\n', encoding="utf-8")
    follower = live.Follower(
        claude_homes=[tmp_path / "c"],
        claude_app=tmp_path / "ca",
        dsh_home=tmp_path / "dsh",
        codex_home=tmp_path / "codex",
        antigravity_homes=[],
        cursor_homes=[],
        hermes_homes=[],
    )
    follower._remember_hot(target)
    now = time.monotonic()

    # Freshly touched (<= 60s): poll at 1.0s
    assert follower.hot_interval(now) == live.HOT_SECONDS
    # Warm (60s < age <= 180s): taper to 5.0s
    follower._hot_touched_at[target] = now - 90.0
    assert follower.hot_interval(now) == live.HOT_WARM_SECONDS
    # Cool (180s < age <= 600s): taper to 15.0s
    follower._hot_touched_at[target] = now - 240.0
    assert follower.hot_interval(now) == live.HOT_COOL_SECONDS
    # Open conversation forces fast 1.0s polling even if file mtime is older
    follower._open[(CLAUDE_CODE, "s1")] = {"state": "thinking"}
    assert follower.hot_interval(now) == live.HOT_SECONDS
    follower._open.clear()
    assert follower.hot_interval(now) == live.HOT_COOL_SECONDS

    # Detecting a write resets the interval immediately back to 1.0s
    target.write_text('{"a": 1}\n{"a": 2}\n', encoding="utf-8")
    changed = follower.hot_changed()
    assert str(target) in changed
    assert follower.hot_interval() == live.HOT_SECONDS


def test_feed_reconcile_cadence_follows_file_events_state(tmp_path: Path, monkeypatch) -> None:
    follower = live.Follower(
        claude_homes=[tmp_path / "c"],
        claude_app=tmp_path / "ca",
        dsh_home=tmp_path / "dsh",
        codex_home=tmp_path / "codex",
        antigravity_homes=[],
        cursor_homes=[],
        hermes_homes=[],
    )
    f = feed.Feed(follower)

    assert live.RECONCILE_SECONDS == 300.0
    monkeypatch.setattr(file_events, "running", lambda: True)
    assert f._reconcile_seconds() == 300.0

    monkeypatch.setattr(file_events, "running", lambda: False)
    assert f._reconcile_seconds() == 60.0

    monkeypatch.setattr(live, "RECONCILE_SECONDS", 0.0)
    assert f._reconcile_seconds() == 0.0


def test_feed_tell_opened_resets_tapered_look_at(tmp_path: Path) -> None:
    follower = live.Follower(
        claude_homes=[tmp_path / "c"],
        claude_app=tmp_path / "ca",
        dsh_home=tmp_path / "dsh",
        codex_home=tmp_path / "codex",
        antigravity_homes=[],
        cursor_homes=[],
        hermes_homes=[],
    )
    f = feed.Feed(follower)
    f._look_at = time.monotonic() + 15.0
    f.tell(opened=["s-open"])
    assert f._look_at == 0.0


def test_answer_only_checks_sync_enabled_on_config_change_or_interval(monkeypatch) -> None:
    checks: list[float] = []
    tells: list[tuple[list[str], int]] = []

    monkeypatch.setattr(live, "sync_enabled", lambda: (checks.append(1.0) or True))

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        answer_fut: asyncio.Future = loop.create_future()

        class FakeSource:
            usable = True

            def next(self, written, opened, asked):
                return answer_fut

            def tell(self, opened, asked):
                tells.append((list(opened), asked))
                told_ev.set()
                return True

            def end(self):
                pass

        told_ev = asyncio.Event()
        asked = live._Asked()
        telling = live._Telling(lambda _s: None, lambda: None)
        stopped = asyncio.create_task(asyncio.Event().wait())
        task = asyncio.create_task(live._answer(FakeSource(), None, asked, telling, stopped))
        for _ in range(3):
            await asyncio.sleep(0)

        # Engine turn wakeups should tell the source without re-reading sync_enabled().
        asked.turned()
        await told_ev.wait()
        assert checks == []
        assert len(tells) == 1

        # Config change wakeup MUST re-read sync_enabled().
        told_ev.clear()
        asked.config_changed()
        await told_ev.wait()
        assert len(checks) == 1

        answer_fut.set_result({"activity": {}})
        res = await task
        assert res == {"activity": {}}
        stopped.cancel()

    asyncio.run(scenario())


def test_bringing_note_skips_noop_commit_when_only_imported_at_would_change() -> None:
    puts: list[tuple] = []

    class FakeWriter:
        def put(self, space, key, value):
            puts.append((space, key, dict(value)))

    entry = {
        "session_id": "s1",
        "path": "/tmp/a.jsonl",
        "title": "Hello",
        "last_message_at": 100.0,
        "file_stamp": [1, 2],
        "imported_at": 50.0,
    }
    item = SimpleNamespace(agent=CLAUDE_CODE, id="src1", updated_at=100.0)
    news = SimpleNamespace(path="/tmp/a.jsonl", title="Hello", waiting=False, more=False)
    conv = SimpleNamespace(session_id="s1")

    bringing = bring._Bringing(None, conv, FakeWriter(), item, news, entry, running=False)
    bringing.note([1, 2], False, write_if_same=False)
    assert puts == []

    # Changing a bookmark field (e.g. title or file_stamp) MUST write.
    bringing.note([1, 3], False, write_if_same=False)
    assert len(puts) == 1
    assert puts[0][2]["file_stamp"] == [1, 3]
