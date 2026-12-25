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
        tool_module._get_or_build_index("/tmp")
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
    tool_module._get_or_build_index(str(tmp_path))
    assert indexes == [str(tool_module.model_snapshot())]


def test_a_model_named_by_semble_model_name_is_not_pinned(monkeypatch, tmp_path):
    import openprogram.programs.tools.code.semble.shared as tool_module

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setenv("SEMBLE_MODEL_NAME", "someone/another-model")
    snapshot = tool_module.model_folder() / "snapshots" / "any"
    snapshot.mkdir(parents=True)
    (snapshot / "model.safetensors").write_bytes(b"x")
    assert tool_module.model_ready() and not tool_module.model_outdated()
