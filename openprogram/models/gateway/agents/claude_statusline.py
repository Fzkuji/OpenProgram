"""Claude Code's status line, OpenProgram's: the model a session is on, then
the use of each subscription window OpenProgram last read.

After yetone/magpie ``internal/agent/claude_statusline.go``,
``internal/provider/statusline.go`` and ``internal/gateway/statusline.go``
(MIT License, Copyright (c) yetone). The Claude Code row offers it as a
switch (``statusline``): on writes settings.json's ``statusLine`` to run this
module with OpenProgram's own Python by its full path (a terminal's
``python`` may be another, or none), off takes out only a status line that
runs it. A status line of the user's own (claude-hud, a script) is never
written over: the switch isn't offered while one is there. Claude Code
watches settings.json and runs a changed ``statusLine`` command in its open
sessions too, with the session's JSON on stdin, so nothing needs a restart.
Only on this computer: a WSL distro's Claude Code would run a Windows
program through interop, which isn't tried.

The line is made from what OpenProgram's gateway kept of each account's
windows (``usage.db``'s ``quota_snapshots``, the Usage page's own figures),
read without asking any vendor, so it costs nothing per message::

    → openai/gpt-5.5 | openai-codex a@example.com* 5h 62% 7d 41%

The accounts are those that answered a request through the gateway in the
last 30 days, ``*`` on the one that answered last, else every one that has
windows; each by the name the user gave it or its sign-in's email. Names
given as arguments (a provider, an account's id or name) keep only those,
as ``magpie statusline claude a@example.com`` does. The gateway's
``GET /gateway/openai/v1/openprogram/statusline`` prints the same line from
the same ledger (:func:`read`, :func:`line`), for a Claude Code on another
computer.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Optional

#: The module the status line runs (``python -I -m``).
MODULE = "openprogram.models.gateway.agents.claude_statusline"
#: What the switch's one choice says before it is made.
NOTE = "the 5h and 7d use of the subscriptions OpenProgram serves, under Claude Code's prompt"
NOTE_ZH = "在 Claude Code 的输入框下方显示 OpenProgram 所用订阅的 5 小时和 7 天用量"
#: Limits that are no usage window: per-minute headroom and balances.
_NOT_WINDOWS = frozenset({"rpm", "tpm", "tpm_in", "tpm_out", "balance", "key_limit", "credits"})
#: Window names as the line shortens them (magpie's "5h", "7d").
_SHORT = {"Daily": "1d", "Weekly": "7d", "Monthly": "30d", "Annual": "1y"}


# The command (magpie claudeStatusCommand, claudeStatusOurs, shellWord)

def _quoted(word: str) -> str:
    if any(c in word for c in " \t'\"\\$`!&;|<>()*?[]#~{}"):
        return "'" + word.replace("'", "'\\''") + "'"
    return word


def command(exe: str, db: Path | str, windows: bool = False) -> str:
    """The ``statusLine`` command that runs this module with ``exe`` on the
    ledger ``db``: each path one word for Claude Code's shell (bash, Git Bash
    on Windows, where a path is written with forward slashes)."""
    exe, db = str(exe), str(db)
    if windows:
        exe, db = exe.replace("\\", "/"), db.replace("\\", "/")
    return " ".join([_quoted(exe), "-I", "-m", MODULE, "--db", _quoted(db)])


def shell_word(s: str) -> tuple[str, str, bool]:
    """``s``'s first word as a POSIX shell reads it ('…', "…" with its
    escapes, a bare backslash), up to unquoted space, and the rest; ok is
    False for a quote left open or an operator in it."""
    out: list[str] = []
    i = 0
    while i < len(s):
        c = s[i]
        if c in " \t\n":
            return "".join(out), s[i:], True
        if c in ";&|<>()`$":
            return "", "", False
        if c == "'":
            end = s.find("'", i + 1)
            if end < 0:
                return "", "", False
            out.append(s[i + 1:end])
            i = end + 1
            continue
        if c == '"':
            i += 1
            while True:
                if i >= len(s):
                    return "", "", False
                if s[i] == '"':
                    break
                if s[i] in "$`":
                    return "", "", False
                if s[i] == "\\" and i + 1 < len(s) and s[i + 1] in '"\\$`':
                    i += 1
                out.append(s[i])
                i += 1
            i += 1
            continue
        if c == "\\":
            if i + 1 < len(s):
                out.append(s[i + 1])
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out), "", True


def words(cmd: str) -> Optional[list[str]]:
    """Every word of ``cmd``, ``None`` when it runs more than one plain command."""
    found: list[str] = []
    rest = cmd
    while True:
        rest = rest.lstrip(" \t")
        if not rest:
            return found
        word, rest, ok = shell_word(rest)
        if not ok:
            return None
        found.append(word)


def ours(cmd: Any) -> bool:
    """A status line command runs OpenProgram's line and nothing else: a
    Python by any path with ``-m`` this module (a status line that runs more,
    ``&&`` a script or ``|`` a filter, is the user's)."""
    if not isinstance(cmd, str):
        return False
    said = words(cmd)
    if not said or len(said) < 3:
        return False
    try:
        at = said.index(MODULE)
    except ValueError:
        return False
    return at >= 1 and said[at - 1] == "-m"


def status_line(doc: dict[str, Any]) -> tuple[bool, bool]:
    """Whether settings ``doc`` has a status line, and whether it is OpenProgram's."""
    if "statusLine" not in doc:
        return False, False
    line = doc.get("statusLine")
    return True, isinstance(line, dict) and ours(line.get("command"))


def entry(exe: str, db: Path | str, windows: bool = False) -> dict[str, str]:
    """settings.json's ``statusLine`` for OpenProgram's line."""
    return {"type": "command", "command": command(exe, db, windows)}


# The line (magpie provider.StatuslineText, StatuslineCards, StatuslineCard)

#: How far back a call through the gateway makes an account "lately served"
#: (magpie ``servedKeep``: 30 days).
SERVED_DAYS = 30


def _limits(db: Path) -> list[dict[str, Any]]:
    """The kept quota limits in ``db``, read only (a status line never writes)."""
    if not db.is_file():
        return []
    conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.5)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT provider, account, limit_key, label, used_fraction, window_minutes, resets_at "
            "FROM quota_snapshots ORDER BY provider, account, window_minutes, limit_key").fetchall()
        return [dict(row) for row in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _served(db: Path, now: Optional[float] = None) -> dict[tuple[str, str], float]:
    """When each account last answered a request through the gateway in the
    last :data:`SERVED_DAYS` days, by ``(provider, credential id)`` (magpie
    ``LastServed``): the ledger's harness calls, read only."""
    if not db.is_file():
        return {}
    now = time.time() if now is None else now
    conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.5)
    try:
        rows = conn.execute(
            "SELECT provider, COALESCE(credential_id, ''), MAX(ts) FROM usage_events "
            "WHERE call_kind = 'harness' AND ts >= ? GROUP BY provider, COALESCE(credential_id, '')",
            (now - SERVED_DAYS * 86400,)).fetchall()
        return {(str(p or ""), str(a or "")): float(t) for p, a, t in rows if p and t}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _names(db: Path, accounts: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """The name each account is shown by: the one the user gave it, else its
    sign-in's email (magpie ``Alias``, ``User``), read from the credential
    lists beside ``db`` (``<state>/auth/<provider>/credentials.json``); never a
    key or a token."""
    out: dict[tuple[str, str], str] = {}
    lists: dict[str, list[Any]] = {}
    for provider, account in accounts:
        if not provider or not account:
            continue
        if provider not in lists:
            try:
                doc = json.loads((db.parent / "auth" / provider / "credentials.json").read_text(encoding="utf-8"))
                found = doc.get("credentials") if isinstance(doc, dict) else None
                lists[provider] = found if isinstance(found, list) else []
            except (OSError, ValueError):
                lists[provider] = []
        for cred in lists[provider]:
            if isinstance(cred, dict) and cred.get("id") == account:
                identity = cred.get("identity") if isinstance(cred.get("identity"), dict) else {}
                name = str(cred.get("label") or identity.get("email") or "").strip()
                if name:
                    out[(provider, account)] = name
                break
    return out


def read(db: Optional[Path], now: Optional[float] = None) -> dict[str, Any]:
    """What the line is made of, from the ledger ``db``: the kept windows,
    when each account last answered, and their names. The status line and the
    gateway's ``…/openprogram/statusline`` both read it here, so the two never
    differ (magpie: both print ``provider.StatuslineText``)."""
    if db is None:
        return {"rows": [], "served": {}, "names": {}}
    try:
        rows = _limits(db)
        served = _served(db, now)
    except (OSError, sqlite3.Error):
        rows, served = [], {}
    pairs = {(str(r.get("provider") or ""), str(r.get("account") or "")) for r in rows}
    return {"rows": rows, "served": served, "names": _names(db, pairs)}


def _served_at(provider: str, account: str, served: dict[tuple[str, str], float]) -> Optional[float]:
    """When a card's account last answered: its own calls, or for a card no
    account names any of the provider's (magpie ``servedBy.at``)."""
    if account:
        return served.get((provider, account))
    times = [t for (p, _), t in served.items() if p == provider]
    return max(times) if times else None


def matches(card: dict[str, Any], only: Iterable[str]) -> bool:
    """A card is one ``only`` names: by its provider, its account's id or name,
    or ``provider/account`` (magpie ``StatuslineMatches``)."""
    names = [card["provider"], card.get("account") or "", card.get("name") or ""]
    names += [f"{card['provider']}/{n}" for n in names[1:] if n]
    wanted = {o.strip().lower() for o in only if o and o.strip()}
    return any(n and n.lower() in wanted for n in names)


def cards(rows: Iterable[dict[str, Any]], model: str = "", only: Iterable[str] = (), *,
          served: Optional[dict[tuple[str, str], float]] = None,
          names: Optional[dict[tuple[str, str], str]] = None) -> list[dict[str, Any]]:
    """The accounts with windows to show, each ``{provider, account, name,
    windows, last_served_at, last}`` (magpie ``StatuslineCards``): those named
    in ``only``; else those that answered through the gateway lately; else
    all. ``last`` is on the one that answered last. ``model`` picks none: the
    line names it apart."""
    del model
    served, names = served or {}, names or {}
    accounts: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("limit_key") in _NOT_WINDOWS or row.get("used_fraction") is None:
            continue
        accounts.setdefault((str(row.get("provider") or ""), str(row.get("account") or "")), []).append(row)
    found = []
    for (p, a), windows in accounts.items():
        if p:
            found.append({"provider": p, "account": a, "name": names.get((p, a), ""), "windows": windows,
                          "last_served_at": _served_at(p, a, served), "last": False})
    latest = max((c["last_served_at"] for c in found if c["last_served_at"]), default=None)
    for card in found:
        card["last"] = latest is not None and card["last_served_at"] == latest
    only = [o for o in only if o and o.strip()]
    if only:
        return [card for card in found if matches(card, only)]
    lately = [card for card in found if card["last_served_at"]]
    return lately or found


def card_text(card: dict[str, Any], number: int = 0, now: Optional[float] = None) -> str:
    """One account: ``codex a@x.com* 5h 62% 7d 41%`` (magpie
    ``StatuslineCard``): its name when it has one, else ``#2`` and on for a
    provider's second account; ``*`` on the one that answered last. A window
    that has started again since it was read is 0%."""
    now = time.time() if now is None else now
    name = card["provider"]
    if card.get("name"):
        name += " " + card["name"]
    elif number > 1:
        name += f"#{number}"
    if card.get("last"):
        name += "*"
    cells = [name]
    for window in card["windows"]:
        label = str(window.get("label") or window.get("limit_key") or "")
        label = _SHORT.get(label, label)
        resets = window.get("resets_at")
        used = 0.0 if resets is not None and float(resets) <= now else float(window["used_fraction"]) * 100
        cells.append(f"{label} {used:.0f}%")
    return " ".join(cells)


def line(rows: Iterable[dict[str, Any]], model: str = "", only: Iterable[str] = (),
         now: Optional[float] = None, *, served: Optional[dict[tuple[str, str], float]] = None,
         names: Optional[dict[tuple[str, str], str]] = None) -> str:
    """The whole line: ``→ model`` when the session has one, then the accounts."""
    parts = [f"→ {model}"] if model else []
    seen: dict[str, int] = {}
    for card in cards(rows, model, only, served=served, names=names):
        seen[card["provider"]] = seen.get(card["provider"], 0) + 1
        parts.append(card_text(card, seen[card["provider"]], now))
    return " | ".join(parts)


def session_model(stdin: str) -> str:
    """The model in Claude Code's JSON for the status line, ``[1m]`` taken off."""
    try:
        data = json.loads(stdin) if stdin.strip() else {}
    except ValueError:
        return ""
    model = data.get("model") if isinstance(data, dict) else None
    if isinstance(model, dict):
        model = model.get("id") or model.get("display_name")
    return str(model or "").removesuffix("[1m]").strip()


def main(argv: Optional[list[str]] = None) -> int:
    """Print the line for the session on stdin; never fails (a status line
    that errs shows nothing at all)."""
    args = list(sys.argv[1:] if argv is None else argv)
    db: Optional[Path] = None
    only: list[str] = []
    while args:
        arg = args.pop(0)
        if arg == "--db" and args:
            db = Path(args.pop(0))
        else:
            only += [name for name in arg.split(",") if name.strip()]
    try:
        stdin = sys.stdin.read(1 << 20) if not sys.stdin.isatty() else ""
    except (OSError, ValueError):
        stdin = ""
    model = session_model(stdin)
    made = read(db)
    sys.stdout.write(line(made["rows"], model, only, served=made["served"], names=made["names"]) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    # The line has an arrow and account names; ``-I`` ignores PYTHONUTF8, and
    # the Windows code page cannot write every one of them.
    from openprogram.host._platform.environment import ensure_utf8_stdio

    ensure_utf8_stdio()
    sys.exit(main())
