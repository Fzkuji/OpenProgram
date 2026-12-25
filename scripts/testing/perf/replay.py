"""The Worker, replayed inside the browser: no process, no port.

Playwright routing answers every request of the page. Static files come
from a Web export directory (``out-profiling/``) with the Worker's own
fallbacks (``frontend.py``); ``/api/*`` replies come from the recorded
fixture, with the generated lists from ``world.py``; ``/ws`` is a routed
socket that answers each action the way the Worker does. Every request the
page sends is counted, so a scenario can read how many it caused.
"""
from __future__ import annotations

import copy
import json
import mimetypes
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from openprogram.interfaces.server.ws_errors import safe_operation_metadata

from .sanitize import http_key
from .world import World

ORIGIN = "http://perf.localhost"
SESSION_ID = re.compile(r"local_[0-9a-f-]{36}")
EMPTY_PAGE = b"<!doctype html><title>page</title><body><p>page</p></body>"


@dataclass
class Backend:
    out: Path
    world: World
    http_log: list[tuple[float, str, str]] = field(default_factory=list)
    ws_log: list[tuple[float, str]] = field(default_factory=list)
    unhandled: set[str] = field(default_factory=set)
    sockets: list = field(default_factory=list)

    def __post_init__(self) -> None:
        self.http = self.world.fixture["http"]
        self.ws = self.world.fixture["ws"]
        self._files: dict[str, tuple[bytes, str]] = {}

    # -- static ---------------------------------------------------------
    def _file(self, path: Path) -> tuple[bytes, str] | None:
        key = str(path)
        if key not in self._files:
            if not path.is_file():
                return None
            kind = mimetypes.guess_type(path.name)[0] or (
                "text/plain" if path.suffix == ".txt" else "application/octet-stream")
            if path.suffix == ".js":
                kind = "application/javascript"
            self._files[key] = (path.read_bytes(), kind)
        return self._files[key]

    def static(self, path: str) -> tuple[bytes, str, int]:
        rel = path.strip("/")
        if not rel:
            rel = "chat"
        candidates = [self.out / rel, self.out / rel / "index.html", self.out / f"{rel}.html"]
        for candidate in candidates:
            found = self._file(candidate)
            if found:
                return found[0], found[1], 200
        if Path(rel).suffix and not rel.endswith(".html"):
            return b"not found", "text/plain", 404
        parts = [part for part in rel.split("/") if part]
        while parts:
            found = self._file(self.out / ("/".join(parts) + ".html"))
            if found:
                return found[0], found[1], 200
            parts.pop()
        found = self._file(self.out / "chat.html")
        assert found, f"{self.out} has no chat.html"
        return found[0], found[1], 200

    # -- http -------------------------------------------------------------
    def api(self, method: str, path: str, query: str, body: str | None) -> tuple[int, object]:
        if path == "/api/auth/session":
            return 204, None
        if path == "/api/chat/rewind_marks":
            return 200, {"marks": []}
        if path.endswith("/branches/tokens"):
            return 200, {"branches": []}
        if method != "GET":
            return 200, {"ok": True}
        activity = self.world.activity.answer(path, query)
        if activity is not None:
            return 200, activity
        key = http_key(path, query)
        entry = self.http.get(key) or self.http.get(key.split("?", 1)[0])
        if entry is None:
            self.unhandled.add(f"GET {key}")
            return 404, {"detail": "not recorded"}
        reply = entry["json"]
        session = SESSION_ID.search(path) or SESSION_ID.search(query)
        if session:
            reply = json.loads(json.dumps(reply).replace("{sid}", session.group(0)))
        return entry["status"], reply

    def route(self, route) -> None:
        request = route.request
        url = urlparse(request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            # Web tabs and anything else off the App's origin: a small page.
            self.http_log.append((time.monotonic(), "external", url.netloc))
            route.fulfill(status=200, body=EMPTY_PAGE, headers={"content-type": "text/html"})
            return
        if url.path.startswith("/api/"):
            self.http_log.append((time.monotonic(), request.method, url.path))
            status, reply = self.api(request.method, url.path, url.query, request.post_data)
            if status == 204:
                route.fulfill(status=204, body="")
            else:
                route.fulfill(status=status, body=json.dumps(reply), headers={"content-type": "application/json"})
            return
        body, kind, status = self.static(url.path)
        route.fulfill(status=status, body=body, headers={"content-type": kind, "cache-control": "no-cache"})

    # -- socket -----------------------------------------------------------
    def reply(self, message: dict) -> list[dict]:
        world = self.world
        action = message.get("action")
        request_id = message.get("request_id")
        session = message.get("session_id") or ""
        if action == "list_sessions":
            return [world.sessions_list()]
        if action == "list_projects":
            frame = world.projects_list(session)
            identifier = safe_operation_metadata(request_id)
            if identifier is not None:
                frame["data"].update(request_id=identifier, action=action)
            return [frame]
        if action == "get_running_sessions":
            return [{"type": "running_sessions", "data": {"sessions": []}}]
        if action == "load_session":
            if any(message.get(key) for key in ("history_before", "history_after", "history_around", "history_latest")):
                return [world.history_page(session, message, request_id)]
            frames = [world.session_loaded(session, request_id)]
            stats = self.ws.get("unsolicited", {}).get("context_stats")
            if stats:
                stats = copy.deepcopy(stats)
                stats["data"]["session_id"] = session
                frames.append(stats)
            return frames
        if action == "changes_since":
            # Nothing changes while a scenario runs: the page reads nothing again.
            return [{"type": "changes_since", "data": {"complete": True, "changes": []}}]
        if action == "my_devices_view":
            return [{"type": "my_devices_view", "data": {"request_id": request_id, "action": action, "devices": [],
                                                         "questions": [], "news": [], "removed_by": ""}}]
        if action == "list_branches":
            return [world.branches_list(session)]
        if action == "get_session_glance":
            return [{"type": "session_glance", "data": {
                "turns": 1, "prompt": "", "reply": "", "started_at": None, "completed_at": None, "tool": None,
                "steps": None, "question": "", "session_id": session, "request_id": request_id, "action": action}}]
        if action == "project_file_tree":
            return [world.file_tree(message)]
        recorded = self.ws.get("replies", {}).get(action)
        if recorded:
            frames = copy.deepcopy(recorded)
            for frame in frames:
                data = frame.get("data")
                if isinstance(data, dict):
                    if "request_id" in data:
                        data["request_id"] = request_id
                    if "session_id" in data and session:
                        data["session_id"] = session
            return frames
        if action in ("framework_interface_register", "set_window_hidden", "mark_session_read",
                      "set_attended", "reminder_shown", "webtab_register", "predict_next_prompt"):
            return []
        if action == "project_folder_size":
            return [{"type": "project_folder_size_result", "data": {
                "request_id": request_id, "action": action, "project_id": message.get("project_id"),
                "path": message.get("path", ""), "status": "ready", "size": 4096, "files": 8}}]
        if request_id:
            # A correlated action the walk did not record: a ready, empty answer.
            self.unhandled.add(f"ws {action}")
            return [{"type": f"{action}_result", "data": {"request_id": request_id, "action": action,
                                                         "status": "ready", "session_id": session or None}}]
        self.unhandled.add(f"ws {action}")
        return []

    def socket(self, ws) -> None:
        self.sockets.append(ws)

        def on_message(message) -> None:
            if message == "ping":
                # The Worker answers the page's liveness ping. Left unanswered,
                # a wake check (focus, visibility) drops the socket after 2 s
                # and the reconnect's catch-up reads inflate the counts.
                ws.send(json.dumps({"type": "pong"}))
                return
            try:
                data = json.loads(message)
            except (TypeError, ValueError):
                return
            if not isinstance(data, dict):
                return
            self.ws_log.append((time.monotonic(), str(data.get("action"))))
            for frame in self.reply(data):
                ws.send(json.dumps(frame))

        ws.on_message(on_message)
        for frame in self.ws["connect"]:
            ws.send(json.dumps(frame))

    def push(self, frames: list[dict]) -> None:
        for ws in self.sockets:
            for frame in frames:
                ws.send(json.dumps(frame))

    def install(self, context) -> None:
        context.route("**/*", self.route)
        context.route_web_socket(re.compile(r"^wss?://perf\.localhost/ws.*"), self.socket)

    def requests_since(self, since: float) -> dict[str, list[str]]:
        """What counts_since counted, by name: printed when a step goes over budget."""
        return {
            "api": [f"{method} {path}" for t, method, path in self.http_log
                    if t >= since and method != "external" and not path.startswith("/api/performance/")],
            "ws": [action for t, action in self.ws_log if t >= since],
        }

    def counts_since(self, since: float) -> dict[str, int]:
        # The page's own slow-frame reports (lib/performance/frame-watch.ts)
        # follow how fast this machine is, not what the step asked for.
        api = sum(1 for t, method, path in self.http_log
                  if t >= since and method != "external" and not path.startswith("/api/performance/"))
        external = sum(1 for t, method, _ in self.http_log if t >= since and method == "external")
        ws = sum(1 for t, _ in self.ws_log if t >= since)
        return {"api": api, "ws": ws, "external": external}


def query_value(query: str, name: str) -> str | None:
    values = parse_qs(query).get(name)
    return values[0] if values else None
