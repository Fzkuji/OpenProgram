"""A skill deeper than Windows' MAX_PATH (260 characters) is listed, read, shared and removed as any other."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import zipfile
from pathlib import Path

import pytest

from openprogram.extensions.skills import discovery, loader, remote_library, tool, watcher
from openprogram.host._platform.filesystem import deep_directory
from openprogram.interfaces.cli.commands.capabilities import skills as cli

NAME = "/".join(["a-long-folder-name-" + letter * 40 for letter in "abcd"])
TEXT = "---\nname: deep\ndescription: far down\n---\nbody\n"


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "skills"
    folder = deep_directory(root) / Path(NAME)
    (folder / "references").mkdir(parents=True)
    (folder / "SKILL.md").write_text(TEXT, encoding="utf-8")
    (folder / "references" / "notes.md").write_text("notes", encoding="utf-8")
    assert len(str(root / NAME / "SKILL.md")) > 260
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(loader, "_source_dirs", lambda project=None: [("user", root)])
    monkeypatch.setattr(watcher, "_source_dirs", lambda: [("user", root)])
    monkeypatch.setattr(loader, "user_dir", lambda: root)
    return root


def test_it_is_listed_and_read_by_its_ordinary_path(root) -> None:
    skill, = loader.list_skills()
    assert (skill.name, skill.description, skill.path) == (NAME, "far down", str(root / NAME / "SKILL.md"))
    assert loader.skill_resource_tree(skill) == ["references/notes.md"]
    assert tool._read_skill_text(skill) == TEXT
    skill.path = Path(skill.path).as_uri()
    assert tool._read_skill_text(skill) == TEXT


def test_the_watcher_and_the_doctor_see_it(root, capsys) -> None:
    assert len(watcher._walk()[0]) == 1
    assert cli._cmd_skills_doctor([str(root)]) == 0, capsys.readouterr().out
    assert "1 SKILL.md" in capsys.readouterr().out


def test_removing_it_deletes_its_files(root) -> None:
    assert cli._cmd_skills_remove(NAME) == 0
    assert not os.path.exists(deep_directory(root) / Path(NAME))


def test_it_is_shared_and_taken_in(root) -> None:
    shared = remote_library.shared()
    row, = shared["skills"]
    assert row["name"] == NAME and base64.b64decode(row["files"]["references/notes.md"]) == b"notes"
    remote_library.take("other", "Other", json.dumps(shared).encode())
    taken = deep_directory(remote_library.remotes_dir()) / "other"
    assert (taken / Path(NAME) / "SKILL.md").read_text(encoding="utf-8") == TEXT
    remote_library.drop("other")
    assert not taken.exists()


@pytest.fixture
def cache(tmp_path, monkeypatch) -> Path:
    cache = tmp_path / "cache"
    monkeypatch.setattr(discovery, "remote_cache_dir", lambda: cache)
    monkeypatch.setattr(loader, "_source_dirs", lambda project=None: [("remote-cache", cache)])
    monkeypatch.setattr(discovery.safe_http, "raise_for_status_sanitized", lambda _reply: None)
    return cache


class _Client:
    """Answers every request with one body."""

    def __init__(self, content: bytes):
        self.content = content

    async def get(self, _url, **_kw):
        from types import SimpleNamespace
        return SimpleNamespace(status_code=200, content=self.content, headers={"content-type": "application/zip"})


def _repository(*names: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name in names:
            zf.writestr(f"repo-main/{name}/SKILL.md", TEXT)
            zf.writestr(f"repo-main/{name}/references/notes.md", "notes")
    return out.getvalue()


def _check_installed(cache: Path) -> None:
    skill = next(s for s in loader.list_skills() if s.name == f"far/{NAME}")
    assert skill.path == str(cache / "far" / NAME / "SKILL.md") and len(skill.path) > 260
    assert loader.skill_resource_tree(skill) == ["references/notes.md"]


def test_it_is_installed_from_a_repository_and_compared_with_it(cache, monkeypatch) -> None:
    discovery._ZIP_CACHE.clear()
    repo = discovery.GhRepo(owner="o", repo="r")
    pulled = asyncio.run(discovery._pull_from_github(_Client(_repository("short", NAME)), repo, namespace="far"))
    discovery._ZIP_CACHE.clear()
    assert sorted(pulled) == sorted(["far/short", f"far/{NAME}"])
    _check_installed(cache)
    rows = [{"name": name, "content_hash": discovery.text_digest(TEXT)} for name in ("short", NAME, "absent", "../x")]
    monkeypatch.setattr(discovery, "browse", lambda _url: rows)
    found = discovery.diff("github://o/r", namespace="far")
    assert found["up_to_date"] == ["far/short", f"far/{NAME}"]
    assert found["missing"] == ["far/absent", "far/../x"]


def test_it_is_installed_from_an_index_and_from_the_registry(cache) -> None:
    listed = discovery.IndexSkill(name=NAME, files=["SKILL.md", "references/notes.md"])
    pulled = asyncio.run(discovery._pull_one_indexed(
        _Client(TEXT.encode()), "https://example.invalid/", listed, asyncio.Semaphore(1), namespace="far"))
    assert pulled == f"far/{NAME}"
    _check_installed(cache)
    assert cli._cmd_skills_remove(f"far/{NAME}") == 0
    pulled = asyncio.run(discovery._pull_one_clawhub(_Client(_repository("any")), "any", f"far/{NAME}"))
    assert pulled == f"far/{NAME}/any"
    assert [s.name for s in loader.list_skills()] == [pulled]


@pytest.mark.skipif(os.name != "nt", reason="names other systems allow")
def test_an_installed_name_is_one_windows_opens(cache) -> None:
    folder = discovery._safe_skill_dir(cache, "far/v1.")
    assert folder.name == "v1"
    assert discovery._safe_dest(folder, "references/a. ").name == "a"
    for rel in ("references/a.md:b", "references/why?.md"):
        with pytest.raises(ValueError):
            discovery._safe_dest(folder, rel)
