"""Every conversation by computer and project, with what each is doing now.

The sidebar's list for clients without one: ``openprogram sessions overview``
reads it from the running App or Worker (``GET /api/sessions/overview``), or
builds it from the stored registry when none runs. ``overview`` takes plain
rows, projects and machines and does no I/O.
"""
from __future__ import annotations

import time
from typing import Any, Collection, Iterable

LOCAL = "local"
GROUPS = ("computer", "state", "date")
SHOWS = ("all", "running", "attention")
#: The states a conversation can be in, the one that speaks for a group first.
STATES = ("needs_input", "failed", "working", "unread", "idle")
_DAY = 86400.0


def state_of_row(row: dict, running: Collection[str]) -> str:
    """The state the conversation's mark shows in every client: waiting for the
    user outranks running, and running an unread result."""
    if row.get("status") == "needs_input":
        return "needs_input"
    if row.get("id") in running or row.get("app_activity"):
        return "working"
    if row.get("unread"):
        return "failed" if row.get("status") == "failed" else "unread"
    return "idle"


def _updated(row: dict) -> float:
    return float(row.get("updated_at") or row.get("created_at") or 0)


def _counts(rows: Iterable[dict]) -> dict[str, int]:
    states = [row["state"] for row in rows]
    return {"running": states.count("working"), "attention": states.count("needs_input") + states.count("failed")}


def _shown(rows: list[dict], limit: int) -> list[dict]:
    """The first ``limit`` rows, and past them the ones that run or need the user."""
    if limit <= 0:
        return rows
    return rows[:limit] + [row for row in rows[limit:] if row["state"] in ("needs_input", "failed", "working")]


def _day_key(updated: float, midnight: float) -> str:
    if updated >= midnight:
        return "today"
    if updated >= midnight - _DAY:
        return "yesterday"
    return "week" if updated >= midnight - 6 * _DAY else "earlier"


def overview(
    rows: Iterable[dict], projects: Iterable[dict], machines: Iterable[dict], running: Collection[str],
    *, group: str = "computer", show: str = "all", limit: int = 5, now: float | None = None,
) -> dict[str, Any]:
    """``{"group", "show", "totals", "sections"}``.

    By computer a section is a computer with its ``projects``, each with its
    ``rows``; by state or date it has ``rows`` itself. ``limit`` is how many
    rows a project or section lists (0: all); ``count`` is how many it has.
    """
    projects = [p for p in projects if not p.get("hidden")]
    machines = list(machines)
    now_part_of = {old: str(machine["id"]) for machine in machines for old in machine.get("also") or ()}
    owner = {sid: p for p in projects for sid in p.get("session_ids") or ()}
    home = next((p for p in projects if p.get("is_default")), None)
    found: list[dict] = []
    for row in rows:
        # An empty conversation, with neither title nor message, is in no client's list.
        if row.get("archived") or not (row.get("title") or row.get("preview")):
            continue
        machine = row.get("machine_id") or LOCAL
        project = owner.get(row["id"]) or (home if machine == LOCAL else None)
        if project and not project.get("is_default"):
            machine = project.get("machine_id") or machine
        machine = now_part_of.get(machine, machine)
        found.append({
            "id": row["id"],
            "title": " ".join(str(row.get("title") or row.get("preview") or row["id"]).split()),
            "state": state_of_row(row, running),
            "updated_at": _updated(row),
            "pinned": bool(row.get("pinned")),
            "agent": row.get("harness") or None,
            "project_id": project["id"] if project else None,
            "project": project["name"] if project else (row.get("project") or ""),
            "machine_id": machine,
        })
    found.sort(key=lambda row: (not row["pinned"], -row["updated_at"]))
    totals = {"all": len(found), **_counts(found)}
    if show == "running":
        found = [row for row in found if row["state"] == "working"]
    elif show == "attention":
        found = [row for row in found if row["state"] in ("needs_input", "failed")]

    def part(items: list[dict]) -> dict:
        return {"count": len(items), **_counts(items)}

    sections: list[dict] = []
    if group == "computer":
        known = {str(m["id"]): m for m in machines}
        order = {machine_id: index for index, machine_id in enumerate(known)}
        paths = {p["id"]: p.get("path") or "" for p in projects}
        by_machine: dict[str, dict[tuple, list[dict]]] = {}
        for row in found:
            by_machine.setdefault(row["machine_id"], {}).setdefault((row["project_id"], row["project"]), []).append(row)
        for machine_id in sorted(by_machine, key=lambda m: (m != LOCAL, order.get(m, len(order)))):
            machine = known.get(machine_id) or {}
            groups = sorted(by_machine[machine_id].items(), key=lambda item: -max(r["updated_at"] for r in item[1]))
            sections.append({
                "key": machine_id,
                "name": machine.get("name") or machine_id,
                "connection": "connected" if machine_id == LOCAL else (machine.get("status") or {}).get("state"),
                **part([row for _, items in groups for row in items]),
                "projects": [{"id": key, "name": name, "path": paths.get(key, ""), **part(items),
                              "rows": _shown(items, limit)} for (key, name), items in groups],
            })
    else:
        if group == "state":
            keys, key_of = STATES, lambda row: row["state"]
        else:
            at = time.localtime(time.time() if now is None else now)
            midnight = time.mktime((at.tm_year, at.tm_mon, at.tm_mday, 0, 0, 0, 0, 0, -1))
            keys, key_of = ("today", "yesterday", "week", "earlier"), lambda row: _day_key(row["updated_at"], midnight)
        for key in keys:
            items = [row for row in found if key_of(row) == key]
            if items:
                sections.append({"key": key, **part(items), "rows": _shown(items, limit)})
    return {"group": group, "show": show, "totals": totals, "sections": sections}
