"""Which files a shared page takes along (``operations/sharing/pages.py``)."""
from __future__ import annotations

import pytest

from openprogram.operations.sharing import pages
from openprogram.operations.sharing.records import ShareError


def _write(root, **files):
    for name, text in files.items():
        path = root / name.replace("__", "/").replace("_dot_", ".")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _names(found, root):
    return {path.relative_to(root.resolve()).as_posix() for path in found.files}


def test_a_page_takes_what_it_names_and_what_that_names(tmp_path):
    _write(tmp_path, site__index_dot_html='<link href="/app.css"><script type="module" src="js/main.js"></script>'
                                          '<img srcset="a.png 1x, b.png 2x"><a href="https://example.org/x.png">',
           site__app_dot_css='@import "more.css"; body { background: url(back.svg) }', site__more_dot_css="", site__back_dot_svg="<svg/>",
           site__js__main_dot_js='import "./part.js"; fetch("data.json")', site__js__part_dot_js="", site__data_dot_json="{}",
           site__b_dot_png="b", site__unnamed_dot_txt="no")
    found = pages.find(tmp_path / "site/index.html", tmp_path)
    assert _names(found, tmp_path) == {f"site/{name}" for name in (
        "index.html", "app.css", "more.css", "back.svg", "js/main.js", "js/part.js", "data.json", "b.png")}
    assert found.missing == ["a.png"] and found.base == (tmp_path / "site").resolve()
    assert "site/unnamed.txt" in _names(pages.find(tmp_path / "site/index.html", tmp_path, whole_folder=True), tmp_path)


def test_nothing_hidden_secret_or_outside_the_project_goes_along(tmp_path):
    _write(tmp_path, out_dot_txt="outside", p__index_dot_html='<img src="../out.txt"><img src=".env"><img src="credentials.json">')
    (tmp_path / "p/.env").write_text("KEY=1", encoding="utf-8")
    (tmp_path / "p/credentials.json").write_text("{}", encoding="utf-8")
    assert _names(pages.find(tmp_path / "p/index.html", tmp_path / "p", whole_folder=True), tmp_path / "p") == {"index.html"}


def test_a_page_that_is_too_large_or_no_page_is_refused(tmp_path, monkeypatch):
    _write(tmp_path, index_dot_html="", a_dot_txt="", b_dot_txt="")
    monkeypatch.setattr(pages, "MAX_FILES", 2)
    for call, code in ((lambda: pages.find(tmp_path / "index.html", tmp_path, whole_folder=True), "too_large"),
                       (lambda: pages.find(tmp_path / "a.txt", tmp_path), "not_a_page"),
                       (lambda: pages.find(tmp_path / "gone.html", tmp_path), "no_page")):
        with pytest.raises(ShareError) as refused:
            call()
        assert refused.value.code == code


def test_names_from_the_root_of_a_site_count_from_the_file(tmp_path):
    _write(tmp_path, index_dot_html="", assets__app_dot_js="", pages__one_dot_html="")
    root = tmp_path.resolve()
    copied = {root / "index.html", root / "assets/app.js"}
    text = '<script src="/assets/app.js?v=1"></script><img src="/gone.png">'
    assert pages.rooted_names(text, root / "pages/one.html", root / "index.html", copied) == (
        '<script src="../assets/app.js?v=1"></script><img src="/gone.png">')
