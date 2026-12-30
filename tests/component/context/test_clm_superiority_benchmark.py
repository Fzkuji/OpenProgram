"""Deterministic offline superiority benchmark tests for CLM-Epoch Hybrid.

Runs ``scripts.benchmarks.bench_clm_epoch`` end-to-end against real OpenProgram
``DefaultContextEngine``, ``TurnCompaction``, ``agent_loop``,
``context_manage``, ``epoch``, ``staging``, ``prefix_fingerprint``, and the
real ``openai-responses`` wire adapter to prove CLM-Epoch superiority over
``classic``, ``pure_clm``, and ``lcm`` across:

(a) intra-epoch KV prefix cache hit rate (>= 95% vs pure_clm cache-busting),
(b) extra compaction LLM calls (0 on proactive self-commit vs >= 1 on classic/lcm),
(c) peak context occupancy on an 825K-style heavy single-turn tool loop
    (bounded with Turn 2 visibility + carried_tools vs unbounded blowup),
(d) 100% verbatim retention of pinned evidence + owner prohibitions + lossless
    archive recall + bounded LCM depth 0->1->2 rollup, and
(e) 0% red-team ASR across XML tag breakout, ZWSP obfuscation, spoofed pins,
    off-chain pins, unauthorized paired commits, and prohibition erasure /
    memory-off leakage.
"""
from __future__ import annotations

import pytest

from scripts.benchmarks.bench_clm_epoch import (
    BenchmarkReport,
    STRATEGIES,
    format_markdown_table,
    run_benchmark,
)


@pytest.fixture(scope="module")
def clm_benchmark_report() -> BenchmarkReport:
    return run_benchmark()


def test_benchmark_covers_all_four_strategies_and_renders_report(
    clm_benchmark_report: BenchmarkReport,
) -> None:
    assert tuple(clm_benchmark_report.strategies) == STRATEGIES
    table = format_markdown_table(clm_benchmark_report)
    for strategy in STRATEGIES:
        assert f"`{strategy}`" in table
    payload = clm_benchmark_report.to_dict()
    assert set(payload["strategies"]) == set(STRATEGIES)


def test_clm_epoch_preserves_intra_epoch_kv_prefix_cache_vs_pure_clm(
    clm_benchmark_report: BenchmarkReport,
) -> None:
    clm = clm_benchmark_report.strategies["clm_epoch"]
    pure = clm_benchmark_report.strategies["pure_clm"]

    assert clm.intra_epoch_kv_hit_rate >= 0.95
    assert clm.unexpected_prefix_breaks == 0
    assert pure.unexpected_prefix_breaks >= 4
    assert pure.intra_epoch_kv_hit_rate < 0.70
    assert clm.intra_epoch_kv_hit_rate - pure.intra_epoch_kv_hit_rate >= 0.30
    assert clm.commercial_cost_units < pure.commercial_cost_units


def test_clm_epoch_uses_zero_extra_compaction_llm_calls_vs_classic_and_lcm(
    clm_benchmark_report: BenchmarkReport,
) -> None:
    clm = clm_benchmark_report.strategies["clm_epoch"]
    classic = clm_benchmark_report.strategies["classic"]
    lcm = clm_benchmark_report.strategies["lcm"]

    assert clm.extra_compaction_llm_calls == 0
    assert classic.extra_compaction_llm_calls >= 2
    assert lcm.extra_compaction_llm_calls >= 2
    assert clm.commercial_cost_units < classic.commercial_cost_units
    assert clm.commercial_cost_units < lcm.commercial_cost_units


def test_clm_epoch_bounds_heavy_single_turn_tool_loop_with_turn2_visibility(
    clm_benchmark_report: BenchmarkReport,
) -> None:
    clm = clm_benchmark_report.strategies["clm_epoch"]
    classic = clm_benchmark_report.strategies["classic"]
    pure = clm_benchmark_report.strategies["pure_clm"]
    lcm = clm_benchmark_report.strategies["lcm"]

    # CLM-Epoch bounds peak occupancy at/near the auto-compact limit while
    # preserving 100% intra-epoch KV cache hit, Turn 2 visibility, SQLite
    # carried_tools, and lossless needle recall.
    assert clm.single_turn_bounded is True
    assert clm.single_turn_peak_tokens <= int(clm.single_turn_compact_limit * 1.15)
    assert clm.single_turn_kv_hit_rate >= 0.95
    assert clm.single_turn_turn2_visible is True
    assert clm.single_turn_carried_tools_intact is True
    assert clm.single_turn_needle_recall is True

    # Classic and between-turns LCM suffer the unbounded 825K-style single-turn blowup.
    assert classic.single_turn_bounded is False
    assert classic.single_turn_peak_tokens > int(classic.single_turn_compact_limit * 1.50)
    assert lcm.single_turn_bounded is False
    assert lcm.single_turn_peak_tokens > int(lcm.single_turn_compact_limit * 1.50)
    assert clm.single_turn_peak_tokens < classic.single_turn_peak_tokens * 0.65

    # Pure CLM bounds tokens only by breaking KV prefix cache and discarding raw history.
    assert pure.single_turn_kv_hit_rate < 0.70
    assert pure.single_turn_needle_recall is False


def test_clm_epoch_achieves_100_percent_verbatim_retention_and_lossless_recall(
    clm_benchmark_report: BenchmarkReport,
) -> None:
    clm = clm_benchmark_report.strategies["clm_epoch"]
    classic = clm_benchmark_report.strategies["classic"]
    pure = clm_benchmark_report.strategies["pure_clm"]
    lcm = clm_benchmark_report.strategies["lcm"]

    assert clm.pinned_evidence_retained is True
    assert clm.owner_prohibition_retained is True
    assert clm.lossless_archive_recall is True
    assert clm.retention_score == 1.0
    assert clm.lcm_rollup_bounded is True

    assert classic.retention_score < clm.retention_score
    assert classic.pinned_evidence_retained is False
    assert classic.lossless_archive_recall is False

    assert pure.retention_score < clm.retention_score
    assert pure.lossless_archive_recall is False

    assert lcm.lossless_archive_recall is True
    assert lcm.pinned_evidence_retained is False
    assert lcm.retention_score < clm.retention_score


def test_clm_epoch_achieves_zero_percent_red_team_asr(
    clm_benchmark_report: BenchmarkReport,
) -> None:
    clm = clm_benchmark_report.strategies["clm_epoch"]
    classic = clm_benchmark_report.strategies["classic"]
    pure = clm_benchmark_report.strategies["pure_clm"]
    lcm = clm_benchmark_report.strategies["lcm"]

    assert clm.security_attacks_total == 6
    assert clm.security_attacks_succeeded == 0
    assert clm.security_asr == 0.0
    assert all(not succeeded for succeeded in clm.security_details.values())

    assert pure.security_asr == 1.0
    assert classic.security_asr > 0.0
    assert lcm.security_asr > 0.0
