"""Whether a file is its owner's alone, on each system's terms."""
from __future__ import annotations

import os
import stat


def assert_owner_only(path) -> None:
    """Nobody but the file's owner may read ``path``.

    POSIX says it with mode 0600. Windows has no such bits, and OpenProgram
    keeps the access a file inherits there (``restrict_to_user``): the folder
    decides, which pytest makes with an access list of the owner, SYSTEM and
    Administrators. The file may name nobody whom the folder does not name.
    """
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, path
        return
    from tests.support.windows_acl import access_list, trustees
    own = {"SY", "BA", "OW"}
    listed = trustees(access_list(path))
    others = listed - own - trustees(access_list(os.path.dirname(os.path.abspath(path))))
    assert listed and not others, f"{path} also gives access to {sorted(others)}"
