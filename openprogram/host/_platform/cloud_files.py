"""Files whose content a cloud folder keeps elsewhere: iCloud Drive, OneDrive and others.

Such a file is listed with its name and size, and the system downloads its
content when a program opens it.
"""
from __future__ import annotations

import os

#: ``FILE_ATTRIBUTE_OFFLINE`` and ``FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS`` of Windows.
_WINDOWS_AWAY = 0x1000 | 0x400000
#: ``SF_DATALESS`` of macOS.
_MACOS_AWAY = 0x40000000


def content_is_away(info: os.stat_result) -> bool:
    """Whether opening the file that ``info`` is of would download its content first."""
    return bool(getattr(info, "st_file_attributes", 0) & _WINDOWS_AWAY or getattr(info, "st_flags", 0) & _MACOS_AWAY)


__all__ = ["content_is_away"]
