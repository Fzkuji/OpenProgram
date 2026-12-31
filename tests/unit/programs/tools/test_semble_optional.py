"""Code search downloads semble and its model on first use, and says so when it cannot."""
from collections import OrderedDict

import pytest


def test_the_first_search_downloads_semble_and_a_failure_names_grep(monkeypatch):
    import openprogram.programs.tools.code.semble.shared as tool_module

    monkeypatch.setattr(tool_module, "_index_cache", OrderedDict())
    calls = []

    def _offline(progress=None):
        calls.append("install")
        raise OSError("no network")

    monkeypatch.setattr(tool_module, "install", _offline)
    with pytest.raises(RuntimeError, match="could not be downloaded.*grep"):
        with tool_module.current_index("/tmp"):
            pass
    assert calls == ["install"]


def test_install_skips_what_is_there_and_remove_deletes_both(monkeypatch, tmp_path):
    import openprogram.programs.tools.code.semble.shared as tool_module

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    snapshot = tmp_path / "hub" / "models--minishlab--potion-code-16M-v2" / "snapshots" / tool_module.MODEL_REVISION
    snapshot.mkdir(parents=True)
    for name in tool_module.MODEL_FILES:
        (snapshot / name).write_bytes(b"x")
    assert tool_module.model_ready()

    removed = []
    monkeypatch.setattr(tool_module.PACKAGES.__class__, "available", lambda self: True)
    monkeypatch.setattr(tool_module.PACKAGES.__class__, "install", lambda self: pytest.fail("installed again"))
    monkeypatch.setattr(tool_module.PACKAGES.__class__, "remove", lambda self: removed.append(self.name))
    tool_module.install()
    tool_module._index_cache["/repo"] = object()

    def refused(self):
        raise PermissionError(13, "a file of it is open")

    with monkeypatch.context() as held, pytest.raises(PermissionError):
        held.setattr(tool_module.PACKAGES.__class__, "remove", refused)
        tool_module.remove()
    assert tool_module.model_ready()
    tool_module.remove()
    assert not tool_module.model_folder().exists()
    assert removed == ["code_search"] and not tool_module._index_cache


def test_the_downloaded_semble_is_the_locked_one():
    import re
    from pathlib import Path

    import openprogram.programs.tools.code.semble.shared as tool_module

    lock = (Path(__file__).resolve().parents[4] / "uv.lock").read_text(encoding="utf-8")
    locked = re.search(r'name = "semble"\nversion = "([^"]+)"', lock).group(1)
    assert tool_module.PACKAGES.requirements == (f"semble=={locked}",)


def test_the_code_model_is_the_pinned_revision_and_an_earlier_one_is_replaced(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    import openprogram.programs.tools.code.semble.shared as tool_module

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.delenv("SEMBLE_MODEL_NAME", raising=False)
    snapshots = tool_module.model_folder() / "snapshots"
    earlier = snapshots / "an-earlier-revision"
    earlier.mkdir(parents=True)
    (earlier / "model.safetensors").write_bytes(b"x")
    # Another revision's files do not count: only the pinned one is loaded.
    assert not tool_module.model_ready() and tool_module.model_outdated()

    seen = []

    def snapshot_download(model_id, **kwargs):
        seen.append((model_id, kwargs.get("revision")))
        pinned = snapshots / kwargs["revision"]
        pinned.mkdir(parents=True)
        for name in tool_module.MODEL_FILES:
            (pinned / name).write_bytes(b"x")

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(snapshot_download=snapshot_download))
    monkeypatch.setitem(sys.modules, "huggingface_hub.utils", SimpleNamespace(disable_progress_bars=lambda: None))
    monkeypatch.setattr(tool_module.PACKAGES.__class__, "available", lambda self: True)
    tool_module.install()
    assert seen == [(tool_module.MODEL_ID, tool_module.MODEL_REVISION)]
    assert tool_module.model_ready() and not tool_module.model_outdated() and not earlier.exists()

    indexes = []
    monkeypatch.setitem(sys.modules, "semble", SimpleNamespace(SembleIndex=SimpleNamespace(
        from_path=lambda path, model_path=None: indexes.append(model_path) or object())))
    monkeypatch.setattr(tool_module, "_index_cache", OrderedDict())
    with tool_module.current_index(str(tmp_path)):
        pass
    assert indexes == [str(tool_module.model_snapshot())]


def test_a_model_named_by_semble_model_name_is_not_pinned(monkeypatch, tmp_path):
    import openprogram.programs.tools.code.semble.shared as tool_module

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setenv("SEMBLE_MODEL_NAME", "someone/another-model")
    snapshot = tool_module.model_folder() / "snapshots" / "any"
    snapshot.mkdir(parents=True)
    (snapshot / "model.safetensors").write_bytes(b"x")
    assert tool_module.model_ready() and not tool_module.model_outdated()


def test_a_search_sees_the_files_as_they_are_now(monkeypatch, tmp_path):
    pytest.importorskip("semble")
    import numpy
    import semble.index.index as semble_index

    import openprogram.programs.tools.code.semble.shared as tool_module

    embedded = []

    def encode(texts, **_options):
        embedded.extend(texts)
        return numpy.array([[1.0, len(text) % 7 + 1] for text in texts], dtype=numpy.float32)

    model = type("Model", (), {"dim": 2, "encode": staticmethod(encode)})()
    monkeypatch.setenv("SEMBLE_CACHE_LOCATION", str(tmp_path / "cache"))
    monkeypatch.setattr(semble_index, "load_model", lambda path: (model, path))
    monkeypatch.setattr(tool_module, "install", lambda: None)
    monkeypatch.setattr(tool_module, "_index_cache", OrderedDict())
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "kept.py").write_text("def kept_function():\n    return 'kept'\n")
    (repo / "changed.py").write_text("def old_function():\n    return 'old'\n")
    (repo / "deleted.py").write_text("def deleted_function():\n    return 'gone'\n")

    def found() -> str:
        with tool_module.current_index(str(repo)) as index:
            return tool_module._format_results(index.search("function", top_k=10))

    assert "old_function" in found() and "deleted_function" in found()
    (repo / "changed.py").write_text("\n\ndef new_function():\n    return 'new'\n")
    (repo / "deleted.py").unlink()
    (repo / "added.py").write_text("def added_function():\n    return 'added'\n")
    embedded.clear()
    now = found()
    assert all(name in now for name in ("kept_function", "new_function", "added_function"))
    assert "old_function" not in now and "deleted_function" not in now
    # Only what changed was read again; the other text embedded is the query.
    assert not any("kept_function" in text for text in embedded)
