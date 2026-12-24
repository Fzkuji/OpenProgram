"""Which SKILL.md texts may be opened, by the pins in ``extension-pins.json``.

A pin names one text by its SHA-256. Three kinds of source have them:

* ``project`` — the text comes with a repository, so nothing about it says
  that the person has read it. It may be opened only while a pin names
  exactly this text, and only the person makes that pin (:func:`trust`, from
  the Skills page or ``openprogram skills trust``). It is never made on
  opening, on installing or in the ``warn`` mode below. No pin is needed in a
  folder the person trusts as a whole, nor for a text they agreed to in the
  review of a folder's files (``folder_trust``); trusting a skill on the
  Skills page answers that review too. The scripts of the folder that the text
  names are agreed to with it: a changed one takes the skill away as well.
* ``remote-cache`` — pinned when it is installed or updated, which the
  person asks for; one installed before pins existed is pinned as it is
  first opened.
* ``openprogram:<id>`` — pinned when that Library is taken in.

A text that differs from its pin is not opened. With
``OPENPROGRAM_EXTENSION_PIN_MODE=warn`` the last two kinds still are.
"""
from __future__ import annotations

import os
from typing import Any


def _store():
    from openprogram.state.safeguards.extension_supply_chain import get_extension_supply_chain_store

    return get_extension_supply_chain_store()


def pinned(source: str) -> bool:
    """Whether the skills of ``source`` are held to a pin."""
    return source in ("remote-cache", "project") or source.startswith("openprogram:")


def pin_key(skill: Any) -> str:
    """A project's skill is known by its file: two projects can each have
    one of the same name, and trusting one says nothing about the other."""
    return f"{skill.source}:{skill.path if skill.source == 'project' else skill.name}"


def refusal(skill: Any, sha256: str, *, first_opening: bool = False) -> str | None:
    """Why the text ``sha256`` of ``skill`` may not be opened, or None."""
    if not pinned(skill.source):
        return None
    store, key = _store(), pin_key(skill)
    if skill.source == "project":
        from openprogram.state.store.project import folder_trust

        if folder_trust.agreed_to(skill.path):
            return None
        pin = store.get_pin("skill", key)
        if pin is None:
            return (f"skill {skill.name!r} comes with the project and is not trusted yet; "
                    "the person can read it and trust it on the Skills page")
        if pin.sha256 != sha256:
            return (f"skill {skill.name!r} changed since it was trusted; "
                    "the person can read it and trust it again on the Skills page")
        if folder_trust.scripts_changed(skill.path):
            return (f"a script of the skill {skill.name!r} changed since it was trusted; "
                    "the person can read it and trust the skill again on the Skills page")
        return None
    ok, reason = store.verify_pin(
        "skill", key, sha256,
        auto_pin_missing=first_opening and skill.source == "remote-cache",
        source=skill.source,
    )
    mode = os.environ.get("OPENPROGRAM_EXTENSION_PIN_MODE", "strict").strip().lower() or "strict"
    return None if ok or mode == "warn" else reason


def may_open(skill: Any) -> bool:
    return refusal(skill, skill.sha256) is None


def trust(skill: Any) -> None:
    """Pin the text ``skill`` was read with; the person's decision only."""
    if pinned(skill.source):
        _store().record_pin("skill", pin_key(skill), skill.sha256, source=skill.source)
    if skill.source == "project":
        from openprogram.state.store.project import folder_trust

        folder_trust.agree_to(skill.path)


def withdraw(skill: Any) -> bool:
    """Take the pin away; False when there was none."""
    if skill.source == "project":
        from openprogram.state.store.project import folder_trust

        folder_trust.take_back(skill.path)
    return _store().remove_pin("skill", pin_key(skill))


__all__ = ["may_open", "pin_key", "pinned", "refusal", "trust", "withdraw"]
