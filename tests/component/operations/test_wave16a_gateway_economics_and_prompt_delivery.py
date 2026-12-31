"""The spend limit of one workspace, and a cooldown that two Workers share."""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.models.providers.streaming.budget import SpendCircuitBreaker
from openprogram.models.providers.streaming.routing import (
    AdaptiveModelRouter,
    ModelRouteCandidate,
    reset_adaptive_model_router,
)
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home / ".openprogram"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


@pytest.fixture(autouse=True)
def _clean_wave16a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_adaptive_model_router()
    reset_state_backend_adapter()
    yield
    reset_adaptive_model_router()
    reset_state_backend_adapter()


def test_spend_circuit_breaker_soft_budget_downgrade_warn_and_block():
    breaker = SpendCircuitBreaker(
        tenant_cap_usd=10.0,
        soft_budget_ratio=0.80,
        downgrade_model_map={"gpt-5": "gpt-5-mini"},
    )
    breaker.record_spend(5.0, tenant_id="ws-1", session_id="s-1")
    act_allow = breaker.evaluate_budget_action(tenant_id="ws-1", session_id="s-1", model="gpt-5")
    assert act_allow["action"] == "allow"
    assert act_allow["target_model"] == "gpt-5"

    # Cross 80% soft threshold -> downgrade when model in downgrade map, warn otherwise
    breaker.record_spend(3.5, tenant_id="ws-1", session_id="s-1")
    act_down = breaker.evaluate_budget_action(tenant_id="ws-1", session_id="s-1", model="gpt-5")
    assert act_down["action"] == "downgrade"
    assert act_down["original_model"] == "gpt-5"
    assert act_down["target_model"] == "gpt-5-mini"
    assert act_down["ratio"] == pytest.approx(0.85)

    act_warn = breaker.evaluate_budget_action(tenant_id="ws-1", session_id="s-1", model="claude-sonnet")
    assert act_warn["action"] == "warn"
    assert act_warn["target_model"] == "claude-sonnet"

    # Cross 100% hard threshold -> block
    breaker.record_spend(1.5, tenant_id="ws-1", session_id="s-1")
    act_block = breaker.evaluate_budget_action(tenant_id="ws-1", session_id="s-1", model="gpt-5")
    assert act_block["action"] == "block"


def test_adaptive_router_shared_rate_limits(tmp_path: Path):
    adapter = LocalSQLiteStateAdapter(tmp_path / "router_rl.db")
    try:
        r1 = AdaptiveModelRouter(adapter=adapter)
        r2 = AdaptiveModelRouter(adapter=adapter)

        cand_primary = ModelRouteCandidate(provider="openai", model_id="gpt-5", priority=1)
        cand_backup = ModelRouteCandidate(provider="anthropic", model_id="claude-sonnet", priority=2)

        # r1 records a 429 cooldown for openai/gpt-5; r2 sees it via shared SQLite KV & deprioritizes it
        r1.record_rate_limit("openai", "gpt-5", retry_after_s=30.0)
        rem = r2.rate_limit_remaining_s("openai", "gpt-5")
        assert rem > 15.0
        ranked = r2.rank_candidates([cand_primary, cand_backup])
        assert ranked[0].provider == "anthropic"
    finally:
        adapter.close()
