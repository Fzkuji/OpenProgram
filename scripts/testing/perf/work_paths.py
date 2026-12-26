"""Drives one real Worker through the paths a person waits for, and counts its work on each.

The Worker is the product's own process on a temporary home
(``work_world``), started through ``work_counter``; the driver speaks to it
as the page does, over HTTP and the socket, and names the path in each
request. A request's work is counted for its path wherever it runs, so what
the Worker does in the background meanwhile, and how busy the machine is,
change nothing.

====================  ========================================================
``start``             from the process's first import until the port is open
``first_page``        what the page asks for on a cold start: 27 reads over
                      HTTP, then its socket and its first actions
``open_short_cold``   a conversation of 4 turns nobody opened since the start
``open_short_warm``   the same one again
``open_long_cold``    a conversation of 1,000 turns, likewise
``open_long_warm``
``graph_long``        its branches with the graph of all its turns, as the History
                      panel shows it and as every page gets it when a branch is named
``warmed_up``         the modules loaded and the Git processes started, by any
                      thread or request, until the code that loads by itself
                      after the first page is in
``list``              the sidebar's list of 250 conversations, again
``search``            one word in all of them
``first_send``        the first message after a start: what a turn does once
``send``              a message in the short conversation, its answer one word
``send_long``         a message in the long one
``tool_step``         a message whose answer first runs one tool
``streamed_reply``    a message whose answer comes in 40 pieces
``idle``              two seconds in which nobody asks for anything
``in_all``            all of the above together with what no path is charged for: a
                      thread of the Worker's own that takes up a request's work, or
                      reads a conversation again while the request waits for it
====================  ========================================================
"""
from __future__ import annotations

from collections.abc import Iterator
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from openprogram.operations.self_update.trial.fake_model import TURN_MARKER
from scripts.testing import worker_responsiveness as responsiveness
from scripts.testing import worker_responsiveness_seed as seeding
from scripts.testing.perf import work_world as world
from scripts.testing.perf.work_counter import EVERYONE, WINDOW_SECONDS

ROOT = Path(__file__).resolve().parents[3]
PATHS = ("start", "first_page", "open_short_cold", "open_short_warm", "open_long_cold", "open_long_warm",
         "graph_long", "list", "warmed_up", "search", "first_send", "send", "tool_step", "streamed_reply", "send_long", "idle", "in_all")
#: Nothing more is counted for a path once it was quiet this long.
QUIET_SECONDS = 0.25
LIMIT_SECONDS = 90.0
IDLE_WINDOWS = 5
#: Of everything together, what grows neither with the time that passes nor with the
#: programs installed beside OpenProgram, which the background looks for and asks.
IN_ALL = ("nodes_read", "files_opened", "bytes_read", "bytes_written", "fsyncs", "git_processes", "frame_bytes")
#: What the page reads on a cold start, in the order the ``cold_start``
#: scenario (``scenarios.py``) records them; ``{sid}`` is the open conversation.
FIRST_READS = (
    "/api/keybindings", "/api/settings?scope=interface", "/api/always-on/pending", "/api/agents", "/api/models/enabled",
    "/api/auth/session", "/api/programs/meta", "/api/questions?session_id={sid}", "/api/system/access/waits?session_id={sid}",
    "/api/sessions/{sid}/context?figures=1", "/api/commands?session_id={sid}", "/api/session/{sid}/native-window",
    "/api/session/{sid}/resources", "/api/chat-folder?session_id={sid}", "/api/versions/notices", "/api/agent_settings",
    "/api/providers/list", "/api/programs/explorer?path=", "/api/plugins", "/api/skills", "/api/mcp/servers",
    "/api/applications", "/api/memory/topics", "/api/memory/timeline", "/api/memory/recent", "/api/memory/core",
    "/api/scheduler/tasks",
)
#: Threads that load the turn's code after the first page.
WARMING = ("provider-warmup", "openprogram-tokenizer-load", "openprogram-functions-warm")
#: The page's own request for its list; the fields are those of ``SESSION_LIST_FIELDS`` (``session-list-requests.ts``).
LIST = {"history_version": 3, "include_archived": False, "limit": 150, "fields": [
    "id", "title", "created_at", "updated_at", "sort_at", "sort_since", "channel", "harness", "model", "account_id",
    "peer", "peer_display", "source", "origin", "agent_id", "preview", "pinned", "archived", "group", "status", "unread",
    "project", "project_id", "machine_id", "not_converted", "app_activity"]}


class Worker:
    """The counted Worker, its page and its model."""

    def __init__(self, home: Path) -> None:
        self.home, self.asked = home, 0
        self.answers = home / "counted"
        self.answers.mkdir()
        self.log = home / "worker.log"
        self.port = responsiveness.free_port()
        environment = seeding.worker_environment(home, world.PROFILE, base={
            name: value for name, value in os.environ.items()
            if name in {"PATH", "LANG", "USER", "LOGNAME", "SHELL", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR"}})
        scratch = home / "tmp"
        scratch.mkdir()
        environment.update({
            "OPENPROGRAM_WEB_PORT": str(self.port), "PYTHONPATH": str(ROOT), "OPENPROGRAM_NO_WEB": "1",
            "TMPDIR": str(scratch), "TEMP": str(scratch), "TMP": str(scratch), "NO_PROXY": "*", "no_proxy": "*",
            "PYTHONHASHSEED": "0",  # sets are walked in the same order in every run
        })
        with self.log.open("w", encoding="utf-8") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-u", "-m", "scripts.testing.perf.work_counter", str(self.answers), "worker", "run"],
                cwd=home, env=environment, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, text=True,
                start_new_session=True)
        self.socket = None
        self.frames: list[dict] = []
        self.arrived = threading.Condition()

    # -- the counters ------------------------------------------------------
    def counted(self, path: str, *, quiet: float = QUIET_SECONDS, windows: bool = False,
                over: tuple[str, ...] = (), apart: bool = False) -> dict:
        """What was counted for ``path`` once it is quiet and the threads ``over`` have
        ended: ``{metric: {contributor: count}}``."""
        request = {"path": path, "quiet": quiet, "limit": LIMIT_SECONDS, "windows": windows,
                   "over": list(over), "apart": apart}
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        answer = self.answers / f"{self.asked}.json"
        self.asked += 1
        deadline = time.monotonic() + LIMIT_SECONDS + 10
        while not answer.exists():
            self._alive(deadline, f"the counts of {path}")
            time.sleep(0.01)
        found = json.loads(answer.read_text(encoding="utf-8"))
        if found["settled"] is False:
            raise RuntimeError(f"{path} was still at work after {LIMIT_SECONDS:.0f} s")
        return found if windows else found["counts"]

    def _alive(self, deadline: float, waiting_for: str) -> None:
        if self.process.poll() is None and time.monotonic() < deadline:
            return
        if self.process.poll() is None and hasattr(signal, "SIGUSR1"):
            self.process.send_signal(signal.SIGUSR1)  # writes every thread's stack to its log
            time.sleep(1)
        state = "ended" if self.process.poll() is not None else "did not answer"
        tail = self.log.read_text(encoding="utf-8", errors="replace")[-6000:]
        raise RuntimeError(f"the Worker {state} while the check waited for {waiting_for}:\n{tail}")

    # -- the page ----------------------------------------------------------
    def wait_until_open(self) -> None:
        deadline = time.monotonic() + LIMIT_SECONDS
        while True:
            try:
                if self.get("/healthz", None) == 200:
                    return
            except OSError:
                pass
            self._alive(deadline, "its port")
            time.sleep(0.03)

    def _headers(self, path: str | None) -> dict[str, str]:
        headers = {"Origin": f"http://127.0.0.1:{self.port}"}
        if path is not None:
            token = (seeding.state_dir(self.home, world.PROFILE) / "web" / "token").read_text(encoding="ascii")
            headers.update({"Authorization": f"Bearer {token}", "X-Work-Path": path})
        return headers

    def get(self, url: str, path: str | None) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=LIMIT_SECONDS)
        try:
            connection.request("GET", url, headers=self._headers(path))
            response = connection.getresponse()
            response.read()
            return response.status
        finally:
            connection.close()

    def connect(self, path: str) -> None:
        from websockets.sync.client import connect

        headers = self._headers(path)
        self.socket = connect(f"ws://127.0.0.1:{self.port}/ws", origin=headers.pop("Origin"),
                              additional_headers=headers, max_size=None, open_timeout=LIMIT_SECONDS, close_timeout=1)

        def read() -> None:
            from websockets.exceptions import ConnectionClosed
            try:
                for text in self.socket:
                    with self.arrived:
                        self.frames.append(json.loads(text))
                        self.arrived.notify_all()
            except ConnectionClosed:
                pass
        threading.Thread(target=read, daemon=True).start()

    def ask(self, path: str, action: str, reply: str, over=None, **fields) -> dict:
        """Send ``action`` for ``path`` and wait for its ``reply`` (``over`` tells it from others of its type)."""
        request = str(uuid.uuid4())
        over = over or (lambda data: not isinstance(data, dict) or data.get("request_id") in (None, request))
        with self.arrived:
            self.frames.clear()
        self.socket.send(json.dumps({"action": action, "request_id": request, "work_path": path, **fields}))
        deadline = time.monotonic() + LIMIT_SECONDS
        with self.arrived:
            while True:
                for frame in self.frames:
                    if frame.get("type") == reply and over(frame.get("data")):
                        return frame
                    if frame.get("type") in {"operation_error", "action_error", "error"}:
                        raise RuntimeError(f"{action} for {path} was refused: {json.dumps(frame)[:400]}")
                self._alive(deadline, f"{reply} for {path}")
                self.arrived.wait(1.0)

    def turn(self, path: str, session: str, text: str) -> None:
        def over(data: dict) -> bool:
            if data.get("type") == "error":
                raise RuntimeError(f"the turn of {path} failed: {json.dumps(data)[:400]}")
            return data.get("type") == "result"
        self.ask(path, "chat", "chat_response", over, session_id=session, text=text,
                 client_request_id=str(uuid.uuid4()))

    def stop(self) -> None:
        if self.socket is not None:
            self.socket.close()
        responsiveness.stop_worker(self.process)


def _first_page(worker: Worker) -> None:
    path = "first_page"
    worker.connect(path)
    worker.ask(path, "list_projects", "projects_list")
    worker.ask(path, "list_sessions", "sessions_list", **LIST)
    worker.ask(path, "get_running_sessions", "running_sessions")
    worker.ask(path, "load_session", "session_loaded", session_id=world.FIRST, history_version=3)
    worker.ask(path, "list_branches", "branches_list", over=lambda _data: True, session_id=world.FIRST)
    answered = {url: worker.get(url.format(sid=world.FIRST), path) for url in FIRST_READS}
    if refused := {url: status for url, status in answered.items() if status not in (200, 204)}:
        raise RuntimeError(f"the first page asks for these (FIRST_READS), which were not answered: {refused}")


def _idle(windows: list[dict]) -> dict:
    """The lowest of the last windows: what goes on all the time, not what the last turn left to do."""
    windows = windows[-IDLE_WINDOWS:]
    lowest: dict[str, dict] = {}
    for metric in sorted({metric for window in windows for metric in window}):
        lowest[metric] = min((window.get(metric, {}) for window in windows), key=lambda by: sum(by.values()))
    return lowest


def measure() -> Iterator[tuple[str, dict]]:
    """``(path, {metric: {contributor: count}})`` as each path is over."""
    home = Path(tempfile.mkdtemp(prefix="openprogram-work-")).resolve()
    with world.Model() as model:
        worker = None
        try:
            world.seed(home, model.base_url)
            worker = Worker(home)
            worker.wait_until_open()
            yield "start", worker.counted("start", quiet=0)
            _first_page(worker)
            yield "first_page", worker.counted("first_page")
            for session, name in ((world.SHORT, "open_short"), (world.LONG, "open_long")):
                for state in ("cold", "warm"):
                    path = f"{name}_{state}"
                    worker.ask(path, "load_session", "session_loaded", session_id=session, history_version=3)
                    yield path, worker.counted(path)
            # Larger than one frame may be, so it comes in parts.
            worker.ask("graph_long", "list_branches", "history_fragment", over=lambda part: part["final"],
                       session_id=world.LONG, graph_visible=True)
            yield "graph_long", worker.counted("graph_long")
            worker.socket.send(json.dumps({"action": "list_branches", "session_id": world.LONG, "graph_visible": False,
                                           "work_path": "(waiting)"}))
            worker.ask("list", "list_sessions", "sessions_list", **LIST)
            yield "list", worker.counted("list")
            # Found by the index, which the bulk process fills after the start.
            deadline = time.monotonic() + LIMIT_SECONDS
            while not (worker.ask("(waiting)", "search_messages", "search_results", query=world.SEARCHED)
                       ["data"].get("results")):
                worker._alive(deadline, "the search index")
                time.sleep(0.3)
            # A Worker that just started loads the turn's code by itself after the first page.
            # Whether a message comes sooner is the machine's doing, so none does here.
            everything = worker.counted(EVERYONE, quiet=0, over=WARMING)
            # The other counts go on growing for as long as the Worker is up.
            yield "warmed_up", {metric: everything[metric] for metric in ("modules_total", "git_processes")}
            worker.ask("search", "search_messages", "search_results", query=world.SEARCHED)
            yield "search", worker.counted("search")
            for path, session, text in (
                    ("first_send", world.CHAT, "hello"), ("send", world.CHAT, "hello again"),
                    ("tool_step", world.CHAT, f"{TURN_MARKER} look at the folder"),
                    ("streamed_reply", world.CHAT, world.STREAM_MARK), ("send_long", world.LONG, "hello")):
                worker.turn(path, session, text)
                yield path, worker.counted(path)
            time.sleep(IDLE_WINDOWS * WINDOW_SECONDS)
            yield "idle", _idle(worker.counted("idle", quiet=0, windows=True)["windows"])
            everything = worker.counted(EVERYONE, quiet=0, apart=True)
            yield "in_all", {metric: everything[metric] for metric in IN_ALL if metric in everything}
        finally:
            if worker is not None:
                worker.stop()
            shutil.rmtree(home, ignore_errors=True)
