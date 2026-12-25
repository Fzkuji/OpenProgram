"""``/usage [DAYS]``: where the tokens went, from the usage ledger.

A short text report over the last ``DAYS`` days (30 by default, at most
365): totals and what they cost, how much the cache served, the models,
the programs and the busiest days. The numbers are the ledger's, the same
ones the Usage settings page draws.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from openprogram.host._platform.language import tr

DEFAULT_DAYS = 30
MAX_DAYS = 365
TOP = 5


def _days(raw_args: str) -> int | None:
    text = str(raw_args or "").strip().lower().removesuffix("d")
    if not text:
        return DEFAULT_DAYS
    try:
        value = int(text)
    except ValueError:
        return None
    return value if 1 <= value <= MAX_DAYS else None


def _tokens(n: int) -> str:
    n = int(n or 0)
    for size, unit in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= size:
            return f"{n / size:.1f}{unit}"
    return str(n)


def _money(value: float) -> str:
    return f"${value:,.2f}"


def _subscription(provider: str) -> bool:
    try:
        from openprogram.models.listing.provider_status import is_subscription
        return is_subscription(provider or "")
    except Exception:  # noqa: BLE001 - the report still reads without it
        return False


def report(days: int = DEFAULT_DAYS, *, ledger=None, now: float | None = None) -> str:
    """The report text for the last ``days`` days."""
    if ledger is None:
        from openprogram.models.usage.ledger import default_ledger
        ledger = default_ledger
    now = time.time() if now is None else now
    since = now - days * 86400
    totals = ledger.query(since=since)
    total = totals[0] if totals else None
    if total is None or not total.events:
        return tr(f"No model calls in the last {days} days.", f"最近 {days} 天没有模型调用。")

    by_model = ledger.query(group_by=["provider", "model_id"], since=since)
    billed = included = 0.0
    unpriced = 0
    for row in by_model:
        if _subscription(row.keys.get("provider") or ""):
            included += row.cost_total
        else:
            billed += row.cost_total
            unpriced += row.unknown_cost_events

    sessions = ledger.query(group_by=["session_id"], since=since)
    conversations = sum(1 for row in sessions if row.keys.get("session_id"))
    prompt_tokens = total.input_tokens + total.cache_read_tokens + total.cache_write_tokens
    cache_share = total.cache_read_tokens / prompt_tokens if prompt_tokens else 0.0

    lines = [tr(f"Usage, last {days} days", f"最近 {days} 天的用量"), ""]
    lines.append(tr(f"{total.events:,} model calls in {conversations:,} conversations: "
                    f"{_tokens(total.total_tokens)} tokens "
                    f"({_tokens(prompt_tokens)} in, {_tokens(total.output_tokens)} out).",
                    f"{conversations:,} 个对话中共 {total.events:,} 次模型调用：{_tokens(total.total_tokens)} token"
                    f"（输入 {_tokens(prompt_tokens)}，输出 {_tokens(total.output_tokens)}）。"))
    lines.append(tr(f"The cache served {cache_share:.0%} of the input "
                    f"({_tokens(total.cache_read_tokens)} tokens).",
                    f"缓存命中输入的 {cache_share:.0%}（{_tokens(total.cache_read_tokens)} token）。"))
    cost = tr(f"Billed {_money(billed)}", f"计费 {_money(billed)}")
    if included:
        cost += tr(f"; subscriptions covered calls worth {_money(included)} at API prices",
                   f"；订阅内的调用按 API 价格计为 {_money(included)}")
    if unpriced:
        cost += tr(f"; {unpriced:,} calls had no known price", f"；{unpriced:,} 次调用没有已知价格")
    lines.append(cost + tr(".", "。"))

    def section(title: str, rows, label) -> None:
        rows = sorted(rows, key=lambda r: r.total_tokens, reverse=True)[:TOP]
        if not rows:
            return
        lines.extend(["", title])
        for row in rows:
            share = row.total_tokens / total.total_tokens if total.total_tokens else 0.0
            lines.append(f"  {label(row)}  {_tokens(row.total_tokens)} ({share:.0%}), "
                         + tr(f"{row.events:,} calls", f"{row.events:,} 次调用") + f", {_money(row.cost_total)}")

    section(tr("Models", "模型"), by_model,
            lambda r: f"{r.keys.get('provider') or '?'}/{r.keys.get('model_id') or '?'}")
    section(tr("Where the calls came from", "调用来源"),
            ledger.query(group_by=["call_kind", "call_label"], since=since),
            lambda r: ":".join(x for x in (r.keys.get("call_kind") or "chat",
                                            r.keys.get("call_label") or "") if x))
    day_rows = ledger.query(group_by=["day"], since=since)
    busiest = sorted(day_rows, key=lambda r: r.total_tokens, reverse=True)[:3]
    if busiest:
        lines.extend(["", tr("Busiest days", "用量最多的日子")])
        for row in busiest:
            day = datetime.fromtimestamp(int(row.keys.get("day") or 0) * 86400, tz=timezone.utc)
            lines.append(f"  {day:%Y-%m-%d}  {_tokens(row.total_tokens)}, "
                         + tr(f"{row.events:,} calls", f"{row.events:,} 次调用"))
        active = sum(1 for row in day_rows if row.events)
        lines.append(tr(f"  Active on {active} of {days} days.", f"  {days} 天中有 {active} 天使用过。"))
    return "\n".join(lines)


def usage_builtin_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    days = _days(raw_args)
    if days is None:
        return {"text": tr(f"Usage: /usage [DAYS], DAYS from 1 to {MAX_DAYS}.", f"用法：/usage [天数]，天数为 1 到 {MAX_DAYS}。")}
    return {"text": report(days)}
