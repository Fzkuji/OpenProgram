"""Phase 5 metering routes — /api/usage/summary + /api/usage/trend backed by
the ledger. Verifies aggregation shape, by_kind/by_model breakdowns, the
day/hour trend buckets, and since/until time filtering."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.support.owner_client import owner_client

from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger


DAY = 86400


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A TestClient whose usage routes read a temp ledger seeded with a few
    events spanning 3 days, 2 models, 3 call_kinds."""
    lg = UsageLedger(db_path=tmp_path / "usage.db")
    # The routes import default_ledger lazily inside _ledger(); patch the name
    # in the ledger module so default_ledger resolves to our temp instance.
    import openprogram.models.usage.ledger as _lmod
    monkeypatch.setattr(_lmod, "default_ledger", lg)

    base = 1_000_000.0  # fixed epoch so day buckets are deterministic
    seed = [
        # (ts, kind, model, provider, inp, out, cr, cost)
        (base + 0 * DAY, "chat", "claude-opus-4-8", "anthropic", 100, 20, 50, 0.10),
        (base + 0 * DAY, "exec", "claude-opus-4-8", "anthropic", 400, 90, 0, 0.40),
        (base + 1 * DAY, "chat", "gpt-5.5", "openai", 200, 50, 0, 0.05),
        (base + 1 * DAY, "tool", "gpt-5.5", "openai", 80, 20, 0, 0.01),
        (base + 2 * DAY, "chat", "claude-opus-4-8", "anthropic", 90, 28, 0, 0.03),
    ]
    for ts, kind, model, prov, inp, out, cr, cost in seed:
        lg.append(UsageEvent(
            ts=ts, session_id="s", call_kind=kind, provider=prov, model_id=model,
            input_tokens=inp, output_tokens=out, cache_read_tokens=cr,
            total_tokens=inp + out, cost_total=cost, cost_source="model_catalog",
        ))

    app = FastAPI()
    from openprogram.interfaces.server.routes.settings import usage as routes_usage
    routes_usage.register(app)
    c = owner_client(app)
    c._seed_base = base  # type: ignore[attr-defined]
    return c


# summary

def test_summary_totals(client):
    d = client.get("/api/usage/summary").json()
    t = d["totals"]
    assert t["input_tokens"] == 100 + 400 + 200 + 80 + 90
    assert t["output_tokens"] == 20 + 90 + 50 + 20 + 28
    # The first event's 50 cached tokens count, though its stored total left them out.
    assert t["total_tokens"] == t["input_tokens"] + t["output_tokens"] + 50
    assert t["cache_read_tokens"] == 50
    assert t["events"] == 5
    assert abs(t["cost"] - (0.10 + 0.40 + 0.05 + 0.01 + 0.03)) < 1e-9
    assert t["cost_known"] is True
    assert t["unknown_cost_events"] == 0


def test_summary_by_model_sorted_desc(client):
    rows = client.get("/api/usage/summary").json()["by_model"]
    assert len(rows) == 2
    # opus: in 100+400+90=590 out 138 -> 728 ; gpt: in 280 out 70 -> 350
    assert rows[0]["model"] == "claude-opus-4-8"
    assert rows[0]["provider"] == "anthropic"
    assert rows[0]["total_tokens"] == 778
    assert rows[0]["events"] == 3
    assert rows[1]["model"] == "gpt-5.5"
    assert rows[1]["total_tokens"] == 350


def test_summary_by_kind(client):
    rows = client.get("/api/usage/summary").json()["by_kind"]
    by = {r["kind"]: r for r in rows}
    assert set(by) == {"chat", "exec", "tool"}
    # chat: (100+20)+(200+50)+(90+28) = 488
    assert by["chat"]["total_tokens"] == 538
    assert by["chat"]["events"] == 3
    assert by["exec"]["total_tokens"] == 490
    assert by["tool"]["total_tokens"] == 100


# trend

def test_trend_day_buckets_contiguous_with_zero_fill(client):
    """The seed spans 3 days; querying an explicit window aligned to day
    boundaries returns those 3 contiguous buckets with the right totals."""
    base = client._seed_base  # type: ignore[attr-defined]
    day0 = (int(base) // DAY) * DAY  # align since to the seed's first day boundary
    d = client.get(
        f"/api/usage/trend?bucket=day&since={day0}&until={day0 + 3 * DAY}"
    ).json()
    assert d["bucket"] == "day"
    trend = d["trend"]
    assert len(trend) == 3  # contiguous window
    assert trend[0]["ts"] < trend[1]["ts"] < trend[2]["ts"]
    assert trend[0]["total_tokens"] == 660   # day 0: chat(120 + 50 cached)+exec(490)
    assert trend[1]["total_tokens"] == 350   # day 1: chat(250)+tool(100)
    assert trend[2]["total_tokens"] == 118   # day 2: chat(118)


def test_trend_zero_fills_gap_days(client):
    """A window WIDER than the data must fill empty days with zeros — this is
    the calendar behaviour: days with no usage are 0, never skipped."""
    base = client._seed_base  # type: ignore[attr-defined]
    day0 = (int(base) // DAY) * DAY
    # 5-day window: 2 leading empty days, then the 3 data days
    d = client.get(
        f"/api/usage/trend?bucket=day&since={day0 - 2 * DAY}&until={day0 + 3 * DAY}"
    ).json()
    trend = d["trend"]
    assert len(trend) == 5
    assert [p["total_tokens"] for p in trend] == [0, 0, 660, 350, 118]


def test_trend_default_window_is_30_days(client):
    """No since/until → contiguous last-30-days window ending today. The 1970
    seed data falls outside it, so all 30 buckets are zero — but there are
    still exactly 30 of them (not collapsed to 'days with data')."""
    d = client.get("/api/usage/trend?bucket=day&days=30").json()
    assert d["days"] == 30
    assert len(d["trend"]) == 30
    assert all(p["total_tokens"] == 0 for p in d["trend"])  # seed is in 1970


def test_trend_bucket_falls_back_to_day(client):
    d = client.get("/api/usage/trend?bucket=bogus").json()
    assert d["bucket"] == "day"


def test_trend_hour_bucket(client):
    base = client._seed_base  # type: ignore[attr-defined]
    HOUR = 3600
    h0 = (int(base) // HOUR) * HOUR  # align to hour boundary
    # 3-day span = 72 contiguous hourly slots (mostly zero, 3 non-zero).
    d = client.get(
        f"/api/usage/trend?bucket=hour&since={h0}&until={h0 + 3 * DAY}"
    ).json()
    assert d["bucket"] == "hour"
    assert len(d["trend"]) == 72
    nonzero = [p for p in d["trend"] if p["total_tokens"] > 0]
    assert len(nonzero) == 3


# time filtering

def test_since_filter(client):
    base = client._seed_base  # type: ignore[attr-defined]
    # only events at/after day 1
    d = client.get(f"/api/usage/summary?since={base + 1 * DAY}").json()
    # day1 (chat 250 + tool 100) + day2 (chat 118) = 4 events
    assert d["totals"]["events"] == 3
    assert d["totals"]["total_tokens"] == 250 + 100 + 118


def test_until_filter(client):
    base = client._seed_base  # type: ignore[attr-defined]
    # until is exclusive — only day 0 (< base + 1 day)
    d = client.get(f"/api/usage/summary?until={base + 1 * DAY}").json()
    assert d["totals"]["events"] == 2  # chat + exec on day 0
    assert d["totals"]["total_tokens"] == 660


def test_the_sources_are_named_in_both_languages(client):
    d = client.get("/api/usage/summary").json()
    assert {row["kind"]: row["name"]["en"] for row in d["by_kind"]} == {
        "chat": "Conversations", "exec": "Programs", "tool": "Tools that ask a model"}
    assert d["kind_names"]["chat"] == {"en": "Conversations", "zh": "对话"}


def test_every_kind_a_call_site_names_has_a_name():
    import ast
    import subprocess
    from pathlib import Path

    from openprogram.models.usage import event

    assert event.call_kind_name("harness:codex") == "External agents · codex"
    assert event.call_kind_name("memory:organize", 1) == "记忆 · 整理"
    assert event.call_kind_name("something_new") == "something_new"
    root = Path(__file__).resolve().parents[4]
    listed = subprocess.run(["git", "grep", "-l", "-i", "call_kind", "--", "openprogram/*.py"], cwd=root,
                            capture_output=True, text=True, check=True).stdout.split()
    found = {value for name, value in vars(event).items() if name.startswith("CALL_KIND_") and isinstance(value, str)}
    for path in listed:
        for node in ast.walk(ast.parse((root / path).read_text(encoding="utf-8"))):
            value = (node.value if isinstance(node, ast.keyword) and node.arg == "call_kind" else
                     node.value if isinstance(node, ast.Assign) and any(
                         isinstance(target, ast.Name) and target.id == "CALL_KIND" for target in node.targets) else
                     node.args[0] if isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Name)
                     and node.func.id == "build_background_llm" else None)
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                found.add(value.value)
    assert found - event.CALL_KIND_NAMES.keys() == set()
