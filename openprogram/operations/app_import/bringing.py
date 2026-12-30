"""The listing of what other apps have, the import of what the person chose, and its undo."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Iterable, Optional

from openprogram.host._platform.language import said, tr
from openprogram.state import output_style

from .found import (
    APPS, COMMAND, HOOK, INSTRUCTIONS, MCP, MEMORY, PLUGIN, PRESENT, RULE_FILE, SETTING, SKILL, TAKEN, UPDATE, Found,
    NotImported, PartlyImported,
)
from .journal import Journal, Run
from .sources import READERS, Unreadable, fingerprint
from .writers import (
    GONE, KEPT, UNDONE, Commands, Copies, Hooks, Instructions, Memories, Models, PermissionRules, Plugins, RuleFiles,
    Servers, Skills, Styles, Values, promise,
)

_log = logging.getLogger(__name__)
_bringing = threading.Lock()

#: Written in this order: a setting may name a style, a memory belong to a project.
_ORDER = (MCP, SKILL, COMMAND, PLUGIN, HOOK, INSTRUCTIONS, RULE_FILE, SETTING, MEMORY)
_WRITERS: dict[str, type] = {
    MCP: Servers, SKILL: Skills, COMMAND: Commands, PLUGIN: Plugins, HOOK: Hooks, INSTRUCTIONS: Instructions,
    RULE_FILE: RuleFiles, MEMORY: Memories,
    "style": Styles, "rules": PermissionRules, "model": Models, "value": Values,
}


def _writer(item: Found) -> str:
    """Which writer an item has; the settings have one per form."""
    if item.kind != SETTING:
        return item.kind
    return next((form for form in ("style", "rules", "model") if form in item.payload), "value")


class _Writers:
    """The writers, each with what is here read once."""

    def __init__(self) -> None:
        self._made: dict[str, Any] = {}

    def __getitem__(self, form: str) -> Any:
        if form not in self._made:
            self._made[form] = _WRITERS[form]()
        return self._made[form]


def scan() -> dict[str, Any]:
    """Everything the other apps have, with what of it is here already."""
    items, unreadable = found_items()
    # The label too: an app with nothing else to list still has a name.
    return {"items": [item.shown() for item in items], **{
        name: [{**row, "app_label": APPS[row["app"]]} for row in rows]
        for name, rows in (("unreadable", unreadable), ("left_out", unreadable.left_out))}}


def bring(ids: Iterable[str], with_secrets: Iterable[str] = (), conversations: Iterable[str] = ()) -> dict[str, Any]:
    """Copy the items ``ids``; ``with_secrets`` names those whose secrets are copied too.

    ``results`` says of each what became of it (``added``, ``updated``,
    ``present``, ``failed``), and ``servers`` which MCP servers are new or
    changed in the configuration, for a running worker to start.
    ``conversations`` are sessions the same step has just imported; they
    belong to this import when it is undone. ``run`` names the import.
    """
    wanted, secret = set(ids), set(with_secrets)
    results = []
    with _bringing:
        items, _unreadable = found_items()
        run = Run(Journal())
        run.journal.listed = frozenset(item.id for item in items)
        for item in items:
            promise(item, run.journal)
        run.conversations = _sessions(conversations, run.journal)
        chosen = sorted((i for i in items if i.id in wanted), key=lambda i: _ORDER.index(i.kind))
        for item in chosen:
            row = {"id": item.id, "app": item.app, "kind": item.kind, "name": item.name}
            form = _writer(item)
            before = run.journal.items.get(item.id)
            try:
                # Made anew for each: the one before it may have changed what is here.
                item.notes, updates = [], item.state == UPDATE
                undo = _WRITERS[form]().write(item, item.id in secret, run)
            except Exception as exc:  # noqa: BLE001 - one item that fails leaves the others
                _log.warning("setup import: %s failed", item.id, exc_info=True)
                row.update(status="failed", error=said(exc) or type(exc).__name__)
                if isinstance(exc, NotImported):
                    row.update(code=exc.code, values=exc.values)
                if isinstance(exc, PartlyImported):
                    run.add({**row, "status": "added", "error": str(exc), "target": item.target, "form": form, "folder": item.folder,
                             "before": before, "undo": {"target": item.target, **exc.undo}})
            else:
                if undo is None:
                    row["status"] = "present"
                else:
                    row.update(status="updated" if updates else "added", target=item.target, renamed=item.renamed,
                               **({"folder": item.folder} if item.folder else {}))
                    run.add({**row, "form": form, "folder": item.folder, "before": before,
                             "undo": {"target": item.target, **undo}})
            results.append(row)
        _adopt(items, run.journal)
        run.save()
        missing = wanted - {item.id for item in chosen}
        results += [{"id": i, "status": "failed", "error": tr("no longer there", "已不存在"), "code": "gone", "values": {}}
                    for i in sorted(missing)]
        _commands_changed(run.results)
    recorded = bool(run.results or run.conversations)
    return {"results": results, "servers": [r["target"] for r in run.results if r["kind"] == MCP],
            "run": run.id if recorded else ""}


def _adopt(items: list[Found], journal: Journal) -> None:
    """Keep what is here already with its source, so that a later change of it is an update and no second copy."""
    writers = _Writers()
    for item in items:
        writer = writers[_writer(item)]
        if (item.state == PRESENT and item.id not in journal.items and isinstance(writer, Copies)
                and writer.own(item.target, item) is not None):
            journal.items[item.id] = {"source": fingerprint(writer.source(item)), "target": item.target,
                                      "written": writer.digest(item.target, item)}
        elif item.state == PRESENT and item.id not in journal.items and isinstance(writer, Hooks):
            journal.items[item.id] = writer.record(item)


def _commands_changed(results: list[dict[str, Any]]) -> None:
    if any(r["kind"] in (SKILL, COMMAND, PLUGIN) for r in results):
        from openprogram.runtime.commands import registry
        registry.reload()


def found_items() -> tuple[list[Found], Unreadable]:
    unreadable = Unreadable()
    items: dict[str, Found] = {}
    for app, read in READERS.items():
        try:
            for item in read(unreadable):
                items.setdefault(item.id, item)
        except Exception:  # noqa: BLE001 - one app with an unknown layout leaves the others
            _log.warning("setup import: %s is not read to the end", app, exc_info=True)
            unreadable.append({"app": app, "path": ""})
    styles = {i.name.casefold() for i in items.values() if i.kind == SETTING and "style" in i.payload}
    listed: list[Found] = []
    first: dict[tuple[str, str], str] = {}
    writers, journal = _Writers(), Journal()
    journal.listed = frozenset(items)
    for item in items.values():
        if item.kind == SETTING and item.payload.get("key") == "agent.output_style":
            known = {name.casefold() for name in output_style.list_styles()}
            if item.payload["value"].casefold() not in known | styles:
                continue  # A style of the app itself, whose text is not on this computer.
        try:
            writers[_writer(item)].place(item, journal)
        except ValueError:
            item.state = TAKEN  # Copying it says which name is not free.
        promise(item, journal)
        contents = [(item.kind, fingerprint(content)) for content in _contents(item)]
        if item.state != PRESENT:
            item.same_as = next((first[content] for content in contents if content in first), "")
            for content in contents:
                first.setdefault(content, APPS[item.app])
        listed.append(item)
    return listed, unreadable


def _contents(item: Found) -> list[Any]:
    """What makes two items the same thing: one of these is equal."""
    if item.folder:
        return [item.id]  # The same server for two projects is two items.
    if item.kind == MCP:
        # One command under two names is two servers when its account or database differs. Under one
        # name it is one server here, whatever the other app sets for it (``writers.Servers.here``).
        entry = item.payload.entry
        started = entry.get("command") or entry.get("url")
        return [("named", item.name, started),
                ("set", started, item.payload.cwd, entry.get("env") or {}, entry.get("headers") or {})]
    if item.kind in (SKILL, COMMAND, INSTRUCTIONS):
        return [item.payload[0]]
    if item.kind == HOOK:
        return [(item.payload["event"], item.payload["entry"])]
    if item.kind == SETTING and isinstance(item.payload, dict):
        if "key" in item.payload and "value" in item.payload:
            return [("setting", item.payload["key"], str(item.payload["value"]).casefold())]
        if "rules" in item.payload and "behavior" in item.payload:
            return [("rules", item.payload["behavior"], tuple(item.payload["rules"]))]
        if "model" in item.payload:
            return [("model", item.payload["model"])]
    return [item.id]


# --- the imports that were made ---------------------------------------------------

def _sessions(ids: Iterable[str], journal: Journal) -> list[dict[str, Any]]:
    """Imported conversations with the message each ends in. One that an import lists already is left out:
    a client whose request got no answer names it again."""
    from openprogram.state.store.current import current_store

    listed = {row["id"] for run in journal.runs if not run.get("undone_at") for row in run.get("conversations") or ()}
    rows = []
    for ident in ids:
        session = current_store().get_session(ident)
        if session is not None and ident not in listed:
            rows.append({"id": ident, "head": session.get("head_id")})
    return rows


def history() -> list[dict[str, Any]]:
    """The last imports, the newest first, as they are shown."""
    return [{"id": run["id"], "at": run["at"], "undone_at": run.get("undone_at"),
             "conversations": len(run.get("conversations") or ()),
             "items": [{**{key: row.get(key, "") for key in ("id", "app", "kind", "name", "status", "target", "folder")},
                        "app_label": APPS.get(row["app"], row["app"]), "renamed": row.get("renamed") or [], "undo": row.get("undo_status", "")}
                       for row in run["results"]]}
            for run in reversed(Journal().runs)]


def undo(run_id: str = "") -> dict[str, Any]:
    """Take the import ``run_id`` back, or the last one that was not.

    ``results`` says of each item ``undone``, ``kept`` (changed here since),
    ``gone`` or ``failed``. ``servers`` names the MCP servers whose
    configuration changed, ``conversations`` the sessions that belong to the
    import and did not go on here; deleting them is the caller's part, which
    knows whether a worker has them open.
    """
    with _bringing:
        journal = Journal()
        run = next((r for r in reversed(journal.runs)
                    if (r["id"] == run_id if run_id else not r.get("undone_at"))), None)
        if run is None:
            raise LookupError(tr("there is no such import", "没有这次导入") if run_id
                              else tr("there is no import to undo", "没有可以撤销的导入"))
        for row in reversed(run["results"]):
            if row.get("undo_status") not in (None, "failed"):
                continue
            row.pop("undo_error", None)
            try:
                row["undo_status"] = _WRITERS[row["form"]]().undo(row["undo"])
            except Exception as exc:  # noqa: BLE001 - one item that fails leaves the others
                _log.warning("setup import: %s was not taken back", row["id"], exc_info=True)
                row.update(undo_status="failed", undo_error=str(exc) or type(exc).__name__)
        sessions = _unchanged(run.get("conversations") or [])
        # The memories kept their own part of the file meanwhile.
        fresh = Journal()
        for row in run["results"]:
            if row["undo_status"] in (UNDONE, GONE) and row["id"] in fresh.items:
                fresh.items[row["id"]] = row.get("before") or {**fresh.items[row["id"]], "removed": True}
        if all(row["undo_status"] != "failed" for row in run["results"]):
            run["undone_at"] = time.time()
        fresh.data["runs"] = [run if r["id"] == run["id"] else r for r in fresh.runs]
        fresh.save()
        done = [row for row in run["results"] if row["undo_status"] == UNDONE]
        _commands_changed(done)
    shown = ("id", "app", "kind", "name", "target")
    return {"run": run["id"],
            "results": [{**{key: row.get(key, "") for key in shown}, "status": row["undo_status"],
                         **({"folder": row["folder"]} if row.get("folder") else {}),
                         **({"error": row["undo_error"]} if row.get("undo_error") else {})} for row in run["results"]],
            "servers": [row["target"] for row in done if row["kind"] == MCP],
            "conversations": sessions,
            "conversations_kept": len(run.get("conversations") or ()) - len(sessions)}


def _unchanged(sessions: list[dict[str, Any]]) -> list[str]:
    """The conversations that end where they did and hold only what came from their source. The end alone does
    not tell: a client that got no answer lists a conversation later, when it may have gone on here."""
    from openprogram.state.store.current import current_store
    from openprogram.state.store.session.external_import.followed import went_on_here

    store = current_store()
    rows = ((row, store.get_session(row["id"])) for row in sessions)
    return [row["id"] for row, now in rows
            if now is not None and now.get("head_id") == row["head"] and not went_on_here(store, row["id"])]


def last_undoable() -> Optional[str]:
    return next((run["id"] for run in reversed(Journal().runs) if not run.get("undone_at")), None)


__all__ = ["GONE", "KEPT", "UNDONE", "bring", "found_items", "history", "last_undoable", "scan", "undo"]
