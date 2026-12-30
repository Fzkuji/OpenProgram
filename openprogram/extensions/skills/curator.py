"""Idle skill curator: usage analytics, overlap detection, and reversible archiving.

Analyzes ``~/.openprogram/skills/invoke_log.jsonl`` alongside installed skill
metadata to compute invocation frequency, recency, and staleness, detect
duplicate/overlapping skill descriptions, and support safe reversible archiving
into ``~/.openprogram/skill-archive/`` without ever deleting user files
destructively.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import logging
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, Mapping, Sequence

from openprogram.host._platform.filesystem import (
    deep_directory,
    filesystem_path,
    move_folder,
    remove_tree,
    replace_file,
    write_json_atomic,
)
from openprogram.state.files.text_encoding import text_sha256
from openprogram.state.safeguards.skill_scanner import (
    SecurityScanBlockedError,
    evaluate_scan_policy,
    get_install_scan_policy,
    scan_directory,
)

from . import loader, tool as skill_tool

_log = logging.getLogger(__name__)

_DEFAULT_STALE_DAYS = 45
_DEFAULT_OVERLAP_THRESHOLD = 0.60
_IDLE_CURATION_INTERVAL_S = 24 * 3600.0
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in",
    "into", "is", "it", "of", "on", "or", "that", "the", "this", "to",
    "use", "using", "when", "with", "your", "you", "skill", "skills",
    "helper", "tool", "tools", "task", "tasks",
})
_WORD_RE = re.compile(r"[a-z0-9]{2,}|[\u4e00-\u9fff]+")
_ARCHIVABLE_SOURCES = frozenset({"user", "remote-cache"})


@dataclass(frozen=True)
class SkillUsageStats:
    """Aggregated invocation metrics for one skill from ``invoke_log.jsonl``."""

    skill_name: str
    invocation_count: int = 0
    first_invoked_at: float | None = None
    last_invoked_at: float | None = None
    days_since_last_use: float | None = None
    recent_30d_count: int = 0
    sources: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["sources"] = list(self.sources)
        return d


@dataclass(frozen=True)
class CurationRecommendation:
    """Single actionable curation recommendation (non-destructive)."""

    kind: str  # "stale" | "unused" | "overlap"
    skill_name: str
    source: str
    reason: str
    suggested_action: str  # "archive" | "merge_or_archive"
    days_inactive: float | None = None
    invocation_count: int = 0
    related_skills: tuple[str, ...] = ()
    similarity: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["related_skills"] = list(self.related_skills)
        return d


@dataclass(frozen=True)
class CurationReport:
    """Structured snapshot of skill utilization and curation recommendations."""

    generated_at: float
    stale_days: int
    total_skills: int
    analyzed_skills: int
    usage_stats: dict[str, SkillUsageStats]
    recommendations: tuple[CurationRecommendation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "stale_days": self.stale_days,
            "total_skills": self.total_skills,
            "analyzed_skills": self.analyzed_skills,
            "usage_stats": {k: v.to_dict() for k, v in sorted(self.usage_stats.items())},
            "recommendations": [r.to_dict() for r in self.recommendations],
        }


@dataclass(frozen=True)
class ArchivedSkill:
    """Metadata record for a reversibly archived skill."""

    archive_id: str
    name: str
    source: str
    original_path: str
    archive_path: str
    archived_at: float
    reason: str
    sha256: str
    had_directory: bool
    files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["files"] = list(self.files)
        return d


# ---------------------------------------------------------------------------
# Paths & live settings
# ---------------------------------------------------------------------------

def archive_dir() -> Path:
    """Reversible skill archive root outside all active skill loader sources."""
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "skill-archive"


def report_path() -> Path:
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "skills_curation_report.json"


def is_curator_enabled() -> bool:
    try:
        from openprogram.state.settings import setting_value

        return bool(setting_value("skills.curator_enabled"))
    except Exception:
        return False


def curator_stale_days() -> int:
    try:
        from openprogram.state.settings import setting_value

        val = int(setting_value("skills.curator_stale_days") or _DEFAULT_STALE_DAYS)
        return max(1, min(3650, val))
    except Exception:
        return _DEFAULT_STALE_DAYS


# ---------------------------------------------------------------------------
# Invocation log analysis
# ---------------------------------------------------------------------------

def analyze_invoke_log(
    log_path: Path | None = None,
    *,
    now: float | None = None,
) -> dict[str, SkillUsageStats]:
    """Compute per-skill invocation count, recency, and staleness from ``invoke_log.jsonl``."""
    target = Path(log_path) if log_path is not None else skill_tool._log_path()
    current = time.time() if now is None else float(now)
    cutoff_30d = current - 30 * 86400.0
    if not target.is_file():
        return {}

    agg: dict[str, dict[str, Any]] = {}
    try:
        raw_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}

    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("skill") or "").strip()
        if not name:
            continue
        try:
            ts = float(row.get("ts"))
        except (TypeError, ValueError):
            continue
        if ts <= 0:
            continue
        src = str(row.get("source") or "").strip()
        entry = agg.get(name)
        if entry is None:
            entry = {
                "count": 0,
                "first": ts,
                "last": ts,
                "recent_30d": 0,
                "sources": [],
            }
            agg[name] = entry
        entry["count"] += 1
        if ts < entry["first"]:
            entry["first"] = ts
        if ts > entry["last"]:
            entry["last"] = ts
        if ts >= cutoff_30d:
            entry["recent_30d"] += 1
        if src and src not in entry["sources"]:
            entry["sources"].append(src)

    out: dict[str, SkillUsageStats] = {}
    for name, entry in sorted(agg.items()):
        last_ts = float(entry["last"])
        days_since = max(0.0, round((current - last_ts) / 86400.0, 2))
        out[name] = SkillUsageStats(
            skill_name=name,
            invocation_count=int(entry["count"]),
            first_invoked_at=float(entry["first"]),
            last_invoked_at=last_ts,
            days_since_last_use=days_since,
            recent_30d_count=int(entry["recent_30d"]),
            sources=tuple(entry["sources"]),
        )
    return out


# ---------------------------------------------------------------------------
# Duplicate / overlapping description detection
# ---------------------------------------------------------------------------

def _tokens_and_ngrams(text: str) -> tuple[set[str], set[str]]:
    lower = " ".join(str(text or "").lower().split())
    tokens: set[str] = set()
    for chunk in _WORD_RE.findall(lower):
        if chunk in _STOPWORDS:
            continue
        if "\u4e00" <= chunk[0] <= "\u9fff":
            if len(chunk) <= 2:
                tokens.add(chunk)
            else:
                for i in range(len(chunk) - 1):
                    tokens.add(chunk[i : i + 2])
        else:
            tokens.add(chunk)
    compact = re.sub(r"\s+", " ", lower).strip()
    ngrams = {compact[i : i + 3] for i in range(max(0, len(compact) - 2))} if len(compact) >= 3 else set()
    return tokens, ngrams


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def description_similarity(skill_a: loader.Skill, skill_b: loader.Skill) -> float:
    """Deterministic similarity in ``[0.0, 1.0]`` over skill descriptions (and leaf names)."""
    desc_a = (skill_a.description or "").strip()
    desc_b = (skill_b.description or "").strip()
    if not desc_a or not desc_b:
        return 0.0

    def _pair_score(text_a: str, text_b: str) -> float:
        tok_a, ng_a = _tokens_and_ngrams(text_a)
        tok_b, ng_b = _tokens_and_ngrams(text_b)
        tok_sim = _jaccard(tok_a, tok_b)
        ng_sim = _jaccard(ng_a, ng_b)
        if not ng_a or not ng_b:
            return tok_sim
        return 0.65 * tok_sim + 0.35 * ng_sim

    desc_sim = _pair_score(desc_a, desc_b)
    full_sim = _pair_score(f"{skill_a.leaf} {desc_a}", f"{skill_b.leaf} {desc_b}")
    return round(max(desc_sim, full_sim), 4)


def find_overlapping_skills(
    skills: Sequence[loader.Skill],
    *,
    threshold: float = _DEFAULT_OVERLAP_THRESHOLD,
) -> list[CurationRecommendation]:
    """Detect pairs of skills with duplicate or strongly overlapping descriptions."""
    eligible = [s for s in skills if (s.description or "").strip()]
    recs: list[CurationRecommendation] = []
    seen_pairs: set[tuple[str, str]] = set()
    for idx, first in enumerate(eligible):
        for second in eligible[idx + 1 :]:
            if first.name == second.name:
                continue
            pair = (min(first.name, second.name), max(first.name, second.name))
            if pair in seen_pairs:
                continue
            sim = description_similarity(first, second)
            if sim >= threshold:
                seen_pairs.add(pair)
                recs.append(
                    CurationRecommendation(
                        kind="overlap",
                        skill_name=first.name,
                        source=first.source,
                        reason=(
                            f"description overlaps closely with {second.name!r} "
                            f"(similarity={sim:.2f})"
                        ),
                        suggested_action="merge_or_archive",
                        related_skills=(second.name,),
                        similarity=sim,
                    )
                )
    return recs


# ---------------------------------------------------------------------------
# Full curation analysis
# ---------------------------------------------------------------------------

def _skill_age_days(skill: loader.Skill, now: float) -> float | None:
    raw = str(getattr(skill, "path", "") or "").strip()
    if not raw or "://" in raw:
        return None
    try:
        st = os.stat(filesystem_path(raw))
        return max(0.0, round((now - st.st_mtime) / 86400.0, 2))
    except OSError:
        return None


def curate_skills(
    *,
    skills: Sequence[loader.Skill] | None = None,
    log_path: Path | None = None,
    stale_days: int | None = None,
    overlap_threshold: float = _DEFAULT_OVERLAP_THRESHOLD,
    now: float | None = None,
    project: str | os.PathLike[str] | None = None,
) -> CurationReport:
    """Analyze installed skills and invocation logs to generate structured recommendations."""
    current = time.time() if now is None else float(now)
    eff_stale_days = curator_stale_days() if stale_days is None else max(1, int(stale_days))
    all_items = list(skills) if skills is not None else loader.all_skills(project)
    usage = analyze_invoke_log(log_path=log_path, now=current)

    # Builtin and virtual playbook skills are excluded from staleness archival.
    curatable = [s for s in all_items if s.source not in ("builtin", "playbook")]
    recommendations: list[CurationRecommendation] = []

    for skill in curatable:
        stats = usage.get(skill.name)
        if stats is not None and stats.days_since_last_use is not None:
            if stats.days_since_last_use >= eff_stale_days:
                recommendations.append(
                    CurationRecommendation(
                        kind="stale",
                        skill_name=skill.name,
                        source=skill.source,
                        reason=(
                            f"last invoked {stats.days_since_last_use:.1f} days ago "
                            f"(threshold: {eff_stale_days} days; {stats.invocation_count} total call(s))"
                        ),
                        suggested_action="archive",
                        days_inactive=stats.days_since_last_use,
                        invocation_count=stats.invocation_count,
                    )
                )
        else:
            age_days = _skill_age_days(skill, current)
            if age_days is not None and age_days >= eff_stale_days:
                recommendations.append(
                    CurationRecommendation(
                        kind="unused",
                        skill_name=skill.name,
                        source=skill.source,
                        reason=(
                            f"never invoked in invoke_log.jsonl and unchanged for {age_days:.1f} days "
                            f"(threshold: {eff_stale_days} days)"
                        ),
                        suggested_action="archive",
                        days_inactive=age_days,
                        invocation_count=0,
                    )
                )

    recommendations.extend(find_overlapping_skills(curatable, threshold=overlap_threshold))
    return CurationReport(
        generated_at=current,
        stale_days=eff_stale_days,
        total_skills=len(all_items),
        analyzed_skills=len(curatable),
        usage_stats=usage,
        recommendations=tuple(recommendations),
    )


def save_curation_report(report: CurationReport, path: Path | None = None) -> Path:
    dest = path or report_path()
    write_json_atomic(dest, report.to_dict())
    return dest


def load_curation_report(path: Path | None = None) -> dict[str, Any] | None:
    target = path or report_path()
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Safe reversible archiving (never deletes user files destructively)
# ---------------------------------------------------------------------------

def _source_root_for(source: str) -> Path:
    if source == "user":
        return loader.user_dir()
    if source == "remote-cache":
        return loader.remote_cache_dir()
    raise ValueError(
        f"only local user or remote-cache skills may be archived (got source={source!r})"
    )


def _safe_skill_location(source: str, name: str) -> tuple[Path, Path]:
    clean = str(name or "").strip().strip("/").replace("\\", "/")
    parts = [p for p in clean.split("/") if p]
    if not parts or any(p in (".", "..") or p.startswith(".") or ":" in p for p in parts):
        raise ValueError(f"unsafe skill name: {name!r}")
    root_raw = deep_directory(_source_root_for(source))
    root = root_raw.resolve()
    # Check EVERY unresolved path component BEFORE resolving so in-root symlinks
    # (e.g. alias-link -> real-skill) are rejected rather than moving the target.
    cur = root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"refusing to archive symlinked skill: {name!r}")
    raw_md = cur / "SKILL.md"
    if raw_md.is_symlink():
        raise ValueError(f"refusing to archive symlinked skill: {name!r}")
    skill_dir = cur.resolve()
    if skill_dir == root or not skill_dir.is_relative_to(root):
        raise ValueError(f"skill path escapes source root: {name!r}")
    if not (skill_dir / "SKILL.md").is_file():
        raise FileNotFoundError(f"skill not found in {source!r}: {name!r}")
    return root, skill_dir


def archive_skill(
    name: str,
    *,
    source: str = "user",
    reason: str = "archived by skill curator",
) -> ArchivedSkill:
    """Safely move a local skill into ``<state>/skill-archive/`` with full restore metadata.

    Never deletes user files destructively: moves the entire skill directory
    (or only ``SKILL.md`` if nested child skills share the folder) alongside a
    JSON restore manifest.
    """
    if source not in _ARCHIVABLE_SOURCES:
        raise ValueError(
            f"only local user or remote-cache skills may be archived (got source={source!r})"
        )
    _root, skill_dir = _safe_skill_location(source, name)
    skill_md = skill_dir / "SKILL.md"
    md_text = loader.skill_text(skill_md)
    sha = text_sha256(md_text)

    # If the directory holds nested child skills, archive only SKILL.md so child skills stay active.
    has_child_skills = any(
        holds and Path(folder).resolve() != skill_dir
        for folder, holds in loader.walk_skill_files(skill_dir)
    )

    now = time.time()
    slug_flat = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip("/"))[:64] or "skill"
    archive_id = f"{int(now)}-{slug_flat}-{secrets.token_hex(4)}"
    entry_dir = archive_dir() / archive_id
    payload_dir = entry_dir / "payload"
    entry_dir.mkdir(parents=True, exist_ok=True)

    archived_files: list[str] = []
    if has_child_skills:
        payload_dir.mkdir(parents=True, exist_ok=True)
        replace_file(skill_md, payload_dir / "SKILL.md")
        archived_files = ["SKILL.md"]
        had_directory = False
    else:
        move_folder(skill_dir, payload_dir)
        archived_files = sorted(
            p.relative_to(payload_dir).as_posix()
            for p in payload_dir.rglob("*")
            if p.is_file()
        )
        had_directory = True

    manifest = {
        "archive_id": archive_id,
        "name": name.strip("/"),
        "source": source,
        "original_path": str(skill_md),
        "archive_path": str(entry_dir),
        "archived_at": now,
        "reason": str(reason or "")[:240],
        "sha256": sha,
        "had_directory": had_directory,
        "files": archived_files,
    }
    write_json_atomic(entry_dir / "manifest.json", manifest)
    try:
        loader._roots_changed()
    except Exception:
        _log.debug("failed signaling skill roots change after archive", exc_info=True)
    return _archived_from_manifest(manifest)


def _archived_from_manifest(data: Mapping[str, Any]) -> ArchivedSkill:
    return ArchivedSkill(
        archive_id=str(data.get("archive_id") or ""),
        name=str(data.get("name") or ""),
        source=str(data.get("source") or "user"),
        original_path=str(data.get("original_path") or ""),
        archive_path=str(data.get("archive_path") or ""),
        archived_at=float(data.get("archived_at") or 0.0),
        reason=str(data.get("reason") or ""),
        sha256=str(data.get("sha256") or ""),
        had_directory=bool(data.get("had_directory", True)),
        files=tuple(str(f) for f in (data.get("files") or ())),
    )


def _safe_archive_entry(archive_id: str) -> Path:
    aid = str(archive_id or "").strip()
    if not aid or "/" in aid or "\\" in aid or ".." in aid or aid.startswith("."):
        raise ValueError(f"invalid archive_id: {archive_id!r}")
    base = archive_dir().resolve()
    entry = (base / aid).resolve()
    if entry.parent != base:
        raise ValueError(f"archive_id escapes archive root: {archive_id!r}")
    return entry


def list_archived_skills() -> list[ArchivedSkill]:
    """List reversibly archived skills, newest first."""
    root = archive_dir()
    if not root.is_dir():
        return []
    out: list[ArchivedSkill] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        mf = child / "manifest.json"
        if not mf.is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.append(_archived_from_manifest(data))
    out.sort(key=lambda a: a.archived_at, reverse=True)
    return out


def restore_skill(
    archive_id: str,
    *,
    overwrite: bool = False,
    force: bool = False,
) -> Path:
    """Restore an archived skill back to its active directory after static scanning."""
    entry_dir = _safe_archive_entry(archive_id)
    mf_path = entry_dir / "manifest.json"
    payload_dir = entry_dir / "payload"
    if not mf_path.is_file() or not payload_dir.is_dir():
        raise FileNotFoundError(f"archived skill not found: {archive_id!r}")

    manifest = json.loads(mf_path.read_text(encoding="utf-8"))
    source = str(manifest.get("source") or "user")
    name = str(manifest.get("name") or "").strip("/")
    had_directory = bool(manifest.get("had_directory", True))
    if source not in _ARCHIVABLE_SOURCES:
        raise ValueError(f"cannot restore unsupported archive source: {source!r}")

    parts = [p for p in name.replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") or p.startswith(".") or ":" in p for p in parts):
        raise ValueError(f"unsafe archived skill name: {name!r}")

    # Unconditionally reject any symlinks inside payload_dir (even when scan
    # policy is off/warn or force=True) so archives cannot smuggle links back.
    if payload_dir.is_symlink():
        raise ValueError(f"refusing to restore archive with symlinked payload: {archive_id!r}")
    for cur_root, dir_names, file_names in os.walk(payload_dir, topdown=True, followlinks=False):
        cur_p = Path(cur_root)
        for child_name in (*dir_names, *file_names):
            child_p = cur_p / child_name
            if child_p.is_symlink():
                rel_sym = child_p.relative_to(payload_dir).as_posix()
                raise ValueError(f"refusing to restore archive containing symlink: {rel_sym!r}")

    # Static security scan before restoring so a tampered archive cannot smuggle threats.
    policy = get_install_scan_policy()
    if policy != "off":
        report = scan_directory(payload_dir, trust_tier=f"archive:{source}")
        allowed, detail = evaluate_scan_policy(
            report,
            kind="skill",
            subject=name,
            policy=policy,
            force=force,
        )
        if not allowed:
            raise SecurityScanBlockedError(report, f"cannot restore archived skill {name!r}: {detail}")

    root = deep_directory(_source_root_for(source)).resolve()
    dest_dir = (root.joinpath(*parts)).resolve()
    if dest_dir == root or not dest_dir.is_relative_to(root):
        raise ValueError(f"restore destination escapes source root: {name!r}")
    dest_md = dest_dir / "SKILL.md"
    if dest_md.exists() and not overwrite:
        raise FileExistsError(f"skill already exists at {dest_md}; pass overwrite=True to replace")

    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    if had_directory and not dest_dir.exists():
        move_folder(payload_dir, dest_dir)
    else:
        dest_dir.mkdir(parents=True, exist_ok=True)
        for src_file in sorted(payload_dir.rglob("*")):
            if src_file.is_dir():
                continue
            rel = src_file.relative_to(payload_dir)
            out = (dest_dir / rel).resolve()
            if not out.is_relative_to(dest_dir):
                raise ValueError(f"archived file escapes destination: {rel}")
            out.parent.mkdir(parents=True, exist_ok=True)
            replace_file(src_file, out)

    remove_tree(entry_dir, ignore_errors=True)
    try:
        loader._roots_changed()
    except Exception:
        _log.debug("failed signaling skill roots change after restore", exc_info=True)
    return dest_md


# ---------------------------------------------------------------------------
# Idle pass helper (never auto-archives; surfaces recommendations safely)
# ---------------------------------------------------------------------------

def run_idle_curation_if_due(
    *,
    min_interval_seconds: float = _IDLE_CURATION_INTERVAL_S,
    now: float | None = None,
) -> int:
    """Run one non-destructive curation pass if enabled and due; return recommendation count."""
    if not is_curator_enabled():
        return 0
    current = time.time() if now is None else float(now)
    existing = load_curation_report()
    if existing is not None:
        last_ts = float(existing.get("generated_at") or 0.0)
        if last_ts > 0 and (current - last_ts) < min_interval_seconds:
            return 0
    report = curate_skills(now=current)
    save_curation_report(report)
    count = len(report.recommendations)
    if count:
        try:
            from openprogram.state import event_sink

            event_sink.emit_safe(
                "skills.curation_recommendations",
                "skills.curator",
                {
                    "recommendations": count,
                    "stale_days": report.stale_days,
                    "generated_at": report.generated_at,
                },
            )
        except Exception:
            _log.debug("failed emitting skills.curation_recommendations event", exc_info=True)
    return count


__all__ = [
    "ArchivedSkill",
    "CurationRecommendation",
    "CurationReport",
    "SkillUsageStats",
    "analyze_invoke_log",
    "archive_dir",
    "archive_skill",
    "curate_skills",
    "curator_stale_days",
    "description_similarity",
    "find_overlapping_skills",
    "is_curator_enabled",
    "list_archived_skills",
    "load_curation_report",
    "report_path",
    "restore_skill",
    "run_idle_curation_if_due",
    "save_curation_report",
]
