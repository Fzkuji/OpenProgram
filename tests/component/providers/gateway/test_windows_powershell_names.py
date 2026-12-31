"""A path in the profile's function in Windows PowerShell for a user whose name is outside ASCII:
PowerShell reads a profile without a byte order mark in the system's code page."""
from __future__ import annotations

from openprogram.models.gateway.agents import shellfn

NAME = "张三 é 100%"


def test_what_a_powershell_profile_holds_is_ascii() -> None:
    assert shellfn.ps_literal(f"C:\\Users\\{NAME}\\O'Neil\\python.exe").isascii()
    assert shellfn.ps_literal("C:\\it's") == "'C:\\it''s'"
