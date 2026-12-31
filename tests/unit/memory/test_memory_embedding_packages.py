"""Semantic recall's packages (ONNX Runtime, tokenizers, huggingface_hub) install on demand beside the runtime."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.state import extra_packages
from openprogram.state.memory.retrieval import embedding_model, inspect
from openprogram.state.memory.retrieval.embedding import _DiskEmbeddingCache


@pytest.fixture
def state(tmp_path, monkeypatch):
    import openprogram.state.paths as paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(sys, "path", list(sys.path))
    return tmp_path / "state"


def _fake_package(root, *names):
    for name in names:
        (root / name).mkdir(parents=True, exist_ok=True)
        (root / name / "__init__.py").write_text("", encoding="utf-8")


def test_installed_packages_go_on_the_path_after_the_runtime(state, monkeypatch):
    target = embedding_model.packages_dir()
    assert target.is_relative_to(state / "extras" / "embedding")
    _fake_package(target, *embedding_model.EMBEDDING_PACKAGES.modules)
    # The receipt an install leaves: packages without one are an earlier version's.
    (target / extra_packages.RECEIPT_FILE).write_text(
        json.dumps({**embedding_model.EMBEDDING_PACKAGES._wanted(), "borrowed": {}}), encoding="utf-8")
    monkeypatch.setattr(
        extra_packages.importlib.util, "find_spec",
        lambda name: SimpleNamespace() if (target / name).is_dir() or name == "numpy" else None,
    )
    assert embedding_model.packages_available() is True
    assert sys.path[-1] == str(target)


def test_cached_model_files_alone_do_not_make_semantic_recall_available(monkeypatch):
    monkeypatch.setattr(embedding_model, "default_model_is_cached", lambda: True)
    monkeypatch.setattr(embedding_model, "packages_available", lambda: False)
    assert inspect.embedding_is_available() is False
    assert embedding_model.semantic_available() is False


def test_install_stages_with_runtime_pins_then_moves_into_place(state, monkeypatch):
    calls = []
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: ["numpy==2.4.6"])
    available = iter([False, True])
    monkeypatch.setattr(embedding_model, "packages_available", lambda: next(available))

    def run(command, **_kwargs):
        calls.append(command)
        staging = command[command.index("--target") + 1]
        constraints = command[command.index("--constraint") + 1]
        # numpy's own group, installed first where the runtime has none, is not pinned by the runtime.
        own = command[-1].startswith("numpy")
        assert Path(constraints).read_text() == ("\n" if own else "numpy==2.4.6\n")
        _fake_package(embedding_model.Path(staging), *embedding_model.EMBEDDING_PACKAGES.modules)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(extra_packages.subprocess, "run", run)
    embedding_model.install_packages()

    target = embedding_model.packages_dir()
    assert (target / "onnxruntime" / "__init__.py").is_file()
    assert [p.name for p in target.parent.iterdir()] == [target.name]
    assert calls[0][:5] == [sys.executable, "-I", "-m", "pip", "install"]
    # The last pip is ONNX Runtime's; the shared groups it needs, when missing, go first.
    requirements = embedding_model.EMBEDDING_PACKAGES.requirements
    assert calls[-1][-len(requirements):] == list(requirements)


def test_a_distribution_the_group_names_is_pinned_by_it_not_by_the_environment(state, monkeypatch):
    seen = []
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: ["numpy==2.4.6", "onnxruntime==1.20.0"])
    monkeypatch.setattr(embedding_model, "packages_available", iter([False, True]).__next__)

    def run(command, **_kwargs):
        seen.append(Path(command[command.index("--constraint") + 1]).read_text())
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(extra_packages.subprocess, "run", run)
    embedding_model.install_packages()
    assert seen[-1] == "numpy==2.4.6\n"


def test_the_pins_match_uv_lock():
    import re
    from pathlib import Path

    lock = (Path(__file__).resolve().parents[3] / "uv.lock").read_text(encoding="utf-8")
    for requirement in embedding_model.PACKAGES:
        name, version = re.match(r"([\w-]+)==([^;\s]+)", requirement).groups()
        assert f'name = "{name}"\nversion = "{version}"' in lock, requirement


def test_what_onnx_runtime_declares_but_never_imports_is_deleted(tmp_path):
    staging = tmp_path / "staging"
    _fake_distribution(staging, "sympy", "1.14.0", "sympy")
    _fake_distribution(staging, "mpmath", "1.3.0", "mpmath")
    _fake_distribution(staging, "onnxruntime", "1.23.2", "onnxruntime")
    extra_packages._drop_distributions(staging, embedding_model.EMBEDDING_PACKAGES.drop)
    assert sorted(p.name for p in staging.iterdir()) == ["onnxruntime", "onnxruntime-1.23.2.dist-info"]


def test_a_failed_install_leaves_nothing_behind_and_says_why(state, monkeypatch):
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: [])
    monkeypatch.setattr(embedding_model, "packages_available", lambda: False)
    monkeypatch.setattr(
        extra_packages.subprocess, "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=1, stdout="", stderr="ERROR: ResolutionImpossible",
        ),
    )
    with pytest.raises(RuntimeError, match="ResolutionImpossible"):
        embedding_model.install_packages()
    parent = embedding_model.packages_dir().parent
    assert not parent.exists() or list(parent.iterdir()) == []


def _fake_distribution(root, name, version, package):
    info = root / f"{name}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")
    _fake_package(root, package)
    (info / "RECORD").write_text(
        f"{package}/__init__.py,,\n{info.name}/METADATA,,\n{info.name}/RECORD,,\n../../escape.py,,\n", encoding="utf-8")


def test_what_the_runtime_already_ships_is_not_kept_twice(state, monkeypatch, tmp_path):
    staging = tmp_path / "staging"
    (tmp_path / "escape.py").write_text("", encoding="utf-8")
    _fake_distribution(staging, "numpy", "2.4.6", "numpy")
    _fake_distribution(staging, "semble", "0.5.5", "semble")
    _fake_distribution(staging, "anyio", "9.0", "anyio")
    monkeypatch.setattr(extra_packages, "_runtime_versions", lambda: {"numpy": "2.4.6", "anyio": "4.0"})
    extra_packages._drop_runtime_copies(staging)
    # numpy is the runtime's own version, so its copy goes; another anyio version stays, as does semble.
    assert sorted(p.name for p in staging.iterdir()) == ["anyio", "anyio-9.0.dist-info", "semble",
                                                          "semble-0.5.5.dist-info"]
    assert (tmp_path / "escape.py").is_file()


def test_the_runtime_versions_leave_out_the_on_demand_folders(state):
    found = extra_packages._runtime_versions()
    assert found.get("pytest")


def test_a_model_in_the_shared_blob_store_is_removed_with_only_its_own_blobs(monkeypatch, tmp_path):
    hub = tmp_path / "hub"
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    blobs = hub / "blobs" / "f1"
    blobs.mkdir(parents=True)
    for name in ("weights", "shared-config", "elsewhere"):
        (blobs / name).write_bytes(b"x" * 10)
    mine = hub / "models--org--mine" / "snapshots" / "abc"
    theirs = hub / "models--org--theirs" / "snapshots" / "def"
    for folder in (mine, theirs):
        folder.mkdir(parents=True)
    (mine / "model.safetensors").symlink_to(blobs / "weights")
    (mine / "config.json").symlink_to(blobs / "shared-config")
    (theirs / "config.json").symlink_to(blobs / "shared-config")
    (theirs / "model.safetensors").symlink_to(blobs / "elsewhere")

    folder = extra_packages.huggingface_model_folder("org/mine")
    assert extra_packages.huggingface_model_blobs(folder) == tuple(
        sorted(p.resolve() for p in (blobs / "shared-config", blobs / "weights")))
    extra_packages.remove_huggingface_model(folder)
    assert not (hub / "models--org--mine").exists()
    assert sorted(p.name for p in blobs.iterdir()) == ["elsewhere", "shared-config"]


def test_the_cache_of_vectors_waits_for_another_writer_and_keeps_every_row(tmp_path):
    cache = _DiskEmbeddingCache(tmp_path / "emb.db")
    with cache._connect() as conn:
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) >= 10000

    for writer in range(6):
        cache.put_many([(f"k{writer}_{i}", "m1", 2, b"\x00" * 8) for i in range(10)])
    assert len(cache.get_many([f"k{writer}_0" for writer in range(6)])) == 6
