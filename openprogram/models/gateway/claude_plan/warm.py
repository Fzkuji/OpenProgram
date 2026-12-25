"""Starting a Claude plan's next window as soon as the last one resets.

After yetone/magpie ``internal/provider/claude_warmup.go``
(``KeepClaudeWindowsWarm``, ``claudeWindowsExpected``),
``internal/provider/codex_warmup.go`` (``codexWarmer.warmNow``, ``warmDue``,
``movedOn``, ``idle``, ``asOf``, ``withExpected``, ``windowAbsent``,
``windowSeen``, ``keepWarm``) and ``internal/gateway/claude_warmup.go``
(``warmClaude``, ``askClaude``, ``claudeUsage``, ``claudeWarmArgs``,
``claudeUsageArgs``, ``claudeLimitRow``) (MIT License, Copyright (c) yetone).

A Claude window, the 5-hour one and the weekly one, starts at the account's
first request after it resets. With the Claude Code row's "Warm-up" set
(``week``: the weekly window on its reset; ``all``: the 5-hour one too), a
keeper looks at each Claude Code row beside its Claude plan every
:data:`EVERY`, reads what the plan has used through Claude Code's own
``/usage`` (``claude -p /usage``, which asks only the usage endpoint), and
sends a window that has started over one "hi" at Haiku through the user's
own ``claude``, so the window counts from then. The sign-in is Claude
Code's, never read here. When each window was last started is kept in
``<gateway>/claude-warmup.json``.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

_log = logging.getLogger(__name__)

#: The Claude Code row's choice, and its values (magpie ``ClaudeWarmup``, ``Warmups``).
FIELD = "warmup"
WARMUPS = (("week", "Weekly window"), ("all", "Weekly and 5-hour windows"))
WARMUPS_ZH = {"week": ("每周用量窗口",), "all": ("每周和 5 小时用量窗口",)}
#: How often the windows are looked at (magpie ``codexWarmEvery``).
EVERY = 300.0
#: How long after starting the keeper first looks (magpie ``keepWarm``'s first timer).
FIRST = 120.0
#: How far into a window it is still taken as unused (magpie ``warmSlack``).
SLACK = 600.0
#: How many failed warm-ups one reset gets (magpie ``warmTries``).
TRIES = 3
#: How long a window a warm-up left not started waits for the next, doubling (magpie ``warmRetry``).
RETRY = 900.0
RETRY_MAX = 4 * 3600.0
#: How long one Claude Code run may take.
RUN_LONGEST = 120.0

HOUR = 3600.0
#: The windows every Claude plan has (magpie ``claudeWindowsExpected``).
EXPECTED = (("5 hours", 5 * HOUR), ("7 days", 7 * 24 * HOUR))
#: The usage endpoint's rows by kind (magpie ``claudeLimitRow``).
KINDS = {"session": ("5 hours", 5 * HOUR), "weekly_all": ("7 days", 7 * 24 * HOUR)}
#: The settings a warm-up's and a reading's Claude Code run with (magpie ``disableDeepLinkSettings``).
SETTINGS = json.dumps({"disableDeepLinkRegistration": "disable"}, separators=(",", ":"))


@dataclass
class Window:
    """One window as read: ``used`` 0-100, ``resets_at`` epoch seconds or None."""

    name: str
    span: float
    used: float = 0.0
    resets_at: Optional[float] = None


# Asking Claude Code (magpie askClaude, claudeUsage)

def warm_args(model: str = "haiku") -> list[str]:
    """magpie ``claudeWarmArgs``: none of its tools, settings or MCP servers, nothing kept on disk."""
    return ["-p", "--output-format", "json", "--model", model, "--tools", "", "--strict-mcp-config",
            "--setting-sources", "", "--settings", SETTINGS, "--no-session-persistence"]


def usage_args() -> list[str]:
    """magpie ``claudeUsageArgs``: verbose, for the usage_report the windows are read from."""
    return ["-p", "/usage", "--output-format", "json", "--verbose", "--tools", "", "--strict-mcp-config",
            "--setting-sources", "", "--settings", SETTINGS, "--no-session-persistence"]


def _run(args: list[str], cfg: Optional[Path], stdin: str, quiet_kept: bool) -> tuple[int, str, str]:
    from .plan import QUIET_ENV, _picked_ttl, binary, run_env
    exe = binary()
    if not exe:
        raise RuntimeError("Claude Code isn't installed on this computer")
    from openprogram.host._platform.process_ownership import run_with_deadline
    from ..claude_code_port import command, start_argv
    env = run_env(dict(os.environ), _picked_ttl(os.environ, cfg), cfg)
    if not quiet_kept:
        # without nonessential traffic /usage shows only a reading another
        # run left, so it stays only as the user set it (magpie claudeUsageEnv)
        for name in QUIET_ENV:
            if not os.environ.get(name):
                env.pop(name, None)
    try:
        argv = start_argv([*command(exe), *args], env)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    tmp = tempfile.mkdtemp(prefix="openprogram-claude-")
    try:
        done = run_with_deadline(argv, cwd=tmp, input=stdin, text=True, encoding="utf-8", errors="replace",
                                 env=env, timeout=RUN_LONGEST)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return done.returncode, done.stdout, done.stderr


def _clip(text: str) -> str:
    text = text.strip()
    return text[:300] + "…" if len(text) > 300 else text


def _result(out: str) -> Optional[dict[str, Any]]:
    """The run's result: the object ``--output-format json`` prints, or the
    last result in the array ``--verbose`` makes it."""
    try:
        data = json.loads(out)
    except ValueError:
        return None
    if isinstance(data, list):
        data = next((m for m in reversed(data) if isinstance(m, dict) and m.get("type") == "result"), None)
    return data if isinstance(data, dict) else None


def ask(cfg: Optional[Path], model: str = "haiku") -> str:
    """Have Claude Code answer one "hi" at ``model`` on the sign-in in ``cfg``
    (None for its own folder): ``""``, else what failed (magpie ``askClaude``)."""
    try:
        code, out, err = _run(warm_args(model), cfg, "hi", True)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return str(exc)
    res = _result(out)
    if res is not None and res.get("is_error"):
        return "Claude Code: " + _clip(str(res.get("result") or ""))
    if code != 0:
        return "Claude Code: " + _clip(err or out or f"exit {code}")
    return ""


def _when(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def windows_of(out: str) -> Optional[list[Window]]:
    """The plan's windows from ``/usage``'s verbose output: the usage_report's
    limits rows (magpie ``claudeLimitRow``), None where it has none."""
    try:
        data = json.loads(out)
    except ValueError:
        return None
    for message in data if isinstance(data, list) else [data]:
        report = message.get("usage_report") if isinstance(message, dict) else None
        limits = (report or {}).get("rate_limits") if isinstance(report, dict) else None
        rows = limits.get("limits") if isinstance(limits, dict) else None
        if not isinstance(rows, list):
            continue
        out_rows = []
        for row in rows:
            if not isinstance(row, dict) or row.get("kind") not in KINDS or row.get("percent") is None:
                continue
            name, span = KINDS[row["kind"]]
            try:
                used = float(row["percent"])
            except (TypeError, ValueError):
                continue
            out_rows.append(Window(name, span, used, _when(row.get("resets_at"))))
        return out_rows
    return None


def usage(cfg: Optional[Path]) -> tuple[Optional[list[Window]], str]:
    """The plan's windows as Claude Code's ``/usage`` reads them, else what failed (magpie ``claudeUsage``)."""
    try:
        code, out, err = _run(usage_args(), cfg, "", False)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    res = _result(out)
    if res is not None and res.get("is_error"):
        return None, "Claude Code: " + _clip(str(res.get("result") or ""))
    found = windows_of(out)
    if found is None:
        return None, "Claude Code: " + _clip(err or "/usage said no windows")
    return found, ""


# When a window wants starting (magpie codexWarmer.warmNow)

def as_of(w: Window, now: float) -> Window:
    """``w`` as of now: a window whose reset has passed has started over (magpie ``asOf``)."""
    if w.resets_at is not None and now >= w.resets_at:
        return Window(w.name, w.span, 0.0, None)
    return w


def idle(w: Window, now: float) -> bool:
    """Not started: nothing used, its reset a whole window away or not known (magpie ``idle``)."""
    return w.used == 0 and (w.resets_at is None or w.resets_at - now >= w.span - SLACK)


def moved_on(p: dict[str, Any], cur: Window) -> bool:
    """It now resets later than it ran to and than the window the last warm-up started (magpie ``movedOn``)."""
    if cur.resets_at is None:
        return True
    if cur.resets_at - float(p.get("resetsAt") or 0) < SLACK:
        return False
    warmed = float(p.get("warmed") or 0)
    return not warmed or cur.resets_at - (warmed + cur.span) >= SLACK


def due(p: dict[str, Any], seen: bool, cur: Window, now: float) -> bool:
    """magpie ``warmDue``: unused, and started over since it was seen as ``p``, or seen first."""
    if seen and p.get("pending"):
        return True
    if not seen:
        return idle(cur, now)
    if p.get("idle") and idle(cur, now):
        return now >= float(p.get("retry") or 0)
    if float(p.get("used") or 0) - cur.used >= 1:
        return True
    resets = float(p.get("resetsAt") or 0)
    if resets and idle(cur, now) and moved_on(p, cur):
        return True
    if resets and now >= resets:
        return idle(cur, now)
    if not resets and not float(p.get("used") or 0):
        return idle(cur, now) and now >= float(p.get("retry") or 0)
    return False


def _seen(ws: list[Window], name: str, now: float) -> dict[str, Any]:
    for w in ws:
        if w.name == name:
            cur = as_of(w, now)
            return {"used": cur.used, **({"resetsAt": cur.resets_at} if cur.resets_at is not None else {})}
    return {"used": 0.0}


def _absent(ws: list[Window], w: Window, p: dict[str, Any], now: float) -> bool:
    """A window every plan is expected to have that this one hasn't (magpie ``windowAbsent``)."""
    if any(x.name == w.name for x in ws):
        return False
    shorter = any(x.span < w.span and not idle(as_of(x, now), now) for x in ws)
    return bool(p.get("absent")) or not p.get("resetsAt") and not p.get("used") and shorter


def warm_now(which: str, windows: list[Window], prev: dict[str, dict[str, Any]], send: Callable[[], str],
             now: float) -> tuple[dict[str, dict[str, Any]], list[str], str]:
    """One account looked at (magpie ``warmNow``): what is kept of its windows
    next, the windows a request went for, and what failed."""
    nxt: dict[str, dict[str, Any]] = {}
    started: list[str] = []
    unstarted: dict[str, bool] = {}
    names = {w.name for w in windows}
    for w in [*windows, *(Window(n, s) for n, s in EXPECTED if n not in names)]:
        short = w.span < 24 * HOUR
        if not (which == "all" or which and not short):
            continue
        p = prev.get(w.name)
        seen = p is not None
        p = p or {}
        if _absent(windows, w, p, now):
            nxt[w.name] = {"absent": True}
            continue
        cur = as_of(w, now)
        unstarted[w.name] = idle(cur, now)
        n: dict[str, Any] = {"used": cur.used, **({"warmed": p["warmed"]} if p.get("warmed") else {})}
        if cur.resets_at is not None:
            n["resetsAt"] = cur.resets_at
        if unstarted[w.name]:
            n.update({k: p[k] for k in ("idle", "retry") if p.get(k)})
        if due(p, seen, cur, now):
            started.append(w.name)
            n = dict(p)  # kept as it was until a request goes, so it is due again
        nxt[w.name] = n
    if not started:
        return nxt, [], ""
    error = send()
    for name in started:
        p = prev.get(name) or {}
        if not error:
            n = {**_seen(windows, name, now), "warmed": now}
        elif int(p.get("failed") or 0) + 1 >= TRIES:
            n = _seen(windows, name, now)  # given up on this reset
        else:
            n = {**nxt[name], "pending": True, "failed": int(p.get("failed") or 0) + 1}
        if not n.get("pending") and unstarted.get(name):
            # not started as far as is known: another later
            idles = int(p.get("idle") or 0)
            n["idle"] = idles + 1
            n["retry"] = now + min(RETRY * (1 << min(idles, 8)), RETRY_MAX)
        nxt[name] = n
    return nxt, started, error


# The keeper (magpie keepWarm)

_lock = threading.Lock()
_thread: Optional[threading.Thread] = None
_stop = threading.Event()


def _path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "claude-warmup.json"


def _load() -> dict[str, Any]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict[str, Any]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    from openprogram.host._platform.filesystem import replace_file
    replace_file(tmp, path)


def accounts() -> list[tuple[str, str]]:
    """Each Claude Code row beside its Claude plan with a warm-up set: (row, which)."""
    from .. import stash
    from ..agents.claude_code import LOGIN_PLAN
    from .plan import AGENT, _kept
    out = []
    for agent, record in stash.connected().items():
        if agent != AGENT and not agent.startswith(AGENT + "#"):
            continue
        values = (record or {}).get("values") or {}
        if values.get("login") != LOGIN_PLAN:
            continue
        which = _kept(agent).get(FIELD, "")
        if which in {w for w, _ in WARMUPS}:
            out.append((agent, which))
    return out


def look(now: Optional[float] = None) -> list[tuple[str, list[str], str]]:
    """Look at every account once: (row, windows a request went for, what failed)."""
    from .plan import _config_dir
    now = time.time() if now is None else now
    state = _load()
    changed = False
    out = []
    for agent, which in accounts():
        cfg = _config_dir(agent)
        windows, error = usage(cfg)
        if windows is None:
            _log.info("Claude warm-up: %s's windows not read: %s", agent, error)
            continue  # nothing known: what was seen stands
        prev = state.get(agent) if isinstance(state.get(agent), dict) else {}
        nxt, started, error = warm_now(which, windows, prev, lambda cfg=cfg: ask(cfg), now)
        if started:
            out.append((agent, started, error))
        if nxt != prev:
            state[agent], changed = nxt, True
    if changed:
        _save(state)
    return out


def _keep() -> None:
    wait = FIRST
    while not _stop.wait(wait):
        wait = EVERY
        try:
            for agent, started, error in look():
                if error:
                    _log.info("Claude warm-up: %s's %s window: %s", agent, ", ".join(started), error)
                else:
                    _log.info("Claude warm-up: started %s's %s window", agent, ", ".join(started))
        except Exception:  # noqa: BLE001 - a round that failed is tried again next time
            _log.debug("Claude warm-up round failed", exc_info=True)


def start() -> None:
    """Start the keeper once; it does nothing while no row has a warm-up set."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_keep, name="claude-warmup", daemon=True)
        _thread.start()


def stop() -> None:
    _stop.set()
