"""External turn evidence kept separate from host provider receipts."""

from __future__ import annotations

import math

from .capabilities import ENGINES

_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def add_counts(usage: dict, **reported: int | None) -> None:
    """Sum actual reports, distinguishing a reported zero from seeded counters."""
    fields = []
    for name, value in reported.items():
        if type(value) is int and value >= 0:
            usage[name] = usage.get(name, 0) + value
            fields.append(name)
    usage["tokens_known"] = (usage.get("tokens_known", True)
                             and "input_tokens" in fields and "output_tokens" in fields)
    usage["reported_fields"] = sorted(set(usage.get("reported_fields", ())).union(fields))


def claude_result(usage: dict, result: dict) -> None:
    """Each Claude Code result may carry a separate turn's usage after steering."""
    counts = result.get("usage")
    counts = counts if isinstance(counts, dict) else {}
    add_counts(
        usage, input_tokens=counts.get("input_tokens"), output_tokens=counts.get("output_tokens"),
        cache_read_tokens=counts.get("cache_read_input_tokens"),
        cache_write_tokens=counts.get("cache_creation_input_tokens"),
    )
    cost = result.get("total_cost_usd")
    valid = type(cost) in (int, float) and cost >= 0 and math.isfinite(cost)
    usage["cost_known"] = usage.get("cost_known", True) and valid
    if valid:
        usage["cost_usd"] = usage.get("cost_usd", 0) + cost


def _count(record: dict, *keys: str) -> int | None:
    """The Antigravity transcript uses decimal strings, the CLI also sends integers."""
    for key in keys:
        value = record.get(key)
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, str) and value.isdecimal():
            try:
                return int(value)
            except ValueError:
                continue
    return None


def antigravity_step(usage: dict, step: dict) -> None:
    inputs, cache = _count(step, "input_tokens"), _count(step, "cache_read_tokens")
    add_counts(usage, input_tokens=inputs, output_tokens=_count(step, "output_tokens"), cache_read_tokens=cache)
    usage["context_tokens"] = (inputs or 0) + (cache or 0)


def antigravity_result(usage: dict, envelope: dict, *, base: dict | None = None) -> int:
    """A CLI receipt covers this round and supersedes its own transcript steps."""
    previous = base or {}
    turns = _count(envelope, "num_turns") or 0
    report = envelope.get("usage")
    if isinstance(report, dict) and report:
        output = _count(report, "output_tokens", "completion_tokens", "candidates_tokens")
        thinking = _count(report, "thinking_tokens")
        totals = dict(previous)
        if thinking is not None:
            if output is None:
                totals["tokens_known"] = False
            output = (output or 0) + thinking
        elif "thinking_tokens" in report:
            totals["tokens_known"] = False
        add_counts(
            totals, input_tokens=_count(report, "input_tokens", "prompt_tokens"), output_tokens=output,
            cache_read_tokens=_count(report, "cache_read_tokens", "cached_tokens"),
        )
        for key in ("input_tokens", "output_tokens", "cache_read_tokens"):
            usage[key] = totals.get(key, 0)
        usage["reported_fields"] = totals["reported_fields"]
        usage["tokens_known"] = totals["tokens_known"]
    elif usage.get("provider_request_count", 0) - previous.get("provider_request_count", 0) < max(1, turns):
        usage["tokens_known"] = False
    return turns


def external_usage(provider: str, usage: dict, *, cancellation: str | None = None) -> dict:
    """Keep only reported quantities. Never infer tokens or price from text or context size."""
    source = ENGINES[provider].usage
    result = {"external_provider": provider, "tokens_known": False, "cost_known": False}
    if cancellation:
        result["cancellation"] = cancellation
    for key in ("agent_iteration_count", "context_tokens"):
        if usage.get(key):
            result[key] = usage[key]
    if source == "calls" and usage.get("provider_request_count"):
        result["provider_request_count"] = usage["provider_request_count"]
    if source != "unavailable":
        for key in _TOKEN_FIELDS:
            value = usage.get(key)
            if type(value) is int and (value > 0 or (value == 0 and key in usage.get("reported_fields", ()))):
                result[key] = value
        result["tokens_known"] = ("input_tokens" in result and "output_tokens" in result
                                  and usage.get("tokens_known") is True)
    if usage.get("cost_known") and "cost_usd" in usage:
        result.update(cost_known=True, cost_usd=usage["cost_usd"])
    return result
