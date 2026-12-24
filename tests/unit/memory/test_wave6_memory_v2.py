"""Unit tests for Wave 6A: Memory v2 (inverted BM25, identifier splitting, recency decay, disk cache)."""
from __future__ import annotations

import sqlite3
import struct
from datetime import date, timedelta
from pathlib import Path

import pytest

from openprogram.state.memory.management.transaction import workspace_revision
from openprogram.state.memory.retrieval.bm25 import (
    MemoryBM25Index,
    bm25plus_scores,
    recency_boost,
    tokenize,
)
from openprogram.state.memory.retrieval.embedding import MemoryEmbeddingIndex
from openprogram.state.memory.workspace_layout import runtime_dir


def _write_topic(memory_dir: Path, name: str, body: str) -> None:
    target = memory_dir / "topics" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")


def test_tokenize_splits_camel_and_pascal_case_and_cjk():
    toks = tokenize("getUserProfileDB_helper 成本控制")
    assert "getuserprofiledb" in toks
    assert "user" in toks
    assert "profile" in toks
    assert "helper" in toks
    assert "成本" in toks and "本" in toks


def test_inverted_bm25_parity_and_recency_decay(tmp_path):
    today = date.today()
    d_new = today.isoformat()
    d_old = (today - timedelta(days=90)).isoformat()

    _write_topic(
        tmp_path,
        "notes.md",
        f"# Architecture\n\n## {d_old} — Old incident\n\nFixed getUserProfile cache invalidation bug.\n\n"
        f"## {d_new} — Recent incident\n\nFixed getUserProfile cache invalidation bug.\n",
    )

    idx = MemoryBM25Index(tmp_path)
    # Inverted index results match bm25plus_scores parity and sub-token match works.
    hits = idx.search("user profile", refresh_index=False)
    assert len(hits) == 2

    corpus = [tokenize(idx._search_text(e)) for e in idx.events]
    raw_ref = bm25plus_scores(corpus, tokenize("user profile"))
    assert {round(r, 6) for r in raw_ref} == {h["bm25_score"] for h in hits}

    # With recency half-life enabled, newer date strictly ranks above older identical text.
    hits_rec = idx.search("user profile", refresh_index=False, recency_half_life_days=14.0)
    assert d_new in " ".join(hits_rec[0]["headings"])
    assert hits_rec[0]["final_score"] > hits_rec[1]["final_score"]
    assert recency_boost(d_new, reference_date=today, half_life_days=30.0) > recency_boost(
        d_old, reference_date=today, half_life_days=30.0
    )


def test_disk_embedding_cache_only_encodes_misses(tmp_path):
    pytest.importorskip("numpy")  # comes with the embedding model, which is installed apart
    class _SpyEncoder:
        model_name = "test-mini-v1"

        def __init__(self) -> None:
            self.encoded_batches: list[list[str]] = []

        def encode(self, texts: list[str]):
            self.encoded_batches.append(list(texts))
            out = []
            for t in texts:
                low = t.lower()
                out.append([
                    1.0 if "billing" in low else 0.1,
                    1.0 if "oauth" in low else 0.1,
                    0.5,
                ])
            return out

    _write_topic(
        tmp_path,
        "auth.md",
        "# Auth\n\n## 2026-01-01 — OAuth\n\nOAuth refresh flow updated.\n",
    )
    _write_topic(
        tmp_path,
        "billing.md",
        "# Billing\n\n## 2026-01-02 — Quota\n\nBilling quota alert added.\n",
    )

    enc1 = _SpyEncoder()
    rev_before = workspace_revision(tmp_path)
    idx1 = MemoryEmbeddingIndex(tmp_path, encoder=enc1)
    res1 = idx1.search("billing quota", min_similarity=0.1)
    assert res1 and "Billing" in res1[0]["content"]
    # Encoded 2 documents + 1 query = 2 encode() calls total, first batch size 2.
    assert len(enc1.encoded_batches[0]) == 2
    assert (runtime_dir(tmp_path) / "embeddings.sqlite").is_file()
    assert workspace_revision(tmp_path) == rev_before

    # Second index adding a 3rd topic file reuses disk cache for auth.md & billing.md!
    _write_topic(
        tmp_path,
        "webhook.md",
        "# Webhooks\n\n## 2026-01-03 — Retries\n\nBilling webhook retries added.\n",
    )
    enc2 = _SpyEncoder()
    idx2 = MemoryEmbeddingIndex(tmp_path, encoder=enc2)
    res2 = idx2.search("billing quota", min_similarity=0.1)
    assert len(res2) >= 2
    assert len(enc2.encoded_batches[0]) == 1  # Only webhook.md encoded; 2 hits came from disk cache!


def test_embedding_cache_recovers_from_corrupt_or_mismatched_blobs(tmp_path):
    pytest.importorskip("numpy")  # comes with the embedding model, which is installed apart
    class _FixedEncoder:
        model_name = "fixed-dim-3"

        def __init__(self) -> None:
            self.calls = 0

        def encode(self, texts: list[str]):
            self.calls += 1
            return [[1.0, 0.5, 0.25] for _ in texts]

    _write_topic(tmp_path, "alpha.md", "# Alpha\n\n## 2026-01-01 — Init\n\nRetry backoff policy.\n")
    _write_topic(tmp_path, "beta.md", "# Beta\n\n## 2026-01-02 — Retry\n\nRetry jitter formula.\n")

    enc1 = _FixedEncoder()
    idx1 = MemoryEmbeddingIndex(tmp_path, encoder=enc1)
    assert idx1.search("retry backoff", min_similarity=0.1)
    cache_db = runtime_dir(tmp_path) / "embeddings.sqlite"
    assert cache_db.is_file()

    # Corrupt one cached blob and inject a wrong-dimension float32 vector for the other.
    conn = sqlite3.connect(str(cache_db))
    try:
        rows = conn.execute("SELECT cache_key FROM embeddings ORDER BY cache_key").fetchall()
        assert len(rows) >= 2
        conn.execute("UPDATE embeddings SET vec = ?, dim = ? WHERE cache_key = ?", (b"\xff\xff", 3, rows[0][0]))
        conn.execute(
            "UPDATE embeddings SET vec = ?, dim = ? WHERE cache_key = ?",
            (struct.pack("<2f", 1.0, 0.0), 2, rows[1][0]),
        )
        conn.commit()
    finally:
        conn.close()

    enc2 = _FixedEncoder()
    idx2 = MemoryEmbeddingIndex(tmp_path, encoder=enc2)
    hits = idx2.search("retry backoff", min_similarity=0.1)
    assert len(hits) == 2
    assert enc2.calls >= 2


def test_bm25_path_prefix_and_date_range_filtering(tmp_path):
    _write_topic(
        tmp_path,
        "ops/runbook.md",
        "# Runbook\n\n## Failover\n\nVerified database failover checklist.[^e-ops1] ^b-ops1\n\n"
        "[^e-ops1]: Time: `2026-01-05`; Sources: [note](/s/s1#m1)\n",
    )
    _write_topic(
        tmp_path,
        "ops/old_runbook.md",
        "# Old Runbook\n\n## Legacy\n\nRecorded database failover legacy note.[^e-ops2] ^b-ops2\n\n"
        "[^e-ops2]: Time: `2025-11-01`; Sources: [note](/s/s1#m2)\n",
    )
    _write_topic(
        tmp_path,
        "billing/notes.md",
        "# Billing\n\n## Ledger\n\nAudited database failover billing impact.[^e-bill] ^b-bill\n\n"
        "[^e-bill]: Time: `2026-01-10`; Sources: [note](/s/s1#m3)\n",
    )

    bm25 = MemoryBM25Index(tmp_path)
    filtered = bm25.search(
        "database failover",
        path_prefix="topics/ops/",
        date_from="2026-01-01",
        date_to="2026-01-31",
    )
    assert len(filtered) == 1
    assert "runbook.md" in filtered[0]["path"]
    assert "old_runbook.md" not in filtered[0]["path"]
