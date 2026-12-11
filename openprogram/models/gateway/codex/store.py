"""Codex's own ChatGPT sign-in, read and written where Codex keeps it.

After yetone/magpie ``internal/provider/codex_store.go`` (MIT License,
Copyright (c) yetone).

Codex's ``config.toml`` says where (``cli_auth_credentials_store``):
``"file"`` (the default) is ``auth.json`` in ``CODEX_HOME``; ``"keyring"``
the system keychain alone; ``"auto"`` the keychain, else ``auth.json``, read
and saved in that order; ``"ephemeral"`` Codex's memory. With ``[features]
secret_auth_storage`` on (the default on Windows), keyring and auto mean
Codex's encrypted auth storage instead of the keychain item.

The keychain item is read and written on macOS only, through ``security``:
the generic password of service ``Codex Auth`` and account ``cli|<the first
16 hex digits of the SHA-256 of the canonical CODEX_HOME>``, holding
``auth.json``'s JSON on one line. Reading its secret may put macOS's
prompts up (the keychain's password, then whether ``security`` may have
the item), so a read is kept while the item's modification date, read with
no prompt, is unchanged; a refusal or a prompt left unanswered is kept ten
minutes, so the prompt isn't put up again at once. A reader waits
:data:`HOLD` seconds for a read in flight and is told one is waiting after
that; the read goes on while the user answers, and what it gets is kept.
Elsewhere, and for the encrypted storage, keyring reads as not known and
auto as ``auth.json``, which is what Codex falls back to.

The sign-in is never logged; neither ``security``'s output nor its
arguments go into an error.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SERVICE = "Codex Auth"
#: How long a reader waits on a read of the secret in flight (magpie ``keychainHold``).
HOLD = 5.0
#: How long a read of the secret may take: the user answers macOS's prompts in it.
ASK = 120.0
#: How long the item is gone by a kept read before its date is looked at again.
CHECK = 10.0
#: How long a refusal, or a prompt with no answer, is kept.
REFUSED_FOR = 600.0


class SignedOut(Exception):
    """No sign-in where Codex keeps it: signed out, as far as can be seen."""


class StoreError(Exception):
    """Codex keeps its sign-in where it couldn't be read, so whether it is
    signed in, and to whom, isn't known (magpie ``codexStoreError``)."""

    def __init__(self, message: str, *, keychain: bool = False, retry: bool = False) -> None:
        super().__init__(message)
        self.keychain = keychain
        self.retry = retry


class KeychainRefused(Exception):
    pass


class KeychainNoAnswer(Exception):
    pass


class KeychainWaiting(Exception):
    pass


class KeychainMissing(Exception):
    pass


class KeychainUnread(Exception):
    pass


@dataclass(frozen=True)
class Setting:
    """Where ``config.toml`` in a Codex folder has the sign-in kept."""

    mode: str = "file"
    secrets: bool = False

    def keychain_item(self) -> bool:
        """The store is the keychain item read here."""
        return self.mode in ("keyring", "auto") and not self.secrets and keychain_here()

    def where(self) -> str:
        if self.secrets:
            return "Codex's encrypted auth storage (features.secret_auth_storage)"
        return "the macOS keychain" if sys.platform == "darwin" or keychain_here() else "the system keychain"


class SecurityKeychain:
    """macOS's ``security``, as Codex's item is reached in it."""

    def _run(self, args: list[str], timeout: float, *, text: Optional[bytes] = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(["security", *args], capture_output=True, timeout=timeout, input=text, check=False)
        except subprocess.TimeoutExpired as exc:
            raise KeychainNoAnswer("macOS's keychain prompt got no answer in time") from exc
        except OSError as exc:
            raise KeychainUnread("the keychain didn't give it to OpenProgram") from exc

    @staticmethod
    def _failed(code: int) -> Exception:
        if code == 44:
            return KeychainMissing()
        if code in (51, 128):
            return KeychainRefused("macOS's keychain prompt was denied or cancelled")
        return KeychainUnread("the keychain didn't give it to OpenProgram")

    def find(self, service: str, account: str) -> bytes:
        done = self._run(["find-generic-password", "-s", service, "-a", account, "-w"], ASK)
        if done.returncode != 0:
            raise self._failed(done.returncode)
        return _keychain_text(done.stdout.strip())

    def stat(self, service: str, account: str) -> str:
        """The item's modification date, read without its secret (no prompt)."""
        done = self._run(["find-generic-password", "-s", service, "-a", account], 10)
        if done.returncode != 0:
            raise self._failed(done.returncode)
        for line in done.stdout.splitlines():
            if b'"mdat"<timedate>=' in line:
                value = line.split(b'"mdat"<timedate>=', 1)[1].strip()
                if value:
                    return value.decode("utf-8", "replace")
        raise KeychainUnread("the keychain item has no modification date")

    def put(self, service: str, account: str, secret: bytes) -> None:
        done = self._run(["add-generic-password", "-U", "-s", service, "-a", account, "-w",
                          secret.decode("utf-8")], 10)
        if done.returncode != 0:
            raise KeychainUnread("the keychain didn't take the sign-in")

    def remove(self, service: str, account: str) -> None:
        done = self._run(["delete-generic-password", "-s", service, "-a", account], 10)
        if done.returncode not in (0, 44):
            raise KeychainUnread("the keychain didn't remove the sign-in")


def _keychain_text(raw: bytes) -> bytes:
    """``security -w`` prints a secret holding a newline as hex."""
    try:
        if raw and len(raw) % 2 == 0 and all(c in b"0123456789abcdefABCDEF" for c in raw):
            decoded = bytes.fromhex(raw.decode("ascii"))
            if decoded.lstrip().startswith(b"{"):
                return decoded
    except ValueError:
        pass
    return raw


#: The keychain as Codex's item is reached in it; tests put a fake here.
keychain = SecurityKeychain()
#: Whether the item is read on this system (macOS); a module value so tests can say.
_KEYCHAIN_HERE: Optional[bool] = None


def keychain_here() -> bool:
    return sys.platform == "darwin" if _KEYCHAIN_HERE is None else _KEYCHAIN_HERE


def _secrets_default() -> bool:
    return sys.platform == "win32"


def keychain_account(home: Path) -> str:
    """Codex's ``compute_store_key`` for ``home``."""
    path = str(home)
    try:
        path = os.path.realpath(os.path.abspath(home))
    except OSError:
        pass
    return "cli|" + hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]


def setting(home: Path) -> Setting:
    """``config.toml``'s word on where the sign-in is kept; no file or no key
    is ``file``. A file that doesn't parse, or a value Codex doesn't know,
    raises :class:`StoreError`."""
    import tomllib
    path = home / "config.toml"
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return Setting("file", _secrets_default())
    except (OSError, ValueError) as exc:
        raise StoreError(f"{path} doesn't read as TOML") from exc
    features = doc.get("features") if isinstance(doc.get("features"), dict) else {}
    secrets = features.get("secret_auth_storage")
    mode = str(doc.get("cli_auth_credentials_store") or "file")
    if mode not in ("file", "keyring", "auto", "ephemeral"):
        raise StoreError(f"cli_auth_credentials_store = {mode!r} in {path} isn't one Codex knows")
    return Setting(mode, secrets if isinstance(secrets, bool) else _secrets_default())


# The keychain item's reads, kept (magpie codexKeychainCache)

@dataclass
class _Read:
    data: Optional[bytes] = None
    error: Optional[Exception] = None
    mdat: str = ""
    at: float = 0.0
    checked: float = 0.0


@dataclass
class _Ask:
    done: threading.Event
    start: float
    data: Optional[bytes] = None
    error: Optional[Exception] = None


_lock = threading.Lock()
_reads: dict[str, _Read] = {}
_asks: dict[str, _Ask] = {}


def reset() -> None:
    """Drop what was kept of the keychain (a test's keychain is another)."""
    with _lock:
        _reads.clear()
        _asks.clear()


def forget() -> None:
    """Have the next read look at the item again; a refusal stands."""
    with _lock:
        for account, read in list(_reads.items()):
            if read.error is None:
                read.checked = 0.0
            elif isinstance(read.error, KeychainMissing):
                del _reads[account]


def _ask_run(account: str, ask: _Ask) -> None:
    try:
        try:
            mdat = keychain.stat(SERVICE, account)
        except KeychainMissing:
            raise
        except Exception:  # noqa: BLE001 - its date not known: the secret is read all the same
            mdat = ""
        data = keychain.find(SERVICE, account)
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            raise KeychainUnread("the keychain item isn't a Codex sign-in OpenProgram can read")
        ask.data = data
        error: Optional[Exception] = None
    except Exception as exc:  # noqa: BLE001 - kept as the read's answer
        ask.error = error = exc
        mdat = ""
    now = time.monotonic()
    with _lock:
        _reads[account] = _Read(ask.data, error, mdat, now, now)
        if _asks.get(account) is ask:
            del _asks[account]
    ask.done.set()


def _ask(account: str) -> bytes:
    with _lock:
        ask = _asks.get(account)
        if ask is None:
            ask = _Ask(threading.Event(), time.monotonic())
            _asks[account] = ask
            threading.Thread(target=_ask_run, args=(account, ask), name="codex-keychain", daemon=True).start()
    ask.done.wait(max(0.0, HOLD - (time.monotonic() - ask.start)))
    if not ask.done.is_set():
        raise KeychainWaiting("OpenProgram is waiting for an answer to macOS's keychain prompt")
    if ask.error is not None:
        raise ask.error
    return ask.data or b""


def _find(home: Path, fresh: bool) -> bytes:
    """The item for ``home``; ``fresh`` looks at it now, for a read whose
    tokens will be spent or saved, and asks again past a refusal."""
    account = keychain_account(home)
    now = time.monotonic()
    with _lock:
        read = _reads.get(account)
    if read is not None:
        if read.error is None:
            if not fresh and now - read.checked < CHECK:
                return read.data or b""
        elif isinstance(read.error, KeychainMissing):
            if not fresh and now - read.at < CHECK:
                raise read.error
            read = None
        else:
            if not fresh and now - read.at < REFUSED_FOR:
                raise read.error
            read = None
    if read is not None:
        try:
            mdat = keychain.stat(SERVICE, account)
        except KeychainMissing as exc:
            with _lock:
                _reads[account] = _Read(None, exc, "", time.monotonic(), time.monotonic())
            raise
        except Exception:  # noqa: BLE001 - not known whether it changed
            if not fresh:
                return read.data or b""
            mdat = ""
        if mdat and mdat == read.mdat:
            with _lock:
                read.checked = time.monotonic()
            return read.data or b""
    return _ask(account)


def _keep_written(home: Path, data: bytes) -> None:
    account = keychain_account(home)
    try:
        mdat = keychain.stat(SERVICE, account)
    except Exception:  # noqa: BLE001 - its date not known: looked at again next time
        mdat = ""
    now = time.monotonic()
    with _lock:
        _reads[account] = _Read(data, None, mdat, now, now)


def _file(home: Path) -> bytes:
    try:
        return (home / "auth.json").read_bytes()
    except FileNotFoundError as exc:
        raise SignedOut() from exc


def _store_error(s: Setting, home: Path, cause: Optional[Exception] = None) -> StoreError:
    config = home / "config.toml"
    if s.mode == "ephemeral":
        return StoreError(f"Codex keeps its sign-in in its own memory (cli_auth_credentials_store = \"ephemeral\" "
                          f"in {config}), which no other program can read")
    if cause is not None:
        return StoreError(f"Codex keeps its sign-in in {s.where()} (cli_auth_credentials_store = {s.mode!r} in "
                          f"{config}), and {cause}", keychain=s.keychain_item(),
                          retry=isinstance(cause, (KeychainRefused, KeychainNoAnswer, KeychainWaiting, KeychainUnread)))
    return StoreError(f"Codex keeps its sign-in in {s.where()} (cli_auth_credentials_store = {s.mode!r} in "
                      f"{config}), which OpenProgram doesn't read")


def read(home: Path, fresh: bool = False) -> tuple[bytes, bool]:
    """Codex's sign-in under ``home`` as Codex would load it, and whether it
    came from the keychain item. Raises :class:`SignedOut` for none, and
    :class:`StoreError` for one kept where it couldn't be read. A
    ``config.toml`` that doesn't read leaves ``auth.json`` read."""
    try:
        s = setting(home)
    except StoreError:
        return _file(home), False
    if s.mode == "ephemeral":
        raise _store_error(s, home)
    if s.keychain_item():
        try:
            return _find(home, fresh), True
        except KeychainMissing:
            if s.mode == "keyring":
                raise SignedOut() from None
            return _file(home), False
        except Exception as exc:  # noqa: BLE001 - refused, unanswered, waiting
            if s.mode == "keyring":
                raise _store_error(s, home, exc) from None
            # auto: the file, as Codex falls back to it; one not there says
            # nothing, as Codex, which the item lets in, may be signed in
            try:
                return _file(home), False
            except SignedOut:
                raise _store_error(s, home, exc) from None
    if s.mode == "keyring":
        raise _store_error(s, home)
    if s.mode == "auto":
        try:
            return _file(home), False
        except SignedOut:
            raise _store_error(s, home) from None
    return _file(home), False


def known(home: Path) -> tuple[Optional[dict], bool]:
    """Codex's sign-in under ``home`` parsed, and whether the read says
    anything (magpie ``CodexSignInKnown``): none there, or kept where it
    isn't read here, is known; one that couldn't be read or doesn't parse
    (Codex rewrites ``auth.json`` in place as it refreshes) is not."""
    try:
        data, _ = read(home)
    except SignedOut:
        return None, True
    except StoreError as exc:
        return None, not exc.retry and not exc.keychain
    except OSError:
        return None, False
    try:
        parsed = json.loads(data)
    except ValueError:
        return None, False
    return (parsed, True) if isinstance(parsed, dict) else (None, False)


def _write(home: Path, data: bytes, in_keychain: bool) -> None:
    if not in_keychain:
        from ..edit import write_bytes_atomic
        write_bytes_atomic(home / "auth.json", data.strip() + b"\n", keep_mode=False, mode=0o600)
        return
    try:
        one = json.dumps(json.loads(data), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except ValueError as exc:
        raise StoreError("the Codex sign-in to save isn't JSON") from exc
    try:
        keychain.put(SERVICE, keychain_account(home), one)
    except Exception:
        forget()
        raise
    _keep_written(home, one)


def save(home: Path, data: bytes) -> None:
    """Make ``data`` the sign-in Codex goes by under ``home``, in the store its
    ``config.toml`` names (magpie ``saveCodexLogin``). The store's own
    sign-in is read first: one that wasn't read is never written over."""
    try:
        s = setting(home)
    except StoreError as exc:
        raise StoreError(f"where Codex keeps its sign-in isn't known ({exc}); nothing was changed") from exc
    if s.mode == "ephemeral":
        raise _store_error(s, home)
    if s.keychain_item():
        try:
            _find(home, True)
            there = True
        except KeychainMissing:
            there = False
        except Exception as exc:  # noqa: BLE001 - one not read is never written over
            raise _store_error(s, home, exc) from None
        try:
            _write(home, data, True)
            return
        except Exception:
            if s.mode == "keyring" or there:
                raise
        # auto with no item, and the keychain not taking one: Codex saves
        # to the file then, and loads it
    elif s.mode == "keyring":
        raise _store_error(s, home)
    elif s.mode == "auto" and not (home / "auth.json").exists():
        raise _store_error(s, home)
    home.mkdir(parents=True, exist_ok=True)
    _write(home, data, False)


def write_back(home: Path, data: bytes, in_keychain: bool) -> None:
    """Put a refreshed sign-in back where it was read from."""
    _write(home, data, in_keychain)
