"""Capture the trial's page for the active verifier Job, and check saved captures."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import secrets
import subprocess
import struct
import sys
import time
import zlib

from ..types import UpdatePhase

UI_PROTOCOL = 1


def _validate_png(raw, width, height):
    """Validate bounded, non-interlaced 8-bit RGB/RGBA native capture bytes."""
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("invalid PNG signature")
    position, channels, ended = 8, None, False
    compressed = bytearray()
    while position + 12 <= len(raw):
        size = int.from_bytes(raw[position:position + 4], "big")
        kind = raw[position + 4:position + 8]
        payload = raw[position + 8:position + 8 + size]
        end = position + size + 12
        if end > len(raw) or zlib.crc32(kind + payload) != int.from_bytes(raw[end - 4:end], "big"):
            raise ValueError("invalid PNG chunk")
        if position == 8:
            if kind != b"IHDR" or size != 13:
                raise ValueError("invalid PNG header")
            w, h, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", payload)
            if (w, h) != (width, height) or depth != 8 or color not in (2, 6) or (compression, filtering, interlace) != (0, 0, 0):
                raise ValueError("unsupported native PNG dimensions or format")
            channels = 3 if color == 2 else 4
        elif kind == b"IHDR":
            raise ValueError("duplicate PNG header")
        elif kind == b"IDAT":
            compressed.extend(payload)
        elif kind == b"IEND":
            ended = size == 0 and end == len(raw)
            break
        elif not kind[0] & 32 and kind != b"PLTE":
            raise ValueError("unsupported critical PNG chunk")
        position = end
    if not ended or channels is None:
        raise ValueError("incomplete PNG capture")
    stride = width * channels + 1
    decoder = zlib.decompressobj()
    try:
        pixels = decoder.decompress(compressed, stride * height + 1)
    except zlib.error:
        raise ValueError("invalid PNG compression") from None
    if (len(pixels) != stride * height or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            or any(pixels[row] > 4 for row in range(0, len(pixels), stride))):
        raise ValueError("invalid PNG pixel data")


def validate_capture(body, contract):
    keys = {"schema", "nonce", "update_id", "attempt", "check_id", "worker_pid", "identity",
            "observed_at", "screenshot", "accessibility", "cleanup_complete"}
    if "interaction" in contract:
        keys.add("interaction")
    if (not isinstance(body, dict) or set(body) != keys
            or type(body["schema"]) is not int or body["schema"] != UI_PROTOCOL
            or any(body[k] != contract[k] for k in ("nonce", "update_id", "attempt", "check_id", "worker_pid"))
            or type(body["attempt"]) is not int or type(body["worker_pid"]) is not int
            or body["cleanup_complete"] is not True
            or type(body["observed_at"]) not in (int, float) or not math.isfinite(body["observed_at"])
            or not contract["issued_at"] <= body["observed_at"] <= min(time.time(), contract["deadline"])
            or len(json.dumps(body, allow_nan=False).encode()) > contract["max_output_bytes"]):
        raise ValueError("invalid or expired main-window capture")
    identity = body["identity"]
    if "trial_port" in contract:
        if (not isinstance(identity, dict) or set(identity) != {"trial_port", "candidate_sha", "route"}
                or identity["trial_port"] != contract["trial_port"] or identity["candidate_sha"] != contract["candidate_sha"]):
            raise ValueError("page capture does not belong to the trial")
    elif (not isinstance(identity, dict) or set(identity) != {"app_path", "app_pid", "candidate_sha", "window_id",
            "web_contents_id", "renderer_pid", "route", "bounds", "target_id"}
            or identity["app_path"] != "/Applications/OpenProgram.app"
            or identity["candidate_sha"] != contract["candidate_sha"] or identity["route"] != "/s/" + contract["session_id"]
            or any(type(identity[k]) is not int or identity[k] <= 0 for k in ("app_pid", "renderer_pid", "window_id", "web_contents_id"))
            or not isinstance(identity["target_id"], str) or not 1 <= len(identity["target_id"]) <= 128):
        raise ValueError("main-window identity differs from approved scope")
    if "trial_port" not in contract:
        bounds = identity["bounds"]
        if (not isinstance(bounds, dict) or set(bounds) != {"x", "y", "width", "height"}
                or any(type(v) is not int for v in bounds.values()) or not 1 <= bounds["width"] <= 16384
                or not 1 <= bounds["height"] <= 16384):
            raise ValueError("invalid main-window bounds")
    screenshot = body["screenshot"]
    if (not isinstance(screenshot, dict) or set(screenshot) != {"mime_type", "width", "height", "sha256", "data"}
            or screenshot["mime_type"] != "image/png" or not isinstance(screenshot["data"], str)
            or any(type(screenshot[k]) is not int or not 1 <= screenshot[k] <= 16384 for k in ("width", "height"))
            or screenshot["width"] * screenshot["height"] > 32_000_000):
        raise ValueError("invalid screenshot metadata")
    raw = base64.b64decode(screenshot["data"], validate=True)
    if hashlib.sha256(raw).hexdigest() != screenshot["sha256"]:
        raise ValueError("screenshot digest changed")
    _validate_png(raw, screenshot["width"], screenshot["height"])
    ax = body["accessibility"]
    if not isinstance(ax, dict) or not isinstance(ax.get("nodes"), list) or not 1 <= len(ax["nodes"]) <= 10000:
        raise ValueError("accessibility evidence is unavailable")
    if "interaction" in contract:
        step = body["interaction"]
        action = contract["interaction"]
        if action["kind"] == "view":
            if (not isinstance(step, dict) or set(step) != {"kind", "target", "before", "after", "restored"}
                    or {key: step[key] for key in ("kind", "target")} != action
                    or step["before"] not in ("session", "dag") or step["after"] != action["target"]
                    or step["restored"] != step["before"]):
                raise ValueError("UI perspective or restoration differs from the approved operation")
            return
        if (not isinstance(step, dict) or set(step) != {"kind", "delta_y", "before", "after", "restored"}
                or type(step["delta_y"]) is not int
                or {key: step[key] for key in ("kind", "delta_y")} != contract["interaction"]):
            raise ValueError("UI interaction differs from approved action")
        for name in ("before", "after", "restored"):
            metrics = step[name]
            if (not isinstance(metrics, dict) or set(metrics) != {"top", "left", "height", "viewport"}
                    or any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1e9 for v in metrics.values())
                    or not 0 < metrics["viewport"] <= metrics["height"]
                    or metrics["top"] > metrics["height"] - metrics["viewport"]):
                raise ValueError("invalid UI scroll metrics")
        before, after = step["before"], step["after"]
        expected = {**before, "top": max(0, min(before["height"] - before["viewport"], before["top"] + step["delta_y"]))}
        if after != expected or step["restored"] != before:
            raise ValueError("UI scroll or restoration did not match the approved operation")


_PAGE_CAPTURE = """
import base64, json, sys
url = sys.stdin.read().strip()
try:
    from playwright.sync_api import sync_playwright
    driver = sync_playwright().start()
    browser = None
    # A downloaded Chromium (the full browser, then the headless shell), else the user's Chrome or Edge.
    for options in ({"channel": "chromium"}, {}, {"channel": "chrome"}, {"channel": "msedge"}):
        try:
            browser = driver.chromium.launch(headless=True, **options)
            break
        except Exception:
            continue
    if browser is None:
        raise SystemExit(3)
except Exception:
    raise SystemExit(3)
page = browser.new_page(viewport={"width": 1280, "height": 800})
page.goto(url, wait_until="load", timeout=30000)
page.wait_for_selector('[contenteditable="true"]:visible, textarea:visible, .center-empty-btn:visible', timeout=25000)
shot = page.screenshot()
nodes = page.evaluate(\"\"\"() => Array.from(document.querySelectorAll('button,a,textarea,[role],[contenteditable="true"]'))
  .slice(0, 10000).map(el => ({role: el.getAttribute('role') || el.tagName.toLowerCase(),
                               name: (el.getAttribute('aria-label') || el.textContent || '').slice(0, 200)}))\"\"\")
browser.close()
driver.stop()
print(json.dumps({"png": base64.b64encode(shot).decode(), "nodes": nodes or [{"role": "document", "name": ""}]}))
"""


def observe_ui(record, check, grant):
    """A trial has no App window; its page is captured on the trial's port."""
    from openprogram.host.security.backend_endpoint import build_owner_auth_url
    from openprogram.host.security.backend_endpoint import read_active_web_access, read_web_token
    from .system_probe import _probe_system
    from .system_probe import browser_environment, trial_target

    if "interaction" in check:
        raise ValueError("a trial captures the page only")
    target = trial_target(record)
    if target is None:
        raise ValueError("UI checks run in the trial")
    seconds = min(check["timeout_seconds"], grant["deadline"] - time.time())
    if seconds <= 0:
        raise TimeoutError("UI verification deadline expired")
    before = _probe_system(record, record.request.candidate_sha, min(60, seconds), target=target)
    origin = f"http://127.0.0.1:{target.port}"
    access = read_active_web_access(target.state_dir)
    url = build_owner_auth_url(origin, token=read_web_token(target.state_dir), effective_origins=access.effective_origins)
    from openprogram.host.resources import background_browser
    environment = browser_environment(background_browser.folder())
    done = subprocess.run([sys.executable, "-I", "-B", "-c", _PAGE_CAPTURE], input=url, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=seconds, env=environment)
    if done.returncode != 0:
        raise ValueError("the trial's page could not be captured")
    captured = json.loads(done.stdout)
    raw = base64.b64decode(captured["png"])
    width, height = struct.unpack(">II", raw[16:24])
    now = time.time()
    capture = dict(
        schema=UI_PROTOCOL, nonce=secrets.token_hex(32), update_id=record.request.update_id, attempt=record.state.attempt,
        check_id=check["id"], worker_pid=grant["worker_pid"], observed_at=now, cleanup_complete=True,
        identity=dict(trial_port=target.port, candidate_sha=record.request.candidate_sha, route="/chat"),
        screenshot=dict(mime_type="image/png", width=width, height=height, sha256=hashlib.sha256(raw).hexdigest(), data=captured["png"]),
        accessibility=dict(nodes=captured["nodes"]),
    )
    after = _probe_system(record, record.request.candidate_sha, min(60, seconds), target=target)
    if before["worker_pid"] != after["worker_pid"]:
        raise ValueError("worker changed during capture")
    return {"system_gate": after, "observation": {"entry": "ui:main", "status": 200, "content_type": "application/json",
                                                  "body": json.dumps(capture, allow_nan=False), "observed_at": now}}


def validate_observation(observation, record, check, grant):
    body = json.loads(observation["body"])
    contract = dict(nonce=body.get("nonce"), update_id=record.request.update_id, attempt=record.state.attempt,
                    check_id=check["id"], worker_pid=grant["worker_pid"], candidate_sha=record.request.candidate_sha,
                    session_id=record.request.session_id, issued_at=grant["issued_at"], deadline=grant["deadline"],
                    max_output_bytes=check["max_output_bytes"])
    if "interaction" in check:
        contract["interaction"] = check["interaction"]
    if record.state.phase is UpdatePhase.TRIAL:
        contract["trial_port"] = record.state.detail["trial"]["port"]
    validate_capture(body, contract)
    if observation["status"] != 200 or observation["observed_at"] != body["observed_at"]:
        raise ValueError("capture observation changed")
