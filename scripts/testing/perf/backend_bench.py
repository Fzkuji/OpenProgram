"""Backend runtime micro-benchmark suite covering Wave 5 & Wave 6 hot paths."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path
import statistics
import sys
import tempfile
import time
from typing import Any, Callable


@dataclass(frozen=True)
class BenchResult:
    name: str
    iterations: int
    total_ms: float
    ops_per_sec: float
    p50_ms: float
    p95_ms: float
    p99_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "iterations": self.iterations,
            "total_ms": round(self.total_ms, 3),
            "ops_per_sec": round(self.ops_per_sec, 1),
            "p50_ms": round(self.p50_ms, 4),
            "p95_ms": round(self.p95_ms, 4),
            "p99_ms": round(self.p99_ms, 4),
        }


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _measure(name: str, iterations: int, fn: Callable[[int], Any]) -> BenchResult:
    latencies_ms: list[float] = []
    t0 = time.perf_counter()
    for idx in range(iterations):
        s0 = time.perf_counter()
        fn(idx)
        latencies_ms.append((time.perf_counter() - s0) * 1000.0)
    total_s = max(1e-9, time.perf_counter() - t0)
    sorted_lat = sorted(latencies_ms)
    return BenchResult(
        name=name,
        iterations=iterations,
        total_ms=total_s * 1000.0,
        ops_per_sec=iterations / total_s,
        p50_ms=statistics.median(sorted_lat),
        p95_ms=_quantile(sorted_lat, 0.95),
        p99_ms=_quantile(sorted_lat, 0.99),
    )


def run_benchmarks(*, scale: str = "small", work_dir: Path | None = None) -> dict[str, Any]:
    """Run all backend hot-path micro-benchmarks and return structured timings."""
    from openprogram.interfaces.server.rate_limit import TenantQuotaPolicy, TenantRateLimiter
    from openprogram.interfaces.server.replay_buffer import FrameReplayBuffer
    from openprogram.operations.telemetry.metrics_export import RuntimeMetricsRegistry
    from openprogram.state.memory.retrieval.bm25 import MemoryBM25Index
    from openprogram.state.store.project.work_board import ProjectWorkBoard

    counts = {
        "small": {"bm25_docs": 40, "bm25_q": 25, "replay": 100, "board": 30, "limiter": 200, "metrics": 200},
        "medium": {"bm25_docs": 250, "bm25_q": 100, "replay": 1000, "board": 150, "limiter": 2000, "metrics": 2000},
    }[scale if scale in {"small", "medium"} else "small"]

    results: list[BenchResult] = []
    with tempfile.TemporaryDirectory(dir=str(work_dir) if work_dir is not None else None) as tmp_dir:
        tmp = Path(tmp_dir)

        # 1. MemoryBM25Index inverted query throughput
        mem_dir = tmp / "memory"
        (mem_dir / "topics").mkdir(parents=True)
        chunks = [
            f"# Topic {i}\n\n## 2026-12-01 — Item {i}\n\nOptimized getUserProfile_{i} retrieval cache.\n"
            for i in range(counts["bm25_docs"])
        ]
        (mem_dir / "topics" / "corpus.md").write_text("\n".join(chunks), encoding="utf-8")
        bm25 = MemoryBM25Index(mem_dir, recency_half_life_days=30.0)
        results.append(_measure("memory_bm25_search", counts["bm25_q"], lambda i: bm25.search(f"user profile {i % 10}", refresh_index=False)))
        if bm25.index is not None:
            bm25.index.close()  # Windows removes no folder that holds an open file.

        # 2. FrameReplayBuffer record + slice
        buf = FrameReplayBuffer(max_frames=1024)
        sample_frame = json.dumps({"type": "chat_response", "data": {"session_id": "s1", "text": "hello"}})
        results.append(
            _measure(
                "ws_replay_record_and_slice",
                counts["replay"],
                lambda i: (buf.record(sample_frame, session_id="s1"), buf.replay_since(max(0, i - 10), session_ids={"s1"})),
            )
        )

        # 3. ProjectWorkBoard SQLite WAL create + claim
        with ProjectWorkBoard(tmp / "board.sqlite") as board:
            results.append(
                _measure(
                    "work_board_create_and_claim",
                    counts["board"],
                    lambda i: board.claim(board.create_item(f"Task {i}", priority=i % 5).item_id, f"agent-{i % 4}"),
                )
            )

    # 4. TenantRateLimiter acquire + release
    limiter = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=100_000, burst=100_000, max_concurrent=100))
    results.append(
        _measure(
            "tenant_rate_limiter_guard",
            counts["limiter"],
            lambda i: (limiter.acquire(f"t{i % 8}"), limiter.release(f"t{i % 8}")),
        )
    )

    # 5. RuntimeMetricsRegistry counter + histogram
    reg = RuntimeMetricsRegistry()
    results.append(
        _measure(
            "metrics_registry_observe",
            counts["metrics"],
            lambda i: (reg.inc("http_requests_total", labels={"route": "/chat"}), reg.observe("turn_ms", float(i % 50))),
        )
    )

    return {
        "scale": scale,
        "benchmarks": [r.to_dict() for r in results],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenProgram backend micro-benchmarks")
    parser.add_argument("--scale", choices=("small", "medium"), default="small")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    report = run_benchmarks(scale=args.scale)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        for row in report["benchmarks"]:
            print(
                f"{row['name']:30s}  {row['ops_per_sec']:10.1f} ops/s  "
                f"p50={row['p50_ms']:.3f}ms  p95={row['p95_ms']:.3f}ms  p99={row['p99_ms']:.3f}ms"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
