"""``/import`` in a conversation: what other agents on this computer have, brought over from there.

``/import`` lists what is new, ``/import all`` or ``/import <app>`` brings
over what the settings page ticks, without secrets, ``/import history``
lists the imports and ``/import undo`` takes the last one back.
"""
from __future__ import annotations

import time
from collections import Counter
from typing import Any

from openprogram.operations import import_loading

from .found import APPS

_USAGE = "Usage: /import [all | APP | history | undo], APP one of " + ", ".join(APPS) + "."
_KINDS = {
    "mcp": ("MCP server", "MCP servers"), "skill": ("skill", "skills"), "command": ("command", "commands"),
    "plugin": ("plugin", "plugins"), "hook": ("hook", "hooks"), "instructions": ("instruction file", "instruction files"),
    "rule_file": ("rule file", "rule files"), "memory": ("memory file", "memory files"), "setting": ("setting", "settings"),
}


def counted(items: list[dict[str, Any]]) -> str:
    kinds = Counter(item["kind"] for item in items)
    return ", ".join(f"{kinds[kind]} {words[kinds[kind] != 1]}" for kind, words in _KINDS.items() if kinds[kind])


def renames(rows: list[dict[str, Any]], words: str) -> list[str]:
    """A line for each thing among ``rows`` that has another name here; ``words`` joins the two."""
    return [f"{name['from']} {words.format(name['to'])}." for row in rows for name in row.get("renamed") or ()]


def _listing(items: list[dict[str, Any]]) -> str:
    lines = []
    for app, label in APPS.items():
        new = [i for i in items if i["app"] == app and i["state"] != "present"]
        if new:
            ticked = [i for i in new if i["suggested"]]
            lines.append(f"{label} ({app}): {counted(new)}"
                         + (f"; {len(ticked)} would be imported" if ticked else "; none is imported without being chosen"))
            lines += [f"  {line}" for line in renames(ticked, "is added as {}: the name is in use")]
    if not lines:
        return "Nothing new to import from the other agents on this computer."
    return "\n".join([*lines, "", "/import all brings over what is new, /import APP that of one app, without secrets. "
                      "Settings > Import shows each item, with a preview."])


def _outcome(outcome: dict[str, Any]) -> str:
    done = [r for r in outcome["results"] if r["status"] in ("added", "updated")]
    failed = [r for r in outcome["results"] if r["status"] == "failed"]
    lines = [f"Imported {counted(done)}." if done else "Nothing was imported."]
    lines += renames(done, "is {} here")
    lines += [f"Not imported: {r.get('name') or r['id']}: {r['error']}" for r in failed]
    if outcome["run"]:
        lines.append("/import undo takes it back.")
    return "\n".join(lines)


def _history(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return "Nothing has been imported yet."
    return "\n".join(
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(run['at']))}  "
        f"{counted(run['items']) or 'conversations'}{' (undone)' if run['undone_at'] else ''}" for run in runs)


def undone(outcome: dict[str, Any]) -> str:
    said = Counter(r["status"] for r in outcome["results"])
    lines = [f"Taken back: {said['undone']}."]
    for status, words in (("kept", "changed here since, and kept"), ("gone", "no longer here")):
        names = [r["name"] for r in outcome["results"] if r["status"] == status]
        if names:
            lines.append(f"{', '.join(names)}: {words}.")
    lines += [f"Not taken back: {r['name']}: {r.get('error', '')}" for r in outcome["results"] if r["status"] == "failed"]
    return "\n".join(lines)


def import_command(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    from . import bring, history, scan
    from .bringing import undo

    if (session_ctx or {}).get("scoped"):
        return {"text": "Only the owner of this computer can import its other agents' setup."}
    word = " ".join(raw_args.split()).lower()
    if word == "history":
        return {"text": _history(history())}
    if word == "undo":
        try:
            outcome = undo()
        except LookupError as exc:
            return {"text": f"{str(exc).capitalize()}."}
        import_loading.load(outcome)
        return {"text": undone(outcome)}
    if word and word != "all" and word not in APPS:
        return {"text": _USAGE}
    items = scan()["items"]
    if not word:
        return {"text": _listing(items)}
    chosen = [i["id"] for i in items if i["suggested"] and word in ("all", i["app"])]
    if not chosen:
        return {"text": "Nothing new is ticked there. Settings > Import shows what can be chosen."}
    outcome = bring(chosen)
    import_loading.load(outcome)
    return {"text": _outcome(outcome)}
