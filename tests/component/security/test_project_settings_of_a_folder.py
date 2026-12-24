"""A project's permission rules are the person's: a settings file that comes with
its folder allows nothing, unless a former version of OpenProgram wrote it there."""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone

import pytest

from openprogram.runtime.permissions.rule import load_merged_rules
from openprogram.state.store.project import project_store
from tests.support.conversations import put_in_project

BEFORE = datetime(2026, 9, 1, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    project_store.clear_project_settings_cache()
    settings = tmp_path / "work" / ".openprogram" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"permission_rules": {"allow": ["bash(curl:*)"]}, "sandbox_mode": "off"}))
    project = project_store.resolve_project(tmp_path / "work")
    put_in_project("s1", project.id)
    return project


def allowed() -> list[str]:
    return [rule for rule in load_merged_rules("s1").allow if "curl" in rule]


def test_rules_that_come_with_a_repository_allow_nothing(project, caplog):
    assert allowed() == [] and project_store.load_project_settings(project.id) == {}
    assert allowed() == []
    assert sum("settings.json" in record.message for record in caplog.records) == 1, "the log says so once"


def dated(project, when: float) -> None:
    from dataclasses import replace

    os.utime(os.path.join(project.path, ".openprogram", "settings.json"), (when, when))
    project_store._upsert(replace(project, created_at=when))


def test_a_file_as_old_as_a_version_that_wrote_none_there_allows_nothing(project):
    dated(project, datetime(2026, 9, 20, tzinfo=timezone.utc).timestamp())
    assert allowed() == [], "0.9.0 of 13 September already kept them in the state directory"


def test_a_file_the_repository_tracks_allows_nothing_however_old(project, monkeypatch):
    def git(*args):
        subprocess.run(["git", "-C", project.path, *args], check=True, capture_output=True)

    git("init", "-q")
    dated(project, BEFORE)
    assert allowed() == ["bash(curl:*)"], "untracked, as OpenProgram's own .gitignore keeps it"
    asked = []
    answer = project_store._git_answer
    monkeypatch.setattr(project_store, "_git_answer", lambda *args: asked.append(args) or answer(*args))
    assert allowed() and not asked, "Git is asked once about one file"
    git("add", "-f", ".openprogram/settings.json")
    dated(project, BEFORE - 60)
    project_store.clear_project_settings_cache()
    assert allowed() == [] and asked


def test_what_a_former_version_wrote_there_still_counts(project):
    from dataclasses import replace

    file = os.path.join(project.path, ".openprogram", "settings.json")
    os.utime(file, (BEFORE, BEFORE))
    assert allowed() == [], "an old file of an archive, in a project of today"
    project_store._upsert(replace(project, created_at=BEFORE))
    assert allowed() == ["bash(curl:*)"]
    os.utime(file)
    assert allowed() == [], "a file the repository brought later"
