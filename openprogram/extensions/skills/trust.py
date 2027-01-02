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
pin. While the file of the pins cannot be read, no text of a pinned source is
opened in any mode: it may be one that waits for the person.

What an install or an update of the last two brings is checked once
(``state.safeguards.skill_scanner``). The findings are kept with the pin, and
such a skill waits until the person trusts it. The person's own skills and
those of a project are never checked.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from openprogram.state.safeguards import project_files
from openprogram.state.safeguards.extension_supply_chain import PinsUnreadable, get_extension_supply_chain_store

_log = logging.getLogger(__name__)


def pinned(source: str) -> bool:
    """Whether the skills of ``source`` are held to a pin."""
    return source in ("remote-cache", "project") or source.startswith("openprogram:")


def pin_key(skill: Any) -> str:
    """A project's skill is known by its file: two projects can each have
    one of the same name, and trusting one says nothing about the other."""
    return project_files.pin_key(skill.path) if skill.source == "project" else f"{skill.source}:{skill.name}"


def pin_installed(source: str, name: str, path: Path, held: Iterable[dict[str, Any]] = ()) -> None:
    """Pin the text an install or an update just wrote at ``path``. With
    ``held``, what the check of its files found, it waits for the person."""
    from .loader import skill_text, text_sha256

    get_extension_supply_chain_store().record_pin("skill", f"{source}:{name}", text_sha256(skill_text(path)), source=source, held=held)


def installed_same(source: str, name: str, folder: Path, files: Mapping[str, bytes]) -> bool:
    """Whether ``files`` are what is installed in ``folder`` already: such a
    skill is not checked again, and keeps the person's answer about it."""
    if get_extension_supply_chain_store().get_pin("skill", f"{source}:{name}") is None:
        return False
    try:
        return all((folder / rel).read_bytes() == data for rel, data in files.items())
    except OSError:
        return False


def held(skill: Any) -> tuple[dict[str, Any], ...]:
    """What the check of an installed skill found while the person has not trusted it."""
    if skill.source == "project" or not pinned(skill.source):
        return ()
    try:
        pin = get_extension_supply_chain_store().get_pin("skill", pin_key(skill))
    except PinsUnreadable:
        return ()  # :func:`problem` says so
    return pin.held if pin is not None else ()


def problem(skill: Any) -> str:
    """Why the trust in ``skill`` can be neither read nor given, ``""`` when it can."""
    return get_extension_supply_chain_store().problem() if pinned(skill.source) else ""


def refusal(skill: Any, sha256: str, *, first_opening: bool = False) -> str | None:
    """Why the text ``sha256`` of ``skill`` may not be opened, or None. It
    reads the pins only, never the files of the skill."""
    if not pinned(skill.source):
        return None
    if skill.source == "project":
        return project_files.refusal("skill", skill.name, skill.path, sha256)
    if why := problem(skill):
        return f"skill {skill.name!r} is not opened: {why}"
    if found := held(skill):
        from openprogram.state.safeguards.skill_scanner import found_text

        return (f"skill {skill.name!r} waits until the person trusts it on the Skills page. "
                f"The check when it was installed found: {found_text(found)}")
    mode = os.environ.get("OPENPROGRAM_EXTENSION_PIN_MODE", "warn").strip().lower() or "warn"
    if mode == "off":
        return None
    ok, reason = get_extension_supply_chain_store().verify_pin(
        "skill", pin_key(skill), sha256,
        auto_pin_missing=first_opening and skill.source == "remote-cache",
        source=skill.source,
    )
    if ok:
        return None
    if mode == "strict":
        return reason
    _log.warning("skill %s supply-chain warning: %s", skill.name, reason)
    return None


def may_open(skill: Any) -> bool:
    return refusal(skill, skill.sha256) is None


def trust(skill: Any) -> None:
    """Pin the text ``skill`` was read with; the person's decision only. What
    the check at its install found no longer holds it."""
    if skill.source == "project":
        project_files.trust("skill", skill.path, skill.sha256)
    elif pinned(skill.source):
        get_extension_supply_chain_store().record_pin("skill", pin_key(skill), skill.sha256, source=skill.source)


def withdraw(skill: Any) -> bool:
    """Take the trust in a project's skill back; False when there was none."""
    return bool(project_files.withdraw("skill", skill.path, skill.sha256))


def forget(skill: Any) -> None:
    """Drop the pin of a skill whose files were deleted."""
    if not pinned(skill.source):
        return
    try:
        get_extension_supply_chain_store().remove_pin("skill", pin_key(skill))
    except PinsUnreadable as exc:
        _log.warning("the pin of the deleted skill %s is kept: %s", skill.name, exc)


__all__ = ["forget", "held", "installed_same", "may_open", "pin_installed", "pin_key", "pinned", "problem", "refusal", "trust", "withdraw"]
