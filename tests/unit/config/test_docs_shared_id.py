"""A rebuild of the docs changes only the pages whose source changed.

Every page carries one id for what all pages share (styles, scripts, sidebar).
site.js compares it to decide when an open tab needs a full load, so the id
must move with those parts and with nothing else.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil

import pytest

from scripts.docs_site import build, generate_reference


class Docs:
    """A small bilingual site in two tabs, built in a folder of its own."""

    def __init__(self, root: Path):
        self.root = root
        self.assets = root.parent / "assets"
        shutil.copytree(build.ASSETS_SRC, self.assets)
        self.write("README.html", "Home")
        for name in ("start/first", "start/second", "install/setup"):
            self.write(f"{name}.html", name.rsplit("/")[-1].title())
            self.write(f"{name}.zh.html", "中文" + name.rsplit("/")[-1])

    def write(self, name: str, title: str, text: str = "Body") -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"<title>{title}</title><h1>{title}</h1><p>{text}</p>", encoding="utf-8")

    def build(self) -> dict[str, bytes]:
        assert build.build() == 0
        site = self.root / "_site"
        return {p.relative_to(site).as_posix(): p.read_bytes() for p in site.rglob("*") if p.is_file()}


@pytest.fixture
def docs(tmp_path, monkeypatch):
    site = Docs(tmp_path / "docs")
    monkeypatch.setattr(build, "DOCS_ROOT", site.root)
    monkeypatch.setattr(build, "OUT_ROOT", site.root / "_site")
    monkeypatch.setattr(build, "ASSETS_SRC", site.assets)
    monkeypatch.setattr(build, "format_gate", dict)  # the pages here are minimal on purpose
    monkeypatch.setattr(generate_reference, "generate_all", lambda: None)
    return site


def _changed(before: dict[str, bytes], after: dict[str, bytes]) -> set[str]:
    return {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}


def _ids(site: dict[str, bytes]) -> set[bytes]:
    pages = [text for name, text in site.items() if name.endswith(".html")]
    return {re.search(rb'data-build="([^"]+)"', text)[1] for text in pages}


def test_editing_one_page_changes_that_page_and_the_index_only(docs):
    before = docs.build()
    docs.write("start/first.html", "First", text="Another body")
    assert _changed(before, docs.build()) == {
        "start/first.html", "start/first.html.md", "search-index.json"}


@pytest.mark.parametrize("change", [
    pytest.param(lambda docs: (docs.assets / "site.js").write_text("// new"), id="script"),
    pytest.param(lambda docs: (docs.assets / "site.css").write_text("/* new */"), id="style"),
    pytest.param(lambda docs: docs.write("start/second.html", "Renamed"), id="sidebar-title"),
    pytest.param(lambda docs: docs.write("start/second.zh.html", "改名"), id="chinese-sidebar-title"),
    pytest.param(lambda docs: docs.write("start/third.html", "Third"), id="sidebar-entry"),
])
def test_changing_a_shared_part_changes_the_id_of_every_page(docs, change):
    before = _ids(docs.build())
    change(docs)
    after = _ids(docs.build())
    assert len(before) == len(after) == 1
    assert before != after


def test_a_hidden_file_among_the_assets_changes_nothing(docs):
    before = docs.build()
    (docs.assets / ".DS_Store").write_bytes(b"Finder")
    assert _changed(before, docs.build()) == set()


def test_dates_stay_out_of_the_pages(docs, monkeypatch):
    """An App's repository starts at the installed version, so it dates unchanged pages anew."""
    monkeypatch.setattr(build, "git_mtime", lambda src: "2026-01-01")
    before = docs.build()
    monkeypatch.setattr(build, "git_mtime", lambda src: "2026-02-02" if src.name != "setup.html" else "")
    after = docs.build()
    assert _changed(before, after) == {"page-dates.json"}
    assert json.loads(after["page-dates.json"]) == {
        "README.html": "2026-02-02", "start/first.html": "2026-02-02", "start/second.html": "2026-02-02"}
    # The home page is a copy and a translation has its own address; both name the page their date is under.
    for name, page in (("index.html", "README.html"), ("start/first.zh.html", "start/first.html")):
        assert f'<div class="page-updated" data-page="{page}" hidden>' in after[name].decode("utf-8")
