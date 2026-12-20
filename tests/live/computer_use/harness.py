"""Fixed Computer Use task suite and reproducible baseline harness (Work Order B2).

Every fixed task invokes ``computer_use.tool.run(call, session)`` directly without an LLM
in the loop and checks ground-truth external state (disk files, local HTTP server
submissions/events, window titles, foreground app) rather than trusting the tool's own
success text.

Privacy contract: reports and round records never persist screen text, URLs, typed text,
file contents, or tokens—only task identifiers, counts, recovery categories, sanitized
error codes, and timings.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs, urlparse
import uuid

from openprogram.runtime.agent.tool_execution import ToolReturn

PAGES_DIR = Path(__file__).resolve().parent / "pages"
SESSION_PREFIX = "cu-live-"
DEFAULT_ROUNDS = 20

FIXED_TASK_NAMES: tuple[str, ...] = (
    "finder_rename",
    "user_chrome_form",
    "vscode_chinese_save",
    "system_file_dialog",
    "electron_mini_app",
    "builtin_browser_form_and_sleep",
)

VSCODE_EXPECTED_CHINESE_LINES: tuple[str, str] = (
    "第一行中文测试：桌面自动操作验证",
    "第二行中文测试：保存内容逐字核对",
)

ToolRunner = Callable[[dict[str, Any], str], ToolReturn]

_KNOWN_ERROR_CODES = frozenset({
    "BAD_ARGUMENT",
    "UNKNOWN_ACTION",
    "UNKNOWN_TARGET",
    "ELEMENT_GONE",
    "TIMEOUT",
    "SCREEN_BUSY",
    "PERMISSION_MISSING",
    "OUTCOME_UNKNOWN",
    "NOT_SUPPORTED",
    "DEPENDENCY_MISSING",
    "MACHINE_UNREACHABLE",
    "UNAVAILABLE",
    "DUPLICATE_SUBMISSION",
    "VERIFICATION_FAILED",
    "FOREGROUND_STOLEN",
    "TOOL_ERROR",
    "EXCEPTION",
})

_RECOVERY_KINDS = ("reconnect", "wake_page", "auto_read", "busy_screenshot")


def sanitize_error_code(raw: str | BaseException | None) -> str:
    """Reduce an arbitrary error string/exception to a privacy-safe category code.

    Never returns screen contents, URLs, typed text, file paths, or tokens.
    """
    if raw is None:
        return ""
    if isinstance(raw, BaseException):
        cls_name = type(raw).__name__
        text = str(raw)
    else:
        cls_name = ""
        text = str(raw)
    upper = text.upper()
    for code in _KNOWN_ERROR_CODES:
        if code in upper:
            return code
    match = re.match(r"^\s*([A-Z][A-Z0-9_]{2,31})\s*:", text)
    if match:
        return match.group(1)
    if "not installed" in text.lower() or "unavailable" in text.lower():
        return "UNAVAILABLE"
    if "timeout" in text.lower() or "timed out" in text.lower():
        return "TIMEOUT"
    if cls_name:
        safe_cls = re.sub(r"[^A-Za-z0-9_]", "", cls_name)
        if safe_cls:
            return f"EXC_{safe_cls.upper()}"
    return "TOOL_ERROR"


def percentile(values: list[float], p: float) -> float | None:
    """Compute percentile ``p`` (0..100) using linear interpolation on sorted values."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (max(0.0, min(100.0, p)) / 100.0) * (len(ordered) - 1)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return round(ordered[low], 3)
    weight = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * weight, 3)


def default_tool_runner(call: dict[str, Any], session: str) -> ToolReturn:
    """Invoke ``computer_use.tool.run`` directly without an LLM."""
    from openprogram.programs.tools.computer_use.computer_use import tool

    return tool.run(call, session)


def _optional_trace_module():
    """Return B1 ``computer_use.trace`` when available, otherwise ``None``."""
    try:
        from openprogram.programs.tools.computer_use.computer_use import trace
        return trace
    except ImportError:
        return None


def detect_recoveries(result: ToolReturn | None, extra: list[str] | None = None) -> list[str]:
    """Extract automatic recovery kinds observed during a call."""
    found: list[str] = []
    if extra:
        for item in extra:
            if item and item not in found:
                found.append(str(item))
    if result is None:
        return found
    data = result.json_data
    candidates: list[Any] = []
    if isinstance(data, dict):
        candidates.append(data)
    elif isinstance(data, list):
        candidates.extend(item for item in data if isinstance(item, dict))
    for item in candidates:
        rec = item.get("recovered")
        if isinstance(rec, str) and rec.strip():
            if rec.strip() not in found:
                found.append(rec.strip())
        elif isinstance(rec, (list, tuple)):
            for part in rec:
                token = str(part).strip()
                if token and token not in found:
                    found.append(token)
    text_lower = (result.text or "").lower()
    for kind in _RECOVERY_KINDS:
        if f"recovered={kind}" in text_lower and kind not in found:
            found.append(kind)
    if "asleep" in text_lower and "reloaded" in text_lower and "wake_page" not in found:
        found.append("wake_page")
    return found


def extract_tab_id(result: ToolReturn) -> str:
    """Extract a tab identifier from a browser ``ToolReturn``."""
    data = result.json_data
    if isinstance(data, dict):
        tab = str(data.get("tab") or "").strip()
        if tab:
            return tab
        opened = data.get("opened")
        if isinstance(opened, list) and opened and isinstance(opened[0], dict):
            tab = str(opened[0].get("tab") or "").strip()
            if tab:
                return tab
    elif isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict):
                tab = str(entry.get("tab") or "").strip()
                if tab:
                    return tab
    text = result.text or ""
    match = re.search(r"\btab\s+([A-Za-z0-9_-]+)\b", text)
    if match:
        return match.group(1)
    return ""


def extract_element_index(
    tree_text: str,
    *,
    label_pattern: str = "",
    role_pattern: str = "",
) -> int | None:
    """Parse an indexed accessibility tree line produced by ``AppProvider``."""
    label_re = re.compile(label_pattern, re.IGNORECASE) if label_pattern else None
    role_re = re.compile(role_pattern, re.IGNORECASE) if role_pattern else None
    for line in (tree_text or "").splitlines():
        match = re.match(r"^\s*(\d+)\s+(.+)$", line)
        if not match:
            continue
        idx = int(match.group(1))
        body = match.group(2)
        if role_re and not role_re.search(body):
            continue
        if label_re and not label_re.search(body):
            continue
        return idx
    return None


@dataclass
class RoundOutcome:
    """Outcome of a single fixed-task round (privacy-safe)."""

    round_index: int
    ok: bool
    duration_ms: float
    recovered: list[str] = field(default_factory=list)
    error_code: str = ""
    duplicate_submission: bool = False
    skipped: bool = False
    skip_reason: str = ""

    @property
    def first_try_ok(self) -> bool:
        return self.ok and not self.skipped and not self.recovered

    @property
    def recovered_ok(self) -> bool:
        return self.ok and not self.skipped

    def to_dict(self) -> dict[str, Any]:
        return {
            "round": self.round_index,
            "ok": self.ok,
            "first_try_ok": self.first_try_ok,
            "recovered_ok": self.recovered_ok,
            "recovered": list(self.recovered),
            "duration_ms": round(self.duration_ms, 3),
            "error_code": self.error_code,
            "duplicate_submission": self.duplicate_submission,
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
        }


@dataclass
class TaskSummary:
    """Aggregated baseline metrics for one fixed task."""

    task: str
    total_rounds: int
    status: str  # "ok" | "skipped"
    skip_reason: str = ""
    rounds: list[RoundOutcome] = field(default_factory=list)

    @property
    def completed_rounds(self) -> int:
        return sum(1 for r in self.rounds if not r.skipped)

    @property
    def skipped_rounds(self) -> int:
        if self.status == "skipped" and not self.rounds:
            return self.total_rounds
        return sum(1 for r in self.rounds if r.skipped)

    @property
    def first_try_success_rate(self) -> float | None:
        done = [r for r in self.rounds if not r.skipped]
        if not done or self.status == "skipped":
            return None
        return round(sum(1 for r in done if r.first_try_ok) / len(done), 4)

    @property
    def recovered_success_rate(self) -> float | None:
        done = [r for r in self.rounds if not r.skipped]
        if not done or self.status == "skipped":
            return None
        return round(sum(1 for r in done if r.recovered_ok) / len(done), 4)

    @property
    def p50_ms(self) -> float | None:
        durations = [r.duration_ms for r in self.rounds if not r.skipped]
        return percentile(durations, 50.0)

    @property
    def p95_ms(self) -> float | None:
        durations = [r.duration_ms for r in self.rounds if not r.skipped]
        return percentile(durations, 95.0)

    @property
    def duplicate_submissions(self) -> int:
        return sum(1 for r in self.rounds if r.duplicate_submission)

    @property
    def recovery_counts(self) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for r in self.rounds:
            for kind in r.recovered:
                counts[kind] += 1
        return dict(sorted(counts.items()))

    @property
    def error_counts(self) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for r in self.rounds:
            if not r.ok and not r.skipped and r.error_code:
                counts[r.error_code] += 1
        return dict(sorted(counts.items()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "status": self.status,
            "skip_reason": self.skip_reason,
            "total_rounds": self.total_rounds,
            "completed_rounds": self.completed_rounds,
            "skipped_rounds": self.skipped_rounds,
            "first_try_success_rate": self.first_try_success_rate,
            "recovered_success_rate": self.recovered_success_rate,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "recoveries": self.recovery_counts,
            "error_codes": self.error_counts,
            "duplicate_submissions": self.duplicate_submissions,
        }


class BaselineReport:
    """Collects per-task summaries and writes a reproducible JSON baseline report."""

    def __init__(self, *, rounds_per_task: int = DEFAULT_ROUNDS, platform_name: str = sys.platform) -> None:
        self.rounds_per_task = rounds_per_task
        self.platform = platform_name
        self.tasks: dict[str, TaskSummary] = {}

    def record(self, summary: TaskSummary) -> TaskSummary:
        self.tasks[summary.task] = summary
        return summary

    def record_skipped(self, task: str, reason: str, *, rounds: int | None = None) -> TaskSummary:
        summary = TaskSummary(
            task=task,
            total_rounds=rounds if rounds is not None else self.rounds_per_task,
            status="skipped",
            skip_reason=reason,
        )
        return self.record(summary)

    def to_dict(self) -> dict[str, Any]:
        completed = [t for t in self.tasks.values() if t.status == "ok" and t.completed_rounds > 0]
        skipped = [t.task for t in self.tasks.values() if t.status == "skipped"]
        all_rounds = [r for t in completed for r in t.rounds if not r.skipped]
        overall_first = (
            round(sum(1 for r in all_rounds if r.first_try_ok) / len(all_rounds), 4)
            if all_rounds
            else None
        )
        overall_recovered = (
            round(sum(1 for r in all_rounds if r.recovered_ok) / len(all_rounds), 4)
            if all_rounds
            else None
        )
        all_durations = [r.duration_ms for r in all_rounds]
        return {
            "schema_version": 1,
            "platform": self.platform,
            "rounds_per_task": self.rounds_per_task,
            "overall": {
                "tasks_completed": len(completed),
                "tasks_skipped": len(skipped),
                "skipped_tasks": sorted(skipped),
                "total_completed_rounds": len(all_rounds),
                "first_try_success_rate": overall_first,
                "recovered_success_rate": overall_recovered,
                "p50_ms": percentile(all_durations, 50.0),
                "p95_ms": percentile(all_durations, 95.0),
                "duplicate_submissions": sum(t.duplicate_submissions for t in self.tasks.values()),
            },
            "tasks": {name: self.tasks[name].to_dict() for name in sorted(self.tasks)},
        }

    def write_json(self, destination: str | Path) -> Path:
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".cu-baseline-", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return target


class LocalFixtureServer:
    """Deterministic local HTTP fixture server for browser and Electron tasks.

    Serves HTML pages from ``pages/`` and records form submissions, wake pings, and
    Electron interaction events per ``round_id`` without touching the external network.
    """

    def __init__(self, pages_dir: Path = PAGES_DIR) -> None:
        self.pages_dir = Path(pages_dir)
        self._lock = threading.Lock()
        self._submissions: list[dict[str, Any]] = []
        self._wake_pings: list[dict[str, Any]] = []
        self._electron_events: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("LocalFixtureServer is not running")
        return int(self._server.server_address[1])

    def url(self, path: str) -> str:
        suffix = path if path.startswith("/") else f"/{path}"
        return f"http://127.0.0.1:{self.port}{suffix}"

    def start(self) -> "LocalFixtureServer":
        if self._server is not None:
            return self
        fixture = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_html(self, body: str, status: int = 200) -> None:
                raw = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_json(self, obj: dict[str, Any], status: int = 200) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                route = parsed.path
                if route in ("/", "/form", "/form.html"):
                    html = (fixture.pages_dir / "form.html").read_text(encoding="utf-8")
                    self._send_html(html)
                    return
                if route in ("/electron_app", "/electron_app.html"):
                    html = (fixture.pages_dir / "electron_app.html").read_text(encoding="utf-8")
                    self._send_html(html)
                    return
                if route == "/sleep_filler":
                    qs = parse_qs(parsed.query)
                    idx = (qs.get("i") or ["0"])[0]
                    self._send_html(
                        f"<!DOCTYPE html><html><head><title>Sleep Filler {idx}</title></head>"
                        f"<body><h1>Filler Tab {idx}</h1></body></html>"
                    )
                    return
                if route == "/health":
                    self._send_json({"ok": True})
                    return
                self._send_json({"ok": False, "error": "not_found"}, status=404)

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                content_type = (self.headers.get("Content-Type") or "").lower()

                if parsed.path == "/submit":
                    if "application/json" in content_type:
                        payload = json.loads(raw.decode("utf-8") or "{}")
                    else:
                        fields = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
                        payload = {k: (v[0] if v else "") for k, v in fields.items()}
                    record = {
                        "round_id": str(payload.get("round_id") or "default"),
                        "name": str(payload.get("name") or ""),
                        "email": str(payload.get("email") or ""),
                        "note": str(payload.get("note") or ""),
                        "timestamp": time.time(),
                    }
                    with fixture._lock:
                        fixture._submissions.append(record)
                    self._send_html(
                        "<!DOCTYPE html><html><head><title>Submitted</title></head>"
                        f"<body><h1 id='submitted-status'>Submitted</h1>"
                        f"<p id='submitted-round'>{record['round_id']}</p></body></html>"
                    )
                    return

                if parsed.path == "/wake-ping":
                    payload = json.loads(raw.decode("utf-8") or "{}")
                    with fixture._lock:
                        fixture._wake_pings.append(payload)
                    self._send_json({"ok": True})
                    return

                if parsed.path == "/electron-event":
                    payload = json.loads(raw.decode("utf-8") or "{}")
                    with fixture._lock:
                        fixture._electron_events.append(payload)
                    self._send_json({"ok": True})
                    return

                self._send_json({"ok": False, "error": "not_found"}, status=404)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="cu-live-fixture-http",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=3.0)

    def __enter__(self) -> "LocalFixtureServer":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    def reset(self) -> None:
        with self._lock:
            self._submissions.clear()
            self._wake_pings.clear()
            self._electron_events.clear()

    def submissions_for(self, round_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._submissions if item.get("round_id") == round_id]

    def wake_pings_for(self, round_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._wake_pings if item.get("round_id") == round_id]

    def electron_events_for(self, round_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._electron_events if item.get("round_id") == round_id]


def make_session_id(task_name: str, round_index: int = 0) -> str:
    """Create a deterministic-prefix session ID (``cu-live-...``) without creating a conversation."""
    safe = re.sub(r"[^a-z0-9_-]", "-", task_name.lower()).strip("-") or "task"
    token = uuid.uuid4().hex[:8]
    return f"{SESSION_PREFIX}{safe}-r{round_index}-{token}"


def close_cu_session(session_id: str) -> None:
    """Release user-browser connections, code-mode interpreters, and built-in tabs for ``session_id``."""
    try:
        from openprogram.programs.applications.browser import extension
        extension.close_session(session_id)
    except Exception:
        pass
    try:
        from openprogram.programs.tools.computer_use.computer_use.code_mode import calls as code_mode
        code_mode.close_conversation(session_id)
    except Exception:
        pass
    try:
        from openprogram.programs.applications.browser import tabs
        tabs.close_conversation_tabs(session_id)
    except Exception:
        pass


@contextmanager
def cu_session(
    task_name: str,
    round_index: int = 0,
    *,
    close_fn: Callable[[str], None] = close_cu_session,
) -> Iterator[tuple[str, list[Callable[[], None]]]]:
    """Manage a ``cu-live-*`` session and guarantee teardown callbacks run even on failure."""
    session_id = make_session_id(task_name, round_index)
    cleanups: list[Callable[[], None]] = []
    try:
        yield session_id, cleanups
    finally:
        for callback in reversed(cleanups):
            try:
                callback()
            except Exception:
                pass
        try:
            close_fn(session_id)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# App / environment availability probes (never count missing apps as passed)
# ---------------------------------------------------------------------------

def is_finder_available() -> tuple[bool, str]:
    if sys.platform != "darwin":
        return False, "Finder task requires macOS"
    return True, ""


def is_textedit_available() -> tuple[bool, str]:
    if sys.platform != "darwin":
        return False, "TextEdit system file dialog task requires macOS"
    if not Path("/System/Applications/TextEdit.app").exists():
        return False, "TextEdit.app is not installed"
    return True, ""


def is_user_chrome_available() -> tuple[bool, str]:
    try:
        from openprogram.programs.applications.browser import catalog, extension
        if not catalog.executable("chrome"):
            return False, "Google Chrome is not installed"
        if "chrome" not in extension.installed_browsers():
            return False, "Playwright extension is not installed in Google Chrome"
        return True, ""
    except Exception as exc:
        return False, f"Chrome availability probe failed ({sanitize_error_code(exc)})"


def find_vscode_cli() -> str | None:
    found = shutil.which("code")
    if found:
        return found
    for candidate in (
        Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"),
        Path.home() / "Applications/Visual Studio Code.app/Contents/Resources/app/bin/code",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def is_vscode_available() -> tuple[bool, str]:
    if sys.platform == "darwin":
        app_installed = any(
            path.exists()
            for path in (
                Path("/Applications/Visual Studio Code.app"),
                Path.home() / "Applications/Visual Studio Code.app",
            )
        )
        if not app_installed:
            return False, "Visual Studio Code is not installed"
    if not find_vscode_cli():
        return False, "VS Code CLI (`code`) is not installed"
    return True, ""


def _resolve_direct_electron_binary(candidate: Path) -> Path:
    """Resolve Node's ``.bin/electron`` wrapper directly to the GUI Electron executable.

    Spawning ``node_modules/.bin/electron`` executes ``cli.js`` under Node, whose PID is
    not the Electron GUI process. Resolving directly to ``dist/Electron.app/.../Electron``
    ensures ``proc.pid`` matches ``app="pid:<N>"`` and ``proc.terminate()`` stops the app.
    """
    try:
        resolved = candidate.resolve()
    except OSError:
        return candidate
    if resolved.name == "cli.js":
        pkg_dir = resolved.parent
        platform_bins: list[Path] = []
        if sys.platform == "darwin":
            platform_bins.append(pkg_dir / "dist" / "Electron.app" / "Contents" / "MacOS" / "Electron")
        elif sys.platform == "win32":
            platform_bins.append(pkg_dir / "dist" / "electron.exe")
        else:
            platform_bins.append(pkg_dir / "dist" / "electron")
        for direct in platform_bins:
            if direct.is_file():
                return direct
    return candidate


def find_repo_electron_binary(start: Path | None = None) -> Path | None:
    """Locate the repository's Electron binary (works in both main checkout and git worktrees)."""
    repo_root = (start or Path(__file__).resolve().parents[3]).resolve()
    candidates = [
        repo_root / "apps" / "desktop" / "node_modules" / ".bin" / "electron",
        repo_root / "node_modules" / ".bin" / "electron",
    ]
    # Also check the git common dir's parent checkout when running inside a git worktree.
    git_file = repo_root / ".git"
    if git_file.is_file():
        try:
            text = git_file.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (repo_root / gitdir).resolve()
                common_dir_file = gitdir / "commondir"
                if common_dir_file.is_file():
                    common_rel = common_dir_file.read_text(encoding="utf-8").strip()
                    common_dir = (gitdir / common_rel).resolve()
                    main_root = common_dir.parent
                    candidates.extend([
                        main_root / "apps" / "desktop" / "node_modules" / ".bin" / "electron",
                        main_root / "node_modules" / ".bin" / "electron",
                    ])
        except OSError:
            pass
    for candidate in candidates:
        if candidate.exists():
            return _resolve_direct_electron_binary(candidate)
    return None


def is_electron_available() -> tuple[bool, str]:
    if find_repo_electron_binary() is None:
        return False, "Repository Electron binary is not installed"
    return True, ""


def is_builtin_browser_available() -> tuple[bool, str]:
    try:
        from openprogram.programs.tools.computer_use.computer_use.providers.browser import built_in
        if built_in.service() is None:
            return False, "Built-in browser service is not enabled"
        return True, ""
    except Exception as exc:
        return False, f"Built-in browser probe failed ({sanitize_error_code(exc)})"


# ---------------------------------------------------------------------------
# macOS window-lifecycle helpers (strictly scoped to windows/files we created)
# ---------------------------------------------------------------------------

def _run_osascript(script: str, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["osascript", "-e", script, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def _open_finder_folder(folder: Path) -> None:
    script = (
        'on run argv\n'
        '  set targetPath to POSIX file (item 1 of argv)\n'
        '  tell application "Finder"\n'
        '    set w to make new Finder window to targetPath\n'
        '    set current view of w to list view\n'
        '  end tell\n'
        'end run'
    )
    _run_osascript(script, str(folder))


def _close_finder_folder_window(folder: Path) -> None:
    # Match by folder name first so we never resolve `target of w as alias` on
    # unrelated network/cloud-drive Finder windows (which can block AppleScript).
    target_name = folder.name
    script = (
        'on run argv\n'
        '  set targetName to item 1 of argv\n'
        '  tell application "Finder"\n'
        '    repeat with w in (every Finder window)\n'
        '      try\n'
        '        if (name of w as text) is targetName then close w\n'
        '      end try\n'
        '    end repeat\n'
        '  end tell\n'
        'end run'
    )
    try:
        _run_osascript(script, target_name, timeout=4.0)
    except subprocess.TimeoutExpired:
        pass


def _close_textedit_documents(names: list[str]) -> None:
    for name in names:
        script = (
            'on run argv\n'
            '  set docName to item 1 of argv\n'
            '  tell application "TextEdit"\n'
            '    repeat with d in (every document)\n'
            '      try\n'
            '        if (name of d as text) contains docName then close d saving no\n'
            '      end try\n'
            '    end repeat\n'
            '  end tell\n'
            'end run'
        )
        _run_osascript(script, name)


def _close_vscode_window_by_title(fragment: str) -> None:
    script = (
        'on run argv\n'
        '  set frag to item 1 of argv\n'
        '  tell application "System Events"\n'
        '    if exists process "Code" then\n'
        '      tell process "Code"\n'
        '        repeat with w in (every window)\n'
        '          try\n'
        '            if (name of w as text) contains frag then\n'
        '              click (first button of w whose subrole is "AXCloseButton")\n'
        '            end if\n'
        '          end try\n'
        '        end repeat\n'
        '      end tell\n'
        '    end if\n'
        '  end tell\n'
        'end run'
    )
    _run_osascript(script, fragment)


def _poll_until(predicate: Callable[[], bool], *, timeout: float = 5.0, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# ---------------------------------------------------------------------------
# Six Fixed Tasks + Code Mode + Failure Recovery + Foreground Preservation
# ---------------------------------------------------------------------------

def _record_step(
    runner: ToolRunner,
    call: dict[str, Any],
    session: str,
    recoveries: list[str],
) -> ToolReturn:
    res = runner(call, session)
    for kind in detect_recoveries(res):
        if kind not in recoveries:
            recoveries.append(kind)
    return res


def _extract_finder_click_target(tree_text: str, filename: str) -> int | None:
    """Locate the clickable file icon (or fallback filename element) in a Finder list-view tree.

    In macOS Finder list view, clicking the row's ``image`` element triggers a background
    mouse click (making the Finder window key in the background so ``Return`` enters
    inline rename), whereas clicking the ``text field`` or ``row`` takes AX shortcuts
    that do not arm inline rename in background mode.
    """
    lines = (tree_text or "").splitlines()
    pattern = re.compile(re.escape(filename), re.IGNORECASE)
    for idx, line in enumerate(lines):
        if not pattern.search(line):
            continue
        for back in range(idx - 1, max(-1, idx - 4), -1):
            img_match = re.match(r"^\s*(\d+)\s+image\b", lines[back])
            if img_match:
                return int(img_match.group(1))
        self_match = re.match(r"^\s*(\d+)\s+", line)
        if self_match:
            return int(self_match.group(1))
    return None


@contextmanager
def ephemeral_code_mode_turn(tmp_dir: Path, session_id: str) -> Iterator[None]:
    """Bind an isolated in-memory/temp-SQLite execution turn context for ``code`` mode.

    Never writes to ``~/.openprogram`` or ``~/.openprogram-dev`` and never creates a
    persistent chat session; cleans up all contextvars and service bindings on exit.
    """
    from openprogram.runtime.agent.scopes import state as scope_state
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.control import shared as control_shared
    from openprogram.runtime.execution.control.service import RuntimeControlService
    from openprogram.runtime.execution.driver import DriverRegistry
    from openprogram.runtime.execution.model import CapabilitySet
    from openprogram.runtime.execution.run_control import binding as rc_binding
    from openprogram.runtime.execution.store import ExecutionStore

    db_path = tmp_dir / f"cu_live_exec_{uuid.uuid4().hex[:8]}.db"
    executions = ExecutionStore(db_path)
    revision = executions.create_revision(manifest={"entrypoint": "cu-live-code-mode"})
    exec_id = f"exec-cu-live-{uuid.uuid4().hex[:8]}"
    attempt_id = f"att-{uuid.uuid4().hex[:8]}"
    inv_id = f"tc-{uuid.uuid4().hex[:8]}"
    execution = executions.create_execution(
        execution_id=exec_id,
        run_id=f"run-{uuid.uuid4().hex[:8]}",
        session_id=session_id,
        revision_id=revision.revision_id,
        capabilities=CapabilitySet(),
    )
    attempts = AttemptStore(executions)
    leased, reserved = attempts.lease(
        exec_id,
        expected_version=execution.status_version,
        owner_id="cu-live-harness",
        attempt_id=attempt_id,
    )
    attempts.activate(
        attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    orig_ctrl = control_shared.default_control_service
    control_shared.default_control_service = lambda *a, **kw: service
    exec_tok = rc_binding.set_current_execution_id(exec_id)
    tc_tok = scope_state._current_tool_call_id.set(inv_id)
    try:
        yield
    finally:
        scope_state._current_tool_call_id.reset(tc_tok)
        rc_binding.reset_current_execution_id(exec_tok)
        control_shared.default_control_service = orig_ctrl
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(f"{db_path}{suffix}").unlink(missing_ok=True)
            except OSError:
                pass


def run_finder_rename_round(
    runner: ToolRunner,
    session: str,
    tmp_root: Path,
    *,
    round_index: int = 1,
    opener: Callable[[Path], None] | None = None,
    closer: Callable[[Path], None] | None = None,
) -> RoundOutcome:
    """Task 1: Select a temporary file in Finder and rename it; verify disk ground truth."""
    start = time.perf_counter()
    recoveries: list[str] = []
    token = uuid.uuid4().hex[:8]
    work_dir = tmp_root / f"cu_finder_{round_index}_{token}"
    work_dir.mkdir(parents=True, exist_ok=True)
    orig_name = f"cu_orig_{token}.txt"
    new_name = f"cu_renamed_{token}.txt"
    orig_path = work_dir / orig_name
    new_path = work_dir / new_name
    orig_path.write_text(f"finder-fixture-{token}\n", encoding="utf-8")

    open_fn = opener or _open_finder_folder
    close_fn = closer

    try:
        open_fn(work_dir)
        state: ToolReturn | None = None
        element: int | None = None
        open_deadline = time.monotonic() + (4.0 if opener is None else 0.0)
        while True:
            state = _record_step(
                runner,
                {"type": "window", "app": "Finder", "title": work_dir.name, "action": "get_state", "args": {"include": "tree"}},
                session,
                recoveries,
            )
            if not state.is_error:
                element = _extract_finder_click_target(state.text or "", orig_name)
                if element is not None:
                    break
            if time.monotonic() >= open_deadline:
                break
            time.sleep(0.2)
        if state is None or state.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(state.text if state else "TIMEOUT"),
            )
        if element is None:
            find_res = _record_step(
                runner,
                {"type": "window", "app": "Finder", "title": work_dir.name, "action": "find", "args": {"text": orig_name}},
                session,
                recoveries,
            )
            element = _extract_finder_click_target(find_res.text or "", orig_name)
        if element is None:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="ELEMENT_GONE",
            )
        steps = [
            {"action": "click", "args": {"element": element}},
            {"action": "wait", "args": {"seconds": 0.2}},
            {"action": "press_key", "args": {"key": "Return"}},
            {"action": "wait", "args": {"seconds": 0.25}},
            {"action": "type_text", "args": {"text": new_name, "clear": True, "submit": True}},
        ]
        act_res = _record_step(
            runner,
            {"type": "window", "app": "Finder", "title": work_dir.name, "actions": steps},
            session,
            recoveries,
        )
        if act_res.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(act_res.text),
            )
        renamed_ok = _poll_until(lambda: (not orig_path.exists()) and new_path.is_file(), timeout=3.0, interval=0.05)
        return RoundOutcome(
            round_index=round_index,
            ok=renamed_ok,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code="" if renamed_ok else "VERIFICATION_FAILED",
        )
    except Exception as exc:
        return RoundOutcome(
            round_index=round_index,
            ok=False,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code=sanitize_error_code(exc),
        )
    finally:
        try:
            if close_fn is not None:
                close_fn(work_dir)
            else:
                # Close only our Finder window cleanly via computer_use without AppleScript hangs.
                runner(
                    {"type": "window", "app": "Finder", "title": work_dir.name, "action": "press_key", "args": {"key": "super+w"}},
                    session,
                )
        except Exception:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)


def run_user_chrome_form_round(
    runner: ToolRunner,
    session: str,
    server: LocalFixtureServer,
    *,
    round_index: int = 1,
    browser_app: str = "chrome",
) -> RoundOutcome:
    """Task 2: Open local form page in user's Chrome, fill & submit, close our tab.

    Ground truth: server received exactly 1 submission with matching fields.
    """
    start = time.perf_counter()
    recoveries: list[str] = []
    round_id = f"chrome-r{round_index}-{uuid.uuid4().hex[:8]}"
    expected = {
        "name": f"Baseline User {round_index}",
        "email": f"baseline-{round_index}@example.test",
        "note": f"round-note-{round_id}",
    }
    tab_id = ""
    try:
        opened = _record_step(
            runner,
            {
                "type": "browser",
                "app": browser_app,
                "action": "create_tab",
                "args": {"url": server.url(f"/form?round={round_id}")},
            },
            session,
            recoveries,
        )
        tab_id = extract_tab_id(opened)
        if opened.is_error or not tab_id:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(opened.text or "TOOL_ERROR"),
            )
        actions = [
            {"action": "set_value", "args": {"role": "textbox", "name": "Full Name", "value": expected["name"]}},
            {"action": "set_value", "args": {"role": "textbox", "name": "Email Address", "value": expected["email"]}},
            {"action": "set_value", "args": {"role": "textbox", "name": "Order Note", "value": expected["note"]}},
            {"action": "click", "args": {"role": "button", "name": "Submit Form"}},
        ]
        submitted = _record_step(
            runner,
            {"type": "browser", "app": browser_app, "title": tab_id, "actions": actions},
            session,
            recoveries,
        )
        if submitted.is_error:
            subs = server.submissions_for(round_id)
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="DUPLICATE_SUBMISSION" if len(subs) > 1 else sanitize_error_code(submitted.text),
                duplicate_submission=len(subs) > 1,
            )
        _poll_until(lambda: len(server.submissions_for(round_id)) >= 1, timeout=3.0, interval=0.05)
        subs = server.submissions_for(round_id)
        if len(subs) > 1:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="DUPLICATE_SUBMISSION",
                duplicate_submission=True,
            )
        matches = (
            len(subs) == 1
            and subs[0]["name"] == expected["name"]
            and subs[0]["email"] == expected["email"]
            and subs[0]["note"] == expected["note"]
        )
        return RoundOutcome(
            round_index=round_index,
            ok=matches,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code="" if matches else "VERIFICATION_FAILED",
        )
    except Exception as exc:
        return RoundOutcome(
            round_index=round_index,
            ok=False,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code=sanitize_error_code(exc),
        )
    finally:
        if tab_id:
            try:
                runner(
                    {"type": "browser", "app": browser_app, "title": tab_id, "action": "close_tab"},
                    session,
                )
            except Exception:
                pass


def run_vscode_chinese_save_round(
    runner: ToolRunner,
    session: str,
    tmp_root: Path,
    *,
    round_index: int = 1,
    launcher: Callable[[Path], None] | None = None,
    closer: Callable[[str], None] | None = None,
) -> RoundOutcome:
    """Task 3: Open temporary file in VS Code, type two Chinese lines, save, verify disk verbatim."""
    start = time.perf_counter()
    recoveries: list[str] = []
    token = uuid.uuid4().hex[:8]
    work_dir = tmp_root / f"cu_vscode_{round_index}_{token}"
    work_dir.mkdir(parents=True, exist_ok=True)
    file_path = work_dir / f"cu_chinese_{token}.txt"
    file_path.write_text("", encoding="utf-8")
    expected_text = "\n".join(VSCODE_EXPECTED_CHINESE_LINES)

    def _default_launch(path: Path) -> None:
        cli = find_vscode_cli()
        if not cli:
            raise RuntimeError("UNAVAILABLE: code CLI missing")
        subprocess.run([cli, "--new-window", str(path)], check=False, timeout=15)

    launch_fn = launcher or _default_launch
    close_fn = closer or _close_vscode_window_by_title
    save_key = "super+s" if sys.platform == "darwin" else "ctrl+s"

    try:
        launch_fn(file_path)
        state = _record_step(
            runner,
            {
                "type": "window",
                "app": "Visual Studio Code",
                "title": file_path.name,
                "action": "get_state",
                "args": {"include": "tree", "full": True},
            },
            session,
            recoveries,
        )
        if state.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(state.text),
            )
        editor_el = extract_element_index(state.text or "", role_pattern=r"text area|text field|editor")
        steps: list[dict[str, Any]] = []
        if editor_el is not None:
            steps.append({"action": "click", "args": {"element": editor_el}})
        steps.extend([
            {"action": "type_text", "args": {"text": VSCODE_EXPECTED_CHINESE_LINES[0]}},
            {"action": "press_key", "args": {"key": "Return"}},
            {"action": "type_text", "args": {"text": VSCODE_EXPECTED_CHINESE_LINES[1]}},
            {"action": "press_key", "args": {"key": save_key}},
        ])
        act_res = _record_step(
            runner,
            {"type": "window", "app": "Visual Studio Code", "title": file_path.name, "actions": steps},
            session,
            recoveries,
        )
        if act_res.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(act_res.text),
            )
        saved_ok = _poll_until(
            lambda: file_path.read_text(encoding="utf-8").strip("\n") == expected_text,
            timeout=4.0,
            interval=0.1,
        )
        return RoundOutcome(
            round_index=round_index,
            ok=saved_ok,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code="" if saved_ok else "VERIFICATION_FAILED",
        )
    except Exception as exc:
        return RoundOutcome(
            round_index=round_index,
            ok=False,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code=sanitize_error_code(exc),
        )
    finally:
        try:
            close_fn(file_path.name)
        except Exception:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)


def run_system_file_dialog_round(
    runner: ToolRunner,
    session: str,
    tmp_root: Path,
    *,
    round_index: int = 1,
    closer: Callable[[list[str]], None] | None = None,
) -> RoundOutcome:
    """Task 4: Open temp file in TextEdit via ``open_file``, then Save As via system dialog.

    Ground truth: TextEdit window title matches source filename AND saved copy exists on disk.
    """
    start = time.perf_counter()
    recoveries: list[str] = []
    token = uuid.uuid4().hex[:8]
    work_dir = tmp_root / f"cu_dialog_{round_index}_{token}"
    work_dir.mkdir(parents=True, exist_ok=True)
    src_name = f"cu_src_{token}.txt"
    dst_name = f"cu_saved_{token}.txt"
    src_path = work_dir / src_name
    dst_path = work_dir / dst_name
    src_content = f"system-dialog-content-{token}\n"
    src_path.write_text(src_content, encoding="utf-8")

    close_fn = closer or _close_textedit_documents
    try:
        opened = _record_step(
            runner,
            {"type": "window", "app": "TextEdit", "action": "open_file", "args": {"path": str(src_path)}},
            session,
            recoveries,
        )
        if opened.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(opened.text),
            )
        windows_res = _record_step(
            runner,
            {"type": "window", "app": "TextEdit", "action": "list_windows"},
            session,
            recoveries,
        )
        title_ok = (not windows_res.is_error) and (src_name in (windows_res.text or ""))
        if not title_ok:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="VERIFICATION_FAILED",
            )
        # Arm the background document window so macOS AppKit enables File > Save As…,
        # then drive the system Save sheet via AX (set_value + click Save) in background.
        open_sheet_res = _record_step(
            runner,
            {
                "type": "window",
                "app": "TextEdit",
                "title": src_name,
                "actions": [
                    {"action": "click", "args": {"x": 300, "y": 200}},
                    {"action": "menu", "args": {"menu_path": "File > Save As…"}},
                    {"action": "wait", "args": {"seconds": 0.25}},
                ],
            },
            session,
            recoveries,
        )
        if open_sheet_res.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(open_sheet_res.text),
            )

        name_el: int | None = None
        save_btn: int | None = None
        sheet_deadline = time.monotonic() + (5.0 if closer is None else 0.2)
        while True:
            sheet_state = _record_step(
                runner,
                {
                    "type": "window",
                    "app": "TextEdit",
                    "title": src_name,
                    "action": "get_state",
                    "args": {"include": "tree", "full": True},
                },
                session,
                recoveries,
            )
            tree_text = sheet_state.text or ""
            name_el = extract_element_index(
                tree_text,
                label_pattern=rf"Save As|{re.escape(src_path.stem)}",
                role_pattern=r"text field",
            )
            save_btn = extract_element_index(tree_text, label_pattern=r'"Save"', role_pattern=r"button")
            if name_el is not None and save_btn is not None:
                break
            if time.monotonic() >= sheet_deadline:
                break
            time.sleep(0.15)

        if name_el is None or save_btn is None:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="ELEMENT_GONE",
            )
        save_res = _record_step(
            runner,
            {
                "type": "window",
                "app": "TextEdit",
                "title": src_name,
                "actions": [
                    {"action": "set_value", "args": {"element": name_el, "value": dst_name}},
                    {"action": "click", "args": {"element": save_btn}},
                ],
            },
            session,
            recoveries,
        )
        if save_res.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(save_res.text),
            )
        saved_ok = _poll_until(
            lambda: dst_path.is_file() and dst_path.read_text(encoding="utf-8") == src_content,
            timeout=5.0,
            interval=0.1,
        )
        return RoundOutcome(
            round_index=round_index,
            ok=title_ok and saved_ok,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code="" if (title_ok and saved_ok) else "VERIFICATION_FAILED",
        )
    except Exception as exc:
        return RoundOutcome(
            round_index=round_index,
            ok=False,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code=sanitize_error_code(exc),
        )
    finally:
        try:
            close_fn([src_name, dst_name])
        except Exception:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)


def run_electron_mini_app_round(
    runner: ToolRunner,
    session: str,
    server: LocalFixtureServer,
    electron_bin: Path,
    *,
    round_index: int = 1,
    spawner: Callable[[list[str]], Any] | None = None,
) -> RoundOutcome:
    """Task 5: Launch repo Electron mini app, click button, scroll, and drag.

    Ground truth: page-recorded click, scroll, and drag events received by local server.
    """
    start = time.perf_counter()
    recoveries: list[str] = []
    round_id = f"electron-r{round_index}-{uuid.uuid4().hex[:8]}"
    window_title = f"OpenProgram CU Test App {round_id}"
    main_script = PAGES_DIR / "electron_main.cjs"
    url = server.url(f"/electron_app?round={round_id}")
    cmd = [str(electron_bin), str(main_script), "--url", url, "--title", window_title]

    proc = None
    try:
        if spawner is not None:
            proc = spawner(cmd)
        else:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        app_target = f"pid:{proc.pid}"
        state: ToolReturn | None = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            state = _record_step(
                runner,
                {"type": "window", "app": app_target, "action": "get_state", "args": {"include": "tree", "full": True}},
                session,
                recoveries,
            )
            if (
                not state.is_error
                and extract_element_index(state.text or "", label_pattern=r"Trigger Action") is not None
                and extract_element_index(state.text or "", label_pattern=r"Drop Target") is not None
            ):
                if spawner is None:
                    time.sleep(0.35)
                break
            time.sleep(0.15)
        if state is None or state.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(state.text if state else "TIMEOUT"),
            )
        tree_text = state.text or ""
        btn_el = extract_element_index(tree_text, label_pattern=r"Trigger Action")
        scroll_el = extract_element_index(tree_text, label_pattern=r"Scroll Region")
        drag_src = extract_element_index(tree_text, label_pattern=r"Drag Source")
        drag_dst = extract_element_index(tree_text, label_pattern=r"Drop Target")
        if None in (btn_el, scroll_el, drag_src, drag_dst):
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="ELEMENT_GONE",
            )
        actions = [
            {"action": "click", "args": {"element": btn_el}},
            {"action": "wait", "args": {"seconds": 0.15}},
            {"action": "scroll", "args": {"element": scroll_el, "direction": "down", "pixels": 240}},
            {"action": "wait", "args": {"seconds": 0.2}},
            {"action": "drag", "args": {"element": drag_src, "to_element": drag_dst, "seconds": 0.25}},
        ]
        act_res = _record_step(
            runner,
            {"type": "window", "app": app_target, "actions": actions},
            session,
            recoveries,
        )
        if act_res.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(act_res.text),
            )

        def _events_verified() -> bool:
            events = server.electron_events_for(round_id)
            has_click = any(e.get("type") == "click" and int(e.get("count") or 0) >= 1 for e in events)
            has_scroll = any(e.get("type") == "scroll" and float(e.get("scrollTop") or 0) > 0 for e in events)
            has_drag = any(
                e.get("type") == "drag" and (bool(e.get("dropped")) or float(e.get("distance") or 0) >= 20)
                for e in events
            )
            return has_click and has_scroll and has_drag

        verified = _poll_until(_events_verified, timeout=3.0, interval=0.05)
        return RoundOutcome(
            round_index=round_index,
            ok=verified,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code="" if verified else "VERIFICATION_FAILED",
        )
    except Exception as exc:
        return RoundOutcome(
            round_index=round_index,
            ok=False,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code=sanitize_error_code(exc),
        )
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass


def run_builtin_browser_form_and_sleep_round(
    runner: ToolRunner,
    session: str,
    server: LocalFixtureServer,
    *,
    round_index: int = 1,
    filler_tabs: int = 9,
    sleep_trigger: Callable[[str], None] | None = None,
) -> RoundOutcome:
    """Task 6: Built-in browser form submit + sleep-tab recovery check.

    Ground truth:
    1. Exactly 1 form submission received by local test server with matching fields.
    2. After forcing the tab asleep (via ``sleep_trigger`` or opening ``filler_tabs``),
       listing tabs, reading state, and clicking Wake Ping still succeed.
    """
    start = time.perf_counter()
    recoveries: list[str] = []
    round_id = f"builtin-r{round_index}-{uuid.uuid4().hex[:8]}"
    expected = {
        "name": f"BuiltIn User {round_index}",
        "email": f"builtin-{round_index}@example.test",
        "note": f"builtin-note-{round_id}",
    }
    created_tabs: list[str] = []
    try:
        opened = _record_step(
            runner,
            {
                "type": "browser",
                "action": "create_tab",
                "args": {"url": server.url(f"/form?round={round_id}")},
            },
            session,
            recoveries,
        )
        tab_id = extract_tab_id(opened)
        if tab_id:
            created_tabs.append(tab_id)
        if opened.is_error or not tab_id:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(opened.text or "TOOL_ERROR"),
            )
        submit_actions = [
            {"action": "set_value", "args": {"role": "textbox", "name": "Full Name", "value": expected["name"]}},
            {"action": "set_value", "args": {"role": "textbox", "name": "Email Address", "value": expected["email"]}},
            {"action": "set_value", "args": {"role": "textbox", "name": "Order Note", "value": expected["note"]}},
            {"action": "click", "args": {"role": "button", "name": "Submit Form"}},
        ]
        submitted = _record_step(
            runner,
            {"type": "browser", "title": tab_id, "actions": submit_actions},
            session,
            recoveries,
        )
        if submitted.is_error:
            subs = server.submissions_for(round_id)
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="DUPLICATE_SUBMISSION" if len(subs) > 1 else sanitize_error_code(submitted.text),
                duplicate_submission=len(subs) > 1,
            )
        _poll_until(lambda: len(server.submissions_for(round_id)) >= 1, timeout=3.0, interval=0.05)
        subs = server.submissions_for(round_id)
        if len(subs) > 1:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="DUPLICATE_SUBMISSION",
                duplicate_submission=True,
            )
        form_ok = (
            len(subs) == 1
            and subs[0]["name"] == expected["name"]
            and subs[0]["email"] == expected["email"]
            and subs[0]["note"] == expected["note"]
        )
        if not form_ok:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="VERIFICATION_FAILED",
            )

        # Navigate back to form page for the sleep-and-wake operability probe.
        nav_res = _record_step(
            runner,
            {
                "type": "browser",
                "title": tab_id,
                "action": "navigate",
                "args": {"url": server.url(f"/form?round={round_id}")},
            },
            session,
            recoveries,
        )
        if nav_res.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(nav_res.text),
            )

        # Put the tab to sleep via explicit trigger or filler tabs.
        # Note: in a registered Desktop window, opening filler tabs in an auxiliary session
        # exceeds Electron's MAX_LIVE_WEB_TABS without tripping TABS_PER_CONVERSATION=8 close.
        # In the headless background browser (no Desktop window), tabs beyond
        # TABS_PER_CONVERSATION=8 are evicted rather than slept, so keep filler count within cap.
        in_background_browser = "background browser" in (opened.text or "").lower()
        filler_session = f"{session}-filler" if (not in_background_browser and sleep_trigger is None) else session
        filler_created_tabs: list[str] = []
        if sleep_trigger is not None:
            sleep_trigger(tab_id)
        else:
            effective_fillers = min(filler_tabs, 2) if in_background_browser else filler_tabs
            for idx in range(effective_fillers):
                filler = _record_step(
                    runner,
                    {
                        "type": "browser",
                        "action": "create_tab",
                        "args": {"url": server.url(f"/sleep_filler?i={idx}")},
                    },
                    filler_session,
                    recoveries,
                )
                fid = extract_tab_id(filler)
                if fid:
                    if filler_session == session:
                        created_tabs.append(fid)
                    else:
                        filler_created_tabs.append(fid)

        listed = _record_step(
            runner,
            {"type": "browser", "action": "list_tabs"},
            session,
            recoveries,
        )
        if listed.is_error or tab_id not in (listed.text or ""):
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(listed.text or "VERIFICATION_FAILED"),
            )

        woke = _record_step(
            runner,
            {"type": "browser", "title": tab_id, "action": "get_state", "args": {"include": "tree", "full": True}},
            session,
            recoveries,
        )
        if woke.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(woke.text),
            )
        pinged = _record_step(
            runner,
            {
                "type": "browser",
                "title": tab_id,
                "action": "click",
                "args": {"role": "button", "name": "Wake Ping"},
            },
            session,
            recoveries,
        )
        if pinged.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(pinged.text),
            )
        wake_ok = _poll_until(lambda: len(server.wake_pings_for(round_id)) >= 1, timeout=3.0, interval=0.05)
        subs_after = server.submissions_for(round_id)
        if len(subs_after) > 1:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="DUPLICATE_SUBMISSION",
                duplicate_submission=True,
            )
        return RoundOutcome(
            round_index=round_index,
            ok=wake_ok and len(subs_after) == 1,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code="" if wake_ok else "VERIFICATION_FAILED",
        )
    except Exception as exc:
        return RoundOutcome(
            round_index=round_index,
            ok=False,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code=sanitize_error_code(exc),
        )
    finally:
        for fid in reversed(filler_created_tabs):
            try:
                runner({"type": "browser", "title": fid, "action": "close_tab"}, filler_session)
            except Exception:
                pass
        for tid in reversed(created_tabs):
            try:
                runner({"type": "browser", "title": tid, "action": "close_tab"}, session)
            except Exception:
                pass


def run_code_mode_form_round(
    runner: ToolRunner,
    session: str,
    server: LocalFixtureServer,
    *,
    round_index: int = 1,
    browser_app: str = "",
) -> RoundOutcome:
    """Code-mode fixed task: drive the form fixture via ``code`` and verify server submission."""
    start = time.perf_counter()
    recoveries: list[str] = []
    round_id = f"codemode-r{round_index}-{uuid.uuid4().hex[:8]}"
    expected = {
        "name": f"CodeMode User {round_index}",
        "email": f"codemode-{round_index}@example.test",
        "note": f"code-note-{round_id}",
    }
    url = server.url(f"/form?round={round_id}")
    script = (
        "import re\n"
        f"opened = await cu.create_tab(url={url!r})\n"
        "tab_id = ''\n"
        "if isinstance(opened, dict):\n"
        "    jd = opened.get('json_data')\n"
        "    if isinstance(jd, dict) and jd.get('tab'):\n"
        "        tab_id = str(jd['tab'])\n"
        "    if not tab_id:\n"
        "        m = re.search(r'\\btab\\s+([A-Za-z0-9_-]+)\\b', str(opened.get('text') or ''))\n"
        "        if m:\n"
        "            tab_id = m.group(1)\n"
        f"await cu.set_value(role='textbox', name='Full Name', value={expected['name']!r})\n"
        f"await cu.set_value(role='textbox', name='Email Address', value={expected['email']!r})\n"
        f"await cu.set_value(role='textbox', name='Order Note', value={expected['note']!r})\n"
        "await cu.click(role='button', name='Submit Form')\n"
        "if tab_id:\n"
        "    await cu.close_tab(tab=tab_id)\n"
    )
    call: dict[str, Any] = {"type": "browser", "code": script, "timeout": 30}
    if browser_app:
        call["app"] = browser_app
    try:
        res = _record_step(runner, call, session, recoveries)
        if res.is_error:
            subs = server.submissions_for(round_id)
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="DUPLICATE_SUBMISSION" if len(subs) > 1 else sanitize_error_code(res.text),
                duplicate_submission=len(subs) > 1,
            )
        _poll_until(lambda: len(server.submissions_for(round_id)) >= 1, timeout=3.0, interval=0.05)
        subs = server.submissions_for(round_id)
        if len(subs) > 1:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="DUPLICATE_SUBMISSION",
                duplicate_submission=True,
            )
        ok = (
            len(subs) == 1
            and subs[0]["name"] == expected["name"]
            and subs[0]["email"] == expected["email"]
            and subs[0]["note"] == expected["note"]
        )
        return RoundOutcome(
            round_index=round_index,
            ok=ok,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code="" if ok else "VERIFICATION_FAILED",
        )
    except Exception as exc:
        return RoundOutcome(
            round_index=round_index,
            ok=False,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code=sanitize_error_code(exc),
        )


def run_failure_recovery_round(
    runner: ToolRunner,
    session: str,
    server: LocalFixtureServer,
    *,
    round_index: int = 1,
    browser_app: str = "chrome",
) -> RoundOutcome:
    """Verify read-only auto-recovery succeeds while mutating steps never double-submit."""
    start = time.perf_counter()
    recoveries: list[str] = []
    round_id = f"recovery-r{round_index}-{uuid.uuid4().hex[:8]}"
    tab_id = ""
    try:
        opened = _record_step(
            runner,
            {
                "type": "browser",
                "app": browser_app,
                "action": "create_tab",
                "args": {"url": server.url(f"/form?round={round_id}")},
            },
            session,
            recoveries,
        )
        tab_id = extract_tab_id(opened)
        if opened.is_error or not tab_id:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(opened.text),
            )
        # Read-only step (may recover via reconnect / wake_page / auto_read).
        read_res = _record_step(
            runner,
            {"type": "browser", "app": browser_app, "title": tab_id, "action": "get_state", "args": {"include": "tree"}},
            session,
            recoveries,
        )
        if read_res.is_error:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=sanitize_error_code(read_res.text),
            )
        # Mutating submit must never be replayed if outcome is uncertain.
        submit_res = _record_step(
            runner,
            {
                "type": "browser",
                "app": browser_app,
                "title": tab_id,
                "actions": [
                    {"action": "set_value", "args": {"role": "textbox", "name": "Full Name", "value": "Recovery User"}},
                    {"action": "set_value", "args": {"role": "textbox", "name": "Email Address", "value": "recovery@example.test"}},
                    {"action": "click", "args": {"role": "button", "name": "Submit Form"}},
                ],
            },
            session,
            recoveries,
        )
        subs = server.submissions_for(round_id)
        if len(subs) > 1:
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code="DUPLICATE_SUBMISSION",
                duplicate_submission=True,
            )
        if submit_res.is_error:
            # An uncertain mutating failure MUST surface OUTCOME_UNKNOWN and never double-submit.
            code = sanitize_error_code(submit_res.text)
            return RoundOutcome(
                round_index=round_index,
                ok=False,
                duration_ms=(time.perf_counter() - start) * 1000.0,
                recovered=recoveries,
                error_code=code,
            )
        return RoundOutcome(
            round_index=round_index,
            ok=len(subs) == 1,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=recoveries,
            error_code="" if len(subs) == 1 else "VERIFICATION_FAILED",
        )
    finally:
        if tab_id:
            try:
                runner({"type": "browser", "app": browser_app, "title": tab_id, "action": "close_tab"}, session)
            except Exception:
                pass


def _default_frontmost_pid() -> int | None:
    try:
        from openprogram.host._platform import front
        desktop = front.desktop()
        if desktop is None:
            return None
        return desktop.front()
    except Exception:
        return None


def _settle_frontmost_pid(probe: Callable[[], int | None], *, timeout: float = 1.0) -> int | None:
    """Wait briefly for preceding test window teardown to settle before sampling baseline focus."""
    deadline = time.monotonic() + timeout
    last = probe()
    stable = 1
    while time.monotonic() < deadline and stable < 3:
        time.sleep(0.05)
        current = probe()
        if current == last and current is not None:
            stable += 1
        else:
            last = current
            stable = 1
    return last


def run_concurrent_typing_foreground_round(
    runner: ToolRunner,
    session: str,
    server: LocalFixtureServer,
    *,
    round_index: int = 1,
    front_probe: Callable[[], int | None] | None = None,
    browser_app: str = "",
) -> RoundOutcome:
    """Verify background operation does not steal foreground while a user is typing."""
    start = time.perf_counter()
    probe = front_probe or _default_frontmost_pid
    baseline_front = _settle_frontmost_pid(probe) if front_probe is None else probe()
    stolen = threading.Event()
    stop_watch = threading.Event()

    def _watch_foreground() -> None:
        while not stop_watch.is_set():
            current = probe()
            if baseline_front is not None and current is not None and current != baseline_front:
                stolen.set()
            stop_watch.wait(0.02)

    watcher = threading.Thread(target=_watch_foreground, name="cu-front-watch", daemon=True)
    watcher.start()
    try:
        if browser_app:
            outcome = run_user_chrome_form_round(
                runner, session, server, round_index=round_index, browser_app=browser_app
            )
        else:
            outcome = run_builtin_browser_form_and_sleep_round(
                runner, session, server, round_index=round_index, filler_tabs=0, sleep_trigger=lambda _t: None
            )
    finally:
        stop_watch.set()
        watcher.join(timeout=2.0)

    after_front = probe()
    if baseline_front is not None and after_front is not None and after_front != baseline_front:
        stolen.set()
    if stolen.is_set():
        return RoundOutcome(
            round_index=round_index,
            ok=False,
            duration_ms=(time.perf_counter() - start) * 1000.0,
            recovered=outcome.recovered,
            error_code="FOREGROUND_STOLEN",
            duplicate_submission=outcome.duplicate_submission,
        )
    return outcome


def run_task_rounds(
    task_name: str,
    rounds: int,
    round_fn: Callable[[int, str], RoundOutcome],
    *,
    skip_reason: str = "",
    report: BaselineReport | None = None,
    close_fn: Callable[[str], None] = close_cu_session,
) -> TaskSummary:
    """Run ``rounds`` iterations of a fixed task and record its summary into ``report``."""
    if skip_reason:
        summary = TaskSummary(
            task=task_name,
            total_rounds=rounds,
            status="skipped",
            skip_reason=skip_reason,
        )
        if report is not None:
            report.record(summary)
        return summary

    outcomes: list[RoundOutcome] = []
    for index in range(1, max(1, rounds) + 1):
        with cu_session(task_name, index, close_fn=close_fn) as (session_id, _cleanups):
            outcomes.append(round_fn(index, session_id))

    summary = TaskSummary(
        task=task_name,
        total_rounds=len(outcomes),
        status="ok",
        rounds=outcomes,
    )
    if report is not None:
        report.record(summary)
    return summary
