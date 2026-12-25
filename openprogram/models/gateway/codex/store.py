"""Codex's own ChatGPT sign-in, read and written where Codex keeps it in a file.

After yetone/magpie ``internal/provider/codex_store.go`` (MIT License,
Copyright (c) yetone).

Codex's ``config.toml`` says where (``cli_auth_credentials_store``):
``"file"`` (the default) is ``auth.json`` in ``CODEX_HOME``; ``"keyring"``
the system keychain alone; ``"auto"`` the keychain, else ``auth.json``, read
and saved in that order; ``"ephemeral"`` Codex's memory. With ``[features]
secret_auth_storage`` on (the default on Windows), keyring and auto mean
Codex's encrypted auth storage instead of the keychain.

Only ``auth.json`` is read and written here. A sign-in in the keychain or in
the encrypted auth storage is never looked for (:func:`kept_elsewhere`):
whether there is one is not known, and OpenProgram neither switches such a
Codex among its accounts nor sends its turns on another one. Its turns still
go on to OpenAI, on the sign-in Codex itself sends with each
(``beside.sent_signin``). Under ``auto`` a file that is there is the sign-in,
as Codex takes the file away when it saves elsewhere.

The sign-in is never logged.
"""
from __future__ import annotations
from ..edit import Explained

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


class SignedOut(Exception):
    """No sign-in where Codex keeps it: signed out."""


class StoreError(Explained):
    """Codex keeps its sign-in where it isn't read, so whether it is signed
    in, and to whom, isn't known (magpie ``codexStoreError``)."""


@dataclass(frozen=True)
class Setting:
    """Where ``config.toml`` in a Codex folder has the sign-in kept."""

    mode: str = "file"
    secrets: bool = False

    def where(self) -> str:
        if self.secrets:
            return "Codex's encrypted auth storage (features.secret_auth_storage)"
        return "macOS' keychain" if sys.platform == "darwin" else "the system's keychain"


def setting(home: Path) -> Setting:
    """``config.toml``'s word on where the sign-in is kept; no file or no key
    is ``file``. A file that doesn't parse, or a value Codex doesn't know,
    raises :class:`StoreError`."""
    import tomllib
    encrypted = sys.platform == "win32"
    path = home / "config.toml"
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return Setting("file", encrypted)
    except (OSError, ValueError) as exc:
        raise StoreError(f"{path} doesn't read as TOML", zh=f"{path} 不是有效的 TOML") from exc
    features = doc.get("features") if isinstance(doc.get("features"), dict) else {}
    secrets = features.get("secret_auth_storage")
    mode = str(doc.get("cli_auth_credentials_store") or "file")
    if mode not in ("file", "keyring", "auto", "ephemeral"):
        raise StoreError(f"cli_auth_credentials_store = {mode!r} in {path} isn't one Codex knows",
                         zh=f"{path} 中的 cli_auth_credentials_store = {mode!r} 不是 Codex 支持的值")
    return Setting(mode, secrets if isinstance(secrets, bool) else encrypted)


def kept_elsewhere(home: Path) -> bool:
    """Codex under ``home`` keeps its sign-in in the system's keychain or in its
    encrypted auth storage, or would (``auto`` with no ``auth.json``): not read,
    so not known to be signed in. ``setting(home).where()`` names the place."""
    try:
        s = setting(home)
    except StoreError:
        return False
    return s.mode == "keyring" or s.mode == "auto" and not (home / "auth.json").exists()


def _store_error(s: Setting, home: Path) -> StoreError:
    config = home / "config.toml"
    if s.mode == "ephemeral":
        return StoreError(f"Codex keeps its sign-in in its own memory (cli_auth_credentials_store = \"ephemeral\" "
                          f"in {config}), which no other program can read",
                          zh=f"Codex 把登录信息保存在自己的内存中（{config} 中 cli_auth_credentials_store = \"ephemeral\"），其他程序无法读取")
    return StoreError(f"Codex keeps its sign-in in {s.where()} (cli_auth_credentials_store = \"{s.mode}\" in "
                      f"{config}), which OpenProgram doesn't read; for OpenProgram to use it, set "
                      f"cli_auth_credentials_store = \"file\" there and run codex login",
                      zh=(f"Codex 把登录信息保存在 {s.where()}（{config} 中 cli_auth_credentials_store = \"{s.mode}\"），OpenProgram 不读取它；"
                          "要让 OpenProgram 使用它，请在那里设置 cli_auth_credentials_store = \"file\"，然后运行 codex login"))


def _file(home: Path) -> bytes:
    try:
        return (home / "auth.json").read_bytes()
    except FileNotFoundError as exc:
        raise SignedOut() from exc


def read(home: Path) -> bytes:
    """Codex's sign-in under ``home``, from its ``auth.json``. Raises
    :class:`SignedOut` for none, and :class:`StoreError` for one kept anywhere
    else. A ``config.toml`` that doesn't read leaves ``auth.json`` read."""
    try:
        s = setting(home)
    except StoreError:
        return _file(home)
    if s.mode in ("ephemeral", "keyring"):
        raise _store_error(s, home)
    try:
        return _file(home)
    except SignedOut:
        if s.mode == "auto":
            raise _store_error(s, home) from None
        raise


def known(home: Path) -> tuple[Optional[dict], bool]:
    """Codex's sign-in under ``home`` parsed, and whether the read says
    anything (magpie ``CodexSignInKnown``): none there, or one in Codex's own
    memory, is known; one :func:`kept_elsewhere`, or a file that doesn't parse
    (Codex rewrites ``auth.json`` in place as it refreshes), is not."""
    try:
        parsed = json.loads(read(home))
    except SignedOut:
        return None, True
    except StoreError:
        return None, not kept_elsewhere(home)
    except (OSError, ValueError):
        return None, False
    return (parsed, True) if isinstance(parsed, dict) else (None, False)


def save(home: Path, data: bytes) -> None:
    """Make ``data`` the sign-in Codex goes by under ``home`` (magpie
    ``saveCodexLogin``), where that is its ``auth.json``."""
    try:
        s = setting(home)
    except StoreError as exc:
        raise StoreError(f"where Codex keeps its sign-in isn't known ({exc}); nothing was changed",
                         zh=f"不知道 Codex 把登录信息保存在哪里（{exc.zh or exc}）；未作更改") from exc
    if s.mode in ("ephemeral", "keyring") or s.mode == "auto" and not (home / "auth.json").exists():
        raise _store_error(s, home)
    home.mkdir(parents=True, exist_ok=True)
    write_back(home, data)


def write_back(home: Path, data: bytes) -> None:
    """Put a refreshed sign-in back in the file it was read from."""
    from ..edit import write_bytes_atomic
    write_bytes_atomic(home / "auth.json", data.strip() + b"\n", keep_mode=False, mode=0o600)
