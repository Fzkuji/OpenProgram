"""How fast a worker answers while a large profile gives it work: one start, measured.

The worker's design (``docs/reference/design/runtime/operations/startup-latency.html``)
says the process that answers the window does no work that grows with the
amount of data. This script checks that from outside, at a size where a
violation shows: it fills a temporary home with a large synthetic user
(``worker_responsiveness_seed``: thousands of conversations, Programs, and
Antigravity, Claude Code and Codex data for the importers), starts a worker
on it on a free port and, for ``--duration`` seconds from the start, records

* when the port answered at all, and ``/healthz`` every 100 ms (each request
  on its own connection, so one slow answer does not hide the next ones);
* the first page as the App loads it once ``/healthz`` answers: ``GET /chat``
  signed in, the socket, and the actions the page sends first
  (``list_sessions``, ``list_projects``, ``get_running_sessions``,
  ``load_session`` of the longest conversation, and when its context count
  shows) and a file tree read;
* the loop stalls the worker logged (``server_runtime/loop_stall.py``).

It prints one JSON line and exits 1 when a ``--budget`` is exceeded or the
first page did not load. Nothing here depends on the platform: the worker is
started from ``--python`` (the development environment, or an installed
runtime's interpreter), and a slow computer is approximated by a wrapper
command given with ``--wrap`` (``taskpolicy -c background`` on macOS), not
inside this script.

    .venv/bin/python -m scripts.testing.worker_responsiveness --scale large --budget healthz_p99_ms=200
    .venv/bin/python -m scripts.testing.worker_responsiveness --home <seeded home> --code <tree> --duration 60

``--code`` puts a source tree first on the worker's ``PYTHONPATH``; a tree
without a built web export serves no ``/chat`` page, so give one that has
``apps/web/out`` or the packaged export (an installed runtime has it).
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

if __package__ in (None, ""):  # run as a file
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.testing import worker_responsiveness_seed as seeding  # noqa: E402

PROFILE = "responsiveness"
#: What the seed wrote, kept in the home so a later run on it opens the same conversation.
SEED_SUMMARY = "responsiveness-seed.json"
#: Ports of the owner's own instances on this computer; never used.
RESERVED_PORTS = frozenset({18100, 18200, 18201})
PROBE_INTERVAL = 0.1
PROBE_TIMEOUT = 15.0
ACTION_TIMEOUT = 120.0
#: Budget names and the result field each one bounds.
BUDGETS = {
    "bind_s": ("bind_s",),
    "healthz_p50_ms": ("healthz", "p50_ms"),
    "healthz_p99_ms": ("healthz", "p99_ms"),
    "healthz_max_ms": ("healthz", "max_ms"),
    "first_page_after_bind_s": ("first_page", "after_bind_s"),
    "list_sessions_s": ("actions", "list_sessions"),
    "list_projects_s": ("actions", "list_projects"),
    "get_running_sessions_s": ("actions", "get_running_sessions"),
    "load_session_s": ("actions", "load_session"),
    "context_stats_s": ("actions", "context_stats"),
    "file_tree_s": ("actions", "project_file_tree"),
    "stall_count": ("stalls", "count"),
    "longest_stall_s": ("stalls", "longest_s"),
}


# Numbers ---------------------------------------------------------------------

def percentile(values: list[float], q: float) -> float | None:
    """The ``q`` quantile (0..1) of ``values``, nearest rank; None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def healthz_summary(rows: list[tuple[float, float, Any]], bound: float | None) -> dict:
    """``rows`` are (sent at, took ms, status or error) from the start. Counted from the bind on;
    a request that failed after the bind counts as the probe's timeout."""
    after = [row for row in rows if bound is not None and row[0] >= bound]
    took = [row[1] if row[2] == 200 else PROBE_TIMEOUT * 1000 for row in after]
    windows: dict[str, list[float]] = {}
    for row, value in zip(after, took):
        windows.setdefault(str(int((row[0] - bound) // 30) * 30), []).append(value)
    return {
        "probes": len(after), "failed": sum(1 for row in after if row[2] != 200),
        "p50_ms": percentile(took, 0.5), "p99_ms": percentile(took, 0.99), "max_ms": max(took, default=None),
        "over_200ms": sum(1 for value in took if value > 200),
        "p99_ms_by_30s_after_bind": {key: percentile(values, 0.99) for key, values in windows.items()},
    }


_STALL = re.compile(r"^(\d\d):(\d\d):(\d\d) WARNING \S*loop_stall: the Worker (has not answered for ([\d.]+)s|answers again)")


def stalls(log: str) -> dict:
    """Loop stalls in a worker log: how many, and the longest (to the second the log is written in)."""
    count = 0
    longest = 0.0
    began: float | None = None
    for line in log.splitlines():
        found = _STALL.match(line)
        if found is None:
            continue
        clock = int(found[1]) * 3600 + int(found[2]) * 60 + int(found[3])
        if found[5] is not None:
            count += 1
            began = clock - float(found[5])
            longest = max(longest, float(found[5]))
        elif began is not None:
            longest = max(longest, (clock - began) % 86400)
            began = None
    return {"count": count, "longest_s": round(longest, 1)}


def over_budget(result: dict, budgets: dict[str, float]) -> list[str]:
    """The budgets ``result`` exceeds, named; a value that was never measured exceeds its budget."""
    exceeded = []
    for name, limit in budgets.items():
        value: Any = result
        for key in BUDGETS[name]:
            value = value.get(key) if isinstance(value, dict) else None
        if value is None or value > limit:
            exceeded.append(f"{name}={value} > {limit}")
    return exceeded


def parse_budgets(items: list[str]) -> dict[str, float]:
    budgets = {}
    for item in items:
        name, _, value = item.partition("=")
        if name not in BUDGETS or not value:
            raise SystemExit(f"unknown budget {item!r}; known: {', '.join(sorted(BUDGETS))}")
        budgets[name] = float(value)
    return budgets


# The worker ------------------------------------------------------------------

def free_port() -> int:
    while True:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port not in RESERVED_PORTS:
            return port


def start_worker(python: str, home: Path, port: int, log: Path, *, code: Path | None, wrap: list[str]):
    environment = seeding.worker_environment(home, PROFILE, base={
        name: value for name, value in os.environ.items()
        if name in {"PATH", "LANG", "USER", "LOGNAME", "SHELL", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR"}})
    scratch = home / "tmp"
    scratch.mkdir(exist_ok=True)
    environment.update({
        "OPENPROGRAM_WEB_PORT": str(port), "TMPDIR": str(scratch), "TEMP": str(scratch), "TMP": str(scratch),
        # Loopback only; a proxy in the caller's environment must not see the probes or the worker.
        "NO_PROXY": "*", "no_proxy": "*",
    })
    if code is not None:
        environment["PYTHONPATH"] = str(code)
    options: dict[str, Any] = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        options["start_new_session"] = True
    handle = log.open("w", encoding="utf-8")
    return subprocess.Popen([*wrap, python, "-u", "-m", "openprogram", "worker", "run"], cwd=home,
                            env=environment, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT,
                            **options)


def stop_worker(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(process.pid, signal.SIGTERM)
        process.wait(15)
    except (OSError, subprocess.TimeoutExpired):
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False)
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
        process.wait(15)


# Measuring -------------------------------------------------------------------

class Probe:
    """``/healthz`` every 100 ms, each on its own thread and connection."""

    def __init__(self, port: int, began: float) -> None:
        self.port, self.began = port, began
        self.rows: list[tuple[float, float, Any]] = []
        self.lock = threading.Lock()
        self.healthy = threading.Event()

    def once(self) -> None:
        sent = time.monotonic()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=PROBE_TIMEOUT)
            connection.request("GET", "/healthz")
            response = connection.getresponse()
            response.read()
            connection.close()
            status: Any = response.status
        except ConnectionRefusedError:
            status = "refused"
        except (socket.timeout, TimeoutError):
            status = "timeout"
        except OSError as error:
            status = type(error).__name__
        with self.lock:
            self.rows.append((round(sent - self.began, 3), round((time.monotonic() - sent) * 1000, 1), status))
        if status == 200:
            self.healthy.set()

    def run(self, until: float, stop: threading.Event) -> None:
        sent = 0
        while not stop.is_set() and time.monotonic() < until:
            threading.Thread(target=self.once, daemon=True).start()
            sent += 1
            stop.wait(max(0.0, self.began + sent * PROBE_INTERVAL - time.monotonic()))

    def bound(self) -> float | None:
        with self.lock:
            answered = [row[0] for row in self.rows if row[2] != "refused"]
        return min(answered) if answered else None


def _await_reply(ws, wanted: set[str], request_id: str | None = None) -> dict:
    deadline = time.monotonic() + ACTION_TIMEOUT
    while True:
        message = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
        if message.get("type") in wanted:
            data = message.get("data")
            if request_id is None or not isinstance(data, dict) or data.get("request_id") in (None, request_id):
                return message


def _context_after(ws, loaded: dict, took: float) -> float | None:
    """Seconds from asking for the conversation until its context count is shown: the frame
    itself when it carries the breakdown, else the ``context_stats`` the worker sends after it."""
    stats = (loaded.get("data") or {}).get("context_stats")
    if isinstance(stats, dict) and isinstance(stats.get("breakdown"), dict):
        return took
    sent = time.monotonic() - took
    deadline = time.monotonic() + ACTION_TIMEOUT
    try:
        while True:
            message = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
            data = message.get("data")
            if (message.get("type") == "chat_response" and isinstance(data, dict)
                    and data.get("type") == "context_stats" and isinstance(data.get("breakdown"), dict)):
                return round(time.monotonic() - sent, 3)
    except TimeoutError:
        return None


def _items(data: Any, key: str) -> list:
    """The rows of a list reply, sent as a list or as ``{key: [...]}``."""
    if isinstance(data, dict):
        data = data.get(key)
    return [item for item in data or [] if isinstance(item, dict)]


def first_page(port: int, state: Path, began: float, probe: Probe, largest: str | None, out: dict) -> None:
    """Load the first page as the App does once ``/healthz`` answers, and time each part."""
    from websockets.sync.client import connect

    if not probe.healthy.wait(ACTION_TIMEOUT * 3):
        out["error"] = "the worker never answered /healthz"
        return
    out["healthz_ok_s"] = round(time.monotonic() - began, 3)
    origin = f"http://127.0.0.1:{port}"
    token_file = state / "web" / "token"
    deadline = time.monotonic() + 30
    while not token_file.is_file() and time.monotonic() < deadline:
        time.sleep(0.1)
    try:
        token = token_file.read_text(encoding="ascii")
        headers = {"Authorization": f"Bearer {token}", "Origin": origin}
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=ACTION_TIMEOUT)
        sent = time.monotonic()
        connection.request("GET", "/chat", headers=headers)
        response = connection.getresponse()
        page = response.read()
        connection.close()
        out["chat_status"] = response.status
        out["chat_s"] = round(time.monotonic() - sent, 3)
        actions: dict[str, float] = {}
        out["actions"] = actions
        sock = socket.create_connection(("127.0.0.1", port), timeout=ACTION_TIMEOUT)
        sent = time.monotonic()
        with connect(f"ws://127.0.0.1:{port}/ws", sock=sock, origin=origin,
                     additional_headers={"Authorization": headers["Authorization"]},
                     open_timeout=ACTION_TIMEOUT, close_timeout=1, max_size=512 * 1024 * 1024) as ws:
            actions["socket"] = round(time.monotonic() - sent, 3)

            def ask(name: str, command: dict, wanted: set[str]) -> dict:
                request_id = str(uuid.uuid4())  # file actions take only a UUID
                sent = time.monotonic()
                ws.send(json.dumps({"action": name, "request_id": request_id, **command}))
                reply = _await_reply(ws, wanted, request_id)
                actions[name] = round(time.monotonic() - sent, 3)
                return reply

            listed = ask("list_sessions", {"history_version": 2, "include_archived": False, "limit": 150},
                         {"sessions_list"})
            projects = ask("list_projects", {}, {"projects_list"})
            ask("get_running_sessions", {}, {"running_sessions"})
            rows = _items(listed.get("data"), "sessions")
            session = largest or (rows[0].get("id") if rows else None)
            if session:
                loaded = ask("load_session", {"session_id": session}, {"session_loaded"})
                actions["context_stats"] = _context_after(ws, loaded, actions["load_session"])
            out["first_page_s"] = round(time.monotonic() - began, 3)
            project = next((item.get("id") for item in _items(projects.get("data"), "projects")
                            if isinstance(item, dict)
                            and item.get("path")), None)
            if project:
                ask("project_file_tree", {"project_id": project, "path": ""},
                    {"project_file_tree_result"})
        out["page_bytes"] = len(page)
    except Exception as error:  # noqa: BLE001 - reported in the result
        out["error"] = f"{type(error).__name__}: {error}"


def measure(python: str, home: Path, *, code: Path | None, wrap: list[str], duration: float,
            largest: str | None) -> dict:
    port = free_port()
    log = home / "worker-responsiveness.log"
    began = time.monotonic()
    process = start_worker(python, home, port, log, code=code, wrap=wrap)
    probe = Probe(port, began)
    stop = threading.Event()
    page: dict = {}
    prober = threading.Thread(target=probe.run, args=(began + duration, stop))
    loader = threading.Thread(target=first_page, args=(port, seeding.state_dir(home, PROFILE), began, probe,
                                                       largest, page), daemon=True)
    prober.start()
    loader.start()
    try:
        while prober.is_alive():
            prober.join(0.5)
            if process.poll() is not None:
                stop.set()
    finally:
        stop.set()
        loader.join(5)
        stop_worker(process)
    text = log.read_text(encoding="utf-8", errors="replace")
    bound = probe.bound()
    result: dict[str, Any] = {
        "port": port, "exit_code": process.returncode, "duration_s": duration,
        "bind_s": bound, "healthz": healthz_summary(sorted(probe.rows), bound),
        "first_page": {
            "healthz_ok_s": page.get("healthz_ok_s"), "chat_status": page.get("chat_status"),
            "chat_s": page.get("chat_s"), "done_s": page.get("first_page_s"),
            "after_bind_s": round(page["first_page_s"] - bound, 3) if page.get("first_page_s") and bound else None,
            "error": page.get("error"),
        },
        "actions": page.get("actions") or {},
        "stalls": stalls(text),
        "startup_steps_ms": {name: int(ms) for name, ms in re.findall(r"\[startup\] (\S+) took (\d+) ms", text)},
    }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--python", default=sys.executable, help="interpreter that runs the worker")
    parser.add_argument("--code", type=Path, help="source tree to put first on the worker's PYTHONPATH")
    parser.add_argument("--home", type=Path, help="a home seeded before (kept); default: a new temporary one")
    parser.add_argument("--scale", default="large", choices=sorted(seeding.SCALES))
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--duration", type=float, default=180.0)
    parser.add_argument("--wrap", default="", help="command the worker runs under, e.g. 'taskpolicy -c background'")
    parser.add_argument("--budget", action="append", default=[], metavar="NAME=VALUE",
                        help=f"exit 1 when exceeded; names: {', '.join(sorted(BUDGETS))}")
    parser.add_argument("--keep", action="store_true", help="keep the temporary home (printed as \"home\")")
    args = parser.parse_args(argv)
    budgets = parse_budgets(args.budget)
    made = args.home is None
    home = Path(tempfile.mkdtemp(prefix="op-responsiveness-")) if made else args.home.resolve()
    summary: dict = {}
    try:
        written = home / SEED_SUMMARY
        if made or not seeding.state_dir(home, PROFILE).is_dir():
            summary = seeding.seed(home, PROFILE, scale=args.scale, seed=args.seed)
            written.write_text(json.dumps(summary), encoding="utf-8")
        elif written.is_file():
            summary = json.loads(written.read_text(encoding="utf-8"))
        largest = summary.get("largest_session_id")
        result = measure(args.python, home, code=args.code, wrap=shlex.split(args.wrap),
                         duration=args.duration, largest=largest)
        result["seed"] = {key: summary.get(key) for key in ("scale", "bytes", "elapsed_seconds")} if summary else None
        if args.keep or not made:
            result["home"] = str(home)
        failed = over_budget(result, budgets)
        if result["first_page"]["error"] or result["first_page"]["chat_status"] != 200:
            failed.append("first page did not load")
        result["over_budget"] = failed
        print(json.dumps(result, sort_keys=True))
        return 1 if failed else 0
    finally:
        if made and not args.keep:
            shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
