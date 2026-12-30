"""Which SKILL.md texts may be opened, by the pins in ``extension-pins.json``.

A pin names one text by its SHA-256. Three kinds of source have them:

* ``project`` — the text comes with a repository and is held to the rule for
  every file of a project that gives instructions
  (``state.safeguards.project_files``): when folder review is enabled
  (``tools.review_new_folders=True``), only the person agrees to it, on the
  Skills page, with ``openprogram skills trust`` or ``openprogram projects
  trust``, or in the review of the folder's files; never opening, installing
  or the ``warn`` mode below. When folder review is off, project skills are
  not refused.
* ``remote-cache`` — pinned when it is installed or updated, which the
  person asks for; one installed before pins existed is pinned as it is
  first opened.
* ``openprogram:<id>`` — pinned when that Library is taken in.

``OPENPROGRAM_EXTENSION_PIN_MODE`` defaults to ``warn``, logging a warning and
still opening the last two kinds on mismatch. Setting
``OPENPROGRAM_EXTENSION_PIN_MODE=strict`` refuses a text that differs from its
pin.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import threading
from typing import Any

from openprogram.host._platform.filesystem import filesystem_path, written_file_uri_path
from openprogram.state.safeguards import project_files

_log = logging.getLogger(__name__)

_NOTED_LOCK = threading.Lock()
_NOTED_SCANS: set[tuple[str, str, bool]] = set()
_NOTED_MAX = 512


def _store():
    from openprogram.state.safeguards.extension_supply_chain import get_extension_supply_chain_store

    return get_extension_supply_chain_store()


def pinned(source: str) -> bool:
    """Whether the skills of ``source`` are held to a pin."""
    return source in ("remote-cache", "project") or source.startswith("openprogram:")


def pin_key(skill: Any) -> str:
    """A project's skill is known by its file: two projects can each have
    one of the same name, and trusting one says nothing about the other."""
    return project_files.pin_key(skill.path) if skill.source == "project" else f"{skill.source}:{skill.name}"


def _skill_dir(skill: Any) -> Path | None:
    raw_path = str(getattr(skill, "path", "") or "").strip()
    if not raw_path:
        return None
    if raw_path.lower().startswith("file://"):
        raw_path = written_file_uri_path(raw_path) or ""
    elif "://" in raw_path:
        return None
    if not raw_path:
        return None
    p = Path(filesystem_path(raw_path))
    return p.parent if p.name == "SKILL.md" else p


def scan_skill(skill: Any):
    """Run static security content scan on ``skill``'s directory (cached by mtime + sha256)."""
    from openprogram.state.safeguards.skill_scanner import ScanReport, scan_directory_cached

    source = str(getattr(skill, "source", "") or "unknown")
    folder = _skill_dir(skill)
    if folder is None or not folder.exists():
        return ScanReport(verdict="clean", trust_tier=source, target=str(getattr(skill, "name", "")))
    return scan_directory_cached(
        folder,
        content_sha256=str(getattr(skill, "sha256", "") or ""),
        trust_tier=source,
        skip_nested_skills=True,
    )


def _skill_dir_digest(folder: Path) -> str:
    """Deterministic digest covering ``SKILL.md`` and every companion file."""
    from openprogram.state.safeguards.skill_scanner import compute_skill_directory_sha256

    try:
        return compute_skill_directory_sha256(folder, skip_nested_skills=True)
    except Exception:
        return ""


def _has_owner_scan_override(skill: Any, dir_digest: str) -> bool:
    """Check whether this exact skill directory digest has an explicit scan override.

    Does NOT fall back to ``project_files._pinned`` (which hashes ``SKILL.md``
    alone), so tampering a companion script after trusting a benign project skill
    never bypasses the static scanner.
    """
    if not dir_digest:
        return False
    from openprogram.state.safeguards.skill_scanner import has_scan_override

    return has_scan_override("skill", pin_key(skill), dir_digest)


def _security_refusal(skill: Any, sha256: str) -> str | None:
    source = str(getattr(skill, "source", "") or "")
    if source in ("builtin", "playbook"):
        return None
    from openprogram.state.safeguards.skill_scanner import (
        evaluate_scan_policy,
        get_install_scan_policy,
        scan_directory_cached,
    )

    policy = get_install_scan_policy()
    if policy == "off":
        return None
    folder = _skill_dir(skill)
    if folder is None or not folder.exists():
        return None
    report = scan_directory_cached(
        folder,
        content_sha256=sha256 or str(getattr(skill, "sha256", "") or ""),
        trust_tier=source or "unknown",
        skip_nested_skills=True,
    )
    if report.verdict == "clean":
        return None

    key = pin_key(skill)
    dir_digest = _skill_dir_digest(folder) if report.verdict == "block" else ""
    override = (
        report.verdict == "block"
        and not report.has_unwaivable_findings
        and _has_owner_scan_override(skill, dir_digest)
    )
    will_allow = (
        report.verdict == "warn"
        or (not report.has_unwaivable_findings and (policy == "warn" or override))
    )
    note_digest = dir_digest or sha256
    note_key = (key, note_digest, will_allow)
    with _NOTED_LOCK:
        already_noted = note_key in _NOTED_SCANS
        if not already_noted:
            if len(_NOTED_SCANS) >= _NOTED_MAX:
                _NOTED_SCANS.clear()
            _NOTED_SCANS.add(note_key)

    if already_noted:
        if will_allow:
            return None
        return (
            f"skill {getattr(skill, 'name', '')!r} blocked by static security scanner: "
            f"{report.summary()}"
        )

    allowed, detail = evaluate_scan_policy(
        report,
        kind="skill",
        subject=str(getattr(skill, "name", "") or key),
        policy=policy,
        owner_override=override,
    )
    if allowed:
        return None
    return f"skill {getattr(skill, 'name', '')!r} blocked by static security scanner: {detail}"


def refusal(skill: Any, sha256: str, *, first_opening: bool = False) -> str | None:
    """Why the text ``sha256`` of ``skill`` may not be opened, or None."""
    if pinned(skill.source):
        if skill.source == "project":
            why = project_files.refusal("skill", skill.name, skill.path, sha256)
            if why is not None:
                return why
        else:
            mode = os.environ.get("OPENPROGRAM_EXTENSION_PIN_MODE", "warn").strip().lower() or "warn"
            if mode != "off":
                ok, reason = _store().verify_pin(
                    "skill", pin_key(skill), sha256,
                    auto_pin_missing=first_opening and skill.source == "remote-cache",
                    source=skill.source,
                )
                if not ok:
                    if mode == "strict":
                        return reason
                    _log.warning("skill %s supply-chain warning: %s", getattr(skill, "name", ""), reason)
    return _security_refusal(skill, sha256)


def may_open(skill: Any) -> bool:
    return refusal(skill, skill.sha256) is None


def trust(skill: Any) -> None:
    """Pin the text ``skill`` was read with; the person's decision only."""
    if skill.source == "project":
        project_files.trust("skill", skill.path, skill.sha256)
    elif pinned(skill.source):
        _store().record_pin("skill", pin_key(skill), skill.sha256, source=skill.source)
    # If static scanning flagged this skill (and has no unwaivable symlink escape),
    # owner trust records an audited explicit override keyed to the full directory digest.
    try:
        from openprogram.state.safeguards.skill_scanner import (
            evaluate_scan_policy,
            record_scan_override,
        )

        report = scan_skill(skill)
        folder = _skill_dir(skill)
        if report.verdict == "block" and not report.has_unwaivable_findings and folder is not None and folder.is_dir():
            dir_digest = _skill_dir_digest(folder)
            if dir_digest:
                record_scan_override(
                    "skill",
                    pin_key(skill),
                    dir_digest,
                    reason="owner_trust_pin",
                    findings=report.blocking_findings,
                )
                evaluate_scan_policy(
                    report,
                    kind="skill",
                    subject=str(getattr(skill, "name", "")),
                    owner_override=True,
                )
    except Exception:
        _log.debug("failed recording scan override while trusting skill %s", getattr(skill, "name", ""), exc_info=True)


def withdraw(skill: Any) -> bool:
    """Take the trust in a project's skill back; False when there was none."""
    from openprogram.state.safeguards.skill_scanner import remove_scan_override

    removed_override = remove_scan_override("skill", pin_key(skill))
    return bool(project_files.withdraw("skill", skill.path, skill.sha256)) or removed_override


def forget(skill: Any) -> None:
    """Drop the pin of a skill whose files were deleted."""
    from openprogram.state.safeguards.skill_scanner import remove_scan_override

    _store().remove_pin("skill", pin_key(skill))
    remove_scan_override("skill", pin_key(skill))


__all__ = ["forget", "may_open", "pin_key", "pinned", "refusal", "scan_skill", "trust", "withdraw"]
