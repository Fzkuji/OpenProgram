"""Stable, version-invariant ``system:product_docs`` paths across version rolls.

Deploys and live takeovers move the served package from one versioned folder
(``~/.openprogram/runtime/versions/<VERSION_ID>/...``) to another. The L0
``product_docs`` section (and L1 ``<programs>`` guide paths) must emit a
version-invariant path that resolves to the live bundled docs on disk so
version rolls do not bust 100% of active sessions' prompt caches.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from openprogram.host._platform import dev_releases, runtime_layout, served_version
from openprogram.host._platform.runtime_layout import CurrentRuntime, Layout
from openprogram.interfaces.server import frontend
from openprogram.interfaces.server.server_runtime import interface_link as server_interface_link
from openprogram.operations.self_update.versions import pointer
from openprogram.runtime.context.prompt_assembly import components

BASE = "py3.12-" + "a" * 16
V1 = "20261229T151140Z-" + "1" * 12
V2 = "20261229T171624Z-" + "2" * 12
GUIDE_PAGE = "capabilities/workflows/authoring"


def _write_bundled_docs(package_root: Path, marker: str) -> Path:
    docs = package_root / "interfaces" / "server" / "_frontend" / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "index.html.md").write_text(f"# Docs {marker}\n", encoding="utf-8")
    guide = docs / f"{GUIDE_PAGE}.html.md"
    guide.parent.mkdir(parents=True, exist_ok=True)
    guide.write_text(f"# Authoring {marker}\n", encoding="utf-8")
    return docs


def _make_sealed_version(layout: Layout, version: str, marker: str) -> Path:
    site = runtime_layout.site_packages(layout.version(version), BASE)
    pkg = site / "openprogram"
    _write_bundled_docs(pkg, marker)
    return pkg


@pytest.mark.skipif(os.name == "nt", reason="directory symlink test requires POSIX symlink privileges")
def test_current_symlink_versions_produce_byte_identical_product_docs_prompt(tmp_path: Path, monkeypatch) -> None:
    """Two different versioned runtime dirs behind a ``current`` symlink emit
    byte-identical ``product_docs`` system prompt output and resolve live docs."""
    root = tmp_path / "runtime"
    pkg_v1 = root / "versions" / V1 / "venv" / "lib" / "python3.12" / "site-packages" / "openprogram"
    pkg_v2 = root / "versions" / V2 / "venv" / "lib" / "python3.12" / "site-packages" / "openprogram"
    _write_bundled_docs(pkg_v1, "v1")
    _write_bundled_docs(pkg_v2, "v2")

    current = root / "current"
    current.symlink_to(root / "versions" / V1, target_is_directory=True)

    monkeypatch.setattr(served_version, "running", lambda: None)
    monkeypatch.setattr(served_version, "_adopted", [])
    monkeypatch.setattr(served_version, "PACKAGE", pkg_v1.resolve())

    docs_v1 = components.product_docs_dir()
    block_v1 = components._build_product_docs({"id": "main"})
    assert docs_v1 is not None
    assert V1 not in str(docs_v1)
    assert "current" in docs_v1.parts
    assert (docs_v1 / "index.html.md").read_text(encoding="utf-8") == "# Docs v1\n"

    # Flip ``current`` to V2 and serve from V2.
    staged = root / ".current.tmp"
    staged.symlink_to(root / "versions" / V2, target_is_directory=True)
    os.replace(staged, current)
    monkeypatch.setattr(served_version, "PACKAGE", pkg_v2.resolve())

    docs_v2 = components.product_docs_dir()
    block_v2 = components._build_product_docs({"id": "main"})
    assert docs_v2 == docs_v1
    assert block_v2 == block_v1
    assert V2 not in block_v2
    assert (docs_v2 / "index.html.md").read_text(encoding="utf-8") == "# Docs v2\n"


def test_managed_runtime_restart_and_adopt_produce_byte_identical_docs_paths(tmp_path: Path, monkeypatch) -> None:
    """Managed sealed runtime (ASCII ``current`` pointer + ``versions/<ID>``)
    keeps ``product_docs`` and ``document_file`` byte-identical across both
    worker restarts and live ``adopt()`` takeovers."""
    layout = Layout(tmp_path / "runtime")
    layout.root.mkdir()
    pkg_v1 = _make_sealed_version(layout, V1, "v1")
    pkg_v2 = _make_sealed_version(layout, V2, "v2")
    pointer.create(
        layout,
        pointer.Pointer(generation=1, version=V1, base=BASE, last_good=V1, last_good_base=BASE, writer="test"),
    )

    monkeypatch.delenv("OPENPROGRAM_TRIAL", raising=False)
    monkeypatch.setattr(served_version, "_adopted", [])
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda prefix=None: CurrentRuntime(layout, V1))
    monkeypatch.setattr(dev_releases, "running", lambda prefix=None: None)
    monkeypatch.setattr(served_version, "PACKAGE", pkg_v1.resolve())
    monkeypatch.setattr(frontend, "out_dir", frontend.packaged_out_dir)

    served_version.note_running()
    docs_v1 = components.product_docs_dir()
    block_v1 = components._build_product_docs({"id": "main"})
    guide_v1 = server_interface_link.document_file(GUIDE_PAGE)

    assert docs_v1 == layout.root / served_version.DOCS_LINK
    assert V1 not in block_v1 and V1 not in guide_v1
    assert (docs_v1 / "index.html.md").read_text(encoding="utf-8") == "# Docs v1\n"
    assert Path(guide_v1).read_text(encoding="utf-8") == "# Authoring v1\n"

    # Pointer moves to V2 and running worker adopts V2 without restarting.
    pointer.activate(layout, 1, version=V2, base=BASE, update_id="su_adopt", deadline=2**31)
    served_version.adopt(V2)

    docs_adopted = components.product_docs_dir()
    block_adopted = components._build_product_docs({"id": "main"})
    guide_adopted = server_interface_link.document_file(GUIDE_PAGE)
    assert docs_adopted == docs_v1
    assert block_adopted == block_v1
    assert guide_adopted == guide_v1
    assert (docs_adopted / "index.html.md").read_text(encoding="utf-8") == "# Docs v2\n"
    assert Path(guide_adopted).read_text(encoding="utf-8") == "# Authoring v2\n"

    # Full worker restart directly on V2 produces the exact same prompt block.
    monkeypatch.setattr(served_version, "_adopted", [])
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda prefix=None: CurrentRuntime(layout, V2))
    monkeypatch.setattr(served_version, "PACKAGE", pkg_v2.resolve())
    served_version.note_running()

    docs_v2 = components.product_docs_dir()
    block_v2 = components._build_product_docs({"id": "main"})
    guide_v2 = server_interface_link.document_file(GUIDE_PAGE)
    assert docs_v2 == docs_v1
    assert block_v2 == block_v1
    assert guide_v2 == guide_v1
    assert (docs_v2 / "index.html.md").read_text(encoding="utf-8") == "# Docs v2\n"


def test_superseded_worker_does_not_rewind_docs_link_during_handover(tmp_path: Path, monkeypatch) -> None:
    """When the pointer already moved to V2, a draining V1 worker never writes
    ``runtime/docs`` backwards — neither before V2 creates the link nor after."""
    layout = Layout(tmp_path / "runtime")
    layout.root.mkdir()
    pkg_v1 = _make_sealed_version(layout, V1, "v1")
    pkg_v2 = _make_sealed_version(layout, V2, "v2")
    pointer.create(
        layout,
        pointer.Pointer(generation=1, version=V2, base=BASE, last_good=V1, last_good_base=BASE, writer="test"),
    )

    monkeypatch.delenv("OPENPROGRAM_TRIAL", raising=False)
    monkeypatch.setattr(served_version, "_adopted", [])
    monkeypatch.setattr(dev_releases, "running", lambda prefix=None: None)

    # Before V2 publishes runtime/docs, a draining V1 worker leaves runtime/docs absent and uses its own site.
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda prefix=None: CurrentRuntime(layout, V1))
    monkeypatch.setattr(served_version, "PACKAGE", pkg_v1.resolve())
    docs_before_v2 = components.product_docs_dir()
    assert docs_before_v2 == pkg_v1.resolve() / "interfaces" / "server" / "_frontend" / "docs"
    assert not (layout.root / served_version.DOCS_LINK).exists()

    # V2 starts and sets the stable docs link.
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda prefix=None: CurrentRuntime(layout, V2))
    monkeypatch.setattr(served_version, "PACKAGE", pkg_v2.resolve())
    served_version.note_running()
    assert ((layout.root / served_version.DOCS_LINK) / "index.html.md").read_text(encoding="utf-8") == "# Docs v2\n"

    # Draining V1 worker calls product_docs_dir(); it gets the same stable path and does not overwrite V2's link.
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda prefix=None: CurrentRuntime(layout, V1))
    monkeypatch.setattr(served_version, "PACKAGE", pkg_v1.resolve())
    docs_from_v1 = components.product_docs_dir()
    assert docs_from_v1 == layout.root / served_version.DOCS_LINK
    assert (docs_from_v1 / "index.html.md").read_text(encoding="utf-8") == "# Docs v2\n"


def test_trial_and_checkout_fallbacks_are_safe(tmp_path: Path, monkeypatch) -> None:
    """Trials never mutate ``runtime/docs``; git checkouts / temp dirs and
    non-link collisions fall back safely to the direct docs directory."""
    layout = Layout(tmp_path / "runtime")
    layout.root.mkdir()
    pkg_v1 = _make_sealed_version(layout, V1, "v1")
    pointer.create(
        layout,
        pointer.Pointer(generation=1, version=V1, base=BASE, last_good=V1, last_good_base=BASE, writer="test"),
    )

    monkeypatch.setattr(served_version, "_adopted", [])
    monkeypatch.setattr(dev_releases, "running", lambda prefix=None: None)
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda prefix=None: CurrentRuntime(layout, V1))
    monkeypatch.setattr(served_version, "PACKAGE", pkg_v1.resolve())

    # Trial mode leaves runtime/docs untouched and returns the version's own docs dir.
    monkeypatch.setenv("OPENPROGRAM_TRIAL", "1")
    trial_docs = components.product_docs_dir()
    assert trial_docs == pkg_v1.resolve() / "interfaces" / "server" / "_frontend" / "docs"
    assert not (layout.root / served_version.DOCS_LINK).exists()

    # Non-link real directory at runtime/docs is never clobbered.
    monkeypatch.delenv("OPENPROGRAM_TRIAL", raising=False)
    (layout.root / served_version.DOCS_LINK).mkdir()
    fallback_docs = components.product_docs_dir()
    assert fallback_docs == pkg_v1.resolve() / "interfaces" / "server" / "_frontend" / "docs"

    # Plain git checkout / temp dir outside any version store returns its direct docs path.
    checkout_pkg = tmp_path / "checkout" / "openprogram"
    checkout_docs = _write_bundled_docs(checkout_pkg, "checkout")
    monkeypatch.setattr(served_version, "running", lambda: None)
    monkeypatch.setattr(served_version, "PACKAGE", checkout_pkg)
    assert components.product_docs_dir() == checkout_docs

    # Missing index.html.md returns None and empty prompt block.
    (checkout_docs / "index.html.md").unlink()
    assert components.product_docs_dir() is None
    assert components._build_product_docs({"id": "main"}) == ""
