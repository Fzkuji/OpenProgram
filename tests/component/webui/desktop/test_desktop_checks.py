"""Bridge: run the desktop-side node check harnesses as part of pytest.

Both scripts are real harnesses, but nothing used to run them — so
check-webtab-navigation.js sat broken on a clean checkout for a long time
without anyone noticing. Running them here (and from `npm run check` in
apps/desktop/package.json) means they fail loudly instead of rotting.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DESKTOP = Path(__file__).resolve().parents[4] / "apps" / "desktop"
SCRIPTS = (
    "web-views/check-webtab-navigation.js",
    "web-views/check-tab-transfer-store.js",
    "windows/check-window-state.js",
)


@pytest.mark.slow
@pytest.mark.parametrize("script", SCRIPTS)
def test_desktop_check_script_passes(script: str, tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    # The scripts load the real main process code, which reads the profile's
    # port from the environment and the home folder; they get neither from
    # this machine, so a running App or a port set here changes nothing.
    environment = {name: value for name, value in os.environ.items()
                   if name not in ("OPENPROGRAM_WEB_PORT", "OPENPROGRAM_PROFILE", "OPENPROGRAM_DESKTOP_URL")}
    environment.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    result = subprocess.run(
        [node, f"tests/{script}"],
        cwd=DESKTOP,
        capture_output=True,
        text=True,
        timeout=300,
        env=environment,
    )
    assert result.returncode == 0, (
        f"apps/desktop/tests/{script} failed:\n{result.stdout}\n{result.stderr}"
    )


def test_check_scripts_are_wired_into_npm_check():
    """The harnesses must stay reachable from `npm run check` too, so a
    desktop-only workflow catches them without going through pytest."""
    package = json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))
    scripts = package["scripts"]
    aggregate = scripts.get("check", "")
    for script in SCRIPTS:
        name = next(
            (key for key, value in scripts.items() if script in value and key != "check"),
            None,
        )
        assert name, f"apps/desktop/package.json has no check:* script running {script}"
        assert name in aggregate, f"`npm run check` does not run {name}"
