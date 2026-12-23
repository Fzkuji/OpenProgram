"""An application environment finds the host's packages under any code page.

``openprogram-host.pth`` is read by the interpreter's ``site`` module. The first
releases of Python 3.12 decode it in the locale encoding and nothing else; later
ones try UTF-8 first. The locale encoding may have no form for a user name, as
code page 1252 has none for a Chinese one, so the file is ASCII. macOS's
``zh_CN.GBK`` locale stands in for a Chinese Windows code page.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.programs._host.ui import catalog

ROOT = Path(__file__).resolve().parents[3]
LOCALE = "zh_CN.GBK"

_CHILD = r"""
import locale, site, sys
from pathlib import Path
from openprogram.programs._host.ui.catalog import write_host_path_file

assert locale.getencoding().upper() == "GBK", locale.getencoding()
location = Path(sys.argv[1])
host = location / "\u7528\u6237" / "site-packages"
host.mkdir(parents=True)
written = write_host_path_file(location, [str(host)])
assert written.read_bytes().isascii()
site.addpackage(str(location), written.name, None)
assert str(host) in sys.path, ascii(sys.path)
"""


def _locale_exists() -> bool:
    if sys.platform == "win32":
        return False
    probe = subprocess.run(
        [sys.executable, "-c", "import locale; print(locale.getencoding())"],
        env={**os.environ, "LC_ALL": LOCALE, "PYTHONUTF8": "0"},
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return probe.stdout.strip().upper() == "GBK"


@pytest.mark.skipif(not _locale_exists(), reason=f"the {LOCALE} locale is not installed")
def test_a_host_path_outside_ascii_is_read_back_in_the_locale_encoding(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", _CHILD, str(tmp_path)],
        cwd=ROOT, env={**os.environ, "LC_ALL": LOCALE, "PYTHONUTF8": "0", "PYTHONPATH": str(ROOT)},
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("user", ["Zoe", "张三 O'Łé"])
def test_a_real_environment_imports_the_packages_of_any_users_host(tmp_path, monkeypatch, user):
    # No Windows code page has all of these characters.
    host = tmp_path / user / "site-packages"
    host.mkdir(parents=True)
    (host / "host_probe.py").write_text("FOUND = True\n", encoding="utf-8")
    environment = tmp_path / user / "environment"
    subprocess.run([catalog.base_interpreter(), "-m", "venv", "--without-pip", str(environment)],
                   check=True, capture_output=True, timeout=120)
    monkeypatch.setattr(catalog.site, "getsitepackages", lambda: [str(host)])
    catalog._sync_host_path_files(environment)

    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    child = {name: value for name, value in os.environ.items() if not name.startswith("PYTHON")}
    done = subprocess.run([str(python), "-c", "import host_probe; print(ascii(host_probe.__file__))"],
                          env=child, cwd=tmp_path, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().decode("ascii") == ascii(str(host / "host_probe.py"))

    # A file that is current stays as it is.
    monkeypatch.setattr(catalog, "write_host_path_file", lambda *_: pytest.fail("written again"))
    catalog._sync_host_path_files(environment)
