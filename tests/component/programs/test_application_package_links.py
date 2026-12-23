"""An application package holds no link to a folder outside it: neither a symbolic link nor a Windows junction."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from openprogram.programs._host.ui import catalog


def _link(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.fixture
def package(tmp_path) -> Path:
    root = tmp_path / "package"
    (root / "ui").mkdir(parents=True)
    (root / "ui" / "index.html").write_text("<p>hi</p>", encoding="utf-8")
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "notes.txt").write_text("private", encoding="utf-8")
    return root


@pytest.mark.parametrize("target", ["private", "package"])
def test_a_package_with_a_linked_folder_is_refused(tmp_path, package, target):
    _link(tmp_path / target, package / "ui" / "linked")
    with pytest.raises(ValueError, match="cannot contain symlinks"):
        catalog.check_tree(package)
    with pytest.raises(ValueError, match="cannot contain symlinks"):
        catalog.package_digest(package)
    with pytest.raises(ValueError, match="cannot contain symlinks"):
        catalog._stamp_folder(str(package), "", [])


def test_a_linked_folder_that_is_no_content_is_passed_over(tmp_path, package):
    digest, stamp = catalog.package_digest(package), catalog.tree_stamp(package)
    _link(tmp_path / "private", package / "node_modules")
    catalog.check_tree(package)
    assert (catalog.package_digest(package), catalog.tree_stamp(package)) == (digest, stamp)
