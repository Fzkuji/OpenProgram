"""Each memory's daily organizing cap (state/memory/budget.py)."""
from __future__ import annotations

import json
import time

from openprogram.state.memory import budget
from openprogram.state.memory.workspace_layout import runtime_dir


def _history(root, *runs):
    path = runtime_dir(root) / "agent-history.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"ts": ts, "stage": stage, "input_tokens": tokens,
                                        "output_tokens": 0}) + "\n"
                            for ts, stage, tokens in runs), encoding="utf-8")


def _cap(tokens):
    return {"memory": {"organize": {"daily_tokens": tokens}}}


def test_only_todays_organizing_counts(tmp_path):
    now = time.time()
    _history(tmp_path, (now - 3 * 86400, "organize", 9_000), (now - 60, "write", 9_000),
             (now - 50, "organize", 700), (now - 40, "regroup", 300),
             (now - 30, "organize-repair", 100))
    assert budget.organized_today(tmp_path, now=now) == 1_100


def test_failed_runs_count_too(tmp_path):
    now = time.time()
    path = runtime_dir(tmp_path) / "agent-history.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"ts": now - 5, "stage": "organize", "stop_reason": "error",
                                "input_tokens": 400, "output_tokens": 100}) + "\n"
                    + json.dumps({"ts": now - 4, "stage": "organize",
                                  "input_tokens": None, "output_tokens": None}) + "\n",
                    encoding="utf-8")
    assert budget.organized_today(tmp_path, now=now) == 500


def test_each_memory_has_its_own_budget(tmp_path):
    now = time.time()
    busy, quiet = tmp_path / "busy", tmp_path / "quiet"
    _history(busy, (now - 60, "organize", 1_200))
    _history(quiet, (now - 60, "organize", 100))
    assert budget.organize_capped(busy, now=now, config=_cap(1_000))
    assert not budget.organize_capped(quiet, now=now, config=_cap(1_000))
    assert now < budget.next_day(now) <= now + 86400


def test_zero_turns_the_cap_off_and_the_default_is_three_hundred_thousand(tmp_path):
    now = time.time()
    _history(tmp_path, (now - 60, "organize", 50_000_000))
    assert not budget.organize_capped(tmp_path, now=now, config=_cap(0))
    assert budget.daily_limit({}) == budget.DEFAULT_DAILY_TOKENS == 300_000
    assert budget.organize_capped(tmp_path, now=now, config={})
    assert not budget.organize_capped(tmp_path / "none", now=now, config={})


def test_a_capped_memory_skips_organizing_and_stays_due(tmp_path, monkeypatch):
    from openprogram.state.memory import organizing

    class Runtime:
        def __init__(self, *a, **k):
            pass

        def organize_due(self, now=None):
            return True

    monkeypatch.setattr(organizing, "OnlineMemoryRuntime", Runtime)
    monkeypatch.setattr(budget, "organize_capped", lambda root, **_: True)
    monkeypatch.setattr(organizing, "organize_topics", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not organize over the cap")))
    assert organizing.organize_changed(tmp_path)["status"] == "capped"
