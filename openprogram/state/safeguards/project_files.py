"""Which files of a project's folder may instruct a conversation.

A skill, a command, an Agent or an output style that lies in a project's
folder takes effect immediately while folder review is off (the default;
``folder_trust.asks()`` is ``False``). When folder review is enabled
(``tools.review_new_folders=True``), its text counts only while a pin in
``extension-pins.json`` names exactly this text, or while the person agreed to
it in the folder review. Only the person makes that pin, after they were shown
the text: with ``openprogram projects trust``, or on the page of a skill. A
changed file waits to be trusted again, and trusting one says nothing about a
file of the same name in another project.

The review of a folder's files (``state.store.project.folder_trust``) shows the
skills, commands and Agents too: when review is on, a text agreed to there
counts here, and so does every file of a folder the person trusts as a whole.
That the folder was in use before the review existed (``by: update``) is no
answer about these files. Both answers are kept together: :func:`trust` and
:func:`withdraw` change the pin and the record of the folder. The scripts of the
folder that a text names are agreed to with it, and a changed one takes the file
away as well.

A checkout made with ``git worktree add`` is the same project at another
place: a text trusted in the main checkout counts there too, and taking the
trust back there takes it from the main checkout as well.
"""
from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path

from openprogram.state.files.text_encoding import text_sha256
from openprogram.state.safeguards.extension_supply_chain import PinsUnreadable, get_extension_supply_chain_store


@dataclass(frozen=True)
class ProjectFile:
    """One such file with the text it was read with."""

    kind: str  # "skill" | "command" | "agent" | "output-style"
    name: str
    path: str  # absolute, its links followed
    text: str
    description: str = ""

    @property
    def sha256(self) -> str:
        return text_sha256(self.text)

    @property
    def refusal(self) -> str | None:
        return refusal(self.kind, self.name, self.path, self.sha256)


def pin_key(path: str) -> str:
    return f"project:{path}"


def _in_main_checkout(path: str) -> str | None:
    """Where the file is in the main checkout, for one in a linked worktree."""
    from openprogram.state.store.project import folder_trust

    main = str(folder_trust.main_place(Path(path)))
    return main if main != str(Path(path)) else None


def _how_to_trust(kind: str, path: str) -> str:
    if kind == "skill":
        return "on the Skills page"
    from openprogram.state.paths import get_active_profile

    profile = get_active_profile()
    command = ["openprogram", *(["--profile", profile] if profile else []), "projects", "trust", path]
    return f"with `{shlex.join(command)}`"


def _pinned(kind: str, path: str, sha256: str) -> bool:
    from openprogram.state.store.project import folder_trust

    pin = get_extension_supply_chain_store().get_pin(kind, pin_key(path))
    if pin is None or pin.sha256 != sha256:
        return False
    # A pin from before the person said that no file of the folder counts, or that all ask again.
    forgotten = folder_trust.forgotten_at(path)
    return not forgotten or pin.pinned_at > forgotten


def refusal(kind: str, name: str, path: str, sha256: str) -> str | None:
    """Why the text ``sha256`` of a project's file does not count, or None."""
    from openprogram.state.store.project import folder_trust

    if not folder_trust.asks():
        return None
    if folder_trust.agreed_to(path, sha256):
        return None
    what = f"{kind.replace('-', ' ')} {name!r}"
    if folder_trust.scripts_changed(path):
        return (f"a script that the {what} names changed since it was trusted; "
                f"the person can read it and trust the {kind.replace('-', ' ')} again {_how_to_trust(kind, path)}")
    try:
        if _pinned(kind, path, sha256):
            return None
        if (main := _in_main_checkout(path)) is not None and _pinned(kind, main, sha256):
            return None
        pin = get_extension_supply_chain_store().get_pin(kind, pin_key(path))
    except PinsUnreadable as exc:
        return f"{what} is not used: {exc}"
    if (pin is None or pin.sha256 == sha256) and not folder_trust.changed(path):
        return (f"{what} comes with the project and is not trusted yet; "
                f"the person can read it and trust it {_how_to_trust(kind, path)}")
    return (f"{what} changed since it was trusted; "
            f"the person can read it and trust it again {_how_to_trust(kind, path)}")


def trust(kind: str, path: str, sha256: str) -> None:
    """Pin the text the person was shown; their decision only."""
    from openprogram.state.store.project import folder_trust

    get_extension_supply_chain_store().record_pin(kind, pin_key(path), sha256, source="project")
    folder_trust.agree_to(path, sha256)


def withdraw(kind: str, path: str, sha256: str) -> list[str]:
    """Take every pin and agreement away that makes the text ``sha256`` of the
    file count, that of the main checkout included; the files that lost one. A
    file of a folder trusted as a whole still counts by that answer."""
    from openprogram.state.store.project import folder_trust

    store = get_extension_supply_chain_store()
    main = _in_main_checkout(path)
    places = [path, *([main] if main is not None and _pinned(kind, main, sha256) else [])]
    taken = [place for place in places if store.remove_pin(kind, pin_key(place))]
    if folder_trust.take_back(path) and (agreed := main or path) not in taken:
        taken.append(agreed)
    return taken


__all__ = ["ProjectFile", "pin_key", "refusal", "trust", "withdraw"]
