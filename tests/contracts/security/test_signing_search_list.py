"""One module changes keychains and the keychain search list, so that its rules hold everywhere.

The rules are in ``openprogram/operations/self_update/delivery/signing_keychain.py``
and tested in ``tests/component/self_update/delivery/test_signing_keychain.py``.
"""
from __future__ import annotations

import re

from tests.support.repository import ROOT, tracked_source_files

OWNER = "openprogram/operations/self_update/delivery/signing_keychain.py"
_COMMANDS = re.compile(r"\b(?:(?:list|create|delete|lock|unlock|default|login)-keychains?"
                       r"|set-keychain-(?:settings|password)|set-key-partition-list)\b")


def test_only_the_signing_module_changes_a_keychain_or_the_search_list() -> None:
    callers = {path.relative_to(ROOT).as_posix()
               for path in tracked_source_files("openprogram", "apps", "scripts", "examples", "website", ".github")
               if _COMMANDS.search(path.read_text(encoding="utf-8", errors="replace"))}
    assert callers <= {OWNER}, "use signing_keychain.on_search_list, unlock and create"
