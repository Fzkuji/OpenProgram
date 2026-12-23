"""Record the development instance's /api and /ws traffic for the scenario paths.

    .venv/bin/python -m scripts.testing.perf.record RAW.json

Read-only: a request other than GET (except the sign-in) is answered here
with an empty 204 and never reaches the Worker, and a socket action is
forwarded only when its name reads (list_, get_, load_ ...). The raw file
holds real titles and text, so it is written outside the repository; the
fixture generator (``synth.py``) takes only shapes from it.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[3]
BASE = "http://127.0.0.1:18200"
READ_ACTIONS = re.compile(r"^(list|get|load|fetch|read|query|search|subscribe|watch|ping|framework_interface_register|project_file_tree|session_worktrees|git_folder_(status|pull_request)|review_scope|turn_history_state)")
# These two write only when they carry a value; without one they read back
# the current mode. A folder size "peek" only reads a cached size.
READ_SHAPED = {"set_permission": {"action", "session_id", "branch_id", "expected_branch_id", "request_id"},
               "set_sandbox": {"action", "session_id", "branch_id", "expected_branch_id", "request_id"}}


def is_read(message: dict) -> bool:
    action = str(message.get("action"))
    if action in READ_SHAPED:
        return set(message) <= READ_SHAPED[action]
    if action == "project_folder_size":
        return message.get("operation", "peek") == "peek"
    return bool(READ_ACTIONS.match(action))


SETTINGS_TABS = ["general", "permissions", "appearance", "providers", "usage", "memory", "machines", "versions",
                 "browser", "channels", "harnesses", "import", "search", "voice"]
ROUTES = ["/agents", "/applications", "/chats", "/functions", "/history", "/mcp", "/memory",
          "/pending", "/plugins", "/programs", "/projects", "/scheduler", "/skills", "/tasks"]


def _auth_url() -> str:
    python = ROOT / ".venv" / "bin" / "openprogram"
    if not python.exists():
        python = Path(sys.executable).with_name("openprogram")
    output = subprocess.check_output(
        [str(python), "--profile", "dev", "web", "auth-url", "--base-url", BASE], text=True)
    return output.strip().splitlines()[-1]


def _session_ids(frames: list[dict]) -> list[str]:
    for frame in frames:
        data = frame.get("data")
        if frame["dir"] != "recv" or not isinstance(data, dict):
            continue
        for value in data.values():
            if isinstance(value, list) and value and isinstance(value[0], dict) and "title" in value[0] and "id" in value[0]:
                return [str(item["id"]) for item in value]
    return []


def record(target: Path) -> None:
    http: list[dict] = []
    frames: list[dict] = []
    dropped: list[str] = []
    started = time.monotonic()

    def stamp() -> float:
        return round(time.monotonic() - started, 3)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1512, "height": 900})

        def on_api(route):
            request = route.request
            path = urlparse(request.url)
            if request.method != "GET" and path.path != "/api/auth/bootstrap":
                dropped.append(f"{request.method} {path.path}")
                http.append({"t": stamp(), "method": request.method, "path": path.path,
                             "query": path.query, "body": request.post_data, "dropped": True})
                return route.fulfill(status=204, body="")
            response = route.fetch()
            body = response.body()
            entry = {"t": stamp(), "method": request.method, "path": path.path, "query": path.query,
                     "status": response.status,
                     "content_type": response.headers.get("content-type", "")}
            if path.path != "/api/auth/bootstrap":
                try:
                    entry["json"] = json.loads(body)
                except ValueError:
                    entry["text_bytes"] = len(body)
            http.append(entry)
            return route.fulfill(response=response, body=body)

        context.route(re.compile(r"^http://127\.0\.0\.1:18200/api/.*"), on_api)

        def on_ws(ws):
            server = ws.connect_to_server()

            def client_message(message):
                try:
                    data = json.loads(message)
                except (TypeError, ValueError):
                    data = None
                action = data.get("action") if isinstance(data, dict) else None
                frames.append({"t": stamp(), "dir": "send", "data": data if data is not None else str(message)[:200]})
                if action and not is_read(data):
                    dropped.append(f"ws {action}")
                    return
                server.send(message)

            def server_message(message):
                try:
                    data = json.loads(message)
                except (TypeError, ValueError):
                    data = {"_binary_or_text": len(message)}
                frames.append({"t": stamp(), "dir": "recv", "data": data})
                ws.send(message)

            ws.on_message(client_message)
            server.on_message(server_message)

        context.route_web_socket(re.compile(r"^ws://127\.0\.0\.1:18200/ws.*"), on_ws)
        page = context.new_page()

        def mark(name: str) -> None:
            frames.append({"t": stamp(), "dir": "mark", "data": name})
            http.append({"t": stamp(), "mark": name})

        mark("cold")
        page.goto(_auth_url(), wait_until="load")
        page.wait_for_timeout(8000)
        mark("settings")
        page.goto(f"{BASE}/settings/general")
        page.wait_for_timeout(3000)
        for tab in SETTINGS_TABS:
            mark(f"settings/{tab}")
            page.goto(f"{BASE}/settings/{tab}")
            page.wait_for_timeout(2000)
        for route in ROUTES:
            mark(route)
            page.goto(f"{BASE}{route}")
            page.wait_for_timeout(2000)
        mark("chat")
        page.goto(f"{BASE}/chat")
        page.wait_for_timeout(4000)
        ids = _session_ids(frames)[:3]
        for index, session_id in enumerate(ids):
            mark(f"open-chat-{index}")
            page.goto(f"{BASE}/s/{session_id}")
            page.wait_for_timeout(4000)
        mark("files")
        files = page.locator('[role=button][data-view="files"]')
        if files.count():
            files.first.click()
            page.wait_for_timeout(3000)
        browser.close()

    target.write_text(json.dumps({"http": http, "frames": frames, "dropped": dropped}, ensure_ascii=False), encoding="utf-8")
    print(f"recorded {len(http)} http, {len(frames)} frames; dropped {sorted(set(dropped))}")


if __name__ == "__main__":
    record(Path(sys.argv[1]))
