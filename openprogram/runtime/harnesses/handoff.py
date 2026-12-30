"""Which harness thread a turn continues, and the turns that thread has not seen.

A harness thread holds only the turns it ran. When a conversation switches
engine (OpenProgram → Codex, Codex → OpenProgram → Codex) or branches, the
thread is told what it missed: a budgeted transcript of those turns, newest
kept (T3 Code's "portable handoff"). Each branch keeps its own thread and
the id of the last message that thread saw, in the conversation's
``harness_threads``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

#: The handoff transcript's size.
HANDOFF_BUDGET_CHARS = 24_000
#: Its size, tried in turn, where the whole message has to fit in one command line.
_SHORTER_HANDOFF_CHARS = (12_000, 6_000, 3_000)
#: One tool call's line in the transcript.
_TOOL_LINE_CHARS = 160
_SESSION_FIELD = "harness_threads"

# The turns running per agent session, which the app sync waits for (kept in state, which it reads).
from openprogram.state.store.session.external_import import followed  # noqa: E402
from openprogram.state.store.session.external_import.engine_turns import (  # noqa: E402,F401
    enter_running, leave_running, running,
)
from openprogram.state.store.session.external_import.thread_records import (  # noqa: E402,F401
    OWN_TURNS_KEPT as _OWN_TURNS_KEPT,
    left_threads as _left_threads,
    place_of as _place,
    sync_external_tip,
)


@dataclass
class ThreadPlan:
    """``resume`` the branch's thread, ``fork`` another branch's, or ``start`` a new one."""

    action: str
    thread_id: Optional[str] = None
    missed: list[dict] = field(default_factory=list)


def branch_key(req: Any) -> str:
    return str(getattr(req, "branch_id", None) or "main")


def _is_helper_root_message(message: Any, *, session_id: str = "") -> bool:
    """Whether ``message`` opened a same-session helper branch via ``agent()``.

    Cross-session ``send_message`` turns land with ``origin == "agent_delivery"``,
    and standalone sessions created via ``agent(new_session=True)`` start their
    own session root from another session with no predecessor; both continue
    the target conversation's branch rather than opening an isolated helper.
    """
    if not isinstance(message, dict) or not message.get("id"):
        return False
    if message.get("role") != "user":
        return False
    origin = message.get("origin") or message.get("message_origin")
    if origin == "agent_delivery":
        return False
    if message.get("spawn_branch_root"):
        return True
    if message.get("source") == "agent_spawn":
        from_session = str(message.get("spawned_from_session") or "")
        pred = message.get("predecessor")
        if from_session and session_id and from_session != session_id and pred in (None, "", "ROOT"):
            return False
        return True
    return False


def thread_key(req: Any, history: list[dict] | None) -> str:
    """Where the turn's harness thread is kept: its branch, or ``agent:<root_msg_id>``
    for a helper started beside its caller's branch via the ``agent`` tool."""
    # A new helper can inherit another helper's history. Its own root
    # identifies its thread. A later delivery uses the root in history.
    if (getattr(req, "advance_head", True) is False
            and getattr(req, "source", None) == "agent_spawn"
            and getattr(req, "message_origin", None) != "agent_delivery"
            and getattr(req, "user_msg_id", None)):
        return f"agent:{req.user_msg_id}"
    sid = str(getattr(req, "session_id", None) or "")
    spawned = [m for m in (history or []) if _is_helper_root_message(m, session_id=sid)]
    if spawned:
        return f"agent:{spawned[-1]['id']}"
    return branch_key(req)


def resolve_thread_key(db: Any, req: Any, history: list[dict] | None, records: Optional[dict] = None) -> str:
    """``thread_key`` for a turn, keeping CLI/API (omitted ``branch_id``) and Web/Desktop
    (``active_branch_id``) aligned on the same single-branch record instead of forking it."""
    key = thread_key(req, history)
    if key.startswith("agent:") or not isinstance(records, dict):
        return key
    try:
        session = db.get_session(req.session_id) or {}
    except Exception:  # noqa: BLE001 - fall back to default key
        return key
    active = session.get("active_branch_id")
    if not active:
        return key
    active = str(active)
    explicit = getattr(req, "branch_id", None)
    if not explicit:
        # Omitted branch_id: reuse active_branch_id when that branch already holds a record.
        return active if active in records else key
    # Explicit branch_id matching the sole active branch: reuse a non-shared ``main`` record
    # written by an earlier CLI/no-branch turn rather than forking the single branch.
    refs = session.get("branch_refs") or {}
    main_rec = records.get("main")
    if (key == active and key not in records and isinstance(main_rec, dict)
            and main_rec.get("thread_id") and not main_rec.get("shared")
            and not main_rec.get("handed_over") and not main_rec.get("compacted")
            and "main" not in refs and len(refs) <= 1):
        return "main"
    return key


def resolve_turn_key(
    db: Any,
    req: Any,
    provider: str,
    history: list[dict] | None,
    *,
    machine: Optional[str] = None,
) -> tuple[str, dict]:
    """Read ``provider`` thread records for ``req.session_id`` and resolve the canonical branch key.

    Used uniformly across all harness engines so CLI/API turns (omitted ``branch_id``) and
    Web/Desktop turns (explicit ``active_branch_id``) always target the same thread record and
    process pool key.
    """
    records = read_records(db, req.session_id, provider, machine)
    key = resolve_thread_key(db, req, history, records)
    return key, records


def resolve_turn_plan(
    db: Any,
    req: Any,
    provider: str,
    history: list[dict] | None,
    *,
    machine: Optional[str] = None,
    fresh: bool = False,
) -> tuple[str, dict, ThreadPlan]:
    """Resolve branch key, read records, and compute the :class:`ThreadPlan` for a harness turn."""
    hist = list(history or ())
    key, records = resolve_turn_key(db, req, provider, hist, machine=machine)
    if fresh:
        return key, records, ThreadPlan("start", missed=list(hist))
    plan = plan_thread(records, key, hist, getattr(req, "user_text", None))
    return key, records, plan


def _ids(history: list[dict]) -> list[str]:
    return [str(message.get("id") or "") for message in history]


def _after(history: list[dict], seen: str) -> list[dict]:
    """The messages after ``seen``, without ``seen``'s own tool nodes."""
    ids = _ids(history)
    index = ids.index(seen)
    return [message for message in history[index + 1:]
            if not str(message.get("id") or "").startswith(seen)]


def held_record(history: list[dict], held: str, text: Optional[str]) -> dict:
    """The record of a turn whose thread took its message, then failed: ``seen`` is the last
    message the thread took; ``prior`` what it held before this turn (handoff included), for a
    retry of the message, which comes back with a new id; ``held_text`` tells a retry from an edit."""
    ids = _ids(history)
    return {"seen": held, "prior": ids[-1] if ids else "", "held_text": _digest(text)}


def retry_record(history: list[dict], text: Optional[str]) -> dict:
    """Retry metadata for a turn that failed before reaching its thread (e.g. writer lock):
    records ``prior`` and ``held_text`` without advancing ``seen``, so a UI retry on a new
    branch resumes the existing thread instead of forking it."""
    ids = _ids(history)
    return {"prior": ids[-1] if ids else "", "held_text": _digest(text)}


def _digest(text: Optional[str]) -> str:
    import hashlib
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()[:16]


def _held_continuation(history: list[dict], prior: Any, held_text: Any) -> Optional[list[dict]]:
    """When a failed turn's held message was later retried on another engine (now sitting
    in ``history`` immediately after ``prior``), return the slice starting at that retried
    user message; ``None`` when ``history`` did not continue with that held message."""
    if not held_text:
        return None
    if prior == "":
        after = list(history)
    elif prior:
        if str(prior) not in _ids(history):
            return None
        after = _after(history, str(prior))
    else:
        return None
    if not after:
        return None
    first = after[0]
    if first.get("role") == "user" and _digest(_text(first)) == held_text:
        return after
    return None


def resumed_position(history: list[dict], plan: "ThreadPlan") -> Optional[str]:
    """What a resumed thread holds of ``history`` before this turn: the last message before
    the handoff it has yet to read. A branch taking up another record's thread records this,
    not that record's position, which may lie on the other branch."""
    missed = set(_ids(plan.missed))
    return next((i for i in reversed(_ids(history)) if i and i not in missed), None)


def _record_ahead(
    records: dict,
    history: list[dict],
    pos_by_id: dict[str, int],
    *,
    min_pos: int,
    exclude_thread: Optional[str],
    taken: set,
) -> Optional[dict]:
    """Find a live non-helper thread record whose ``seen`` sits strictly further along ``history``
    than ``min_pos``.

    Self-heals sessions where a branch record stayed pinned to an earlier or split-off thread while
    an external app thread appended newer turns directly onto the same branch (avoiding both
    misrouting messages to the wrong thread and dumping dozens of intervening turns as handoff).
    """
    best: Optional[tuple[int, float, dict]] = None
    for rkey, rec in (records or {}).items():
        if str(rkey).startswith("agent:"):
            continue
        if not isinstance(rec, dict) or not rec.get("thread_id"):
            continue
        if rec.get("handed_over") or rec.get("compacted"):
            continue
        tid = str(rec["thread_id"])
        if exclude_thread and tid == exclude_thread:
            continue
        seen = str(rec.get("seen") or "")
        pos = pos_by_id.get(seen)
        if pos is None or pos <= min_pos:
            continue
        synced_at = float(rec.get("synced_at") or 0.0)
        if rec.get("shared") and tid in taken:
            # Allow a shared record for a previously-owned thread only when external sync advanced
            # it more recently than any still-live owned record of that thread.
            if not synced_at:
                continue
            if any(
                isinstance(other, dict)
                and str(other.get("thread_id") or "") == tid
                and not other.get("shared")
                and not other.get("handed_over")
                and float(other.get("at") or 0.0) > synced_at
                for other in records.values()
            ):
                continue
        msg = history[pos] if 0 <= pos < len(history) else {}
        imported = msg.get("imported_from") if isinstance(msg, dict) else None
        matches_node = isinstance(imported, dict) and str(imported.get("source_id") or "") == tid
        if not (synced_at or not rec.get("shared") or matches_node):
            continue
        stamp = max(synced_at, float(rec.get("at") or 0.0))
        if best is None or (pos, stamp) > (best[0], best[1]):
            best = (pos, stamp, rec)
    return best[2] if best is not None else None


def plan_thread(records: dict, key: str, history: list[dict], text: Optional[str] = None) -> ThreadPlan:
    """How a turn on branch ``key`` with ``history`` (before its message ``text``) reaches its thread."""
    order = _ids(history)
    pos_by_id = {mid: idx for idx, mid in enumerate(order) if mid}
    ids = set(pos_by_id)
    own = records.get(key) if isinstance(records, dict) else None
    taken = _taken(records)
    helper = key.startswith("agent:")
    if isinstance(own, dict) and (own.get("handed_over") or own.get("compacted")):
        # Its thread went on in a retry on another branch, or the conversation DAG
        # was compacted in OpenProgram: this branch starts a fresh thread.
        return ThreadPlan("start", missed=list(history))
    if isinstance(own, dict) and own.get("thread_id") and not (own.get("shared") and own["thread_id"] in taken):
        seen = str(own.get("seen") or "")
        if seen and seen in ids:
            own_pos = pos_by_id[seen]
            if not helper and own_pos < len(history) - 1:
                ahead = _record_ahead(
                    records, history, pos_by_id,
                    min_pos=own_pos, exclude_thread=str(own["thread_id"]), taken=taken,
                )
                if ahead is not None:
                    return ThreadPlan("resume", ahead["thread_id"], _after(history, str(ahead["seen"])))
            return ThreadPlan("resume", own["thread_id"], _after(history, seen))
        continued = _held_continuation(history, own.get("prior"), own.get("held_text"))
        if continued is not None:
            # The failed message was retried on another engine and is now in ``history``:
            # the thread already holds that user message, so hand over only what followed it.
            return ThreadPlan("resume", own["thread_id"], continued[1:])
        prior = own.get("prior")
        if text is not None and own.get("held_text") and own["held_text"] != _digest(text):
            prior = None  # the failed message was edited: the thread holding it is left
        if prior == "" and not history:
            return ThreadPlan("resume", own["thread_id"])  # a retry of the thread's first message
        if prior and prior in ids:
            # The message the thread took before its turn failed was sent again (a retry):
            # the thread goes on from where it was.
            return ThreadPlan("resume", own["thread_id"], _after(history, prior))
        if not seen and not history:
            return ThreadPlan("resume", own["thread_id"])
        # The branch went back before what the thread saw (an edit or rewind).
        return ThreadPlan("start", missed=list(history))
    # A helper without its own record may fork a caller's thread, never
    # resume it. Equal prompts and imported history are not evidence that
    # two different helpers own the same thread.
    # A retry of a failed message comes on a branch of its own: the thread that took the
    # message (or failed before taking it) goes on, when it held what comes before it here,
    # or when that failed message was retried on another engine and sits right after ``prior``.
    if not helper:
        digest = _digest(text) if text is not None else None
        for held_key, record in (records or {}).items():
            if str(held_key).startswith("agent:"):
                continue
            if not (isinstance(record, dict) and record.get("thread_id") and record.get("held_text")):
                continue
            if any(k != held_key and isinstance(r, dict) and r.get("thread_id") == record["thread_id"]
                   and not r.get("handed_over") and not r.get("shared") for k, r in records.items()):
                continue  # another branch already went on in it
            seen = str(record.get("seen") or "")
            prior = record.get("prior")
            if digest is not None and record.get("held_text") == digest:
                if (prior == "" and not history) or (prior and prior in ids and not _after(history, str(prior))):
                    # If ``seen`` is still in ``ids``, the thread never took the failed message
                    # (failed before turn/start), so preserve any missed turns after ``seen``.
                    missed = _after(history, seen) if seen and seen in ids else []
                    return ThreadPlan("resume", record["thread_id"], missed)
            continued = _held_continuation(history, prior, record.get("held_text"))
            if continued is not None:
                missed = _after(history, seen) if seen and seen in ids else continued[1:]
                return ThreadPlan("resume", record["thread_id"], missed)
    # A conversation synced from an app: its thread, when nothing was said
    # here since. Once an engine went on in that thread on some branch, the
    # record is no longer shared (``write_record``) and another branch forks it.
    for record in (records or {}).values():
        if isinstance(record, dict) and record.get("thread_id") in taken:
            continue
        if not helper and isinstance(record, dict) and record.get("shared") and record.get("thread_id"):
            seen = str(record.get("seen") or "")
            if seen and seen in ids:
                return ThreadPlan("resume", record["thread_id"], _after(history, seen))
    # Legacy/unmigrated rollover recovery: an external sync advanced a shared record onto this
    # branch more recently than any still-live owned record on an abandoned branch.
    if not helper:
        ahead = _record_ahead(
            records, history, pos_by_id,
            min_pos=-1, exclude_thread=None, taken=taken,
        )
        if ahead is not None and ahead.get("shared") and ahead.get("synced_at"):
            tid = str(ahead["thread_id"])
            if not any(
                isinstance(r, dict)
                and str(r.get("thread_id") or "") == tid
                and not r.get("shared")
                and not r.get("handed_over")
                and str(r.get("seen") or "") in ids
                for r in (records or {}).values()
            ):
                return ThreadPlan("resume", tid, _after(history, str(ahead["seen"])))
    # A new branch: the thread of the branch it came from, when it forks at
    # that thread's latest turn.
    best: Optional[tuple[int, dict]] = None
    for record in (records or {}).values():
        if not isinstance(record, dict) or not record.get("thread_id"):
            continue
        if record.get("shared") and record["thread_id"] in taken:
            continue  # it holds another branch's turns now: starting over keeps them out
        if record.get("handed_over"):
            continue  # its thread went on in a retry elsewhere: it is not this branch's end
        seen = str(record.get("seen") or "")
        if seen in ids:
            position = order.index(seen)
            if best is None or position > best[0]:
                best = (position, record)
    if best is not None and not _after(history, str(best[1]["seen"])):
        return ThreadPlan("fork", best[1]["thread_id"])
    return ThreadPlan("start", missed=list(history))


def _taken(records: dict) -> set:
    """Threads an engine went on in on some branch: an app's shared record of one no longer
    describes it, since the thread holds that branch's turns too."""
    return {r.get("thread_id") for r in (records or {}).values()
            if isinstance(r, dict) and not r.get("shared") and r.get("own_turns")}


def _text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        content = "\n".join(parts)
    return str(content or "").strip()


def _line(message: dict) -> str:
    from openprogram.state.messages.attachment_markers import format_for_outside
    role = str(message.get("role") or "")
    text = _text(message)
    if text and (
        message.get("type") == "compactionSummary"
        or message.get("token_model") == "context/summary"
        or message.get("covers_ids")
    ):
        return f"Summary of earlier conversation: {text}"
    if role == "user":
        clean = format_for_outside(text, strip_images=False)
        return f"User: {clean}" if clean else ""
    if role == "assistant":
        clean = format_for_outside(text, strip_images=False)
        return f"Assistant: {clean}" if clean else ""
    name = message.get("name") or message.get("tool_name") or message.get("tool")
    if name or role in ("tool", "code", "toolResult"):
        first = text.splitlines()[0] if text else ""
        if len(first) > _TOOL_LINE_CHARS:
            first = first[:_TOOL_LINE_CHARS] + "…"
        return f"Tool {name or 'call'}: {first}".rstrip()
    if role in ("system", "summary") and text:
        return f"Summary of earlier conversation: {text}"
    return ""


def transcript(messages: list[dict], budget: int = HANDOFF_BUDGET_CHARS) -> str:
    """The missed turns as text within ``budget`` characters, the newest kept."""
    lines = [line for line in (_line(message) for message in messages) if line]
    kept: list[str] = []
    used = 0
    for line in reversed(lines):
        if used + len(line) + 1 > budget:
            if not kept:
                kept.append(line[-budget:])
            break
        kept.append(line)
        used += len(line) + 1
    kept.reverse()
    if len(kept) < len(lines):
        kept.insert(0, "[Earlier turns left out]")
    return "\n".join(kept)


def handoff_text(messages: list[dict], budget: int = HANDOFF_BUDGET_CHARS) -> str:
    """The note a thread gets about turns run without it, or ''."""
    body = transcript(messages, budget)
    if not body:
        return ""
    return ("This conversation continues in OpenProgram. These turns happened without you; "
            "read them as context, then answer the new message.\n\n"
            "<conversation_so_far>\n" + body + "\n</conversation_so_far>")


def argument_text(missed: list[dict], text_of: Callable[[Optional[str]], str],
                  argv_of: Callable[[str], list[str]]) -> str:
    """The message ``text_of`` makes with the note about ``missed``, for an agent that takes
    it as an argument (``argv_of``): where Windows' command line cannot hold it, with a
    shorter note. Raises ``launch.CommandLineError`` when the message itself does not fit."""
    from openprogram.runtime.harnesses import launch
    budgets = (HANDOFF_BUDGET_CHARS, *_SHORTER_HANDOFF_CHARS) if missed else (0,)
    for budget in budgets:
        text = text_of(handoff_text(missed, budget) if missed else None)
        try:
            launch.start_argv(argv_of(text))
            return text
        except launch.CommandLineTooLong:
            if budget == budgets[-1]:
                raise
    raise AssertionError("unreachable")


def outside_notes(req: Any) -> str:
    """What Programs tell an outside agent beside this turn's message (an active
    Goal and how to report on it: the agent has none of OpenProgram's tools), or ''."""
    if getattr(req, "advance_head", True) is False and not getattr(req, "scheduled_task", None):
        return ""  # a helper beside the conversation is not the Goal's turn
    try:
        from openprogram.runtime.conversation import turn_hooks
        found = [str(handler(req) or "").strip() for handler in turn_hooks.handlers("outside_notes")]
    except Exception:  # noqa: BLE001 - the message goes without the notes
        return ""
    return "\n\n".join(note for note in found if note)


def with_outside_notes(req: Any, text: str) -> str:
    """``text`` (the turn's message as the agent gets it) followed by :func:`outside_notes`."""
    notes = outside_notes(req)
    return f"{text}\n\n{notes}" if notes else text


def read_records(db: Any, session_id: str, provider: str, machine: Optional[str] = None) -> dict:
    """The conversation's thread records by branch. ``machine`` leaves only those of threads kept on
    that machine ("" is this computer): an agent elsewhere does not have them."""
    row = db.get_session(session_id) or {}
    threads = row.get(_SESSION_FIELD) or {}
    records = threads.get(provider) if isinstance(threads, dict) else None
    found = dict(records) if isinstance(records, dict) else {}
    if machine is None:
        return found
    return {key: record for key, record in found.items()
            if not isinstance(record, dict) or not record.get("thread_id")
            or str(record.get("machine") or "") == machine}


def threads_of(session: Any) -> list[dict]:
    """Every thread the agents made for a conversation: ``{"provider", "id", "cwd", "machine"}``."""
    kept = (session or {}).get(_SESSION_FIELD) or {}
    found: dict[tuple[str, str], dict] = {}
    for provider, records in (kept.items() if isinstance(kept, dict) else ()):
        for record in (records.values() if isinstance(records, dict) else ()):
            if not isinstance(record, dict):
                continue
            candidates = list(_left_threads(record))
            if not record.get("shared"):
                candidates.append({"id": str(record.get("thread_id") or ""), **_place(record)})
            for thread in candidates:
                if thread["id"]:
                    found[provider, thread["id"]] = {"provider": provider, **thread}
    return list(found.values())


def write_record(db: Any, session_id: str, provider: str, key: str, record: dict) -> None:
    """Keep one branch's thread record (thread id, last message seen)."""
    def update(current: dict) -> dict:
        threads = dict(current or {})
        records = dict(threads.get(provider) or {})
        old = dict(records.get(key) or {})
        if "thread_id" in record and old.get("thread_id") not in (None, record["thread_id"]):
            old = {}  # another thread now: nothing of the last one's record is this one's
        # The engine went on here: the thread now holds this branch's turns, so
        # another branch forks it instead of taking it as the app's shared one.
        merged = {**old, **record, **({"shared": False} if old.get("shared") else {})}
        if merged.get("thread_id"):
            merged.pop("compacted", None)  # the thread that starts fresh after the compaction
        if earlier := _left_threads(records.get(key), record.get("thread_id")):
            merged["left_threads"] = earlier
        if "seen" in record and "prior" not in record:
            # Only a failed turn's record keeps where it was before.
            merged.pop("prior", None)
            merged.pop("held_text", None)
        if isinstance(record.get("own_turns"), list):
            # Two turns may keep ids at once: each adds its own to what is there now.
            kept = list(old.get("own_turns") or [])
            merged["own_turns"] = (kept + [t for t in record["own_turns"] if t not in kept])[-_OWN_TURNS_KEPT:]
        records[key] = merged
        if merged.get("thread_id"):
            tid = str(merged["thread_id"])
            # Single-owner invariant: a linear external thread belongs to at most one live
            # non-shared branch record. Any other branch that previously owned or held it is
            # marked ``handed_over`` so switching back never splits or corrupts the thread.
            if not key.startswith("agent:") and not merged.get("shared"):
                for other, other_rec in list(records.items()):
                    if other == key or str(other).startswith("agent:") or not isinstance(other_rec, dict):
                        continue
                    if str(other_rec.get("thread_id") or "") != tid:
                        continue
                    if not other_rec.get("shared") and not other_rec.get("handed_over"):
                        records[other] = {
                            **{k: v for k, v in other_rec.items() if k not in ("prior", "held_text")},
                            "handed_over": True,
                        }
                # Drop any secondary shared shadow for a thread now explicitly owned on ``key``.
                records.pop(f"shared:{tid}", None)
            else:
                for other, held in list(records.items()):
                    if (other != key and isinstance(held, dict) and held.get("held_text")
                            and str(held.get("thread_id") or "") == tid):
                        records[other] = {
                            **{k: v for k, v in held.items() if k not in ("prior", "held_text")},
                            "handed_over": True,
                        }
        threads[provider] = records
        return threads

    if hasattr(db, "update_session_dict"):
        with followed.runs_in(db, session_id, provider, record.get("thread_id")):
            db.update_session_dict(session_id, _SESSION_FIELD, update)
    else:
        row = db.get_session(session_id) or {}
        db.update_session(session_id, **{_SESSION_FIELD: update(row.get(_SESSION_FIELD) or {})})


def reset_branch(db: Any, session_id: str, provider: str, key: str) -> None:
    """Drop one branch's external thread binding after DAG compaction so the next turn starts fresh."""
    def update(current: dict) -> dict:
        threads = dict(current or {})
        records = dict(threads.get(provider) or {})
        left = _left_threads(records.get(key), "compacted")
        records[key] = {"compacted": True, **({"left_threads": left} if left else {})}
        threads[provider] = records
        return threads

    if hasattr(db, "update_session_dict"):
        db.update_session_dict(session_id, _SESSION_FIELD, update)
    else:
        row = db.get_session(session_id) or {}
        db.update_session(session_id, **{_SESSION_FIELD: update(row.get(_SESSION_FIELD) or {})})
