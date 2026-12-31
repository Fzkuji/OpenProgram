"""Render a 15-30s 1080p MP4 release promo video from release notes or a custom storyboard.

Combines deterministic HTML/CSS Center-Stage motion-graphics cards with real UI
screenshots or live captured sample-project frame sequences (via
``--capture-workbench`` or ``--capture-dev``), renders frames in headless
Chromium, and encodes an X-ready H.264 MP4 plus a 3x2 keyframe preview image.
"""

from __future__ import annotations

import argparse
import asyncio
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    from scripts.publishing.draft_x_release_post import (
        collect_git_stats,
        condense_highlight,
        default_tag,
        format_velocity,
        parse_release_notes_points,
    )
except ModuleNotFoundError:  # allow running directly from scripts/publishing/
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from scripts.publishing.draft_x_release_post import (
        collect_git_stats,
        condense_highlight,
        default_tag,
        format_velocity,
        parse_release_notes_points,
    )

REPO_ROOT = Path(__file__).resolve().parents[2]
STAGE_HTML = Path(__file__).resolve().with_name("release_video_stage.html")
ASSETS_DIR = REPO_ROOT / "website" / "tour-video"
VALID_SCENE_TYPES = frozenset({"intro", "window", "code", "monitor", "phone", "outro"})
SAMPLE_PROJECTS = frozenset({
    "Coffee shop sales",
    "Kyoto trip",
    "Personal site",
    "Weather widget",
    "Poster studio",
    "Reading notes",
    "Household budget",
})
IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_CJK_RE = re.compile(r"[\u3000-\u9fff\uac00-\ud7af]")

CURSOR_JS = """
(() => {
  if (window.__promoCursor) return;
  const c = document.createElement('div');
  window.__promoCursor = c;
  c.style.cssText = 'position:fixed;left:-40px;top:-40px;width:24px;height:24px;z-index:2147483647;pointer-events:none;transform:translate(-3px,-2px)';
  c.innerHTML = '<svg width="24" height="24" viewBox="0 0 24 24"><path d="M4 2.5l15 9.2-6.6 1.5 3.8 7.3-2.6 1.3-3.8-7.3L4.9 19z" fill="#111" stroke="#fff" stroke-width="1.5" stroke-linejoin="round"/></svg>';
  document.documentElement.appendChild(c);
  addEventListener('mousemove', e => { c.style.left = e.clientX + 'px'; c.style.top = e.clientY + 'px'; }, true);
  addEventListener('mousedown', () => { if (c.firstChild) c.firstChild.style.transform = 'scale(0.85)'; }, true);
  addEventListener('mouseup', () => { if (c.firstChild) c.firstChild.style.transform = ''; }, true);
})();
"""


class _SampleProjectFilter:
    """Filters Dev WebSocket traffic so only curated sample projects appear."""

    def __init__(self) -> None:
        self.hidden: set[str] = set()

    def filter_frame(self, payload: Any) -> Any:
        if not isinstance(payload, str) or not payload.startswith("{"):
            return payload
        try:
            msg = json.loads(payload)
        except ValueError:
            return payload
        kind, data = msg.get("type"), msg.get("data")
        if kind == "sessions_list" and isinstance(data, list):
            keep = []
            for sess in data:
                if sess.get("project") in SAMPLE_PROJECTS and not _CJK_RE.search(sess.get("title") or ""):
                    keep.append(sess)
                elif sess.get("id"):
                    self.hidden.add(sess["id"])
            msg["data"] = keep
            return json.dumps(msg)
        if kind in ("projects_list", "projects_changed") and isinstance(data, dict) and isinstance(data.get("projects"), list):
            data["projects"] = [p for p in data["projects"] if p.get("name") in SAMPLE_PROJECTS and not p.get("hidden")]
            return json.dumps(msg)
        if self.hidden and any(hid and hid in payload for hid in self.hidden):
            return None
        return payload


def _infer_scene_type(point: str, idx: int) -> str:
    lower = point.lower()
    if any(k in lower for k in ("sdk", "python", "pydantic", "api")):
        return "code"
    if any(k in lower for k in ("ios", "mobile", "iphone", "translation")):
        return "phone"
    if any(k in lower for k in ("monitor", "startup", "performance", "compositor", "bytecode", "worker")):
        return "monitor"
    return "window" if idx % 2 == 0 else "monitor"


def _infer_kicker(scene_type: str, point: str) -> str:
    lower = point.lower()
    if scene_type == "code":
        return "PYTHON AGENT SDK"
    if scene_type == "phone" or "ios" in lower:
        return "MOBILE · IOS APP"
    if "workbench" in lower or "workspace" in lower:
        return "WORKBENCHES"
    if scene_type == "monitor":
        return "RUNTIME & PERF"
    return "HIGHLIGHT"


def _fallback_media(repo_root: Path = REPO_ROOT) -> list[str]:
    candidates = [
        repo_root / "docs" / "images" / "chat_hero.png",
        repo_root / "docs" / "images" / "code_hero.png",
        repo_root / "docs" / "images" / "browser_hero.png",
    ]
    return [str(p) for p in candidates if p.is_file()]


def _expand_media_entry(entry: str) -> list[str]:
    path = Path(entry)
    if path.is_dir():
        frames = sorted(
            str(p) for p in path.iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS
        )
        if not frames:
            raise FileNotFoundError(f"media directory contains no image frames: {entry}")
        return frames
    if not path.is_file():
        raise FileNotFoundError(f"media file not found: {entry}")
    return [str(path)]


def build_default_plan(
    tag: str,
    *,
    repo_root: Path = REPO_ROOT,
    since: str | None = None,
    media_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Build a balanced 20-26s bilingual storyboard from ``.github/release-notes/<tag>.md``."""
    notes_path = repo_root / ".github" / "release-notes" / f"{tag}.md"
    points: list[str] = []
    if notes_path.is_file():
        points = parse_release_notes_points(notes_path.read_text(encoding="utf-8"))

    commits, days, ext_commits, ext_contribs = collect_git_stats(repo_root, tag, since=since)
    velocity = format_velocity(commits, days, ext_commits, ext_contribs)

    available_media = [p for p in (media_paths or []) if Path(p).exists()]
    if not available_media:
        available_media = _fallback_media(repo_root)

    scenes: list[dict[str, Any]] = [
        {
            "type": "intro",
            "duration": 2.8,
            "velocity": velocity,
            "title": f"What's new in {tag}",
            "zh": f"OpenProgram {tag} 正式发布 · 核心新功能速览",
        }
    ]

    selected = points[:4] if points else [
        "Added Workbenches, pinned resources, and a unified file preview toolbar across the workspace.",
        "Unified the Python SDK with shared errors, Pydantic response formats, and namespaced remote client.",
        "Added background command reply handoff and live monitoring for waiting commands and timers.",
        "Added inline EN/ZH thinking translation toggle and refreshed agent icons in the iOS app.",
    ]

    for idx, raw_point in enumerate(selected):
        stype = _infer_scene_type(raw_point, idx)
        title_clause = condense_highlight(raw_point)
        if title_clause:
            title_clause = title_clause[0].upper() + title_clause[1:]
        scene: dict[str, Any] = {
            "type": stype,
            "duration": 5.5 if stype == "window" and available_media else 4.2,
            "kicker": _infer_kicker(stype, raw_point),
            "title": title_clause if len(title_clause) <= 50 else title_clause[:47].rstrip() + "...",
            "en": raw_point,
            "zh": f"版本更新亮点 · {title_clause}" if len(title_clause) <= 34 else "查看完整中文版本说明",
        }
        if stype == "window" and available_media:
            scene["media"] = available_media if len(available_media) > 1 and all(Path(p).is_file() for p in available_media[:2]) else available_media[0]
        scenes.append(scene)

    scenes.append(
        {
            "type": "outro",
            "duration": 3.0,
            "title": f"OpenProgram {tag}",
            "en": "Update inside the Desktop App or download from GitHub Releases.",
            "zh": "桌面端应用内一键更新 · 支持 macOS / Windows / Linux / iOS",
            "platforms": ["macOS", "Windows", "Linux", "iOS"],
            "url": f"github.com/Fzkuji/OpenProgram/releases/tag/{tag}",
        }
    )

    return {"tag": tag, "velocity": velocity, "scenes": scenes}


def validate_plan(plan: dict[str, Any]) -> None:
    """Validate storyboard structure, scene types, durations, camera keyframes, and media."""
    if not isinstance(plan, dict):
        raise ValueError("plan must be a JSON object")
    if not plan.get("tag"):
        raise ValueError("plan must define 'tag'")
    scenes = plan.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        raise ValueError("plan must define a non-empty 'scenes' list")
    total = 0.0
    for idx, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            raise ValueError(f"scene[{idx}] must be an object")
        stype = scene.get("type")
        if stype not in VALID_SCENE_TYPES:
            raise ValueError(f"scene[{idx}] has invalid type {stype!r}")
        dur = float(scene.get("duration", 0))
        if dur <= 0:
            raise ValueError(f"scene[{idx}] duration must be > 0, got {dur}")
        total += dur
        media = scene.get("media")
        if isinstance(media, str) and media:
            _expand_media_entry(media)
        elif isinstance(media, list):
            for m in media:
                _expand_media_entry(str(m))
        camera = scene.get("camera")
        if camera is not None:
            if not isinstance(camera, list):
                raise ValueError(f"scene[{idx}] camera must be a list of [p, scale, x, y]")
            for k_idx, kf in enumerate(camera):
                if not isinstance(kf, (list, tuple)) or len(kf) != 4:
                    raise ValueError(f"scene[{idx}] camera[{k_idx}] must be [p, scale, x, y]")
                for val in kf:
                    float(val)
    if total <= 0:
        raise ValueError("total duration must be > 0")


def scene_midpoints(plan: dict[str, Any]) -> list[float]:
    """Return the exact midpoint timestamp (in seconds) for each scene in ``plan``."""
    mids: list[float] = []
    cursor = 0.0
    for scene in plan["scenes"]:
        dur = float(scene["duration"])
        mids.append(round(cursor + dur * 0.5, 4))
        cursor += dur
    return mids


async def _capture_dev_screenshots(dest_dir: Path, repo_root: Path) -> list[str]:
    """Capture a read-only screenshot from the local Dev Web UI (filtered to samples)."""
    from playwright.async_api import async_playwright

    cli = repo_root / ".venv" / "bin" / "openprogram"
    if not cli.is_file():
        return []
    proc = subprocess.run(
        [str(cli), "--profile", "dev", "web", "auth-url", "--base-url", "http://127.0.0.1:18200"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []
    auth_url = proc.stdout.strip().splitlines()[-1].strip()
    if not auth_url.startswith("http"):
        return []

    dest_dir.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--force-color-profile=srgb"])
        try:
            ctx = await browser.new_context(
                color_scheme="dark",
                viewport={"width": 1440, "height": 840},
                device_scale_factor=2,
            )
            flt = _SampleProjectFilter()

            async def route_ws(ws):
                srv = ws.connect_to_server()
                ws.on_message(lambda m: srv.send(m))
                srv.on_message(lambda m: ws.send(out) if (out := flt.filter_frame(m)) is not None else None)

            await ctx.route_web_socket(re.compile(r".*"), route_ws)
            page = await ctx.new_page()
            await page.goto(auth_url, wait_until="domcontentloaded", timeout=15000)
            await page.wait_for_timeout(2800)
            shot = dest_dir / "dev_workspace.jpg"
            await page.screenshot(path=str(shot), type="jpeg", quality=92)
            return [str(shot)]
        except Exception:
            return []
        finally:
            await browser.close()


async def capture_workbench_sequence(dest_dir: Path, repo_root: Path) -> list[str]:
    """Record a live multi-frame sequence of a rich sample Workbench in the Web UI of the profile dev.

    Temporarily writes ``Q1-Board.canvas`` under ``~/.openprogram-dev/samples/coffee-shop-sales/workbenches/``
    and removes it unconditionally in ``finally``. Never creates sessions or touches private user chats.
    """
    from playwright.async_api import async_playwright

    sample_dir = Path.home() / ".openprogram-dev" / "samples" / "coffee-shop-sales"
    if not sample_dir.is_dir():
        return []

    wb_dir = sample_dir / "workbenches"
    wb_dir_existed = wb_dir.exists()
    canvas_path = wb_dir / "Q1-Board.canvas"
    canvas_doc = {
        "nodes": [
            {
                "id": "grp-q1",
                "type": "group",
                "label": "Q1 Sales Workbench",
                "x": -24,
                "y": -34,
                "width": 1150,
                "height": 680,
            },
            {
                "id": "card-chart",
                "type": "file",
                "file": "revenue.png",
                "x": 10,
                "y": 24,
                "width": 450,
                "height": 305,
                "color": "5",
            },
            {
                "id": "card-csv",
                "type": "file",
                "file": "sales_2026.csv",
                "x": 555,
                "y": 24,
                "width": 535,
                "height": 305,
                "color": "4",
            },
            {
                "id": "card-md",
                "type": "file",
                "file": "README.md",
                "x": 10,
                "y": 385,
                "width": 450,
                "height": 230,
            },
            {
                "id": "card-note",
                "type": "text",
                "text": "## Q1 Review\n- Cold brew leads **+34% YoY**\n- Arrange charts, CSVs, docs & notes on one board\n- Drag, connect & open live previews",
                "x": 555,
                "y": 385,
                "width": 535,
                "height": 230,
                "color": "6",
            },
        ],
        "edges": [
            {
                "id": "edge-csv-chart",
                "fromNode": "card-csv",
                "fromSide": "left",
                "toNode": "card-chart",
                "toSide": "right",
                "label": "revenue",
                "color": "5",
            },
            {
                "id": "edge-chart-note",
                "fromNode": "card-chart",
                "fromSide": "bottom",
                "toNode": "card-note",
                "toSide": "left",
                "label": "insights",
                "color": "6",
            },
        ],
    }

    cli = repo_root / ".venv" / "bin" / "openprogram"
    proc = subprocess.run(
        [str(cli), "--profile", "dev", "web", "auth-url", "--base-url", "http://127.0.0.1:18200"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []
    auth_url = proc.stdout.strip().splitlines()[-1].strip()
    if not auth_url.startswith("http"):
        return []

    shutil.rmtree(dest_dir, ignore_errors=True)
    dest_dir.mkdir(parents=True, exist_ok=True)
    frames: list[str] = []

    async def snap(page, count: int = 1) -> None:
        first_path = dest_dir / f"{len(frames) + 1:04d}.jpg"
        await page.screenshot(path=str(first_path), type="jpeg", quality=92)
        frames.append(str(first_path))
        for _ in range(count - 1):
            next_path = dest_dir / f"{len(frames) + 1:04d}.jpg"
            shutil.copyfile(first_path, next_path)
            frames.append(str(next_path))

    async def glide(page, x0: float, y0: float, x1: float, y1: float, steps: int = 10) -> None:
        for k in range(1, steps + 1):
            u = k / steps
            e = u * u * (3 - 2 * u)
            await page.mouse.move(x0 + (x1 - x0) * e, y0 + (y1 - y0) * e)
            await snap(page)

    wb_dir.mkdir(parents=True, exist_ok=True)
    canvas_path.write_text(json.dumps(canvas_doc, indent="\t") + "\n", encoding="utf-8")

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=["--force-color-profile=srgb"])
            try:
                ctx = await browser.new_context(
                    color_scheme="dark",
                    viewport={"width": 1440, "height": 840},
                    device_scale_factor=2,
                )
                flt = _SampleProjectFilter()

                async def route_ws(ws):
                    srv = ws.connect_to_server()
                    ws.on_message(lambda m: srv.send(m))
                    srv.on_message(lambda m: ws.send(out) if (out := flt.filter_frame(m)) is not None else None)

                await ctx.route_web_socket(re.compile(r".*"), route_ws)
                page = await ctx.new_page()
                await page.goto(auth_url, wait_until="domcontentloaded", timeout=20000)
                await page.wait_for_timeout(2400)

                await page.locator("#navHistory").click()
                await page.wait_for_timeout(900)
                await page.get_by_text("Coffee shop sales", exact=True).first.click()
                await page.wait_for_timeout(700)
                await page.locator("#project-tab-workbenches").click()
                await page.wait_for_timeout(900)
                await page.get_by_text("Q1-Board", exact=False).first.click()
                await page.wait_for_selector('[data-node-id="card-note"]', timeout=15000)
                await page.wait_for_timeout(1400)

                await page.evaluate(CURSOR_JS)
                note_box = await page.locator('[data-node-id="card-note"]').bounding_box()
                csv_box = await page.locator('[data-node-id="card-csv"]').bounding_box()

                await snap(page, 18)

                if note_box:
                    cx0 = note_box["x"] - 180
                    cy0 = note_box["y"] + 60
                    nx = note_box["x"] + note_box["width"] * 0.45
                    ny = note_box["y"] + 16
                    await page.mouse.move(cx0, cy0)
                    await glide(page, cx0, cy0, nx, ny, steps=12)
                    await page.mouse.click(nx, ny)
                    await page.wait_for_timeout(150)
                    await snap(page, 6)
                    await page.mouse.down()
                    for k in range(1, 13):
                        u = k / 12
                        e = u * u * (3 - 2 * u)
                        await page.mouse.move(nx + 42 * e, ny + 18 * e)
                        await snap(page)
                    await page.mouse.up()
                    await page.wait_for_timeout(200)
                    await snap(page, 10)
                    cur_x, cur_y = nx + 42, ny + 18
                else:
                    cur_x, cur_y = 600.0, 420.0

                if csv_box:
                    tx = csv_box["x"] + csv_box["width"] * 0.5
                    ty = csv_box["y"] + csv_box["height"] * 0.35
                    await glide(page, cur_x, cur_y, tx, ty, steps=12)
                    await page.mouse.dblclick(tx, ty)
                    await page.wait_for_timeout(900)
                    await snap(page, 22)
            finally:
                await browser.close()
    finally:
        if canvas_path.exists():
            canvas_path.unlink()
        if not wb_dir_existed and wb_dir.exists() and not any(wb_dir.iterdir()):
            wb_dir.rmdir()

    return frames


def _rewrite_media_urls(plan: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Path]]:
    """Map local media paths (or expanded frame directories) onto ``/media/<idx><ext>`` routes."""
    cloned = json.loads(json.dumps(plan))
    media_map: dict[str, Path] = {}
    counter = 0

    def register(path_str: str) -> str:
        nonlocal counter
        p = Path(path_str).resolve()
        route = f"/media/{counter}{p.suffix.lower() or '.jpg'}"
        media_map[route] = p
        counter += 1
        return route

    for scene in cloned["scenes"]:
        media = scene.get("media")
        if isinstance(media, str) and media:
            expanded = _expand_media_entry(media)
            scene["media"] = [register(item) for item in expanded] if len(expanded) > 1 else register(expanded[0])
        elif isinstance(media, list):
            flat: list[str] = []
            for item in media:
                if item:
                    flat.extend(_expand_media_entry(str(item)))
            scene["media"] = [register(item) for item in flat]
    return cloned, media_map


def _start_stage_server(media_map: dict[str, Path]) -> tuple[socketserver.ThreadingTCPServer, int]:
    class StageHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_file(self, path: Path, ctype: str) -> None:
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            req_path = urlparse(self.path).path
            if req_path == "/stage.html":
                self._send_file(STAGE_HTML, "text/html; charset=utf-8")
                return
            if req_path in media_map:
                suffix = media_map[req_path].suffix.lower()
                ctype = "image/png" if suffix == ".png" else "image/jpeg"
                self._send_file(media_map[req_path], ctype)
                return
            if req_path.startswith("/assets/"):
                rel = req_path[len("/assets/"):]
                if rel in {"inter-latin-wght-normal.woff2", "openprogram-app-icon.svg"}:
                    target = ASSETS_DIR / rel
                    ctype = "font/woff2" if rel.endswith(".woff2") else "image/svg+xml"
                    if target.is_file():
                        self._send_file(target, ctype)
                        return
            self.send_error(404)

    class ReusableServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    srv = ReusableServer(("127.0.0.1", 0), StageHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


async def _render_frames(
    stage_plan: dict[str, Any],
    media_map: dict[str, Path],
    frames_dir: Path,
    *,
    theme: str,
    fps: int,
) -> tuple[float, list[str]]:
    from playwright.async_api import async_playwright

    srv, port = _start_stage_server(media_map)
    errors: list[str] = []
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=["--force-color-profile=srgb"])
            try:
                page = await browser.new_page(viewport={"width": 1920, "height": 1080}, device_scale_factor=1)
                page.on("pageerror", lambda e: errors.append(str(e)))
                await page.goto(f"http://127.0.0.1:{port}/stage.html?theme={theme}", wait_until="load")
                await page.evaluate("async (cfg) => { window.initReleaseVideo(cfg); await document.fonts.ready; }", stage_plan)
                await page.wait_for_function(
                    "() => Array.from(document.images).every(img => img.complete)"
                )
                duration = float(await page.evaluate("window.DURATION"))
                total_frames = max(1, int(round(duration * fps)))
                for idx in range(total_frames):
                    t = idx / fps
                    await page.evaluate(f"window.renderAt({t:.6f})")
                    await page.screenshot(path=str(frames_dir / f"{idx + 1:05d}.jpg"), type="jpeg", quality=92)
                    if idx % 180 == 0 or idx == total_frames - 1:
                        print(f"rendered frame {idx + 1}/{total_frames}", flush=True)
                return duration, errors
            finally:
                await browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def _encode_video_and_preview(
    frames_dir: Path,
    plan: dict[str, Any],
    *,
    fps: int,
    out_mp4: Path,
    preview_jpg: Path,
) -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    preview_jpg.parent.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-framerate",
            str(fps),
            "-i",
            str(frames_dir / "%05d.jpg"),
            "-c:v",
            "libx264",
            "-profile:v",
            "high",
            "-level",
            "4.2",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "18",
            "-preset",
            "medium",
            "-movflags",
            "+faststart",
            "-an",
            str(out_mp4),
        ],
        check=True,
    )

    mids = scene_midpoints(plan)
    all_frames = sorted(frames_dir.glob("*.jpg"))
    picks = []
    for ts in mids[:6]:
        f_idx = min(len(all_frames) - 1, max(0, int(round(ts * fps))))
        picks.append(all_frames[f_idx])
    while len(picks) < 6 and all_frames:
        picks.append(all_frames[-1])

    sheet_dir = frames_dir / "sheet"
    sheet_dir.mkdir(exist_ok=True)
    for i, src in enumerate(picks):
        (sheet_dir / f"tile_{i + 1:02d}.jpg").write_bytes(src.read_bytes())

    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(sheet_dir / "tile_%02d.jpg"),
            "-vf",
            "scale=640:360,tile=3x2",
            "-q:v",
            "2",
            str(preview_jpg),
        ],
        check=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render an X-ready 1080p MP4 release promo video.")
    parser.add_argument("tag", nargs="?", default=None, help="Release tag (defaults to v<pyproject version>)")
    parser.add_argument("--since", default=None, help="Previous release tag for velocity stats")
    parser.add_argument("--plan", type=Path, default=None, help="Custom storyboard JSON file")
    parser.add_argument("--write-plan", type=Path, default=None, help="Write resolved storyboard JSON to file")
    parser.add_argument("--capture-dev", action="store_true", help="Capture live sample Workbench footage from a Worker of the profile dev (127.0.0.1:18200)")
    parser.add_argument("--capture-workbench", type=Path, default=None, help="Capture sample Workbench frame sequence into DIR and exit (or combine with render)")
    parser.add_argument("--theme", choices=("dark", "light"), default="dark", help="Stage theme")
    parser.add_argument("--fps", type=int, default=60, help="Frames per second (default: 60)")
    parser.add_argument("--out", type=Path, default=None, help="Output MP4 path (default: promo/openprogram-release-<tag>-x.mp4)")
    parser.add_argument("--preview", type=Path, default=None, help="Output 3x2 preview JPG path")
    args = parser.parse_args(argv)

    if args.capture_workbench and not args.plan:
        wb_frames = asyncio.run(capture_workbench_sequence(args.capture_workbench, REPO_ROOT))
        print(f"captured {len(wb_frames)} workbench frame(s) into {args.capture_workbench}", flush=True)
        return 0 if wb_frames else 1

    tag = args.tag or default_tag(REPO_ROOT)
    out_mp4 = args.out or (REPO_ROOT / "promo" / f"openprogram-release-{tag}-x.mp4")
    preview_jpg = args.preview or (REPO_ROOT / "promo" / f"openprogram-release-{tag}-preview.jpg")

    with tempfile.TemporaryDirectory(prefix="openprogram-release-video-") as tmp:
        tmp_path = Path(tmp)
        captured: list[str] = []
        if args.capture_dev:
            wb_dir = args.capture_workbench or (tmp_path / "wb_frames")
            captured = asyncio.run(capture_workbench_sequence(wb_dir, REPO_ROOT))
            if not captured:
                captured = asyncio.run(_capture_dev_screenshots(tmp_path / "dev_shots", REPO_ROOT))
            print(f"captured {len(captured)} live UI frame(s)", flush=True)

        if args.plan:
            plan = json.loads(args.plan.read_text(encoding="utf-8"))
        else:
            plan = build_default_plan(tag, repo_root=REPO_ROOT, since=args.since, media_paths=captured)

        validate_plan(plan)

        if args.write_plan:
            args.write_plan.parent.mkdir(parents=True, exist_ok=True)
            args.write_plan.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

        stage_plan, media_map = _rewrite_media_urls(plan)
        frames_dir = tmp_path / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)

        duration, errors = asyncio.run(
            _render_frames(stage_plan, media_map, frames_dir, theme=args.theme, fps=args.fps)
        )
        if errors:
            raise RuntimeError(f"stage reported JS errors: {errors[:3]}")

        _encode_video_and_preview(frames_dir, plan, fps=args.fps, out_mp4=out_mp4, preview_jpg=preview_jpg)
        size_mb = out_mp4.stat().st_size / (1024 * 1024)
        print(f"wrote {out_mp4} ({duration:.1f}s @ {args.fps}fps, {size_mb:.2f} MB) and preview {preview_jpg}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
