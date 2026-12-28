"""Pane video recording: the worker names the file, asks the App and words the result."""
from __future__ import annotations

import pytest

from openprogram.host.resources import desktop_link
from openprogram.programs.applications.browser import video


@pytest.fixture
def app(monkeypatch, tmp_path):
    """A desktop link that records what is asked and answers from a script."""
    sent: list[dict] = []
    replies: list[dict] = []

    def request(command, timeout):
        sent.append(command)
        return replies.pop(0) if replies else {"ok": False, "error": "timeout"}

    monkeypatch.setattr(desktop_link, "request", request)
    monkeypatch.setattr(video, "folder", lambda: tmp_path / "video")
    return sent, replies


def test_the_limit_is_sixty_seconds_and_at_most_six_hundred():
    from openprogram.programs._authoring.helpers import read_duration_limit

    def seconds(value):
        return read_duration_limit(value, default=video.DEFAULT_SECONDS, maximum=video.MAX_SECONDS)

    assert seconds(None) == 60
    assert seconds("90") == 90
    for bad in (0, -1, 601, "soon"):
        with pytest.raises(ValueError):
            seconds(bad)


def test_panes_lists_what_the_window_shows(app):
    sent, replies = app
    replies.append({"ok": True, "panes": [{"id": "t1", "kind": "conversation", "title": "Plan",
                                           "width": 800, "height": 600}]})
    result = video.run("list_panes", {}, "s1")
    assert sent == [{"op": "record_panes", "session_id": "s1"}]
    assert result["ok"] and "- t1: conversation · Plan · 800×600" in result["done"]


def test_start_names_a_file_and_stop_returns_it(app, tmp_path):
    sent, replies = app
    replies.append({"ok": True, "recording": {"pane": "t1", "width": 1600, "height": 1200, "fps": 60}})
    started = video.run("start_video_recording", {"pane": "conversation", "max_duration": 30}, "s1")
    assert started["ok"] and "1600×1200" in started["done"] and "30 seconds" in started["done"]
    command = sent[0]
    assert command["op"] == "record_start" and command["pane"] == "conversation"
    assert command["max_duration"] == 30 and command["session_id"] == "s1"
    path = command["path"]
    assert path.startswith(str(tmp_path / "video")) and path.endswith("-conversation.mp4")

    open(path, "wb").write(b"mp4")
    replies.append({"ok": True, "recording": {"pane": "t1", "path": path, "seconds": 12.4, "width": 1600,
                                              "height": 1200, "fps": 60, "bytes": 3, "ended": "stopped"}})
    stopped = video.run("stop_video_recording", {}, "s1")
    assert stopped["ok"] and stopped["path"] == path and stopped["seconds"] == 12.4
    assert (stopped["width"], stopped["height"]) == (1600, 1200)
    assert f"saved to {path}." in stopped["done"] and "ended before" not in stopped["done"]


def test_a_recording_that_ended_by_itself_says_why(app, tmp_path):
    sent, replies = app
    path = tmp_path / "a.mp4"
    path.write_bytes(b"x")
    replies.append({"ok": True, "recording": {"pane": "t1", "path": str(path), "seconds": 60, "width": 2,
                                              "height": 2, "fps": 60, "bytes": 1, "ended": "limit"}})
    assert "It ended before this call: limit." in video.run("stop_video_recording", {}, "s1")["done"]


def test_failures_are_results_the_agent_can_act_on(app):
    sent, replies = app
    assert video.run("start_video_recording", {}, "s1")["reason_code"] == "invalid_argument"
    assert "between 0 and 600" in video.run("start_video_recording", {"pane": "window", "max_duration": 900}, "s1")["error"]
    assert sent == [], "nothing is asked of the App for a call that is wrong by itself"

    # No window answered.
    assert video.run("list_panes", {}, "s1")["reason_code"] == "desktop_app_unavailable"

    replies.append({"ok": False, "reason_code": "unknown_pane", "error": 'no pane "x" is on screen',
                    "panes": [{"id": "t1", "kind": "file", "title": "a.md", "width": 10, "height": 20}]})
    unknown = video.run("start_video_recording", {"pane": "x"}, "s1")
    assert unknown["reason_code"] == "unknown_pane" and "Panes: t1 (file, a.md, 10×20)" in unknown["error"]

    replies.append({"ok": False, "reason_code": "not_recording",
                    "error": "Nothing is being recorded; call start_video_recording first."})
    assert video.run("stop_video_recording", {}, "s1")["error"].startswith("Nothing is being recorded")

    replies.append({"ok": True, "recording": {"path": "/nowhere/a.mp4"}})
    assert video.run("stop_video_recording", {}, "s1")["reason_code"] == "recording_missing"

    replies.append({"ok": True, "recording": {"discarded": True}})
    assert video.run("stop_video_recording", {"discard": True}, "s1")["discarded"] is True
    assert sent[-1]["discard"] is True


def test_only_the_newest_recordings_are_kept(app, tmp_path):
    folder = tmp_path / "video"
    folder.mkdir()
    for number in range(25):
        (folder / f"old-{number:02d}.mp4").write_bytes(b"x")
        (folder / f"old-{number:02d}.events.json").write_text("{}", encoding="utf-8")
    video.new_path("window")
    assert len(list(folder.glob("*.mp4"))) == video.KEEP_RECORDINGS - 1
    assert len(list(folder.glob("*.events.json"))) == video.KEEP_RECORDINGS - 1


def test_workspace_path_is_validated_and_copied_on_stop(app, tmp_path, monkeypatch):
    sent, replies = app
    workspace = tmp_path / "ws"
    workspace.mkdir()
    dest = workspace / "demo.mp4"

    import openprogram.host.sandbox as sandbox

    def fake_validate(path):
        return None if str(path).startswith(str(workspace)) else "outside workspace"

    monkeypatch.setattr(sandbox, "validate_write_path", fake_validate)

    bad = video.run("start_video_recording", {"pane": "conversation", "path": str(tmp_path / "outside.mp4")}, "s-ws")
    assert bad["reason_code"] == "invalid_argument" and "outside workspace" in bad["error"]
    assert sent == []

    bad_ext = video.run("start_video_recording", {"pane": "conversation", "path": str(workspace / "demo.mov")}, "s-ws")
    assert bad_ext["reason_code"] == "invalid_argument" and ".mp4" in bad_ext["error"]

    replies.append({"ok": True, "recording": {"pane": "t1", "width": 800, "height": 600, "fps": 60}})
    started = video.run("start_video_recording", {"pane": "conversation", "path": str(dest)}, "s-ws")
    assert started["ok"] and started["path"] == str(dest)
    raw_path = sent[0]["path"]
    assert raw_path != str(dest)

    # Record a pointer click event during the active recording.
    assert video.record_event("s-ws", "click", x=200, y=150, viewport_width=800, viewport_height=600, tab_id="t1", button="left")

    open(raw_path, "wb").write(b"raw-mp4-bytes")
    replies.append({"ok": True, "recording": {"pane": "t1", "path": raw_path, "seconds": 3.5, "width": 800,
                                              "height": 600, "fps": 60, "bytes": 13, "ended": "stopped"}})
    stopped = video.run("stop_video_recording", {}, "s-ws")
    assert stopped["ok"] and stopped["path"] == str(dest) and stopped["raw_path"] == raw_path
    assert dest.read_bytes() == b"raw-mp4-bytes"

    import json
    from pathlib import Path
    events_path = Path(stopped["events_path"])
    assert events_path.is_file()
    payload = json.loads(events_path.read_text(encoding="utf-8"))
    kinds = [ev["kind"] for ev in payload["events"]]
    assert kinds == ["start", "click", "stop"]
    click = payload["events"][1]
    assert click["nx"] == 0.25 and click["ny"] == 0.25


def test_stop_if_active_auto_stops_on_run_end(app, tmp_path, monkeypatch):
    sent, replies = app
    assert video.stop_if_active("s-none") is None
    assert sent == []

    monkeypatch.setattr(video, "_current_execution_id", lambda: "exec-1")
    replies.append({"ok": True, "recording": {"pane": "t1", "width": 640, "height": 480, "fps": 60}})
    video.run("start_video_recording", {"pane": "conversation"}, "s-auto")
    raw_path = sent[0]["path"]
    open(raw_path, "wb").write(b"auto-mp4")

    # Different execution does not stop when only_if_execution=True.
    assert video.stop_if_active("s-auto", "exec-other", only_if_execution=True) is None
    assert len(sent) == 1

    replies.append({"ok": True, "recording": {"pane": "t1", "path": raw_path, "seconds": 2.0, "width": 640,
                                              "height": 480, "fps": 60, "bytes": 8, "ended": "run_ended"}})
    stopped = video.stop_if_active("s-auto", "exec-1", reason="run_ended", only_if_execution=True)
    assert stopped is not None and stopped["ok"] and stopped["ended"] == "run_ended"
    assert sent[-1]["reason"] == "run_ended"
    assert "s-auto" not in video.active_session_ids()


def test_zoom_and_pointer_curves_ease_and_interpolate():
    from openprogram.programs.applications.browser import video_export

    clicks = [{"t": 1.0, "kind": "click", "nx": 0.8, "ny": 0.2}]
    scale_idle, _, _ = video_export.compute_zoom_state(0.1, clicks, max_scale=1.6)
    assert scale_idle == 1.0
    scale_mid, fx, fy = video_export.compute_zoom_state(1.2, clicks, max_scale=1.6)
    assert scale_mid == pytest.approx(1.6)
    assert (fx, fy) == (0.8, 0.2)
    scale_in, _, _ = video_export.compute_zoom_state(0.86, clicks, max_scale=1.6)
    assert 1.0 < scale_in < 1.6

    events = [
        {"t": 0.5, "kind": "hover", "nx": 0.1, "ny": 0.1},
        {"t": 1.0, "kind": "click", "nx": 0.5, "ny": 0.5},
    ]
    mid = video_export.compute_pointer_state(0.825, events)
    assert mid is not None and 0.1 < mid["nx"] < 0.5 and mid["ripple"] is None
    rippling = video_export.compute_pointer_state(1.1, events)
    assert rippling is not None and rippling["ripple"] is not None and 0.0 < rippling["ripple"] < 1.0


def test_start_stops_prior_active_recording_and_caps_events_and_protects_active_from_pruning(app, tmp_path, monkeypatch):
    import json
    from pathlib import Path

    sent, replies = app
    replies.append({"ok": True, "recording": {"pane": "t1", "width": 640, "height": 480, "fps": 30}})
    first = video.run("start_video_recording", {"pane": "conversation"}, "s-dup")
    assert first["ok"]
    first_raw = Path(sent[0]["path"])
    first_raw.write_bytes(b"first-mp4")

    # Fill up to MAX_EVENTS and ensure additional events are dropped with a counter.
    monkeypatch.setattr(video, "MAX_EVENTS", 3)
    assert video.record_event("s-dup", "hover", x=1, y=2) is True
    assert video.record_event("s-dup", "click", x=3, y=4) is True
    assert video.record_event("s-dup", "move", x=5, y=6) is False

    # Starting again while active stops/flushes the prior recording first.
    replies.append({"ok": True, "recording": {"pane": "t1", "path": str(first_raw), "seconds": 1.0,
                                              "width": 640, "height": 480, "fps": 30, "bytes": 9, "ended": "stopped"}})
    replies.append({"ok": True, "recording": {"pane": "t2", "width": 640, "height": 480, "fps": 30}})
    second = video.run("start_video_recording", {"pane": "window"}, "s-dup")
    assert second["ok"]
    assert sent[1]["op"] == "record_stop" and sent[1]["reason"] == "replaced"
    first_sidecar = json.loads(Path(first["events_path"]).read_text(encoding="utf-8"))
    assert first_sidecar["events_dropped"] == 1
    assert first_sidecar["events"][-1]["kind"] == "stop"

    # Active recording file is excluded when new_path prunes oldest recordings.
    second_raw = Path(sent[2]["path"])
    second_raw.write_bytes(b"active-mp4")
    import os
    os.utime(second_raw, (1, 1))
    folder = video.folder()
    for i in range(video.KEEP_RECORDINGS + 3):
        p = folder / f"old-{i:02d}.mp4"
        p.write_bytes(b"old")
        os.utime(p, (100 + i, 100 + i))
    video.new_path("another")
    assert second_raw.is_file(), "active recording must never be pruned"
    assert len(list(folder.glob("*.mp4"))) == video.KEEP_RECORDINGS - 1

    # Clean up active entry.
    with video._ACTIVE_LOCK:
        video._ACTIVE.pop("s-dup", None)
