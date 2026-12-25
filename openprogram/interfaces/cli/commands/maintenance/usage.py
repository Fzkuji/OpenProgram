"""``openprogram usage <verb>`` CLI commands."""
from __future__ import annotations

import time
from typing import Any

from openprogram.host._platform.language import current, said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table


def _since_until(days: int | None) -> tuple[float | None, float | None]:
    if days is None:
        return None, None
    if days <= 0:
        raise ValueError(tr("--days must be positive", "--days 必须大于 0"))
    now = time.time()
    return now - (days * 86400.0), now


def _included(provider: str) -> bool:
    try:
        from openprogram.models.listing.provider_status import is_subscription
        return is_subscription(provider or "")
    except Exception:
        return False


def _split_cost(rows) -> dict[str, Any]:
    billed = included = 0.0
    unpriced = 0
    for r in rows:
        if _included(r.keys.get("provider") or ""):
            included += r.cost_total
        else:
            billed += r.cost_total
            unpriced += r.unknown_cost_events
    return {
        "billed_cost": round(billed, 6),
        "included_cost": round(included, 6),
        "unpriced_events": unpriced,
    }


def _cmd_summary(*, days: int | None = None, as_json: bool = False) -> int:
    from openprogram.models.usage.ledger import default_ledger

    try:
        since, until = _since_until(days)
    except ValueError as exc:
        return emit_error(said(exc), as_json=as_json, code=2)

    kw = {"since": since, "until": until}
    totals = default_ledger.query(**kw)
    by_model = default_ledger.query(group_by=["model_id", "provider"], **kw)
    by_kind = default_ledger.query(group_by=["call_kind", "call_label"], **kw)

    tot = totals[0] if totals else None
    split = _split_cost(by_model)
    model_rows = sorted(
        [
            {
                "model": r.keys.get("model_id") or "",
                "provider": r.keys.get("provider") or "",
                "included": _included(r.keys.get("provider") or ""),
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "cache_read_tokens": r.cache_read_tokens,
                "cache_write_tokens": r.cache_write_tokens,
                "total_tokens": r.total_tokens,
                "cost": r.cost_total,
                "unpriced_events": r.unknown_cost_events,
                "events": r.events,
            }
            for r in by_model
        ],
        key=lambda item: item["total_tokens"],
        reverse=True,
    )
    kind_rows = sorted(
        [
            {
                "kind": (
                    f"{r.keys.get('call_kind') or 'direct'}:{r.keys.get('call_label')}"
                    if r.keys.get("call_label")
                    else (r.keys.get("call_kind") or "direct")
                ),
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "total_tokens": r.total_tokens,
                "cost": r.cost_total,
                "events": r.events,
            }
            for r in by_kind
        ],
        key=lambda item: item["total_tokens"],
        reverse=True,
    )

    payload = {
        "days": days,
        "totals": {
            "input_tokens": tot.input_tokens if tot else 0,
            "output_tokens": tot.output_tokens if tot else 0,
            "cache_read_tokens": tot.cache_read_tokens if tot else 0,
            "cache_write_tokens": tot.cache_write_tokens if tot else 0,
            "total_tokens": tot.total_tokens if tot else 0,
            "cost": tot.cost_total if tot else 0.0,
            "cost_known": tot.cost_known if tot else True,
            "unknown_cost_events": tot.unknown_cost_events if tot else 0,
            "events": tot.events if tot else 0,
            **split,
        },
        "by_model": model_rows,
        "by_kind": kind_rows,
    }
    if as_json:
        emit_json(payload)
        return 0

    t = payload["totals"]
    print(tr(f"Total tokens:   {t['total_tokens']:,} (in {t['input_tokens']:,}, out {t['output_tokens']:,}, "
             f"cache_read {t['cache_read_tokens']:,})",
             f"总 token 数：{t['total_tokens']:,}（输入 {t['input_tokens']:,}，输出 {t['output_tokens']:,}，"
             f"缓存读取 {t['cache_read_tokens']:,}）"))
    print(tr(f"Events:         {t['events']}", f"调用次数：  {t['events']}"))
    print(tr(f"Billed cost:    ${t['billed_cost']:.4f}  (included list: ${t['included_cost']:.4f}, unpriced: {t['unpriced_events']})",
             f"计费金额：  ${t['billed_cost']:.4f}（套餐内按 API 价约 ${t['included_cost']:.4f}，"
             f"{t['unpriced_events']} 次调用无价格）"))
    if model_rows:
        print()
        print(format_table(
            [tr("provider/model", "服务商/模型"), tr("tokens", "token 数"), tr("events", "调用次数"), tr("cost", "费用")],
            [
                [
                    f"{r['provider']}/{r['model']}" if r["provider"] else (r["model"] or "-"),
                    f"{r['total_tokens']:,}",
                    str(r["events"]),
                    tr("Included", "套餐内") if r["included"] else f"${r['cost']:.4f}",
                ]
                for r in model_rows
            ],
        ))
    if kind_rows:
        from openprogram.models.usage.event import call_kind_name

        print()
        print(format_table(
            [tr("source", "来源"), tr("tokens", "token 数"), tr("events", "调用次数"), tr("list price", "API 价")],
            [[call_kind_name(r["kind"], int(current() == "zh")), f"{r['total_tokens']:,}", str(r["events"]), f"${r['cost']:.4f}"]
             for r in kind_rows],
        ))
    return 0


def _cmd_trend(*, days: int = 30, bucket: str = "day", group: str | None = None, as_json: bool = False) -> int:
    from openprogram.models.usage.ledger import default_ledger

    if bucket not in ("day", "hour"):
        return emit_error(tr("--bucket must be 'day' or 'hour'", "--bucket 必须是 'day' 或 'hour'"), as_json=as_json, code=2)
    bucket_secs = 86400 if bucket == "day" else 3600
    days = max(1, min(int(days), 366))
    group_by = [bucket] + ([group] if group else [])
    now = time.time()
    now_bucket = int(now // bucket_secs)
    win_since = (now_bucket - (days - 1)) * bucket_secs
    win_until = (now_bucket + 1) * bucket_secs

    rows = default_ledger.query(group_by=group_by, since=win_since, until=win_until)
    points = [
        {
            "bucket": int(r.keys.get(bucket) or 0),
            "ts": int(r.keys.get(bucket) or 0) * bucket_secs,
            **({"group": r.keys.get(group) or ""} if group else {}),
            "input_tokens": r.input_tokens,
            "output_tokens": r.output_tokens,
            "total_tokens": r.total_tokens,
            "cost": r.cost_total,
            "events": r.events,
        }
        for r in rows
    ]
    points.sort(key=lambda item: (item["bucket"], item.get("group", "")))

    if as_json:
        emit_json({"bucket": bucket, "days": days, "group": group or "", "points": points})
        return 0
    if not points:
        print(tr("No usage trend data in window.", "这段时间内没有用量数据。"))
        return 0
    fmt = "%Y-%m-%d" if bucket == "day" else "%Y-%m-%d %H:00"
    headers = [tr("time", "时间"), *([group] if group else []), tr("tokens", "token 数"), tr("events", "调用次数"), tr("cost", "费用")]
    table_rows = []
    for p in points:
        label = time.strftime(fmt, time.localtime(p["ts"]))
        row = [label]
        if group:
            row.append(str(p.get("group") or "-"))
        row.extend([f"{p['total_tokens']:,}", str(p["events"]), f"${p['cost']:.4f}"])
        table_rows.append(row)
    print(format_table(headers, table_rows))
    return 0


def _cmd_harnesses(*, days: int = 30, as_json: bool = False) -> int:
    from openprogram.models.usage.harnesses import report

    clamped = max(1, min(int(days), 92))
    data = report(days=clamped)
    if as_json:
        emit_json(data)
        return 0
    agents = data.get("agents") or []
    if not agents:
        print(tr("No third-party harness usage found.", "没有找到第三方 Harness 的用量。"))
        return 0
    table_rows = [
        [
            str(a.get("agent") or a.get("id") or "?"),
            str(a.get("sessions", 0)),
            f"{int(a.get('total_tokens') or 0):,}",
            f"${float(a.get('cost') or 0.0):.4f}",
        ]
        for a in agents
    ]
    print(format_table(["harness", tr("sessions", "对话数"), tr("tokens", "token 数"), tr("cost", "费用")], table_rows))
    return 0


def _cmd_tuning(*, days: float = 30.0, as_json: bool = False) -> int:
    from openprogram.models.usage.ledger import default_ledger
    from openprogram.runtime.context.token_accounting.tuning import tune

    if not 1 <= days <= 90:
        return emit_error(tr("--days must be in [1, 90]", "--days 必须在 1 到 90 之间"), as_json=as_json, code=2)
    res = tune(days=days, ledger=default_ledger).to_dict()
    if as_json:
        emit_json(res)
        return 0
    for key in sorted(res):
        print(f"{key:<24} {res[key]!r}")
    return 0


def dispatch_usage(args, parser) -> int:
    verb = getattr(args, "usage_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "summary":
        return _cmd_summary(days=getattr(args, "days", None), as_json=as_json)
    if verb == "trend":
        return _cmd_trend(
            days=getattr(args, "days", 30),
            bucket=getattr(args, "bucket", "day"),
            group=getattr(args, "group", None),
            as_json=as_json,
        )
    if verb == "harnesses":
        return _cmd_harnesses(days=getattr(args, "days", 30), as_json=as_json)
    if verb == "tuning":
        return _cmd_tuning(days=getattr(args, "days", 30.0), as_json=as_json)
    parser.print_commands()
    return 2
