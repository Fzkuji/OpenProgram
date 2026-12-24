"""What a test needs of the computer it runs on, as marks with the reason it is skipped without."""
from __future__ import annotations

import shutil
import sys

import pytest

#: The update from source whose controller launchd starts (``control/backend.py``: ``legacy_app``) refuses other systems.
macos_source_update = pytest.mark.skipif(
    sys.platform == "win32", reason="the update of a packaged App from source, its controller and its repair run on macOS")
node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
posix_modes = pytest.mark.skipif(sys.platform == "win32", reason="a file of Windows has no owner, group and other bits")

__all__ = ["macos_source_update", "node", "posix_modes"]
