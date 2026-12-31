"""Where a request's cached prefix broke, and why.

The provider reuses a cached prompt prefix only when every byte before the
new part is what an earlier request sent. Two checks say whether that held:

1. **Before the request goes out** (:func:`check_request`). The request
   the adapter captured (``providers/recording/capture.py``) is cut into
   units: tools, system texts, history items. It is compared with the last
   answered request on the same **lane**: the session, the kind of call, the
   label the runtime gave it (a Goal verification turn has its own prompt,
   so its own lane), the agent and the conversation branch. When the
   previous request's units are not a prefix of this one, the first unit
   that differs is the break and names the cause (``system:open_work``,
   ``tools:read``, ``history:assistant``). Units match by their bytes
   alone; the runtime's section names only say where a changed system text
   first differs, so a prompt sent again after a restart, cut into sections
   differently or not at all, still matches. A changed model, reasoning
   effort, cache key, cache lifetime or tool choice is a cause of its own
   (``model``, ``setting:effort`` …), checked first. This needs no provider
   usage, so a provider that reports no cache tokens is checked the same
   way. The check only reads; nothing is written before the request goes
   out.
2. **After the reply** (:func:`settle_check`). With the request intact,
   cached input that fell by more than 5% and more than 2,000 tokens since
   the previous request is put down to the cache lifetime passing
   (``ttl``) or, inside it, to the provider (``server``). Cached input
   that did not fall but stays far below what the previous request sent
   means the history never enters the cache (``history_not_cached``): the
   provider stored no prefix that ends inside it. The answered
   request then becomes the lane's baseline. A request sent again mended
   inside one attempt is checked again, so the baseline is the request the
   provider answered.

Only conversation-shaped calls are tracked: chat, Agent-method and
subagent turns. A one-shot side call (permission check, memory writing,
summary, title, prediction, a tool's own call) sends a prompt of its own
each time and is not compared.

A break the runtime causes on purpose (tool results aging, a compaction, a
rewind, a model switch) is announced first with :func:`expect_break`; the
next request on the lane records it as ``expected``. The first request on a
new branch is compared with the last request on the branch it left, and
records ``branch`` as expected.

Baselines are kept in memory per lane and written to the usage database
beside the ledger, so a Worker restart compares its first request with the
last one answered before it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
import weakref
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from openprogram.models.providers.shared.list_values import equal_start

from .context import UsageContext, current_usage_context
from .event import CALL_KIND_CHAT, CALL_KIND_EXEC, CALL_KIND_SUBAGENT

_log = logging.getLogger(__name__)

#: A fall in cached input counts when it is more than this share of the
#: previous request's cached input …
CACHE_DROP_SHARE = 0.05
#: … and more than this many tokens.
CACHE_DROP_TOKENS = 2_000
#: Cached input below this share of what the previous request sent whole
#: means the history is not in the cache …
HISTORY_CACHED_SHARE = 0.5
HISTORY_NOT_CACHED = "history_not_cached"
#: Settings checked before the units, in this order.
SETTINGS = ("model", "cache_key", "ttl", "effort", "format", "tool_choice")
#: Expected break cause for harness-driven compaction.
EXPECTED_COMPACTION = "compaction"
#: Expected break cause for an intentional CLM-Epoch v2 boundary commit.
EXPECTED_CLM_EPOCH_COMMIT = "clm_epoch_commit"
#: Canonical set of runtime-announced expected prefix-break causes.
EXPECTED_BREAK_CAUSES = frozenset({
    "aging",
    "agent_roster",
    "branch",
    EXPECTED_CLM_EPOCH_COMMIT,
    EXPECTED_COMPACTION,
    "effort_switch",
    "model_switch",
    "rewind",
    "tool_loaded",
    "ttl_switch",
})
#: Break cause attributed when a differing history unit is a rendered CLM-Epoch v2 message.
CLM_EPOCH_UNIT_LABEL = "history:clm_epoch"
#: Structural markers present in every rendered ``schema_version=2`` Epoch message
#: (``runtime/context/compaction/epoch.py:render_epoch_v2``).
_CLM_EPOCH_MARKERS = ("<epoch-header ", "</epoch-header>", "<verified-owner-directives ")
#: Lanes not written to for this long are dropped.
BASELINE_KEPT_S = 30 * 24 * 3600
#: The kinds of call whose requests carry a conversation on.
TRACKED_KINDS = frozenset({CALL_KIND_CHAT, CALL_KIND_EXEC, CALL_KIND_SUBAGENT})

_TTL_SECONDS = {"5m": 300, "short": 300, "in_memory": 300, "1h": 3600, "long": 3600, "24h": 86400}


@dataclass(frozen=True)
class PrefixCheck:
    """What the check found for one request."""

    prefix_hash: str
    lane: Optional[str] = None
    units: int = 0
    break_at: Optional[int] = None
    break_cause: Optional[str] = None
    expected: Optional[str] = None
    gap_s: Optional[float] = None
    ttl_s: float = 300.0
    previous_cache_read: Optional[int] = None
    #: All input tokens of the previous request, cached or not.
    previous_input: Optional[int] = None
    sent_at: float = 0.0
    family: Optional[str] = None
    session_id: Optional[str] = None
    #: The announced causes this request answers, cleared when it settles.
    seen_expected: Optional[str] = None
    fingerprint: dict = field(default_factory=dict, repr=False, compare=False)
    #: The request, kept in memory for :func:`_log_break` only.
    request: Any = field(default=None, repr=False, compare=False)

    def event_fields(self) -> dict[str, Any]:
        return {"prefix_hash": self.prefix_hash, "break_at": self.break_at,
                "break_cause": self.break_cause, "expected": self.expected}


def fingerprint(request: Any) -> dict[str, Any]:
    """The request's units as ``[digest, label]`` pairs (a system text adds
    its sections as ``[name, end, digest]``), its settings, and a hash of
    both."""
    # A history item's row is the same object in every request that holds the
    # item, so two requests compare without reading what they share.
    head, history = request.head_units(), request.history_units()
    units = [[unit.digest, unit.label, [list(row) for row in unit.sections]] if unit.sections
             else [unit.digest, unit.label] for unit in head]
    units.extend([getattr(unit, "row", None) or [unit.digest, unit.label] for unit in history])
    settings = request.settings()
    whole = json.dumps([settings, [entry[0] for entry in units]], sort_keys=True)
    return {"units": units, "settings": settings,
            "hash": hashlib.sha256(whole.encode("utf-8")).hexdigest()[:16]}


def first_break(previous: dict, current: dict) -> tuple[Optional[int], Optional[str]]:
    """``(index, cause)`` of the first place ``current`` stops extending
    ``previous``; ``(None, None)`` when it extends it."""
    before, now = previous.get("settings") or {}, current.get("settings") or {}
    for name in SETTINGS:
        if before.get(name) != now.get(name):
            return 0, name if name == "model" else f"setting:{name}"
    old, new = previous.get("units") or [], current.get("units") or []
    same = equal_start(old, new)
    for index, (was, unit) in enumerate(zip(old[same:], new[same:]), same):
        if was[0] == unit[0]:
            continue
        if was[1] == unit[1] == "system":
            return index, _section_changed(was, unit)
        return index, unit[1] if unit[1] == was[1] else _changed(was[1], unit[1])
    if len(new) < len(old):
        return len(new), f"removed:{old[len(new)][1]}"
    return None, None


def _section_changed(was: list, now: list) -> str:
    """The section of a changed system text where it first differs: past
    the longest start both texts share at a section end they both have."""
    before = {(int(end), digest) for _name, end, digest in (was[2] if len(was) > 2 else [])}
    sections = now[2] if len(now) > 2 else []
    same = max((int(end) for _name, end, digest in sections if (int(end), digest) in before), default=0)
    for name, end, _digest in sections:
        if int(end) > same:
            return f"system:{name}"
    gone = [name for name, end, _digest in (was[2] if len(was) > 2 else []) if int(end) > same]
    return f"removed:system:{gone[0]}" if gone else "system"


def _changed(was: str, now: str) -> str:
    """A unit replaced by one of another kind: name the part of the prompt
    (``tools``, ``system``, ``history``) when both are in it."""
    kind_was, kind_now = was.split(":", 1)[0], now.split(":", 1)[0]
    if kind_was != kind_now or ":" not in now:
        return now
    return f"{kind_now}:{now.split(':', 1)[1]}"


def _family(ctx: UsageContext) -> Optional[str]:
    if not ctx.session_id or ctx.call_kind not in TRACKED_KINDS:
        return None
    return "|".join((ctx.session_id, ctx.call_kind, ctx.prefix_lane or ctx.call_label or "",
                     ctx.agent_id or ""))


def lane(context: Optional[UsageContext] = None) -> Optional[str]:
    """The lane a request is compared on, or None for a request that is not
    a conversation's turn (outside any session, or a one-shot side call)."""
    ctx = context or current_usage_context()
    family = _family(ctx)
    return None if family is None else f"{family}|{ctx.branch_id or ''}"


def _ttl_seconds(settings: dict) -> float:
    return float(_TTL_SECONDS.get(str(settings.get("ttl") or "5m"), 300))


def _ledger(ledger: Any = None) -> Any:
    if ledger is not None:
        return ledger
    from .ledger import default_ledger
    return default_ledger


# Baselines ------------------------------------------------------------------

#: Per ledger, the baseline of each lane read or written in this process:
#: ``{"ts", "fingerprint", "cache_read", "expected", "session_id", "family"}``.
_memory: "weakref.WeakKeyDictionary[Any, dict[str, dict]]" = weakref.WeakKeyDictionary()
#: Causes already persisted to every existing baseline in ``lg`` since the
#: last ``settle_check`` wrote a new baseline.
_everywhere_announced: "weakref.WeakKeyDictionary[Any, set[str]]" = weakref.WeakKeyDictionary()


def _known(lg: Any) -> dict[str, dict]:
    try:
        return _memory.setdefault(lg, {})
    except TypeError:  # a ledger that cannot be weakly referenced
        return {}


def _announced(lg: Any) -> Optional[set[str]]:
    try:
        return _everywhere_announced.setdefault(lg, set())
    except TypeError:
        return None


#: Units written together. A reply rewrites the part its request changed, so
#: what it writes does not grow with the conversation.
UNITS_PER_PART = 128


def _write_units(conn: Any, lane_: str, before: dict, now: dict) -> dict:
    """Write ``now``'s units over those of ``before``, the baseline this
    process knows; what the lane's own row keeps."""
    units = now["units"]
    row = conn.execute("SELECT fingerprint_json FROM prefix_baselines WHERE lane = ?", (lane_,)).fetchone()
    stored = json.loads(row["fingerprint_json"]) if row is not None else {}
    # The parts stand only when they are this baseline's: another process may
    # have answered on the lane, and an older version kept the units inline.
    same = (equal_start(before["units"], units)
            if "parts" in stored and before and stored.get("hash") == before.get("hash") else 0)
    parts = -(-len(units) // UNITS_PER_PART)
    conn.execute("DELETE FROM prefix_baseline_units WHERE lane = ? AND part >= ?",
                 (lane_, same // UNITS_PER_PART))
    for part in range(same // UNITS_PER_PART, parts):
        conn.execute("INSERT INTO prefix_baseline_units (lane, part, units_json) VALUES (?, ?, ?)", (
            lane_, part,
            json.dumps(units[part * UNITS_PER_PART:(part + 1) * UNITS_PER_PART], separators=(",", ":"))))
    return {"settings": now["settings"], "hash": now["hash"], "parts": parts, "input": now.get("input")}


def _stored(conn: Any, where: str, value: str) -> Optional[dict]:
    """The baseline ``where`` names, with its units. One statement reads both:
    between two, another process may answer on the lane."""
    rows = conn.execute(
        "SELECT b.*, u.units_json FROM prefix_baselines b LEFT JOIN prefix_baseline_units u ON u.lane = b.lane "
        f"WHERE b.lane = {where} ORDER BY u.part", (value,)).fetchall()
    if not rows:
        return None
    row = rows[0]
    fingerprint_ = json.loads(row["fingerprint_json"])
    if "units" not in fingerprint_:
        fingerprint_["units"] = [unit for part in rows if part["units_json"] for unit in json.loads(part["units_json"])]
    return {"ts": float(row["ts"]), "fingerprint": fingerprint_,
            "cache_read": row["cache_read"], "expected": row["expected"],
            "session_id": row["session_id"], "family": row["family"]}


def _baseline(lg: Any, key: str) -> Optional[dict]:
    """The lane's baseline: from memory, else (first request on the lane in
    this process) from the database."""
    known = _known(lg)
    if key in known:
        return known[key]
    try:
        with lg.read() as conn:
            found = _stored(conn, "?", key)
    except Exception:
        _log.warning("prefix baseline not read for lane %s", key, exc_info=True)
        return None
    if found is not None:
        known[key] = found
    return found


def _family_baseline(lg: Any, family: str) -> Optional[dict]:
    """The latest baseline of another branch of the same lane: where a new
    branch left from."""
    try:
        with lg.read() as conn:
            return _stored(conn, "(SELECT lane FROM prefix_baselines WHERE family = ? ORDER BY ts DESC LIMIT 1)",
                           family)
    except Exception:
        _log.warning("prefix baseline not read for %s", family, exc_info=True)
        return None


def _is_clm_epoch_unit(text: str) -> bool:
    """Whether canonical unit text represents a rendered CLM-Epoch v2 message."""
    return bool(text) and all(marker in text for marker in _CLM_EPOCH_MARKERS)


def _is_history_break(cause: Optional[str]) -> bool:
    """Whether ``cause`` occurred inside conversation history (after tools/system/settings)."""
    return bool(cause and (cause.startswith("history:") or cause.startswith("removed:history:")))


def _effective_expected(announced: Optional[str], cause: Optional[str]) -> Optional[str]:
    """Filter announced causes to those that legitimately explain ``cause``.

    An intentional ``clm_epoch_commit`` replaces prior history turns with a new
    Epoch v2 message; it never explains an accidental break in ``tools:*``,
    ``system:*``, ``model``, or ``setting:*``. Keeping those unmasked surfaces
    real prefix regressions (e.g. tool-array drift across compaction) instead
    of hiding them behind an epoch commit.
    """
    if not announced or cause is None:
        return None
    causes = [item for item in announced.split(",") if item]
    if not _is_history_break(cause):
        causes = [item for item in causes if item != EXPECTED_CLM_EPOCH_COMMIT]
    return ",".join(causes) or None


def is_expected_break(check: Optional[PrefixCheck], cause: Optional[str] = None) -> bool:
    """Whether ``check`` recorded a break explained by an expected cause
    (optionally checking for a specific ``cause``, e.g. ``clm_epoch_commit``)."""
    if check is None or check.break_cause is None or not check.expected:
        return False
    if cause is None:
        return True
    return cause in {part for part in check.expected.split(",") if part}


def check_request(request: Any, *, context: Optional[UsageContext] = None,
                  ledger: Any = None, now: Optional[float] = None) -> PrefixCheck:
    """Compare ``request`` with its lane's last answered request."""
    now = time.time() if now is None else now
    current = fingerprint(request)
    ctx = context or current_usage_context()
    key, family = lane(ctx), _family(ctx)
    check = PrefixCheck(prefix_hash=current["hash"], lane=key, units=len(current["units"]),
                        ttl_s=_ttl_seconds(current["settings"]), sent_at=now, family=family,
                        session_id=ctx.session_id, fingerprint=current,
                        request=request if key is not None else None)
    if key is None:
        return check
    lg = _ledger(ledger)
    previous = _baseline(lg, key)
    announced = None if previous is None else previous.get("expected")
    if previous is None and family is not None:
        previous = _family_baseline(lg, family)
        if previous is None:
            return check
        announced = ",".join(filter(None, (previous.get("expected"), "branch")))
    elif previous is None:
        return check
    at, cause = first_break(previous["fingerprint"], current)
    if (
        cause is not None
        and cause.startswith("history:user")
        and at is not None
        and _is_clm_epoch_unit(_unit_text(request, at))
    ):
        cause = CLM_EPOCH_UNIT_LABEL
    expected = _effective_expected(announced, cause)
    if cause is not None and not expected:
        _log_break(key, at, cause, request)
    return replace(check, break_at=at, break_cause=cause,
                   expected=expected,
                   seen_expected=announced or None,
                   gap_s=max(0.0, now - float(previous["ts"])),
                   previous_cache_read=previous.get("cache_read"),
                   previous_input=previous["fingerprint"].get("input"))


def settle_check(check: Optional[PrefixCheck], usage: Any, *, ledger: Any = None) -> Optional[PrefixCheck]:
    """Add what the reply's usage says to ``check`` and make its request,
    with its cached input, the lane's baseline."""
    if check is None:
        return check
    cache_read = None if usage is None else int(getattr(usage, "cache_read", 0) or 0)
    previous = check.previous_cache_read
    if (check.break_cause is None and previous and cache_read is not None
            and previous - cache_read > max(CACHE_DROP_TOKENS, previous * CACHE_DROP_SHARE)):
        late = check.gap_s is not None and check.gap_s > check.ttl_s
        check = replace(check, break_cause="ttl" if late else "server")
    elif _history_not_cached(check, usage, cache_read):
        check = replace(check, break_cause=HISTORY_NOT_CACHED)
        _log.warning("the history of lane %s is not in the provider's cache: %d tokens read of the %d the "
                     "previous request sent %.0f s before, with the prefix intact",
                     check.lane, cache_read, check.previous_input, check.gap_s or 0.0)
    if check.lane is not None:
        if usage is not None:
            check.fingerprint["input"] = int(getattr(usage, "input", 0) or 0) + cache_read + int(
                getattr(usage, "cache_write", 0) or 0)
        _keep(_ledger(ledger), check, cache_read)
    return check


def _history_not_cached(check: PrefixCheck, usage: Any, cache_read: Optional[int]) -> bool:
    """Whether an intact request, sent within the cache lifetime, read little
    of what the previous one sent. A provider that reports no cache tokens at
    all says nothing about it."""
    sent = check.previous_input
    return (check.break_cause is None and bool(sent) and cache_read is not None
            and check.gap_s is not None and check.gap_s <= check.ttl_s
            and bool(cache_read or getattr(usage, "cache_write", 0))
            and sent - cache_read > CACHE_DROP_TOKENS and cache_read < sent * HISTORY_CACHED_SHARE)


#: The last answered request per lane, in this worker only: what an
#: unannounced break is compared against in the log.
_texts: dict[str, tuple[float, Any]] = {}
#: Lanes whose request is kept, the most recently answered first.
TEXTS_KEPT = 16
#: Characters shown on each side of where two units first differ.
_SNIPPET = 240


def _unit_text(request: Any, at: int) -> str:
    try:
        units = request.units()
        return units[at].text if at < len(units) else ""
    except Exception:  # noqa: BLE001 - the log is a convenience
        return ""


def _log_break(key: str, at: Optional[int], cause: str, request: Any) -> None:
    """Write where an unannounced break differs to the log: the request's
    unit and the one the lane's last answered request sent there, from the
    first character they differ at."""
    was = (_texts.get(key) or (0.0, None))[1]
    if at is None:
        return
    before, after = _unit_text(was, at), _unit_text(request, at)
    start = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b),
                 min(len(before), len(after)))
    lo = max(0, start - _SNIPPET)
    _log.info("prompt prefix broke at unit %s (%s) of lane %s, from character %s:\n"
              "  sent  …%s…\n  now   …%s…", at, cause, key, start,
              before[lo:start + _SNIPPET], after[lo:start + _SNIPPET])


def _keep(lg: Any, check: PrefixCheck, cache_read: Optional[int]) -> None:
    if check.request is not None:
        _texts[check.lane] = (check.sent_at, check.request)
        for stale in sorted(_texts, key=lambda lane: _texts[lane][0], reverse=True)[TEXTS_KEPT:]:
            _texts.pop(stale, None)
    known = _known(lg)
    before = known.get(check.lane) or {}
    pending = before.get("expected")
    # A cause announced while this request was out is still owed.
    left = ",".join(cause for cause in (pending or "").split(",")
                    if cause and cause not in (check.seen_expected or "").split(",")) or None
    known[check.lane] = {"ts": check.sent_at, "fingerprint": check.fingerprint, "cache_read": cache_read,
                         "expected": left, "session_id": check.session_id, "family": check.family}
    try:
        _everywhere_announced.pop(lg, None)
    except TypeError:
        pass
    try:
        with lg.immediate() as conn:
            if check.previous_cache_read is None and check.gap_s is None:
                conn.execute("DELETE FROM prefix_baselines WHERE ts < ?", (check.sent_at - BASELINE_KEPT_S,))
                conn.execute("DELETE FROM prefix_baseline_units WHERE lane NOT IN "
                             "(SELECT lane FROM prefix_baselines)")
            stored = _write_units(conn, check.lane, before.get("fingerprint") or {}, check.fingerprint)
            conn.execute(
                "INSERT INTO prefix_baselines (lane, family, session_id, ts, fingerprint_json, cache_read, expected) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(lane) DO UPDATE SET family = excluded.family, "
                "session_id = excluded.session_id, ts = excluded.ts, "
                "fingerprint_json = excluded.fingerprint_json, cache_read = excluded.cache_read, "
                "expected = excluded.expected",
                (check.lane, check.family, check.session_id, check.sent_at,
                 json.dumps(stored, separators=(",", ":")), cache_read, left))
    except Exception:
        _log.warning("prefix baseline not kept for lane %s", check.lane, exc_info=True)


def _add(expected: Optional[str], cause: str) -> str:
    causes = [item for item in (expected or "").split(",") if item]
    return ",".join(causes if cause in causes else [*causes, cause])


_EVERYWHERE = object()


def expect_break_everywhere(cause: str, *, ledger: Any = None) -> None:
    """:func:`expect_break` for every lane of every session: a setting that
    applies to all conversations changed (the cache lifetime). Never raises."""
    expect_break(_EVERYWHERE, cause, ledger=ledger)  # type: ignore[arg-type]


def expect_break(session_id: Optional[str], cause: str, *, ledger: Any = None) -> None:
    """Announce that the next request breaks its prefix on purpose, because
    of ``cause``. With ``session_id`` every lane of that session is told;
    with None, only the lane of the call being prepared (aging and
    compaction rewrite the request that is about to go out). Never raises."""
    try:
        lg = _ledger(ledger)
        announced = _announced(lg) if session_id is _EVERYWHERE else None
        if announced is not None and cause in announced:
            return
        known = _known(lg)
        if session_id is _EVERYWHERE:
            for baseline in known.values():
                baseline["expected"] = _add(baseline.get("expected"), cause)
            with lg.read() as conn:
                needs_write = conn.execute(
                    "SELECT 1 FROM prefix_baselines WHERE "
                    "(expected IS NULL OR expected = '' OR instr(',' || expected || ',', ',' || ? || ',') = 0) "
                    "LIMIT 1",
                    (cause,),
                ).fetchone() is not None
            if not needs_write:
                if announced is not None:
                    announced.add(cause)
                return
            where, args = "1 = 1", ()
        elif session_id is None:
            key = lane()
            if key is None or _baseline(lg, key) is None:
                return
            prev_expected = known[key].get("expected")
            next_expected = _add(prev_expected, cause)
            if next_expected == prev_expected:
                return
            known[key]["expected"] = next_expected
            where, args = "lane = ?", (key,)
        else:
            for baseline in known.values():
                if baseline.get("session_id") == session_id:
                    baseline["expected"] = _add(baseline.get("expected"), cause)
            with lg.read() as conn:
                needs_write = conn.execute(
                    "SELECT 1 FROM prefix_baselines WHERE session_id = ? AND "
                    "(expected IS NULL OR expected = '' OR instr(',' || expected || ',', ',' || ? || ',') = 0) "
                    "LIMIT 1",
                    (session_id, cause),
                ).fetchone() is not None
            if not needs_write:
                return
            where, args = "session_id = ?", (session_id,)
        with lg.immediate() as conn:
            conn.execute(
                "UPDATE prefix_baselines SET expected = CASE WHEN expected IS NULL OR expected = '' "
                "THEN ? WHEN instr(',' || expected || ',', ',' || ? || ',') > 0 THEN expected "
                f"ELSE expected || ',' || ? END WHERE {where}",
                (cause, cause, cause, *args))
        if announced is not None:
            announced.add(cause)
    except Exception:
        _log.warning("expected prefix break not recorded for %s", session_id, exc_info=True)


def expect_clm_epoch_commit(session_id: Optional[str] = None, *, ledger: Any = None) -> None:
    """Announce an intentional CLM-Epoch v2 boundary commit for ``session_id``
    (or the active lane when ``session_id`` is None). Never raises."""
    expect_break(session_id, EXPECTED_CLM_EPOCH_COMMIT, ledger=ledger)


__all__ = [
    "CACHE_DROP_SHARE", "CACHE_DROP_TOKENS", "CLM_EPOCH_UNIT_LABEL",
    "EXPECTED_BREAK_CAUSES", "EXPECTED_CLM_EPOCH_COMMIT", "EXPECTED_COMPACTION",
    "PrefixCheck", "TRACKED_KINDS", "check_request", "expect_break",
    "expect_break_everywhere", "expect_clm_epoch_commit", "fingerprint",
    "first_break", "is_expected_break", "lane", "settle_check",
]
