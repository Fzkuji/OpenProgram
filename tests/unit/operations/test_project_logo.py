"""Unit tests for unified flat-style AI project logo generation."""
from __future__ import annotations

import asyncio
import base64

import pytest

from openprogram.operations import project_logo
from openprogram.state.store.project import project_store as store


@pytest.fixture
def project_env(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "projects_dir", lambda: tmp_path / "state_projects")
    monkeypatch.setattr(store, "_registry_path", lambda: tmp_path / "state_projects" / "projects.json")
    monkeypatch.setattr(store, "_snapshot", None, raising=False)
    (tmp_path / "state_projects").mkdir(parents=True, exist_ok=True)

    proj_a = tmp_path / "proj_a"
    proj_a.mkdir()
    (proj_a / "README.md").write_text("# Atlas\nA distributed vector database.\n", encoding="utf-8")

    proj_b = tmp_path / "proj_b"
    proj_b.mkdir()

    store._write_registry({
        "default": {"id": "default", "name": "Home", "path": str(tmp_path), "is_default": True},
        "a": {"id": "a", "name": "Atlas", "path": str(proj_a), "description": "Vector DB"},
        "b": {"id": "b", "name": "Beacon", "path": str(proj_b)},
        "h": {"id": "h", "name": "Hidden", "path": str(proj_b), "hidden": True},
    })
    return tmp_path


def test_unified_flat_prompt_and_deterministic_palette(project_env):
    c1 = project_logo.pick_palette("a", "Atlas")
    c2 = project_logo.pick_palette("a", "Atlas")
    assert c1 == c2
    assert project_logo.pick_palette("a", "Atlas", "emerald") == ("Emerald", "#10B981")

    prompt = project_logo.build_logo_prompt("minimal geometric compass needle", "Cobalt Blue", "#3B82F6")
    assert "flat App Icon" in prompt
    assert "Cobalt Blue (#3B82F6)" in prompt
    assert "minimal geometric compass needle" in prompt
    assert "No text, no letters, no numbers" in prompt
    assert "no outer border" in prompt

    project = store.get_project("a")
    ctx = project_logo.inspect_project_context(project)
    assert "README.md" in ctx["files"]
    assert "distributed vector database" in ctx["summary"]


def test_design_logo_concept_uses_background_llm_and_falls_back(monkeypatch):
    import openprogram.models.providers.streaming.background_llm as bg

    monkeypatch.setattr(
        bg,
        "build_background_llm",
        lambda **_kw: (lambda _sys, _usr: '```json\n{"symbol": "stacked crystal layers", "color": "Violet"}\n```'),
    )
    symbol, color = project_logo.design_logo_concept({"project_id": "a", "name": "Atlas"})
    assert symbol == "stacked crystal layers"
    assert color == ("Violet", "#8B5CF6")

    # Fallback when background LLM is unavailable.
    monkeypatch.setattr(bg, "build_background_llm", lambda **_kw: None)
    fb_symbol, fb_color = project_logo.design_logo_concept(
        {"project_id": "a", "name": "Atlas", "description": "Vector search"},
        hint="rocket ship",
    )
    assert "rocket ship" in fb_symbol
    assert fb_color in project_logo.FLAT_PALETTE


def test_generate_project_logo_persists_bytes_and_guards_concurrency(project_env, monkeypatch):
    import openprogram.models.gateway.image_models as image_models
    import openprogram.models.gateway.media as media
    import openprogram.models.providers.streaming.background_llm as bg

    monkeypatch.setattr(image_models, "drawer", lambda: "openai/gpt-image-1")
    monkeypatch.setattr(
        image_models,
        "image_models",
        lambda: [{"id": "openai/gpt-image-1", "name": "GPT Image 1 · OpenAI", "images": True}],
    )
    monkeypatch.setattr(bg, "build_background_llm", lambda **_kw: None)

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    b64 = base64.b64encode(png_bytes).decode("ascii")
    calls = []

    async def fake_draw(body, *, harness):
        calls.append((body, harness))
        return {"model": "openai/gpt-image-1", "data": [{"b64_json": b64}]}

    monkeypatch.setattr(media, "draw", fake_draw)

    reply = asyncio.run(project_logo.generate_project_logo("a", hint="compass"))
    assert reply["ok"] is True
    assert reply["logo_url"].startswith("/api/projects/a/logo?v=")
    assert len(calls) == 1
    assert calls[0][0]["model"] == "openai/gpt-image-1"
    assert calls[0][0]["size"] == "1024x1024"
    assert store.read_project_logo("a")[0] == png_bytes

    # Concurrency guard blocks duplicate generation for the same project.
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_draw(body, *, harness):
        started.set()
        await release.wait()
        return {"model": "openai/gpt-image-1", "data": [{"b64_json": b64}]}

    monkeypatch.setattr(media, "draw", slow_draw)

    async def run_concurrent():
        first = asyncio.create_task(project_logo.generate_project_logo("b"))
        await started.wait()
        with pytest.raises(project_logo.ProjectLogoError) as exc_info:
            await project_logo.generate_project_logo("b")
        assert exc_info.value.code == "ALREADY_GENERATING"
        release.set()
        await first

    asyncio.run(run_concurrent())


def test_batch_generation_and_auto_schedule(project_env, monkeypatch):
    import openprogram.models.gateway.image_models as image_models
    import openprogram.models.gateway.media as media
    import openprogram.models.providers.streaming.background_llm as bg

    monkeypatch.setattr(image_models, "drawer", lambda: "openai/gpt-image-1")
    monkeypatch.setattr(
        image_models,
        "image_models",
        lambda: [{"id": "openai/gpt-image-1", "name": "GPT Image 1 · OpenAI", "images": True}],
    )
    monkeypatch.setattr(bg, "build_background_llm", lambda **_kw: None)

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x01" * 16
    b64 = base64.b64encode(png_bytes).decode("ascii")
    store.set_project_logo("a", png_bytes, "image/png")

    async def fake_draw(body, *, harness):
        return {"model": "openai/gpt-image-1", "data": [{"b64_json": b64}]}

    monkeypatch.setattr(media, "draw", fake_draw)

    done_events: list[str] = []
    summary = asyncio.run(
        project_logo.generate_missing_project_logos(
            overwrite=False,
            on_project_done=done_events.append,
        )
    )
    assert summary["generated"] == ["b"]
    assert "a" in summary["skipped"]
    assert "default" in summary["skipped"]
    assert "h" not in summary["generated"]
    assert done_events == ["b"]

    # Auto-schedule respects projects.auto_generate_logo setting.
    store.clear_project_logo("b")
    monkeypatch.setattr(
        project_logo.state_config,
        "read_config",
        lambda: {"projects": {"auto_generate_logo": False}},
    )
    assert project_logo.maybe_schedule_auto_logo("b") is False

    monkeypatch.setattr(
        project_logo.state_config,
        "read_config",
        lambda: {"projects": {"auto_generate_logo": True}},
    )

    async def run_auto():
        finished = asyncio.Event()
        scheduled = project_logo.maybe_schedule_auto_logo("b", on_done=lambda _pid: finished.set())
        assert scheduled is True
        await finished.wait()

    asyncio.run(run_auto())
    assert store.read_project_logo("b") is not None


def test_logo_capabilities_summary_coalesces_and_serves_stale_while_revalidating(monkeypatch):
    import threading
    import time

    calls = 0
    lock_free_during_io = False

    def fake_models():
        nonlocal calls, lock_free_during_io
        calls += 1
        # Lock must not be held during model discovery I/O.
        acquired = project_logo._capabilities_lock.acquire(blocking=False)
        if acquired:
            lock_free_during_io = True
            project_logo._capabilities_lock.release()
        return [{"id": f"openai/gpt-image-{calls}", "name": "GPT Image", "images": True}]

    monkeypatch.setattr(project_logo, "_capabilities_cache", None)
    monkeypatch.setattr(project_logo, "_capabilities_inflight", {})
    monkeypatch.setattr(project_logo, "available_image_models", fake_models)
    monkeypatch.setattr(project_logo, "default_image_model", lambda: f"openai/gpt-image-{calls}")
    monkeypatch.setattr(project_logo, "auto_generate_enabled", lambda: True)

    first = project_logo.logo_capabilities_summary()
    assert lock_free_during_io is True
    assert calls == 1
    assert first["default_model"] == "openai/gpt-image-1"

    # Fresh cache hit avoids recomputation.
    second = project_logo.logo_capabilities_summary()
    assert calls == 1
    assert second["default_model"] == "openai/gpt-image-1"

    # Expire cache and mark an in-flight refresh: caller gets stale value immediately without re-scanning.
    key, _exp, base = project_logo._capabilities_cache
    project_logo._capabilities_cache = (key, time.monotonic() - 1.0, base)
    project_logo._capabilities_inflight[key] = threading.Event()
    try:
        stale = project_logo.logo_capabilities_summary()
        assert calls == 1
        assert stale["default_model"] == "openai/gpt-image-1"
    finally:
        project_logo._capabilities_inflight.pop(key, None)

    # Once no refresh is in flight, expired entry refreshes normally.
    refreshed = project_logo.logo_capabilities_summary()
    assert calls == 2
    assert refreshed["default_model"] == "openai/gpt-image-2"
