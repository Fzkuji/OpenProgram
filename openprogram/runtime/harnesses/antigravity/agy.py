"""The person's own ``agy`` (Antigravity's CLI), run headless once per turn.

Google's Antigravity Terms (clause 6, rewritten on 2026-12-01) let another
harness run the unmodified official ``agy``, headless ``agy -p`` included,
on the person's own sign-in, while Antigravity runs its own agent loop and
tools, no OAuth token is taken out of it, and it is not used as a bare model
endpoint for an outside loop. OpenProgram keeps to that: it runs the ``agy``
the person installed, as it is, in the conversation's folder; agy signs in
and calls Google itself, and none of its credentials is read; and it is
handed whole tasks (a turn, a helper's brief), never single model calls.

``agy -p "<prompt>" --output-format json [--model <id>] [-r <conversation id>]
[--mode plan] [--print-timeout <d>]`` answers one prompt in the folder it is
started in and exits, printing one envelope::

    {"conversation_id": "…", "status": "SUCCESS" | "ERROR", "response": "…",
     "duration_seconds": 12.3, "usage": {"input_tokens": …, "output_tokens": …,
     "thinking_tokens": …, "cache_read_tokens": …}, "denied_actions": […],
     "num_turns": 3}

A run past ``--print-timeout`` exits 3. While it runs, what the agent does is
written to the conversation's transcript in agy's data folder
(``~/.gemini/antigravity-cli/brain/<id>/…``), read as the app's is
(``state.store.session.external_import.antigravity``). Headless agy cannot
ask: what its ``settings.json`` (``"permissions": {"allow": […]}``) does not
allow is denied and listed in ``denied_actions``.

Which ``agy``: ``AGY_BINARY``, else ``agy`` on PATH, on the login shell's
PATH, or in ``~/.local/bin`` (where its installer puts it), as magpie finds
it. Only a file counts: a shell function named ``agy`` is passed over, so a
turn here runs on the person's own sign-in. Its first sign-in is
interactive (``agy`` in a terminal); a run without one says so.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

from openprogram.runtime.harnesses import launch
from openprogram.runtime.harnesses.failure import not_started

#: How long a run may go before agy itself ends it (``--print-timeout``).
PRINT_TIMEOUT = "360m"
#: agy's exit code for a run that reached ``--print-timeout``.
TIMEOUT_EXIT = 3
#: How long a Stop waits for the process to end before it is killed.
STOP_GRACE_SECONDS = 3.0
_MISSING_SECONDS = 300.0
_MODELS_RETRY_SECONDS = 600.0


class AgyError(Exception):
    def __init__(self, message: str, *, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh


def home() -> Path:
    """agy's data folder, where its conversations' transcripts are written."""
    from openprogram.state.store.session.external_import.antigravity import default_homes
    homes = default_homes()
    return next((h for h in homes if h.name == "antigravity-cli"), homes[-1])


# -- the program ------------------------------------------------------------

def _login_path() -> Optional[str]:
    """The login shell's PATH: an app started from the Dock gets a short one."""
    if sys.platform == "win32" or not os.environ.get("SHELL"):
        return None
    from openprogram.runtime.harnesses.claude_code import client as cc_client
    dirs = cc_client._login_dirs()
    return os.pathsep.join(dirs) if dirs else None


_found: tuple[Optional[str], float] = (None, 0.0)
#: When a ``quick`` look last missed, without the login shell: that says nothing to the other callers.
_quick_missed = 0.0


def _which_agy(search_path: Optional[str] = None) -> Optional[str]:
    if sys.platform != "win32":
        return shutil.which("agy", path=search_path) if search_path is not None else shutil.which("agy")
    raw = os.environ.get("PATH", "") if search_path is None else search_path
    for folder in raw.split(os.pathsep):
        if not folder:
            continue
        for name in ("agy.exe", "agy.cmd", "agy.bat"):
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def binary_path(*, quick: bool = False) -> Optional[str]:
    """The ``agy`` to run, or None when this computer has none; a miss is looked for again
    after a while. ``quick`` leaves out the login shell, for callers that must not wait."""
    from openprogram.runtime.harnesses.claude_code import client as cc_client
    global _found, _quick_missed
    configured = os.environ.get("AGY_BINARY")
    if configured:
        return configured if Path(configured).is_file() else None
    path, at = _found
    current = cc_client.login_path_unchanged_since(at)
    if path and (current or quick) and Path(path).is_file():
        return path
    if path is None and current and time.monotonic() - at < _MISSING_SECONDS:
        return None
    looked = time.monotonic()
    if quick and _quick_missed and looked - _quick_missed < _MISSING_SECONDS:
        return None
    path = _which_agy()
    if path is None:
        names = ("agy.exe", "agy.cmd") if sys.platform == "win32" else ("agy",)
        for name in names:
            local = Path.home() / ".local" / "bin" / name
            if local.is_file() and os.access(local, os.X_OK):
                path = str(local)
                break
    if path is None and sys.platform == "win32":
        extra_dirs = list(cc_client._tool_dirs())
        if not quick:
            extra_dirs = [*cc_client._login_dirs(), *extra_dirs]
        if extra_dirs:
            path = _which_agy(os.pathsep.join(extra_dirs))
    elif path is None and not quick:
        login = _login_path()
        path = _which_agy(login) if login else None
    if path is not None or not quick:
        _found = (path, looked)
    else:
        _quick_missed = looked
    return path


def installed(*, quick: bool = False) -> bool:
    return binary_path(quick=quick) is not None


def binary_version(binary: str) -> str:
    """``agy --version`` (``1.5.20``), which needs no sign-in."""
    return launch.ask_version(binary, _ask_version)


def _ask_version(binary: str) -> str:
    from openprogram.host._platform.process_ownership import run_with_deadline
    try:
        out = run_with_deadline([*launch.command(binary), "--version"], text=True, errors="replace", timeout=20,
                                stdin=subprocess.DEVNULL, env=child_env(binary))
    except (OSError, subprocess.SubprocessError):
        return ""
    if out.returncode != 0:
        return ""  # what it printed says why it did not run
    match = re.search(r"\d+\.\d+\.\d+", f"{out.stdout or ''} {out.stderr or ''}")
    return match.group(0) if match else ""


def child_env(binary: str) -> dict[str, str]:
    """The environment a run gets: this one, with the binary's folder on PATH."""
    env = dict(os.environ)
    folder = str(Path(binary).parent)
    path = env.get("PATH", "")
    if folder not in path.split(os.pathsep):
        env["PATH"] = os.pathsep.join([folder, path]) if path else folder
    return env


# -- models -----------------------------------------------------------------

_models: dict[str, tuple[float, list[dict]]] = {}
_models_lock = threading.Lock()
_MODEL_ID = re.compile(r"[A-Za-z0-9][\w.\-/:]*")


def _parse_models(text: str) -> list[dict]:
    """``agy models``: one model a line, its id first; a ``*`` or ``(default)`` marks the default.

    When ``agy models`` lists effort-suffixed variants (``gemini-4-neon-low``,
    ``gemini-4-neon-high``, ``gemini-4-neon-xhigh``), fold them into structured
    base models with ``efforts`` and brand ``provider`` marks via ``client.group_models``.
    Plain lists without effort suffixes keep their original order and ids.
    """
    from openprogram.runtime.harnesses.antigravity import client

    raw_rows: list[dict] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        marked = line.startswith("*") or "(default)" in line.lower()
        line = line.lstrip("*-•> \t")
        if not line or line.endswith(":"):
            continue
        token = line.split()[0]
        if not _MODEL_ID.fullmatch(token) or not any(c.isdigit() or c in "-_." for c in token):
            continue
        if any(m["id"] == token for m in raw_rows):
            continue
        rest = line[len(token):].strip(" -–:\t")
        label = re.sub(r"\(default\)", "", rest, flags=re.I).strip() or token
        raw_rows.append({"id": token, "label": label, **({"default": True} if marked else {})})

    if not raw_rows:
        return []
    has_efforts = any(client.split_effort_model(row["id"])[1] is not None for row in raw_rows)
    if not has_efforts:
        return raw_rows
    default_base = next((client.split_effort_model(r["id"])[0] for r in raw_rows if r.get("default")), None)
    grouped = client.group_models([r["id"] for r in raw_rows], include_orchestrator=False)
    if default_base and any(m["id"] == default_base for m in grouped):
        for m in grouped:
            m["default"] = m["id"] == default_base
    return grouped


def models(binary: Optional[str] = None) -> list[dict]:
    """The models agy offers (``agy models``), read once and kept; [] when it cannot say."""
    from openprogram.runtime.harnesses.antigravity import client

    binary = binary or binary_path()
    if binary is None:
        return []
    with _models_lock:
        kept = _models.get(binary)
    if kept and (kept[1] or time.monotonic() - kept[0] < _MODELS_RETRY_SECONDS):
        return client.clone_models(kept[1])
    from openprogram.host._platform.process_ownership import run_with_deadline
    try:
        out = run_with_deadline([*launch.command(binary), "models"], text=True, errors="replace", timeout=30,
                                stdin=subprocess.DEVNULL, env=child_env(binary))
        listed = _parse_models(out.stdout) if out.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        listed = []
    with _models_lock:
        _models[binary] = (time.monotonic(), listed)
    return client.clone_models(listed)


def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[-_\s.:/]+", text.lower()) if t}


def model_arg(model_id: Optional[str], listed: list[dict], *, effort: Optional[str] = None) -> Optional[str]:
    """The ``--model`` for the picked model: one agy lists, or the one it lists that the
    picked name stands for (the app's ``flash`` is agy's ``gemini-…-flash``); None leaves
    agy on its own default."""
    return model_and_effort(model_id, listed, effort=effort)[0]


def model_and_effort(
    model_id: Optional[str],
    listed: list[dict],
    *,
    effort: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve ``(--model, --effort)`` for an ``agy`` run from ``model_id``, ``effort`` and ``listed``."""
    from openprogram.runtime.harnesses.antigravity import client

    model = str(model_id or "").strip()
    if model.lower() in ("", "default", "auto"):
        return None, None
    norm_effort = str(effort or "").strip().lower()
    if norm_effort in ("", "off", "none", "auto", "default"):
        norm_effort = ""

    # Check variants on grouped models (e.g. gemini-pro-orchestrator-neon).
    for row in listed:
        for variant in row.get("variants") or []:
            if variant.get("id") == model:
                return model, None

    base, embedded = client.split_effort_model(model)
    for row in listed:
        rid = str(row.get("id") or "")
        if not rid:
            continue
        if rid == model or (embedded is not None and rid == base):
            efforts = [str(lv) for lv in row.get("efforts") or [] if lv]
            if efforts:
                chosen = client.nearest_effort(norm_effort or embedded, efforts, default=row.get("default_effort"))
                return (f"{rid}-{chosen}" if chosen else rid), None
            if norm_effort and "orchestrator" not in rid:
                return rid, norm_effort
            return rid, None

    ids = [str(m.get("id") or "") for m in listed if m.get("id")]
    if model in ids:
        return model, (norm_effort if norm_effort and "orchestrator" not in model else None)
    wanted = _tokens(model)
    matches = [i for i in ids if wanted and wanted <= _tokens(i)]
    if not matches:
        return None, None
    best = min(matches, key=lambda i: (len(_tokens(i)), len(i)))
    row = next((m for m in listed if m.get("id") == best), {})
    efforts = [str(lv) for lv in row.get("efforts") or [] if lv]
    if efforts:
        chosen = client.nearest_effort(norm_effort or embedded, efforts, default=row.get("default_effort"))
        return (f"{best}-{chosen}" if chosen else best), None
    return best, (norm_effort if norm_effort and "orchestrator" not in best else None)


# -- one run ------------------------------------------------------------------

def turn_args(binary: str, prompt: str, *, conversation_id: Optional[str] = None, model: Optional[str] = None,
              effort: Optional[str] = None, plan: bool = False, timeout: str = PRINT_TIMEOUT) -> list[str]:
    argv = launch.command(binary)
    # A prompt that starts with a dash is not an option.
    argv += [f"--prompt={prompt}"] if prompt.startswith("-") else ["-p", prompt]
    argv += ["--output-format", "json", "--print-timeout", timeout]
    if conversation_id:
        argv += ["-r", conversation_id]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    if plan:
        argv += ["--mode", "plan"]
    return argv


def parse_envelope(text: str) -> Optional[dict]:
    """The JSON envelope agy prints last; None when it printed none."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        found = json.loads(text)
        return found if isinstance(found, dict) else None
    except json.JSONDecodeError:
        pass
    lines = text.splitlines()
    for start in range(len(lines) - 1, -1, -1):
        if not lines[start].lstrip().startswith("{"):
            continue
        try:
            found = json.loads("\n".join(lines[start:]))
        except json.JSONDecodeError:
            continue
        if isinstance(found, dict):
            return found
    return None


def denied_lines(denied: Any) -> list[str]:
    """``denied_actions`` as agy reports them, one line each."""
    lines = []
    for item in denied if isinstance(denied, list) else ([denied] if denied else []):
        if isinstance(item, str):
            text = item.strip()
        else:
            text = json.dumps(item, ensure_ascii=False, default=str)
        if text:
            lines.append(text)
    return lines


def _load_peer_bus() -> Any:
    import importlib
    from openprogram.runtime.conversation import peer_agents
    return getattr(peer_agents, "bus", None) or importlib.import_module(f"{peer_agents.__name__}.bus")


def _mint_turn_bus_env(
    env: dict[str, str],
    *,
    session_id: str = "",
    branch_id: str = "",
    turn_id: str = "",
    job_id: str = "",
) -> str:
    """Populate ephemeral Unified Bus env vars for a turn subprocess; returns minted token or ''."""
    sid = str(session_id or "").strip()
    bid = str(branch_id or "").strip()
    tid = str(turn_id or "").strip()
    jid = str(job_id or "").strip()
    req = None
    try:
        from openprogram.runtime.agent.turns.request import get_turn_request
        req = get_turn_request()
    except Exception:  # noqa: BLE001
        req = None
    if not sid:
        try:
            from openprogram.runtime.execution.run_control.binding import get_current_session_id
            sid = str(get_current_session_id() or "").strip()
        except Exception:  # noqa: BLE001
            sid = ""
    if not sid and req is not None:
        sid = str(getattr(req, "session_id", "") or "").strip()
    if not bid and req is not None:
        bid = str(getattr(req, "branch_id", "") or "").strip()
    if not tid:
        try:
            from openprogram.state.store import _current_turn_id
            tid = str(_current_turn_id.get() or "").strip()
        except Exception:  # noqa: BLE001
            tid = ""
    if not tid and req is not None:
        tid = str(getattr(req, "assistant_msg_id", "") or "").strip()
    if not jid:
        try:
            from openprogram.runtime.jobs.runner.shared import _current_job_id
            jid = str(_current_job_id.get() or "").strip()
        except Exception:  # noqa: BLE001
            jid = ""
    if not jid and req is not None:
        jid = str(getattr(req, "job_id", "") or "").strip()
    if not sid:
        return ""
    env["OPENPROGRAM_SESSION_ID"] = sid
    with contextlib.suppress(Exception):
        from openprogram.models.gateway.address import worker_base_url
        url = str(worker_base_url() or "").strip()
        if url:
            env["OPENPROGRAM_URL"] = url
    token = ""
    try:
        mint_fn = getattr(_load_peer_bus(), "mint_bus_token", None)
        if callable(mint_fn):
            token = str(mint_fn(session_id=sid, branch_id=bid, turn_id=tid, job_id=jid) or "").strip()
    except Exception:  # noqa: BLE001
        token = ""
    if token:
        env["OPENPROGRAM_BUS_TOKEN"] = token
    return token


def _revoke_turn_bus_token(token: str) -> None:
    if not token:
        return
    with contextlib.suppress(Exception):
        revoke_fn = getattr(_load_peer_bus(), "revoke_bus_token", None)
        if callable(revoke_fn):
            revoke_fn(token)


class Run:
    """One ``agy -p`` of ``binary``: its output kept until it ends; Stop ends it."""

    def __init__(
        self,
        argv: list[str],
        *,
        binary: str,
        cwd: str,
        session_id: str = "",
        branch_id: str = "",
        turn_id: str = "",
        job_id: str = "",
    ) -> None:
        from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
        self._bus_lock = threading.Lock()
        self._bus_token = ""
        env = child_env(binary)  # argv may start with the node.exe behind a batch file
        self._bus_token = _mint_turn_bus_env(
            env, session_id=session_id, branch_id=branch_id, turn_id=turn_id, job_id=job_id,
        )
        started = False
        try:
            self.proc = subprocess.Popen(
                launch.start_argv(argv, env), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, **process_tree_popen_kwargs())
            self.out: list[bytes] = []
            self.said: deque[str] = deque(maxlen=40)
            self._threads = [threading.Thread(target=self._read_out, daemon=True, name="agy-out"),
                             threading.Thread(target=self._read_err, daemon=True, name="agy-err")]
            for thread in self._threads:
                thread.start()
            started = True
        except (OSError, launch.CommandLineError) as exc:
            raise AgyError(**not_started("agy", exc)) from exc
        finally:
            if not started:
                self._revoke_bus_token()

    def _revoke_bus_token(self) -> None:
        lock = getattr(self, "_bus_lock", None)
        if lock is None:
            return
        with lock:
            token = self._bus_token
            self._bus_token = ""
        if token:
            _revoke_turn_bus_token(token)

    def __enter__(self) -> "Run":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        try:
            self.stop()
        finally:
            self._revoke_bus_token()

    def __del__(self) -> None:
        self._revoke_bus_token()

    def _read_out(self) -> None:
        assert self.proc.stdout is not None
        for chunk in iter(lambda: self.proc.stdout.read(65536), b""):  # type: ignore[union-attr]
            self.out.append(chunk)

    def _read_err(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self.said.append(line)

    def poll(self) -> Optional[int]:
        code = self.proc.poll()
        if code is not None:
            self._revoke_bus_token()
        return code

    def wait(self, timeout: float = 10.0) -> Optional[int]:
        exited = False
        try:
            code = self.proc.wait(timeout=timeout)
            exited = True
        except subprocess.TimeoutExpired:
            return None
        finally:
            if exited:
                self._revoke_bus_token()
        for thread in self._threads:
            thread.join(timeout=2.0)
        return code

    def stdout(self) -> str:
        return b"".join(self.out).decode("utf-8", "replace")

    def envelope(self) -> Optional[dict]:
        return parse_envelope(self.stdout())

    def tail(self) -> str:
        """What it said that is not the envelope (stderr, and stdout without one)."""
        out = self.stdout().strip()
        extra = [] if parse_envelope(out) is not None else out.splitlines()[-10:]
        return "\n".join([*self.said, *extra]).strip()

    def stop(self) -> None:
        """End the run: a terminate to its process group, then a kill once it outlasts
        ``STOP_GRACE_SECONDS``."""
        try:
            if self.proc.poll() is not None:
                return
            self._signal(signal.SIGTERM)
            if self.wait(STOP_GRACE_SECONDS) is None:
                self._signal(signal.SIGKILL if sys.platform != "win32" else signal.SIGTERM)
                self.wait(STOP_GRACE_SECONDS)
        finally:
            self._revoke_bus_token()

    def _signal(self, sig: int) -> None:
        try:
            if sys.platform != "win32":
                os.killpg(self.proc.pid, sig)
            else:
                from openprogram.host._platform.processes import kill_process_tree
                kill_process_tree(self.proc.pid)
        except (OSError, ProcessLookupError):
            try:
                if sys.platform == "win32" and sig == signal.SIGTERM:
                    self.proc.terminate()
                else:
                    self.proc.kill()
            except OSError:
                pass
