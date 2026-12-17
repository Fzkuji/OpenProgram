"""Two builds of the same docs write the same bytes.

Official versions and the versions an App builds itself share every file that
is the same, so a page that depends on when or where it was built is
downloaded and stored again each time.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[3]

# One build in a process of its own, as a release or the worker runs it.
BUILD = """
import sys, time
from pathlib import Path
root, later = Path(sys.argv[1]), float(sys.argv[2])
clock = time.time
time.time = lambda: clock() + later
from scripts.docs_site import build, generate_reference
generate = generate_reference.generate_all
generate_reference.generate_all = lambda: generate(root)
build.DOCS_ROOT, build.OUT_ROOT = root, root / "_site"
build.format_gate = dict
raise SystemExit(build.build())
"""


def _sources(root: Path) -> Path:
    text = ('<title>{0}</title><h1>{0}</h1><h2>Part</h2><pre><code class="language-python">x = {{1, 2}}</code></pre>'
            '<p><a href="a.html">a</a></p>')
    for name in ("B", "a", "_c"):
        for suffix in ("", ".zh"):
            page = root / "start" / f"{name}{suffix}.html"
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(text.format(name + suffix), encoding="utf-8")
    return root


def _start(root: Path, later: float, **environment: str) -> subprocess.Popen:
    home = root.parent / f"{root.name}-home"
    home.mkdir()
    return subprocess.Popen(
        [sys.executable, "-c", BUILD, str(root), str(later)], cwd=ROOT, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONPATH": str(ROOT), **environment},
    )


def _files(site: Path) -> dict[str, bytes]:
    return {path.relative_to(site).as_posix(): path.read_bytes() for path in site.rglob("*") if path.is_file()}


def test_time_hash_seed_terminal_and_locale_do_not_reach_the_site(tmp_path):
    first, second = _sources(tmp_path / "first"), _sources(tmp_path / "second")
    builds = [
        _start(first, 0, PYTHONHASHSEED="1", COLUMNS="80", TZ="UTC"),
        _start(second, 100_000, PYTHONHASHSEED="2", COLUMNS="40", TZ="Asia/Tokyo", LC_ALL="C"),
    ]
    for done in builds:
        output, _ = done.communicate(timeout=120)
        assert done.returncode == 0, output

    one, two = _files(first / "_site"), _files(second / "_site")
    assert one.keys() == two.keys()
    assert [name for name in one if one[name] != two[name]] == []
    # The real generators ran: their pages are part of what was compared.
    assert {"reference/cli/README.html", "reference/config-keys.html", "reference/provider-registry.html"} <= one.keys()

    # Windows ends lines with \r\n and ignores case in paths unless told otherwise.
    text = {name: data for name, data in one.items() if name.endswith((".html", ".md", ".json", ".xml", ".css"))}
    assert [name for name, data in text.items() if b"\r\n" in data] == []
    urls = [record["url"] for record in json.loads(one["search-index.json"]) if record["lang"] == "en"]
    assert [url for url in urls if url.startswith("start/")] == ["start/B.html", "start/_c.html", "start/a.html"]
