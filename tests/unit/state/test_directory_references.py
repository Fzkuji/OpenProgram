"""Directory references: the registry, ``@name`` resolution and the read-only rule.

Design: docs/reference/design/runtime/session/directory-references.html.
"""
from __future__ import annotations

import json
import os

import pytest

from openprogram.state import directory_references as references
from openprogram.state.paths import get_config_path


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(root))
    return root


@pytest.fixture
def docs(tmp_path):
    folder = tmp_path / "product-docs"
    (folder / "api").mkdir(parents=True)
    (folder / "api" / "auth.md").write_text("# auth", encoding="utf-8")
    return folder


# ── persistence ────────────────────────────────────────────────────────────

def test_a_reference_is_saved_in_the_profile_config_and_read_back(docs):
    added = references.add_reference("docs", str(docs), description="product   behaviour\nand terms")
    assert added == references.Reference("docs", str(docs), False, "product behaviour and terms")
    saved = json.loads(get_config_path().read_text())["references"]
    assert saved == {"docs": {"path": str(docs), "description": "product behaviour and terms"}}
    assert references.list_references() == [added]


def test_adding_a_name_again_replaces_it_and_remove_forgets_it(docs, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    references.add_reference("docs", str(docs))
    references.add_reference("docs", str(other), writable=True)
    assert references.get_reference("docs").path == str(other)
    assert references.get_reference("docs").writable is True
    references.remove_reference("docs")
    assert references.list_references() == []
    with pytest.raises(references.ReferenceError, match="no reference named"):
        references.remove_reference("docs")


def test_a_relative_folder_resolves_from_the_given_base(docs):
    added = references.add_reference("api", "api", base=str(docs))
    assert added.path == str(docs / "api")
    with pytest.raises(references.ReferenceError, match="absolute"):
        references.add_reference("api", "api")


@pytest.mark.parametrize("name", ["", "-x", "a/b", "a b", "@x", "x" * 65])
def test_a_name_is_one_plain_segment(name, docs):
    with pytest.raises(references.ReferenceError, match="invalid reference name"):
        references.add_reference(name, str(docs))


def test_a_missing_folder_is_refused(tmp_path):
    with pytest.raises(references.ReferenceError, match="not a folder"):
        references.add_reference("gone", str(tmp_path / "gone"))


def test_entries_that_are_not_well_formed_are_skipped(state):
    get_config_path().write_text(json.dumps({"references": {
        "ok": {"path": "/tmp"}, "relative": {"path": "docs"}, "bad name": {"path": "/tmp"},
        "list": ["/tmp"], "weird-remote": {"repository": "https://example.com/../x"}}}))
    assert [item.name for item in references.list_references()] == ["ok"]


# ── repositories ───────────────────────────────────────────────────────────

def test_a_repository_is_cloned_into_the_profile_cache_and_is_read_only(state, monkeypatch):
    calls = []

    def fake_git(arguments, *, cwd):
        calls.append(arguments)
        destination = arguments[-1]
        os.makedirs(os.path.join(destination, ".git"))

    monkeypatch.setattr(references, "_git", fake_git)
    added = references.add_reference("effect", "https://github.com/Effect-TS/effect.git", branch="main")
    assert added.path == str(state / "references" / "github.com" / "Effect-TS" / "effect@main")
    assert added.writable is False and added.repository.endswith("effect.git")
    assert calls[0][:6] == ["clone", "--depth", "1", "--single-branch", "--branch", "main"]
    assert calls[0][6] == "--"  # the URL can never be read as an option
    references.remove_reference("effect")
    assert not os.path.exists(added.path)


def test_a_repository_cannot_be_writable_and_odd_remotes_are_refused():
    with pytest.raises(references.ReferenceError, match="read-only"):
        references.add_reference("r", "https://github.com/a/b", writable=True)
    with pytest.raises(references.ReferenceError, match="unusual"):
        references.clone_path("https://github.com/a/../../etc")
    with pytest.raises(references.ReferenceError, match="invalid branch"):
        references.add_reference("r", "https://github.com/a/b", branch="--upload-pack=x")
    assert references.clone_path("git@gitlab.com:team/sdk.git").parts[-3:] == ("gitlab.com", "team", "sdk")


def test_only_remote_forms_are_repositories(docs):
    assert references.is_remote("https://github.com/a/b")
    assert references.is_remote("git@github.com:a/b.git")
    assert not references.is_remote(str(docs))
    assert not references.is_remote("file:///tmp/repo")


# ── @name resolution ───────────────────────────────────────────────────────

def test_a_mention_resolves_inside_its_reference(docs):
    references.add_reference("docs", str(docs))
    found, path = references.resolve_mention("docs/api/auth.md")
    assert found.name == "docs" and path == (docs / "api" / "auth.md").resolve()
    assert references.resolve_mention("docs")[1] == docs.resolve()
    assert references.resolve_mention("unknown/api") is None


def test_a_mention_that_leaves_its_reference_is_refused(docs, tmp_path):
    references.add_reference("docs", str(docs))
    (tmp_path / "secret.txt").write_text("s")
    (docs / "escape").symlink_to(tmp_path)
    assert references.resolve_mention("docs/../secret.txt") is None
    assert references.resolve_mention("docs/escape/secret.txt") is None
    assert references.resolve_mention("docs/\0x") is None


# ── read-only ──────────────────────────────────────────────────────────────

def test_a_write_into_a_read_only_reference_is_refused(docs, tmp_path):
    references.add_reference("docs", str(docs))
    reason = references.read_only_refusal(str(docs / "api" / "new.md"), [str(tmp_path / "work")])
    assert "read-only reference @docs" in reason
    assert references.read_only_refusal(str(tmp_path / "elsewhere.md")) is None


def test_a_writable_reference_and_a_working_directory_inside_one_stay_writable(docs, tmp_path):
    references.add_reference("docs", str(docs))
    work = docs / "api"
    assert references.read_only_refusal(str(work / "new.md"), [str(work)]) is None
    references.add_reference("docs", str(docs), writable=True)
    assert references.read_only_refusal(str(docs / "new.md")) is None
    assert references.writable_roots() == (str(docs),)


def test_a_read_only_reference_inside_the_working_directory_is_still_protected(tmp_path):
    work = tmp_path / "project"
    vendor = work / "vendor"
    vendor.mkdir(parents=True)
    references.add_reference("vendor", str(vendor))
    assert references.read_only_refusal(str(vendor / "lib.py"), [str(work)])
    assert references.read_only_refusal(str(work / "main.py"), [str(work)]) is None


# ── system context ─────────────────────────────────────────────────────────

def test_the_system_line_lists_every_reference_and_is_stable(docs, tmp_path):
    assert references.prompt_line() is None
    shared = tmp_path / "shared"
    shared.mkdir()
    references.add_reference("shared", str(shared), writable=True)
    references.add_reference("docs", str(docs), description="product docs")
    first = references.prompt_line()
    assert first == (
        "References (`@name` or `@name/sub/path` in a message means that folder; read it with "
        f"absolute paths): @docs = {docs} (read-only; product docs); @shared = {shared} (writable)")
    assert references.prompt_line() == first


# ── openprogram references ────────────────────────────────────────────────

def test_the_cli_adds_lists_and_removes(docs, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.capabilities.references import run
    from openprogram.interfaces.cli.parser import build_parser
    monkeypatch.chdir(docs.parent)
    parser = build_parser()
    assert run(parser.parse_args(["references", "add", "docs", docs.name, "--writable"])) == 0
    assert references.get_reference("docs") == references.Reference("docs", str(docs), True)
    capsys.readouterr()
    assert run(parser.parse_args(["references", "list", "--json"])) == 0
    assert json.loads(capsys.readouterr().out)[0]["writable"] is True
    assert run(parser.parse_args(["references", "remove", "docs"])) == 0
    assert run(parser.parse_args(["references", "remove", "docs"])) == 1
