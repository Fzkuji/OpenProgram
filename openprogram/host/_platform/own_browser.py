"""How a browser OpenProgram starts for itself is kept from the person's stored passwords."""
from __future__ import annotations

import sys


def own_profile_arguments() -> list[str]:
    """What a Chromium started on a profile OpenProgram made is given, so that it asks for no password.

    Chromium encrypts a profile's cookies with a key from the keychain on macOS
    and from the desktop's password store on Linux; either may ask the person
    at the screen. These have it use a fixed key. Playwright's ``launch`` gives
    both itself. Never for a profile of the person's: its cookies are encrypted
    with the real key and cannot be read with this one.
    """
    if sys.platform == "darwin":
        return ["--use-mock-keychain"]
    return ["--password-store=basic"] if sys.platform.startswith("linux") else []
