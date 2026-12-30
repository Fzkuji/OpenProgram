"""Opt-in post-turn skill evolution with cache-safe fork review and static scanner gating.

After complex multi-tool turns (when ``skills.auto_evolve`` is enabled and tool
count meets ``skills.auto_evolve_min_tools``), schedules a non-blocking
background review that reuses OpenProgram's cache-safe fork pattern
(``runtime.context.compaction.fork``) so the conversation's prompt cache is
read instead of invalidated and the foreground turn is never stalled.

Safety invariants:
- Opt-in only (``skills.auto_evolve`` defaults to ``False``).
- Proposed skills and patches are staged under ``<state>/skill-drafts/``,
  strictly outside all active skill loader directories — NEVER silently
  activated.
- Executable companion scripts are forbidden in auto-evolved drafts.
- Every drafted skill MUST pass ``state.safeguards.skill_scanner`` with zero
  ``block`` findings before being staged AND again before human approval
  promotes it into ``~/.openprogram/skills/``.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import importlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from openprogram.host._platform.filesystem import (
    name_kept_by_windows,
    remove_tree,
    replace_file,
    write_json_atomic,
)
from openprogram.runtime.conversation import side_work
from openprogram.state.files.frontmatter import dump_frontmatter
from openprogram.state.files.text_encoding import text_sha256
from openprogram.state.safeguards.skill_scanner import (
    ScanReport,
    SecurityScanBlockedError,
    evaluate_scan_policy,
    scan_directory,
    scan_text,
)

from . import loader

_log = logging.getLogger(__name__)

_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_DEVICE_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
_MAX_WORKERS = 2
_MAX_BODY_CHARS = 32_000
_MAX_DESC_CHARS = 400
_FORK_OUTPUT_TOKENS = 2048
_FORK_IDLE_S = 60.0

_EVOLUTION_PROMPT = """Review the completed multi-tool workflow above and decide whether it captures a reusable, non-trivial engineering or operational procedure worth drafting as a skill (or patching an existing skill).

Return ONLY a JSON object with this schema (no markdown fences, no tool calls):
{
  "should_evolve": true | false,
  "action": "create" | "patch",
  "name": "lowercase/slug-name",
  "target_skill": "",
  "description": "Concise one-line description of when to use this skill",
  "category": "optional-category",
  "rationale": "Why this procedure is reusable",
  "body": "Markdown instructions (headings, steps, verification checks). Never include secrets, credentials, or dangerous shell commands."
}

Set "should_evolve": false when the turn was one-off, trivial, failed, or already well-covered.
Do not propose executable scripts; return declarative Markdown instructions only."""


@dataclass(frozen=True)
class SkillDraftProposal:
    """Candidate skill creation or patch produced by post-turn review."""

    name: str
    description: str
    body: str
    action: str = "create"  # "create" | "patch"
    target_skill: str = ""
    category: str = ""
    rationale: str = ""
    extra_files: Mapping[str, str] | None = None


@dataclass(frozen=True)
class SkillDraft:
    """A staged skill draft waiting for explicit user review."""

    draft_id: str
    name: str
    action: str
    target_skill: str
    description: str
    category: str
    rationale: str
    session_id: str
    anchor_id: str
    tool_count: int
    tool_names: tuple[str, ...]
    used_fork: bool
    status: str  # "pending" | "approved" | "rejected"
    sha256: str
    skill_path: str
    meta_path: str
    scan_report: dict[str, Any]
    created_at: float
    updated_at: float
    reviewed_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["tool_names"] = list(self.tool_names)
        return d


@dataclass(frozen=True)
class EvolutionOutcome:
    """Result of evaluating one completed turn for skill evolution."""

    status: str  # "disabled" | "below_threshold" | "no_proposal" | "blocked_by_scanner" | "rejected_invalid" | "staged" | "no_fork_source" | "error"
    draft: SkillDraft | None = None
    scan_report: ScanReport | None = None
    reason: str = ""
    used_fork: bool = False


ProposerFn = Callable[[dict[str, Any]], SkillDraftProposal | Mapping[str, Any] | None]


# ---------------------------------------------------------------------------
# Paths & live settings
# ---------------------------------------------------------------------------

def drafts_dir() -> Path:
    """Staging directory outside all active skill loader roots."""
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "skill-drafts"


def is_auto_evolve_enabled() -> bool:
    try:
        from openprogram.state.settings import setting_value

        return bool(setting_value("skills.auto_evolve"))
    except Exception:
        return False


def auto_evolve_min_tools() -> int:
    try:
        from openprogram.state.settings import setting_value

        val = int(setting_value("skills.auto_evolve_min_tools") or 6)
        return max(1, min(100, val))
    except Exception:
        return 6


# ---------------------------------------------------------------------------
# Validation & rendering
# ---------------------------------------------------------------------------

def normalize_skill_slug(raw_name: str) -> str:
    """Validate and normalize a hierarchical skill name (1–3 safe lowercase segments)."""
    raw = str(raw_name or "").strip().strip("/").replace("\\", "/")
    if not raw or "\x00" in raw:
        raise ValueError("skill name must be non-empty")
    parts = [p for p in raw.split("/") if p]
    if not parts or len(parts) > 3:
        raise ValueError(f"skill name must have 1 to 3 segments: {raw_name!r}")
    normalized: list[str] = []
    for seg in parts:
        if seg in (".", "..") or seg.startswith("."):
            raise ValueError(f"unsafe skill name segment: {seg!r}")
        cleaned = re.sub(r"[^a-z0-9_-]+", "-", seg.lower()).strip("-_")[:64].strip("-_")
        if not cleaned or not _SEGMENT_RE.fullmatch(cleaned):
            raise ValueError(f"invalid skill name segment: {seg!r}")
        if cleaned in _DEVICE_NAMES or name_kept_by_windows(cleaned) != cleaned:
            raise ValueError(f"reserved or non-portable skill name segment: {seg!r}")
        normalized.append(cleaned)
    return "/".join(normalized)


def render_draft_skill_md(proposal: SkillDraftProposal, *, normalized_name: str) -> str:
    """Render a clean declarative ``SKILL.md`` for ``proposal``."""
    desc = " ".join(str(proposal.description or "").split())[:_MAX_DESC_CHARS]
    if not desc:
        raise ValueError("skill draft requires a non-empty description")
    body = str(proposal.body or "").strip()
    if not body:
        raise ValueError("skill draft requires a non-empty markdown body")
    if len(body) > _MAX_BODY_CHARS:
        body = body[:_MAX_BODY_CHARS].rstrip()
    fm: dict[str, Any] = {
        "name": normalized_name,
        "description": desc,
    }
    if proposal.category and str(proposal.category).strip():
        fm["category"] = " ".join(str(proposal.category).split())[:64]
    fm["version"] = "1"
    return dump_frontmatter(fm, body + "\n")


def _coerce_proposal(raw: SkillDraftProposal | Mapping[str, Any] | None) -> SkillDraftProposal | None:
    if raw is None:
        return None
    if isinstance(raw, SkillDraftProposal):
        return raw
    if not isinstance(raw, Mapping):
        return None
    if raw.get("should_evolve") is False:
        return None
    name = str(raw.get("name") or raw.get("target_skill") or "").strip()
    desc = str(raw.get("description") or "").strip()
    body = str(raw.get("body") or "").strip()
    if not name or not desc or not body:
        return None
    action = str(raw.get("action") or "create").strip().lower()
    if action not in ("create", "patch"):
        action = "create"
    extra = raw.get("extra_files")
    return SkillDraftProposal(
        name=name,
        description=desc,
        body=body,
        action=action,
        target_skill=str(raw.get("target_skill") or "").strip(),
        category=str(raw.get("category") or "").strip(),
        rationale=str(raw.get("rationale") or "").strip()[:500],
        extra_files=dict(extra) if isinstance(extra, Mapping) else None,
    )


def _extract_json_object(text: str) -> dict[str, Any] | None:
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```\s*$", "", cleaned).strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# Cache-safe fork proposal (reuses cached prefix without breaking cache)
# ---------------------------------------------------------------------------

def _existing_skill_names() -> list[str]:
    try:
        return [s.name for s in loader.list_skills()][:60]
    except Exception:
        return []


def _build_fork_prompt(tool_names: Sequence[str], existing_skills: Sequence[str]) -> str:
    tools_str = ", ".join(dict.fromkeys(str(t) for t in tool_names if t)) or "(none)"
    existing_str = ", ".join(existing_skills[:30]) or "(none)"
    return (
        f"{_EVOLUTION_PROMPT}\n\n"
        f"Tools used in this turn ({len(tool_names)} calls): {tools_str}\n"
        f"Existing installed skills: {existing_str}"
    )


async def _propose_via_fork_async(
    *,
    session_id: str,
    anchor_id: str,
    tool_names: Sequence[str],
) -> tuple[SkillDraftProposal | None, bool, str]:
    """Ask the conversation's cached fork prefix whether to draft a skill.

    Never mutates ``source.context`` or invalidates the conversation's prompt
    cache; returns ``(proposal, used_fork, reason)``.
    """
    from openprogram.models.providers.types import (
        SimpleStreamOptions,
        TextContent,
        ToolCall,
        UserMessage,
    )
    from openprogram.models.usage import usage_scope
    from openprogram.models.usage.event import CALL_KIND_SIDE_QUESTION

    fork = await asyncio.to_thread(
        importlib.import_module, "openprogram.runtime.context.compaction.fork"
    )
    bounded_summary = await asyncio.to_thread(
        importlib.import_module, "openprogram.runtime.context.compaction.bounded_summary"
    )

    source = fork.last_request(session_id, anchor_id)
    if source is None or source.model is None:
        return None, False, "no_fork_source"
    model = source.model
    if not fork._is_cache_fresh(source, model):
        return None, False, "fork_cache_expired"

    prompt_text = _build_fork_prompt(tool_names, _existing_skill_names())
    # Copy the context immutably with one appended user review prompt, preserving
    # the exact cached system prompt, tools, and prior message prefix.
    forked_context = source.context.model_copy(
        update={
            "messages": [
                *source.context.messages,
                UserMessage(
                    content=[TextContent(text=prompt_text)],
                    timestamp=int(time.time() * 1000),
                ),
            ]
        }
    )
    opts_extra = dict(source.options) if isinstance(source.options, dict) else {}
    thinking = fork._thinking_to_repeat(source, model)
    repeated = fork._options_to_repeat(source, model)
    session_key = getattr(source.sent, "session_id", None) or source.session_id
    output_cap = min(_FORK_OUTPUT_TOKENS, int(getattr(model, "max_tokens", _FORK_OUTPUT_TOKENS) or _FORK_OUTPUT_TOKENS))
    options = SimpleStreamOptions(
        max_tokens=output_cap,
        session_id=session_key,
        **{**opts_extra, **thinking, **repeated},
    )
    with usage_scope(call_kind=CALL_KIND_SIDE_QUESTION, session_id=session_id):
        response = await bounded_summary.summary_reply(model, forked_context, options, idle_s=_FORK_IDLE_S)

    if getattr(response, "stop_reason", "") in ("error", "aborted"):
        return None, True, f"fork_reply_{getattr(response, 'stop_reason', 'error')}"
    content = getattr(response, "content", None) or []
    if any(isinstance(block, ToolCall) for block in content):
        return None, True, "fork_reply_tool_call_ignored"
    text = "\n".join(b.text for b in content if isinstance(b, TextContent)).strip()
    parsed = _extract_json_object(text)
    if parsed is None:
        return None, True, "no_valid_json_proposal"
    proposal = _coerce_proposal(parsed)
    if proposal is None:
        return None, True, "no_proposal"
    return proposal, True, "ok"


# ---------------------------------------------------------------------------
# Staging, scanner enforcement, and review lifecycle
# ---------------------------------------------------------------------------

def stage_draft(
    proposal: SkillDraftProposal | Mapping[str, Any],
    *,
    session_id: str = "",
    anchor_id: str = "",
    tool_count: int = 0,
    tool_names: Sequence[str] = (),
    used_fork: bool = False,
) -> EvolutionOutcome:
    """Validate, scan, and stage a proposed skill draft into ``<state>/skill-drafts/``.

    NEVER writes into active skill directories and NEVER stages executable
    scripts or drafts with any ``block`` static security finding.
    """
    coerced = _coerce_proposal(proposal)
    if coerced is None:
        return EvolutionOutcome(status="no_proposal", reason="empty or declined proposal", used_fork=used_fork)

    # Forbid executable scripts or companion files in auto-evolved drafts.
    if coerced.extra_files:
        return EvolutionOutcome(
            status="rejected_invalid",
            reason="auto-evolved drafts may not include executable scripts or extra files",
            used_fork=used_fork,
        )

    try:
        norm_name = normalize_skill_slug(coerced.name)
        rendered = render_draft_skill_md(coerced, normalized_name=norm_name)
    except ValueError as exc:
        return EvolutionOutcome(status="rejected_invalid", reason=str(exc), used_fork=used_fork)

    # Mandatory static security scan: ALWAYS strictly blocks on any block finding.
    report = scan_text(rendered, filename="SKILL.md", trust_tier="staged")
    if report.verdict == "block":
        evaluate_scan_policy(
            report,
            kind="skill_draft",
            subject=norm_name,
            policy="block",
            force=False,
        )
        return EvolutionOutcome(
            status="blocked_by_scanner",
            scan_report=report,
            reason=report.summary(),
            used_fork=used_fork,
        )
    if report.verdict == "warn":
        evaluate_scan_policy(
            report,
            kind="skill_draft",
            subject=norm_name,
            policy="warn",
            force=False,
        )

    now = time.time()
    slug_flat = norm_name.replace("/", "__")
    draft_id = f"{int(now)}-{slug_flat}-{secrets.token_hex(4)}"
    root = drafts_dir()
    folder = root / draft_id
    folder.mkdir(parents=True, exist_ok=True)

    skill_md = folder / "SKILL.md"
    tmp_md = folder / f".SKILL.md.{os.getpid()}.tmp"
    tmp_md.write_text(rendered, encoding="utf-8", newline="\n")
    replace_file(tmp_md, skill_md)

    sha = text_sha256(rendered)
    meta_path = folder / "meta.json"
    meta = {
        "draft_id": draft_id,
        "name": norm_name,
        "action": coerced.action,
        "target_skill": coerced.target_skill if coerced.action == "patch" else "",
        "description": " ".join(coerced.description.split())[:_MAX_DESC_CHARS],
        "category": coerced.category,
        "rationale": coerced.rationale,
        "session_id": session_id,
        "anchor_id": anchor_id,
        "tool_count": int(tool_count),
        "tool_names": list(dict.fromkeys(str(t) for t in tool_names if t)),
        "used_fork": bool(used_fork),
        "status": "pending",
        "sha256": sha,
        "skill_path": str(skill_md),
        "meta_path": str(meta_path),
        "scan_report": report.to_dict(),
        "created_at": now,
        "updated_at": now,
        "reviewed_reason": "",
    }
    write_json_atomic(meta_path, meta)

    draft = _draft_from_meta(meta)
    try:
        from openprogram.state import event_sink

        event_sink.emit_safe(
            "skills.draft_staged",
            "skills.evolution",
            {
                "draft_id": draft.draft_id,
                "name": draft.name,
                "action": draft.action,
                "verdict": report.verdict,
                "session_id": session_id,
            },
        )
    except Exception:
        _log.debug("failed emitting skills.draft_staged event", exc_info=True)
    return EvolutionOutcome(status="staged", draft=draft, scan_report=report, used_fork=used_fork)


def _draft_from_meta(data: Mapping[str, Any]) -> SkillDraft:
    return SkillDraft(
        draft_id=str(data.get("draft_id") or ""),
        name=str(data.get("name") or ""),
        action=str(data.get("action") or "create"),
        target_skill=str(data.get("target_skill") or ""),
        description=str(data.get("description") or ""),
        category=str(data.get("category") or ""),
        rationale=str(data.get("rationale") or ""),
        session_id=str(data.get("session_id") or ""),
        anchor_id=str(data.get("anchor_id") or ""),
        tool_count=int(data.get("tool_count") or 0),
        tool_names=tuple(str(x) for x in (data.get("tool_names") or ())),
        used_fork=bool(data.get("used_fork")),
        status=str(data.get("status") or "pending"),
        sha256=str(data.get("sha256") or ""),
        skill_path=str(data.get("skill_path") or ""),
        meta_path=str(data.get("meta_path") or ""),
        scan_report=dict(data.get("scan_report") or {}),
        created_at=float(data.get("created_at") or 0.0),
        updated_at=float(data.get("updated_at") or 0.0),
        reviewed_reason=str(data.get("reviewed_reason") or ""),
    )


def _safe_draft_folder(draft_id: str) -> Path:
    did = str(draft_id or "").strip()
    if not did or "/" in did or "\\" in did or ".." in did or did.startswith("."):
        raise ValueError(f"invalid draft_id: {draft_id!r}")
    base = drafts_dir().resolve()
    folder = (base / did).resolve()
    if folder.parent != base:
        raise ValueError(f"draft_id escapes drafts directory: {draft_id!r}")
    return folder


def list_drafts(*, status: str | None = "pending") -> list[SkillDraft]:
    """List staged skill drafts, newest first. Pass ``status=None`` for all statuses."""
    root = drafts_dir()
    if not root.is_dir():
        return []
    out: list[SkillDraft] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        meta_path = child / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        draft = _draft_from_meta(data)
        if status is not None and draft.status != status:
            continue
        out.append(draft)
    out.sort(key=lambda d: d.created_at, reverse=True)
    return out


def get_draft(draft_id: str) -> SkillDraft | None:
    try:
        folder = _safe_draft_folder(draft_id)
    except ValueError:
        return None
    meta_path = folder / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _draft_from_meta(data) if isinstance(data, dict) else None


def approve_draft(
    draft_id: str,
    *,
    target_root: Path | None = None,
    overwrite: bool = False,
) -> Path:
    """Promote a reviewed draft into ``~/.openprogram/skills/`` after re-scanning.

    Raises :class:`SecurityScanBlockedError` if the draft directory contains
    any ``block`` finding or unauthorized non-markdown script files.
    """
    folder = _safe_draft_folder(draft_id)
    meta_path = folder / "meta.json"
    skill_src = folder / "SKILL.md"
    if not meta_path.is_file() or not skill_src.is_file():
        raise FileNotFoundError(f"skill draft not found: {draft_id}")

    # Refuse any extra files beyond SKILL.md and meta.json (prevents smuggled scripts).
    for entry in folder.iterdir():
        if entry.name not in ("SKILL.md", "meta.json"):
            raise PermissionError(f"unexpected file in skill draft {draft_id!r}: {entry.name}")

    # Re-scan draft directory strictly before promotion.
    report = scan_directory(folder, trust_tier="staged")
    if report.verdict == "block":
        evaluate_scan_policy(report, kind="skill_draft", subject=draft_id, policy="block", force=False)
        raise SecurityScanBlockedError(report, f"cannot approve draft {draft_id!r}: {report.summary()}")

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if str(meta.get("status") or "") == "rejected":
        raise ValueError(f"cannot approve rejected skill draft: {draft_id!r}")
    norm_name = normalize_skill_slug(str(meta.get("name") or ""))
    dest_root = (target_root or loader.user_dir()).resolve()
    dest_dir = (dest_root / Path(*norm_name.split("/"))).resolve()
    if not dest_dir.is_relative_to(dest_root) or dest_dir == dest_root:
        raise ValueError(f"destination escapes skills directory: {norm_name!r}")
    dest_md = dest_dir / "SKILL.md"
    if dest_md.exists() and not overwrite and str(meta.get("action") or "create") != "patch":
        raise FileExistsError(f"skill already exists at {dest_md}; pass overwrite=True to replace")

    content = skill_src.read_text(encoding="utf-8")
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp_dest = dest_dir / f".SKILL.md.{os.getpid()}.tmp"
    tmp_dest.write_text(content, encoding="utf-8", newline="\n")
    replace_file(tmp_dest, dest_md)

    meta["status"] = "approved"
    meta["updated_at"] = time.time()
    meta["promoted_path"] = str(dest_md)
    write_json_atomic(meta_path, meta)
    try:
        loader._roots_changed()
    except Exception:
        _log.debug("failed signaling skill roots change after draft approval", exc_info=True)
    return dest_md


def reject_draft(draft_id: str, *, reason: str = "", delete_files: bool = False) -> bool:
    """Reject a staged draft (marking it rejected or deleting its staging folder)."""
    try:
        folder = _safe_draft_folder(draft_id)
    except ValueError:
        return False
    meta_path = folder / "meta.json"
    if not meta_path.is_file():
        return False
    if delete_files:
        remove_tree(folder, ignore_errors=True)
        return True
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["status"] = "rejected"
    meta["updated_at"] = time.time()
    meta["reviewed_reason"] = str(reason or "")[:240]
    write_json_atomic(meta_path, meta)
    return True


# ---------------------------------------------------------------------------
# Synchronous evaluation & non-blocking post-turn scheduling
# ---------------------------------------------------------------------------

def _tool_call_names(tool_calls: Sequence[Any] | None) -> list[str]:
    names: list[str] = []
    for item in tool_calls or ():
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, Mapping):
            n = item.get("name") or item.get("tool") or item.get("tool_name")
            if n:
                names.append(str(n))
        else:
            n = getattr(item, "name", None) or getattr(item, "tool", None)
            if n:
                names.append(str(n))
    return names


def evolve_from_turn(
    *,
    session_id: str,
    anchor_id: str = "",
    tool_calls: Sequence[Any] = (),
    final_text: str = "",
    proposer: ProposerFn | None = None,
    ignore_setting: bool = False,
    min_tools_override: int | None = None,
) -> EvolutionOutcome:
    """Evaluate a completed turn and stage a scanned draft if warranted."""
    if not ignore_setting and not is_auto_evolve_enabled():
        return EvolutionOutcome(status="disabled", reason="skills.auto_evolve is off")
    names = _tool_call_names(tool_calls)
    threshold = auto_evolve_min_tools() if min_tools_override is None else max(1, int(min_tools_override))
    if len(names) < threshold:
        return EvolutionOutcome(
            status="below_threshold",
            reason=f"tool calls ({len(names)}) below threshold ({threshold})",
        )

    used_fork = False
    proposal: SkillDraftProposal | None = None
    if proposer is not None:
        raw = proposer({
            "session_id": session_id,
            "anchor_id": anchor_id,
            "invoked_tools": list(tool_calls),
            "tool_names": names,
            "final_text": final_text,
        })
        proposal = _coerce_proposal(raw)
    else:
        if not session_id or not anchor_id:
            return EvolutionOutcome(status="no_fork_source", reason="missing session_id or anchor_id")
        try:
            proposal, used_fork, reason = asyncio.run(
                _propose_via_fork_async(
                    session_id=session_id,
                    anchor_id=anchor_id,
                    tool_names=names,
                )
            )
        except Exception as exc:
            _log.debug("post-turn skill evolution fork failed for %s", session_id, exc_info=True)
            return EvolutionOutcome(status="error", reason=f"{type(exc).__name__}: {exc}", used_fork=used_fork)
        if proposal is None:
            status = "no_fork_source" if reason in ("no_fork_source", "fork_cache_expired") else "no_proposal"
            return EvolutionOutcome(status=status, reason=reason, used_fork=used_fork)

    if proposal is None:
        return EvolutionOutcome(status="no_proposal", reason="proposer returned no draft", used_fork=used_fork)

    return stage_draft(
        proposal,
        session_id=session_id,
        anchor_id=anchor_id,
        tool_count=len(names),
        tool_names=names,
        used_fork=used_fork,
    )


_LOCK = threading.Lock()
_IN_FLIGHT_SESSIONS: set[str] = set()
_ACTIVE_THREADS = 0


def maybe_schedule_after_turn(
    *,
    req: Any,
    anchor_id: str | None,
    assistant_msg_id: str | None = None,
    tool_calls: Sequence[Any] = (),
    final_text: str = "",
) -> bool:
    """Opt-in non-blocking trigger called after a durable turn completes.

    Returns ``True`` if a background evolution review was scheduled, else
    ``False``. Never raises and never stalls the foreground turn.
    """
    del assistant_msg_id
    if not anchor_id or not side_work.allowed() or not is_auto_evolve_enabled():
        return False
    if getattr(req, "background", False) or any(
        getattr(req, attr, None) for attr in ("spawn_caller", "scheduled_task", "automation")
    ):
        return False
    session_id = str(getattr(req, "session_id", "") or "")
    if not session_id:
        return False

    names = _tool_call_names(tool_calls)
    if len(names) < auto_evolve_min_tools():
        return False

    try:
        from openprogram.runtime.context.session_database import default_db

        if (default_db().get_session(session_id) or {}).get("private"):
            return False
    except Exception:
        # Fail closed on private-session check errors so private turns never leak into drafts.
        _log.debug("private session check failed; skipping skill evolution for %s", session_id, exc_info=True)
        return False

    global _ACTIVE_THREADS
    with _LOCK:
        if session_id in _IN_FLIGHT_SESSIONS or _ACTIVE_THREADS >= _MAX_WORKERS:
            return False
        _IN_FLIGHT_SESSIONS.add(session_id)
        _ACTIVE_THREADS += 1

    @side_work.ends_with_worker
    def _worker() -> None:
        global _ACTIVE_THREADS
        try:
            evolve_from_turn(
                session_id=session_id,
                anchor_id=str(anchor_id),
                tool_calls=names,
                final_text=final_text,
            )
        except Exception:
            _log.debug("background skill evolution failed for session %s", session_id, exc_info=True)
        finally:
            with _LOCK:
                _IN_FLIGHT_SESSIONS.discard(session_id)
                _ACTIVE_THREADS = max(0, _ACTIVE_THREADS - 1)

    try:
        threading.Thread(target=_worker, name="openprogram-skill-evolution", daemon=True).start()
        return True
    except RuntimeError:
        with _LOCK:
            _IN_FLIGHT_SESSIONS.discard(session_id)
            _ACTIVE_THREADS = max(0, _ACTIVE_THREADS - 1)
        return False


__all__ = [
    "EvolutionOutcome",
    "SkillDraft",
    "SkillDraftProposal",
    "approve_draft",
    "auto_evolve_min_tools",
    "drafts_dir",
    "evolve_from_turn",
    "get_draft",
    "is_auto_evolve_enabled",
    "list_drafts",
    "maybe_schedule_after_turn",
    "normalize_skill_slug",
    "reject_draft",
    "render_draft_skill_md",
    "stage_draft",
]
