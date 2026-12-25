"""What Windows records about who may use a file or folder."""
from __future__ import annotations

import re


def trustees(sddl: str) -> set[str]:
    """Whom the entries of an access list in SDDL give access: aliases (``BU``) and SIDs."""
    assert "(" in sddl, "a list without entries, or none at all, which lets everybody in"
    return {found[1] for found in re.finditer(r"\((?:A|OA|XA);(?:[^;()]*;){4}([^;()]+)", sddl)}


def access_list(path) -> str:
    """The access control list of ``path`` in SDDL (Windows only).

    ``D:P`` at the start is a list that takes nothing from the folder above.
    """
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    dacl = 4
    descriptor, needed = ctypes.create_string_buffer(16384), wintypes.DWORD()
    if not security.GetFileSecurityW(str(path), dacl, descriptor, len(descriptor), ctypes.byref(needed)):
        raise ctypes.WinError(ctypes.get_last_error())
    text = wintypes.LPWSTR()
    if not security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, dacl, ctypes.byref(text), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value or ""
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(ctypes.cast(text, ctypes.c_void_p))


def set_access_list(path, sddl: str) -> None:
    """Give ``path`` the access control list ``sddl`` (Windows only)."""
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    dacl = 4
    descriptor = ctypes.c_void_p()
    if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not security.SetFileSecurityW(wintypes.LPCWSTR(str(path)), dacl, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(descriptor)
