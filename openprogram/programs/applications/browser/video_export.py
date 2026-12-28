"""Post-recording frame snapshots and effect rendering for pane video recordings.

Raw pane recordings are never modified in place. This module:
- extracts first/last PNG frame snapshots for fast Agent visual verification,
- loads the ``.events.json`` pointer/click sidecar written beside a recording,
- renders a second exported MP4 with optional smooth pointer cursor + click
  ripples, cubic-eased zoom toward clicks, and a rounded padded backdrop using
  ``ffmpeg`` and ``Pillow``.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_FFMPEG_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_POINTER_KINDS = ("click", "hover", "drag", "move")


def _find_ffmpeg() -> str | None:
    """Path of ``ffmpeg``, or ``None``."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    if sys.platform == "win32":
        from openprogram.host._platform.tool_folders import registry_path
        folders = registry_path()
        return shutil.which("ffmpeg", path=os.pathsep.join(folders)) if folders else None
    for folder in _FFMPEG_DIRS:
        candidate = Path(folder) / "ffmpeg"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def sidecar_path(video_path: Path) -> Path:
    """Path of the pointer/click event sidecar JSON beside ``video_path``."""
    return video_path.with_suffix(".events.json")


def load_events(events_path: Path) -> dict[str, Any]:
    """Read a sidecar JSON file, returning an empty event payload when absent."""
    if not events_path.is_file():
        return {"version": 1, "events": []}
    try:
        data = json.loads(events_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "events": []}
    if not isinstance(data, dict):
        return {"version": 1, "events": []}
    events = data.get("events")
    if not isinstance(events, list):
        data["events"] = []
    return data


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _ease_in_out_cubic(t: float) -> float:
    x = _clamp(t)
    return 4 * x * x * x if x < 0.5 else 1 - ((-2 * x + 2) ** 3) / 2


def _normalized_point(event: dict[str, Any], default_w: float, default_h: float) -> tuple[float, float] | None:
    nx = event.get("nx")
    ny = event.get("ny")
    if isinstance(nx, (int, float)) and isinstance(ny, (int, float)):
        return _clamp(float(nx)), _clamp(float(ny))
    x = event.get("x")
    y = event.get("y")
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    viewport = event.get("viewport") if isinstance(event.get("viewport"), dict) else {}
    vw = float(viewport.get("width") or default_w or 0)
    vh = float(viewport.get("height") or default_h or 0)
    if vw <= 0 or vh <= 0:
        return None
    return _clamp(float(x) / vw), _clamp(float(y) / vh)


def _pointer_events(events: list[dict[str, Any]], width: float, height: float) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw in events:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "")
        if kind not in _POINTER_KINDS:
            continue
        t = raw.get("t")
        if not isinstance(t, (int, float)):
            continue
        point = _normalized_point(raw, width, height)
        if point is None:
            continue
        result.append({"t": float(t), "kind": kind, "nx": point[0], "ny": point[1]})
    result.sort(key=lambda item: item["t"])
    return result


def compute_zoom_state(
    t: float,
    clicks: list[dict[str, Any]],
    *,
    max_scale: float = 1.5,
    ease_in: float = 0.28,
    hold: float = 0.85,
    ease_out: float = 0.45,
) -> tuple[float, float, float]:
    """Return ``(scale, focus_nx, focus_ny)`` at timestamp ``t``."""
    target_scale = max(1.0, float(max_scale))
    if target_scale <= 1.001 or not clicks:
        return 1.0, 0.5, 0.5

    best_weight = 0.0
    focus_nx = 0.5
    focus_ny = 0.5
    for click in clicks:
        ct = float(click["t"])
        start = ct - ease_in
        hold_end = ct + hold
        end = hold_end + ease_out
        if t < start or t > end:
            continue
        if t < ct:
            weight = _ease_in_out_cubic((t - start) / max(ease_in, 1e-6))
        elif t <= hold_end:
            weight = 1.0
        else:
            weight = 1.0 - _ease_in_out_cubic((t - hold_end) / max(ease_out, 1e-6))
        if weight > best_weight:
            best_weight = weight
            focus_nx = float(click["nx"])
            focus_ny = float(click["ny"])
    if best_weight <= 1e-4:
        return 1.0, 0.5, 0.5
    return 1.0 + (target_scale - 1.0) * best_weight, focus_nx, focus_ny


def compute_pointer_state(
    t: float,
    pointer_events: list[dict[str, Any]],
    *,
    move_window: float = 0.35,
    ripple_window: float = 0.45,
) -> dict[str, Any] | None:
    """Return interpolated pointer position ``{nx, ny, ripple}`` at ``t``."""
    if not pointer_events:
        return None
    prev_ev: dict[str, Any] | None = None
    next_ev: dict[str, Any] | None = None
    for ev in pointer_events:
        if ev["t"] <= t:
            prev_ev = ev
        elif next_ev is None:
            next_ev = ev
            break

    if prev_ev is None and next_ev is not None:
        nx, ny = float(next_ev["nx"]), float(next_ev["ny"])
    elif prev_ev is not None and next_ev is None:
        nx, ny = float(prev_ev["nx"]), float(prev_ev["ny"])
    elif prev_ev is not None and next_ev is not None:
        dt = float(next_ev["t"]) - float(prev_ev["t"])
        if dt <= 1e-6:
            nx, ny = float(next_ev["nx"]), float(next_ev["ny"])
        else:
            move_start = float(next_ev["t"]) - min(move_window, dt)
            if t < move_start:
                nx, ny = float(prev_ev["nx"]), float(prev_ev["ny"])
            else:
                k = _ease_in_out_cubic((t - move_start) / max(float(next_ev["t"]) - move_start, 1e-6))
                nx = float(prev_ev["nx"]) + (float(next_ev["nx"]) - float(prev_ev["nx"])) * k
                ny = float(prev_ev["ny"]) + (float(next_ev["ny"]) - float(prev_ev["ny"])) * k
    else:
        return None

    ripple: float | None = None
    for ev in reversed(pointer_events):
        if ev["kind"] != "click":
            continue
        age = t - float(ev["t"])
        if 0.0 <= age <= ripple_window:
            ripple = _clamp(age / max(ripple_window, 1e-6))
            break
    return {"nx": nx, "ny": ny, "ripple": ripple}


def extract_frame_snapshots(video_path: Path, *, max_width: int = 1280) -> dict[str, Any]:
    """Extract first and last PNG frames beside ``video_path`` using ``ffmpeg``."""
    ffmpeg = _find_ffmpeg()
    if ffmpeg is None:
        return {"ok": False, "reason_code": "ffmpeg_unavailable", "error": "ffmpeg is not installed"}
    if not video_path.is_file():
        return {"ok": False, "reason_code": "recording_missing", "error": f"video not found: {video_path}"}

    stem = video_path.with_suffix("")
    first_path = Path(f"{stem}-first.png")
    last_path = Path(f"{stem}-last.png")
    vf = f"scale='min({int(max_width)},iw)':-2"

    try:
        subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", str(video_path),
             "-frames:v", "1", "-vf", vf, str(first_path)],
            check=True, timeout=20, capture_output=True,
        )
        # Try seeking near EOF first; fall back to the first frame for very short clips.
        last_proc = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-sseof", "-0.5", "-i", str(video_path),
             "-update", "1", "-frames:v", "1", "-vf", vf, str(last_path)],
            timeout=20, capture_output=True,
        )
        if last_proc.returncode != 0 or not last_path.is_file() or last_path.stat().st_size == 0:
            if first_path.is_file():
                shutil.copyfile(first_path, last_path)
    except (subprocess.SubprocessError, OSError) as exc:
        return {"ok": False, "reason_code": "frame_extract_failed", "error": str(exc)}

    result: dict[str, Any] = {"ok": True}
    for key, path in (("first", first_path), ("last", last_path)):
        if path.is_file():
            raw = path.read_bytes()
            if raw.startswith(_PNG_MAGIC):
                result[f"{key}_frame_path"] = str(path)
                result[f"{key}_frame_bytes"] = raw
    if "first_frame_path" not in result:
        return {"ok": False, "reason_code": "frame_extract_failed", "error": "no frame could be extracted"}
    return result


def _ffprobe_path(ffmpeg_bin: str) -> str | None:
    found = shutil.which("ffprobe")
    if found:
        return found
    candidate = Path(ffmpeg_bin).with_name("ffprobe")
    return str(candidate) if candidate.is_file() else None


def _probe_video(ffmpeg_bin: str, source: Path) -> dict[str, Any]:
    ffprobe = _ffprobe_path(ffmpeg_bin)
    if not ffprobe:
        raise RuntimeError("ffprobe is not installed")
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,duration",
         "-of", "json", str(source)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    payload = json.loads(proc.stdout or "{}")
    streams = payload.get("streams") or []
    if not streams:
        raise RuntimeError(f"no video stream found in {source}")
    stream = streams[0]
    width = int(stream["width"])
    height = int(stream["height"])
    rate_text = str(stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "30/1")
    if "/" in rate_text:
        num, den = rate_text.split("/", 1)
        fps = float(num) / max(float(den), 1.0)
    else:
        fps = float(rate_text)
    if not (1.0 <= fps <= 120.0):
        fps = 30.0
    duration = float(stream.get("duration") or 0.0)
    return {"width": width, "height": height, "fps": fps, "duration": duration}


def _parse_hex_color(value: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    cleaned = str(value or "").strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(ch * 2 for ch in cleaned)
    if len(cleaned) != 6:
        return fallback
    try:
        return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)
    except ValueError:
        return fallback


def _even(value: int) -> int:
    return max(2, value if value % 2 == 0 else value + 1)


def _crop_box(width: int, height: int, scale: float, focus_nx: float, focus_ny: float) -> tuple[int, int, int, int]:
    crop_w = max(2.0, width / scale)
    crop_h = max(2.0, height / scale)
    left = _clamp(focus_nx * width - crop_w / 2.0, 0.0, width - crop_w)
    top = _clamp(focus_ny * height - crop_h / 2.0, 0.0, height - crop_h)
    return int(round(left)), int(round(top)), int(round(left + crop_w)), int(round(top + crop_h))


def export_video(
    source: Path,
    *,
    output_path: Path | None = None,
    events_path: Path | None = None,
    pointer: bool = True,
    zoom: bool = True,
    zoom_scale: float = 1.5,
    padding: int = 48,
    corner_radius: int = 16,
    background: str = "#181c24",
    max_fps: int = 30,
) -> dict[str, Any]:
    """Render an exported MP4 with optional pointer cues, click zoom, and rounded padded frame."""
    ffmpeg = _find_ffmpeg()
    if ffmpeg is None:
        return {"ok": False, "reason_code": "export_unavailable", "error": "ffmpeg is not installed"}
    if not source.is_file():
        return {"ok": False, "reason_code": "recording_missing", "error": f"video not found: {source}"}
    try:
        from PIL import Image, ImageDraw, ImageFilter
    except ImportError:
        return {"ok": False, "reason_code": "export_unavailable", "error": "Pillow is not installed"}

    try:
        info = _probe_video(ffmpeg, source)
    except Exception as exc:
        return {"ok": False, "reason_code": "export_failed", "error": f"could not inspect {source}: {exc}"}

    src_w = info["width"]
    src_h = info["height"]
    fps = max(1.0, min(float(info["fps"]), float(max(1, min(60, int(max_fps))))))
    pad = max(0, min(240, int(padding)))
    radius = max(0, min(96, int(corner_radius)))
    out_w = _even(src_w + pad * 2)
    out_h = _even(src_h + pad * 2)
    dest = output_path if output_path is not None else Path(f"{source.with_suffix('')}-exported.mp4")
    if dest.resolve() == source.resolve():
        return {"ok": False, "reason_code": "invalid_argument",
                "error": "output path must be different from source so the raw recording is not overwritten"}
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest.with_name(f".{dest.name}.{os.getpid()}.export.part.mp4")

    ev_path = events_path if events_path is not None else sidecar_path(source)
    payload = load_events(ev_path)
    events = _pointer_events(payload.get("events") or [], src_w, src_h)
    clicks = [ev for ev in events if ev["kind"] == "click"]

    bg_rgb = _parse_hex_color(background, (24, 28, 36))
    backdrop = Image.new("RGBA", (out_w, out_h), (*bg_rgb, 255))
    if pad > 0:
        shadow_layer = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
        shadow_draw = ImageDraw.Draw(shadow_layer)
        shadow_draw.rounded_rectangle(
            (pad, pad + min(12, pad // 3), pad + src_w, pad + src_h + min(12, pad // 3)),
            radius=radius,
            fill=(0, 0, 0, 110),
        )
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=max(4, min(24, pad // 2))))
        backdrop = Image.alpha_composite(backdrop, shadow_layer)

    mask = None
    if radius > 0:
        mask = Image.new("L", (src_w, src_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, src_w - 1, src_h - 1), radius=radius, fill=255)

    decode_cmd = [
        ffmpeg, "-loglevel", "error", "-i", str(source),
        "-vf", f"fps={fps:g},scale={src_w}:{src_h}",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    encode_cmd = [
        ffmpeg, "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{out_w}x{out_h}", "-r", f"{fps:g}", "-i", "-",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(tmp_dest),
    ]

    frame_bytes_len = src_w * src_h * 3
    frames_written = 0
    decoder: subprocess.Popen[bytes] | None = None
    encoder: subprocess.Popen[bytes] | None = None
    try:
        decoder = subprocess.Popen(decode_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        encoder = subprocess.Popen(encode_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        assert decoder.stdout is not None and encoder.stdin is not None

        while True:
            raw = decoder.stdout.read(frame_bytes_len)
            if len(raw) < frame_bytes_len:
                break
            t = frames_written / fps
            frame = Image.frombytes("RGB", (src_w, src_h), raw)

            z_scale, z_nx, z_ny = (1.0, 0.5, 0.5)
            crop = (0, 0, src_w, src_h)
            if zoom and clicks:
                z_scale, z_nx, z_ny = compute_zoom_state(t, clicks, max_scale=zoom_scale)
                if z_scale > 1.001:
                    crop = _crop_box(src_w, src_h, z_scale, z_nx, z_ny)
                    frame = frame.crop(crop).resize((src_w, src_h), Image.Resampling.BILINEAR)

            if pointer and events:
                p_state = compute_pointer_state(t, events)
                if p_state is not None:
                    left, top, right, bottom = crop
                    px = (p_state["nx"] * src_w - left) * src_w / max(right - left, 1)
                    py = (p_state["ny"] * src_h - top) * src_h / max(bottom - top, 1)
                    overlay = Image.new("RGBA", (src_w, src_h), (0, 0, 0, 0))
                    draw = ImageDraw.Draw(overlay)
                    if p_state["ripple"] is not None:
                        r_prog = float(p_state["ripple"])
                        rad = 10.0 + r_prog * 28.0
                        alpha = int(round((1.0 - r_prog) * 210))
                        draw.ellipse(
                            (px - rad, py - rad, px + rad, py + rad),
                            outline=(96, 165, 250, alpha), width=3,
                        )
                    # Crisp pointer arrow with light outline so it stays visible on dark and light panes.
                    arrow = [
                        (px, py),
                        (px, py + 18),
                        (px + 5, py + 13.5),
                        (px + 9.5, py + 21),
                        (px + 12.5, py + 19.5),
                        (px + 8, py + 12),
                        (px + 14, py + 12),
                    ]
                    draw.polygon(arrow, fill=(17, 24, 39, 235), outline=(255, 255, 255, 255))
                    frame = Image.alpha_composite(frame.convert("RGBA"), overlay).convert("RGB")

            if pad > 0 or mask is not None:
                canvas = backdrop.copy()
                if mask is not None:
                    canvas.paste(frame.convert("RGBA"), (pad, pad), mask)
                else:
                    canvas.paste(frame.convert("RGBA"), (pad, pad))
                out_frame = canvas.convert("RGB")
            else:
                out_frame = frame

            encoder.stdin.write(out_frame.tobytes())
            frames_written += 1

        encoder.stdin.close()
        dec_err = (decoder.stderr.read() if decoder.stderr else b"").decode("utf-8", errors="replace").strip()
        enc_err = (encoder.stderr.read() if encoder.stderr else b"").decode("utf-8", errors="replace").strip()
        dec_code = decoder.wait(timeout=30)
        enc_code = encoder.wait(timeout=30)
        if dec_code != 0 or enc_code != 0 or frames_written == 0 or not tmp_dest.is_file():
            tmp_dest.unlink(missing_ok=True)
            detail = enc_err or dec_err or "no frames decoded"
            return {"ok": False, "reason_code": "export_failed", "error": f"video export failed: {detail[:400]}"}
        os.replace(tmp_dest, dest)
    except Exception as exc:
        tmp_dest.unlink(missing_ok=True)
        for proc in (decoder, encoder):
            if proc is not None and proc.poll() is None:
                proc.kill()
        return {"ok": False, "reason_code": "export_failed", "error": f"video export failed: {exc}"}

    return {
        "ok": True,
        "path": str(dest),
        "source": str(source),
        "events_path": str(ev_path) if ev_path.is_file() else "",
        "width": out_w,
        "height": out_h,
        "fps": round(fps, 2),
        "frames": frames_written,
        "bytes": dest.stat().st_size,
        "events_used": len(events),
        "effects": {
            "pointer": bool(pointer and events),
            "zoom": bool(zoom and clicks),
            "zoom_scale": float(zoom_scale) if zoom and clicks else 1.0,
            "padding": pad,
            "corner_radius": radius,
            "background": background,
        },
    }
