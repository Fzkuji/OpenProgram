"""Making the setup of this computer and of one paired computer the same.

Comparing asks the other computer for the digests of its items and writes
nothing. An item only one of them changed since both had the same one goes to
the other; one both changed waits until the person chooses. Carrying it out
writes on both sides, each side keeping what it had in a run of the same id,
so that it can be undone on both.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from openprogram.host.machines import get_machine, here

from . import answers, items, kept
from .computer import Away, Computer, own
from .words import in_chinese

_log = logging.getLogger(__name__)

SEND, FETCH, CHOOSE, STAY = "send", "fetch", "choose", "stay"
#: What the person can say of one item: this computer's, the other one's, or a different one on each.
HERE, THERE, APART = "here", "there", "apart"
#: Without the person having seen them a run removes at most so many items; more wait.
MANY_REMOVALS = 10
#: So many wait too when nothing of their kind is left on the side that lost them: a folder that is gone, not a choice.
ALL_REMOVED = 3
#: One request holds items up to this size, and at least one.
MAX_REQUEST_BYTES = 8 * 1024 * 1024
_running: dict[str, threading.Lock] = {}
_running_guard = threading.Lock()
#: When each computer was last compared without anything new to remember; not worth a file every few minutes.
_checked: dict[str, float] = {}


def _only_one(machine_id: str) -> threading.Lock:
    with _running_guard:
        return _running.setdefault(machine_id, threading.Lock())


def chosen_kinds(state: Mapping[str, Any]) -> list[str]:
    chosen = state.get("kinds")
    return [kind for kind in items.KINDS if kind in (chosen if isinstance(chosen, list) else items.DEFAULT_KINDS)]


# --- comparing -----------------------------------------------------------------

def _decide(mine: Mapping[str, Any], theirs: Mapping[str, Any], base: Optional[list[str]], apart: bool) -> tuple[str, str]:
    """What becomes of an item, and why it stays; an empty first part when nothing has to."""
    here, there = str(mine.get("digest") or ""), str(theirs.get("digest") or "")
    held = mine.get("held") or theirs.get("held")
    if here == there and (here or not held):
        return "", ""
    if held:
        return STAY, str(held)
    if apart:
        return STAY, "apart"
    if base:
        if [here, there] == base:
            return "", ""       # written in each computer's own form
        if here == base[0]:
            return FETCH, ""
        if there == base[1]:
            return SEND, ""
        return CHOOSE, ""
    return (FETCH if not here else SEND if not there else CHOOSE), ""


def _row(ident: str, mine: Mapping[str, Any], theirs: Mapping[str, Any], action: str, reason: str) -> dict[str, Any]:
    kind, name = items.split_id(ident)
    known = mine or theirs
    row = {
        "id": ident, "kind": kind, "name": name, "label": known.get("label") or name, "label_zh": known.get("label_zh") or "",
        "action": action, "here": mine.get("shown") or "", "there": theirs.get("shown") or "",
        "on_here": bool(mine), "on_there": bool(theirs),
        "secrets": sorted({*(mine.get("secrets") or ()), *(theirs.get("secrets") or ())}),
        "digests": [str(mine.get("digest") or ""), str(theirs.get("digest") or "")],
    }
    if reason:
        row["reason"] = reason
    return row


class _Comparison:
    """Both catalogs, asked once, with what has to happen to each item that differs."""

    def __init__(self, machine_id: str, kinds: Optional[Iterable[str]] = None) -> None:
        self.state = kept.computer(machine_id)
        wanted = [kind for kind in items.KINDS if kind in kinds] if kinds is not None else chosen_kinds(self.state)
        self.other = Computer(machine_id)
        self.notices: list[str] = []
        keys = items.KEYS in wanted
        if keys and not self.other.can_encrypt:
            keys = False
            self.notices.append("not_encrypted")
        theirs = self._ask("/catalog", {"kinds": wanted, "keys": keys, "installation": kept.installation()}, keys)
        if keys and not theirs.get("keys"):
            keys = False
            self.notices.append("not_mine_there" if theirs.get("yours") is False else "keys_off")
        self.keys, self.installation = keys, str(theirs.get("installation") or "")
        self.shares_with_us = bool(theirs.get("shares_with_you"))
        unreadable: list[str] = []
        self.kinds = [kind for kind in wanted if keys or kind != items.KEYS]
        self.mine = items.read(self.kinds, keys=keys, unreadable=unreadable)
        # Nothing is known of a kind that cannot be read: its items are left alone, on both.
        lost = [kind for kind in theirs.get("unreadable") or () if kind in self.kinds]
        self.notices += [f"unreadable_here:{kind}" for kind in unreadable] + [f"unreadable_there:{kind}" for kind in lost]
        self.kinds = [kind for kind in self.kinds if kind not in unreadable and kind not in lost]
        self.mine = {ident: item for ident, item in self.mine.items() if item.kind in self.kinds}
        listed = {ident: item.listed() for ident, item in self.mine.items()}
        there = {ident: row for ident, row in (theirs.get("items") or {}).items()
                 if isinstance(row, dict) and ident.partition("/")[0] in self.kinds}
        self.left = {(side, kind) for side, idents in ((HERE, listed), (THERE, there))
                     for kind in {ident.partition("/")[0] for ident in idents}}
        both_know = {f"{items.SETTINGS}/{name}" for name in items.known_settings()} & {
            f"{items.SETTINGS}/{name}" for name in theirs.get("settings") or items.known_settings()}
        base, apart = self.state.get("base") or {}, self.state.get("apart") or {}
        self.rows: list[dict[str, Any]] = []
        self.same: dict[str, list[str]] = {}
        for ident in {**listed, **there}:
            mine, other = listed.get(ident, {}), there.get(ident, {})
            action, reason = _decide(mine, other, base.get(ident), ident in apart)
            if action and ident.startswith(f"{items.SETTINGS}/") and ident not in both_know:
                action, reason = STAY, "unknown"
            if action:
                self.rows.append(_row(ident, mine, other, action, reason))
            elif mine.get("digest"):
                self.same[ident] = [mine["digest"], other["digest"]]
        order = {kind: at for at, kind in enumerate(items.KINDS)}
        self.rows.sort(key=lambda row: (order[row["kind"]], row["label"].casefold()))
        self._refuse()

    def _ask(self, path: str, body: Any, encrypted: bool) -> Any:
        return self.other.ask("POST", path, body, encrypted=encrypted)

    def contents(self, idents: list[str], *, outlines: bool = False) -> dict[str, Any]:
        found: dict[str, Any] = {}
        while missing := [ident for ident in idents if ident not in found]:
            given = self._ask("/contents", {"ids": missing, "keys": self.keys, "outlines": outlines}, self.keys)["items"]
            if not given.keys() & set(missing):
                break
            found.update(given)
        return found

    def _refuse(self) -> None:
        """An item the receiving computer cannot take stays, which the person sees before anything is written."""
        go = [row for row in self.rows if row["action"] in (SEND, CHOOSE) and row["on_here"]]
        come = [row for row in self.rows if row["action"] in (FETCH, CHOOSE) and row["on_there"]]
        no: dict[str, dict[str, str]] = {}
        if go:
            no.update(self._ask("/check", {"items": {row["id"]: items.outline(self.mine[row["id"]]) for row in go}},
                                self.keys)["refused"])
        if come:
            no.update(answers.refusals(self.contents([row["id"] for row in come], outlines=True)))
        for row in self.rows:
            if row["id"] in no:
                row["action"], row["reason"] = STAY, no[row["id"]]["reason"]
                row["message"] = no[row["id"]].get("message") or ""

    def shown(self) -> dict[str, Any]:
        rows = [{key: value for key, value in row.items() if key != "digests"}
                | dict(zip(("reason_text", "reason_text_zh"), items.REASONS.get(row.get("reason", ""), ("", "")))) for row in self.rows]
        return {"name": self.other.name, "kinds": self.kinds, "rows": rows, "same": len(self.same), "notices": self.notices,
                "other_side": self.shares_with_us}


def compare(machine_id: str, kinds: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """What differs, and what would become of each item. Nothing is written on either computer."""
    return _Comparison(machine_id, kinds).shown()


def difference(machine_id: str, ident: str) -> dict[str, str]:
    """Both texts of one item, for the person to compare."""
    kind, name = items.split_id(ident)
    keys = kind == items.KEYS
    mine = items.read([kind], keys=keys).get(ident)
    if keys:
        return {"here": items.as_text(mine) if mine else "", "there": ""}
    content = Computer(machine_id).ask("POST", "/contents", {"ids": [ident]})["items"].get(ident)
    return {"here": items.as_text(mine) if mine and mine.content is not None else "",
            "there": items.as_text(items.Item(kind, name, content)) if content is not None else ""}


# --- carrying it out ----------------------------------------------------------------

def _batches(rows: list[dict[str, Any]]) -> Iterable[list[dict[str, Any]]]:
    batch: list[dict[str, Any]] = []
    size = 0
    for row in rows:
        more = items.size_of(row["content"])
        if batch and size + more > MAX_REQUEST_BYTES:
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += more
    if batch:
        yield batch


def _to_write(row: dict[str, Any], content: Any, expected: str) -> dict[str, Any]:
    return {"id": row["id"], "content": content, "expected": expected, "label": row["label"], "label_zh": row["label_zh"]}


def _unseen(found: _Comparison, send: list[dict[str, Any]], fetch: list[dict[str, Any]]) -> set[str]:
    """The removals that wait until the person has seen them."""
    gone = [(HERE, row) for row in send if not row["on_here"]] + [(THERE, row) for row in fetch if not row["on_there"]]
    if len(gone) > MANY_REMOVALS:
        return {row["id"] for _side, row in gone}
    emptied = Counter((side, row["kind"]) for side, row in gone if (side, row["kind"]) not in found.left)
    return {row["id"] for side, row in gone if emptied[side, row["kind"]] >= ALL_REMOVED}


def same_now(machine_id: str, *, kinds: Optional[Iterable[str]] = None, choices: Optional[Mapping[str, str]] = None,
             by_itself: bool = False) -> dict[str, Any]:
    """Make both the same and remember it. ``choices`` says of an item which computer's it is, or that each keeps its own.

    ``kinds`` replaces what is shared. ``choices``, also empty ones, say that the person has seen the comparison;
    without them many removals wait (:func:`_unseen`). ``by_itself`` is a run nobody asked for. The outcome is
    remembered in either case, a failure too.
    """
    with _only_one(machine_id):
        try:
            outcome = _same_now(machine_id, kinds, choices, by_itself)
        except Away as exc:
            _remember(machine_id, {"at": time.time(), "error": exc.code, "message": exc.message, "reason": exc.reason,
                                   "message_zh": in_chinese(exc.reason or exc.code, exc.name)})
            raise
        except Exception as exc:
            _remember(machine_id, {"at": time.time(), "error": "failed", "message": f"{type(exc).__name__}: {exc}"})
            raise
        return outcome


def _remember(machine_id: str, outcome: dict[str, Any]) -> None:
    before = kept.computer(machine_id).get("last") or {}
    # What waits for the person is still true while the other computer is away.
    kept_facts = {key: before[key] for key in ("waiting", "removals", "worked_at") if key in before}
    if {**before, "at": 0} != {**kept_facts, **outcome, "at": 0}:
        kept.update_computer(machine_id, lambda state: state.__setitem__("last", {**kept_facts, **outcome}))


def _same_now(machine_id: str, kinds: Optional[Iterable[str]], choices: Optional[Mapping[str, str]], by_itself: bool) -> dict[str, Any]:
    found = _Comparison(machine_id, kinds)
    if found.shares_with_us and not kept.computer(machine_id).get("on"):
        raise Away("other_side", f"{found.other.name} already keeps its setup the same as this computer's. "
                   "Turn it off there first, or leave it to that computer.", name=found.other.name)
    seen, choices = choices is not None, choices or {}
    apart = dict(found.state.get("apart") or {})
    fetch, send, waiting = [], [], []
    for row in found.rows:
        choice = choices.get(row["id"])
        if choice == APART and row["action"] != STAY:
            apart[row["id"]] = True
            continue
        if row["action"] == CHOOSE or row.get("reason") == "apart":
            if choice == HERE:
                send.append(row)
            elif choice == THERE:
                fetch.append(row)
            elif row["action"] == CHOOSE:
                waiting.append(row["id"])
            if choice in (HERE, THERE):
                apart.pop(row["id"], None)
        elif row["action"] == SEND:
            send.append(row)
        elif row["action"] == FETCH:
            fetch.append(row)
    removals = set() if seen else _unseen(found, send, fetch)
    send, fetch = [row for row in send if row["id"] not in removals], [row for row in fetch if row["id"] not in removals]

    run_id = kept.new_id()
    written: dict[str, list[str]] = {}
    refused: list[dict[str, str]] = []
    done = {SEND: 0, FETCH: 0}

    def note(row: dict[str, Any], direction: str, result: Mapping[str, Any]) -> None:
        if result.get("state") == "done":
            done[direction] += 1
            other = row["digests"][0 if direction == SEND else 1]
            written[row["id"]] = [other, result["digest"]] if direction == SEND else [result["digest"], other]
        else:
            refused.append({"id": row["id"], "label": row["label"], "label_zh": row["label_zh"],
                            "reason": str(result.get("reason") or "failed"), "message": str(result.get("message") or "")})

    # Here first: when the way there breaks in between, the other computer has lost nothing.
    if fetch:
        given = found.contents([row["id"] for row in fetch if row["on_there"]])
        ready = [row for row in fetch if not row["on_there"] or given.get(row["id"]) is not None]
        results = answers.take(run_id, machine_id, found.other.name,
                               [_to_write(row, given.get(row["id"]), row["digests"][0]) for row in ready])
        for row in fetch:
            note(row, FETCH, results.get(row["id"], {"reason": "changed"}))
    error: Optional[Away] = None
    if send:
        by_id = {row["id"]: row for row in send}
        rows = [_to_write(row, found.mine[row["id"]].content if row["on_here"] else None, row["digests"][1]) for row in send]
        for batch in _batches(rows):
            try:
                results = found._ask("/take", {"run": run_id, "name": here.own_name(), "rows": batch}, found.keys)["results"]
            except Away as exc:
                error = exc     # what was written before it broke off is remembered all the same
                break
            for row in batch:
                note(by_id[row["id"]], SEND, results.get(row["id"], {}))
    now = time.time()       # one reading: that both are the same says that this run changed something
    outcome: dict[str, Any] = {"at": now, "worked_at": now, "sent": done[SEND], "fetched": done[FETCH],
                               "waiting": waiting, "removals": len(removals), "refused": refused, "notices": found.notices,
                               "same": len(found.same) + len(written)}
    if error is not None:
        outcome.update(error=error.code, message=error.message)
    ran = done[SEND] + done[FETCH] > 0
    if ran:
        outcome["run"] = run_id
        mine = kept.Run(run_id, machine_id, found.other.name)
        mine.value["sent"] = [row["id"] for row in send if row["id"] in written]
        mine.value["sent_labels"] = {row["id"]: {"label": row["label"], "label_zh": row["label_zh"], "removed": not row["on_here"]}
                                     for row in send if row["id"] in written}
        mine.save()

    known = {row["id"] for row in found.rows} | found.same.keys()
    old = kept.computer(machine_id)
    # What was not written keeps what both had last, or its removal would be taken for a new item on the other side.
    base = {ident: pair for ident, pair in {**{ident: pair for ident, pair in (old.get("base") or {}).items()
                                               if ident in known or ident.partition("/")[0] not in found.kinds},
                                            **found.same, **written}.items() if any(pair)}
    before = old.get("last") or {}
    if not ran and before.get("run"):
        # The last run that changed something is the one to undo.
        outcome.update({key: before[key] for key in ("run", "sent", "fetched", "worked_at") if key in before})
    _checked[machine_id] = time.time()
    if by_itself and not ran and base == (old.get("base") or {}) and _alike(before, outcome):
        return outcome      # nothing new to remember: no page is told, no file is written

    def change(state: dict[str, Any]) -> None:
        if kinds is not None:
            state["kinds"] = chosen_kinds({"kinds": list(kinds)})
        state.update(installation=found.installation, last=outcome, base=base, apart=apart)

    kept.update_computer(machine_id, change)
    if error is not None:
        raise error
    return outcome


def _alike(before: Any, now: Mapping[str, Any]) -> bool:
    keys = ("waiting", "removals", "refused", "notices", "error")
    return isinstance(before, dict) and all(before.get(key) == now.get(key) for key in keys)


# --- what the person decides -----------------------------------------------------------

def set_on(machine_id: str, on: bool) -> dict[str, Any]:
    """Whether it goes on by itself. Turning it off removes nothing and forgets nothing."""
    return kept.update_computer(machine_id, lambda state: state.__setitem__("on", bool(on)))


def undo(run_id: str) -> dict[str, Any]:
    """Put back what a run replaced on both computers. Those items stay different until the person says otherwise."""
    found = kept.run(run_id)
    if found is None:
        raise LookupError(run_id)
    machine_id = str(found.get("machine_id") or "")
    with _only_one(machine_id):
        there: dict[str, str] = {}
        if found.get("sent"):
            # The other computer first: when it is away nothing is undone here either.
            other = Computer(machine_id)
            try:
                there = other.ask("POST", "/undo", {"run": run_id}, encrypted=any(
                    ident.startswith(f"{items.KEYS}/") for ident in found["sent"]))["results"]
            except Away as exc:
                if exc.reason != "gone":
                    raise
        results = {**there, **answers.undo(run_id)}
        back = [ident for ident, state in results.items() if state == "undone"]

        def change(state: dict[str, Any]) -> None:
            state["apart"] = {**(state.get("apart") or {}), **{ident: True for ident in back}}
            for ident in back:
                (state.get("base") or {}).pop(ident, None)
            last = state.get("last") or {}
            if last.get("run") == run_id:
                state["last"] = {key: value for key, value in last.items() if key != "run"} | {"undone": len(back), "sent": 0, "fetched": 0}
        if kept.computer(machine_id):
            kept.update_computer(machine_id, change)
    return {"undone": len(back), "kept": sorted(ident for ident, state in results.items() if state != "undone")}


def overview() -> list[dict[str, Any]]:
    """Every computer of the person with what is shared with it and how the last run ended."""
    states = kept.computers()
    found = []
    for machine in own():
        state = states.get(machine.id) or {}
        last = dict(state.get("last") or {})
        if last and not last.get("error"):
            last["checked_at"] = max(float(last.get("at") or 0), _checked.get(machine.id, 0.0))
        found.append({
            "id": machine.id, "name": machine.name, "enabled": machine.enabled, "on": bool(state.get("on")),
            "kinds": chosen_kinds(state), "last": last or None, "waiting": len(last.get("waiting") or ()) + int(last.get("removals") or 0),
            "apart": len(state.get("apart") or {}),
        })
    return found


def history(machine_id: str = "") -> list[dict[str, Any]]:
    """The runs that can be undone, the newest first; what they replaced is not given out.

    ``from_there`` is one the other computer carried out here. Undoing it is a change made on this computer, which
    the other one takes over at its next run.
    """
    return [{**run, "from_there": get_machine(run["machine_id"]) is None}
            for run in kept.told_runs(_told_of) if not machine_id or run["machine_id"] == machine_id]


def _told_of(run: Mapping[str, Any]) -> dict[str, Any]:
    sent = sorted(set(run.get("sent") or ()))
    return {"id": run["id"], "machine_id": str(run.get("machine_id") or ""), "name": run.get("name") or "", "at": run.get("at"),
            "undone": bool(run.get("undone")), "sent": len(sent),
            "fetched": sum(row["state"] in ("done", "undone") for row in run.get("rows") or ()),
            "items": [{"label": row.get("label"), "label_zh": row.get("label_zh"), "removed": bool(row.get("removed"))}
                      for row in run.get("rows") or ()]
            + [{"label": ident.partition("/")[2], **run.get("sent_labels", {}).get(ident, {})} for ident in sent]}


__all__ = ["APART", "CHOOSE", "FETCH", "HERE", "MANY_REMOVALS", "SEND", "STAY", "THERE", "chosen_kinds", "compare",
           "difference", "history", "overview", "same_now", "set_on", "undo"]
