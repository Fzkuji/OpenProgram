"""CLM-Epoch compaction settings, validation, safe clamping, and budget tuning helpers
(``state/settings.py`` and ``runtime/context/token_accounting/tuning.py``)."""
from __future__ import annotations

import math

import pytest

from openprogram.runtime.context.token_accounting import tuning
from openprogram.state import settings

CLM_KEYS = (
    "context.compaction_mode",
    "context.clm_soft_warn_ratio",
    "context.clm_soft_commit_ratio",
    "context.clm_max_working_state_tokens",
    "context.clm_max_pinned_tokens",
    "context.clm_min_saved_tokens",
    "context.clm_max_index_epochs",
    "context.clm_rollup_batch_size",
)


@pytest.fixture
def stored_config(monkeypatch):
    cfg: dict = {}

    def read_config() -> dict:
        return cfg

    def update_config(mutator) -> None:
        mutator(cfg)

    monkeypatch.setattr(settings.user_config, "read_config", read_config)
    monkeypatch.setattr(settings.user_config, "update_config", update_config)
    return cfg


def test_clm_settings_registered_live_with_defaults_and_bilingual_metadata(stored_config):
    rows = {row["key"]: row for row in settings.get_settings(key_prefix="context.")}
    for key in CLM_KEYS:
        assert key in rows, f"missing setting {key}"
        row = rows[key]
        assert row["apply"] == settings.APPLY_LIVE
        assert row["group"] == "Models"
        assert row["help"] and row["label_zh"] and row["help_zh"]

    assert rows["context.compaction_mode"]["value"] == "clm_epoch"
    assert rows["context.compaction_mode"]["choices"] == ["clm_epoch", "classic", "clm_immediate"]
    assert set(rows["context.compaction_mode"]["choice_labels"]) == {"clm_epoch", "classic", "clm_immediate"}

    snap = settings.clm_compaction_settings()
    assert snap == settings.CLMCompactionSettings(
        compaction_mode="clm_epoch",
        clm_soft_warn_ratio=0.65,
        clm_soft_commit_ratio=0.85,
        clm_max_working_state_tokens=8_000,
        clm_max_pinned_tokens=12_000,
        clm_min_saved_tokens=2_048,
        clm_max_index_epochs=16,
        clm_rollup_batch_size=8,
    )


def test_compaction_mode_accepts_all_modes_and_legacy_hybrid_alias(stored_config):
    for mode in ("classic", "clm_immediate", "clm_epoch"):
        res = settings.set_setting("context.compaction_mode", mode)
        assert res == {"applied": "live", "value": mode}
        assert settings.setting_value("context.compaction_mode") == mode

    # Legacy alias from #5 normalizes cleanly to "clm_epoch".
    res = settings.set_setting("context.compaction_mode", "hybrid_clm")
    assert res == {"applied": "live", "value": "clm_epoch"}
    assert settings.setting_value("context.compaction_mode") == "clm_epoch"

    # Hand-edited legacy alias in config.json also reads as "clm_epoch".
    stored_config["context"]["compaction_mode"] = "hybrid_clm"
    assert settings.setting_value("context.compaction_mode") == "clm_epoch"
    assert settings.clm_compaction_settings().compaction_mode == "clm_epoch"

    # Unknown mode is rejected without overwriting stored config.
    bad = settings.set_setting("context.compaction_mode", "unknown_mode")
    assert "error" in bad
    assert settings.setting_value("context.compaction_mode") == "clm_epoch"


def test_clm_ratio_settings_validate_range_types_and_ordering(stored_config):
    # Valid float and decimal-string updates succeed.
    assert settings.set_setting("context.clm_soft_warn_ratio", "0.60") == {"applied": "live", "value": 0.6}
    assert settings.setting_value("context.clm_soft_warn_ratio") == 0.6
    assert settings.set_setting("context.clm_soft_commit_ratio", 0.90) == {"applied": "live", "value": 0.9}
    assert settings.setting_value("context.clm_soft_commit_ratio") == 0.9

    # Reject out-of-range, booleans, non-finite, empty, and non-numeric inputs.
    for invalid in (0.10, 0.95, True, False, "abc", "", float("nan"), float("inf")):
        assert "error" in settings.set_setting("context.clm_soft_warn_ratio", invalid)
    for invalid in (0.40, 0.99, True, "bad", float("nan")):
        assert "error" in settings.set_setting("context.clm_soft_commit_ratio", invalid)

    # Cross-field ordering: warn must stay strictly below commit.
    assert "error" in settings.set_setting("context.clm_soft_warn_ratio", 0.90)
    assert "error" in settings.set_setting("context.clm_soft_commit_ratio", 0.60)
    assert "error" in settings.set_setting("context.clm_soft_commit_ratio", 0.55)
    assert settings.setting_value("context.clm_soft_warn_ratio") == 0.6
    assert settings.setting_value("context.clm_soft_commit_ratio") == 0.9


def test_clm_integer_settings_validate_bounds_and_cross_field_rollup(stored_config):
    assert settings.set_setting("context.clm_max_working_state_tokens", "12000") == {"applied": "live", "value": 12_000}
    assert settings.set_setting("context.clm_max_pinned_tokens", 0) == {"applied": "live", "value": 0}
    assert settings.set_setting("context.clm_min_saved_tokens", 4096) == {"applied": "live", "value": 4_096}
    assert settings.set_setting("context.clm_max_index_epochs", 24) == {"applied": "live", "value": 24}
    assert settings.set_setting("context.clm_rollup_batch_size", 12) == {"applied": "live", "value": 12}

    assert "error" in settings.set_setting("context.clm_max_working_state_tokens", 999)
    assert "error" in settings.set_setting("context.clm_max_working_state_tokens", 100_000)
    assert "error" in settings.set_setting("context.clm_max_pinned_tokens", -1)
    assert "error" in settings.set_setting("context.clm_min_saved_tokens", 100)
    assert "error" in settings.set_setting("context.clm_max_index_epochs", 2)
    assert "error" in settings.set_setting("context.clm_rollup_batch_size", 1)
    assert "error" in settings.set_setting("context.clm_rollup_batch_size", True)

    # Rollup batch size cannot exceed max index epochs.
    assert "error" in settings.set_setting("context.clm_rollup_batch_size", 25)
    assert "error" in settings.set_setting("context.clm_max_index_epochs", 10)
    assert settings.setting_value("context.clm_max_index_epochs") == 24
    assert settings.setting_value("context.clm_rollup_batch_size") == 12


def test_clm_legacy_config_keys_and_safe_clamping(stored_config):
    # Legacy keys from #5 are honored when canonical keys are absent.
    stored_config["context"] = {
        "clm_soft_nudge_percent": 70,
        "lcm_max_index_epochs": 20,
    }
    assert settings.setting_value("context.clm_soft_warn_ratio") == 0.7
    assert settings.setting_value("context.clm_max_index_epochs") == 20

    # Hand-edited inverted ratios & oversized batch size are safely clamped.
    stored_config["context"] = {
        "compaction_mode": "invalid",
        "clm_soft_warn_ratio": 0.90,
        "clm_soft_commit_ratio": 0.55,
        "clm_max_index_epochs": 6,
        "clm_rollup_batch_size": 16,
    }
    snap = settings.clm_compaction_settings()
    assert snap.compaction_mode == "clm_epoch"
    assert snap.clm_soft_warn_ratio < snap.clm_soft_commit_ratio
    assert math.isclose(snap.clm_soft_commit_ratio - snap.clm_soft_warn_ratio, 0.05, abs_tol=1e-4)
    assert snap.clm_rollup_batch_size <= snap.clm_max_index_epochs == 6

    # Explicit overrides also clamp safely into valid ranges.
    overridden = settings.clm_compaction_settings(
        overrides={
            "compaction_mode": "hybrid_clm",
            "clm_soft_warn_ratio": 0.99,
            "clm_soft_commit_ratio": 0.99,
            "clm_max_working_state_tokens": 999_999,
            "clm_max_pinned_tokens": -50,
            "clm_min_saved_tokens": 1,
            "clm_max_index_epochs": 4,
            "clm_rollup_batch_size": 32,
        }
    )
    assert overridden.compaction_mode == "clm_epoch"
    assert overridden.clm_soft_commit_ratio == settings.CLM_SOFT_COMMIT_RATIO_MAX
    assert overridden.clm_soft_warn_ratio <= settings.CLM_SOFT_WARN_RATIO_MAX
    assert overridden.clm_soft_warn_ratio < overridden.clm_soft_commit_ratio
    assert overridden.clm_max_working_state_tokens == settings.CLM_MAX_WORKING_STATE_TOKENS_MAX
    assert overridden.clm_max_pinned_tokens == settings.CLM_MAX_PINNED_TOKENS_MIN
    assert overridden.clm_min_saved_tokens == settings.CLM_MIN_SAVED_TOKENS_MIN
    assert overridden.clm_max_index_epochs == 4
    assert overridden.clm_rollup_batch_size == 4


def test_budget_thresholds_and_occupancy_bands_for_standard_and_million_windows(stored_config):
    # 1M window: 80% = 800K, capped by default 400K auto_compact_token_limit.
    assert tuning.hard_compact_tokens(1_000_000) == 400_000
    assert tuning.soft_warn_tokens(1_000_000) == 260_000
    assert tuning.soft_commit_tokens(1_000_000) == 340_000

    assert tuning.occupancy_band(0, 1_000_000) == "normal"
    assert tuning.occupancy_band(259_999, 1_000_000) == "normal"
    assert tuning.occupancy_band(260_000, 1_000_000) == "soft_warn"
    assert tuning.occupancy_band(339_999, 1_000_000) == "soft_warn"
    assert tuning.occupancy_band(340_000, 1_000_000) == "soft_commit"
    assert tuning.occupancy_band(399_999, 1_000_000) == "soft_commit"
    assert tuning.occupancy_band(400_000, 1_000_000) == "hard_compact"

    # 200K window: 80% = 160K < 400K cap.
    assert tuning.hard_compact_tokens(200_000) == 160_000
    assert tuning.soft_warn_tokens(200_000) == 104_000
    assert tuning.soft_commit_tokens(200_000) == 136_000

    # Prompt-only mode subtracts output reserve (16,384 on 200K window).
    prompt_hard = tuning.hard_compact_tokens(200_000, include_output_reserve=False)
    assert prompt_hard == 160_000 - 16_384
    assert tuning.soft_warn_tokens(200_000, include_output_reserve=False) == int(prompt_hard * 0.65)
    assert tuning.soft_commit_tokens(200_000, include_output_reserve=False) == int(prompt_hard * 0.85)
    assert tuning.occupancy_band(prompt_hard, 200_000, include_output_reserve=False) == "hard_compact"

    # Non-positive windows degrade safely.
    assert tuning.hard_compact_tokens(0) == 0
    assert tuning.soft_warn_tokens(0) == 0
    assert tuning.soft_commit_tokens(0) == 0
    assert tuning.occupancy_band(50_000, 0) == "normal"


def test_budget_thresholds_follow_live_settings_and_constructor_overrides(stored_config):
    settings.set_setting("context.clm_soft_warn_ratio", 0.50)
    settings.set_setting("context.clm_soft_commit_ratio", 0.75)

    assert tuning.soft_warn_tokens(200_000) == 80_000
    assert tuning.soft_commit_tokens(200_000) == 120_000
    assert tuning.occupancy_band(80_000, 200_000) == "soft_warn"
    assert tuning.occupancy_band(120_000, 200_000) == "soft_commit"

    # Explicit auto_compact_pct override ignores default 400K token cap (matching engine.py).
    assert tuning.hard_compact_tokens(1_000_000, auto_compact_pct=0.80) == 800_000
    assert tuning.soft_warn_tokens(1_000_000, auto_compact_pct=0.80) == 400_000
    assert tuning.hard_compact_tokens(1_000_000, auto_compact_pct=0.80, token_limit=500_000) == 500_000


def test_intra_turn_safety_margin_and_budget_snapshot(stored_config):
    # Base floor margin is 10% of hard limit (40,000 on 400,000 hard limit).
    assert tuning.intra_turn_safety_margin(1_000_000) == 40_000
    assert tuning.intra_turn_urgent(359_000, 1_000_000) is False
    assert tuning.intra_turn_urgent(360_000, 1_000_000) is True

    # Recent large tool-output burst (2x max of last 3 steps) widens the safety margin.
    # Older huge step outside last-3 window is ignored.
    margin = tuning.intra_turn_safety_margin(1_000_000, recent_step_tokens=[150_000, 10_000, 35_000, 12_000])
    assert margin == 70_000  # 2 * 35_000 > 40_000
    assert tuning.intra_turn_urgent(330_000, 1_000_000, recent_step_tokens=[10_000, 35_000, 12_000]) is True
    assert tuning.intra_turn_urgent(329_999, 1_000_000, recent_step_tokens=[10_000, 35_000, 12_000]) is False

    snap = tuning.clm_budget_snapshot(345_000, 1_000_000, recent_step_tokens=[30_000, 20_000])
    assert snap.band == "soft_commit"
    assert snap.soft_warn == 260_000
    assert snap.soft_commit == 340_000
    assert snap.hard_compact == 400_000
    assert snap.headroom_to_hard == 55_000
    assert snap.safety_margin == 60_000
    assert snap.urgent is True
    assert snap.occupancy_ratio == round(345_000 / 400_000, 4)

    # Safety margin is capped at 50% of hard_limit (80K on 200K window / 160K hard limit),
    # and intra_turn_urgent agrees with clm_budget_snapshot.urgent at 0 and <50% occupancy.
    assert tuning.intra_turn_safety_margin(200_000, recent_step_tokens=[200_000]) == 80_000
    for tokens, expected_urgent in ((0, False), (1_000, False), (79_999, False), (80_000, True)):
        snap_small = tuning.clm_budget_snapshot(tokens, 200_000, recent_step_tokens=[200_000])
        assert snap_small.safety_margin == 80_000
        assert snap_small.urgent is expected_urgent
        assert tuning.intra_turn_urgent(tokens, 200_000, recent_step_tokens=[200_000]) is expected_urgent


def test_observe_clm_compactions_separates_self_commits_harness_and_unexpected():
    rows = [
        {"session_id": "s1", "input_tokens": 20_000, "cache_read_tokens": 240_000, "cache_write_tokens": 0,
         "expected": None, "break_cause": None},
        # CLM self-commit saved 230,000 tokens
        {"session_id": "s1", "input_tokens": 30_000, "cache_read_tokens": 0, "cache_write_tokens": 0,
         "expected": "clm_epoch_commit", "break_cause": "history:clm_epoch"},
        # Accidental mid-epoch tool break
        {"session_id": "s1", "input_tokens": 45_000, "cache_read_tokens": 0, "cache_write_tokens": 0,
         "expected": None, "break_cause": "tools:web_fetch"},
        # TTL expiry is not counted as an unexpected client prefix break
        {"session_id": "s1", "input_tokens": 50_000, "cache_read_tokens": 0, "cache_write_tokens": 0,
         "expected": None, "break_cause": "ttl"},
        # Session 2: harness fallback compaction saved 180,000 tokens
        {"session_id": "s2", "input_tokens": 10_000, "cache_read_tokens": 200_000, "cache_write_tokens": 0,
         "expected": None, "break_cause": None},
        {"session_id": "s2", "input_tokens": 30_000, "cache_read_tokens": 0, "cache_write_tokens": 0,
         "expected": "compaction", "break_cause": "history:user"},
    ]
    stats = tuning.observe_clm_compactions(rows)
    assert stats == tuning.CLMCompactionStats(
        clm_epoch_commits=1,
        harness_compactions=1,
        self_commit_share=0.5,
        tokens_saved_clm=230_000,
        tokens_saved_harness=180_000,
        unexpected_breaks=1,
    )


def test_tune_populates_clm_compaction_stats_from_usage_ledger(stored_config, tmp_path):
    from openprogram.models.usage.event import UsageEvent
    from openprogram.models.usage.ledger import UsageLedger

    ledger = UsageLedger(tmp_path / "usage.db")
    try:
        ledger.append_many([
            UsageEvent(
                ts=1_000.0, session_id="s1", agent_id="main", call_kind="chat",
                provider="openai", api="openai-responses", model_id="gpt-6.1-terra",
                input_tokens=10_000, cache_read_tokens=240_000, output_tokens=200,
            ),
            # Interleaved verification, exec, and subagent calls on s1 must not overwrite chat lane.
            UsageEvent(
                ts=1_004.0, session_id="s1", agent_id="main", call_kind="chat",
                call_label="goal_verification",
                provider="openai", api="openai-responses", model_id="gpt-6.1-terra",
                input_tokens=3_000, cache_read_tokens=0, output_tokens=100,
            ),
            UsageEvent(
                ts=1_006.0, session_id="s1", agent_id="main", call_kind="exec",
                provider="openai", api="openai-responses", model_id="gpt-6.1-terra",
                input_tokens=2_500, cache_read_tokens=0, output_tokens=80,
            ),
            UsageEvent(
                ts=1_008.0, session_id="s1", agent_id="helper", call_kind="subagent",
                provider="openai", api="openai-responses", model_id="gpt-6.1-terra",
                input_tokens=4_000, cache_read_tokens=0, output_tokens=90,
            ),
            UsageEvent(
                ts=1_010.0, session_id="s1", agent_id="main", call_kind="chat",
                provider="openai", api="openai-responses", model_id="gpt-6.1-terra",
                input_tokens=25_000, cache_read_tokens=0, output_tokens=300,
                break_cause="history:clm_epoch", expected="clm_epoch_commit",
            ),
            UsageEvent(
                ts=1_020.0, session_id="s2", call_kind="chat",
                provider="openai", api="openai-responses", model_id="gpt-6.1-terra",
                input_tokens=15_000, cache_read_tokens=185_000, output_tokens=200,
            ),
            UsageEvent(
                ts=1_030.0, session_id="s2", call_kind="chat",
                provider="openai", api="openai-responses", model_id="gpt-6.1-terra",
                input_tokens=40_000, cache_read_tokens=0, output_tokens=300,
                break_cause="history:user", expected="compaction",
            ),
        ])
        result = tuning.tune(days=1, ledger=ledger, now=2_000.0, window_of=lambda _m: 1_000_000)
    finally:
        ledger.close()

    assert result.clm == tuning.CLMCompactionStats(
        clm_epoch_commits=1,
        harness_compactions=1,
        self_commit_share=0.5,
        tokens_saved_clm=225_000,
        tokens_saved_harness=160_000,
        unexpected_breaks=0,
    )
    assert result.to_dict()["clm"]["clm_epoch_commits"] == 1
