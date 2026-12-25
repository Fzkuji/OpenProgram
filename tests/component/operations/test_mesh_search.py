"""``glob`` and ``grep`` in a project of a paired computer cover the files they cover in one of this computer."""
from __future__ import annotations

import pytest

from openprogram.host._platform.ripgrep import ripgrep
from openprogram.operations.mesh import remote_ops
from openprogram.programs.tools.files import _remote
from openprogram.state.files import search_scope
from openprogram.state.mesh_state import MeshStateStore

FILES = {
    ".gitignore": "*.log\n/out/\n", ".git/HEAD": "hit", "a.py": "one\nhit\nthree\n", "a.log": "hit\n", "out/o.py": "hit\n",
    ".github/ci.yml": "hit\n", "src/deep/b.py": "hit\n", "src/c.ts": "hit\n", "node_modules/m/i.js": "hit\n",
}
COVERED = {"a.py", ".github/ci.yml", "src/deep/b.py", "src/c.ts"}


@pytest.fixture(params=["rg", "walk"])
def peer(request, tmp_path, monkeypatch):
    """A paired computer with and without ripgrep, asked without a network."""
    if request.param == "walk":
        for module in (remote_ops, search_scope):
            monkeypatch.setattr(module, "ripgrep", lambda: None)
    elif not ripgrep():
        pytest.skip("ripgrep is not installed")
    monkeypatch.setattr(remote_ops, "_audit_event", lambda **kwargs: None)
    folder = tmp_path / "project"
    for name, text in FILES.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8", newline="")
    store = MeshStateStore(tmp_path / "mesh.sqlite")
    store.upsert_projects(store.get_identity().node_id, [
        {"project_id": "p", "name": "P", "workdir": str(folder), "repo_fingerprint": "f"}])

    class Backend(_remote.MeshExecutionBackend):
        def _request_json(self, method, path, body=None, *, timeout_s=None):
            body = dict(body)
            return 200, remote_ops.execute_local_file_op(store, action=path.rpartition("/")[2], **body)

    backend = Backend("peer", "p")
    monkeypatch.setattr(
        _remote, "_MESH_BACKEND_FACTORY", type("Var", (), {"get": staticmethod(lambda: lambda _target: backend)}))
    backend.folder = folder
    return backend


def _paths(answer: str) -> set[str]:
    return {line.removeprefix("mesh://peer/p/") for line in answer.splitlines() if not line.startswith(("#", "["))}


def test_glob_lists_the_covered_files_newest_first(peer):
    def found(pattern: str, path: str = "", **options) -> set[str]:
        return _paths(_remote.mesh_glob(pattern, f"mesh://peer/p/{path}", **options))

    assert found("*") == COVERED | {".gitignore"}
    assert found("*.{py,ts}") == {"a.py", "src/deep/b.py", "src/c.ts"}
    assert found("**/*.py", "src") == {"src/deep/b.py"}
    assert found("*.py", include_ignored=True) == {"a.py", "out/o.py", "src/deep/b.py"}
    assert "`include_ignored=true` lists them" in _remote.mesh_glob("*.log", "mesh://peer/p/")
    assert "is not closed" in _remote.mesh_glob("*.{py", "mesh://peer/p/")


def test_grep_reads_the_covered_files(peer):
    def found(glob: str | None = None, path: str = "", **options) -> set[str]:
        return _paths(_remote.mesh_grep("hit", f"mesh://peer/p/{path}", glob, **options))

    assert found() == COVERED
    assert found("**/*.py") == {"a.py", "src/deep/b.py"} and found("src/**") == {"src/deep/b.py", "src/c.ts"}
    assert found("deep/*", "src") == {"src/deep/b.py"} and found("!*.py") == {".github/ci.yml", "src/c.ts"}
    assert found(file_type="ts") == {"src/c.ts"}
    assert found(include_ignored=True) == COVERED | {"a.log", "out/o.py", "node_modules/m/i.js"}
    shown = _remote.mesh_grep("hit", "mesh://peer/p/a.py", output_mode="content", context_lines=1)
    assert shown.splitlines() == ["mesh://peer/p/a.py-1-one", "mesh://peer/p/a.py:2:hit", "mesh://peer/p/a.py-3-three"]


def test_text_in_another_encoding_is_found(peer):
    (peer.folder / "gbk.py").write_bytes("# coding: gbk\nname = '单位'\n".encode("gbk"))
    (peer.folder / "utf8.txt").write_text("单位\n", encoding="utf-8", newline="")

    def lines(pattern: str, path: str = "", **options) -> set[str]:
        return _paths(_remote.mesh_grep(pattern, f"mesh://peer/p/{path}", output_mode="content", **options))

    assert lines("单位") == {"gbk.py:2:name = '单位'", "utf8.txt:1:单位"}
    assert lines("单位", "gbk.py") == {"gbk.py:2:name = '单位'"}
    assert lines("name = ") == {"gbk.py:2:name = '单位'"}  # Found as ASCII, and still shown as it reads.


def test_a_file_type_holds_for_text_in_another_encoding(peer):
    for name in ("gbk.py", "gbk.txt", "GBK.PY"):
        (peer.folder / "legacy" / name).parent.mkdir(exist_ok=True)
        (peer.folder / "legacy" / name).write_bytes("# coding: gbk\nname = '单位'\n".encode("gbk"))
    (peer.folder / "page.tsx").write_text("单位\n", encoding="utf-8")

    def paths(file_type: str) -> set[str]:
        return {row["path"].lower() for row in peer.grep_result("单位", "", file_type=file_type)["matches"]}

    assert paths("py") == {"legacy/gbk.py"} and paths("txt") == {"legacy/gbk.txt"}
    assert paths("tsx") == {"page.tsx"}  # rg has no type of this name.
    assert paths("") == {"legacy/gbk.py", "legacy/gbk.txt", "page.tsx"}


def test_a_folder_rg_may_not_open_does_not_discard_what_it_found(peer, monkeypatch):
    if remote_ops.ripgrep() is None:
        pytest.skip("the walk leaves such a folder out")
    (peer.folder / "big.txt").write_text("hit\n" + "x\n" * 1_200_000, encoding="utf-8")
    run = remote_ops.run_with_deadline
    # A path that is not there ends rg the same way: exit code 2 after everything else is searched.
    monkeypatch.setattr(remote_ops, "run_with_deadline", lambda command, **options: run([*command, "missing"], **options))
    answer = peer.grep_result("hit", "")
    assert answer["engine"] == "rg" and {row["path"] for row in answer["matches"]} == COVERED | {"big.txt"}
    assert "could not be read" in answer["incomplete"]
    assert "could not be read" in _remote.mesh_grep("hit", "mesh://peer/p/")


def test_an_older_computer_is_listed_folder_by_folder(peer, monkeypatch):
    monkeypatch.setattr(type(peer), "find_files", lambda self, *a, **k: None)
    assert _paths(_remote.mesh_glob("*.py", "mesh://peer/p/")) == {"a.py", "out/o.py", "src/deep/b.py"}


def test_the_answer_says_what_was_not_searched(peer, monkeypatch):
    if remote_ops.ripgrep() is not None:
        pytest.skip("ripgrep reads files of any size")
    (peer.folder / "big.txt").write_text("hit\n" * 600_000, encoding="utf-8")
    assert "[Files over 2 MB were not searched (1 of them)" in _remote.mesh_grep("hit", "mesh://peer/p/")
    monkeypatch.setattr(remote_ops, "_GREP_SECONDS", -1.0)
    answer = _remote.mesh_grep("hit", "mesh://peer/p/")
    assert answer.startswith("No matches") and "The search stopped after" in answer
