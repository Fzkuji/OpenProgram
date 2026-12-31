"""Memory tools — reading and correcting the Markdown memory workspace.

Memory is written in the background, so there is no tool here for
"save this". What the agent needs mid-conversation is to look things up,
and occasionally to fix something it can see is wrong or to record a
fact the user asked it to remember right now. Three tools cover that:
``memory_search`` finds, ``memory_get`` reads, ``memory_update`` edits.

Everything is a file: ``topics/**/*.md`` is the editable semantic
memory and ``timeline/`` a derived view rebuilt after every write. A
footnote cites the chat message a fact came from as
``/s/<session>#<message>``; the chat history is the evidence, and
``memory_get`` on such a link reads the conversation around it.

In a project with project Memory on, every read spans the project's
workspace and the personal one, and paths name their layer
(``project:topics/api.md``, ``personal:topics/me.md``).
"""

from __future__ import annotations

import json
import re
from contextlib import closing, contextmanager
from typing import Any

from openprogram.runtime.permissions.authority import authority_from_message, turn_origin
from openprogram.state.authority import normalize_authority
from openprogram.state.memory import chat_references, store
from openprogram.state.memory.management import MemoryWorkspace
from openprogram.state.memory.management.config import load_memory_config
from openprogram.state.memory.management.transaction import TransactionError
from openprogram.state.memory.backend import sanitize_context
from openprogram.state.memory.tool_names import GET_NAME, SEARCH_NAME, UPDATE_NAME

MAX_SNIPPETS = 8


def _root():
    return store.ensure()


def _memory():
    """The layers this conversation reads, as one memory."""
    from openprogram.state.memory.project_layer import read_layers

    return read_layers(personal=_root())


def _fail(exc: TransactionError) -> str:
    error = {"code": exc.code, "message": exc.message, "path": exc.path}
    if exc.details:
        error["details"] = exc.details
    return json.dumps({"ok": False, "error": error}, ensure_ascii=False)


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _turn() -> tuple[str, str]:
    """(session id, message id) of the message that asked for this turn.

    The call runs under the assistant reply's id; the request it answers
    is the reply's predecessor, and that is what memory cites and whose
    authority decides what the edit may do.
    """
    from openprogram.runtime.execution.run_control import get_current_session_id
    from openprogram.state.store import _current_turn_id

    session_id = get_current_session_id() or ""
    return session_id, turn_origin(session_id, _current_turn_id.get() or "")[0]


# -- search ----------------------------------------------------------------

SEARCH_DESC = (
    "Search memory paragraphs with file paths, anchors, and cited chat messages. "
    "Set `exact` for literal line match; optionally filter by `layer` or `path_prefix`."
)
SEARCH_SPEC: dict[str, Any] = {
    "name": SEARCH_NAME,
    "description": SEARCH_DESC,
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query"},
            "exact": {
                "type": "boolean",
                "description": "Literal match instead of ranking",
            },
            "top_k": {"type": "integer", "description": "Max results (<=10)"},
            "path_prefix": {
                "type": "string",
                "description": "Subtree prefix, e.g. topics/people/",
            },
            "layer": {
                "type": "string",
                "enum": ["project", "personal"],
                "description": "Optional layer filter",
            },
        },
        "required": ["query"],
    },
}


#: What a hit that cites nothing says about where it came from, so a model
#: can weigh a person's own note above another tool's file.
SOURCE_LINES = {
    "outside": "source: outside file",
    "person": "source: added by person",
}


def _qualify_prefix(memory: Any, prefix: str | None, layer: str | None) -> tuple[str | None, str | None]:
    """Combine optional ``layer`` and ``path_prefix``; return ``(effective_prefix, notice)``."""
    raw_layer = (layer or "").strip().lower()
    raw_prefix = (prefix or "").strip()
    if not raw_layer:
        return raw_prefix or None, None
    if raw_layer not in ("project", "personal"):
        raise TransactionError("INVALID_ARGUMENT", f"layer must be 'project' or 'personal', got {raw_layer!r}")
    if memory.single:
        if raw_layer == "project" and getattr(memory.default, "name", "") != "project":
            return None, "No project memory exists for this conversation yet."
        return raw_prefix or None, None
    # Strip any duplicate prefix before applying the requested layer.
    if raw_prefix.startswith(("project:", "personal:")):
        raw_prefix = raw_prefix.split(":", 1)[1]
    return f"{raw_layer}:{raw_prefix}", None


def memory_search(
    query: str | None = None,
    exact: bool = False,
    top_k: int = MAX_SNIPPETS,
    path_prefix: str | None = None,
    layer: str | None = None,
    **_: Any,
) -> str:
    if not (query or "").strip():
        return "memory_search needs a query."
    try:
        config = load_memory_config()
        memory = _memory()
        effective_prefix, notice = _qualify_prefix(memory, path_prefix, layer)
        if notice is not None:
            return notice
        # Agent recall mode runs no ranking; the literal match still works.
        if exact or config.retrieval_method == "agent":
            return _grep(query, effective_prefix or "", memory=memory)
        found = memory.search(
            query, top_k=int(top_k or MAX_SNIPPETS),
            path_prefix=effective_prefix or None,
            method=config.retrieval_method,
        )
    except TransactionError as exc:
        return _fail(exc)
    results = found.get("results", [])
    if not results:
        return f"No memory matches {query!r}."
    lines = []
    for hit in results:
        where = str(hit.get("path") or "?")
        block = hit.get("event_id")
        cites = [
            chat_references.link(ref) for ref in hit.get("refs") or []
            if chat_references.split(ref) is not None
        ]
        origin = SOURCE_LINES.get(str(hit.get("origin") or ""))
        lines.append(
            f"--- {where}{f'#^{block}' if block else ''}"
            + (f"\ncites: {', '.join(cites)}" if cites else "")
            + (f"\n{origin}" if origin else "")
            + f"\n{sanitize_context(str(hit.get('content') or ''))}"
        )
    return "\n\n".join(lines)


def _grep(query: str, prefix: str, *, memory: Any = None) -> str:
    found = (memory or _memory()).grep(query, prefix=prefix)
    matches = found.get("matches", [])
    if not matches:
        return f"No line in memory contains {query!r}."
    lines = [
        f"{m.get('path')}:{m.get('line')}: "
        f"{sanitize_context(m.get('text', '').strip())}"
        for m in matches
    ]
    if found.get("truncated"):
        lines.append("… more matches; narrow with `path_prefix`.")
    return "\n".join(lines)


# -- read ------------------------------------------------------------------

GET_DESC = (
    "Read memory: omit `path` for workspace overview & writer health; pass a "
    "Topic `path` (+ optional `heading` or `block_id`) to read notes; pass "
    "`/s/<session>#<message>` to read cited chat turns."
)
GET_SPEC: dict[str, Any] = {
    "name": GET_NAME,
    "description": GET_DESC,
    "parameters": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "topics/<path>, [layer:]topics/<path>#^<id>, or /s/<session>#<message>",
            },
            "heading": {"type": "string"},
            "block_id": {"type": "string", "description": "Block ID without ^"},
        },
        "required": [],
    },
}


_BLOCK_ANCHOR_RE = re.compile(r"\s\^([A-Za-z0-9~_-]+)\s*$", re.MULTILINE)
_OVERVIEW_MAX_FILES = 30
_MAX_RECORDED_CITATIONS = 20


def _record_explicit_read(memory: Any, target: str, block_id: str | None, content: str) -> None:
    """Wire explicit ``memory_get`` Topic reads into ``recall_usage.record_citations``."""
    try:
        from openprogram.state.memory.runtime import recall_usage

        layer, within = memory.split(target)
        clean_within = within.lstrip("/")
        if not clean_within.startswith("topics/"):
            return
        ids: list[str] = []
        if block_id:
            ids.append(block_id.lstrip("^"))
        else:
            for match in _BLOCK_ANCHOR_RE.finditer(content or ""):
                bid = match.group(1)
                if bid and bid not in ids:
                    ids.append(bid)
                if len(ids) >= _MAX_RECORDED_CITATIONS:
                    break
        if ids:
            recall_usage.record_citations(
                layer.root,
                ids,
                topic_by_block={bid: clean_within for bid in ids},
            )
    except Exception:  # noqa: BLE001 - telemetry never fails memory_get
        return


def memory_get(
    path: str | None = None,
    heading: str | None = None,
    block_id: str | None = None,
    **_: Any,
) -> str:
    target = (path or "").strip()
    try:
        if not target and not block_id:
            return _overview()
        if not target and block_id:
            target = _derived_path(block_id) or ""
        if not target:
            return _overview()
        cited = chat_references.from_target(target)
        if cited is not None:
            return _cited_chat(cited)
        if "#^" in target and not (heading or block_id):
            # A recall label or Topic link: ``[layer:]topics/<path>#^<id>``.
            target, _, block_id = target.partition("#^")
        memory = _memory()
        found = memory.read_file(
            target, heading=heading or None, block_id=(block_id or None),
        )
    except TransactionError as exc:
        return _fail(exc)
    content = found.get("content", "")
    _record_explicit_read(memory, target, block_id, content)
    return sanitize_context(content) or "(empty)"


def _derived_path(block_id: str) -> str | None:
    """The file a derived paragraph ID was read from, found by the path
    key inside the ID, in whichever memory layer holds it."""
    from openprogram.state.memory.markdown.parser import file_for_derived_id

    memory = _memory()
    for layer in getattr(memory, "layers", None) or [memory.default]:
        found = file_for_derived_id(layer.root / "topics", block_id.lstrip("^"))
        if found is not None:
            relative = found.relative_to(layer.root).as_posix()
            return relative if memory.single else memory.qualify(layer, relative)
    return None


def _cited_chat(ref: str) -> str:
    """The cited message in its conversation, if this turn may read it."""
    session_id, _message_id = chat_references.split(ref)
    current, turn_id = _turn()
    authority = normalize_authority(authority_from_message(current, turn_id))
    # Another conversation is the owner's to read, like read_conversation.
    if session_id != current and authority.get("authority_tier") != "owner":
        from openprogram.runtime.permissions import refusal
        raise refusal.memory_access(f'memory_get "{ref}"')
    excerpt = chat_references.ChatLookup().excerpt(ref)
    return sanitize_context(chat_references.render_excerpt(excerpt))


def _overview() -> str:
    memory = _memory()
    listing = memory.list_files(prefix="topics/", include_derived=False, limit=_OVERVIEW_MAX_FILES)
    files = listing.get("files", [])
    total_topics = int(listing.get("total", len(files)) or 0)
    try:
        status = memory.status()
    except Exception:  # noqa: BLE001 - the listing is still worth returning
        status = {}
    lines = []
    if isinstance(status.get("layers"), dict):
        lines.append(
            "layers: " + ", ".join(status["layers"])
            + f"; writes go to {status.get('default_layer')}"
        )
        layer_parts = [
            f"{lname} ({ldata.get('topic_files', 0)} topics, {ldata.get('blocks', 0)} blocks)"
            for lname, ldata in status["layers"].items()
            if isinstance(ldata, dict) and "topic_files" in ldata
        ]
        if layer_parts:
            lines.append("summary: " + ", ".join(layer_parts))
        for lname, ldata in status["layers"].items():
            w = (ldata or {}).get("writer") if isinstance(ldata, dict) else None
            if w and (w.get("last_outcome") == "failure" or w.get("paused")):
                lines.append(f"writer[{lname}]: " + json.dumps(w, ensure_ascii=False))
    else:
        if "topic_files" in status:
            lines.append(
                f"summary: {status.get('topic_files', 0)} topic file(s), "
                f"{status.get('blocks', 0)} block(s), "
                f"core={'yes' if status.get('core_exists') else 'no'}"
            )
        writer = status.get("writer") or {}
        if writer:
            lines.append("writer: " + json.dumps(writer, ensure_ascii=False))

    if not files and total_topics == 0:
        lines.append(
            "Memory is empty. It fills in on its own as you talk — "
            "or use `memory_update(remember=...)` when the user asks you to remember something now."
        )
        return "\n".join(lines)

    # Summarize folders when there are many files so the overview stays compact.
    folder_counts: dict[str, int] = {}
    for entry in files:
        raw_path = str(entry.get("path") or "")
        bare = raw_path.split(":", 1)[1] if raw_path.startswith(("project:", "personal:")) else raw_path
        rel = bare.removeprefix("topics/")
        group = rel.split("/", 1)[0] if "/" in rel else "(root)"
        folder_counts[group] = folder_counts.get(group, 0) + 1

    if total_topics > len(files):
        lines.append(f"{total_topics} topic file(s) total (showing first {len(files)}):")
    else:
        lines.append(f"{len(files)} topic file(s):")
    if len(folder_counts) > 1:
        groups = ", ".join(f"{name}/ ({cnt})" if name != "(root)" else f"root ({cnt})"
                           for name, cnt in sorted(folder_counts.items())[:12])
        lines.append(f"folders: {groups}")
    lines.append("")
    lines += [f"  {f.get('path')}" for f in files]
    if listing.get("truncated") or total_topics > len(files):
        lines.append(
            f"  … {total_topics - len(files)} more topic file(s) omitted; "
            "use `memory_search(query=..., path_prefix=...)` to locate specific notes."
        )
    return "\n".join(lines)


# -- update ----------------------------------------------------------------

_KIND_TOPICS = {
    "core": "topics/core.md",
    "profile": "topics/profile.md",
    "preference": "topics/preferences.md",
    "rule": "topics/rules.md",
    "reference": "topics/references.md",
    "fact": "topics/facts.md",
    "procedure": "topics/procedures.md",
    "episode": "topics/episodes.md",
}

UPDATE_DESC = (
    "Save, edit, or delete memory records when asked now (otherwise written in background). "
    "Quick save: `remember` (+ optional `kind`/`topic_path`, `layer`, `time`). "
    "Quick delete: `forget_id`. Batch edits: `memory_changes`. "
    "Omit `sources` to cite the current message."
)
UPDATE_SPEC: dict[str, Any] = {
    "name": UPDATE_NAME,
    "description": UPDATE_DESC,
    "parameters": {
        "type": "object",
        "properties": {
            "remember": {
                "type": "string",
                "description": "Concise paragraph to remember now (shorthand).",
            },
            "content": {
                "type": "string",
                "description": "Alias for `remember`.",
            },
            "kind": {
                "type": "string",
                "enum": list(_KIND_TOPICS),
                "description": "Category for shorthand `remember`.",
            },
            "topic_path": {
                "type": "string",
                "description": "Target file, e.g. topics/preferences.md or topics/core.md.",
            },
            "headings": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Heading chain for shorthand `remember`.",
            },
            "time": {
                "type": "string",
                "description": "YYYY, YYYY-MM, YYYY-MM-DD, or undated.",
            },
            "forget_id": {
                "type": "string",
                "description": "Delete one record by memory_id or [layer:]topics/<path>#^<id>.",
            },
            "memory_changes": {
                "type": "array",
                "description": "Atomic batch of record changes.",
                "items": {
                    "type": "object",
                    "properties": {
                        "op": {
                            "type": "string",
                            "enum": [
                                "create_record",
                                "update_record",
                                "delete_record",
                                "move_records",
                            ],
                        },
                        "memory_id": {"type": "string"},
                        "memory_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "destination": {
                            "type": "object",
                            "properties": {
                                "topic_path": {"type": "string"},
                                "headings": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "position": {
                                    "type": "string",
                                    "enum": ["start", "end", "before", "after"],
                                },
                                "anchor_memory_id": {"type": "string"},
                            },
                            "required": ["topic_path", "headings", "position"],
                            "additionalProperties": False,
                        },
                        "content": {"type": "string"},
                        "time": {
                            "type": "string",
                            "description": "YYYY, YYYY-MM, YYYY-MM-DD, or undated",
                        },
                        "sources": {
                            "type": "array",
                            "description": "Cited chat messages; omit to cite current user message.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "source": {
                                        "type": "string",
                                        "description": "/s/<session>#<message>, or current.",
                                    },
                                    "label": {
                                        "type": "string",
                                        "description": (
                                            "Context-specific plain keyword: Chinese at most "
                                            "8 visible characters or English at most 6 words; "
                                            "no ID, speaker, date, URL, or Markdown."
                                        ),
                                    },
                                },
                                "required": ["source", "label"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["op"],
                    "additionalProperties": False,
                },
            },
            "commit_message": {"type": "string"},
            "layer": {
                "type": "string",
                "enum": ["project", "personal"],
                "description": "Target layer ('personal' or 'project'; omit for default).",
            },
            "scope": {
                "type": "string",
                "enum": ["project", "personal"],
                "description": "Alias for `layer`.",
            },
        },
        "required": [],
    },
}


def _normalize_topic_path(raw: str | None, kind: str | None) -> str:
    cleaned = (raw or "").strip().lstrip("/")
    if cleaned.startswith(("project:", "personal:")):
        cleaned = cleaned.split(":", 1)[1].lstrip("/")
    if not cleaned:
        k = (kind or "").strip().lower()
        if k and k not in _KIND_TOPICS:
            raise TransactionError(
                "INVALID_ARGUMENT",
                f"kind must be one of {', '.join(_KIND_TOPICS)}, got {kind!r}",
            )
        return _KIND_TOPICS.get(k, "topics/notes.md")
    if not cleaned.startswith("topics/"):
        cleaned = f"topics/{cleaned}"
    if not cleaned.endswith(".md"):
        cleaned = f"{cleaned}.md"
    return cleaned


def _normalize_memory_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fill safe ergonomic defaults (`time`, `destination.headings/position`, `topics/` prefix)."""
    out: list[dict[str, Any]] = []
    for raw in changes:
        if not isinstance(raw, dict):
            out.append(raw)
            continue
        item = dict(raw)
        op = item.get("op")
        if op in ("create_record", "create", "update_record", "update") and "time" not in item:
            item["time"] = "undated"
        if op == "create_record" and isinstance(item.get("destination"), dict):
            dest = dict(item["destination"])
            if isinstance(dest.get("topic_path"), str) and dest["topic_path"].strip():
                dest["topic_path"] = _normalize_topic_path(dest["topic_path"], None)
            dest.setdefault("headings", [])
            dest.setdefault("position", "end")
            item["destination"] = dest
        out.append(item)
    return out


def _coerce_shorthand_changes(
    *,
    memory_changes: list[dict[str, Any]] | None,
    remember: str | None,
    content: str | None,
    kind: str | None,
    topic_path: str | None,
    headings: list[str] | None,
    time: str | None,
    forget_id: str | None,
    layer: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Translate shorthand ``remember``/``content``/``forget_id`` into ``memory_changes``."""
    if memory_changes:
        return _normalize_memory_changes(memory_changes), layer
    text = (remember if remember is not None else content)
    if forget_id and str(forget_id).strip():
        raw_id = str(forget_id).strip()
        inferred_layer = layer
        if raw_id.startswith("project:"):
            inferred_layer = inferred_layer or "project"
            raw_id = raw_id[len("project:"):]
        elif raw_id.startswith("personal:"):
            inferred_layer = inferred_layer or "personal"
            raw_id = raw_id[len("personal:"):]
        if "#^" in raw_id:
            raw_id = raw_id.rpartition("#^")[2]
        raw_id = raw_id.lstrip("^").strip()
        if not raw_id:
            raise TransactionError("INVALID_ARGUMENT", "forget_id is empty")
        return [{"op": "delete_record", "memory_id": raw_id}], inferred_layer
    if text is not None and str(text).strip():
        # Infer layer prefix if topic_path explicitly included one.
        inferred_layer = layer
        raw_tp = (topic_path or "").strip()
        if raw_tp.startswith("project:"):
            inferred_layer = inferred_layer or "project"
        elif raw_tp.startswith("personal:"):
            inferred_layer = inferred_layer or "personal"
        # Personal-oriented kinds default to personal unless caller explicitly asked for project.
        if not inferred_layer and (kind or "").strip().lower() in ("profile", "preference"):
            inferred_layer = "personal"
        dest_path = _normalize_topic_path(raw_tp or None, kind)
        clean_headings = [str(h).strip() for h in (headings or []) if str(h).strip()]
        return [{
            "op": "create_record",
            "content": " ".join(str(text).split()),
            "time": (time or "undated").strip() or "undated",
            "destination": {
                "topic_path": dest_path,
                "headings": clean_headings,
                "position": "end",
            },
        }], inferred_layer
    raise TransactionError(
        "INVALID_ARGUMENT",
        "pass `remember` (shorthand), `forget_id`, or `memory_changes`",
    )


def memory_update(
    memory_changes: list[dict[str, Any]] | None = None,
    commit_message: str | None = None,
    layer: str | None = None,
    remember: str | None = None,
    content: str | None = None,
    kind: str | None = None,
    topic_path: str | None = None,
    headings: list[str] | None = None,
    time: str | None = None,
    forget_id: str | None = None,
    scope: str | None = None,
    **_: Any,
) -> str:
    try:
        effective_layer = (layer or scope or "").strip().lower() or None
        changes, effective_layer = _coerce_shorthand_changes(
            memory_changes=memory_changes,
            remember=remember,
            content=content,
            kind=kind,
            topic_path=topic_path,
            headings=headings,
            time=time,
            forget_id=forget_id,
            layer=effective_layer,
        )
        session_id, turn_id = _turn()
        authority = normalize_authority(authority_from_message(
            session_id, turn_id,
        ))
        owner = authority.get("authority_tier") == "owner"
        current_ref = (
            chat_references.ref(session_id, turn_id) if session_id and turn_id else None
        )
        from openprogram.state.memory.project_layer import (
            PERSONAL, PROJECT, first_write_root, project_root,
        )
        from openprogram.state.memory.retrieval.layers import Layer

        memory = _memory()
        if effective_layer == PERSONAL:
            # Explicit personal layer ALWAYS targets personal memory, even if project memory is empty.
            target = memory.resolve(PERSONAL) if not memory.single else memory.default
        elif effective_layer == PROJECT:
            if not memory.single:
                target = memory.resolve(PROJECT)
            else:
                # Project may be registered and empty (not yet in read_layers): allow its first write.
                proot = first_write_root(session_id or None) or project_root(session_id or None)
                if proot is None:
                    raise TransactionError(
                        "INVALID_ARGUMENT",
                        "this conversation has no project memory",
                    )
                target = Layer(PROJECT, proot)
        elif effective_layer is not None:
            raise TransactionError("INVALID_ARGUMENT", f"no such layer: {effective_layer}")
        else:
            target = memory.default
            # A project whose memory is still empty is not read yet, but an
            # unqualified new record goes there, as the background writer's do.
            # Edits of what exists stay with the personal memory that holds it.
            if memory.single and _creates_only(changes):
                first = first_write_root(session_id or None)
                if first is not None:
                    target = Layer(PROJECT, first)
        # The workspace stages a copy of memory under the temp directory;
        # dropped without closing, one copy is left behind per call.
        with (
            _project_layer(target.root)
            if target.name == PROJECT else _no_layer()
        ), closing(MemoryWorkspace(
            target.root, config=load_memory_config(),
        )) as space:
            result = space.update(
                memory_changes=changes,
                # History names the conversation the edit came from.
                commit_message=(
                    f"memory: {(commit_message or 'update').strip()}"
                    + (f" (chat {session_id})" if session_id else " (chat)")
                ),
                current_ref=current_ref,
                # The owner may cite any conversation; anyone else only
                # the one they are in.
                allowed_refs=None if owner else _session_refs(session_id),
                # Only an explicitly persisted owner turn may rewrite or
                # delete existing memory. Missing context fails closed.
                append_only=not owner,
            )
    except TransactionError as exc:
        return _fail(exc)
    return _dump({
        "ok": True,
        **(
            {} if memory.single and target.name != PROJECT and effective_layer != PERSONAL
            else {"layer": target.name}
        ),
        "revision": result.revision,
        "block_ids": result.block_ids,
        "evidence_ids": result.evidence_ids,
        "changed_files": result.changed_files,
        "memory_committed": result.memory_committed,
        "git_committed": result.git_committed,
        "git_commit": result.git_commit,
    })


def _session_refs(session_id: str) -> set[str]:
    if not session_id:
        return set()
    from openprogram.runtime.context.session_database import default_db

    return {
        chat_references.ref(session_id, str(row["id"]))
        for row in default_db().get_messages(session_id) or []
        if row.get("id")
    }


def _creates_only(memory_changes: list[dict[str, Any]]) -> bool:
    """Whether the changes only add records, anchored to nothing existing."""
    return all(
        isinstance(change, dict)
        and change.get("op") == "create_record"
        and not (change.get("destination") or {}).get("anchor_memory_id")
        for change in memory_changes
    )


@contextmanager
def _no_layer():
    yield


@contextmanager
def _project_layer(root):
    """Select the project workspace, creating it on its first edit as the
    background writer does."""
    from openprogram.state.memory.project_layer import use

    with use(root, write=True):
        store.ensure()
        yield


__all__ = [
    "SEARCH_SPEC", "memory_search",
    "GET_SPEC", "memory_get",
    "UPDATE_SPEC", "memory_update",
]

# A registry filter is not an execution boundary: Python function calls and
# previously disclosed tool handles must observe the same policy.
from openprogram.state.memory.policy import guard_tool as _guard_memory_tool
for _memory_name, _memory_spec, _memory_write in (
    ('memory_search', SEARCH_SPEC, False),
    ('memory_get', GET_SPEC, False),
    ('memory_update', UPDATE_SPEC, True),
):
    _memory_spec['parameters']['properties']['space'] = {
        'type': 'string', 'enum': ['self', 'global'],
        'description': 'Omit for default space; pass only when the user names one.',
    }
    globals()[_memory_name] = _guard_memory_tool(globals()[_memory_name], write=_memory_write)
