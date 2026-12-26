"""Disk-cache fallback for the models.dev catalogue (offline worker)."""

import json

import pytest

from openprogram.models.providers.catalog.sources import models_dev


@pytest.fixture(autouse=True)
def _keep_mem_cache(monkeypatch):
    """These tests empty the in-memory catalogue; the next test gets it back,
    or its first catalogue read would start a background refresh."""
    monkeypatch.delenv("OPENPROGRAM_NO_CATALOGUE_FETCH")  # the client is a stand-in here
    saved = dict(models_dev._cache)
    yield
    models_dev._cache.clear()
    models_dev._cache.update(saved)


def _reset_mem_cache():
    models_dev._cache.update({
        "data": None,
        "fetched_at": 0.0,
        "last_attempt_at": 0.0,
        "refreshing": False,
    })


def _age(path, seconds):
    import os
    import time

    then = time.time() - seconds
    os.utime(path, (then, then))


def test_a_process_told_not_to_fetch_asks_nobody_and_keeps_its_copy(tmp_path, monkeypatch):
    cache = tmp_path / "models_dev.json"
    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache)
    asked = []
    monkeypatch.setattr(models_dev.safe_http, "safe_client", asked.append)
    monkeypatch.setenv("OPENPROGRAM_NO_CATALOGUE_FETCH", "1")
    _reset_mem_cache()
    assert models_dev._load() == {} and not cache.exists()

    cache.write_text(json.dumps({"openai": {"models": {}}}), encoding="utf-8")
    _age(cache, models_dev._TTL_SECONDS + 60)
    _reset_mem_cache()
    monkeypatch.setattr(models_dev, "_start_background_refresh", lambda: models_dev._refresh_cache())
    assert "openai" in models_dev._load() and "openai" in models_dev._load()
    assert asked == []


def test_a_disk_cache_fetched_within_the_hour_starts_no_refresh(tmp_path, monkeypatch):
    # Each command is a new process with nothing in memory; one that took
    # the disk copy for stale whatever its age downloaded the catalogue
    # again and waited for the download on its way out.
    cache = tmp_path / "cache" / "models_dev.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"openai": {"name": "OpenAI", "models": {"gpt": {}}}}))
    _age(cache, models_dev._TTL_SECONDS - 60)
    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache)
    scheduled = []
    monkeypatch.setattr(models_dev, "_start_background_refresh", lambda: scheduled.append(True))
    _reset_mem_cache()

    assert "openai" in models_dev._load()
    assert "openai" in models_dev._load()
    assert scheduled == []

    _reset_mem_cache()
    _age(cache, models_dev._TTL_SECONDS + 60)
    assert "openai" in models_dev._load()
    assert scheduled == [True]


def test_expired_disk_cache_returns_stale_and_schedules_refresh(
    tmp_path, monkeypatch
):
    cache = tmp_path / "cache" / "models_dev.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"openai": {"name": "OpenAI", "models": {"gpt": {}}}}))
    _age(cache, models_dev._TTL_SECONDS + 1)
    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache)
    request_called = False

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, *_args, **_kwargs):
            nonlocal request_called
            request_called = True
            raise AssertionError("stale load must not make a synchronous request")

    scheduled = []
    monkeypatch.setattr(models_dev.safe_http, "safe_client", lambda *_a, **_k: _Client())
    monkeypatch.setattr(
        models_dev,
        "_start_background_refresh",
        lambda: scheduled.append(models_dev._refresh_cache),
        raising=False,
    )
    _reset_mem_cache()
    try:
        data = models_dev._load()
        assert "openai" in data
        assert request_called is False
        assert len(scheduled) == 1
        attempt_started = models_dev._cache["last_attempt_at"]
        scheduled[0]()
        assert request_called is True
        assert models_dev._cache["data"] == data
        assert models_dev._cache["refreshing"] is False
        assert models_dev._cache["last_attempt_at"] >= attempt_started
    finally:
        _reset_mem_cache()


def test_cold_start_fetches_with_three_second_timeout(tmp_path, monkeypatch):
    cache = tmp_path / "cache" / "models_dev.json"
    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache)
    calls = []

    class _Resp:
        headers = {"content-type": "application/json"}
        content = b'{"openai": {"name": "OpenAI", "models": {}}}'

        def raise_for_status(self):
            pass

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url, **kwargs):
            calls.append((url, kwargs))
            return _Resp()

    monkeypatch.setattr(models_dev.safe_http, "safe_client", lambda *_a, **_k: _Client())
    _reset_mem_cache()
    try:
        data = models_dev._load()
        assert "openai" in data
        assert calls == [(models_dev._CATALOGUE_URL, {"timeout": 3})]
    finally:
        _reset_mem_cache()


def test_successful_fetch_writes_disk_cache(tmp_path, monkeypatch):
    cache = tmp_path / "cache" / "models_dev.json"
    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache)

    class _Resp:
        headers = {"content-type": "application/json"}
        content = b'{"groq": {"name": "Groq", "models": {}}}'

        def raise_for_status(self):
            pass

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, *_args, **_kwargs):
            return _Resp()

    def fixed(consumer):
        assert consumer == "webui.model_listing.fixed"
        return _Client()

    monkeypatch.setattr(models_dev.safe_http, "safe_client", fixed)
    _reset_mem_cache()
    try:
        data = models_dev._load()
        assert "groq" in data
        assert cache.read_bytes() == _Resp.content
    finally:
        _reset_mem_cache()


def test_a_catalogue_cut_short_gives_nothing_of_it(tmp_path, monkeypatch, caplog):
    cache = tmp_path / "models_dev.json"
    cache.write_text('{"openai": {"name": "OpenAI", "models": {}}, "groq": {"name"', encoding="utf-8")
    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache)
    assert models_dev._read_disk_cache() == {}
    assert [record.source for record in caplog.records] == ["models_dev_cache"]


def test_structured_output_tri_state_survives_disk_model_and_web_listing(
    tmp_path, monkeypatch
):
    from openprogram.models.providers.catalog.enabled_models import _build_model_from_row
    import openprogram.models.providers.catalog.enabled_models as enabled_models
    from openprogram.models.providers.catalog.sources import models_dev
    from openprogram.models.providers.settings import storage
    from openprogram.models.listing import listing

    cache = tmp_path / "cache" / "models_dev.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({
        "acme": {
            "name": "Acme",
            "models": {
                "yes": {"structured_output": True},
                "no": {"structured_output": False},
                "unknown": {},
            },
        }
    }))
    _age(cache, models_dev._TTL_SECONDS + 1)
    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache)
    # This test covers disk-to-model projection, not network scheduling.
    # Keep stale refresh queued so no real thread survives fixture teardown.
    scheduled = []
    monkeypatch.setattr(models_dev, "_start_background_refresh", lambda: scheduled.append(True))
    _reset_mem_cache()
    try:
        rows = models_dev.list_models("acme")
        assert scheduled == [True]
        built = {
            mid: _build_model_from_row(
                {"id": mid, "name": mid, "api": "openai-completions", **row},
                "acme",
                {"default": {"base_url": "https://acme.example/v1"}},
            )
            for mid, row in rows.items()
        }
        monkeypatch.setattr(enabled_models, "ENABLED_MODELS", {
            f"acme/{mid}": model for mid, model in built.items()
        })
        monkeypatch.setattr(
            storage,
            "_read_providers_cfg",
            lambda: {"acme": {"enabled": True}},
        )

        listed = {row["id"]: row for row in listing.list_enabled_models()}
        assert [listed[mid]["structured_output"] for mid in ("yes", "no", "unknown")] == [
            True,
            False,
            None,
        ]
    finally:
        _reset_mem_cache()


def test_structured_output_tri_state_survives_real_fetch_persist_reload_and_web(
    tmp_path, monkeypatch
):
    import copy
    import openprogram.models.providers.settings.config_read as config_read
    import openprogram.models.providers.catalog.enabled_models as enabled_models
    from openprogram.state.user import config as user_config
    from openprogram.models.providers.settings import storage
    from openprogram.models.listing import listing, toggle

    cache = tmp_path / "cache" / "models_dev.json"
    store = {
        "acme": {
            "enabled": True,
            "base_url": "https://acme.example/v1",
        }
    }

    class Response:
        headers = {"content-type": "application/json"}
        content = json.dumps({
            "acme": {
                "name": "Acme",
                "models": {
                    "yes": {"structured_output": True},
                    "no": {"structured_output": False},
                    "unknown": {},
                },
            }
        }).encode()

        def raise_for_status(self):
            pass

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, *_args, **_kwargs):
            return Response()

    def save(config):
        store.clear()
        store.update(copy.deepcopy(config["providers"]))

    def update(config_mutator):
        config = {"providers": copy.deepcopy(store)}
        config_mutator(config)
        save(config)
        return config

    monkeypatch.setattr(
        models_dev.safe_http,
        "safe_client",
        lambda consumer: Client(),
    )
    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache)
    monkeypatch.setattr(user_config, "read_config", lambda: {"providers": copy.deepcopy(store)})
    monkeypatch.setattr(user_config, "write_config", save)
    monkeypatch.setattr(user_config, "update_config", update)
    monkeypatch.setattr(config_read, "read_providers_config", lambda: copy.deepcopy(store))
    monkeypatch.setattr(storage, "_read_providers_cfg", lambda: copy.deepcopy(store))
    storage._reset_spec_migration()
    listing._reset_browse_cache()
    _reset_mem_cache()
    enabled_models.reload()
    try:
        assert set(models_dev.list_models("acme")) == {"yes", "no", "unknown"}
        assert json.loads(cache.read_text())["acme"]["models"]["no"][
            "structured_output"
        ] is False

        for model_id in ("yes", "no", "unknown"):
            toggle.toggle_model("acme", model_id, True)

        persisted = {row["id"]: row for row in store["acme"]["models"]}
        assert persisted["yes"]["structured_output"] is True
        assert persisted["no"]["structured_output"] is False
        assert "structured_output" not in persisted["unknown"]

        enabled_models.reload()
        listed = {row["id"]: row for row in listing.list_enabled_models()}
        assert [listed[mid]["structured_output"] for mid in ("yes", "no", "unknown")] == [
            True,
            False,
            None,
        ]
    finally:
        store.clear()
        enabled_models.reload()
        listing._reset_browse_cache()
        _reset_mem_cache()


def test_a_refresh_wanted_while_the_process_starts_waits(monkeypatch):
    import time

    from openprogram.models.providers.catalog.sources import models_dev

    fetched = []
    waited = []

    class Exiting:
        def __init__(self, ends: bool) -> None:
            self.ends = ends

        def wait(self, seconds: float) -> bool:
            waited.append(seconds)
            return self.ends

    monkeypatch.setattr(models_dev, "_refresh_cache", lambda: fetched.append(1))

    # A Worker's start is when it took the profile over: its process may be older.
    monkeypatch.setattr("openprogram.host.worker.lock._claimed_at", time.time())
    monkeypatch.setattr(models_dev, "_process_started", time.time() - 3600)
    monkeypatch.setattr(models_dev, "_exiting", Exiting(True))
    models_dev._refresh_after_start()
    assert fetched == [] and 15 < waited.pop() <= 20
    monkeypatch.setattr("openprogram.host.worker.lock._claimed_at", None)

    # Long after the start: at once.
    monkeypatch.setattr(models_dev, "_process_started", time.time() - 3600)
    monkeypatch.setattr(models_dev, "_exiting", Exiting(False))
    models_dev._refresh_after_start()
    assert (fetched, waited) == ([1], [])

    # While starting: after the quiet time.
    monkeypatch.setattr(models_dev, "_process_started", time.time())
    models_dev._refresh_after_start()
    assert len(fetched) == 2 and 0 < waited[0] <= models_dev._QUIET_START_SECONDS

    # A process that ends first does not fetch.
    monkeypatch.setattr(models_dev, "_exiting", Exiting(True))
    models_dev._refresh_after_start()
    assert len(fetched) == 2


@pytest.mark.parametrize("cache_source", ["cold", "memory", "stale_disk"])
def test_credential_initialization_uses_only_the_local_catalogue(tmp_path, monkeypatch, cache_source):
    from openprogram.models.auth.store import AuthStore

    cache = tmp_path / "models_dev.json"
    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache)
    fetched, scheduled = [], []
    monkeypatch.setattr(models_dev, "_fetch_catalogue", lambda **kw: fetched.append(kw) or {})
    monkeypatch.setattr(models_dev, "_start_background_refresh", lambda: scheduled.append(True))
    _reset_mem_cache()
    source = {"community-example": {"name": "Example", "env": ["EXAMPLE_API_KEY"], "models": {}}}
    if cache_source == "stale_disk":
        cache.write_text(json.dumps(source))
        _age(cache, models_dev._TTL_SECONDS + 1)
    elif cache_source == "memory":
        models_dev._cache["data"] = source
    monkeypatch.setenv("OPENAI_API_KEY", "sk-own-1234")
    monkeypatch.setenv("EXAMPLE_API_KEY", "sk-community-1234")
    store = AuthStore(root=tmp_path / "profile")
    assert fetched == [] and scheduled == []
    assert store.company_keys("openai")[0]["value"] == "sk-own-1234"
    assert bool(store.company_keys("community-example")) == (cache_source != "cold")
    # The first ordinary catalogue read can still refresh as usual.
    models_dev.list_providers()
    assert bool(fetched) == (cache_source == "cold")
    assert bool(scheduled) == (cache_source != "cold")
