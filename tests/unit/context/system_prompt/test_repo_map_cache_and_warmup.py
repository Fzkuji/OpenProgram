"""Unit tests for Turn-1 non-blocking <repo-map>, CLM epoch freezing, warmup_complete, and repo_code_graph doc."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.programs.tools.code import repo_graph
from openprogram.runtime.context.prompt_assembly import components
from openprogram.state import code_index as code_index_mod
from openprogram.state import code_index_warmup as warmup
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.session.nodes import Call, ROLE_CODE, ROLE_USER
from openprogram.state.store.session.session_store import SessionStore


@pytest.fixture(autouse=True)
def _clean_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("OPENPROGRAM_AUTO_REPO_MAP", "1")
    components._REPO_MAP_CACHE.clear()
    code_index_mod.clear_repo_map_cache()
    code_index_mod.close_pooled_repo_indices()
    yield
    components._REPO_MAP_CACHE.clear()
    code_index_mod.clear_repo_map_cache()
    code_index_mod.close_pooled_repo_indices()


def _make_sample_repo(base: Path) -> Path:
    repo = base / "project"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "engine.py").write_text(
        "class AlphaEngine:\n    def run(self):\n        return 1\n",
        encoding="utf-8",
    )
    (repo / "src" / "caller.py").write_text(
        "from src.engine import AlphaEngine\n\ndef invoke():\n    return AlphaEngine().run()\n",
        encoding="utf-8",
    )
    return repo


def test_build_repo_map_cold_is_non_blocking_and_does_not_poison_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_sample_repo(tmp_path)
    scheduled: list[Path] = []
    pooled_calls: list[dict] = []

    monkeypatch.setattr(
        warmup,
        "schedule_repo_index_warmup",
        lambda root, **_kw: scheduled.append(Path(root).resolve()) or True,
    )
    monkeypatch.setattr(
        code_index_mod,
        "get_pooled_repo_index",
        lambda root, **kw: pooled_calls.append({"root": Path(root).resolve(), **kw}),
    )

    block = components._build_repo_map(SimpleNamespace(workdir=str(repo)))

    assert block == ""
    assert scheduled == [repo.resolve()]
    assert pooled_calls == []
    # Critical invariant: no truncated 500-file SQLite DB created synchronously on Turn 1.
    assert not warmup.repo_index_db_path(repo).exists()


def test_build_repo_map_frozen_per_clm_epoch_and_reads_with_refresh_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_sample_repo(tmp_path)
    # Warm the index first so warmup_complete == '1'.
    idx = code_index_mod.get_pooled_repo_index(repo, refresh=True)
    assert idx.is_warmup_complete() is True
    assert warmup.is_repo_index_warm(repo) is True

    refresh_flags: list[bool] = []
    real_get_pooled = code_index_mod.get_pooled_repo_index

    def spy_get_pooled(root, **kwargs):
        refresh_flags.append(bool(kwargs.get("refresh", False)))
        return real_get_pooled(root, **kwargs)

    monkeypatch.setattr(code_index_mod, "get_pooled_repo_index", spy_get_pooled)

    # 1. Epoch "root" renders <repo-map> via refresh=False and pins it.
    agent_ep0 = SimpleNamespace(workdir=str(repo), session_id="sess-epoch", epoch_anchor="root")
    block_t1 = components._build_repo_map(agent_ep0)
    assert "<repo-map>" in block_t1
    assert "AlphaEngine" in block_t1
    assert refresh_flags == [False]

    # 2. Mutate file + incrementally refresh index; mid-epoch L1 cache MUST stay frozen
    #    byte-for-byte (no 300s TTL drift, no mid-epoch KV cache bust).
    (repo / "src" / "engine.py").write_text(
        "class BetaEngine:\n    def run(self):\n        return 2\n",
        encoding="utf-8",
    )
    assert code_index_mod.notify_repo_file_changed(repo / "src" / "engine.py") == 1
    assert not hasattr(components, "_REPO_MAP_TTL_S")

    agent_ep0_later = SimpleNamespace(
        workdir=str(repo),
        session_id="sess-epoch",
        epoch_anchor="root",
        recent_files=[str(repo / "src" / "engine.py")],
    )
    block_t2 = components._build_repo_map(agent_ep0_later)
    assert block_t2 == block_t1
    assert "AlphaEngine" in block_t2
    assert "BetaEngine" not in block_t2
    assert len(refresh_flags) == 1  # served straight from epoch-frozen cache

    # 3. Advancing to a new CLM epoch refreshes from the warm index (still refresh=False).
    agent_ep1 = SimpleNamespace(workdir=str(repo), session_id="sess-epoch", epoch_anchor="summary_ep1")
    block_ep1 = components._build_repo_map(agent_ep1)
    assert "<repo-map>" in block_ep1
    assert "BetaEngine" in block_ep1
    assert "AlphaEngine" not in block_ep1
    assert refresh_flags == [False, False]


def test_build_repo_map_cold_turn1_pins_empty_within_session_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_sample_repo(tmp_path)
    monkeypatch.setattr(warmup, "schedule_repo_index_warmup", lambda _root, **_kw: True)

    agent_ep0 = SimpleNamespace(workdir=str(repo), session_id="sess-cold", epoch_anchor="root")
    assert components._build_repo_map(agent_ep0) == ""

    # Warmup completes before Turn 2 in the SAME epoch -> stays "" so L1 prefix never mutates mid-epoch.
    code_index_mod.get_pooled_repo_index(repo, refresh=True)
    assert components._build_repo_map(agent_ep0) == ""

    # Next CLM epoch (or new session) immediately renders <repo-map>.
    agent_ep1 = SimpleNamespace(workdir=str(repo), session_id="sess-cold", epoch_anchor="summary_ep1")
    block = components._build_repo_map(agent_ep1)
    assert "<repo-map>" in block and "AlphaEngine" in block


def test_current_repo_map_epoch_scope_resolves_session_store_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.runtime.context import session_database

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s-clm", "main")
        writer = SessionNodeWriter(store, "s-clm")
        writer.append(Call(id="u1", role=ROLE_USER, output="first turn", predecessor=None))
        writer.append(Call(id="u2", role=ROLE_USER, output="second turn", predecessor="u1"))
        monkeypatch.setattr(session_database, "turn_store", lambda _sid: store)

        assert components._current_repo_map_epoch_scope(SimpleNamespace(session_id="s-clm")) == ("s-clm", "root")

        # Commit a compaction summary covering u1..u2 -> active epoch anchor becomes "sum_ep1".
        writer.append(
            Call(
                id="sum_ep1",
                role=ROLE_CODE,
                name="context/summary",
                caller="ROOT",
                output="epoch 1 summary",
                predecessor=None,
                metadata={"covers_ids": ["u1", "u2"]},
            )
        )
        writer.append(Call(id="u3", role=ROLE_USER, output="third turn", predecessor="u2"))
        assert components._current_repo_map_epoch_scope(SimpleNamespace(session_id="s-clm")) == ("s-clm", "sum_ep1")
    finally:
        store.close()


def test_warmup_complete_meta_and_prioritized_capping_and_15k_default(tmp_path: Path) -> None:
    assert warmup.DEFAULT_MAX_SOURCE_FILES == 15_000
    assert code_index_mod.DEFAULT_MAX_FILES == 15_000

    repo = tmp_path / "big_nongit"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "vendor").mkdir(parents=True)
    for i in range(6):
        (repo / "src" / f"mod_{i}.py").write_text(f"def primary_{i}():\n    return {i}\n", encoding="utf-8")
        (repo / "tests" / f"test_mod_{i}.py").write_text(f"def test_case_{i}():\n    return {i}\n", encoding="utf-8")
        (repo / "vendor" / f"lib_{i}.py").write_text(f"def vendor_fn_{i}():\n    return {i}\n", encoding="utf-8")

    # Opening without refresh leaves warmup_complete unset.
    idx = code_index_mod.get_pooled_repo_index(repo, refresh=False)
    assert idx.is_warmup_complete() is False
    assert warmup.is_repo_index_warm(repo) is False

    # Partial capped refresh prioritizes primary src/ files over tests/ and vendor/,
    # and keeps warmup_complete='0' so full warmup is never blocked.
    stats = idx.refresh(max_files=6)
    assert stats == {"reindexed": 6, "skipped": 0, "removed": 0}
    assert idx.is_warmup_complete() is False
    assert warmup.is_repo_index_warm(repo) is False
    for i in range(6):
        assert idx.search_symbols(f"primary_{i}")
    assert idx.search_symbols("vendor_fn_0") == []

    # Full refresh indexes all 18 files and marks warmup_complete='1'.
    full_stats = idx.refresh()
    assert full_stats == {"reindexed": 12, "skipped": 6, "removed": 0}
    assert idx.is_warmup_complete() is True
    assert warmup.is_repo_index_warm(repo) is True

    # A later narrow refresh must NOT downgrade an already-complete index.
    idx.refresh(max_files=5)
    assert idx.is_warmup_complete() is True
    assert warmup.is_repo_index_warm(repo) is True


def test_repo_code_graph_description_documents_repo_map_and_stays_deferred() -> None:
    from openprogram.programs import apply_default_deferral
    from openprogram.programs._host.runtime import Tier, tool_tier

    apply_default_deferral()
    assert "repo_map" in repo_graph.repo_code_graph.description
    assert tool_tier(repo_graph.repo_code_graph) is Tier.DEFERRED
