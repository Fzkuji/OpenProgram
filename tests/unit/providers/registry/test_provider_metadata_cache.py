"""Tests for cached provider.json reads and directory-index invalidation."""
from __future__ import annotations

import json
from pathlib import Path

from openprogram.models.providers.catalog import metadata, plugin_directories
from openprogram.models.providers.settings import cache_spec, thinking_spec


def _write_provider(root: Path, dirname: str, payload: dict) -> Path:
    d = root / dirname
    d.mkdir(parents=True, exist_ok=True)
    path = d / "provider.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_provider_json_is_cached_across_metadata_thinking_and_cache_specs(tmp_path, monkeypatch):
    _write_provider(
        tmp_path,
        "acme_ai",
        {
            "id": "acme-ai",
            "endpoints": {
                "default": {"api": "openai-completions", "base_url": "https://acme.example/v1"},
            },
            "thinking": {"wire_format": "effort_string", "default_effort": "medium"},
            "cache": {"mode": "auto", "cache_key_param": "prompt_cache_key"},
        },
    )
    monkeypatch.setattr(plugin_directories, "roots", lambda: [tmp_path])
    metadata.invalidate_cache()
    thinking_spec.invalidate_cache()
    cache_spec.invalidate_cache()

    reads: list[Path] = []
    real_read_text = Path.read_text

    def counting_read_text(self: Path, *args, **kwargs):
        if self.name == "provider.json":
            reads.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    try:
        assert metadata.shipped_provider_ids() == ["acme-ai"]
        assert metadata.shipped_provider_ids() == ["acme-ai"]
        assert metadata.provider_base_url("acme-ai") == "https://acme.example/v1"
        assert metadata.provider_apis("acme-ai") == {"openai-completions"}
        assert metadata.resolved_endpoints("acme-ai") == {
            "default": {"api": "openai-completions", "base_url": "https://acme.example/v1"}
        }
        assert thinking_spec.get_thinking_spec("acme-ai")["wire_format"] == "effort_string"
        assert cache_spec.get_cache_spec("acme-ai")["mode"] == "auto"
        assert len(reads) == 1, f"expected single provider.json read across all lookups, got {len(reads)}"
    finally:
        metadata.invalidate_cache()
        thinking_spec.invalidate_cache()
        cache_spec.invalidate_cache()


def test_plugin_directory_add_and_remove_invalidates_metadata_cache(tmp_path):
    plugin_root = tmp_path / "plugin_providers"
    _write_provider(
        plugin_root,
        "demo_plugin_vendor",
        {
            "id": "demo-plugin-vendor",
            "endpoints": {
                "default": {"api": "anthropic-messages", "base_url": "https://demo.example/v1"},
            },
        },
    )

    before_ids = metadata.shipped_provider_ids()
    assert "demo-plugin-vendor" not in before_ids

    remove = plugin_directories.add_root("test-metadata-cache", plugin_root)
    try:
        during_ids = metadata.shipped_provider_ids()
        assert "demo-plugin-vendor" in during_ids
        assert metadata.provider_base_url("demo-plugin-vendor") == "https://demo.example/v1"
        assert metadata.provider_apis("demo-plugin-vendor") == {"anthropic-messages"}
    finally:
        remove()

    after_ids = metadata.shipped_provider_ids()
    assert "demo-plugin-vendor" not in after_ids
    assert metadata.provider_base_url("demo-plugin-vendor") is None


def test_invalidate_cache_clears_and_rereads_updated_metadata(tmp_path, monkeypatch):
    path = _write_provider(
        tmp_path,
        "mutable_vendor",
        {
            "id": "mutable-vendor",
            "endpoints": {"default": {"api": "openai-completions", "base_url": "https://v1.example"}},
        },
    )
    monkeypatch.setattr(plugin_directories, "roots", lambda: [tmp_path])
    metadata.invalidate_cache()
    try:
        assert metadata.provider_base_url("mutable-vendor") == "https://v1.example"
        path.write_text(
            json.dumps(
                {
                    "id": "mutable-vendor",
                    "endpoints": {"default": {"api": "openai-completions", "base_url": "https://v2.example/new"}},
                }
            ),
            encoding="utf-8",
        )
        metadata.invalidate_cache()
        assert metadata.provider_base_url("mutable-vendor") == "https://v2.example/new"
    finally:
        metadata.invalidate_cache()
