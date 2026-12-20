"""``openprogram config set``: what a setting was, what it is, and from when."""
from __future__ import annotations

import sys
from typing import Any

from openprogram.interfaces.cli import terminal


def _shown(row: dict[str, Any]) -> str:
    if "set" in row:  # a secret: whether there is one is all that is told
        return "(set)" if row["set"] else "(not set)"
    value = row.get("value")
    if isinstance(value, bool):
        return "on" if value else "off"
    return "(empty)" if value in (None, "") else str(value)


def set_value(key: str, value: str, known: dict[str, dict]) -> int:
    """Set ``key``; ``known`` has every setting as it was. 2 for a value that is not taken."""
    from openprogram.host.worker.ports import with_port_owner_note
    from openprogram.state.settings import get_settings, set_setting

    before = known.get(key)
    result = with_port_owner_note(key, set_setting(key, value))
    if result.get("error"):
        if before is None:
            from difflib import get_close_matches

            near = get_close_matches(key, list(known), n=3, cutoff=0.6)
            terminal.say("failed", f'There is no setting "{key}".', detail=f"Closest: {', '.join(near)}" if near else "",
                         hint="openprogram config list", stream=sys.stderr)
        else:
            terminal.say("failed", str(result["error"]), detail=f"It is still {_shown(before)}.", stream=sys.stderr)
        return 2
    later = result.get("applied") == "next_start"
    secret = before is not None and "set" in before
    if not terminal.is_tty(sys.stdout):
        print(f"{key} = {'(set)' if secret else result.get('value')}{' (takes effect next start)' if later else ''}")
        if result.get("note"):
            print(f"  note: {result['note']}")
        return 0
    after = next((row for row in get_settings() if row["key"] == key), None)
    label = (after or before or {}).get("label") or key
    old, new = _shown(before) if before else "", _shown(after) if after else str(result.get("value"))
    pen = terminal.style(sys.stdout)
    changed = f"{old} {'→' if pen.unicode else '->'} {pen.bold(new)}" if old and old != new else pen.bold(new)
    print(f"{pen.mark('done')} {label}: {changed}")
    if later and old != new:
        print(f"  {pen.dim('From the next start on:')} {pen.bold('openprogram restart')}")
    if result.get("note"):
        print(f"  {pen.mark('needs_input')} {result['note']}")
    return 0


__all__ = ["set_value"]
