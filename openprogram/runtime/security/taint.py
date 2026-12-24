"""Session-scoped provenance & prompt-injection taint firewall for tool outputs."""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
import logging
from typing import Any, Literal, Sequence

import threading

from openprogram.runtime.security.injection import detect_injection_patterns
from openprogram.state.safeguards.taint_ledger import (
    TIER_RANK,
    TaintTier,
    contains_secret_material,
    extract_taint_fingerprints,
    get_taint_ledger,
    max_tier,
)

_log = logging.getLogger(__name__)

TrustLevel = Literal["untrusted", "suspicious", "secret", "workspace"]
MAX_TAINT_SESSIONS = 512
_MAX_SCAN_CHARS = 256 * 1024
_MAX_SCAN_VALUES = 50_000
#: ``event`` is what started a scheduled task's run: a mail, a file, a changed page.
_EXTERNAL_TOOLS = frozenset({"web_fetch", "web_search", "event"})
#: How ``search_knowledge`` marks a passage of a web page. Its other passages are of the owner's own files and notes.
KNOWLEDGE_WEB_PAGE = "(web page)"
_SENSITIVE_ORIGIN_HINTS = (
    ".env",
    "id_rsa",
    "id_ed25519",
    "credentials",
    ".pem",
    ".key",
    ".p12",
    "secrets.",
    "secret.",
)


@dataclass(frozen=True)
class TaintRecord:
    source_tool: str
    trust: TrustLevel
    patterns: tuple[str, ...] = ()
    origin: str = ""
    tier: TaintTier | None = None
    secret_bearing: bool = False
    fingerprints: tuple[dict[str, str], ...] = ()

    def effective_tier(self) -> TaintTier:
        if self.tier and self.tier in TIER_RANK:
            base = self.tier
        elif self.trust == "suspicious":
            base = "suspicious_injection"
        elif self.trust == "secret" or self.secret_bearing:
            base = "secret_bearing"
        elif self.trust == "workspace":
            base = "workspace_file"
        else:
            base = "untrusted_external"
        if self.trust == "suspicious":
            return "suspicious_injection"
        if self.secret_bearing:
            return max_tier(base, "secret_bearing")
        return base


@dataclass(frozen=True)
class TaintSummary:
    tainted: bool = False
    suspicious: bool = False
    sources: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    tier: TaintTier = "trusted_owner"
    secret_bearing: bool = False
    fingerprints: tuple[dict[str, str], ...] = ()
    inherited_from: str | None = None


@dataclass
class _SessionTaintState:
    tainted: bool = False
    suspicious: bool = False
    secret_bearing: bool = False
    tier: TaintTier = "trusted_owner"
    sources: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)
    fingerprints: list[dict[str, str]] = field(default_factory=list)
    inherited_from: str | None = None


_LOCK = threading.Lock()
_SESSIONS: OrderedDict[str, _SessionTaintState] = OrderedDict()


def _merge_cache_fps(existing: list[dict[str, str]], new_fps: tuple[dict[str, str], ...]) -> None:
    seen = {(str(f.get("kind") or ""), str(f.get("value") or "")) for f in existing}
    for item in new_fps:
        kind = str(item.get("kind") or "")
        val = str(item.get("value") or "")
        if not kind or not val:
            continue
        if (kind, val) in seen:
            continue
        seen.add((kind, val))
        existing.append(dict(item))
        if len(existing) >= 128:
            break


def record_taint(
    session_id: str | None,
    record: TaintRecord,
    *,
    workspace_id: str | None = None,
    org_id: str | None = None,
) -> None:
    """Record an untrusted, secret-bearing, or suspicious observation for *session_id*."""
    if not session_id:
        return
    eff_tier = record.effective_tier()
    is_suspicious = eff_tier == "suspicious_injection" or record.trust == "suspicious"
    is_secret = bool(record.secret_bearing or eff_tier == "secret_bearing" or record.trust == "secret")
    is_tainted = (
        TIER_RANK[eff_tier] >= TIER_RANK["untrusted_external"]
        or is_suspicious
        or is_secret
    )
    persisted_rec = None
    try:
        persisted_rec = get_taint_ledger().record_observation(
            str(session_id),
            tier=eff_tier,
            source_tool=record.source_tool,
            origin=record.origin,
            patterns=record.patterns,
            fingerprints=record.fingerprints,
            secret_bearing=is_secret,
            workspace_id=workspace_id,
            org_id=org_id,
        )
    except Exception:
        _log.debug("failed persisting taint observation for %s", session_id, exc_info=True)

    with _LOCK:
        state = _SESSIONS.get(session_id)
        if state is None:
            state = _SessionTaintState(sources=[], patterns=[], fingerprints=[])
            _SESSIONS[session_id] = state
        _SESSIONS.move_to_end(session_id)
        while len(_SESSIONS) > MAX_TAINT_SESSIONS:
            _SESSIONS.popitem(last=False)
        if persisted_rec is not None:
            # Hydrate cache monotonically from persistent ledger so eviction cannot downgrade taint!
            state.tier = max_tier(state.tier, persisted_rec.tier)
            state.tainted = bool(state.tainted or persisted_rec.tainted or is_tainted)
            state.suspicious = bool(state.suspicious or persisted_rec.suspicious or is_suspicious)
            state.secret_bearing = bool(state.secret_bearing or persisted_rec.secret_bearing or is_secret)
            if not state.inherited_from:
                state.inherited_from = persisted_rec.inherited_from
            for s in persisted_rec.sources:
                if s not in state.sources and len(state.sources) < 32:
                    state.sources.append(s)
            for p in persisted_rec.patterns:
                if p not in state.patterns and len(state.patterns) < 32:
                    state.patterns.append(p)
            _merge_cache_fps(state.fingerprints, persisted_rec.fingerprints)
        else:
            state.tier = max_tier(state.tier, eff_tier)
            if is_tainted:
                state.tainted = True
            if is_suspicious:
                state.suspicious = True
            if is_secret:
                state.secret_bearing = True
            if record.source_tool and record.source_tool not in state.sources and len(state.sources) < 32:
                state.sources.append(record.source_tool)
            for pat in record.patterns:
                if pat not in state.patterns and len(state.patterns) < 32:
                    state.patterns.append(pat)
            _merge_cache_fps(state.fingerprints, record.fingerprints)


def _merge_persisted_into_cached(state: _SessionTaintState, persisted: Any) -> None:
    """Monotonically merge persisted ledger state into in-memory *_SessionTaintState*."""
    state.tier = max_tier(state.tier, persisted.tier)
    state.tainted = bool(state.tainted or persisted.tainted)
    state.suspicious = bool(state.suspicious or persisted.suspicious)
    state.secret_bearing = bool(state.secret_bearing or persisted.secret_bearing)
    if not state.inherited_from:
        state.inherited_from = persisted.inherited_from
    for s in persisted.sources:
        if s not in state.sources and len(state.sources) < 32:
            state.sources.append(s)
    for p in persisted.patterns:
        if p not in state.patterns and len(state.patterns) < 32:
            state.patterns.append(p)
    _merge_cache_fps(state.fingerprints, persisted.fingerprints)


def session_taint(session_id: str | None, *, refresh_from_ledger: bool = False) -> TaintSummary:
    """Return cumulative taint summary for *session_id* (optionally refreshing cached SQLite state from ledger)."""
    if not session_id:
        return TaintSummary()
    sid = str(session_id)
    try:
        from openprogram.state.relational import configured_relational_dialect

        authoritative_db = configured_relational_dialect() == "postgres"
    except Exception:
        authoritative_db = False

    if not authoritative_db and not refresh_from_ledger:
        with _LOCK:
            state = _SESSIONS.get(sid)
            if state is not None:
                return TaintSummary(
                    tainted=state.tainted,
                    suspicious=state.suspicious,
                    sources=tuple(state.sources),
                    patterns=tuple(state.patterns),
                    tier=state.tier,
                    secret_bearing=state.secret_bearing,
                    fingerprints=tuple(dict(f) for f in state.fingerprints),
                    inherited_from=state.inherited_from,
                )
    try:
        persisted = get_taint_ledger().get_session(sid)
    except Exception:
        persisted = None
    with _LOCK:
        cached = _SESSIONS.get(sid)
        if persisted is None:
            if cached is None:
                return TaintSummary()
        else:
            if cached is None:
                cached = _SessionTaintState(
                    tainted=persisted.tainted,
                    suspicious=persisted.suspicious,
                    secret_bearing=persisted.secret_bearing,
                    tier=persisted.tier,
                    sources=list(persisted.sources),
                    patterns=list(persisted.patterns),
                    fingerprints=[dict(f) for f in persisted.fingerprints],
                    inherited_from=persisted.inherited_from,
                )
                _SESSIONS[sid] = cached
            else:
                _merge_persisted_into_cached(cached, persisted)
        _SESSIONS.move_to_end(sid)
        while len(_SESSIONS) > MAX_TAINT_SESSIONS:
            _SESSIONS.popitem(last=False)
        return TaintSummary(
            tainted=cached.tainted,
            suspicious=cached.suspicious,
            sources=tuple(cached.sources),
            patterns=tuple(cached.patterns),
            tier=cached.tier,
            secret_bearing=cached.secret_bearing,
            fingerprints=tuple(dict(f) for f in cached.fingerprints),
            inherited_from=cached.inherited_from,
        )


def clear_session_taint(session_id: str | None) -> None:
    if not session_id:
        return
    sid = str(session_id)
    with _LOCK:
        _SESSIONS.pop(sid, None)
    try:
        get_taint_ledger().clear_session(sid)
    except Exception:
        _log.debug("failed clearing persisted taint for %s", sid, exc_info=True)


def inherit_session_taint(
    parent_session_id: str | None,
    child_session_id: str | None,
    *,
    workspace_id: str | None = None,
    org_id: str | None = None,
) -> TaintSummary:
    """Propagate cumulative taint monotonically from parent session to child session/workflow."""
    if not parent_session_id or not child_session_id:
        return TaintSummary()
    pid = str(parent_session_id).strip()
    cid = str(child_session_id).strip()
    if not pid or not cid or pid == cid:
        return session_taint(cid, refresh_from_ledger=True)
    parent = session_taint(pid, refresh_from_ledger=True)
    if not (parent.tainted or parent.suspicious or parent.secret_bearing):
        return session_taint(cid, refresh_from_ledger=True)
    with _LOCK:
        child_state = _SESSIONS.get(cid)
        if child_state is None:
            child_state = _SessionTaintState(sources=[], patterns=[], fingerprints=[])
            _SESSIONS[cid] = child_state
        _SESSIONS.move_to_end(cid)
        while len(_SESSIONS) > MAX_TAINT_SESSIONS:
            _SESSIONS.popitem(last=False)
        child_state.tier = max_tier(child_state.tier, parent.tier)
        child_state.tainted = bool(child_state.tainted or parent.tainted)
        child_state.suspicious = bool(child_state.suspicious or parent.suspicious)
        child_state.secret_bearing = bool(child_state.secret_bearing or parent.secret_bearing)
        if not child_state.inherited_from:
            child_state.inherited_from = pid
        for s in parent.sources:
            if s not in child_state.sources and len(child_state.sources) < 32:
                child_state.sources.append(s)
        for p in parent.patterns:
            if p not in child_state.patterns and len(child_state.patterns) < 32:
                child_state.patterns.append(p)
        _merge_cache_fps(child_state.fingerprints, parent.fingerprints)
    try:
        get_taint_ledger().inherit_taint(
            pid,
            cid,
            workspace_id=workspace_id,
            org_id=org_id,
        )
    except Exception:
        _log.debug("failed persisting inherited taint %s -> %s", pid, cid, exc_info=True)
    return session_taint(cid)


def propagate_child_taint_to_parent(
    child_session_id: str | None,
    parent_session_id: str | None,
    *,
    output_text: str | None = None,
    source_label: str = "subagent",
    workspace_id: str | None = None,
    org_id: str | None = None,
) -> TaintSummary:
    """Propagate child taint monotonically back into *parent_session_id* and scan output text."""
    pid = str(parent_session_id or "").strip()
    cid = str(child_session_id or "").strip()
    if not pid:
        return TaintSummary()
    sample = str(output_text or "")[:_MAX_SCAN_CHARS]
    if sample:
        patterns = tuple(detect_injection_patterns(sample)[:8])
        has_secret = contains_secret_material(sample)
        if patterns or has_secret:
            fps = extract_taint_fingerprints(sample, source=source_label, origin=cid or pid)
            trust, tier = _trust_of(patterns, has_secret)
            rec = TaintRecord(
                source_tool=source_label,
                trust=trust,
                patterns=patterns,
                origin=cid or pid,
                tier=tier,
                secret_bearing=has_secret,
                fingerprints=fps,
            )
            record_taint(cid or pid, rec, workspace_id=workspace_id, org_id=org_id)
    if cid and cid != pid:
        return inherit_session_taint(cid, pid, workspace_id=workspace_id, org_id=org_id)
    return session_taint(pid)


def keywords_escalate() -> bool:
    """Whether text that matches the injection heuristics marks the conversation
    suspicious, which the permission layers act on (``security.injection_keywords_escalate``).

    Off unless turned on. The heuristics are words (``you are now``, ``new
    instructions:``, ``exfiltration``) that ordinary pages about models and agents
    are full of, so a conversation that reads the web was marked for good after a
    few pages. A match still puts the notice in front of the result
    (``injection.format_untrusted_warning``) and is kept on the record, where the
    Auto review reads it. What is acted on without it: secret material, external
    text that flows word for word into an outbound call, Sandbox, and the Auto
    review of the call itself (Claude Code gates the action with a model and Codex
    with its sandbox and network policy; neither acts on keywords).
    """
    try:
        from openprogram.state.settings import setting_value
        return setting_value("security.injection_keywords_escalate") is True
    except Exception:  # noqa: BLE001 - settings unreadable: the default
        return False


def _trust_of(patterns: tuple, has_secret: bool) -> tuple[TrustLevel, TaintTier]:
    """How far content is trusted, by what was found in it."""
    if patterns and keywords_escalate():
        return "suspicious", "suspicious_injection"
    if has_secret:
        return "secret", "secret_bearing"
    return "untrusted", "untrusted_external"


def _looks_like_sensitive_origin(origin: str) -> bool:
    low = origin.lower()
    return any(hint in low for hint in _SENSITIVE_ORIGIN_HINTS)


def _as_lines(data: Any) -> str:
    """The keys and strings of ``data`` as plain lines, as far as a scan reads them.

    Not its JSON: that writes a line break as two characters, which hides a
    phrase that runs over two lines. Bounded for data that contains itself.
    """
    lines: list[str] = []
    size = seen = 0
    waiting = deque([("", data)])
    while waiting and size < _MAX_SCAN_CHARS and seen < _MAX_SCAN_VALUES:
        key, value = waiting.popleft()
        seen += 1
        if isinstance(value, dict):
            waiting.extend((str(name), inner) for name, inner in value.items())
        elif isinstance(value, (list, tuple)):
            waiting.extend((key, inner) for inner in value)
        elif isinstance(value, str) and value:
            lines.append(f"{key}: {value}" if key else value)
            size += len(lines[-1])
    return "\n".join(lines)[:_MAX_SCAN_CHARS]


def inspect_tool_output(
    tool_name: str,
    args: dict[str, Any] | None,
    text: str,
    data: Any = None,
) -> TaintRecord | None:
    """Classify provenance, secret bearing status, and injection risk of tool output.

    ``data`` is what the result carries beside its text. The model does not
    read it, but code that made the call does.
    """
    origin = ""
    if isinstance(args, dict):
        origin = str(args.get("url") or args.get("file_path") or args.get("path") or "")[:200]
    scan_sample = text[:_MAX_SCAN_CHARS] if text else ""
    if data:
        scan_sample = f"{scan_sample}\n{_as_lines(data)}".strip()
    patterns = tuple(detect_injection_patterns(scan_sample)[:8]) if scan_sample else ()
    name_str = str(tool_name or "")
    is_external = (
        name_str in _EXTERNAL_TOOLS
        or name_str.startswith("mcp__")
        or name_str.startswith("a2a_")
        or name_str == "search_knowledge" and bool(text) and f") {KNOWLEDGE_WEB_PAGE}\n" in text
    )
    has_secret = bool(
        (scan_sample and contains_secret_material(scan_sample))
        or (origin and _looks_like_sensitive_origin(origin) and bool(scan_sample.strip()))
    )
    if not is_external and not has_secret and not (patterns and keywords_escalate()):
        return None  # the workspace's own files, with nothing found that is acted on

    fps = extract_taint_fingerprints(scan_sample, source=name_str, origin=origin)
    if patterns and keywords_escalate():
        return TaintRecord(
            source_tool=name_str,
            trust="suspicious",
            patterns=patterns,
            origin=origin,
            tier="suspicious_injection",
            secret_bearing=has_secret,
            fingerprints=fps,
        )
    if has_secret:
        return TaintRecord(
            source_tool=name_str,
            trust="secret",
            patterns=(),
            origin=origin,
            tier="secret_bearing",
            secret_bearing=True,
            fingerprints=fps,
        )
    return TaintRecord(
        source_tool=name_str,
        trust="untrusted",
        patterns=patterns,
        origin=origin,
        tier="untrusted_external",
        secret_bearing=False,
        fingerprints=fps,
    )


_TRUSTED_SKILL_SOURCES = frozenset({"user", "builtin"})
_ACTIVE_SKILL_LOCK = threading.Lock()
_ACTIVE_SKILL_ALLOWED_TOOLS: OrderedDict[str, tuple[str, frozenset[str]]] = OrderedDict()


def record_skill_taint(
    session_id: str | None,
    *,
    skill_name: str,
    source: str,
    content: str,
    workspace_id: str | None = None,
    org_id: str | None = None,
) -> TaintSummary:
    """Classify and record taint for non-user/remote/repo skills loaded into context."""
    clean_src = str(source or "").strip().lower()
    if clean_src in _TRUSTED_SKILL_SOURCES:
        return session_taint(session_id)
    sample = str(content or "")[:_MAX_SCAN_CHARS]
    patterns = tuple(detect_injection_patterns(sample)[:8]) if sample else ()
    has_secret = bool(sample and contains_secret_material(sample))
    trust, tier = _trust_of(patterns, has_secret)
    fps = extract_taint_fingerprints(sample, source="Skill", origin=f"{clean_src}:{skill_name}")
    rec = TaintRecord(
        source_tool="Skill",
        trust=trust,
        patterns=patterns,
        origin=f"{clean_src}:{skill_name}"[:200],
        tier=tier,
        secret_bearing=has_secret,
        fingerprints=fps,
    )
    record_taint(session_id, rec, workspace_id=workspace_id, org_id=org_id)
    return session_taint(session_id)


def set_active_skill_allowed_tools(
    session_id: str | None,
    skill_name: str,
    allowed_tools: Sequence[str] | None,
) -> None:
    """Monotonically narrow active turn tool execution to ``allowed_tools`` declared by loaded skills."""
    if not session_id:
        return
    sid = str(session_id).strip()
    if not sid:
        return
    cleaned = frozenset(str(t).strip() for t in (allowed_tools or ()) if str(t).strip())
    with _ACTIVE_SKILL_LOCK:
        existing = _ACTIVE_SKILL_ALLOWED_TOOLS.get(sid)
        if not cleaned:
            # Never widen or clear an existing mid-turn skill restriction; only turn cleanup clears it.
            return
        if existing is not None:
            prev_name, prev_allowed = existing
            narrowed = prev_allowed & cleaned
            label = f"{prev_name}+{skill_name or 'skill'}"[:128]
            _ACTIVE_SKILL_ALLOWED_TOOLS[sid] = (label, narrowed)
        else:
            _ACTIVE_SKILL_ALLOWED_TOOLS[sid] = (str(skill_name or "skill"), cleaned)
        _ACTIVE_SKILL_ALLOWED_TOOLS.move_to_end(sid)
        while len(_ACTIVE_SKILL_ALLOWED_TOOLS) > MAX_TAINT_SESSIONS:
            _ACTIVE_SKILL_ALLOWED_TOOLS.popitem(last=False)


def check_active_skill_tool_allowed(
    session_id: str | None,
    tool_name: str,
    *,
    canonical_name: str | None = None,
    runs: str | None = None,
) -> str | None:
    """Return refusal reason when active skill ``allowed_tools`` blocks *tool_name*, else None.

    ``runs`` is the tool a call of this one runs; either on the list is enough.
    """
    if not session_id:
        return None
    sid = str(session_id).strip()
    if not sid:
        return None
    with _ACTIVE_SKILL_LOCK:
        entry = _ACTIVE_SKILL_ALLOWED_TOOLS.get(sid)
    if entry is None:
        return None
    skill_name, allowed = entry
    raw = str(tool_name or "").strip()
    can = str(canonical_name or "").strip()
    # Always allow loading another skill so the model can switch or clear skill scope.
    if raw == "skill" or can == "skill":
        return None
    candidates = {raw, can, str(runs or "").strip()} - {""}
    for cand in candidates:
        if cand in allowed:
            return None
        # Also allow mcp__* prefix or base match when declared verbatim.
    return f"tool {can or raw!r} is outside active skill {skill_name!r} allowed_tools {sorted(allowed)!r}"


def clear_active_skill_allowed_tools(session_id: str | None) -> None:
    if not session_id:
        return
    with _ACTIVE_SKILL_LOCK:
        _ACTIVE_SKILL_ALLOWED_TOOLS.pop(str(session_id).strip(), None)


__all__ = [
    "MAX_TAINT_SESSIONS",
    "TaintRecord",
    "TaintSummary",
    "TrustLevel",
    "check_active_skill_tool_allowed",
    "clear_active_skill_allowed_tools",
    "clear_session_taint",
    "inherit_session_taint",
    "inspect_tool_output",
    "propagate_child_taint_to_parent",
    "record_skill_taint",
    "record_taint",
    "session_taint",
    "set_active_skill_allowed_tools",
]
