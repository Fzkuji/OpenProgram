"""The hooks of Claude Code, Codex and Cursor as entries of the setting ``hooks``.

Claude Code and Codex write ``{event: [{matcher, hooks: [{type, command,
…}]}]}``. A hook here gets the same input and answers with the same exit
codes and JSON (``runtime.events.claude_hooks``), so its command is copied
as it is. Cursor writes ``{event: [{command, matcher, …}]}`` with an input
and answers of its own; the copy names Cursor's event, by which it is run
in Cursor's way (``runtime.events.cursor_hooks``). Left out and counted: a
hook for an event OpenProgram does not have, and one of another type than a
command, a web address or a prompt.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterator

from openprogram.runtime.events.claude_hooks import CLAUDE_EVENTS, matcher_problem
from openprogram.runtime.events.cursor_hooks import CURSOR_EVENTS
from openprogram.runtime.events.registry import EVENTS

from .found import HOOK, Found, without_secrets

#: Claude Code gives a command this long when it does not say.
_COMMAND_SECONDS = 600
_LONGEST = 300
_KEPT = {"command": ("command", "shell", "args", "async", "if"), "http": ("type", "url", "headers", "if"),
         "prompt": ("type", "prompt", "if")}
_OWN = re.compile(r"(?i)\bopenprogram\b")


def _entry(matcher: str, hook: dict[str, Any]) -> dict[str, Any] | None:
    kind = str(hook.get("type") or "command")
    needs = {"command": "command", "http": "url", "prompt": "prompt"}.get(kind)
    if needs is None or matcher_problem(matcher) or hook.get("asyncRewake") \
            or not isinstance(hook.get("if") or "", str):
        return None
    hook = dict(hook)
    if kind == "command" and os.name == "nt" and isinstance(hook.get("commandWindows"), str):
        hook["command"] = hook["commandWindows"]
    if not isinstance(hook.get(needs), str) or not hook[needs].strip() \
            or hook.get("shell") not in (None, "bash", "powershell"):
        return None
    entry = {key: hook[key] for key in _KEPT[kind] if hook.get(key) not in (None, False)}
    if matcher not in ("", "*"):
        entry["matcher"] = matcher
    if hook.get("onFailure") == "block":
        entry["fail_closed"] = True
    seconds = hook.get("timeout")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
        seconds = _COMMAND_SECONDS if kind == "command" else 0
    if seconds:
        entry["timeout"] = max(1, min(int(seconds), _LONGEST))
    return entry


def _clean(entry: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    clean, held = {}, []
    for key, value in entry.items():
        if isinstance(value, str):
            value, names = without_secrets(value)
            held += names
        elif isinstance(value, dict):
            pairs = {name: without_secrets(f"{name}: {text}") for name, text in value.items()}
            held += [name for name, (_text, names) in pairs.items() if names]
            value = {name: "" if pairs[name][1] else text for name, text in value.items()}
        elif isinstance(value, list):
            parts = [without_secrets(str(part)) for part in value]
            held += [name for _text, names in parts for name in names]
            value = [text for text, _names in parts]
        clean[key] = value
    return clean, list(dict.fromkeys(held))


def _found(app: str, event: str, here: str, matcher: str, entry: dict[str, Any], source: Path) -> Found:
    from .sources import fingerprint

    clean, held = _clean(entry)
    text = str(clean.get("command") or clean.get("url") or clean.get("prompt"))
    narrowed = " · ".join(part for part in (matcher if matcher != "*" else "", entry.get("if")) if part)
    return Found(app, HOOK, f"{event}/{fingerprint(entry)[:12]}", text[:120], str(source),
                 detail=f"{event} · {narrowed}" if narrowed else event,
                 payload={"event": here, "entry": entry, "clean": clean}, secrets=held,
                 # It runs a program in every conversation: the person says so.
                 suggested=False)


def read_cursor(app: str, hooks: Any, source: Path, left_out: Any) -> Iterator[Found]:
    """The items of the ``hooks`` of Cursor's ``hooks.json``, whose commands start in the folder it is in."""
    if not isinstance(hooks, dict):
        return
    skipped = 0
    for event, listed in hooks.items():
        here = CURSOR_EVENTS.get(event, ("", ()))[0]
        for hook in listed if isinstance(listed, list) else ():
            if not isinstance(hook, dict) or _OWN.search(str(hook.get("command") or "")):
                continue
            kind = str(hook.get("type") or "command")
            matcher = str(hook.get("matcher") or "").strip()
            text = hook.get("prompt" if kind == "prompt" else "command")
            if here not in EVENTS or kind not in ("command", "prompt") or not isinstance(text, str) \
                    or not text.strip() or matcher != "*" and not _usable(matcher):
                skipped += 1
                continue
            entry: dict[str, Any] = {"type": "prompt", "prompt": text} if kind == "prompt" else {"command": text}
            entry["cursor_event"] = event
            if kind == "command":
                entry["cwd"] = str(source.parent)
            if matcher not in ("", "*"):
                entry["matcher"] = matcher
            if hook.get("failClosed") is True:
                entry["fail_closed"] = True
            if event == "stop" and "loop_limit" in hook:
                entry["loop_limit"] = hook["loop_limit"]
            seconds = hook.get("timeout")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0:
                entry["timeout"] = max(1, min(int(seconds), _LONGEST))
            yield _found(app, event, here, matcher, entry, source)
    if skipped:
        left_out(app, HOOK, skipped, "hook_kind")


def _usable(matcher: str) -> bool:
    try:
        re.compile(matcher)
    except re.error:
        return False
    return True


def read(app: str, hooks: Any, source: Path, left_out: Any) -> Iterator[Found]:
    """The items of one ``hooks`` value; ``left_out(app, kind, count, reason)`` is told what is not offered."""
    if not isinstance(hooks, dict):
        return
    skipped = 0
    for event, groups in hooks.items():
        here = CLAUDE_EVENTS.get(event, "")
        for group in groups if isinstance(groups, list) else ():
            if not isinstance(group, dict):
                continue
            matcher = str(group.get("matcher") or "").strip()
            for hook in group.get("hooks") if isinstance(group.get("hooks"), list) else ():
                if not isinstance(hook, dict) or _OWN.search(str(hook.get("command") or hook.get("url") or "")):
                    continue  # One of OpenProgram's own connections to the app.
                entry = _entry(matcher, hook) if here in EVENTS else None
                if entry is None:
                    skipped += 1
                    continue
                yield _found(app, event, here, matcher, entry, source)
    if skipped:
        left_out(app, HOOK, skipped, "hook_kind")
