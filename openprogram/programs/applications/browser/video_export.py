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
import tempfile
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import replace_file

_FFMPEG_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_POINTER_KINDS = ("click", "hover", "drag", "move")
_MAX_ZOOM_CLICKS = 40
_MAX_POINTER_EVENTS = 120
_MAX_RIPPLES = 16
_RIPPLE_SIZE = 80
_RIPPLE_WINDOW_S = 0.45
_MOVE_WINDOW_S = 0.35
_ZOOM_EASE_IN_S = 0.28
_ZOOM_HOLD_S = 0.85
_ZOOM_EASE_OUT_S = 0.45
_CURSOR_W = 24
_CURSOR_H = 32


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
         "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,duration,nb_frames",
         "-of", "json", str(source)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=15,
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
    raw_frames = stream.get("nb_frames")
    nb_frames = int(raw_frames) if isinstance(raw_frames, (int, str)) and str(raw_frames).isdigit() else 0
    return {"width": width, "height": height, "fps": fps, "duration": duration, "nb_frames": nb_frames}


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


def _fmt(value: float) -> str:
    return f"{float(value):.5f}"


def _cubic_ease_expr(progress_expr: str) -> str:
    """FFmpeg expression for cubic ease-in-out on ``progress_expr`` clamped to [0, 1]."""
    p = f"clip({progress_expr},0,1)"
    return f"(if(lt({p},0.5),4*pow({p},3),1-pow(-2*{p}+2,3)/2))"


def _downsample_pointer_events(events: list[dict[str, Any]], limit: int = _MAX_POINTER_EVENTS) -> list[dict[str, Any]]:
    if len(events) <= limit:
        return events
    clicks = [ev for ev in events if ev["kind"] == "click"]
    others = [ev for ev in events if ev["kind"] != "click"]
    budget = max(0, limit - len(clicks))
    if budget == 0:
        return clicks[:limit]
    if len(others) > budget:
        step = len(others) / budget
        others = [others[min(len(others) - 1, int(i * step))] for i in range(budget)]
    merged = clicks + others
    merged.sort(key=lambda item: item["t"])
    return merged


def _select_zoom_clicks(clicks: list[dict[str, Any]], limit: int = _MAX_ZOOM_CLICKS) -> list[dict[str, Any]]:
    if not clicks:
        return []
    selected: list[dict[str, Any]] = []
    for click in clicks:
        if selected and (float(click["t"]) - float(selected[-1]["t"])) < 0.25:
            selected[-1] = click
            continue
        selected.append(click)
        if len(selected) >= limit:
            break
    return selected


def _build_zoom_exprs(
    clicks: list[dict[str, Any]],
    *,
    time_var: str,
    max_scale: float,
    ease_in: float = _ZOOM_EASE_IN_S,
    hold: float = _ZOOM_HOLD_S,
    ease_out: float = _ZOOM_EASE_OUT_S,
) -> tuple[str, str, str]:
    """Build flat FFmpeg expressions ``(scale_expr, focus_nx_expr, focus_ny_expr)``."""
    target_scale = max(1.0, float(max_scale))
    selected = _select_zoom_clicks(clicks)
    if target_scale <= 1.001 or not selected:
        return "1", "0.5", "0.5"

    terms_w: list[str] = []
    terms_fx: list[str] = []
    terms_fy: list[str] = []
    inv_in = max(ease_in, 1e-6)
    inv_out = max(ease_out, 1e-6)
    for click in selected:
        ct = float(click["t"])
        start = ct - ease_in
        hold_end = ct + hold
        end = hold_end + ease_out
        in_part = f"between({time_var},{_fmt(start)},{_fmt(ct)})*{_cubic_ease_expr(f'({time_var}-{_fmt(start)})/{_fmt(inv_in)}')}"
        hold_part = f"gt({time_var},{_fmt(ct)})*lte({time_var},{_fmt(hold_end)})"
        out_part = (
            f"gt({time_var},{_fmt(hold_end)})*lte({time_var},{_fmt(end)})*"
            f"(1-{_cubic_ease_expr(f'({time_var}-{_fmt(hold_end)})/{_fmt(inv_out)}')})"
        )
        w = f"({in_part}+{hold_part}+{out_part})"
        terms_w.append(w)
        terms_fx.append(f"{w}*{_fmt(float(click['nx']))}")
        terms_fy.append(f"{w}*{_fmt(float(click['ny']))}")

    weight_sum = "+".join(terms_w)
    # Match compute_zoom_state smoothly while keeping expression nesting O(1).
    clamped_w = f"min(1,{weight_sum})"
    scale_expr = f"(1+{_fmt(target_scale - 1.0)}*{clamped_w})"
    denom = f"max({weight_sum},0.0001)"
    focus_nx = f"if(gt({weight_sum},0.0001),({'+'.join(terms_fx)})/{denom},0.5)"
    focus_ny = f"if(gt({weight_sum},0.0001),({'+'.join(terms_fy)})/{denom},0.5)"
    return scale_expr, focus_nx, focus_ny


def _build_pointer_exprs(
    events: list[dict[str, Any]],
    *,
    time_var: str = "t",
    move_window: float = _MOVE_WINDOW_S,
) -> tuple[str, str]:
    """Build flat O(1)-depth FFmpeg expressions ``(nx_expr, ny_expr)`` matching ``compute_pointer_state``."""
    sampled = _downsample_pointer_events(events)
    if not sampled:
        return "0", "0"
    if len(sampled) == 1:
        return _fmt(float(sampled[0]["nx"])), _fmt(float(sampled[0]["ny"]))

    nx_parts: list[str] = []
    ny_parts: list[str] = []
    first = sampled[0]
    last = sampled[-1]
    t_first = float(first["t"])
    t_last = float(last["t"])
    nx_parts.append(f"lt({time_var},{_fmt(t_first)})*{_fmt(float(first['nx']))}")
    ny_parts.append(f"lt({time_var},{_fmt(t_first)})*{_fmt(float(first['ny']))}")

    for idx in range(len(sampled) - 1):
        prev_ev = sampled[idx]
        next_ev = sampled[idx + 1]
        t0 = float(prev_ev["t"])
        t1 = float(next_ev["t"])
        if t1 <= t0 + 1e-6:
            continue
        nx0, ny0 = float(prev_ev["nx"]), float(prev_ev["ny"])
        nx1, ny1 = float(next_ev["nx"]), float(next_ev["ny"])
        move_start = t1 - min(move_window, t1 - t0)
        seg = f"gte({time_var},{_fmt(t0)})*lt({time_var},{_fmt(t1)})"
        if abs(nx1 - nx0) <= 1e-6 and abs(ny1 - ny0) <= 1e-6:
            nx_parts.append(f"{seg}*{_fmt(nx0)}")
            ny_parts.append(f"{seg}*{_fmt(ny0)}")
            continue
        k = _cubic_ease_expr(f"({time_var}-{_fmt(move_start)})/{_fmt(max(t1 - move_start, 1e-6))}")
        if move_start > t0 + 1e-6:
            hold = f"gte({time_var},{_fmt(t0)})*lt({time_var},{_fmt(move_start)})"
            move = f"gte({time_var},{_fmt(move_start)})*lt({time_var},{_fmt(t1)})"
            nx_parts.append(f"{hold}*{_fmt(nx0)}+{move}*({_fmt(nx0)}+{_fmt(nx1 - nx0)}*{k})")
            ny_parts.append(f"{hold}*{_fmt(ny0)}+{move}*({_fmt(ny0)}+{_fmt(ny1 - ny0)}*{k})")
        else:
            nx_parts.append(f"{seg}*({_fmt(nx0)}+{_fmt(nx1 - nx0)}*{k})")
            ny_parts.append(f"{seg}*({_fmt(ny0)}+{_fmt(ny1 - ny0)}*{k})")

    nx_parts.append(f"gte({time_var},{_fmt(t_last)})*{_fmt(float(last['nx']))}")
    ny_parts.append(f"gte({time_var},{_fmt(t_last)})*{_fmt(float(last['ny']))}")
    return f"({'+'.join(nx_parts)})", f"({'+'.join(ny_parts)})"


def _zoom_project_point(
    nx_expr: str,
    ny_expr: str,
    src_w: int,
    src_h: int,
    zoom_exprs: tuple[str, str, str] | None,
) -> tuple[str, str]:
    """Map normalized ``(nx, ny)`` coordinates through the active zoom crop box."""
    if zoom_exprs is None:
        return f"({nx_expr}*{src_w})", f"({ny_expr}*{src_h})"
    z, fx, fy = zoom_exprs
    crop_w = f"({src_w}/({z}))"
    crop_h = f"({src_h}/({z}))"
    left = f"clip({fx}*{src_w}-{crop_w}/2,0,{src_w}-{crop_w})"
    top = f"clip({fy}*{src_h}-{crop_h}/2,0,{src_h}-{crop_h})"
    return f"(({nx_expr}*{src_w}-{left})*({z}))", f"(({ny_expr}*{src_h}-{top})*({z}))"


def _write_ripple_sequence(asset_dir: Path, fps: float) -> tuple[Path, int]:
    """Render a tiny expanding translucent click-ripple PNG sequence once per export."""
    from PIL import Image, ImageDraw

    ripple_dir = asset_dir / "ripple"
    ripple_dir.mkdir(parents=True, exist_ok=True)
    count = max(3, min(18, int(round(_RIPPLE_WINDOW_S * fps)) + 1))
    center = _RIPPLE_SIZE / 2.0
    for idx in range(count):
        prog = idx / max(count - 1, 1)
        rad = 10.0 + prog * 28.0
        alpha = int(round((1.0 - prog) * 210))
        img = Image.new("RGBA", (_RIPPLE_SIZE, _RIPPLE_SIZE), (0, 0, 0, 0))
        ImageDraw.Draw(img).ellipse(
            (center - rad, center - rad, center + rad, center + rad),
            outline=(96, 165, 250, alpha),
            width=3,
        )
        img.save(ripple_dir / f"{idx:03d}.png")
    return ripple_dir / "%03d.png", count


def _write_cursor_sprite(asset_dir: Path) -> Path:
    """Render a single crisp pointer arrow RGBA sprite once per export."""
    from PIL import Image, ImageDraw

    cursor_path = asset_dir / "cursor.png"
    img = Image.new("RGBA", (_CURSOR_W, _CURSOR_H), (0, 0, 0, 0))
    arrow = [
        (0, 0),
        (0, 18),
        (5, 13.5),
        (9.5, 21),
        (12.5, 19.5),
        (8, 12),
        (14, 12),
    ]
    ImageDraw.Draw(img).polygon(arrow, fill=(17, 24, 39, 235), outline=(255, 255, 255, 255))
    img.save(cursor_path)
    return cursor_path


def _write_backdrop_and_mask(
    asset_dir: Path,
    *,
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    pad: int,
    radius: int,
    background: str,
) -> tuple[Path | None, Path | None]:
    """Render static padded backdrop (with drop shadow) and rounded-corner mask PNGs."""
    from PIL import Image, ImageDraw, ImageFilter

    bg_path: Path | None = None
    mask_path: Path | None = None
    if pad > 0 or radius > 0:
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
        bg_path = asset_dir / "backdrop.png"
        backdrop.save(bg_path)
    if radius > 0:
        mask = Image.new("L", (src_w, src_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, src_w - 1, src_h - 1), radius=radius, fill=255)
        mask_path = asset_dir / "mask.png"
        mask.save(mask_path)
    return bg_path, mask_path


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
    """Render an exported MP4 via an ``ffmpeg`` filtergraph with optional effects."""
    ffmpeg = _find_ffmpeg()
    if ffmpeg is None:
        return {"ok": False, "reason_code": "export_unavailable", "error": "ffmpeg is not installed"}
    if not source.is_file():
        return {"ok": False, "reason_code": "recording_missing", "error": f"video not found: {source}"}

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
    use_zoom = bool(zoom and clicks and float(zoom_scale) > 1.001)
    use_pointer = bool(pointer and events)

    needs_pillow = pad > 0 or radius > 0 or use_pointer
    if needs_pillow:
        try:
            import PIL  # noqa: F401
        except ImportError:
            return {"ok": False, "reason_code": "export_unavailable", "error": "Pillow is not installed"}

    zoom_exprs_t = _build_zoom_exprs(clicks, time_var="t", max_scale=zoom_scale) if use_zoom else None
    zoom_exprs_in = _build_zoom_exprs(clicks, time_var="in_time", max_scale=zoom_scale) if use_zoom else None
    duration = float(info.get("duration") or 0.0)
    timeout_s = max(60.0, min(600.0, duration * 10.0 + 30.0))

    proc: subprocess.Popen[bytes] | None = None
    stderr_file: Any = None
    try:
        with tempfile.TemporaryDirectory(prefix="op-video-export-") as tmp_dir_str:
            asset_dir = Path(tmp_dir_str)
            inputs: list[str] = ["-i", str(source)]
            next_idx = 1

            bg_path, mask_path = _write_backdrop_and_mask(
                asset_dir,
                src_w=src_w,
                src_h=src_h,
                out_w=out_w,
                out_h=out_h,
                pad=pad,
                radius=radius,
                background=background,
            )
            bg_idx: int | None = None
            mask_idx: int | None = None
            cursor_idx: int | None = None
            ripple_inputs: list[tuple[int, dict[str, Any]]] = []

            if bg_path is not None:
                inputs.extend(["-loop", "1", "-framerate", f"{fps:g}", "-i", str(bg_path)])
                bg_idx = next_idx
                next_idx += 1
            if mask_path is not None:
                inputs.extend(["-loop", "1", "-framerate", f"{fps:g}", "-i", str(mask_path)])
                mask_idx = next_idx
                next_idx += 1
            if use_pointer:
                cursor_path = _write_cursor_sprite(asset_dir)
                inputs.extend(["-loop", "1", "-framerate", f"{fps:g}", "-i", str(cursor_path)])
                cursor_idx = next_idx
                next_idx += 1
                ripple_clicks = clicks[:_MAX_RIPPLES]
                if ripple_clicks:
                    ripple_pattern, _ = _write_ripple_sequence(asset_dir, fps)
                    for click in ripple_clicks:
                        ct = max(0.0, float(click["t"]))
                        inputs.extend([
                            "-itsoffset", f"{ct:.4f}",
                            "-framerate", f"{fps:g}",
                            "-i", str(ripple_pattern),
                        ])
                        ripple_inputs.append((next_idx, click))
                        next_idx += 1

            stages: list[str] = []
            base_chain = f"[0:v]fps={fps:g},scale={src_w}:{src_h},setsar=1"
            if zoom_exprs_in is not None:
                z_expr, fx_expr, fy_expr = zoom_exprs_in
                x_expr = f"clip({fx_expr}*iw-(iw/zoom)/2,0,iw-iw/zoom)"
                y_expr = f"clip({fy_expr}*ih-(ih/zoom)/2,0,ih-ih/zoom)"
                base_chain += f",zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d=1:s={src_w}x{src_h}:fps={fps:g}"
            base_chain += ",format=rgba[v0]"
            stages.append(base_chain)
            current = "v0"

            for r_num, (r_idx, click) in enumerate(ripple_inputs):
                ct = max(0.0, float(click["t"]))
                rx_expr, ry_expr = _zoom_project_point(
                    _fmt(float(click["nx"])),
                    _fmt(float(click["ny"])),
                    src_w,
                    src_h,
                    zoom_exprs_t,
                )
                out_label = f"vr{r_num}"
                half = _RIPPLE_SIZE / 2.0
                stages.append(
                    f"[{current}][{r_idx}:v]overlay="
                    f"x='{rx_expr}-{half:g}':y='{ry_expr}-{half:g}':"
                    f"eval=frame:eof_action=pass:"
                    f"enable='between(t,{_fmt(ct)},{_fmt(ct + _RIPPLE_WINDOW_S)})'[{out_label}]"
                )
                current = out_label

            if cursor_idx is not None:
                nx_expr, ny_expr = _build_pointer_exprs(events, time_var="t")
                px_expr, py_expr = _zoom_project_point(nx_expr, ny_expr, src_w, src_h, zoom_exprs_t)
                stages.append(
                    f"[{current}][{cursor_idx}:v]overlay="
                    f"x='{px_expr}':y='{py_expr}':eval=frame:eof_action=repeat:shortest=1[vp]"
                )
                current = "vp"

            if mask_idx is not None:
                stages.append(f"[{mask_idx}:v]format=gray[m]")
                stages.append(f"[{current}][m]alphamerge=shortest=1[vround]")
                current = "vround"

            if bg_idx is not None:
                stages.append(f"[{bg_idx}:v]format=rgba[bg]")
                stages.append(
                    f"[bg][{current}]overlay=x={pad}:y={pad}:shortest=1,format=yuv420p[out]"
                )
            else:
                stages.append(f"[{current}]format=yuv420p[out]")

            script_path = asset_dir / "filtergraph.txt"
            script_path.write_text(";\n".join(stages), encoding="utf-8")

            cmd = [
                ffmpeg, "-y", "-loglevel", "error",
                *inputs,
                "-filter_complex_script", str(script_path),
                "-map", "[out]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", str(tmp_dest),
            ]

            stderr_file = tempfile.TemporaryFile()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
            )
            returncode = proc.wait(timeout=timeout_s)
            stderr_file.seek(0)
            err_text = stderr_file.read().decode("utf-8", errors="replace").strip()
            if returncode != 0 or not tmp_dest.is_file() or tmp_dest.stat().st_size == 0:
                tmp_dest.unlink(missing_ok=True)
                detail = err_text or f"ffmpeg exited with code {returncode}"
                return {"ok": False, "reason_code": "export_failed", "error": f"video export failed: {detail[:400]}"}
            replace_file(tmp_dest, dest)
    except subprocess.TimeoutExpired:
        tmp_dest.unlink(missing_ok=True)
        return {"ok": False, "reason_code": "export_failed", "error": f"video export timed out after {timeout_s:g}s"}
    except Exception as exc:
        tmp_dest.unlink(missing_ok=True)
        return {"ok": False, "reason_code": "export_failed", "error": f"video export failed: {exc}"}
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except (subprocess.SubprocessError, OSError):
                pass
        if stderr_file is not None:
            try:
                stderr_file.close()
            except OSError:
                pass

    frames_written = 0
    try:
        out_info = _probe_video(ffmpeg, dest)
        frames_written = int(out_info.get("nb_frames") or 0)
        if frames_written <= 0:
            frames_written = max(1, int(round(float(out_info.get("duration") or duration) * fps)))
    except Exception:
        frames_written = int(info.get("nb_frames") or max(1, int(round(duration * fps))))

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
            "pointer": use_pointer,
            "zoom": use_zoom,
            "zoom_scale": float(zoom_scale) if use_zoom else 1.0,
            "padding": pad,
            "corner_radius": radius,
            "background": background,
        },
    }
