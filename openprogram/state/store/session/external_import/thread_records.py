"""Canonical state transitions for per-branch external harness thread records (``harness_threads``).

Lives in ``openprogram.state`` so both ``external_import.bring`` (in ``state``) and
``runtime.harnesses.handoff`` (in ``runtime``) enforce one single source of truth for
thread ownership, active-branch takeover, cross-branch migration, and ``left_threads``
tracking without upward layer imports.
"""
from __future__ import annotations

import time
from typing import Any, Optional

THREADS_FIELD = "harness_threads"
#: The record key used for a conversation's shared or CLI-default thread before branch binding.
SHARED_KEY = "main"
#: How many engine-run turn IDs a branch thread record retains.
OWN_TURNS_KEPT = 1000


def place_of(record: Any) -> dict[str, str]:
    """Where the thread of ``record`` is kept: folder and machine (``""`` for this computer)."""
    if not isinstance(record, dict):
        return {"cwd": "", "machine": ""}
    return {"cwd": str(record.get("cwd") or ""), "machine": str(record.get("machine") or "")}


def left_threads(before: Any, now: Optional[str] = None) -> list[dict[str, str]]:
    """Threads a branch previously held before switching to ``now``, preserving each one's place."""
    before = before if isinstance(before, dict) else {}
    left = [
        thread if isinstance(thread, dict) else {"id": str(thread), **place_of(before)}
        for thread in before.get("left_threads") or []
    ]
    had = str(before.get("thread_id") or "")
    if had and now and had != now and all(thread["id"] != had for thread in left):
        return [*left, {"id": had, **place_of(before)}]
    return left


def merge_own_turns(*records_list: Any) -> list[str]:
    """Merge ``own_turns`` lists in order, deduplicated and capped at :data:`OWN_TURNS_KEPT`."""
    merged: list[str] = []
    for rec in records_list:
        if not isinstance(rec, dict):
            continue
        for tid in rec.get("own_turns") or ():
            if tid and tid not in merged:
                merged.append(tid)
    return merged[-OWN_TURNS_KEPT:]


def sync_external_tip(
    store: Any,
    session_id: str,
    source_id: str,
    old_tip: Optional[str],
    new_tip: str,
    provider: str,
    *,
    branch_id: Optional[str] = None,
    branch_switched: bool = False,
    known_branches: Optional[set[str]] = None,
    shown: bool = True,
) -> None:
    """Advance ``harness_threads`` for ``provider`` when external sync writes ``source_id`` up to
    ``new_tip``.

    Enforces three harness-wide invariants:
    1. **Active-branch takeover:** If ``source_id`` advances the shown ``branch_id`` whose current
       record points to a *different* thread (e.g. a split-off orphan thread), ``source_id`` claims
       ``branch_id`` and records the displaced thread in ``left_threads`` so the next OpenProgram
       turn resumes ``source_id`` directly instead of misrouting with a huge handoff transcript.
    2. **Cross-branch ownership migration:** If ``source_id`` moved onto a new or recorded branch
       (e.g. external rewind or rollover), migrate its non-shared ownership onto ``branch_id`` and
       mark abandoned branch records ``handed_over`` across *all* harnesses.
    3. **Single-owner cleanliness:** Drop redundant ``shared:<source_id>`` shadows whenever
       ``source_id`` has an active branch binding.
    """
    def kept(record: dict[str, Any]) -> dict[str, Any]:
        # It went on in the app: a failed turn's retry position no longer holds.
        return {name: value for name, value in record.items() if name not in ("prior", "held_text")}

    def update(current: dict[str, Any]) -> dict[str, Any]:
        threads = dict(current or {})
        records = dict(threads.get(provider) or {})
        ts = time.time()
        now = {"seen": new_tip, "at": ts, "synced_at": ts}

        source_owned = [
            name for name, rec in records.items()
            if not str(name).startswith("agent:")
            and isinstance(rec, dict)
            and rec.get("thread_id") == source_id
            and not rec.get("shared")
            and not rec.get("handed_over")
        ]
        source_any = [
            name for name, rec in records.items()
            if not str(name).startswith("agent:")
            and isinstance(rec, dict)
            and rec.get("thread_id") == source_id
        ]

        # 1. Active-branch takeover: external source advanced the shown branch currently pinned
        # to a different thread.
        current_on_branch = records.get(branch_id) if (shown and branch_id) else None
        if (
            shown
            and branch_id
            and isinstance(current_on_branch, dict)
            and current_on_branch.get("thread_id") not in (None, source_id)
            and not current_on_branch.get("handed_over")
        ):
            earlier = left_threads(current_on_branch, source_id)
            base_pool = source_owned or source_any
            base_name = max(base_pool, key=lambda n: float(records[n].get("at") or 0)) if base_pool else None
            base = kept(records[base_name]) if base_name is not None else {}
            merged_own = merge_own_turns(*(records[n] for n in source_any))
            is_owned = bool(source_owned or merged_own)
            taken_over: dict[str, Any] = {
                **base,
                "thread_id": source_id,
                "shared": not is_owned,
                **now,
            }
            taken_over.pop("handed_over", None)
            taken_over.pop("compacted", None)
            if merged_own:
                taken_over["own_turns"] = merged_own
            if earlier:
                taken_over["left_threads"] = earlier
            records[branch_id] = taken_over
            for name in source_owned:
                if name != branch_id:
                    records[name] = {**kept(records[name]), "handed_over": True}
            records.pop(f"shared:{source_id}", None)
            main_rec = records.get(SHARED_KEY)
            if (branch_id != SHARED_KEY and isinstance(main_rec, dict)
                    and main_rec.get("thread_id") == source_id and main_rec.get("shared")):
                records[SHARED_KEY] = {**kept(main_rec), **now}
            threads[provider] = records
            return threads

        moved = [
            name for name, record in records.items()
            if isinstance(record, dict)
            and record.get("thread_id") == source_id
            and record.get("seen") == old_tip
            and not record.get("handed_over")
        ]
        shared_moved = [name for name in moved if records[name].get("shared")]
        owned_moved = [name for name in moved if not records[name].get("shared")]

        for name in shared_moved:
            records[name] = {**kept(records[name]), **now}

        # 2. Owned-thread branch migration (uniform across all harnesses).
        if owned_moved:
            can_migrate = [
                name for name in owned_moved
                if shown and branch_id and name != branch_id
                and (branch_switched or (known_branches is not None and name in known_branches))
            ]
            if can_migrate and branch_id:
                newest_name = max(can_migrate, key=lambda n: float(records[n].get("at") or 0))
                base = kept(records[newest_name])
                existing = records.get(branch_id)
                same_existing = existing if isinstance(existing, dict) and existing.get("thread_id") == source_id else None
                merged_own = merge_own_turns(*(records[n] for n in can_migrate), same_existing)
                migrated: dict[str, Any] = {
                    **(kept(same_existing) if same_existing is not None else {}),
                    **base,
                    "thread_id": source_id,
                    "shared": False,
                    **now,
                }
                migrated.pop("handed_over", None)
                migrated.pop("compacted", None)
                if merged_own:
                    migrated["own_turns"] = merged_own
                records[branch_id] = migrated
                for name in can_migrate:
                    records[name] = {**kept(records[name]), "handed_over": True}
                for name in owned_moved:
                    if name not in can_migrate:
                        updated = {**kept(records[name]), **now}
                        updated.pop("handed_over", None)
                        records[name] = updated
                records.pop(f"shared:{source_id}", None)
            else:
                for name in owned_moved:
                    updated = {**kept(records[name]), **now}
                    updated.pop("handed_over", None)
                    records[name] = updated
            threads[provider] = records
            return threads

        # 3. No record matched ``old_tip``: update/migrate on shown ``branch_id`` if applicable,
        # else write the shared record.
        if not moved:
            if shown and branch_id:
                existing = records.get(branch_id)
                if isinstance(existing, dict) and existing.get("thread_id") == source_id:
                    updated = {**kept(existing), **now}
                    updated.pop("handed_over", None)
                    updated.pop("compacted", None)
                    records[branch_id] = updated
                    records.pop(f"shared:{source_id}", None)
                    threads[provider] = records
                    return threads
                migratable = [
                    name for name in source_owned
                    if name != branch_id
                    and (branch_switched or (known_branches is not None and name in known_branches))
                ]
                if migratable:
                    newest_name = max(migratable, key=lambda n: float(records[n].get("at") or 0))
                    merged_own = merge_own_turns(*(records[n] for n in migratable))
                    migrated = {
                        **kept(records[newest_name]),
                        "thread_id": source_id,
                        "shared": False,
                        **now,
                    }
                    migrated.pop("handed_over", None)
                    migrated.pop("compacted", None)
                    if merged_own:
                        migrated["own_turns"] = merged_own
                    records[branch_id] = migrated
                    for name in migratable:
                        records[name] = {**kept(records[name]), "handed_over": True}
                    records.pop(f"shared:{source_id}", None)
                    threads[provider] = records
                    return threads

            name, old = SHARED_KEY, records.get(SHARED_KEY)
            if isinstance(old, dict) and old.get("thread_id") not in (None, source_id):
                # The main branch runs another session: this one's record stands beside it.
                name = f"shared:{source_id}"
                old = records.get(name)
            records[name] = {
                **(kept(old) if isinstance(old, dict) and old.get("thread_id") == source_id else {}),
                "thread_id": source_id,
                "shared": True,
                **now,
            }
        threads[provider] = records
        return threads

    store.update_session_dict(session_id, THREADS_FIELD, update)


__all__ = [
    "OWN_TURNS_KEPT",
    "SHARED_KEY",
    "THREADS_FIELD",
    "left_threads",
    "merge_own_turns",
    "place_of",
    "sync_external_tip",
]
