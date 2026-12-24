"""Which files of a project's folder may instruct a conversation.

A skill, a command, an Agent or an output style that lies in a project's
folder was written by whoever wrote the repository, so nothing about it says
that the person has read it. Its text counts only while a pin in
``extension-pins.json`` names exactly this text, and only the person makes
that pin, after they were shown the text: with ``openprogram projects trust``,
or on the page of a skill. A changed file waits to be trusted again, and
trusting one says nothing about a file of the same name in another project.

A checkout made with ``git worktree add`` is the same project at another
place: a text trusted in the main checkout counts there too, and taking the
trust back there takes it from the main checkout as well.
"""
from __future__ import annotations

import hashlib
import shlex
from dataclasses import dataclass
from pathlib import Path

from openprogram.state.safeguards.extension_supply_chain import get_extension_supply_chain_store


def text_sha256(text: str) -> str:
    """What a pin holds."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
    """Where the file is in the main checkout, for one in a linked worktree.

    The ``.git`` file may have come with the folder, so it alone proves
    nothing: the main repository has to name this worktree too, as Git
    records it in ``<repository>/.git/worktrees/<id>/gitdir``."""
    file = Path(path)
    for folder in file.parents:
        marker = folder / ".git"
        if not marker.exists():
            continue
        try:
            if not marker.is_file():
                return None
            admin = (folder / marker.read_text(encoding="utf-8").strip().removeprefix("gitdir: ")).resolve()
            common = (admin / (admin / "commondir").read_text(encoding="utf-8").strip()).resolve()
            named = (admin / (admin / "gitdir").read_text(encoding="utf-8").strip()).resolve()
        except (OSError, ValueError, RuntimeError):
            return None  # a submodule, or no Git folder
        linked = common.name == ".git" and admin.parent == common / "worktrees" and named == marker.resolve()
        return str(common.parent / file.relative_to(folder)) if linked else None
    return None


def _how_to_trust(kind: str, path: str) -> str:
    if kind == "skill":
        return "on the Skills page"
    from openprogram.state.paths import get_active_profile

    profile = get_active_profile()
    command = ["openprogram", *(["--profile", profile] if profile else []), "projects", "trust", path]
    return f"with `{shlex.join(command)}`"


def _pinned(kind: str, path: str, sha256: str) -> bool:
    pin = get_extension_supply_chain_store().get_pin(kind, pin_key(path))
    return pin is not None and pin.sha256 == sha256


def refusal(kind: str, name: str, path: str, sha256: str) -> str | None:
    """Why the text ``sha256`` of a project's file does not count, or None."""
    if _pinned(kind, path, sha256):
        return None
    if (main := _in_main_checkout(path)) is not None and _pinned(kind, main, sha256):
        return None
    pin = get_extension_supply_chain_store().get_pin(kind, pin_key(path))
    what = f"{kind.replace('-', ' ')} {name!r}"
    if pin is None:
        return (f"{what} comes with the project and is not trusted yet; "
                f"the person can read it and trust it {_how_to_trust(kind, path)}")
    return (f"{what} changed since it was trusted; "
            f"the person can read it and trust it again {_how_to_trust(kind, path)}")


def trust(kind: str, path: str, sha256: str) -> None:
    """Pin the text the person was shown; their decision only."""
    get_extension_supply_chain_store().record_pin(kind, pin_key(path), sha256, source="project")


def withdraw(kind: str, path: str, sha256: str) -> list[str]:
    """Take every pin away that makes the text ``sha256`` of the file count,
    that of the main checkout included; the files whose pin was removed."""
    store = get_extension_supply_chain_store()
    main = _in_main_checkout(path)
    places = [path, *([main] if main is not None and _pinned(kind, main, sha256) else [])]
    return [place for place in places if store.remove_pin(kind, pin_key(place))]


__all__ = ["ProjectFile", "pin_key", "refusal", "text_sha256", "trust", "withdraw"]
