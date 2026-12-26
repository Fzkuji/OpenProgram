"""agy's own Google sign-in where this computer keeps it, read and written in place.

After yetone/magpie ``internal/provider/agy_keyring.go``,
``agy_keyring_windows.go`` and ``agy_keyring_other.go`` (MIT License,
Copyright (c) yetone). agy keeps its sign-in where go-keyring puts it: one
entry, service ``gemini`` and user ``antigravity``, in the system's keyring.
The Antigravity app (2.x) reads the same entry, so whichever account is in it
is the account both are signed in to. The value is JSON
(``{"token": {access_token, refresh_token, expiry, …}, "auth_method":
"consumer", "id_token_email": …}``); on macOS go-keyring writes it behind
``go-keyring-base64:`` (an older one hex-encoded it behind
``go-keyring-encoded:``), on Windows as the credential's bytes, on Linux to the
Secret Service as it is. Where agy has no keyring to use (WSL, a Linux with no
D-Bus session) it keeps the same JSON in a file instead,
``.gemini/antigravity-cli/antigravity-oauth-token`` under its home.

OpenProgram writes it only to switch agy to another of its accounts
(``agy_accounts.switch``), and only in place: macOS' item is updated
(``add-generic-password -U``, which keeps its access list, so agy still reads
it without asking), never deleted and added again; Windows' credential is
written over by ``CredWriteW``; Linux' item is stored over by ``secret-tool``,
the file replaced by a rename. The value never goes on a command line, and is
never logged.

Under pytest the system's store is never reached: :data:`keyring_here` is
what tests replace with a stand-in.
"""
from __future__ import annotations
from ..edit import Explained

import base64
import binascii
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Protocol

SERVICE = "gemini"
USER = "antigravity"
#: What agy signs in with in place of its stored sign-in: a Gemini or Google
#: API key, Application Default Credentials, Vertex AI. Set, the keyring isn't
#: what agy runs on.
ENV_SIGN_INS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH", "GOOGLE_GENAI_USE_VERTEXAI")
#: How long one run of the tool that reads or writes the keyring may take.
KEY_WAIT = 15.0


class NoEntry(Exception):
    """agy has no sign-in stored."""


class KeyringError(Explained):
    """The store couldn't be read or written: this says nothing of what is in it."""


class Keyring(Protocol):
    """agy's own sign-in where this computer keeps it. ``read`` answers the
    JSON, :class:`NoEntry` when there is none; any other failure is a
    :class:`KeyringError`, which says nothing of what is there. One ``by_act``
    is reached only by an act of the person's, never to show who agy is on."""

    by_act: bool = False

    def read(self) -> str: ...

    def write(self, value: str) -> None: ...

    def where(self) -> str: ...


def token_file(home: Path | str) -> Path:
    """Where an agy whose home is ``home`` keeps its sign-in when it uses no
    keyring: agy's own under the user's home on such a computer, and every
    account OpenProgram keeps under that account's home (``agy_accounts.home_of``)."""
    return Path(home) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def decode(raw: str) -> str:
    """A stored value's JSON as go-keyring wrote it."""
    value = (raw or "").strip()
    if value.startswith("go-keyring-base64:"):
        try:
            return base64.b64decode(value[len("go-keyring-base64:"):], validate=True).decode("utf-8")
        except (binascii.Error, ValueError):
            return value
    if value.startswith("go-keyring-encoded:"):
        try:
            return bytes.fromhex(value[len("go-keyring-encoded:"):]).decode("utf-8")
        except ValueError:
            return value
    return value


def write_private(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data``, readable by the user alone (magpie
    ``writePrivateQuiet``): a temp file beside it renamed over it."""
    from ..edit.text import write_bytes_atomic
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    write_bytes_atomic(path, data, keep_mode=False, mode=0o600)


class FileStore:
    """agy's file sign-in, replaced whole by a rename."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def where(self) -> str:
        return str(self.path)

    def read(self) -> str:
        try:
            return decode(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise NoEntry("agy has no sign-in stored") from exc
        except OSError as exc:
            raise KeyringError(str(exc)) from exc

    def write(self, value: str) -> None:
        try:
            write_private(self.path, value.encode("utf-8"))
        except OSError as exc:
            raise KeyringError(str(exc)) from exc


def _hex_text(out: str) -> str:
    """``security -w`` prints a secret holding a byte it can't show as hex."""
    text = out.strip()
    if text and len(text) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in text):
        try:
            decoded = bytes.fromhex(text).decode("utf-8")
        except ValueError:
            return text
        if decoded.lstrip().startswith(("{", "go-keyring-")):
            return decoded
    return text


class MacKeychain:
    """The login keychain's generic password, through ``security`` as
    go-keyring runs it: the item's access list names ``security``, so agy,
    which reads it through ``security`` too, still reads it without a prompt
    after OpenProgram wrote it. Read and written only as the person turns on
    Only switch agy's sign-in or picks an account (``host/_platform/keychain.py``)."""

    by_act = True

    def where(self) -> str:
        return "macOS' keychain"

    @staticmethod
    def _permitted() -> bool:
        from .agy_accounts import switch_only
        return switch_only()

    def read(self) -> str:
        from openprogram.host._platform import keychain
        try:
            return decode(_hex_text(keychain.read_password("agy", SERVICE, USER, permitted=self._permitted())))
        except keychain.NoItem as exc:
            raise NoEntry("agy has no sign-in stored") from exc
        except keychain.KeychainError as exc:
            raise KeyringError(str(exc)) from exc

    def write(self, value: str) -> None:
        """The value goes base64-encoded behind go-keyring's prefix, which agy decodes."""
        from openprogram.host._platform import keychain
        enc = "go-keyring-base64:" + base64.b64encode(value.encode("utf-8")).decode("ascii")
        try:
            keychain.write_password("agy", SERVICE, USER, enc, permitted=self._permitted())
        except keychain.KeychainError as exc:
            raise KeyringError(str(exc)) from exc


class SecretTool:
    """The Secret Service's item go-keyring keeps, by its attributes service and username."""

    def __init__(self, path: str) -> None:
        self.path = path

    def where(self) -> str:
        return "the Secret Service"

    def read(self) -> str:
        try:
            done = subprocess.run([self.path, "lookup", "service", SERVICE, "username", USER],
                                  capture_output=True, text=True, timeout=KEY_WAIT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise KeyringError("the Secret Service didn't give agy's sign-in to OpenProgram",
                               zh="Secret Service 没有把 agy 的登录信息交给 OpenProgram") from exc
        if done.returncode == 0 and done.stdout.strip():
            return decode(done.stdout)
        # secret-tool exits 1 saying nothing when no item matches; a keyring it couldn't reach it says so
        if done.returncode == 1 and not done.stderr.strip():
            raise NoEntry("agy has no sign-in stored")
        raise KeyringError("the Secret Service didn't give agy's sign-in to OpenProgram",
                           zh="Secret Service 没有把 agy 的登录信息交给 OpenProgram")

    def write(self, value: str) -> None:
        try:
            done = subprocess.run([self.path, "store", f"--label=Password for '{USER}' on '{SERVICE}'",
                                   "service", SERVICE, "username", USER],
                                  input=value, capture_output=True, text=True, timeout=KEY_WAIT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise KeyringError("the Secret Service didn't take agy's sign-in", zh="Secret Service 没有接受 agy 的登录信息") from exc
        if done.returncode != 0:
            raise KeyringError("the Secret Service didn't take agy's sign-in", zh="Secret Service 没有接受 agy 的登录信息")


class WinCredential:
    """Credential Manager's generic credential ``gemini:antigravity``, its blob the value's bytes as they are."""

    target = f"{SERVICE}:{USER}"

    def where(self) -> str:
        return "Windows' Credential Manager"

    def read(self) -> str:
        return decode(cred_read(self.target).decode("utf-8", "replace"))

    def write(self, value: str) -> None:
        cred_write(self.target, USER, value.encode("utf-8"))


def _credential_type():  # pragma: no cover - Windows only
    import ctypes
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR)]
    return CREDENTIAL


def _cred_read(target: str) -> bytes:  # pragma: no cover - Windows only
    import ctypes
    CREDENTIAL = _credential_type()
    found = ctypes.POINTER(CREDENTIAL)()
    advapi = ctypes.windll.advapi32  # type: ignore[attr-defined]
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(found)):  # CRED_TYPE_GENERIC
        error = ctypes.GetLastError()  # type: ignore[attr-defined]
        if error == 1168:  # ERROR_NOT_FOUND
            raise NoEntry("agy has no sign-in stored")
        raise KeyringError(f"CredReadW: {ctypes.WinError(error)}")  # type: ignore[attr-defined]
    try:
        size = found.contents.CredentialBlobSize
        if not size or not found.contents.CredentialBlob:
            return b""
        return bytes(ctypes.string_at(found.contents.CredentialBlob, size))
    finally:
        advapi.CredFree(found)


def _cred_write(target: str, user: str, blob: bytes) -> None:  # pragma: no cover - Windows only
    import ctypes
    if not blob:
        raise KeyringError("no sign-in to write", zh="没有可写入的登录信息")
    CREDENTIAL = _credential_type()
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    credential = CREDENTIAL(Type=1, TargetName=target, UserName=user,  # CRED_TYPE_GENERIC
                            CredentialBlobSize=len(blob), CredentialBlob=buffer,
                            Persist=2)  # CRED_PERSIST_LOCAL_MACHINE
    if not ctypes.windll.advapi32.CredWriteW(ctypes.byref(credential), 0):  # type: ignore[attr-defined]
        raise KeyringError(f"CredWriteW: {ctypes.WinError()}")  # type: ignore[attr-defined]


def _cred_unsupported(*_: object) -> bytes:
    raise KeyringError("Credential Manager is Windows'")


#: Credential Manager's read and write; off Windows they refuse.
cred_read: Callable[[str], bytes] = _cred_read if sys.platform == "win32" else _cred_unsupported
cred_write: Callable[[str, str, bytes], None] = (_cred_write if sys.platform == "win32"
                                                 else _cred_unsupported)  # type: ignore[assignment]


def linux_uses_file() -> bool:
    """agy keeps its sign-in in its file rather than the Secret Service on this
    Linux: under WSL, or with no D-Bus session."""
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    if Path("/proc/sys/fs/binfmt_misc/WSLInterop").exists():
        return True
    return not os.environ.get("DBUS_SESSION_BUS_ADDRESS")


def system_keyring() -> Keyring:
    """agy's sign-in store on this computer; :class:`KeyringError` where agy
    signs in another way, or OpenProgram can't reach it."""
    for name in ENV_SIGN_INS:
        if os.environ.get(name):
            raise KeyringError(f"agy signs in with {name} here, not with an account in the keyring",
                               zh=f"agy 在这里使用 {name} 登录，不使用密钥环中的账号")
    if sys.platform.startswith("linux") and linux_uses_file():
        return FileStore(token_file(Path.home()))
    if sys.platform not in ("darwin", "win32") and not sys.platform.startswith("linux"):
        raise KeyringError(f"OpenProgram doesn't switch agy's account on {sys.platform}",
                           zh=f"OpenProgram 不支持在 {sys.platform} 上切换 agy 的账号")
    if os.environ.get("PYTEST_CURRENT_TEST"):
        # the developer's own keychain is never a test's
        raise KeyringError("the system's keyring is never reached under tests")
    if sys.platform == "darwin":
        return MacKeychain()
    if sys.platform == "win32":
        return WinCredential()
    found = shutil.which("secret-tool")
    if not found:
        raise KeyringError("OpenProgram needs secret-tool (libsecret-tools) to switch agy's account here",
                           zh="OpenProgram 需要 secret-tool（libsecret-tools）才能在这里切换 agy 的账号")
    return SecretTool(found)


#: agy's sign-in store on this computer; a test puts a stand-in in its place.
keyring_here: Callable[[], Keyring] = system_keyring
