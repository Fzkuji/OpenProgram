"""What this computer answers when another computer of the person compares, changes or undoes items here.

``items`` reads and writes; this module keeps what was here before in a run
and lets a running worker load what changed.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import Any, Optional

from openprogram.host.machines import here

from . import items, kept

_log = logging.getLogger(__name__)

#: The setting that lets another computer of the person read the keys here.
GIVE_KEYS = "own_computers.give_keys"
#: One answer holds items up to this size, and at least one.
MAX_ANSWER_BYTES = 8 * 1024 * 1024

_load: Optional[Callable[[list[str]], None]] = None
_list: Optional[Callable[[list[str], list[str], str], None]] = None


def loads_with(load: Optional[Callable[[list[str]], None]],
               conversations: Optional[Callable[[list[str], list[str], str], None]] = None) -> None:
    """A running worker registers how it takes up changed items, and conversations that came or went; elsewhere
    there is nothing to load."""
    global _load, _list
    _load, _list = load, conversations


def conversations_changed(changed: list[str], *, removed: Iterable[str] = (), machine_id: str = "") -> None:
    """``machine_id`` is the computer the ``changed`` ones are on, when it is not this one."""
    if _list is not None:
        try:
            _list(changed, list(removed), machine_id)
        except Exception:  # noqa: BLE001 - they are stored; a page reads them on its next visit
            _log.warning("the moved conversations were not announced", exc_info=True)


def loaded(changed: list[str]) -> None:
    if changed and _load is not None:
        try:
            _load(changed)
        except Exception:  # noqa: BLE001 - the items are written; a page reads them on its next visit
            _log.warning("the changed items were not announced", exc_info=True)


def gives_keys() -> bool:
    from openprogram.state import settings
    return settings.setting_value(GIVE_KEYS) is True


def _kinds(asked: Any, keys: bool) -> list[str]:
    return [kind for kind in items.KINDS if isinstance(asked, list) and kind in asked and (keys or kind != items.KEYS)]


def catalog(asked: Any, *, keys: bool = False, installation: str = "", own: bool = True) -> dict[str, Any]:
    """The items of these kinds, without their content. ``installation`` is who asks, and ``own`` whether it is one of
    the person's own computers: no other one gets keys."""
    keys = keys and own and gives_keys()
    unreadable: list[str] = []
    found = items.read(_kinds(asked, keys), keys=keys, unreadable=unreadable)
    return {
        "items": {ident: item.listed() for ident, item in found.items()},
        "unreadable": unreadable, "settings": items.known_settings(),
        "keys": keys, "yours": own, "name": here.own_name(), "installation": kept.installation(),
        # The person turned it on there too: the two would carry out the same differences against each other.
        "shares_with_you": any(row.get("on") and installation and row.get("installation") == installation
                               for row in kept.computers().values()),
    }


def contents(idents: Iterable[str], *, keys: bool = False, outlines: bool = False) -> dict[str, Any]:
    """The contents of these items, or what is needed to check them; as many as fit in an answer, the rest is asked again."""
    keys = keys and gives_keys()
    wanted = [ident for ident in idents if items.split_id(ident)[0] != items.KEYS or keys]
    found = items.read({items.split_id(ident)[0] for ident in wanted}, keys=keys, unreadable=[])
    given, size = {}, 0
    for ident in wanted:
        item = found.get(ident)
        if item is None or item.held or item.content is None:
            given[ident] = None
            continue
        content = items.outline(item) if outlines else item.content
        size += items.size_of(content)
        if given and size > MAX_ANSWER_BYTES:
            break
        given[ident] = content
    return given


def refusals(outlined: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Which of these contents cannot be written here, and why."""
    found = {}
    for ident, content in outlined.items():
        try:
            items.check(ident, content)
        except items.Refused as exc:
            found[ident] = {"reason": exc.reason, "message": exc.message}
        except Exception as exc:  # noqa: BLE001 - what it holds comes from another version
            found[ident] = {"reason": "invalid", "message": f"{type(exc).__name__}: {exc}"}
    return found


def take(run_id: str, machine_id: str, name: str, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Write items here. A row has the ``id``, the ``content`` or none for a removal, and the digest
    ``expected`` here: an item that changed since the comparison is left as it is."""
    if not kept.is_id(run_id):
        raise ValueError("not a run")
    kinds = {items.split_id(row["id"])[0] for row in rows}
    results: dict[str, dict[str, Any]] = {}
    written: list[dict[str, Any]] = []
    with kept.changing_items():
        # With their keys: a text that holds one is compared like any other.
        now = items.read(kinds | ({items.KEYS} if kinds & {items.MCP, items.MODELS} else set()), keys=True)
        run = kept.Run(run_id, machine_id, name)
        for row in rows:
            ident, content = row["id"], row.get("content")
            item = now.get(ident)
            if (item.digest if item is not None else "") != row.get("expected", ""):
                results[ident] = {"state": "refused", "reason": "changed"}
                continue
            facts = {"label": row.get("label") or ident, "label_zh": row.get("label_zh") or "", "removed": content is None}
            secret = now.get(items.keys_of(ident)) if content is None else None
            if secret is not None:
                facts["before_keys"] = secret.content
            try:
                written.append(run.write(ident, item.content if item is not None else None, content, facts))
            except items.Refused as exc:
                results[ident] = {"state": "refused", "reason": exc.reason, "message": exc.message}
            except Exception as exc:  # noqa: BLE001 - said to the person; the other items go on
                _log.warning("%s was not written", ident, exc_info=True)
                results[ident] = {"state": "refused", "reason": "failed", "message": f"{type(exc).__name__}: {exc}"}
        after = items.read(kinds, keys=True) if written else {}
        for row in written:
            item = after.get(row["id"])
            row["after"] = item.digest if item is not None else ""
            results[row["id"]] = {"state": "done", "digest": row["after"]}
        run.save()
    loaded([row["id"] for row in written])
    return results


def undo(run_id: str) -> dict[str, str]:
    """Put back what a run replaced here; an item that was changed since stays, and says ``changed``."""
    results: dict[str, str] = {}
    with kept.changing_items():
        found = kept.run(run_id)
        if found is None:
            raise LookupError(run_id)
        rows = [row for row in found.get("rows") or () if row.get("state") == "done"]
        now = items.read({items.split_id(row["id"])[0] for row in rows}, keys=True)
        # The other way round: a setting that names an output style goes before the style.
        for row in reversed(rows):
            item = now.get(row["id"])
            if (item.digest if item is not None else "") != row.get("after"):
                results[row["id"]] = "changed"
                continue
            try:
                items.put_back(row)
                row["state"], results[row["id"]] = "undone", "undone"
            except Exception:  # noqa: BLE001 - it stays as the run left it, and says so
                _log.warning("%s was not put back", row["id"], exc_info=True)
                results[row["id"]] = "failed"
        found["undone"] = True
        kept.save_run(found)
    loaded([ident for ident, state in results.items() if state == "undone"])
    return results


__all__ = ["GIVE_KEYS", "catalog", "contents", "conversations_changed", "gives_keys", "loaded", "loads_with", "refusals", "take", "undo"]
