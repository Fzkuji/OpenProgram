"""Claude Desktop's sealed configLibrary secrets, opened where they can be.

After yetone/magpie ``internal/agent/desktopseal.go`` and
``desktopseal_windows.go`` (MIT License, Copyright (c) yetone). Claude
Desktop 4.4212 keeps the secrets of its configLibrary profiles encrypted at
rest: at every start it writes each one it finds in the clear
(``inferenceGatewayApiKey`` among them) back as::

    "__sealed__:v1:" + base64(protect("anthropic.claude.crossProfileSecret.v1:" +
      {"configLibrary":{"key":"inferenceGatewayApiKey","value":"<the key>"}}))

``protect`` is the user's DPAPI on Windows and Electron's safeStorage (the
Keychain) on macOS. Desktop sends the gateway the key as it was, so a sealed
value is no sign the key changed. On Windows it is opened here with DPAPI
(``CryptUnprotectData``, never prompting); elsewhere what it holds stays
unknown, which is not the same as changed.
"""
from __future__ import annotations

import base64
import binascii
import json
import sys
from typing import Optional

SEALED = "__sealed__:v1:"
SEALED_WITH = "anthropic.claude.crossProfileSecret.v1:"
#: The entropy Desktop's native userDpapiProtect gives CryptProtectData: its
#: secret's purpose.
ENTROPY = b"anthropic.claude.crossProfileSecret.v1"


def sealed(value: object) -> bool:
    return isinstance(value, str) and value.lstrip(" \t\r\n").startswith(SEALED)


def _unprotect(blob: bytes) -> Optional[bytes]:
    """What Desktop sealed with the user's DPAPI, opened; ``None`` outside
    Windows or when it can't be opened."""
    if sys.platform != "win32" or not blob:
        return None
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob_of(data: bytes) -> Blob:
        buffer = ctypes.create_string_buffer(data, len(data))
        return Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    CRYPTPROTECT_UI_FORBIDDEN = 0x1
    given, entropy, out = blob_of(blob), blob_of(ENTROPY), Blob()
    if not crypt32.CryptUnprotectData(ctypes.byref(given), None, ctypes.byref(entropy), None, None,
                                      CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
        return None
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def desktop_open(key: str, value: object, unprotect=None) -> tuple[str, bool]:
    """The value Desktop keeps at ``key`` of a configLibrary profile as
    Desktop reads it, and whether it is known (magpie ``desktopOpen``):
    ``value`` itself, or what a sealed one opens to. A sealed value that
    can't be opened here (another system's keystore, another user's, or not
    one of Desktop's) is unknown."""
    if not isinstance(value, str):
        return "", True
    text = value.lstrip(" \t\r\n")
    if not text.startswith(SEALED):
        return value, True
    try:
        blob = base64.b64decode(text[len(SEALED):].strip(), validate=True)
    except (binascii.Error, ValueError):
        return "", False
    plain = (unprotect or _unprotect)(blob)
    if plain is None:
        return "", False
    try:
        opened = plain.decode("utf-8")
    except UnicodeDecodeError:
        return "", False
    if not opened.startswith(SEALED_WITH):
        return "", False
    try:
        doc = json.loads(opened[len(SEALED_WITH):])
    except ValueError:
        return "", False
    library = doc.get("configLibrary") if isinstance(doc, dict) else None
    # Desktop opens a value only for the key it was sealed for
    if not isinstance(library, dict) or library.get("key") != key or not isinstance(library.get("value"), str):
        return "", False
    return library["value"], True
