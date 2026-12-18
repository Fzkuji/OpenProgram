"""Concurrent cold initialization of the o200k tokenizer constructs a single object."""
from __future__ import annotations

import concurrent.futures
import threading

import pytest

pytest.importorskip("tiktoken")

from openprogram.state import tokenizer  # noqa: E402


def test_concurrent_cold_o200k_constructs_exactly_one_encoding(monkeypatch):
    real_build = tokenizer._build_o200k
    build_calls = 0

    def counting_build():
        nonlocal build_calls
        build_calls += 1
        return real_build()

    monkeypatch.setattr(tokenizer, "_build_o200k", counting_build)
    try:
        for n in (4, 8):
            tokenizer.o200k.cache_clear()
            build_calls = 0
            barrier = threading.Barrier(n)

            def worker(_):
                barrier.wait()
                return tokenizer.o200k()

            with concurrent.futures.ThreadPoolExecutor(n) as pool:
                results = list(pool.map(worker, range(n)))
            assert len({id(r) for r in results}) == 1
            assert build_calls == 1
            assert results[0].encode("hello world") == [24912, 2375]
    finally:
        tokenizer.o200k.cache_clear()
