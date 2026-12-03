"""The status of each connected provider: health, quota, 30-day spend and keys."""
from __future__ import annotations

import pytest

from openprogram.models.listing import provider_status
from openprogram.models.usage import quota
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger
from openprogram.models.usage.quota import QuotaLimit, QuotaReport

DAY = 86400
NOW = 1_800_000_000.0


def _key(status: str = "ready", *, active: bool = True, cooldown: float | None = None,
         cred: str = "cred-1") -> dict:
    return {"account": "default", "credential_id": cred, "kind": "api_key", "status": status,
            "active": active, "cooldown_until": cooldown, "last_error": "HTTP 429" if cooldown else None,
            "last_used_at": NOW - 60, "use_count": 3}


@pytest.mark.parametrize("status, state", [
    ("ready", "ready"), ("cooling", "ready"), ("needs_login", "signed_out"),
    ("quota", "no_credit"), ("invalid_key", "invalid_key"), ("unknown", "unknown"),
])
def test_health_maps_the_credential_status(status, state):
    assert provider_status.health_of([_key(status)], [], NOW)["state"] == state


def test_a_cooling_key_reads_rate_limited_until_its_cooldown_ends():
    health = provider_status.health_of([_key("ready", cooldown=NOW + 120)], [], NOW)
    assert health == {"state": "rate_limited", "until": NOW + 120, "detail": "HTTP 429"}


def test_a_throttled_key_reads_ready_once_its_cooldown_has_passed():
    cooling = provider_status.health_of([_key("cooling", cooldown=NOW + 120)], [], NOW)
    assert cooling["state"] == "rate_limited" and cooling["until"] == NOW + 120
    expired = provider_status.health_of([_key("cooling", cooldown=NOW - 37 * 3600)], [], NOW)
    assert expired == {"state": "ready", "until": None, "detail": None}
    assert provider_status.health_of([_key("cooling")], [], NOW)["state"] == "ready"


def _read(status: int | None, at: float, error: str | None = None) -> dict:
    return {"provider": "deepseek", "account": "cred-1", "read_at": at, "status": status, "error": error}


def test_the_newest_evidence_about_a_key_decides_its_health():
    blocked = {**_key("quota"), "last_error": "HTTP 402", "status_at": NOW - 600}
    refused = _read(401, NOW - 30, "HTTP 401")
    # A 401 read after the 402 stop: the key is invalid, not out of credit.
    assert provider_status.health_of([blocked], [], NOW, {"cred-1": refused}) == {
        "state": "invalid_key", "until": None, "detail": "quota endpoint answered 401"}
    # At the same moment the 401 still outranks the stop; a 402 written later wins.
    assert provider_status.health_of([{**blocked, "status_at": NOW - 30}], [], NOW,
                                     {"cred-1": refused})["state"] == "invalid_key"
    assert provider_status.health_of([{**blocked, "status_at": NOW - 10}], [], NOW,
                                     {"cred-1": refused})["state"] == "no_credit"
    # A read that answered after the stop overrules it; its balance then decides.
    answered = {"cred-1": _read(200, NOW - 30)}
    assert provider_status.health_of([blocked], [], NOW, answered)["state"] == "ready"
    empty = QuotaLimit(limit_key="balance", label="Balance", unit="usd", source="endpoint",
                       fetched_at=NOW - 30, limit=None, remaining=0)
    report = QuotaReport("deepseek", "cred-1", [empty])
    assert provider_status.health_of([blocked], [report], NOW, answered)["state"] == "no_credit"
    # A failed read that is not a 401 changes nothing; nor does a throttle outrank a later 401.
    failed = {"cred-1": _read(500, NOW - 30, "HTTP 500")}
    assert provider_status.health_of([blocked], [], NOW, failed)["state"] == "no_credit"
    cooling = {**_key("cooling", cooldown=NOW + 120), "status_at": NOW - 600}
    assert provider_status.health_of([cooling], [], NOW, {"cred-1": refused})["state"] == "invalid_key"
    # A newer 200 read with no error also supersedes a stale invalid_key mark.
    stale_invalid = {**_key("invalid_key"), "status_at": NOW - 600}
    assert provider_status.health_of([stale_invalid], [], NOW, answered)["state"] == "ready"
    assert provider_status.health_of([stale_invalid], [report], NOW, answered)["state"] == "no_credit"


def test_the_best_key_wins():
    keys = [_key("invalid_key", cred="a", active=True), _key("ready", cred="b", active=False)]
    assert provider_status.health_of(keys, [], NOW)["state"] == "ready"
    assert provider_status.health_of([], [], NOW)["state"] == "unknown"


def test_a_spent_quota_overrides_ready():
    spent = QuotaLimit(limit_key="primary", label="5h", unit="percent", source="headers", fetched_at=NOW,
                       used_fraction=1.0, window_minutes=300, resets_at=NOW + 600)
    health = provider_status.health_of([_key()], [QuotaReport("openai-codex", "cred-1", [spent])], NOW)
    assert health == {"state": "rate_limited", "until": NOW + 600, "detail": "5h"}
    empty = QuotaLimit(limit_key="key_limit", label="Key limit", unit="usd", source="endpoint",
                       fetched_at=NOW, limit=5, remaining=0)
    health = provider_status.health_of([_key()], [QuotaReport("openrouter", "cred-1", [empty])], NOW)
    assert health["state"] == "no_credit"


def _rows(ledger: UsageLedger, provider: str, *events) -> list[dict]:
    for offset, inp, out, cached, cost, source in events:
        ledger.append(UsageEvent(ts=NOW - offset * DAY, session_id="s", call_kind="chat", provider=provider,
                                 model_id="m", input_tokens=inp, output_tokens=out, cache_read_tokens=cached,
                                 total_tokens=inp + out, cost_total=cost, cost_source=source))
    return [row for row in ledger.provider_days(since=NOW - 30 * DAY) if row["provider"] == provider]


def test_spend_counts_cached_tokens_and_the_cache_share(tmp_path):
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    # DeepSeek-shaped rows written before the recorder fix: total = input + output only.
    rows = _rows(ledger, "deepseek", (1, 700, 1000, 73000, 0.01, "model_catalog"),
                 (2, 300, 500, 27000, 0.02, "unknown"), (40, 1, 1, 1, 9.0, "model_catalog"))
    spend = provider_status.spend_of("deepseek", rows, NOW)
    assert spend["total_tokens"] == 700 + 1000 + 73000 + 300 + 500 + 27000
    assert spend["cache_read_tokens"] <= spend["total_tokens"]
    assert spend["cache_share"] == pytest.approx(100000 / 101000, abs=1e-4)
    assert spend["cost_usd"] == pytest.approx(0.03) and spend["unpriced_calls"] == 1
    assert len(spend["series"]) == 30 and sum(day["calls"] for day in spend["series"]) == 2
    ledger.close()


def test_a_subscription_reads_as_included(tmp_path):
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    rows = _rows(ledger, "openai-codex", (0, 1000, 100, 9000, 1.25, "model_catalog"))
    spend = provider_status.spend_of("openai-codex", rows, NOW)
    assert spend["included"] is True and spend["cost_usd"] is None
    assert spend["list_price_usd"] == pytest.approx(1.25)
    ledger.close()


def test_build_status_puts_it_together(tmp_path, monkeypatch):
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    _rows(ledger, "openrouter", (0, 100, 10, 0, 0.5, "model_catalog"))
    store = quota.QuotaStore(ledger)
    monkeypatch.setattr(provider_status, "default_store", store)
    store.observe("openrouter", "cred-1", [QuotaLimit(
        limit_key="key_limit", label="Key limit", unit="usd", source="endpoint", fetched_at=NOW,
        limit=20, remaining=18.42)], force_write=True)
    store.observe("openrouter", "removed-key", [QuotaLimit(
        limit_key="key_limit", label="Key limit", unit="usd", source="endpoint", fetched_at=NOW,
        limit=1, remaining=0)], force_write=True)
    monkeypatch.setattr(provider_status, "keys_of", lambda provider: [_key()])
    payload = provider_status.build_status(
        providers=[{"id": "openrouter", "label": "OpenRouter", "enabled": True},
                   {"id": "mistral", "label": "Mistral", "enabled": True}],
        ledger=ledger, now=NOW,
    )
    openrouter, mistral = payload["providers"]
    assert openrouter["billing"] == "api_key" and openrouter["health"]["state"] == "ready"
    assert openrouter["quota"]["kind"] == "balance" and openrouter["quota"]["account"] == "cred-1"
    assert openrouter["quota"]["limits"][0]["remaining"] == 18.42
    assert openrouter["spend"]["cost_usd"] == pytest.approx(0.5)
    assert openrouter["default_model"] == "m"
    assert (openrouter["family"], openrouter["family_label"], openrouter["way_label"]) == ("openrouter", "OpenRouter", None)
    assert mistral["quota"] == {"kind": "none", "account": None, "fetched_at": None, "stale": False, "limits": [],
                                "read_error": None, "read_at": None}
    assert payload["stale_after_s"] == quota.STALE_AFTER_S
    ledger.close()


def test_each_key_carries_its_own_health_quota_and_spend(tmp_path, monkeypatch):
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    for cred, cost in (("cred-1", 0.5), ("cred-1", 0.25), ("cred-2", 1.0), (None, 9.0)):
        ledger.append(UsageEvent(ts=NOW - DAY, session_id="s", call_kind="chat", provider="openrouter",
                                 model_id="m", input_tokens=10, output_tokens=1, total_tokens=11,
                                 cost_total=cost, cost_source="model_catalog", credential_id=cred))
    ledger.append(UsageEvent(ts=NOW - 40 * DAY, session_id="s", call_kind="chat", provider="openrouter",
                             model_id="m", input_tokens=1, output_tokens=1, total_tokens=2,
                             cost_total=5.0, cost_source="model_catalog", credential_id="cred-2"))
    assert ledger.credential_costs(since=NOW - 30 * DAY) == {
        "openrouter": {"cred-1": pytest.approx(0.75), "cred-2": pytest.approx(1.0)}}
    store = quota.QuotaStore(ledger)
    monkeypatch.setattr(provider_status, "default_store", store)
    store.observe("openrouter", "cred-1", [QuotaLimit(
        limit_key="key_limit", label="Key limit", unit="usd", source="endpoint", fetched_at=NOW,
        limit=20, remaining=0)], force_write=True)
    store.observe("openrouter", "cred-2", [QuotaLimit(
        limit_key="key_limit", label="Key limit", unit="usd", source="endpoint", fetched_at=NOW,
        limit=20, remaining=12)], force_write=True)
    monkeypatch.setattr(provider_status, "keys_of", lambda provider: [
        _key(cred="cred-1"), _key(cred="cred-2", active=False, cooldown=NOW + 60)])
    payload = provider_status.build_status(
        providers=[{"id": "openrouter", "label": "OpenRouter", "enabled": True}], ledger=ledger, now=NOW)
    first, second = payload["providers"][0]["keys"]
    # The spent key is out of credit, its quota is its own, its spend counts only its calls.
    assert first["health"]["state"] == "no_credit"
    assert first["quota"]["account"] == "cred-1" and first["quota"]["limits"][0]["remaining"] == 0
    assert first["spend_usd"] == pytest.approx(0.75) and first["plan"] is None
    # The other is throttled on its own and shows its own limit.
    assert second["health"] == {"state": "rate_limited", "until": NOW + 60, "detail": "HTTP 429"}
    assert second["quota"]["limits"][0]["remaining"] == 12
    assert second["spend_usd"] == pytest.approx(1.0)
    ledger.close()


def test_a_provider_names_its_company_and_its_way_from_the_one_table():
    assert provider_status.family_of("perplexity-agent", "Perplexity Agent") == {
        "family": "perplexity", "family_label": "Perplexity",
        "way_label": {"title": "Agent API · pay as you go", "title_zh": "Agent API · 按量付费",
                      "short": "Agent", "short_zh": "Agent"},
    }
    assert provider_status.family_of("openrouter", "OpenRouter") == {
        "family": "openrouter", "family_label": "OpenRouter", "way_label": None}


def test_a_companys_ways_are_listed_together_where_its_first_one_was():
    rows = [{"id": pid, **provider_status.family_of(pid, pid)}
            for pid in ("openai", "deepseek", "opencode-go", "openai-codex", "opencode")]
    assert [r["id"] for r in provider_status.by_company(rows)] == [  # type: ignore[arg-type]
        "openai-codex", "openai", "deepseek", "opencode", "opencode-go"]


def test_recorded_totals_include_cached_tokens():
    from types import SimpleNamespace

    from openprogram.models.usage.recorder import build_message_event

    model = SimpleNamespace(provider="deepseek", api="openai-completions", id="deepseek-flash", cost=None)
    usage = SimpleNamespace(input=707, output=1095, cache_read=73472, cache_write=0, total_tokens=75274,
                            tokens_reported=True, provider_cost_usd=None, first_token_ms=None, first_text_ms=None)
    event = build_message_event(model, SimpleNamespace(usage=usage))
    assert event.total_tokens == 707 + 1095 + 73472
    assert event.cache_read_tokens <= event.total_tokens


def test_a_provider_connected_by_key_takes_keys_and_a_sign_in_one_does_not():
    from openprogram.models.listing.provider_status import takes_keys
    assert takes_keys("deepseek") is True
    assert takes_keys("openai-codex") is False


def test_a_card_with_no_model_picked_names_the_first_model_on(monkeypatch):
    from types import SimpleNamespace

    from openprogram.models.providers.catalog import enabled_models
    from openprogram.models.listing.provider_status import first_enabled_model
    monkeypatch.setattr(enabled_models, "ENABLED_MODELS", {
        "deepseek/deepseek-chat": SimpleNamespace(id="deepseek-chat", provider="deepseek"),
        "openai/gpt-x": SimpleNamespace(id="gpt-x", provider="openai")})
    assert first_enabled_model("openai") == "gpt-x"
    assert first_enabled_model("groq") is None


def test_each_key_says_how_the_web_names_it(tmp_path, monkeypatch):
    from openprogram.models.auth import Credential, CredentialData
    from openprogram.models.auth.store import AuthStore, set_store_for_testing
    from openprogram.models.listing.provider_status import keys_of

    store = AuthStore(root=tmp_path / "state")
    set_store_for_testing(store)
    try:
        store.add_credential(Credential(provider_id="openai-codex", kind="oauth", identity={"email": "a@example.com"},
                                        payload=CredentialData(kind="oauth", auth_value="A", data={})))
        (row,) = keys_of("openai-codex")
        assert (row["label"], row["email"], row["key_tail"], row["env_var"], row["signin_name"]) == \
            ("", "a@example.com", "", None, "ChatGPT")
    finally:
        set_store_for_testing(None)


def test_missing_import_file_reports_no_file_and_signed_out(tmp_path):
    from openprogram.models.auth import Credential, CredentialData
    from openprogram.models.auth.store import AuthStore, set_store_for_testing
    from openprogram.models.listing.provider_status import fix_for, health_of, keys_of

    store = AuthStore(root=tmp_path / "state")
    set_store_for_testing(store)
    try:
        missing = tmp_path / "missing" / "oauth_creds.json"
        store.add_credential(Credential(
            provider_id="gemini-subscription",
            kind="import",
            source="import",
            read_only=True,
            payload=CredentialData(kind="import", data={"store_path": str(missing)}),
        ))
        keys = keys_of("gemini-subscription")
        assert len(keys) == 1
        assert keys[0]["status"] == "no_file"
        assert health_of(keys, [], NOW)["state"] == "signed_out"
        assert fix_for("gemini-subscription", "signed_out") == {"action": "sign_in", "url": None}
    finally:
        set_store_for_testing(None)
