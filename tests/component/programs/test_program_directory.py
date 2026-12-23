"""The user's Programs directory: layout and scan."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from openprogram.state import program_directory


def test_scan_finds_packages_and_applications_and_skips_runtime_state(tmp_path):
    root = tmp_path / "programs"
    (root / "report").mkdir(parents=True)
    (root / "report" / "__init__.py").write_text("")
    (root / "notes").mkdir()
    (root / "notes" / "application.json").write_text("{}")
    (root / "both").mkdir()
    (root / "both" / "__init__.py").write_text("")
    (root / "both" / "application.json").write_text("{}")
    for skipped in (".runtime", ".removed", "_private", "harness_clone"):
        (root / skipped).mkdir()
    (root / ".runtime" / "application.json").write_text("{}")
    (root / "catalog.json").write_text("{}")

    found = program_directory.program_dirs(root)
    assert sorted(found) == ["both", "notes", "report"]
    assert program_directory.program_kinds(found["both"]) == ["package", "application"]


def _link_folder(link: Path, target: Path) -> None:
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_a_link_to_a_program_is_no_program(tmp_path, monkeypatch):
    from openprogram.interfaces.server.routes.execution import program_calls
    from openprogram.programs._host import packages

    root, elsewhere = tmp_path / "programs", tmp_path / "elsewhere"
    for package in (root / "report", elsewhere):
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("def main():\n    return helper()\n\ndef helper():\n    return 1\n")
    _link_folder(root / "linked", elsewhere)
    _link_folder(root / "report" / "again", root / "report")
    monkeypatch.setattr(packages, "_checked_commit", lambda directory: "c" * 40)
    assert list(program_directory.program_dirs(root)) == ["report"]
    assert list(packages._candidates(root)) == ["report"]
    watched = []
    monkeypatch.setattr(program_calls, "watch", watched.append)
    program_calls.package_calls(root, "report/__init__.py")
    assert {path.relative_to(root).as_posix() for path in watched} == {".", "linked", "report", "report/__init__.py"}


def test_runtime_files_are_not_program_source(tmp_path, monkeypatch):
    from openprogram.state import paths
    from openprogram.runtime.agent.scopes import site as program_site

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    program_site._file_cache.clear()
    try:
        package = tmp_path / "programs" / "report" / "steps.py"
        library = tmp_path / "programs" / ".runtime" / "environments" / "k" / "lib" / "site.py"
        for path in (package, library):
            path.parent.mkdir(parents=True)
            path.write_text("")
        assert program_site.is_program_file(str(package))
        assert not program_site.is_program_file(str(library))
    finally:
        program_site._file_cache.clear()


def test_the_catalog_and_runtime_live_in_the_programs_directory(tmp_path, monkeypatch):
    from openprogram.state import paths
    from openprogram.programs._host.ui import catalog, catalog_store

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    assert catalog_store.path() == tmp_path / "programs" / "catalog.json"
    assert catalog.home() == tmp_path / "programs" / ".runtime"


def _application(directory: Path, app_id: str, *, backend: bool = False) -> Path:
    directory.mkdir(parents=True)
    (directory / "index.html").write_text("<!doctype html><title>x</title>")
    manifest = {"id": app_id, "title": "Notes", "version": "1.0.0"}
    if backend:
        (directory / "backend.py").write_text("OPERATIONS = {}\n")
        manifest["backend"] = {"kind": "python", "entry": "backend:OPERATIONS"}
    (directory / "application.json").write_text(json.dumps(manifest))
    return directory


def test_an_application_placed_in_the_directory_is_recorded_unless_it_needs_trust(tmp_path, monkeypatch):
    from openprogram.state import paths
    from openprogram.programs._host.ui import catalog

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    plain = _application(tmp_path / "programs" / "notes", "local.notes")
    _application(tmp_path / "programs" / "runner", "local.runner", backend=True)

    assert catalog.adopt_user_applications() == ["local.notes"]
    row = catalog.record("local.notes")
    assert row["source"] == str(plain.resolve()) and row["application"]["enabled"] is True
    assert catalog.record("local.runner") is None
    assert catalog.adopt_user_applications() == []

    catalog.remove("local.notes")
    assert catalog.adopt_user_applications() == []
    assert catalog.record("local.notes") is None


def test_check_validates_an_application_directory(tmp_path):
    import pytest
    from openprogram.programs._host.check import CheckFailed, check_program

    report = check_program(_application(tmp_path / "notes", "local.notes"))
    assert report["ok"] and report["kinds"] == ["application"]
    assert report["application"]["id"] == "local.notes"
    assert report["application"]["needs_trust"] is False

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "application.json").write_text('{"id": "Bad Id"}')
    with pytest.raises(CheckFailed) as failed:
        check_program(broken)
    assert "application.json" in failed.value.report["problems"][0]

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(CheckFailed):
        check_program(empty)


def test_uninstalling_or_changing_dependencies_deletes_the_environment_they_were_installed_into(tmp_path, monkeypatch):
    from openprogram.state import paths
    from openprogram.programs._host.ui import catalog

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(catalog, "check_backend",
                        lambda root, definition: catalog.python_path(catalog.environment_key(definition)).parent.mkdir(parents=True))
    source = _application(tmp_path / "elsewhere" / "runner", "local.runner", backend=True)
    environments = catalog.home() / "environments"

    first = catalog.install(str(source), trust=True)
    assert [p.name for p in environments.iterdir()] == [catalog.environment_key(first)]

    manifest = json.loads((source / "application.json").read_text())
    manifest["backend"]["dependencies"] = ["six==1.16.0"]
    (source / "application.json").write_text(json.dumps(manifest))
    second = catalog.install(str(source), trust=True, replace=True)
    assert [p.name for p in environments.iterdir()] == [catalog.environment_key(second)]

    catalog.remove("local.runner")
    assert list(environments.iterdir()) == []
    assert catalog.records()[0]["uninstalled"] is True
