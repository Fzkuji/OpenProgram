"""Catalog status snapshots reduce enumeration without caching across requests."""
from types import SimpleNamespace
from openprogram.models.providers.catalog import metadata, sources
from openprogram.models.listing import listing


def test_catalog_enumerates_credentials_once_and_refreshes_next_request(monkeypatch):
    import openprogram.models.providers as registry
    from openprogram.models.auth import credential_provider
    from openprogram.models.auth import env_api_keys
    from openprogram.models.providers.settings import storage, config_read
    ids = ["openai", "anthropic", "deepseek", "groq"]
    pools = [SimpleNamespace(provider_id=pid, credentials=[object()]) for pid in ids]
    calls = []
    store = SimpleNamespace(list_pools=lambda: calls.append(1) or pools)
    monkeypatch.setattr(credential_provider, "get_credential_provider", lambda: SimpleNamespace(store=store))
    monkeypatch.setattr(registry, "get_providers", lambda: [])
    monkeypatch.setattr(registry, "get_models", lambda _pid: [])
    monkeypatch.setattr(metadata, "_shipped_provider_ids", lambda: set(ids))
    monkeypatch.setattr(sources.models_dev, "list_providers", lambda: [])
    monkeypatch.setattr(sources.models_dev, "provider_info", lambda _pid: None)
    monkeypatch.setattr(storage, "_read_providers_cfg", lambda: {})
    monkeypatch.setattr(config_read, "read_providers_config", lambda: {})
    monkeypatch.setattr(env_api_keys, "is_configured", lambda _pid: False)
    first = {p["id"]: p for p in listing.list_providers()}
    assert all(first[pid]["configured"] for pid in ids)
    assert len(calls) == 1
    pools[0].credentials = []
    second = {p["id"]: p for p in listing.list_providers()}
    assert second["openai"]["configured"] is False
    assert second["deepseek"]["configured"] is True
    assert len(calls) == 2


def test_snapshot_resets_after_exception_and_does_not_cache_direct_reads(monkeypatch):
    from openprogram.models.auth import credential_provider
    pools = [SimpleNamespace(provider_id="openai", credentials=[object()])]
    monkeypatch.setattr(credential_provider, "get_credential_provider", lambda: SimpleNamespace(store=SimpleNamespace(list_pools=lambda: pools)))
    try:
        with metadata.credential_status_snapshot():
            assert metadata.auth_store_has_credential("openai")
            pools.clear()
            assert metadata.auth_store_has_credential("openai")
            raise RuntimeError("request failed")
    except RuntimeError:
        pass
    assert metadata.auth_store_has_credential("openai") is False


def test_snapshot_settles_placement_and_config_path_once_but_sees_config_writes(tmp_path, monkeypatch):
    import json
    from openprogram.models.auth.login import login_method_registry as registry
    from openprogram.models.providers.settings import config_read
    from openprogram.models.auth import credential_provider
    monkeypatch.setattr(credential_provider, "get_credential_provider",
                        lambda: SimpleNamespace(store=SimpleNamespace(list_pools=lambda: [])))
    settled = []
    real_settled = registry._settled
    monkeypatch.setattr(registry, "_settled", lambda: settled.append(1) or real_settled())
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"providers": {"acme": {"source": "custom"}}}), encoding="utf-8")
    resolved = []
    monkeypatch.setattr(config_read, "get_config_path", lambda: resolved.append(1) or path)
    monkeypatch.setattr(config_read, "_parsed", None)

    with metadata.credential_status_snapshot():
        for _ in range(20):
            registry.company_of("openai")
            assert config_read.read_providers_config()["acme"] == {"source": "custom"}
        path.write_text(json.dumps({"providers": {"acme": {"source": "custom", "local": True}}}),
                        encoding="utf-8")
        assert config_read.read_providers_config()["acme"]["local"] is True
    assert len(settled) == 1
    assert len(resolved) == 1

    registry.company_of("openai")
    config_read.read_providers_config()
    assert len(settled) == 2 and len(resolved) == 2


def test_snapshot_skips_key_resolution_only_for_providers_without_any_credential(monkeypatch):
    from openprogram.models.auth import credential_provider, env_api_keys
    pools = [SimpleNamespace(provider_id="deepseek", credentials=[object()])]
    monkeypatch.setattr(credential_provider, "get_credential_provider",
                        lambda: SimpleNamespace(store=SimpleNamespace(list_pools=lambda: pools)))
    monkeypatch.setattr(env_api_keys, "env_vars_for",
                        lambda pid: {"groq": ["GROQ_API_KEY"], "fireworks-ai": ["FIREWORKS_API_KEY"]}.get(pid, []))
    resolved = []
    monkeypatch.setattr(env_api_keys, "is_configured", lambda pid: resolved.append(pid) or True)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-test")

    with metadata.credential_status_snapshot():
        assert metadata.is_configured("deepseek") is True
        # No stored row and no variable set: nothing can resolve.
        assert metadata.is_configured("groq") is False
        # A catalogue provider's set variable is a store row the snapshot
        # does not list, so it is resolved as before.
        assert metadata.is_configured("fireworks-ai") is True
    assert resolved == ["fireworks-ai"]

    # Outside a snapshot every key-based provider resolves.
    assert metadata.is_configured("groq") is True
    assert resolved == ["fireworks-ai", "groq"]


def test_a_provider_without_a_model_lister_is_searched_for_once(monkeypatch):
    import builtins
    from openprogram.models.listing import fetchers
    monkeypatch.setattr(fetchers, "_no_fetcher", set())
    imports = []
    real_import = builtins.__import__

    def counting_import(name, *args, **kwargs):
        if name.endswith("no_such_vendor.list_models"):
            imports.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", counting_import)
    for _ in range(5):
        assert fetchers._load_fetcher("no-such-vendor") is None
    assert len(imports) == 1
