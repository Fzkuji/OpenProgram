"""This computer's own Ed25519 key: what proves which device it is to one it has never met.

``<state>/web/device-key.json`` keeps the private half, readable by the
owner only; the folder ``web`` is in no backup. The public half, 43
characters, is the device's name in the list. Each profile has its own.

A key stays on the computer and in the profile it was made for. Found on
another computer (a copied data folder, or a repair that changed the
hardware id) it is put aside as ``device-key.old.json`` and a new one is
made; ``changed`` then holds until the person has said which of the two it
was (``answer_changed``). A system that names no hardware id is never taken
for a difference.

A computer that leaves the list gets a new key (``renew``), so a copy of the
file opens nothing any more once the computer is paired again. The old key
signs that it was given up (``given_up``), and nothing else is kept of it.

What is signed is ``openprogram-<purpose>-1``, a line break and the fields
joined by line breaks, so a signature for one purpose never serves another.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from pathlib import Path
from typing import Any

_KEY = re.compile(r"[A-Za-z0-9_-]{43}")
_SIGNATURE = re.compile(r"[A-Za-z0-9_-]{86}")
#: How many of the keys given up are remembered.
_GIVEN_UP = 5


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def unb64(text: str) -> bytes:
    """The bytes ``text`` stands for; ``ValueError`` when it is not base64url without padding."""
    if not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def is_key(value: object) -> bool:
    """Whether this is a public key as devices write it. Each key has one spelling only."""
    return isinstance(value, str) and bool(_KEY.fullmatch(value)) and b64(unb64(value)) == value


def signed_bytes(purpose: str, *fields: str) -> bytes:
    """What a signature for ``purpose`` is made over. ``ValueError`` when the fields could be read another way."""
    if len(fields) > 1 and any("\n" in field for field in fields):
        raise ValueError("a signed field holds a line break")
    return f"openprogram-{purpose}-1\n{chr(10).join(fields)}".encode("utf-8")


# ---- the file ------------------------------------------------------------------


def _path(name: str = "device-key.json") -> Path:
    from openprogram.state import paths

    return paths.get_state_dir() / "web" / name


def _read(path: Path) -> dict[str, Any] | None:
    """The key file, or None when there is none that holds a key."""
    from openprogram.state.files.last_good import load_json

    try:
        found = load_json(path, path.read_bytes())
        return found if len(unb64(found["private"])) == 32 else None
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        return None


def _write(path: Path, content: dict[str, Any]) -> None:
    from openprogram.state.files.private import _private_atomic_write

    _private_atomic_write(path, lambda handle: handle.write(json.dumps(content).encode("utf-8")), root=path.parent)


def _private() -> bytes:
    """The private key of this computer and profile, made when there is none."""
    from openprogram.host.machines import here
    from openprogram.state.files.private import _private_file_lock
    from openprogram.state.paths import get_active_profile

    path, machine, profile = _path(), here.hardware_id(), get_active_profile() or ""

    def own(found: dict[str, Any] | None) -> bool:
        return found is not None and found.get("profile", "") == profile and (
            not machine or found.get("machine") == machine)

    found = _read(path)
    if not own(found):
        with _private_file_lock(path, root=path.parent):
            found = _read(path)
            if not own(found):
                if found is not None and (found.get("machine") or found.get("profile", "") != profile):
                    _write(_path("device-key.old.json"), {**found, "answer": ""})
                    found = None
                # A key made while the system named no hardware id belongs to this one from now on.
                private = found["private"] if found is not None else _new()
                found = {"version": 1, "private": private, "machine": machine, "profile": profile}
                _write(path, found)
    return unb64(found["private"])


def _new() -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return b64(Ed25519PrivateKey.generate().private_bytes_raw())


def _public_of(private: bytes) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return b64(Ed25519PrivateKey.from_private_bytes(private).public_key().public_bytes_raw())


# ---- signing -------------------------------------------------------------------


def public() -> str:
    """This computer's key as other devices know it."""
    return _public_of(_private())


def sign(purpose: str, *fields: str) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return b64(Ed25519PrivateKey.from_private_bytes(_private()).sign(signed_bytes(purpose, *fields)))


def check(key: str, sig: str, purpose: str, *fields: str) -> bool:
    """Whether the device ``key`` signed exactly this. False for anything malformed."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if not is_key(key) or not isinstance(sig, str) or not _SIGNATURE.fullmatch(sig):
        return False
    try:
        Ed25519PublicKey.from_public_bytes(unb64(key)).verify(unb64(sig), signed_bytes(purpose, *fields))
    except (InvalidSignature, ValueError):
        return False
    return True


def derived(purpose: str) -> bytes:
    """32 secret bytes for ``purpose`` that every Worker on this state folder has alike."""
    return hmac.new(_private(), f"openprogram-derived-{purpose}".encode("utf-8"), hashlib.sha256).digest()


# ---- a new key, by choice ---------------------------------------------------------


def renew() -> None:
    """Give this computer a new key. Whatever knows the old one has to be paired again."""
    from openprogram.state.files.last_good import backup_path
    from openprogram.state.files.private import _private_file_lock

    old, path = public(), _path()
    said = {"key": old, "sig": sign("given-up", old)}
    with _private_file_lock(path, root=path.parent):
        found = _read(path)
        if found is not None and _public_of(unb64(found["private"])) == old:
            _write(path, {**found, "private": _new(), "given_up": [*given_up(), said][-_GIVEN_UP:]})
            backup_path(path).unlink(missing_ok=True)


def given_up() -> list[dict[str, str]]:
    """The keys this computer had before ``renew``, each with its own word for it."""
    return list((_read(_path()) or {}).get("given_up") or ())


def gave_up(key: str, said: object) -> bool:
    """Whether ``said``, what a computer answers as its ``given_up``, shows that ``key`` is no device's any more."""
    return isinstance(said, list) and any(
        isinstance(one, dict) and one.get("key") == key and check(key, str(one.get("sig")), "given-up", key)
        for one in said[:_GIVEN_UP])


# ---- a copied folder or a repair -------------------------------------------------


def changed() -> bool:
    """Whether the key was replaced because this is another computer or profile, and nobody has said why yet."""
    _private()
    found = _read(_path("device-key.old.json"))
    return found is not None and not found.get("answer")


def answer_changed(same: bool) -> None:
    """The person's answer: ``same`` computer after a repair or a move, or a second one."""
    from openprogram.state.files.private import _private_file_lock

    path = _path("device-key.old.json")
    with _private_file_lock(path, root=path.parent):
        found = _read(path)
        if found is not None:
            _write(path, {**found, "answer": "same" if same else "other"})


def replaced() -> str:
    """The key this same computer had before a repair, to be removed from the list it joins again; "" when none."""
    found = _read(_path("device-key.old.json"))
    return _public_of(unb64(found["private"])) if found is not None and found.get("answer") == "same" else ""


__all__ = ["answer_changed", "b64", "changed", "check", "derived", "gave_up", "given_up", "is_key", "public", "renew",
           "replaced", "sign", "signed_bytes", "unb64"]
