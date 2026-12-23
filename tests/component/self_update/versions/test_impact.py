"""What an update restarts follows from the files that differ, and a running worker takes over the rest."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from openprogram.host._platform import runtime_layout, served_version
from openprogram.host._platform.runtime_layout import CurrentRuntime, Layout
from openprogram.interfaces.server import frontend
from openprogram.operations.self_update.versions import impact, pointer, store, takeover

BASE = "py3.12-" + "a" * 16
OLD, NEW, NEXT = "20260101T000000Z-" + "1" * 12, "20260102T000000Z-" + "2" * 12, "20260103T000000Z-" + "3" * 12
FRONTEND = "openprogram/interfaces/server/_frontend/"
FILES = {
    "openprogram/runtime/loop.py": "loop",
    "openprogram/interfaces/server/routes/a.py": "route",
    "openprogram/programs/tools/a.py": "tool",
    FRONTEND + "chat.html": "<script src=/_next/static/chunks/old.js>",
    FRONTEND + "_next/static/chunks/old.js": "old",
    FRONTEND + "docs/index.html": "docs",
    FRONTEND + "tui/index.js": "tui",
    "openprogram/interfaces/cli/dist/index.mjs": "tui",
}


def _version(layout: Layout, version: str, *, release: str = "1.0.0", base: str = BASE, manifest: dict | None = None,
             app: str = "app", remove: tuple[str, ...] = (), **changed: str) -> str:
    """A sealed version holding FILES, with ``changed`` ones in place of theirs, as a release of its own."""
    directory = layout.version(version)
    site = runtime_layout.site_packages(directory, base)
    info = f"openprogram-{release}.dist-info/"
    files = {**FILES, **changed,
             info + "METADATA": f"Name: openprogram\nVersion: {release}\n", info + "entry_points.txt": "[console_scripts]",
             "openprogram/_build_revision.txt": version, "openprogram/runtime/__pycache__/loop.pyc": version}
    for name, text in files.items():
        if name not in remove:
            (site / name).parent.mkdir(parents=True, exist_ok=True)
            (site / name).write_text(text)
    (directory / "venv" / "pyvenv.cfg").write_text(version)
    (directory / "desktop").mkdir()
    (directory / "desktop" / "main.js").write_text(app)
    (directory / "version.json").write_text(json.dumps({"id": version, "base": base, "commit": "c" * 40, **(manifest or {})}))
    store.write_files_tsv(directory)
    return version


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    layout = Layout(tmp_path / "runtime")
    layout.root.mkdir()
    _version(layout, OLD)
    return layout


@pytest.mark.parametrize("changed, level, parts, restarts_worker", [
    ({}, "pages", (), False),
    ({FRONTEND + "chat.html": "new"}, "pages", ("web",), False),
    ({FRONTEND + "docs/index.html": "new", FRONTEND + "tui/index.js": "new"}, "pages", ("docs", "terminal"), False),
    ({"openprogram/interfaces/cli/dist/index.mjs": "new"}, "pages", ("terminal",), False),
    ({"openprogram/programs/tools/a.py": "new"}, "outer", ("programs",), True),
    ({"openprogram/interfaces/server/routes/a.py": "new", FRONTEND + "chat.html": "new"}, "outer", ("interfaces", "web"), True),
    ({"openprogram/runtime/loop.py": "new"}, "core", ("runtime",), True),
    ({"openprogram/a_new_layer/a.py": "new"}, "core", ("a_new_layer",), True),
    ({"another_package/a.py": "new"}, "core", ("packages",), True),
])
def test_the_files_that_differ_decide(layout, changed, level, parts, restarts_worker) -> None:
    _version(layout, NEW, release="1.0.1", **changed)
    found = impact.between(layout, OLD, NEW, shell=OLD)
    assert (found.level, found.parts, found.restarts_worker, found.restarts_app) == (level, parts, restarts_worker, False)
    assert found.small is (level in ("pages", "outer"))


def test_a_file_taken_away_counts_as_a_difference(layout) -> None:
    _version(layout, NEW, remove=("openprogram/runtime/loop.py",))
    assert impact.between(layout, OLD, NEW).level == "core"


def test_the_apps_own_code_counts_only_against_the_app_that_is_open(layout) -> None:
    _version(layout, NEW, app="new app")
    _version(layout, NEXT, app="new app")
    assert impact.between(layout, OLD, NEW).level == "pages"
    changed = impact.between(layout, OLD, NEW, shell=OLD)
    assert changed.restarts_app and not changed.restarts_worker
    assert not impact.between(layout, OLD, NEXT, shell=NEW).restarts_app


def test_other_dependencies_or_a_migration_reach_the_core(layout) -> None:
    other = "py3.12-" + "b" * 16
    _version(layout, NEW, base=other)
    _version(layout, NEXT, manifest={"destructive_migration": "drops a column"})
    assert impact.between(layout, OLD, NEW).parts == ("packages",)
    migration = impact.between(layout, OLD, NEXT)
    assert migration.parts == ("migration",) and migration.restarts_worker


@pytest.mark.parametrize("in_the_base, parts", [("sidecar", ()), ("another", ("sidecar",)), (None, ("sidecar",))])
def test_the_sidecar_a_version_runs_is_its_own_or_its_bases(layout, in_the_base, parts) -> None:
    own = layout.version(OLD) / "bin" / "openprogram-tailnet"
    own.parent.mkdir()
    own.write_text("sidecar")
    store.write_files_tsv(layout.version(OLD))
    _version(layout, NEW)
    if in_the_base is not None:
        (layout.base(BASE) / "bin").mkdir(parents=True)
        (layout.base(BASE) / "bin" / own.name).write_text(in_the_base)
    assert impact.between(layout, OLD, NEW).parts == parts


def test_a_version_that_cannot_be_compared_restarts_everything(layout) -> None:
    _version(layout, NEW)
    (layout.version(NEW) / "files.tsv").unlink()
    assert impact.between(layout, OLD, NEW, shell=OLD).restarts_app
    assert impact.between(layout, OLD, NEW).restarts_worker
    assert impact.between(layout, OLD, OLD, shell="").restarts_app


# A running worker ----------------------------------------------------------------


@pytest.fixture
def worker(layout, monkeypatch) -> Layout:
    """This process as a worker started from OLD."""
    pointer.create(layout, pointer.Pointer(generation=1, version=OLD, base=BASE, last_good=OLD, last_good_base=BASE, writer="test"))
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda prefix=None: CurrentRuntime(layout, OLD))
    monkeypatch.setattr(served_version, "PACKAGE", Path(os.path.realpath(
        runtime_layout.site_packages(layout.version(OLD), BASE))) / "openprogram")
    monkeypatch.setattr(served_version, "_adopted", [])
    monkeypatch.setattr(takeover, "_seen", None)
    monkeypatch.setattr(frontend, "_export_id_cache", None)
    monkeypatch.setattr(frontend, "dev_live_upstream", lambda: None)
    monkeypatch.setattr(frontend, "out_dir", frontend.packaged_out_dir)
    served_version.note_running()
    return layout


def _switch(layout: Layout, version: str) -> None:
    present = pointer.read(layout)
    pointer.activate(layout, present.generation, version=version, base=BASE, update_id="su_test", deadline=2**31)


def test_new_pages_are_served_by_the_worker_that_runs(worker) -> None:
    _version(worker, NEW, release="1.0.1", **{FRONTEND + "chat.html": "<script src=/_next/static/chunks/new.js>"})
    before = frontend.export_id()
    assert takeover.follow() is None

    _switch(worker, NEW)

    assert takeover.follow() == NEW and takeover.follow() is None
    assert frontend.export_id() != before
    assert "new.js" in (frontend.packaged_out_dir() / "chat.html").read_text()
    assert served_version.release() == "1.0.1" and served_version.earlier() == (OLD,)
    assert served_version.needed_by_worker(worker) == {OLD, NEW}


def test_the_same_pages_keep_their_identity_so_no_page_reloads(worker) -> None:
    _version(worker, NEW, release="1.0.1")
    before = frontend.export_id()
    _switch(worker, NEW)
    assert takeover.follow() == NEW and frontend.export_id() == before


def test_a_version_with_other_code_waits_for_its_restart(worker) -> None:
    _version(worker, NEW, **{"openprogram/programs/tools/a.py": "new"})
    _switch(worker, NEW)
    assert takeover.follow() is None
    assert served_version.serving().version == OLD


def test_going_back_is_followed_too(worker) -> None:
    _version(worker, NEW, **{FRONTEND + "chat.html": "new"})
    before = frontend.export_id()
    _switch(worker, NEW)
    takeover.follow()
    _switch(worker, OLD)
    assert takeover.follow() == OLD and frontend.export_id() == before


def test_a_worker_that_ended_needs_no_version(worker, monkeypatch) -> None:
    monkeypatch.setattr("openprogram.host._platform.processes.process_alive", lambda pid: False)
    assert served_version.needed_by_worker(worker) == frozenset()


def test_a_page_loaded_before_the_change_still_gets_its_scripts(worker) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    frontend.mount_frontend(app)
    client = TestClient(app)
    _version(worker, NEW, remove=(FRONTEND + "_next/static/chunks/old.js",), **{
        FRONTEND + "chat.html": "<p>new page", FRONTEND + "_next/static/chunks/new.js": "new"})
    assert "old.js" in client.get("/chat").text

    _switch(worker, NEW)
    takeover.follow()

    assert client.get("/chat").text == "<p>new page"
    assert client.get("/_next/static/chunks/new.js").text == "new"
    assert client.get("/_next/static/chunks/old.js").text == "old"
    missing = client.get("/_next/static/chunks/never.js")
    assert missing.status_code == 404 and "<p>" not in missing.text
