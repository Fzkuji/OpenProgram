"""Memory web routes — path containment, transactional saves, stage cleanup.

The topic editor writes memory from the browser, so these routes are the one
place a hand edit reaches the workspace without going through the structured
transaction. Three things are checked here: a request cannot name a file
outside the directory it addresses, a rejected edit leaves the committed file
byte-for-byte alone, and neither outcome leaves a staged copy of memory behind
in the temp directory.

The fixtures build a minimal but *valid* workspace — one topic paragraph
carrying a block ID and a footnote that cites a chat message —
because anything less is refused by the parser before the routes are reached.
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

NOTE = (
    "# Note\n"
    "\n"
    "A fact worth keeping.[^e-1f4c7a2b90] ^abc12345\n"
    "\n"
    "[^e-1f4c7a2b90]: Time: `2026-01-01`; Sources: [D1:1](/s/s1#d1-1)\n"
)
# A second topic whose paragraph links into NOTE's block.
LINKING = (
    "# Other\n"
    "\n"
    "See [the note](note.md#^abc12345).[^e-2f4c7a2b91] ^def45678\n"
    "\n"
    "[^e-2f4c7a2b91]: Time: `2026-01-02`; Sources: [D1:1](/s/s1#d1-1)\n"
)


def _stage_dirs() -> set[str]:
    """The workspace staging trees currently sitting in the temp directory."""
    return set(glob.glob(
        os.path.join(tempfile.gettempdir(), "scriptorium-topics-*")
    ))


@pytest.fixture
def memory(tmp_path, monkeypatch, chats):
    """A memory workspace holding one valid topic. Returns its root."""
    import openprogram.state.paths as paths

    test_temp = tmp_path / "temp"
    test_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(test_temp))
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)

    from openprogram.state.memory import store
    root = store.ensure()
    chats.say("s1", "d1-1", "remember this")
    (root / "topics" / "note.md").write_text(NOTE, encoding="utf-8")
    return root


@pytest.fixture
def client(memory):
    from openprogram.interfaces.server.routes.settings import memory as routes
    app = FastAPI()
    routes.register(app)
    return TestClient(app)


# ---- path containment -------------------------------------------------


def test_within_rejects_paths_that_leave_the_root(tmp_path):
    from openprogram.interfaces.server.routes.settings.memory import _within

    root = tmp_path / "topics"
    root.mkdir()
    (tmp_path / "topics-private").mkdir()

    assert _within(root, "note.md") == (root / "note.md").resolve()
    assert _within(root, "people/alice.md") == (root / "people/alice.md").resolve()
    # A sibling whose name merely starts with the root's name is outside it.
    assert _within(root, "../topics-private/secret.md") is None
    assert _within(root, "sub/../../topics-private/secret.md") is None
    assert _within(root, "..") is None
    assert _within(root, "/etc/passwd") is None


@pytest.mark.parametrize("path", [
    # ``..`` percent-encoded, which is how it survives the HTTP client and
    # the router to reach the route as one path parameter.
    "..%2Ftopics-private%2Fsecret.md",
    "sub%2F..%2F..%2Ftopics-private%2Fsecret.md",
    "..%2F..%2Fescape.md",
])
def test_put_refuses_to_write_outside_topics(client, memory, path):
    r = client.put(f"/api/memory/topics/{path}", json={"content": "# Pwned\n"})
    assert r.status_code == 403, r.text
    assert not (memory / "topics-private").exists()
    assert not (memory / "escape.md").exists()
    assert not (memory.parent / "escape.md").exists()


def test_delete_refuses_to_reach_outside_topics(client, memory):
    private = memory / "topics-private"
    private.mkdir()
    (private / "secret.md").write_text("# Secret\n", encoding="utf-8")

    r = client.delete("/api/memory/topics/..%2Ftopics-private%2Fsecret.md")
    assert r.status_code == 403, r.text
    assert (private / "secret.md").is_file()


def test_timeline_refuses_a_date_that_is_really_a_path(client):
    assert client.get("/api/memory/timeline/%2E%2E").status_code == 403
    assert client.get("/api/memory/timeline/not-a-date").status_code == 403
    assert client.get("/api/memory/timeline/2026-01-02").status_code == 200


def test_status_route_returns_the_inspect_status_contract(
    client, monkeypatch,
):
    from openprogram.state.memory.retrieval import inspect

    expected = {
        "workspace": "/memory",
        "revision": "abc",
        "writer": {
            "last_success_at": None,
            "last_failure": {
                "at": "2026-08-10T12:00:00+00:00",
                "reason_code": "MODEL_PROVIDER_UNAVAILABLE",
                "retryable": True,
            },
            "pending_turns": 3,
        },
    }
    seen = {}

    def _status(_root, *, include_path=False):
        seen["include_path"] = include_path
        return expected

    monkeypatch.setattr(inspect, "status", _status)

    response = client.get("/api/memory/status")

    assert response.status_code == 200
    assert response.json() == expected
    # The web UI is the owner's own surface, so it asks for the path the
    # model-facing tool must not be given.
    assert seen["include_path"] is True


def test_settings_status_skips_complete_workspace_inspection(
    client, monkeypatch, memory,
):
    from openprogram.state.memory import store
    from openprogram.state.memory.retrieval import embedding_model, inspect

    monkeypatch.setattr(
        inspect,
        "status",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("settings status must not inspect the workspace")
        ),
    )
    monkeypatch.setattr(
        store,
        "ensure",
        lambda: (_ for _ in ()).throw(
            AssertionError("settings status must not initialize the workspace")
        ),
    )
    monkeypatch.setattr(store, "root", lambda: memory)
    monkeypatch.setattr(
        embedding_model, "default_model_is_cached", lambda: True,
    )
    monkeypatch.setattr(embedding_model, "packages_available", lambda: True)

    response = client.get("/api/memory/status?settings=true")

    assert response.status_code == 200
    assert response.json() == {
        "workspace_path": str(memory.resolve()),
        "embedding_available": True,
        "embedding_packages": True,
        # Installed: nothing to download.
        "embedding_size": "",
        "embedding_size_zh": "",
    }


def test_settings_status_needs_the_packages_not_only_the_model(
    client, monkeypatch, memory,
):
    """A product runtime has no ONNX Runtime: cached model files alone are not enough."""
    from openprogram.state.memory import store
    from openprogram.state.memory.retrieval import embedding_model

    monkeypatch.setattr(store, "root", lambda: memory)
    monkeypatch.setattr(embedding_model, "default_model_is_cached", lambda: True)
    monkeypatch.setattr(embedding_model, "packages_available", lambda: False)

    payload = client.get("/api/memory/status?settings=true").json()

    assert payload["embedding_available"] is False
    assert payload["embedding_packages"] is False
    # The Install button states what the Features page does.
    from openprogram.interfaces.server import optional_features
    assert (payload["embedding_size"], payload["embedding_size_zh"]) == (
        optional_features.row("memory_embedding")["size"], optional_features.row("memory_embedding")["size_zh"])
    assert payload["embedding_size"].startswith("about ")


@pytest.fixture
def embedding_job(monkeypatch):
    """The Features page's download, which the memory page's Install joins."""
    import threading

    from openprogram.interfaces.server import optional_features
    from openprogram.state.memory.retrieval import embedding_model

    monkeypatch.setattr(optional_features, "_jobs", {})
    monkeypatch.setattr(optional_features, "_announce", lambda: None)
    monkeypatch.setattr(optional_features, "_measure", lambda feature: None)
    monkeypatch.setattr(embedding_model, "packages_available", lambda: True)
    model = []
    monkeypatch.setattr(embedding_model, "default_model_is_cached", lambda: bool(model))
    threads = []
    monkeypatch.setattr(embedding_model, "install_packages", lambda: threads.append(threading.current_thread()))
    return SimpleNamespace(model=model, threads=threads)


def test_embedding_install_downloads_snapshot_without_loading_encoder(
    client, monkeypatch, embedding_job,
):
    import threading

    from openprogram.state.memory.retrieval import embedding, embedding_model

    monkeypatch.setattr(
        embedding_model,
        "install_default_model",
        lambda *_a, **_k: (
            embedding_job.model.append(1),
            embedding_job.threads.append(threading.current_thread()),
        ),
    )
    monkeypatch.setattr(
        embedding,
        "load_default_encoder",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("install must not load the encoder")
        ),
    )

    response = client.post("/api/memory/embedding/install")

    assert response.status_code == 200
    assert response.json() == {"embedding_available": True}
    # The Features page's job ran it, off the server's thread.
    assert embedding_job.model == [1]
    assert [thread.name for thread in embedding_job.threads] == ["feature-memory_embedding"]
    assert embedding_job.threads[0] is not threading.main_thread()


def test_embedding_install_returns_a_retryable_error(client, monkeypatch, embedding_job):
    from openprogram.state.memory.retrieval import embedding_model

    monkeypatch.setattr(
        embedding_model,
        "install_default_model",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("offline")),
    )

    response = client.post("/api/memory/embedding/install")

    assert response.status_code == 502
    assert response.json() == {
        "embedding_available": False,
        "error": "offline",
    }


def test_embedding_install_rejects_an_unverified_download(client, monkeypatch, embedding_job):
    from openprogram.state.memory.retrieval import embedding_model

    monkeypatch.setattr(embedding_model, "install_default_model", lambda *_a, **_k: None)

    response = client.post("/api/memory/embedding/install")

    assert response.status_code == 502
    assert response.json() == {
        "embedding_available": False,
        "error": "The embedding model could not be verified after the download.",
    }


def test_memory_refs_expose_stable_block_identity(client):
    response = client.get("/api/memory/refs?q=worth")
    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["memory_id"] == "abc12345"
    assert rows[0]["topic_path"] == "note.md"
    assert rows[0]["workspace_id"].startswith("w-")


def test_topics_list_excludes_the_dedicated_core_topic(client, memory):
    (memory / "topics/core.md").write_text("# Core\n", encoding="utf-8")

    response = client.get("/api/memory/topics")

    assert response.status_code == 200
    assert [page["path"] for page in response.json()] == ["note.md"]


def test_ensure_initializes_git_and_snapshots_existing_memory(
    tmp_path, monkeypatch,
):
    state = tmp_path / "state"
    root = state / "projects" / "default" / "memory"
    topic = root / "topics/note.md"
    topic.parent.mkdir(parents=True)
    topic.write_text("# Existing\n", encoding="utf-8")
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)

    from openprogram.state.memory import store

    assert store.ensure() == root
    assert (root / ".git").is_dir()
    assert subprocess.check_output(
        ["git", "status", "--short"], cwd=root, text=True
    ) == ""
    saved = subprocess.check_output(
        ["git", "show", "HEAD:topics/note.md"], cwd=root, text=True
    )
    assert saved == "# Existing\n"


def test_ensure_migrates_marker_workspace_missing_the_current_layout(
    tmp_path, monkeypatch,
):
    state = tmp_path / "state"
    root = state / "projects" / "default" / "memory"
    legacy = root / "wiki/Old.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("old memory\n", encoding="utf-8")
    marker = root / ".git/openprogram-memory-ready"
    marker.parent.mkdir()
    marker.write_text("ready\n", encoding="utf-8")
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)

    from openprogram.state.memory import store

    assert store.ensure() == root
    assert (root / "topics").is_dir()
    assert not (root / "sources").exists()
    assert not (root / "wiki").exists()
    assert (root.parent / "memory-superseded/wiki/Old.md").read_text(
        encoding="utf-8",
    ) == "old memory\n"


def test_structured_delete_is_recorded_in_git_history(tmp_path):
    from openprogram.state.memory.management import MemoryWorkspace

    root = tmp_path / "memory"
    (root / "topics").mkdir(parents=True)
    (root / "topics/note.md").write_text(NOTE, encoding="utf-8")
    workspace = MemoryWorkspace(root)
    try:
        result = workspace.update(
            memory_changes=[{"op": "delete_record", "memory_id": "abc12345"}],
            commit_message="Remove obsolete memory",
            git_commit="on",
        )
    finally:
        workspace.close()

    assert result.git_committed is True
    assert result.git_commit
    assert not (root / "topics/note.md").exists()
    previous = subprocess.check_output(
        ["git", "show", "HEAD^:topics/note.md"], cwd=root, text=True
    )
    assert "A fact worth keeping" in previous


def test_record_changes_api_creates_a_memory_and_derived_views(client, memory):
    from openprogram.state.memory.markdown import parse_topic_tree

    response = client.post("/api/memory/changes", json={
        "memory_changes": [{
            "op": "create_record",
            "content": "Created through the record API.",
            "time": "2026-08-15",
            "sources": [{"source": "/s/s1#d1-1", "label": "record"}],
            "destination": {
                "topic_path": "topics/from-api.md",
                "headings": ["API"],
                "position": "end",
            },
        }],
    })

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["block_ids"]
    created = [
        unit for unit in parse_topic_tree(memory / "topics")
        if unit.topic_path == "from-api.md"
    ]
    assert len(created) == 1
    assert created[0].source_refs == ("openprogram/s1/d1-1",)
    assert (memory / "timeline/2026/08/15.md").is_file()
    assert (memory / "recent_events.jsonl").is_file()
    assert (memory / "relations.json").is_file()


def test_topic_edit_uses_configured_recent_view_limit(
    client, memory, monkeypatch,
):
    from openprogram.state.memory.management.config import MemoryConfig

    (memory / "topics/other.md").write_text(LINKING, encoding="utf-8")
    monkeypatch.setattr(
        "openprogram.state.memory.management.config.load_memory_config",
        lambda: MemoryConfig(recent_limit=1),
    )

    response = client.put(
        "/api/memory/topics/note.md",
        json={"content": NOTE.replace("worth keeping", "worth retaining")},
    )

    assert response.status_code == 200, response.text
    rows = [
        json.loads(line)
        for line in (memory / "recent_events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert len(rows) == 1


def test_recent_route_reports_configured_record_limit(client, monkeypatch):
    from openprogram.state.memory.management.config import MemoryConfig

    monkeypatch.setattr(
        "openprogram.state.memory.management.config.load_memory_config",
        lambda: MemoryConfig(recent_limit=25),
    )

    response = client.get("/api/memory/recent")

    assert response.status_code == 200
    assert response.headers["x-memory-recent-limit"] == "25"


def test_memory_update_schema_constructs_a_google_function_declaration():
    from google.genai import types as gtypes

    from openprogram.programs.tools.knowledge.memory.memory import UPDATE_SPEC
    from openprogram.models.providers.schema import normalize

    parameters = normalize(UPDATE_SPEC["parameters"], "gemini_openapi")
    declaration = gtypes.FunctionDeclaration(
        name="memory_update",
        description="Update memory",
        parameters=parameters,
    )

    assert declaration.name == "memory_update"
    item = UPDATE_SPEC["parameters"]["properties"]["memory_changes"]["items"]
    assert item["properties"]["op"]["enum"] == [
        "create_record",
        "update_record",
        "delete_record",
        "move_records",
    ]
    assert item["properties"]["destination"]["properties"]["position"][
        "enum"
    ] == ["start", "end", "before", "after"]
    sources = item["properties"]["sources"]
    assert sources["items"]["required"] == ["source", "label"]
    assert sources["items"]["additionalProperties"] is False
    label_description = sources["items"]["properties"]["label"][
        "description"
    ].lower()
    assert "context-specific" in label_description
    assert "8 visible characters" in label_description
    assert "6 words" in label_description
    assert "speaker" in label_description
    assert "markdown" in label_description
    assert "source_refs" not in item["properties"]


def test_structured_changes_api_requires_base_revision(client, memory):
    response = client.post("/api/memory/changes", json={
        "changes": [{"path": "topics/note.md", "action": "delete"}],
    })

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert (memory / "topics/note.md").is_file()


def test_structured_changes_api_rejects_non_string_commit_message(
    client, memory,
):
    from openprogram.state.memory.management.transaction import workspace_revision

    response = client.post("/api/memory/changes", json={
        "base_revision": workspace_revision(memory),
        "changes": [{"path": "topics/note.md", "action": "delete"}],
        "commit_message": 1,
    })

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert (memory / "topics/note.md").is_file()


# ---- a save either lands whole or not at all --------------------------


def test_put_dropping_a_block_id_is_refused_and_changes_nothing(client, memory):
    r = client.put("/api/memory/topics/note.md", json={"content": "# Note\n"})
    assert r.status_code == 400, r.text
    assert "abc12345" in r.json()["error"]
    assert (memory / "topics/note.md").read_text(encoding="utf-8") == NOTE


def test_put_keeping_the_block_id_lands(client, memory):
    edited = NOTE.replace("worth keeping", "worth remembering")
    r = client.put("/api/memory/topics/note.md", json={"content": edited})
    assert r.status_code == 200, r.text
    assert "worth remembering" in (
        memory / "topics/note.md"
    ).read_text(encoding="utf-8")
    assert subprocess.check_output(
        ["git", "log", "-1", "--format=%s"], cwd=memory, text=True
    ).strip() == "memory: edit topics/note.md"


CORE = (
    "# Core\n"
    "\n"
    "Always on.[^e-3f4c7a2b92] ^bcd23456\n"
    "\n"
    "[^e-3f4c7a2b92]: Time: `2026-01-03`; Sources: [D1:1](/s/s1#d1-1)\n"
)


def test_core_save_lands_on_the_master_and_is_rendered(client, memory):
    """The editor edits ``topics/core.md``; ``MEMORY.md`` carries the render.

    Editing the render instead would hand the browser a copy cut to the
    token budget and save that truncated text back as the whole thing.
    """
    r = client.put("/api/memory/core", json={"content": CORE})
    assert r.status_code == 200, r.text
    assert "Always on." in (
        memory / "topics" / "core.md"
    ).read_text(encoding="utf-8")
    assert "Always on." in (memory / "MEMORY.md").read_text(encoding="utf-8")
    assert not (memory / "core.md").exists()

    read_back = client.get("/api/memory/core")
    payload = read_back.json()
    assert payload["content"] == (
        memory / "topics" / "core.md"
    ).read_text(encoding="utf-8")
    assert payload["size"] == (memory / "topics/core.md").stat().st_size
    assert payload["mtime"] == (memory / "topics/core.md").stat().st_mtime
    assert "Always on." in payload["rendered_content"]
    assert payload["rendered_size"] == (memory / "MEMORY.md").stat().st_size
    assert payload["rendered_mtime"] == (memory / "MEMORY.md").stat().st_mtime
    assert 0 < payload["rendered_tokens"] <= payload["budget_tokens"]
    assert payload["budget_tokens"] == 2_000


def test_core_route_distinguishes_rendered_from_disabled_injection(
    client, memory, monkeypatch,
):
    from openprogram.state.memory.management.config import MemoryConfig

    assert client.put("/api/memory/core", json={"content": CORE}).status_code == 200
    monkeypatch.setattr(
        "openprogram.state.memory.management.config.load_memory_config",
        lambda: MemoryConfig(core_inject=False),
    )

    payload = client.get("/api/memory/core").json()

    assert payload["rendered_content"]
    assert payload["rendered_tokens"] > 0
    assert payload["injection_enabled"] is False
    assert payload["injected_content"] == ""
    assert payload["injected_tokens"] == 0


def test_core_route_counts_literal_tiktoken_special_text(client, memory):
    content = CORE.replace("Always on.", "Keep literal <|endoftext|> text.")
    from openprogram.state.memory.runtime.memory_guide import write_core

    (memory / "topics/core.md").write_text(content, encoding="utf-8")
    write_core(memory, content)

    response = client.get("/api/memory/core")

    assert response.status_code == 200, response.text
    assert response.json()["rendered_tokens"] > 0


def test_empty_core_keeps_legacy_and_effective_fields(client):
    payload = client.get("/api/memory/core").json()

    assert payload["content"] == ""
    assert payload["size"] == 0
    assert payload["mtime"] == 0
    assert payload["rendered_content"] == ""
    assert payload["injected_content"] == ""


def test_core_get_waits_for_a_complete_install_snapshot(
    client, memory, monkeypatch,
):
    from openprogram.state.memory.management import block_views
    from openprogram.state.memory.management.transaction import staged_edit

    assert client.put("/api/memory/core", json={"content": CORE}).status_code == 200
    updated = (memory / "topics/core.md").read_text(
        encoding="utf-8",
    ).replace("Always on.", "Always current.")
    topics_moved = threading.Event()
    release_install = threading.Event()
    original_replace = block_views.os.replace

    def paused_replace(source, destination):
        result = original_replace(source, destination)
        if Path(source) == memory / "topics":
            topics_moved.set()
            assert release_install.wait(timeout=30)
        return result

    monkeypatch.setattr(block_views.os, "replace", paused_replace)
    responses = {}

    def write_core(stage):
        (stage / "topics/core.md").write_text(updated, encoding="utf-8")

    writer = threading.Thread(target=lambda: responses.setdefault(
        "put", staged_edit(
            memory,
            write_core,
            commit_message="memory: edit topics/core.md",
        ),
    ))
    writer.start()
    if not topics_moved.wait(timeout=5):
        writer.join(timeout=1)
        pytest.fail(f"install never moved topics: {responses!r}")

    reader = threading.Thread(target=lambda: responses.setdefault(
        "get", client.get("/api/memory/core"),
    ))
    reader.start()
    time.sleep(0.1)
    assert reader.is_alive(), "GET returned during the incomplete install window"

    release_install.set()
    writer.join(timeout=30)
    reader.join(timeout=30)
    assert not writer.is_alive()
    assert not reader.is_alive()
    assert responses["put"] == (True, "")
    assert responses["get"].status_code == 200
    payload = responses["get"].json()
    assert "Always current." in payload["content"]
    assert "Always current." in payload["rendered_content"]


def test_delete_is_refused_while_another_topic_links_into_it(client, memory):
    (memory / "topics/other.md").write_text(LINKING, encoding="utf-8")

    r = client.delete("/api/memory/topics/note.md")
    assert r.status_code == 400, r.text
    assert "abc12345" in r.json()["error"]
    assert (memory / "topics/note.md").is_file()


def test_delete_removes_a_topic_nothing_points_at(client, memory):
    r = client.delete("/api/memory/topics/note.md")
    assert r.status_code == 200, r.text
    assert not (memory / "topics/note.md").exists()


def test_save_gives_up_while_the_workspace_lock_is_held(
    client, memory, monkeypatch
):
    from openprogram.state.memory.management.transaction import (
        workspace_write_lock,
    )
    from openprogram.interfaces.server.routes.settings import memory as routes

    monkeypatch.setattr(routes, "WRITE_LOCK_TIMEOUT_S", 0.2)
    edited = NOTE.replace("worth keeping", "worth remembering")

    with workspace_write_lock(memory):
        r = client.put("/api/memory/topics/note.md", json={"content": edited})
    assert r.status_code == 503, r.text
    assert "lock" in r.json()["error"]
    assert (memory / "topics/note.md").read_text(encoding="utf-8") == NOTE

    # Released again, the same edit goes through.
    r = client.put("/api/memory/topics/note.md", json={"content": edited})
    assert r.status_code == 200, r.text


# ---- staging leaves nothing behind ------------------------------------


def test_stage_directories_are_cleaned_up_on_both_paths(client):
    before = _stage_dirs()

    rejected = client.put("/api/memory/topics/note.md", json={"content": "# Note\n"})
    assert rejected.status_code == 400, rejected.text
    accepted = client.put(
        "/api/memory/topics/note.md",
        json={"content": NOTE.replace("worth keeping", "worth remembering")},
    )
    assert accepted.status_code == 200, accepted.text

    assert _stage_dirs() == before


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/memory/status", None),
        ("GET", "/api/memory/topics", None),
        ("GET", "/api/memory/topics/example.md", None),
        ("PUT", "/api/memory/topics/example.md", {"content": "# Example\n"}),
        ("DELETE", "/api/memory/topics/example.md", None),
        (
            "POST",
            "/api/memory/changes",
            {"base_revision": "x", "changes": []},
        ),
        ("GET", "/api/memory/timeline", None),
        ("GET", "/api/memory/timeline/2026-01-01", None),
        ("GET", "/api/memory/recent", None),
        ("GET", "/api/memory/core", None),
        ("PUT", "/api/memory/core", {"content": "# Core\n"}),
        ("POST", "/api/memory/core/pin", {"block_id": "abc", "pinned": True}),
        ("POST", "/api/memory/recall", {"query": "test"}),
        ("POST", "/api/memory/flush", {}),
        ("POST", "/api/memory/organize", None),
        ("GET", "/api/memory/spaces", None),
    ],
)
def test_backend_none_rejects_every_web_memory_route(
    monkeypatch, tmp_path, method, path, body
):
    monkeypatch.setattr(
        "openprogram.state.paths.get_state_dir", lambda: tmp_path / "state",
    )
    monkeypatch.setattr(
        "openprogram.state.user.config.read_config",
        lambda: {"memory": {"backend": "none"}},
    )

    from openprogram.interfaces.server.routes.settings import memory as routes

    app = FastAPI()
    routes.register(app)
    response = TestClient(app).request(method, path, json=body)

    assert response.status_code == 503
    assert response.json() == {
        "detail": {
            "code": "MEMORY_DISABLED",
            "message": "memory is disabled by memory.backend=none",
        }
    }
    assert not (tmp_path / "state" / "memory").exists()


def test_editor_rejects_stale_base_and_returns_canonical_content(client, memory):
    updated = NOTE.replace("A fact worth keeping.", "Updated fact.")
    response = client.put("/api/memory/topics/note.md", json={
        "content": updated, "base_content": "outdated",
    })
    assert response.status_code == 409
    assert (memory / "topics/note.md").read_text() == NOTE
    response = client.put("/api/memory/topics/note.md", json={
        "content": updated, "base_content": NOTE,
    })
    assert response.status_code == 200
    assert response.json()["content"] == (memory / "topics/note.md").read_text()


def test_history_lists_commits_and_parent_diff(client, memory):
    updated = NOTE.replace("A fact worth keeping.", "Updated fact.")
    assert client.put("/api/memory/topics/note.md", json={"content": updated}).status_code == 200
    result = client.get("/api/memory/history", params={"path": "note.md"})
    assert result.status_code == 200
    entry = result.json()["entries"][0]
    assert entry["timestamp"]
    result = client.get("/api/memory/history", params={"path": "note.md", "revision": entry["revision"]})
    assert result.status_code == 200
    assert "+Updated fact." in result.json()["diff"]
    assert client.get("/api/memory/history", params={"path": "../sources/D1.md"}).status_code == 403
    assert client.get("/api/memory/history", params={"path": "note.md", "revision": "--all"}).status_code == 400


def test_autosave_defers_git_and_restores_old_version(client, memory):
    import subprocess
    from openprogram.state.memory.runtime.state import RuntimeStateStore
    RuntimeStateStore(memory).git_commit("before")
    before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=memory, text=True).strip()
    updated = NOTE.replace("A fact worth keeping.", "Edited fact.")
    response = client.put("/api/memory/topics/note.md", json={
        "content": updated, "base_content": NOTE, "autosave": True,
    })
    assert response.status_code == 200
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=memory, text=True).strip() == before
    response = client.post("/api/memory/restore", json={
        "path": "note.md", "revision": before, "base_content": response.json()["content"],
    })
    assert response.status_code == 200
    assert "A fact worth keeping." in response.json()["content"]
    commits = client.get("/api/memory/history", params={"path": "note.md"}).json()["entries"]
    assert len(commits) >= 3


def test_checkpoint_deadline_and_deleted_source_visibility(client, memory, monkeypatch, chats):
    from openprogram.state.memory import checkpoints
    from openprogram.state.memory.workspace_layout import runtime_dir
    monkeypatch.setattr(checkpoints.time, "time", lambda: 1000)
    updated = NOTE.replace("A fact worth keeping.", "Checkpoint fact.")
    assert client.put("/api/memory/topics/note.md", json={"content": updated, "autosave": True}).status_code == 200
    pending = runtime_dir(memory) / "manual-checkpoint.json"
    assert json.loads(pending.read_text())["due"] == 1300
    assert checkpoints.checkpoint(memory) is None
    monkeypatch.setattr(checkpoints.time, "time", lambda: 1301)
    assert checkpoints.checkpoint(memory)
    assert not pending.exists()
    # A citation opens the chat it names, with the turns around it.
    chats.say("s1", "d1-2", "the reply", role="assistant")
    cited = client.get("/api/memory/source", params={"ref": "/s/s1#d1-1"}).json()
    assert [(turn["text"], turn["cited"]) for turn in cited["turns"]] == [
        ("remember this", True), ("the reply", False),
    ]
    assert cited["session_id"] == "s1"
    # Once the chat is deleted the memory stays and says so.
    del chats.sessions["s1"]
    response = client.get("/api/memory/source", params={"ref": "/s/s1#d1-1"})
    assert response.status_code == 410
    assert response.json()["deleted"] is True
    assert client.get("/api/memory/source", params={"ref": "../etc/passwd"}).status_code == 400


@pytest.mark.parametrize("autosave", [False, True])
def test_topic_route_rejects_dangling_link_without_committed_mutation(client, memory, autosave):
    # A person's uncited paragraph is kept; a link to no block is not.
    from openprogram.state.memory.store import _ensure_git_history
    from openprogram.state.memory.management.transaction import workspace_revision

    _ensure_git_history(memory)
    before = {
        p.relative_to(memory): p.read_bytes() for p in memory.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(memory).parts
    }
    revision = workspace_revision(memory)
    head = subprocess.check_output(["git", "-C", str(memory), "rev-parse", "HEAD"])
    response = client.put("/api/memory/topics/note.md", json={
        "content": NOTE + "\n## Broken section\n\nSee [nothing](note.md#^deadbeef).\n",
        "base_content": NOTE, "autosave": autosave,
    })
    assert response.status_code == 400, response.text
    assert (memory / "topics/note.md").read_text() == NOTE
    assert {
        p.relative_to(memory): p.read_bytes() for p in memory.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(memory).parts
    } == before
    assert workspace_revision(memory) == revision
    assert subprocess.check_output(["git", "-C", str(memory), "rev-parse", "HEAD"]) == head


def test_valid_autosave_checkpoints_exact_dirty_pre_edit_state(client, memory, monkeypatch):
    from openprogram.state.memory import checkpoints
    from openprogram.state.memory.store import _ensure_git_history
    from openprogram.state.memory.workspace_layout import runtime_dir

    _ensure_git_history(memory)
    dirty = NOTE.replace("A fact worth keeping.", "A pre-existing dirty fact.")
    (memory / "topics/note.md").write_text(dirty)
    edited = dirty.replace("A pre-existing dirty fact.", "A new manual edit.")
    monkeypatch.setattr(checkpoints.time, "time", lambda: 1000)
    response = client.put("/api/memory/topics/note.md", json={
        "content": edited, "base_content": dirty, "autosave": True,
    })
    assert response.status_code == 200, response.text
    assert subprocess.check_output(["git", "-C", str(memory), "show", "HEAD:topics/note.md"], text=True) == dirty
    pending = runtime_dir(memory) / "manual-checkpoint.json"
    assert json.loads(pending.read_text())["due"] == 1300
    assert checkpoints.checkpoint(memory) is None
    monkeypatch.setattr(checkpoints.time, "time", lambda: 1301)
    assert checkpoints.checkpoint(memory)
    assert not pending.exists()
    assert "A new manual edit." in subprocess.check_output(["git", "-C", str(memory), "show", "HEAD:topics/note.md"], text=True)


def test_invalid_restore_does_not_commit_pre_restore_dirty_state(client, memory):
    from openprogram.state.memory.runtime.state import RuntimeStateStore
    from openprogram.state.memory.management.transaction import workspace_revision

    invalid = NOTE + "\n## Broken section\n\nSee [nothing](note.md#^deadbeef).\n"
    (memory / "topics/note.md").write_text(invalid)
    old_revision = RuntimeStateStore(memory).git_commit("owned broken historical version")
    dirty = NOTE.replace("A fact worth keeping.", "A current dirty fact.")
    (memory / "topics/note.md").write_text(dirty)
    before = {p.relative_to(memory): p.read_bytes() for p in memory.rglob("*") if p.is_file() and ".git" not in p.relative_to(memory).parts}
    revision = workspace_revision(memory)
    head = subprocess.check_output(["git", "-C", str(memory), "rev-parse", "HEAD"])
    response = client.post("/api/memory/restore", json={
        "path": "note.md", "revision": old_revision, "base_content": dirty,
    })
    assert response.status_code == 400, response.text
    assert {p.relative_to(memory): p.read_bytes() for p in memory.rglob("*") if p.is_file() and ".git" not in p.relative_to(memory).parts} == before
    assert workspace_revision(memory) == revision
    assert subprocess.check_output(["git", "-C", str(memory), "rev-parse", "HEAD"]) == head


def test_project_query_serves_that_projects_workspace(memory, client, tmp_path, monkeypatch):
    """``?project=<id>`` reads the project's memory, not the personal one."""
    from types import SimpleNamespace

    from openprogram.state.store.project import project_store

    monkeypatch.setattr(project_store, "get_project", lambda pid: (
        SimpleNamespace(id=pid, is_default=False) if pid == "p1" else None))
    project = tmp_path / "projects" / "p1" / "memory"
    (project / "topics").mkdir(parents=True)
    (project / "topics" / "other.md").write_text(LINKING.replace("note.md#^abc12345", "other.md#^def45678"), encoding="utf-8")

    personal = client.get("/api/memory/topics")
    assert [page["path"] for page in personal.json()] == ["note.md"]
    scoped = client.get("/api/memory/topics?project=p1")
    assert scoped.status_code == 200
    assert [page["path"] for page in scoped.json()] == ["other.md"]
    assert client.get("/api/memory/topics?project=default").json() == personal.json()
    assert client.get("/api/memory/topics?project=nope").status_code == 404


def test_core_route_exposes_enriched_budget_blocks_pins_and_map_stats(client, memory):
    two_blocks = (
        "# Core\n\n"
        "Always answer in English.[^e-1f4c7a2b90] ^core0001\n\n"
        "Keep responses brief.[^e-1f4c7a2b90] ^core0002\n\n"
        "[^e-1f4c7a2b90]: Time: `2026-01-01`; Sources: [D1:1](/s/s1#d1-1)\n"
    )
    assert client.put("/api/memory/core", json={"content": two_blocks}).status_code == 200

    payload = client.get("/api/memory/core").json()
    assert payload["master_tokens"] > 0
    assert payload["master_raw_tokens"] >= payload["master_tokens"]
    assert payload["core_injected_tokens"] > 0
    assert isinstance(payload["dropped_blocks"], list)
    assert isinstance(payload["pinned_blocks"], list)
    assert len(payload["core_blocks"]) == 2
    block_ids = [b["memory_id"] for b in payload["core_blocks"]]
    assert len(set(block_ids)) == 2
    target_id = block_ids[1]
    assert "map_bytes" in payload and "map_budget_bytes" in payload and "map_truncated" in payload

    # Pin and unpin a Core block.
    pin_res = client.post("/api/memory/core/pin", json={"block_id": target_id, "pinned": True})
    assert pin_res.status_code == 200, pin_res.text
    assert target_id in pin_res.json()["pinned_blocks"]

    after_pin = client.get("/api/memory/core").json()
    assert target_id in after_pin["pinned_blocks"]
    block2 = next(b for b in after_pin["core_blocks"] if b["memory_id"] == target_id)
    assert block2["pinned"] is True

    unpin_res = client.post("/api/memory/core/pin", json={"block_id": target_id, "pinned": False})
    assert unpin_res.status_code == 200
    assert target_id not in unpin_res.json()["pinned_blocks"]

    # Unknown block -> 404, malformed body -> 400.
    assert client.post("/api/memory/core/pin", json={"block_id": "missing", "pinned": True}).status_code == 404
    assert client.post("/api/memory/core/pin", json={"block_id": target_id}).status_code == 400


def test_recall_endpoint_returns_explainable_hits(client, memory):
    res = client.post("/api/memory/recall", json={
        "query": "fact worth keeping",
        "method": "bm25",
        "top_k": 5,
        "explain": True,
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["resolved_method"] == "bm25"
    assert len(data["results"]) >= 1
    assert data["results"][0]["path"] == "topics/note.md"
    assert "passed_recall" in data["results"][0]
    assert isinstance(data["filtered_out"], list)

    assert client.post("/api/memory/recall", json={"query": ""}).status_code == 400
    assert client.post("/api/memory/recall", json={"query": "x", "method": "bogus"}).status_code == 400


def test_flush_and_organize_endpoints(client, memory, monkeypatch):
    seen_flush = []
    monkeypatch.setattr(
        "openprogram.state.memory.writing.write",
        lambda sid, messages=None, *, token_threshold, force=False, **_kw: (
            seen_flush.append((sid, messages, token_threshold, force)) or None
        ),
    )
    res = client.post("/api/memory/flush", json={"session_id": "s1"})
    assert res.status_code == 200, res.text
    assert res.json()["ok"] is True
    assert res.json()["flushed_sessions"] == ["s1"]
    assert len(seen_flush) == 1
    assert seen_flush[0][0] == "s1"
    assert seen_flush[0][1] is None
    assert seen_flush[0][2] > 0
    assert seen_flush[0][3] is True

    monkeypatch.setattr(
        "openprogram.state.memory.writing.reorganize",
        lambda: {"status": "ok", "changed_files": ["topics/note.md"]},
    )
    org = client.post("/api/memory/organize")
    assert org.status_code == 200, org.text
    assert org.json()["ok"] is True
    assert org.json()["report"]["changed_files"] == ["topics/note.md"]


def test_spaces_endpoint_and_agent_scoping(memory, client, tmp_path, monkeypatch):
    from openprogram.state.store.project import project_store

    proj = SimpleNamespace(id="p1", name="Alpha", path="/tmp/alpha", is_default=False)
    monkeypatch.setattr(project_store, "list_projects", lambda: [proj])
    monkeypatch.setattr(project_store, "get_project", lambda pid: proj if pid == "p1" else None)
    proj_mem = tmp_path / "projects" / "p1" / "memory"
    (proj_mem / "topics").mkdir(parents=True)
    (proj_mem / "topics" / "p.md").write_text(NOTE, encoding="utf-8")
    (proj_mem / "topics" / "p2.md").write_text(NOTE.replace("abc12345", "abc12346"), encoding="utf-8")

    agent_mem = tmp_path / "memory-spaces" / "agents" / "research-bot"
    (agent_mem / "topics").mkdir(parents=True)
    (agent_mem / "topics" / "agent_note.md").write_text(NOTE, encoding="utf-8")

    spaces = client.get("/api/memory/spaces")
    assert spaces.status_code == 200, spaces.text
    body = spaces.json()
    assert body["personal"]["has_memory"] is True
    assert body["personal"]["topic_files"] == 1
    assert any(p["id"] == "p1" and p["has_memory"] and p["topic_files"] == 2 for p in body["projects"])
    assert any(a["id"] == "research-bot" and a["has_memory"] for a in body["agents"])

    # Even with `?project=p1`, `personal` must still describe the personal workspace (1 topic, not p1's 2).
    scoped_spaces = client.get("/api/memory/spaces?project=p1")
    assert scoped_spaces.status_code == 200
    assert scoped_spaces.json()["personal"]["topic_files"] == 1

    # `?agent=<id>` scopes reads to that agent workspace; traversal is rejected.
    scoped = client.get("/api/memory/topics?agent=research-bot")
    assert scoped.status_code == 200
    assert [page["path"] for page in scoped.json()] == ["agent_note.md"]
    assert client.get("/api/memory/topics?agent=../etc").status_code == 400
    assert client.get("/api/memory/topics?agent=nonexistent-agent").status_code == 404
