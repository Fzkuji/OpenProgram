from __future__ import annotations

import pytest


def _one_topic(root, text, *, name="one"):
    path = root / "topics" / f"{name}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"# {name.capitalize()}\n\n{text} ^ev-{name}\n", encoding="utf-8")
    return path


def test_memory_settings_are_declared_and_validated(monkeypatch):
    from openprogram.state.settings import get_settings, set_setting

    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})
    rows = {row["key"]: row for row in get_settings()}

    assert rows["memory.writer.enabled"]["value"] is True
    assert rows["memory.writer.trigger"]["value"] == "auto"
    assert rows["memory.writer.trigger"]["choices"] == ["auto", "compaction", "tokens"]
    assert rows["memory.writer.trigger_tokens"]["value"] == 16_000
    assert rows["memory.writer.trigger_turns"]["value"] == 12
    assert rows["memory.writer.idle_minutes"]["value"] == 20
    assert rows["memory.retrieval.method"]["value"] == "auto"
    assert rows["memory.retrieval.method"]["choices"] == [
        "auto", "agent", "bm25", "embedding", "hybrid",
    ]
    assert rows["memory.retrieval.embedding_model"]["value"] == ""
    assert rows["memory.retrieval.top_k"]["value"] == 5
    assert "memory.retrieval.include_sources" not in rows
    assert rows["memory.core.inject"]["value"] is True
    assert rows["memory.recent.limit"]["value"] == 50

    assert "error" in set_setting("memory.writer.trigger_tokens", 12_345)
    assert "error" in set_setting("memory.writer.trigger_turns", 2)
    assert "error" in set_setting("memory.writer.trigger_turns", True)
    assert "error" in set_setting("memory.retrieval.top_k", 11)
    assert "error" in set_setting("memory.recent.limit", 0)
    for invalid in (True, 8.9, "8.9"):
        assert "error" in set_setting("memory.retrieval.top_k", invalid)
    for invalid in (True, 25.5, "25.5"):
        assert "error" in set_setting("memory.recent.limit", invalid)
    assert "error" in set_setting("memory.writer.trigger_tokens", 8_000.9)


def test_runtime_memory_config_reads_nested_settings():
    from openprogram.state.memory.management.config import load_memory_config

    config = load_memory_config({
        "memory": {
            "writer": {"enabled": False, "trigger_tokens": 8_000},
            "retrieval": {
                "method": "hybrid",
                "top_k": 8,
            },
            "core": {"inject": False},
            "recent": {"limit": 25},
        },
    })

    assert config.writer_enabled is False
    assert config.writer_trigger_tokens == 8_000
    assert config.retrieval_method == "hybrid"
    assert config.retrieval_top_k == 8
    assert config.core_inject is False
    assert config.recent_limit == 25


def test_agent_recall_mode_skips_ranked_automatic_and_tool_search(
    tmp_path, monkeypatch,
):
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.management.config import MemoryConfig
    from openprogram.programs.tools.knowledge.memory import (
        memory as memory_tool,
    )

    config = MemoryConfig(retrieval_method="agent")
    monkeypatch.setattr(
        "openprogram.state.memory.local_backend.load_memory_config", lambda: config,
    )
    monkeypatch.setattr(memory_tool, "load_memory_config", lambda: config)
    monkeypatch.setattr(
        "openprogram.state.memory.retrieval.inspect.search",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("agent mode must not run ranked retrieval")
        ),
    )

    assert LocalMemoryBackend().search("remembered") == ""
    # The literal match still runs; only ranking is off.
    monkeypatch.setattr("openprogram.state.memory.store.ensure", lambda: tmp_path)
    assert memory_tool.memory_search("remembered") == (
        "No line in memory contains 'remembered'."
    )


def test_runtime_memory_config_rejects_fractional_and_boolean_integers():
    from openprogram.state.memory.management.config import load_memory_config

    config = load_memory_config({
        "memory": {
            "writer": {"trigger_tokens": 8_000.9},
            "retrieval": {"top_k": True},
            "recent": {"limit": "25.5"},
        },
    })

    assert config.writer_trigger_tokens == 16_000
    assert config.retrieval_top_k == 5
    assert config.recent_limit == 50


def test_organize_topics_uses_live_recent_limit(tmp_path, monkeypatch):
    from openprogram.state.memory.management import api

    (tmp_path / "topics").mkdir()
    # A never-recorded file is ours, and the organizer's to rewrite, only
    # when every paragraph cites; anything else came from outside.
    (tmp_path / "topics/note.md").write_text(
        "# Note\n\nA fact.[^e-1f4c7a2b90] ^abc12345\n\n"
        "[^e-1f4c7a2b90]: Time: `2026-01-01`; Sources: [D1:1](/s/s1#d1-1)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "openprogram.state.user.config.read_config",
        lambda: {"memory": {"recent": {"limit": 25}}},
    )
    seen = {}

    def fake_run(_root, **kwargs):
        seen["config"] = kwargs["config"]
        return []

    monkeypatch.setattr(api, "_run_agent", fake_run)

    assert api.organize_topics(tmp_path, agent=object()) == []
    assert seen["config"].recent_limit == 25


def test_embedding_search_without_onnx_runtime_is_unavailable(
    tmp_path, monkeypatch,
):
    import sys

    from openprogram.state.memory.management.transaction import TransactionError
    from openprogram.state.memory.retrieval import embedding, inspect

    _one_topic(tmp_path, "remember this")
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    monkeypatch.setattr(embedding, "_default_encoder", None)
    inspect._clear_search_index_cache_for_tests()

    with pytest.raises(TransactionError) as error:
        inspect.search(tmp_path, "remember", method="embedding")
    assert error.value.code == "EMBEDDING_UNAVAILABLE"
    assert "ONNX Runtime is not installed" in error.value.message
    assert inspect.search(tmp_path, "remember", method="bm25")["method"] == "bm25"
    assert embedding.default_model_is_available() is False


@pytest.mark.parametrize("platform_name, machine, version", [
    ("darwin", "x86_64", "1.23.2"), ("darwin", "arm64", "1.23.2"), ("linux", "aarch64", "1.23.2"),
    ("win32", "AMD64", "1.23.2"), ("win32", "ARM64", "1.24.4"),
])
def test_every_platform_the_app_ships_on_gets_an_onnx_runtime(platform_name, machine, version):
    """Intel Macs included: semantic recall no longer waits for a torch wheel."""
    from packaging.requirements import Requirement

    from openprogram.state.memory.retrieval import embedding_model

    environment = {"sys_platform": platform_name, "platform_machine": machine}
    chosen = [Requirement(text) for text in embedding_model.PACKAGES]
    runtimes = [str(req.specifier) for req in chosen
                if req.name == "onnxruntime" and (req.marker is None or req.marker.evaluate(environment))]
    assert runtimes == [f"=={version}"]


def test_embedding_status_checks_local_snapshot_without_loading_encoder(monkeypatch):
    from openprogram.state.memory.retrieval import embedding, embedding_model, inspect

    loaded = []
    # The status check itself is under test, not this machine's packages.
    monkeypatch.setattr(embedding_model, "packages_available", lambda: True)
    monkeypatch.setattr(
        embedding_model, "default_model_is_cached", lambda: True,
    )

    def fail_if_loaded(**kwargs):
        loaded.append(kwargs)
        raise AssertionError("status must not load the embedding encoder")

    monkeypatch.setattr(embedding, "load_default_encoder", fail_if_loaded)

    assert inspect.embedding_is_available() is True
    assert loaded == []


def _pinned_snapshot(hub, files):
    from openprogram.state.memory.retrieval import embedding_model

    snapshot = hub / "models--sentence-transformers--all-MiniLM-L6-v2" / "snapshots" / embedding_model.MODEL_REVISION
    for relative in files:
        path = snapshot / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"present")
    return snapshot


def test_default_model_cache_probe_reads_the_pinned_revision_without_huggingface_hub(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from openprogram.state.memory.retrieval import embedding_model

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(
        snapshot_download=lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("no lookup"))))
    assert embedding_model.default_model_is_cached() is False
    _pinned_snapshot(tmp_path / "hub", embedding_model.MODEL_FILES)
    assert embedding_model.default_model_is_cached() is True


def test_default_model_cache_probe_rejects_partial_snapshot(tmp_path, monkeypatch):
    from openprogram.state.memory.retrieval import embedding_model

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    _pinned_snapshot(tmp_path / "hub", embedding_model.MODEL_FILES[1:])
    assert embedding_model.default_model_is_cached() is False


def test_an_earlier_versions_revision_alone_is_outdated(tmp_path, monkeypatch):
    from openprogram.state.memory.retrieval import embedding_model

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    assert embedding_model.model_outdated() is False
    earlier = embedding_model.model_cache_folder() / "snapshots" / "an-earlier-revision"
    earlier.mkdir(parents=True)
    assert embedding_model.model_outdated() is True
    _pinned_snapshot(tmp_path / "hub", embedding_model.MODEL_FILES)
    assert embedding_model.model_outdated() is False


def test_install_default_model_downloads_the_pinned_encoder_files_and_drops_other_revisions(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from openprogram.state.memory.retrieval import embedding_model

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    earlier = embedding_model.model_cache_folder() / "snapshots" / "an-earlier-revision"
    earlier.mkdir(parents=True)
    seen = []
    quiet = []

    def snapshot_download(model_id, **kwargs):
        seen.append((model_id, kwargs))
        return _pinned_snapshot(tmp_path / "hub", embedding_model.MODEL_FILES)

    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(snapshot_download=snapshot_download))
    monkeypatch.setitem(
        sys.modules, "huggingface_hub.utils",
        SimpleNamespace(disable_progress_bars=lambda: quiet.append(True)),
    )

    embedding_model.install_default_model()

    assert seen == [(
        embedding_model.MODEL_ID,
        {"revision": embedding_model.MODEL_REVISION, "allow_patterns": embedding_model.MODEL_FILES,
         "local_files_only": False},
    )]
    assert not earlier.exists() and embedding_model.default_model_is_cached()
    # Progress bars would only fill the Worker's log.
    assert quiet == [True]


def test_embedding_search_never_requests_network_model_loading(
    tmp_path, monkeypatch,
):
    pytest.importorskip("numpy")  # comes with the embedding model, which is installed apart
    import sys
    from types import SimpleNamespace

    import numpy as np

    from openprogram.state.memory.retrieval import embedding, inspect

    seen = []

    class FakeEncoder:
        def encode(self, values):
            return np.ones((len(values), 2), dtype=float)

    def load_encoder(**kwargs):
        seen.append(kwargs)
        return FakeEncoder()

    _one_topic(tmp_path, "remember the local model")
    monkeypatch.setattr(embedding, "load_encoder", load_encoder)
    monkeypatch.setattr(embedding, "_default_encoder", None)

    result = inspect.search(tmp_path, "local model", method="embedding")

    assert result["results"][0]["event_id"] == "ev-one"
    assert seen == [{"local_files_only": True}]


def test_local_backend_uses_live_memory_settings(tmp_path, monkeypatch):
    from openprogram.state.memory import store
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    memory = {
        "writer": {"enabled": False},
        "retrieval": {"method": "bm25", "top_k": 5},
        "core": {"inject": False},
    }
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {"memory": memory})

    backend = LocalMemoryBackend()
    assert backend.search("remembered") == ""
    root = store.root()
    assert not (root / ".git").exists()

    (root / "topics").mkdir()
    (root / "topics" / "tea.md").write_text(
        "# Tea\n\nThe remembered tea preference is oolong. ^abc12345\n", encoding="utf-8",
    )
    assert "oolong" in backend.search("remembered")

    # Change both settings on the same backend without loading an embedding model.
    memory["retrieval"] = {"method": "embedding", "top_k": 3}
    called = {}

    def fake_search(_root, query, **kwargs):
        called.update(query=query, **kwargs)
        return {"method": kwargs["method"], "results": []}

    monkeypatch.setattr(
        "openprogram.state.memory.retrieval.inspect.search", fake_search,
    )
    monkeypatch.setattr(
        "openprogram.state.memory.writing.write",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("disabled writer must not run")
        ),
    )

    assert backend.system_prompt() == ""
    assert backend.search("remembered") == ""
    assert called == {
        "query": "remembered",
        "method": "embedding",
        "top_k": 6,  # twice the setting; the relevance floor then keeps at most 3
        "wait": 1.0,  # a turn does not wait for a large memory to be indexed
    }
    assert backend.write(session_id="s1", force=True) is None


def test_hybrid_search_fuses_results(
    tmp_path, monkeypatch,
):
    from openprogram.state.memory.retrieval import inspect

    topic = tmp_path / "topics" / "one.md"
    topic.parent.mkdir()
    topic.write_text("# One\n", encoding="utf-8")
    seen = {}

    class FakeBM25:
        def __init__(self, _root):
            pass

        def search(self, _query, **kwargs):
            seen["bm25_prefix"] = kwargs["path_prefix"]
            return [
                {"event_id": "shared", "path": "topics/one.md", "line": 2,
                 "content": "shared"},
                {"event_id": "lexical", "path": "topics/one.md", "line": 3,
                 "content": "lexical"},
            ]

    class FakeEmbedding:
        def __init__(self, _root):
            pass

        def search(self, _query, **kwargs):
            seen["embedding_prefix"] = kwargs["path_prefix"]
            return [
                {"event": "shared", "path": "topics/one.md", "line": 2,
                 "content": "shared"},
                {"event": "semantic", "path": "topics/one.md", "line": 4,
                 "content": "semantic"},
            ]

    monkeypatch.setattr("openprogram.state.memory.retrieval.bm25.MemoryBM25Index", FakeBM25)
    monkeypatch.setattr(
        "openprogram.state.memory.retrieval.embedding.MemoryEmbeddingIndex",
        FakeEmbedding,
    )

    result = inspect.search(
        tmp_path, "query", method="hybrid", top_k=3,
    )

    assert result["method"] == "hybrid"
    assert [row["event_id"] for row in result["results"]] == [
        "shared", "lexical", "semantic",
    ]
    assert seen["bm25_prefix"] is None
    assert seen["embedding_prefix"] is None


def test_searches_read_a_topic_only_after_it_changed(tmp_path, monkeypatch):
    from openprogram.state.memory.retrieval import index, inspect

    topic = _one_topic(tmp_path, "The first note.")
    _one_topic(tmp_path, "The second note.", name="two")
    read = []
    original = index.read_topic_file
    monkeypatch.setattr(index, "read_topic_file", lambda path, *args, **kwargs: (
        read.append(path.name), original(path, *args, **kwargs))[1])
    inspect._clear_search_index_cache_for_tests()

    inspect.search(tmp_path, "first")
    assert read == ["one.md", "two.md"]
    inspect.search(tmp_path, "second")
    assert read == ["one.md", "two.md"]
    topic.write_text("# One\n\nChanged.\n", encoding="utf-8")
    assert inspect.search(tmp_path, "changed")["results"][0]["path"] == "topics/one.md"
    assert read == ["one.md", "two.md", "one.md"]


def test_embedding_search_encodes_a_paragraph_only_once(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")

    from openprogram.state.memory.retrieval import embedding, inspect

    topic = _one_topic(tmp_path, "remember the cached document")
    _one_topic(tmp_path, "another document", name="two")
    encoded = []

    class FakeEncoder:
        def encode(self, values):
            encoded.append(list(values))
            return np.ones((len(values), 2), dtype=float)

    monkeypatch.setattr(
        embedding, "load_default_encoder", lambda **_kwargs: FakeEncoder(),
    )
    inspect._clear_search_index_cache_for_tests()

    inspect.search(tmp_path, "first", method="embedding")
    inspect.search(tmp_path, "second", method="embedding")
    topic.write_text("# One\n\nremember the cached document ^ev-one\n\nChanged.\n", encoding="utf-8")
    inspect.search(tmp_path, "third", method="embedding")

    # Two paragraphs, a query, a query, the new paragraph and a query. The
    # file that changed keeps the vector of the paragraph that did not.
    assert [len(batch) for batch in encoded] == [2, 1, 1, 1, 1]
    assert "remember the cached document" in encoded[0][0]
    assert encoded[3][0].startswith("Changed.")
