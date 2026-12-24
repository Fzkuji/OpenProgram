"""The release workflow runs its scripts with a Python that has no package installed."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[4]
SCRIPTS = ("build-launcher.py", "build-macos-runtime-app.py", "build-release-seed.sh", "publish-updates.py",
           "runtime-wheels.py", "smoke-thin-shell.sh", "verify-release-version.py")


def test_what_the_release_scripts_import_needs_no_installed_package() -> None:
    imports = {line.split("#")[0].strip() for name in SCRIPTS
               for line in re.findall(r"^ *(from openprogram[.\w]* import .+)$",
                                      (ROOT / "scripts/release" / name).read_text(encoding="utf-8"), re.MULTILINE)}
    assert len(imports) >= 10

    done = subprocess.run([sys.executable, "-S", "-E", "-B", "-c",
                           f"import sys; sys.path.insert(0, {str(ROOT)!r})\n" + "\n".join(sorted(imports))],
                          capture_output=True, text=True, timeout=120)

    assert done.returncode == 0, done.stderr
