"""Whether a new record says what the old conversation said. An old folder is moved away only after this found nothing.

Two questions. :func:`fields` puts every node together again from the record
and compares each value with the old one, then the branches, what was
withdrawn, the range of each summary, the run rows and every other named value.
:func:`views` compares what people and models get: the messages of each branch,
its last screen, and its next request, rendered from both sides by the
product's own code.

Both return how often each kind of difference occurs, and never a text.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from types import SimpleNamespace
from typing import Any

from openprogram.runtime.execution.function_steps import space_of, steps_as_items
from openprogram.state.store.record import reading
from openprogram.state.store.record.nodes import Message, Part
from openprogram.state.store.record.nodes import Node as Stored
from openprogram.state.store.record.record import Record
from openprogram.state.store.record.schema import INPUT, OUTPUT, SEEN_INPUT, SEEN_OUTPUT

from .old_files import OldFiles
from .old_view import Node, OldView, extra_of, facts
from .writing import CALL_KEYS, READS, TEXT_KEYS, blocks_of, branches_of, run_key, state_of, views_of

#: A screen of a chat takes about so many parts.
_SCREEN = 60
#: Requests are rendered in pieces that begin with a message of the owner, of about so many nodes.
_PIECE = 200
_MISSING = object()
_FIELD = {"project_id": "project", "created_at": "created", "updated_at": "updated"}
#: Fields that are compared by what they mean: the head, the branches and what was withdrawn.
_MEANT = {"id", "head_id", "last_node_id", "active_branch_id", "branch_refs", "rewind_hidden_nodes", "merged_heads"}


#: Attributes of a node that say how it was, or that come from the journal of its turn.
_ADDED = frozenset({"form", "extra", "status", "first", "last", "resumes", "file_evidence", "outcome", "failures"})

#: Marks what an import may still correct.
_IMPORTED = ("source", "import")


def differences(view: OldView, record: Record) -> Counter[str]:
    """Every difference, by kind. Empty when the record may take the place of the old conversation."""
    return fields(view, record) + views(view, record)


# The values


def fields(view: OldView, record: Record) -> Counter[str]:
    bad: Counter[str] = Counter()
    left = set(view.nodes)
    ids = {row.n: row.id for row in record.structure()}
    for message in record.walk():
        node = message.node
        if (node.attrs.get("form") or {}).get("announced"):
            continue    # compared with the block of its reply
        old = view.nodes.get(node.id)
        if old is None:
            bad["message that was not there"] += 1
            continue
        left.discard(node.id)
        if node.role != "code":     # `walk` gives a call as a node of its own; here it is asked for with its reply
            message = Message(node, record.parts(node.id, bodies=True))
        _node(view, old, message, ids, bad)
    bad["message lost"] += len(left)
    _files(view, record, ids, bad)
    _named(view, record, bad)
    _summaries(view, record, ids, bad)
    return +bad


def _node(view: OldView, old: Node, message: Message, ids: Mapping[int, str], bad: Counter[str]) -> None:
    node, form = message.node, message.node.attrs.get("form") or {}
    about = {key: value for key, value in facts(old).items() if value is not None}
    bad["role"] += form.get("role", node.role) != (old.get("role") or "llm")
    bad["name"] += (node.name or "") != (old.get("name") or "")
    bad["time"] += node.created != round((old.get("created_at") or 0) * 1000)
    for name, number in (("predecessor", node.predecessor), ("caller", node.caller)):
        to = (form.get("to") or {}).get(name) or (ids.get(number) if number is not None else None)
        bad[name] += (to or None) != (old.get(name) or None) and not (node.kind == "summary" and name == "predecessor")
    word = about.pop("status", None)
    bad["status"] += node.status != state_of(old) or bool(word) and node.attrs.get("status", node.status) != word
    bad["withdrawn"] += (node.hidden is not None) != (node.id in view.hidden)
    bad["prompt nodes"] += (node.bodies.get(READS) or []) != (old.get("reads") or [])
    extra, blocks = extra_of(old), blocks_of(old)[0]
    held = about.pop("extra", None)
    about.pop("blocks", None), about.pop("tool_calls", None), about.pop("rewound", None), about.pop("covers_ids", None)
    if about.get("predecessor") == old.get("predecessor"):
        about.pop("predecessor", None)
    seen = about.pop("model_call", None)
    for key, value in about.items():
        bad[f"attribute {key}"] += node.attrs.get(key, _MISSING) != value
    bad["attribute that was not there"] += any(
        value is not None and key not in about and key not in _ADDED and (key, value) != _IMPORTED for key, value in node.attrs.items())
    kept = node.attrs.get("extra")
    if node.role == "code":
        bad["extra"] += (kept or {}) != (extra or held or {})
        _call(old, node, seen, bad)
        return
    for key, value in extra.items():
        if key not in ("blocks", "tool_calls"):
            bad["extra"] += (kept if isinstance(kept, dict) else {}).get(key, _MISSING) != value
    bad["extra"] += bool(held) and not extra and held not in ("{}", kept)
    bad["message input"] += node.bodies.get(INPUT) != old.get("input")
    bad["text"] += _text_of(message) != old.get("output")
    _blocks(blocks, message, bad)


def _files(view: OldView, record: Record, ids: Mapping[int, str], bad: Counter[str]) -> None:
    """Every file a message names is there with the same content, and no other."""
    kept: dict[str, list[tuple[Any, ...]]] = {}
    for n, attrs in record.read(lambda db: db.execute("SELECT node, attrs FROM part WHERE type='file' ORDER BY node, idx").fetchall()):
        about = reading.json_cell(attrs)
        kept.setdefault(ids[n], []).append((about.get("use"), about.get("path"), about.get("file") or ""))
    named = {(ids[n], stored) for n, stored in record.read(lambda db: db.execute("SELECT node, stored FROM file").fetchall())}
    files = OldFiles(view.old.folder)
    for id, node in view.nodes.items():
        wanted = list(files.of(node))
        found = kept.pop(id, [])
        bad["file"] += len(found) != len(wanted)
        for (path, _name, about), (use, old_path, stored) in zip(wanted, found):
            with open(path, "rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            bad["file"] += (use, old_path, stored[:64]) != (about["use"], about["path"], digest) or (
                id, stored) not in named or not record.files.path(stored).is_file()
    bad["file"] += len(kept)


def _text_of(message: Message) -> Any:
    node = message.node
    if OUTPUT in node.bodies:
        return node.bodies[OUTPUT]
    return None if (node.attrs.get("form") or {}).get("unsaid") else message.text


def _call(old: Node, node: Stored, seen: Any, bad: Counter[str]) -> None:
    form = node.attrs.get("form") or {}
    bad["call input"] += node.bodies.get(INPUT) != old.get("input")
    bad["call output"] += node.bodies.get(OUTPUT) != old.get("output")
    given = {"name": form.get("seen_name"), "input": node.bodies.get(SEEN_INPUT), "result": node.bodies.get(SEEN_OUTPUT)}
    bad["seen by the model"] += {key: given[key] for key in form.get("seen") or ()} != {
        key: value for key, value in (seen or {}).items() if key in given}


def _blocks(blocks: list[dict[str, Any]], message: Message, bad: Counter[str]) -> None:
    parts = [part for part in message.parts if part.type not in ("file", "view")]
    starts = [at for at, block in enumerate(blocks) if block.get("round_start")]
    marked = bool(blocks) and bool(blocks[0].get("round_start"))
    bad["rounds"] += sum(part.type == "round" for part in parts) != (len(starts) if marked else 0)
    if not blocks:
        bad["part that was not there"] += any(part.type != "text" for part in parts) or len(parts) > 1
        return
    begins: list[int] = []
    shown: list[Part] = []
    waits = marked
    for part in parts:
        if part.type == "round":
            waits = True
            continue
        if waits and part.type not in ("steer", "x.steering"):
            begins.append(len(shown))
            waits = False
        shown.append(part)
    bad["where a response began"] += marked and begins != starts
    bad["number of parts"] += len(shown) != len(blocks)
    for block, part in zip(blocks, shown):
        _block(block, part, bad)


def _block(block: dict[str, Any], part: Part, bad: Counter[str]) -> None:
    kind = block.get("type") or "text"
    is_call = kind == "tool"
    bad["kind of part"] += part.type != {"tool": "call", "steering": "steer"}.get(kind, kind) and part.type != f"x.{kind}"
    rest = {key: value for key, value in block.items() if key not in (CALL_KEYS if is_call else TEXT_KEYS) and value is not None}
    attrs = {key: value for key, value in part.attrs.items() if not (is_call and key in CALL_KEYS)}
    if part.type == "steer":
        attrs["message_id"] = part.node.id if part.node is not None else None
    bad["attribute of a part"] += rest != attrs
    if not is_call:
        text = block.get("text")
        bad["text of a part"] += part.text != text and not (text is None and part.type == "steer")
        return
    call = part.node
    if call is None:
        bad["call without a node"] += 1
        return
    said = {"tool": (call.attrs.get("form") or {}).get("seen_name") or call.name, "tool_call_id": call.attrs.get("tool_call_id"),
            "input": call.seen_input, "result": call.seen_output, "is_error": bool(call.attrs.get("is_error")), **part.attrs}
    bad["call id"] += said["tool_call_id"] != block.get("tool_call_id")
    bad["tool"] += (said["tool"] or None) != (block.get("tool") or None)
    bad["result a reply shows"] += said["result"] != block.get("result")
    bad["error a reply shows"] += said["is_error"] != bool(block.get("is_error"))
    bad["input a reply shows"] += not _same_input(said["input"], block.get("input"))


def _same_input(one: Any, other: Any) -> bool:
    if one == other:
        return True
    if isinstance(one, str) == isinstance(other, str):
        return False
    text, value = (one, other) if isinstance(one, str) else (other, one)
    try:
        return json.loads(text) == value
    except ValueError:
        return False


def _named(view: OldView, record: Record, bad: Counter[str]) -> None:
    """Fields, branches, documents, run rows and what the journals and functions kept."""
    items = record.items("field")
    for key, value in view.meta.items():
        if key in _MEANT or value is None:
            continue
        expected = round(value * 1000) if key in ("created_at", "updated_at") and isinstance(value, (int, float)) else value
        bad[f"field {key}"] += items.get(_FIELD.get(key, key), _MISSING) != expected
    bad["field id"] += items.get("id") != view.session_id
    bad["document"] += record.items("document") != view.old.documents
    for table, rows in view.old.runs.items():
        kept = record.items(f"run.{table}")
        bad[f"rows of {table}"] += len(kept) != len(rows)
        bad[f"rows of {table}"] += sum(kept.get(run_key(table, row)) != row for row in rows)
    for name, log in view.old.functions.items():
        bad["durable function"] += record.items(space_of(name)) != steps_as_items(**log)
    _journals(view, record, bad)
    _shortened(view, record, bad)


def _journals(view: OldView, record: Record, bad: Counter[str]) -> None:
    turns = record.items("run.turns")
    prompts = record.items("prompt")
    for execution, journal in view.old.journals.items():
        kept = turns.get(execution) or {}
        snapshot = dict(kept.get("snapshot") or {})
        for name in ("system_prompt", "tools"):
            if snapshot.get(name) in prompts:
                snapshot[name] = prompts[snapshot[name]]
        bad["settings of a turn"] += snapshot != journal.snapshot or (kept.get("turn") or {}) != journal.turn
        bad["message during a turn"] += (kept.get("steers") or []) != journal.steers
        node = record.node(str(journal.turn.get("assistant_message_id")), bodies=False)
        found = [part.attrs for part in record.parts(node.id) if part.type == "round"] if node is not None else []
        told = {about.get("action_id"): about for about in (*found, *kept.get("others", ()))}
        for response in journal.responses:
            about = told.get(response.action_id)
            bad["response of a turn"] += about is None or any(
                about.get(key) != value for key, value in response.facts.items() if value not in (None, [], {}))


def _shortened(view: OldView, record: Record, bad: Counter[str]) -> None:
    for id, states in views_of(view).items():
        kept = [json.loads(part.text or "[]") for part in record.parts(id) if part.type == "view"]
        numbers = {row.id: row.n for row in record.structure()}
        bad["shortened result"] += not kept or {n: (state, stub) for n, state, stub in kept[0]} != {
            numbers[call]: state for call, state in states.items()}


def _summaries(view: OldView, record: Record, ids: Mapping[int, str], bad: Counter[str]) -> None:
    kept = {node.id: node for n in record.read(lambda db: [n for n, in db.execute("SELECT n FROM node WHERE kind='summary'")])
            if (node := record.node(ids[n], bodies=False)) is not None}
    for id, node in view.nodes.items():
        covered = view.covered(node)
        if covered is None:
            bad["message became a summary"] += id in kept
            continue
        summary = kept.get(id)
        if summary is None:
            bad["summary lost"] += 1
            continue
        bad["range of a summary"] += [ids[n] for n in _covers(record, summary)] != covered


def _covers(record: Record, summary: Stored) -> list[int]:
    """The numbers of the messages a summary stands for."""
    first, last = summary.attrs.get("first"), summary.attrs.get("last")
    return [] if first is None or last is None else record.read(lambda db: reading.covers(db, first, last))


# What people and models get


def views(view: OldView, record: Record) -> Counter[str]:
    bad: Counter[str] = Counter()
    branches = record.items("branch")
    shown = record.item("field", "branch")
    bad["branch"] += branches != branches_of(view, {row.id: row.n for row in record.structure()})
    head = _head_of(record, branches.get(shown))
    bad["head"] += head != view.head
    at_heads = {_head_of(record, branch): (key, branch) for key, branch in branches.items()}
    tips = view.tips()
    requests = _Requests(view, record, bad)
    for tip in tips:
        found = branches.get(tip.key) and (tip.key, branches[tip.key]) or at_heads.get(tip.head)
        if found is None or _head_of(record, found[1]) != tip.head:
            bad["branch"] += 1
            continue
        key, branch = found
        bad["what is known of a branch"] += any(
            branch.get(name) != value for name, value in tip.record.items() if value is not None) or any(
            branch.get("config", {}).get(name) != value for name, value in (tip.ref.get("config") or {}).items() if value is not None)
        _screen(view, record, key, tip.head, bad)
        requests.compare(key, tip.head)
    if view.head is not None and view.head not in {tip.head for tip in tips}:
        _screen(view, record, shown, view.head, bad)
        requests.compare(shown, view.head)
    merged = set(record.item("field", "merged_heads") or ())
    bad["merged branch"] += merged != view.merged
    return +bad


def _head_of(record: Record, branch: Any) -> str | None:
    number = (branch or {}).get("head")
    node = None if number is None else record.read(lambda db: reading.node_by_n(db, number))
    return None if node is None else node.id


def _screen(view: OldView, record: Record, at: str, head: str, bad: Counter[str]) -> None:
    """The messages of a branch, and its last screen as the chat draws it."""
    chain = view.chain(head)
    bad["messages of a branch"] += [node.id for node in record.chain(at, to_summary=False)] != chain
    screen = record.screen(at, _SCREEN)
    bad["screen"] += [message.node.id for message in screen] != chain[len(chain) - len(screen):] or bool(chain) and not screen
    for message in screen:
        if message.node.id not in view.nodes:
            continue
        old = view.nodes[message.node.id]
        drawn = [part for part in message.parts if part.type not in ("file", "view", "round")]
        blocks = blocks_of(old)[0]
        if not blocks:
            if not message.parts or message.parts[0].idx:
                continue    # the screen begins behind its text
            bad["screen"] += "".join(part.text or "" for part in drawn) != (old.get("output") or "") and OUTPUT not in (
                record.node(old["id"]) or message.node).bodies
            continue
        for block, part in zip(reversed(blocks), reversed(drawn)):
            if block.get("type") == "tool":
                bad["screen"] += part.node is None or part.node.attrs.get("tool_call_id") != block.get("tool_call_id") or (
                    part.node.id in view.nodes and part.node.status != state_of(view.nodes[part.node.id]))
            elif block.get("type") != "steering":
                bad["screen"] += part.text != block.get("text")


class _Requests:
    """The next request of each branch, from both sides. A piece two branches share is rendered once."""

    def __init__(self, view: OldView, record: Record, bad: Counter[str]) -> None:
        from openprogram.state.store.session.nodes import Graph

        self.record, self.bad = record, bad
        self.old, self.new = Graph(), Graph()
        self.old.nodes = {id: _old_call(node) for id, node in view.nodes.items()}
        self.new.nodes = {}
        numbers: dict[int, str] = {}
        for node in record.read(lambda db: [reading.node_of(row) for row in db.execute(f"SELECT {reading.NODE} FROM node ORDER BY n")]):
            numbers[node.n] = node.id
            if not (node.attrs.get("form") or {}).get("announced"):
                self.new.nodes[node.id] = _new_call(record, node, numbers)
        self.hidden = {row.id for row in record.structure() if row.hidden is not None}
        self.old.retracted, self.new.retracted = view.hidden, self.hidden    # type: ignore[attr-defined]
        # The order of the log and the numbers differ where a message was put before an earlier one.
        place = {id: at for at, id in enumerate(self.new.nodes)}
        for id, call in self.old.nodes.items():
            call.seq = place.get(id, -1)
        self.old.nodes = dict(sorted(self.old.nodes.items(), key=lambda pair: pair[1].seq))
        self._done: set[tuple[Any, ...]] = set()

    def compare(self, at: str, head: str) -> None:
        from openprogram.runtime.context.session_dag.render import latest_media_id
        from openprogram.state.store.session.reading.visibility import render_context

        wanted = [id for id in render_context(self.old, head_id=head) if id not in self.old.retracted]   # type: ignore[attr-defined]
        found = [id for id in render_context(self.new, head_id=_head_of(self.record, self.record.item("branch", at)))
                 if id not in self.hidden]
        if wanted != found:
            self.bad["messages of a request"] += 1
            return
        self._summary_in_effect(at, found)
        media = latest_media_id(self.old, wanted)
        self.bad["pictures of a request"] += media != latest_media_id(self.new, found)
        model = self._model(wanted)
        for piece in self._pieces(wanted):
            key = (piece[0], piece[-1], len(piece), media if media in piece else None, model)
            if key in self._done:
                continue
            self._done.add(key)
            self._render(piece, media, model)

    def _summary_in_effect(self, at: str, ids: list[str]) -> None:
        """The record's own reader takes the same messages and the same summary."""
        chain = [message.node.id for message in self.record.request(at)] if len(ids) < _PIECE else [
            node.id for node in self.record.chain(at)]
        beside = {id for id in ids if self.new.nodes[id].caller not in ("", "ROOT")}    # calls, which come with their reply
        self.bad["messages of a request"] += [id for id in chain if id not in beside] != [id for id in ids if id not in beside]

    def _model(self, ids: Iterable[str]) -> tuple[str, str, str] | None:
        """The model that answered last: a request to it carries its own reasoning back."""
        from openprogram.runtime.context.session_dag.render import _reply_identity

        for id in reversed(list(ids)):
            if self.old.nodes[id].is_llm() and (model := _reply_identity(self.old.nodes[id])) is not None:
                return model
        return None

    def _pieces(self, ids: list[str]) -> Iterator[list[str]]:
        piece: list[str] = []
        for id in ids:
            if len(piece) >= _PIECE and self.old.nodes[id].is_user():
                yield piece
                piece = []
            piece.append(id)
        if piece:
            yield piece

    def _render(self, piece: list[str], media: str | None, model: tuple[str, str, str] | None) -> None:
        from openprogram.runtime.context.session_dag.render import render_dag_messages

        reasoning = None if model is None else SimpleNamespace(api=model[0], provider=model[1], id=model[2])
        bare = {id: self.new.nodes[id] for id in piece}
        self._fill(piece)
        try:
            sent, now = (render_dag_messages(graph, piece, reasoning_for=reasoning, latest_media=media)
                         for graph in (self.old, self.new))
            self.bad["request"] += sent != now
        finally:
            self.new.nodes.update(bare)     # their texts are not kept

    def _fill(self, piece: list[str]) -> None:
        def read(db: Any) -> list[tuple[Any, dict[int, Any], list[Part]]]:
            found = []
            for id in piece:
                node = reading.node_by_id(db, id)
                assert node is not None
                found.append((node, reading.bodies(db, self.record.files, node.n), [] if node.role == "code" else reading.parts(
                    db, self.record.files, node, with_bodies=True)))
            return found
        for node, bodies, parts in self.record.read(read, long=True):
            node.bodies = bodies
            self.new.nodes[node.id] = _whole_call(self.new.nodes[node.id], Message(node, parts))


def _old_call(node: Node) -> Any:
    from openprogram.state.store.session.nodes import Call

    return Call(id=node["id"], created_at=round((node.get("created_at") or 0) * 1000) / 1000, seq=node.get("seq", -1),
                role=node.get("role") or "", name=node.get("name") or "", input=node.get("input"), output=node.get("output"),
                caller=node.get("caller") or "", predecessor=node.get("predecessor"), reads=[], metadata=facts(node))


def _new_call(record: Record, node: Stored, ids: Mapping[int, str]) -> Any:
    """A node of the record in the words of the product, without its texts."""
    from openprogram.state.store.session.nodes import Call

    form = node.attrs.get("form") or {}
    about = {key: value for key, value in node.attrs.items() if key not in ("form", "first", "last")}
    if "status" not in about and node.status != "done":
        about["status"] = node.status
    if node.kind == "summary" and node.attrs.get("last") is not None:
        about["covers_ids"] = [ids[n] for n in _covers(record, node)]
    to = form.get("to") or {}
    return Call(id=node.id, created_at=node.created / 1000, seq=len(ids), role=form.get("role", node.role), name=node.name or "",
                input=None, output=None, caller=to.get("caller") or ids.get(node.caller or 0, ""),
                predecessor=to.get("predecessor") or ids.get(node.predecessor or 0), reads=[], metadata=about)


def _whole_call(bare: Any, message: Message) -> Any:
    from dataclasses import replace

    node, form = message.node, message.node.attrs.get("form") or {}
    about = dict(bare.metadata)
    if node.role == "code":
        if "seen" in form:
            held = {"name": form.get("seen_name"), "input": node.bodies.get(SEEN_INPUT), "result": node.bodies.get(SEEN_OUTPUT)}
            about["model_call"] = {key: held[key] for key in form["seen"]}
        return replace(bare, input=node.bodies.get(INPUT), output=node.bodies.get(OUTPUT), metadata=about)
    if "plain" not in form:
        about["extra"] = {**(about.get("extra") or {}), "blocks": _as_blocks(message.parts)}
    return replace(bare, input=node.bodies.get(INPUT), output=_text_of(message), metadata=about)


def _as_blocks(parts: Iterable[Part]) -> list[dict[str, Any]]:
    parts = [part for part in parts if part.type not in ("file", "view")]
    starts = any(part.type == "round" for part in parts)
    blocks: list[dict[str, Any]] = []
    for part in parts:
        if part.type == "round":
            starts = True
            continue
        if part.type == "call" and part.node is not None:
            call = part.node
            block = {"type": "tool", "tool": (call.attrs.get("form") or {}).get("seen_name") or call.name,
                     "tool_call_id": call.attrs.get("tool_call_id"), "input": call.seen_input, "result": call.seen_output,
                     "is_error": bool(call.attrs.get("is_error")), **part.attrs}
        elif part.type in ("steer", "x.steering"):
            named = {"message_id": part.node.id} if part.node is not None else {}
            block = {"type": "steering", **named, "text": part.text, **part.attrs}
        else:
            block = {"type": part.type, "text": part.text, **part.attrs}
        if starts and part.type not in ("steer", "x.steering"):
            block["round_start"], starts = True, False
        blocks.append(block)
    return blocks


__all__ = ["differences", "fields", "views"]
