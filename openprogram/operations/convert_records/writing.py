"""Write a folded conversation into a new record.

========================  ====================================================
old                       new
========================  ====================================================
order of the log          ``n``; a message always comes after the one before it
text of a message         a part ``text``; ``OUTPUT`` where a reply's text says
                          something else than its blocks together
``blocks``                parts. A tool block is a ``call``, and leads to the
                          node of the call; what it says otherwise than that
                          node stays on the part
``round_start``           a ``round`` where the response before it ended, with
                          what the journal of the turn knew of the response
``model_call``            the seen sides
``covers_ids``            ``kind`` summary with ``first`` and ``last``
``rewind_hidden_nodes``   ``hidden``
context commits           ``view`` parts
media, large nodes,       ``file`` parts; ``path`` in their attributes is what
results, attachments      older texts call them
========================  ====================================================

Everything else a node knew is in ``attrs`` under its old name. ``attrs.form``
holds what only the way back to the old words needs:

``to``         edges to what is no node: ``ROOT``, or one that is not there
``plain``      it recorded its text and no blocks
``top``        its blocks stood beside ``extra`` and not in it
``extra_as``   ``dict`` where a message's ``extra`` was no text, ``text`` where a call's was one
``unsaid``     it had no text at all, not even an empty one
``seen``       which of ``name``, ``input`` and ``result`` the model's side had
``seen_name``  the name the model called the tool by
``announced``  only its reply knew of this call: it had no node

docs/reference/design/runtime/session/conversation-record.html
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openprogram.runtime.execution.function_steps import space_of, steps_as_items
from openprogram.state.store.record.packing import BRIEF, brief_of, dumps, pack, plain
from openprogram.state.store.record.record import Record
from openprogram.state.store.record.schema import INPUT, OPEN, OUTPUT, SEEN_INPUT, SEEN_OUTPUT
from openprogram.state.store.record.write import Write

from .old_files import OldFiles
from .old_log import Journal, Response, RUN_TABLES
from .old_view import Node, OldView, edge, extra_of, facts

#: A side of ``body`` for the ids of the nodes a prompt was made from.
READS = 4
#: Where a conversation that never recorded a branch is.
MAIN = "main"
#: One transaction takes so many nodes, or so much text.
_NODES, _TEXT = 200, 8_000_000

STATES = {**dict.fromkeys(("queued", "pending"), "pending"),
          **dict.fromkeys(("running", "streaming", "pausing", "cancelling"), "running"),
          **dict.fromkeys(("paused", "suspended", "reconciliation_required"), "suspended"),
          **dict.fromkeys(("failed", "error"), "failed"), **dict.fromkeys(("cancelled", "stopped"), "stopped"),
          "interrupted": "interrupted"}
#: What a tool block says of its call itself; the rest are attributes of the part.
CALL_KEYS = frozenset({"type", "tool", "tool_call_id", "input", "result", "is_error", "round_start"})
TEXT_KEYS = frozenset({"type", "text", "round_start"})
#: Metadata with a place of its own.
_PLACED = frozenset({"extra", "blocks", "tool_calls", "model_call", "covers_ids", "rewound"})
#: Fields of the conversation with a place of their own, and those the record names otherwise.
_FIELDS = {"project_id": "project", "created_at": "created", "updated_at": "updated"}
_PLACED_FIELDS = frozenset({"id", "head_id", "last_node_id", "active_branch_id", "branch_refs", "rewind_hidden_nodes",
                            "merged_heads"})


@dataclass
class Plan:
    """The number of each node, and what its reply said of calls that have none."""

    numbers: dict[str, int] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    announced: dict[str, list[tuple[int, int, str]]] = field(default_factory=dict)  # reply → block, number, id
    calls: dict[str, dict[Any, list[str]]] = field(default_factory=dict)            # reply → tool call id → nodes
    seen: Counter[str] = field(default_factory=Counter)     # what was unusual, for the report
    placed: set[int] = field(default_factory=set)           # responses of the journals that a ``round`` tells of


def state_of(node: Node) -> str:
    """The state of a node, from its word or, for a call without one, from its error."""
    word = facts(node).get("status")
    if isinstance(word, str) and word:
        return STATES.get(word, "done")
    return "failed" if facts(node).get("is_error") else "done"


def blocks_of(node: Node) -> tuple[list[dict[str, Any]], bool]:
    """The blocks of a message or reply, and whether they stood beside ``extra``."""
    held = extra_of(node).get("blocks")
    inside = isinstance(held, list) and bool(held)
    found = held if inside else facts(node).get("blocks")
    return [block for block in found if isinstance(block, dict)] if isinstance(found, list) else [], not inside


def write(view: OldView, record: Record, files: OldFiles) -> Plan:
    """Fill a new record. ``view`` is settled: nothing in it is at work."""
    plan = _plan(view)
    depths: dict[int, int] = {}
    at = 0
    while at < len(plan.order):
        with record.write(durable=False) as w:
            size = 0
            end = at + _NODES
            while at < min(end, len(plan.order)) and size < _TEXT:
                size += _Writing(view, plan, files, w, depths).node(plan.order[at])
                at += 1
    with record.write(durable=False) as w:
        _journals(view, plan, w)
        _items(view, plan, w)
    return plan


# The numbers


def _plan(view: OldView) -> Plan:
    plan = Plan()
    for id, node in view.nodes.items():
        call = facts(node).get("tool_call_id")
        if node.get("role") == "code" and call:
            plan.calls.setdefault(str(node.get("caller")), {}).setdefault(call, []).append(id)
    last = 0
    for id in view.nodes:
        waiting = []
        while id not in plan.numbers and id not in waiting:     # a message that was put before an earlier one
            waiting.append(id)
            before = edge(view.nodes[id], "predecessor")
            if before not in view.nodes:
                break
            id = before
        for id in reversed(waiting):
            last += 1
            plan.numbers[id] = last
            plan.order.append(id)
            for at in _without_node(view.nodes[id], plan.calls.get(id, {})):
                last += 1
                plan.announced.setdefault(id, []).append((at, last, f"{id}#{at}"))
    return plan


def _without_node(node: Node, calls: Mapping[Any, list[str]]) -> Iterator[int]:
    if node.get("role") == "code":
        return
    for at, block in enumerate(blocks_of(node)[0]):
        if block.get("type") == "tool" and block.get("tool_call_id") not in calls:
            yield at


# A node


class _Writing:
    """One transaction of nodes."""

    def __init__(self, view: OldView, plan: Plan, files: OldFiles, w: Write, depths: dict[int, int]) -> None:
        self.view, self.plan, self.files, self.w, self.depths = view, plan, files, w, depths
        self.size = 0

    def node(self, id: str) -> int:
        """Write a node with its content; about how many characters that were."""
        node, number = self.view.nodes[id], self.plan.numbers[id]
        about = {key: value for key, value in facts(node).items() if value is not None and key not in _PLACED}
        form: dict[str, Any] = {}
        role = node.get("role") or "llm"
        if role not in ("user", "llm", "code"):
            form["role"], role = role, "llm"
        state = state_of(node)
        if (about.get("status") == state and state != "done") or about.get("status") == "":
            about.pop("status", None)
        kind = None
        covered = self.view.covered(node)
        if covered is not None:
            kind = "summary"
            if covered:
                about["first"], about["last"] = (self.plan.numbers[covered[at]] for at in (0, -1))
            else:       # no branch holds what it stood for, so none ever read it
                about["covers_ids"] = facts(node)["covers_ids"]
        edges = {}
        for name in ("predecessor", "caller"):
            to = node.get(name)
            edges[name] = self.plan.numbers.get(to) if to else None
            if to and edges[name] is None:
                form.setdefault("to", {})[name] = to
        if edges["predecessor"] is not None and edges["predecessor"] >= number:
            form.setdefault("to", {})["predecessor"] = node["predecessor"]      # a circle: it is opened here
            edges["predecessor"] = None
        if about.get("predecessor") == node.get("predecessor"):
            about.pop("predecessor", None)
        if kind == "summary":       # beside the chain
            edges["predecessor"] = None
        if role == "code":
            brief, content = self._call(node, number, about, form)
        else:
            brief, content = None, self._message(node, number, about, form)
        if about.get("imported_from") and not about.get("source"):
            about["source"] = "import"      # what may be corrected later
        if form:
            about["form"] = form
        depth = self.depths[number] = 1 + self.depths.get(edges["predecessor"] or 0, 0)
        created = _ms(node.get("created_at")) or 0
        self.w.rows("node", [(
            number, id, role, kind, plain(node.get("name") or None), edges["predecessor"], edges["caller"], depth, created,
            None if state in OPEN else _ended(about, created), state, self.w.stamp if id in self.view.hidden else None,
            self.w.stamp, brief, pack(dumps(about)) if about else None)])
        self._write(node, number, content)
        if node.get("reads"):
            self._body(number, READS, node["reads"])
        return self.size

    def _body(self, number: int, side: int, value: Any) -> None:
        self.w.body(number, side, value)
        self.size += len(value) if isinstance(value, str) else 200

    def _write(self, node: Node, number: int, content: list[tuple[str, Any, int | None, dict[str, Any]]]) -> None:
        for idx, (type, text, ref, attrs) in enumerate(content):
            packed = None if text is None else self.w._packed(number, text)
            self.size += len(text or "")
            self.w.rows("part", [(number, idx, type, packed and packed.form, ref, packed and packed.data,
                                  pack(dumps(attrs)) if attrs else None)])
        for path, name, use in self.files.of(node):
            self.w.file(number, self.w.database.keep(path, name=name), attrs=use)

    def _call(self, node: Node, number: int, about: dict[str, Any], form: dict[str, Any]) -> tuple[str | None, list[Any]]:
        extra = facts(node).get("extra")
        if extra is not None:
            about["extra"] = extra_of(node) or extra
            if isinstance(extra, str) and isinstance(about["extra"], dict):
                form["extra_as"] = "text"
        seen = facts(node).get("model_call")
        for side, value in ((INPUT, node.get("input")), (OUTPUT, node.get("output"))):
            if value is not None:
                self._body(number, side, value)
        if isinstance(seen, dict):
            form["seen"] = [key for key in ("name", "input", "result") if key in seen]
            if seen.get("name"):
                form["seen_name"] = seen["name"]
            if "input" in seen:
                self._body(number, SEEN_INPUT, seen["input"])
            # What no model has read yet is seen as nothing.
            self._body(number, SEEN_OUTPUT, seen.get("result"))
        brief = plain(brief_of(node["input"])[:BRIEF]) if node.get("input") else None
        return brief, []

    def _message(self, node: Node, number: int, about: dict[str, Any], form: dict[str, Any]) -> list[Any]:
        blocks, beside = blocks_of(node)
        extra, held = facts(node).get("extra"), extra_of(node)
        rest = {key: value for key, value in held.items() if key not in ("blocks", "tool_calls")}
        left = _calls_not_in(blocks, held.get("tool_calls") or facts(node).get("tool_calls"))
        if left:
            rest["tool_calls"] = left
            self.plan.seen["listed call without a block"] += len(left)
        if rest:
            about["extra"] = rest
        elif extra and not held:
            about["extra"] = extra      # no JSON
        if extra is not None and not isinstance(extra, str):
            form["extra_as"] = "dict"
        content: list[Any] = []
        said = node.get("output")
        if blocks:
            content = self._parts(node, number, blocks)
            if beside:
                form["top"] = 1
        else:
            form["plain"] = 1
            if isinstance(said, str) and said:
                content.append(("text", said, None, {}))
        if said is None:
            form["unsaid"] = 1
        elif said != "".join(text or "" for type, text, _ref, _attrs in content if type == "text"):
            self._body(number, OUTPUT, said)
            self.plan.seen["reply text apart"] += 1
        if node.get("input") is not None:
            self._body(number, INPUT, node["input"])
        return content

    def _parts(self, node: Node, number: int, blocks: list[dict[str, Any]]) -> list[Any]:
        id = node["id"]
        content: list[Any] = []
        own = {at: (called, name) for at, called, name in self.plan.announced.get(id, ())}
        met: Counter[Any] = Counter()
        rounds = _rounds(self.view, self.plan, id, blocks)
        for at, block in enumerate(blocks):
            if at and block.get("round_start") and len(rounds) > 1:
                self._end_round(content, rounds)
            type = str(block.get("type") or "text")
            attrs = {key: value for key, value in block.items()
                     if key not in (CALL_KEYS if type == "tool" else TEXT_KEYS) and value is not None}
            if type == "tool":
                call = block.get("tool_call_id")
                if at in own:
                    called = own[at][0]
                    self._announce(node, block, *own[at], number)
                else:
                    nodes = self.plan.calls[id][call]
                    called_id = nodes[min(met[call], len(nodes) - 1)]
                    met[call] += 1
                    called = self.plan.numbers[called_id]
                    attrs.update(self._said_otherwise(block, self.view.nodes[called_id]))
                content.append(("call", None, called, attrs))
            elif type == "steering":
                message = self.view.nodes.get(str(block.get("message_id")))
                if message is None:     # it was deleted since
                    content.append(("x.steering", _text(block.get("text")), None, attrs))
                    continue
                attrs.pop("message_id", None)
                same = block.get("text") == message.get("output")
                content.append(("steer", None if same else _text(block.get("text")), self.plan.numbers[message["id"]], attrs))
            else:
                content.append((type, _text(block.get("text")), None, attrs))
        if rounds:
            self._end_round(content, rounds)
        return content

    @staticmethod
    def _end_round(content: list[Any], rounds: list[dict[str, Any]]) -> None:
        """A response ended here; what the owner said meanwhile came after it."""
        at = len(content)
        while at and content[at - 1][0] in ("steer", "x.steering"):
            at -= 1
        content.insert(at, ("round", None, None, rounds.pop(0)))

    def _said_otherwise(self, block: dict[str, Any], called: Node) -> dict[str, Any]:
        """What a tool block shows that the node of its call does not."""
        about = facts(called)
        seen = about.get("model_call") if isinstance(about.get("model_call"), dict) else {}
        read = seen.get("result") if seen else called.get("output")
        found: dict[str, Any] = {}
        if block.get("tool") != (seen.get("name") or called.get("name")):
            found["tool"] = block.get("tool")
        if block.get("result") != read:
            found["result"] = block.get("result")
            self.plan.seen["block result differs"] += 1
        sent = seen.get("input", called.get("input"))
        if block.get("input") != sent and not (isinstance(sent, (dict, list)) and _parsed(block.get("input")) == sent):
            found["input"] = block.get("input")
        if bool(block.get("is_error")) != bool(about.get("is_error")):
            found["is_error"] = bool(block.get("is_error"))
        return found

    def _announce(self, reply: Node, block: dict[str, Any], number: int, id: str, caller: int) -> None:
        """A row for a call that only its reply knew."""
        state = "failed" if block.get("is_error") else "done" if block.get("result") is not None else "interrupted"
        created = _ms(reply.get("created_at")) or 0
        about = {"tool_call_id": block.get("tool_call_id"), "is_error": bool(block.get("is_error")), "form": {"announced": True}}
        if facts(reply).get("source"):
            about["source"] = facts(reply)["source"]
        self.w.rows("node", [(
            number, id, "code", None, plain(block.get("tool")), None, caller, 1, created, created, state,
            self.w.stamp if reply["id"] in self.view.hidden else None, self.w.stamp,
            plain(brief_of(block["input"])[:BRIEF]) if block.get("input") else None, pack(dumps(about)))])
        for side, value in ((INPUT, block.get("input")), (OUTPUT, block.get("result"))):
            if value is not None:
                self._body(number, side, value)
        self.plan.seen["call without a node"] += 1


def _text(value: Any) -> str | None:
    return value if value is None or isinstance(value, str) else dumps(value)


def _parsed(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _calls_not_in(blocks: list[dict[str, Any]], listed: Any) -> list[Any]:
    shown = {block.get("tool_call_id") for block in blocks if block.get("type") == "tool"}
    return [call for call in listed if not (isinstance(call, dict) and call.get("tool_call_id") in shown)
            ] if isinstance(listed, list) else []


def _ms(seconds: Any) -> int | None:
    return round(seconds * 1000) if isinstance(seconds, (int, float)) else None


def _ended(about: Mapping[str, Any], created: int) -> int:
    for key in ("finished_at", "completed_at", "interrupted_at"):
        if isinstance(about.get(key), (int, float)):
            return max(created, round(about[key] * 1000))
    return created


# Rounds and journals


def _rounds(view: OldView, plan: Plan, reply: str, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The attributes of each ``round`` of a reply, in order; none where it did not mark its responses."""
    if not blocks or not blocks[0].get("round_start"):
        return []
    groups: list[set[Any]] = []
    for block in blocks:
        if block.get("round_start") or not groups:
            groups.append(set())
        if block.get("type") == "tool":
            groups[-1].add(block.get("tool_call_id"))
    responses = [(response, journal) for journal in _journals_of(view, reply) for response in journal.responses
                 if not response.failed and response.cards]
    found = []
    for calls in groups:
        # Each response stands for the block group with its calls; one that says nothing of itself is only an end.
        match = next((at for at, (response, _journal) in enumerate(responses) if set(response.calls) == calls), None)
        if match is None:
            found.append({})
            continue
        response, journal = responses[match]
        del responses[:match + 1]
        plan.placed.add(id(response))
        found.append(_round(response, journal))
    return found


def _journals_of(view: OldView, reply: str) -> list[Journal]:
    return [journal for journal in view.old.journals.values() if journal.turn.get("assistant_message_id") == reply]


def _round(response: Response, journal: Journal) -> dict[str, Any]:
    about = {key: value for key, value in response.facts.items() if value not in (None, [], {})}
    about["action_id"] = response.action_id
    if response.loaded:
        about["loaded"] = response.loaded
    prompt = journal.snapshot.get("system_prompt")
    if isinstance(prompt, str):
        about["prompt"] = _digest(prompt)
    if journal.snapshot.get("tools"):
        about["tools"] = _digest(journal.snapshot["tools"])
    if response.failed:
        about["failed"] = True
    return about


def _digest(value: Any) -> str:
    return hashlib.sha256(dumps(value).encode("utf-8", "surrogatepass")).hexdigest()


def _journals(view: OldView, plan: Plan, w: Write) -> None:
    """What the journal of a turn knew besides its responses."""
    for execution, journal in view.old.journals.items():
        snapshot = dict(journal.snapshot)
        for name in ("system_prompt", "tools"):
            if snapshot.get(name):
                digest = _digest(snapshot[name])
                w.put("prompt", digest, snapshot[name])
                snapshot[name] = digest
        others = [_round(response, journal) for response in journal.responses if id(response) not in plan.placed]
        w.put("run.turns", execution, {key: value for key, value in (
            ("turn", journal.turn), ("snapshot", snapshot), ("steers", journal.steers), ("others", others)) if value})
        calls = plan.calls.get(str(journal.turn.get("assistant_message_id")), {})
        last = None
        for response in journal.responses:
            for call, step in response.steps.items():
                if call not in calls:
                    continue
                number = plan.numbers[calls[call][0]]
                started, ended = step.started or {}, step.ended or {}
                about = {"resumes": started.get("resumes"), "file_evidence": started.get("file_evidence"),
                         "outcome": ended.get("outcome")}
                if any(value is not None for value in about.values()):
                    w.set(number, attrs={key: value for key, value in about.items() if value is not None})
                if ended.get("is_error"):
                    last = number
        if last is not None and (journal.repeat_failures or journal.failure_results):
            w.set(last, attrs={"failures": {"counts": journal.repeat_failures, "results": journal.failure_results}})


# Named values


def _items(view: OldView, plan: Plan, w: Write) -> None:
    for key, value in fields_of(view, plan.numbers).items():
        w.put("field", key, value)
    for key, value in branches_of(view, plan.numbers).items():
        w.put("branch", key, value)
    for name, text in view.old.documents.items():
        w.put("document", name, text)      # whoever asks for one reads and writes its text
    for table, rows in view.old.runs.items():
        for row in rows:
            w.put(f"run.{table}", run_key(table, row), row)
    for function, log in view.old.functions.items():
        for key, value in steps_as_items(**log).items():
            w.put(space_of(function), key, value)
    for node, states in views_of(view).items():
        known = {plan.numbers[id]: state for id, state in states.items()}
        w.view(plan.numbers[node], known)
        # No request of the old form was shortened by it, so it ends where it began.
        w.view(plan.numbers[node], dict.fromkeys(known, ("full", None)))


def run_key(table: str, row: Mapping[str, Any]) -> str:
    """The key of a run row: its one column, or the JSON list of them."""
    values = [row.get(name) for name in RUN_TABLES[table][0]]
    return str(values[0]) if len(values) == 1 else dumps(values)


def fields_of(view: OldView, numbers: Mapping[str, int]) -> dict[str, Any]:
    """The items of the space ``field``."""
    meta = view.meta
    found = {_FIELDS.get(key, key): value for key, value in meta.items() if key not in _PLACED_FIELDS and value is not None}
    for key in ("created", "updated"):
        if key in found:
            found[key] = _ms(found[key])
    found["id"] = view.session_id
    found["branch"] = _shown(view)
    if view.merged:
        found["merged_heads"] = sorted(view.merged)
    copied = meta.get("branched_from")
    if isinstance(copied, dict) and copied.get("session_id"):
        found["forked_from"] = {"conversation": copied["session_id"], "node": copied.get("msg_id")}
    return {key: value for key, value in found.items() if value is not None}


def _shown(view: OldView) -> str:
    """The branch the conversation is on. Where a damaged line moved it to another one, its head tells which."""
    active = view.meta.get("active_branch_id")
    if active not in view.refs:
        return MAIN
    if view.refs[active].get("head_id") != view.head:
        return next((key for key, ref in view.refs.items() if view.head and ref.get("head_id") == view.head), active)
    return active


def branches_of(view: OldView, numbers: Mapping[str, int]) -> dict[str, dict[str, Any]]:
    """The items of the space ``branch``: the recorded ones, and each other end a person could choose."""
    shown = _shown(view)
    found: dict[str, dict[str, Any]] = {}
    for key, ref in view.refs.items():
        head = ref.get("head_id")
        found[key] = {**{name: value for name, value in ref.items() if name != "head_id" and value is not None},
                      **view.record_of(key), "head": numbers.get(head)}
        if head and head not in numbers:
            found[key]["head_id"] = head        # its message was never written
    if view.head is not None or shown in found:
        found.setdefault(shown, {})["head"] = numbers.get(view.head) if view.head else None
    at_head = {branch["head"]: key for key, branch in found.items()}
    for tip in view.tips():
        if not tip.ref:     # where the head went on alone, what is known stands at the head
            key = at_head.get(numbers[tip.head], tip.key)
            found[key] = {**found.get(key, {}), **tip.record, "head": numbers[tip.head]}
    for branch in found.values():
        if view.merged and any(numbers.get(head) == branch["head"] for head in view.merged):
            branch["merged"] = True
        if isinstance(branch.get("config"), dict):
            branch["config"] = {key: value for key, value in branch["config"].items() if value is not None}
    return found


def views_of(view: OldView) -> dict[str, dict[str, tuple[str, str | None]]]:
    """Which results the context of a turn held shortened, by the message it ended at."""
    found: dict[str, dict[str, tuple[str, str | None]]] = {}
    for commit in view.commits:
        head = commit.get("head_node_id")
        if head not in view.nodes:
            continue
        for item in commit.get("items") or ():
            if item.get("state") in ("aged", "cleared") and item.get("source_node_id") in view.nodes:
                found.setdefault(head, {})[item["source_node_id"]] = (item["state"], item.get("rendered") or "")
    return found


__all__ = ["CALL_KEYS", "MAIN", "Plan", "READS", "STATES", "TEXT_KEYS", "blocks_of", "branches_of", "fields_of", "run_key",
           "state_of", "views_of", "write"]
