"""Installing packages never reaches through a worktree's link into another checkout."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from ._support import ROOT

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="a bash script")


def test_a_linked_node_modules_is_left_alone(tmp_path: Path) -> None:
    other = tmp_path / "other"
    checkout = tmp_path / "checkout"
    script = checkout / "scripts/release/install-node-dependencies.sh"
    script.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts/release/install-node-dependencies.sh", script)
    for place in ("node_modules", "apps/web/node_modules"):
        (other / place / "react").mkdir(parents=True)
        (checkout / place).parent.mkdir(parents=True, exist_ok=True)
        (checkout / place).symlink_to(other / place)
    (checkout / "apps/cli/node_modules/ink").mkdir(parents=True)
    # What npm does to a folder it installs into, and how it was called.
    npm = tmp_path / "bin/npm"
    npm.parent.mkdir()
    npm.write_text('#!/bin/sh\npwd > called\necho "$@" >> called\nrm -rf node_modules/* apps/web/node_modules/*\n')
    npm.chmod(0o755)

    subprocess.run([str(script)], check=True, cwd=tmp_path, capture_output=True, timeout=30,
                   env={**os.environ, "PATH": f"{npm.parent}{os.pathsep}{os.environ['PATH']}"})

    where, arguments = (checkout / "called").read_text().splitlines()
    assert Path(where).samefile(checkout) and arguments == "ci --ignore-scripts"
    assert (other / "node_modules/react").is_dir() and (other / "apps/web/node_modules/react").is_dir()
    assert (checkout / "apps/cli/node_modules/ink").is_dir()
