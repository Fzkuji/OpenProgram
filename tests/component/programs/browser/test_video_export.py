"""Component tests for pane video export and sandbox validation (requires ffmpeg subprocess)."""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from openprogram.host.resources import desktop_link
from openprogram.programs.applications.browser import video, video_export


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


def test_frame_snapshots_and_export_render_real_mp4(app, tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    pytest.importorskip("PIL")

    raw = tmp_path / "sample.mp4"
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", "color=c=navy:s=160x120:d=1:r=10",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(raw)],
        check=True, timeout=20,
    )
    raw_bytes_before = raw.read_bytes()

    snaps = video_export.extract_frame_snapshots(raw)
    assert snaps["ok"] is True
    assert snaps["first_frame_bytes"].startswith(b"\x89PNG\r\n\x1a\n")
    assert snaps["last_frame_bytes"].startswith(b"\x89PNG\r\n\x1a\n")

    ev_path = video_export.sidecar_path(raw)
    ev_path.write_text(json.dumps({
        "version": 1,
        "events": [
            {"t": 0.2, "kind": "hover", "nx": 0.2, "ny": 0.3},
            {"t": 0.5, "kind": "click", "nx": 0.65, "ny": 0.55},
        ],
    }), encoding="utf-8")

    # Test stop_video_recording include_frames attachment.
    _sent, replies = app
    replies.append({"ok": True, "recording": {"pane": "t1", "path": str(raw), "seconds": 1.0, "width": 160,
                                              "height": 120, "fps": 10, "bytes": len(raw_bytes_before), "ended": "stopped"}})
    stopped = video.run("stop_video_recording", {"include_frames": True}, "s-frames")
    assert stopped["ok"] and len(stopped.get("_images") or []) == 2
    assert stopped["first_frame_path"].endswith("-first.png")
    assert stopped["last_frame_path"].endswith("-last.png")

    # Test export_video_recording renders a second padded MP4 without altering raw.
    out = tmp_path / "exported.mp4"
    exported = video_export.export_video(
        raw, output_path=out, events_path=ev_path,
        pointer=True, zoom=True, zoom_scale=1.4, padding=20, corner_radius=10,
    )
    assert exported["ok"] is True
    assert out.is_file() and out.stat().st_size > 0
    assert exported["width"] == 200 and exported["height"] == 160
    assert exported["effects"]["pointer"] is True and exported["effects"]["zoom"] is True
    assert raw.read_bytes() == raw_bytes_before, "raw recording must remain untouched"


def test_export_validates_sandbox_paths_rejects_overwrite_and_bad_numbers(app, tmp_path, monkeypatch):
    import openprogram.host.sandbox as sandbox

    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    raw_ws = ws / "raw.mp4"
    secret = outside / "secret.mp4"
    secret_events = outside / "secret.events.json"
    secret_events.write_text('{"version":1,"events":[]}', encoding="utf-8")

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.3:r=10",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(raw_ws)],
            check=True, timeout=20,
        )
        shutil.copyfile(raw_ws, secret)
    else:
        raw_ws.write_bytes(b"raw")
        secret.write_bytes(b"secret")

    read_calls = []
    write_calls = []

    def fake_read(path):
        read_calls.append(str(path))
        return None if str(path).startswith(str(ws)) else "read denied"

    def fake_write(path):
        write_calls.append(str(path))
        return None if str(path).startswith(str(ws)) else "write denied"

    monkeypatch.setattr(sandbox, "validate_read_path", fake_read)
    monkeypatch.setattr(sandbox, "validate_write_path", fake_write)

    # 1. Reading source/events outside workspace is rejected.
    bad_source = video.run("export_video_recording", {"source": str(secret), "path": str(ws / "out.mp4")}, "s1")
    assert bad_source["reason_code"] == "invalid_argument" and "read denied" in bad_source["error"]
    assert str(secret) in read_calls

    bad_events = video.run(
        "export_video_recording",
        {"source": str(raw_ws), "events_path": str(secret_events), "path": str(ws / "out.mp4")},
        "s1",
    )
    assert bad_events["reason_code"] == "invalid_argument" and "read denied" in bad_events["error"]
    assert str(secret_events) in read_calls

    # 2. Default output path beside source is validated with validate_write_path.
    monkeypatch.setattr(sandbox, "validate_read_path", lambda _p: None)
    default_outside = video.run("export_video_recording", {"source": str(secret)}, "s1")
    assert default_outside["reason_code"] == "invalid_argument" and "write denied" in default_outside["error"]
    assert str(outside / "secret-exported.mp4") in write_calls
    assert not (outside / "secret-exported.mp4").exists()

    # 3. Overwriting source in place is refused in both video.run and export_video.
    raw_before = raw_ws.read_bytes()
    overwrite = video.run("export_video_recording", {"source": str(raw_ws), "path": str(raw_ws)}, "s1")
    assert overwrite["reason_code"] == "invalid_argument" and "different from source" in overwrite["error"]
    assert raw_ws.read_bytes() == raw_before

    direct_overwrite = video_export.export_video(raw_ws, output_path=raw_ws)
    assert direct_overwrite["reason_code"] == "invalid_argument"

    # 4. Non-numeric or invalid numeric export args return invalid_argument cleanly.
    for bad_args in ({"padding": "abc"}, {"corner_radius": "xyz"}, {"zoom_scale": "abc"}, {"zoom_scale": 0.5}):
        res = video.run("export_video_recording", {"source": str(raw_ws), "path": str(ws / "out.mp4"), **bad_args}, "s1")
        assert res["ok"] is False and res["reason_code"] == "invalid_argument"


def test_export_video_timeout_kills_process_and_cleans_up(tmp_path, monkeypatch):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    raw = tmp_path / "raw.mp4"
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", "color=c=navy:s=64x64:d=0.4:r=10",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(raw)],
        check=True, timeout=20,
    )
    out = tmp_path / "timed_out.mp4"
    killed: list[bool] = []
    waited: list[float | None] = []

    class HangingProc:
        def __init__(self, *args, **kwargs):
            self.alive = True
            self.returncode = None

        def poll(self):
            return None if self.alive else self.returncode

        def wait(self, timeout=None):
            waited.append(timeout)
            if self.alive:
                raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout or 1)
            return self.returncode

        def kill(self):
            killed.append(True)
            self.alive = False
            self.returncode = -9

    monkeypatch.setattr(video_export, "_probe_video", lambda *_a, **_kw: {"width": 64, "height": 64, "fps": 10.0, "duration": 0.4, "nb_frames": 4})
    monkeypatch.setattr(subprocess, "Popen", HangingProc)
    res = video_export.export_video(raw, output_path=out, pointer=False, zoom=False, padding=0, corner_radius=0)
    assert res["ok"] is False and res["reason_code"] == "export_failed"
    assert "timed out" in res["error"]
    assert killed == [True]
    assert len(waited) == 2
    assert not out.exists()
