"""What an agent may ask the gateway about OpenProgram itself: quotas, accounts, usage, its status line.

After yetone/magpie ``internal/gateway/quotas_scope.go``, ``quota_reset_hint.go``,
``accounts_list.go``, ``agent_accounts.go``, ``effort_accounts.go``,
``usage_api.go``, ``usage_ingest.go``, ``statusline.go`` and
``internal/provider/statusline.go`` (MIT License, Copyright (c) yetone): the
``/v1/magpie/…`` routes, served as ``/gateway/openai/v1/openprogram/…``
(``interfaces/server/routes/gateway_status.py``). Each is made from what
OpenProgram already records:

* the quotas (:func:`quota_cards`) are the provider status's cards
  (``listing/provider_status.py``: each credential's kept limits and its
  last failed read), with when each account last answered a request through
  the gateway (the ledger's ``harness`` calls) and ``last`` on the latest;
  ``kept`` asks no vendor, else the endpoints older than ten minutes are read
  first. The web search's key is told beside them (``search_quota.py``).
* the history (:func:`quota_history`) is ``usage.db``'s ``quota_samples``.
* the accounts (:func:`accounts`) are every credential of every connected
  provider, by its id and the name it is shown by, never a key or a token,
  with the models the gateway serves on it (``?models=1`` ids, ``full`` the
  rows ``/models`` lists), the agents set to use it alone (``agents``,
  ``agent_accounts.py``) and the reasoning levels it turned away within the
  hour (``refused_efforts``, ``auth/held_accounts.py``).
* the usage (:func:`usage_summary`, :func:`usage_requests`) is the usage
  ledger, one row per call; a call through the gateway is ``call_kind
  "harness"`` and its agent the call's label, OpenProgram's own calls are
  told as the agent ``openprogram`` (magpie's own requests are ``magpie``).
  Records an agent reports of calls it made itself (:func:`ingest`) go in
  beside them, marked ``token_source "reported"`` (``?via=reported``); a
  web search a model ran with its provider's own tool is a row of no tokens,
  ``kind "web_search"`` (``search_native.py``).
* the status line (:func:`statusline`) is ``agents/claude_statusline.py``'s
  own line, made from the same ledger, so the two never differ.

OpenProgram's gateway keys are held to no budget, model or account
(``key_scope.py``), so every key the gateway lets in is told all of it, as
magpie tells a key held to nothing; no card is narrowed by a key's scope.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

#: The periods the usage summary and pages read (magpie ``usage.Period``).
PERIODS = ("today", "7d", "30d", "all")
#: How far back the quota history reads at most (magpie ``quotaHistKept``).
HISTORY_DAYS = 45
#: The agent OpenProgram's own calls are told as (magpie ``OwnAgent``).
OWN_AGENT = "openprogram"
#: The ``token_source`` a reported record is kept with (magpie ``SourceReported``).
REPORTED = "reported"
#: The ``token_source``, and the kind told, of a provider's own web search (``search_native.SOURCE``).
SEARCH_KIND = "web_search"


class StatusError(Exception):
    """A request the status routes answer with an error: its HTTP status, code and message."""

    def __init__(self, status: int, code: str, message: str, *, param: Optional[str] = None,
                 index: Optional[int] = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.param, self.index = status, code, message, param, index

    def body(self) -> dict[str, Any]:
        error: dict[str, Any] = {"message": self.message, "type": "invalid_request_error", "code": self.code}
        if self.param is not None:
            error["param"] = self.param
        if self.index is not None:
            error["index"] = self.index
        return {"error": error}


def _db():
    """The ledger's file, which the status line script reads too."""
    return _ledger()._path()


def _ledger():
    from openprogram.models.usage.ledger import default_ledger
    return default_ledger


# Quotas (magpie quotas, quotas_scope.go)

def _served(now: float) -> dict[tuple[str, str], float]:
    from .agents.claude_statusline import _served as served
    return served(_db(), now)


def quota_cards(*, kept: bool = False, now: Optional[float] = None,
                status: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """Every account's and key's quota card: ``kept`` tells what was last
    read and asks no vendor (magpie ``?kept=1``, the status line's); else the
    quota endpoints older than ten minutes are read first."""
    now = time.time() if now is None else now
    if status is None:
        from openprogram.models.listing.provider_status import build_status
        status = build_status(refresh="none" if kept else "stale", now=now)
    from openprogram.models.usage.quota import default_store
    from .agents.claude_statusline import _served_at
    served = _served(now)
    out: list[dict[str, Any]] = []
    for provider in status.get("providers") or []:
        pid = provider["id"]
        ids = set()
        for key in provider.get("keys") or []:
            ids.add(key["credential_id"])
            quota = key.get("quota") or {}
            if not quota.get("limits") and not quota.get("read_error"):
                continue
            out.append({
                "provider": pid, "provider_name": provider.get("label") or pid,
                "account": key["credential_id"], "user": key.get("email") or "",
                "name": key.get("label") or key.get("email") or "", "label": key.get("account") or "",
                "kind": quota.get("kind") or "none", "billing": provider.get("billing"),
                "plan": key.get("plan") or provider.get("plan"),
                "on": bool(provider.get("enabled")) and bool(key.get("enabled", True)),
                "fetched_at": quota.get("fetched_at"), "stale": bool(quota.get("stale")),
                "read_error": quota.get("read_error"), "read_at": quota.get("read_at"),
                "limits": quota.get("limits") or [],
                "last_served_at": _served_at(pid, key["credential_id"], served),
            })
        # what a reply reported for a key no stored credential names (an
        # environment key the adapter couldn't name)
        for report in default_store.reports(pid):
            if report.account in ids or not report.limits:
                continue
            wire = report.wire(now)
            out.append({
                "provider": pid, "provider_name": provider.get("label") or pid, "account": report.account,
                "user": "", "name": "", "label": "", "kind": wire["kind"], "billing": provider.get("billing"),
                "plan": provider.get("plan"), "on": bool(provider.get("enabled")),
                "fetched_at": wire["fetched_at"], "stale": wire["stale"], "read_error": None, "read_at": None,
                "limits": wire["limits"], "last_served_at": _served_at(pid, report.account, served),
            })
    latest = max((c["last_served_at"] for c in out if c["last_served_at"]), default=None)
    for card in out:
        card["last"] = latest is not None and card["last_served_at"] == latest
    return out


def quotas(*, kept: bool = False, now: Optional[float] = None) -> dict[str, Any]:
    """``GET …/openprogram/quotas``: the cards, and the web search key's quota."""
    from .search_quota import search_quotas
    try:
        search = search_quotas(kept_only=kept)
    except Exception:  # noqa: BLE001 - a search key that can't be read is left out
        search = []
    return {"object": "list", "data": quota_cards(kept=kept, now=now), "search": search}


def history_since(days: Any, now: float) -> float:
    """The start of a history ``?days=`` back, :data:`HISTORY_DAYS` at most
    and for anything not a positive number (magpie ``QuotaHistorySince``)."""
    try:
        n = float(days)
    except (TypeError, ValueError):
        n = 0.0
    if not math.isfinite(n) or n <= 0 or n > HISTORY_DAYS:
        n = HISTORY_DAYS
    return now - n * 86400


def _key_names(provider: str) -> dict[str, list[str]]:
    from openprogram.models.listing.provider_status import keys_of
    try:
        return {k["credential_id"]: [k.get("email") or "", k.get("label") or "", k.get("account") or ""]
                for k in keys_of(provider)}
    except Exception:  # noqa: BLE001 - no names: matched by id alone
        return {}


def quota_history(days: Any = None, provider: str = "", user: str = "",
                  now: Optional[float] = None) -> list[dict[str, Any]]:
    """What was left of each account's windows over time (magpie
    ``QuotaHistories``): one series per account and limit, ``provider`` and
    ``user`` (an account's id, email or name) picking one."""
    now = time.time() if now is None else now
    since = history_since(days, now)
    ledger = _ledger()
    limits = ledger.quota_rows()
    meta = {(r["provider"], r["account"], r["limit_key"]): r for r in limits}
    providers = sorted({r["provider"] for r in limits})
    if provider:
        providers = [p for p in providers if p.lower() == provider.strip().lower()]
    wanted = user.strip().lower()
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for pid in providers:
        names = _key_names(pid)
        for sample in ledger.quota_samples(provider=pid, since=since):
            account = sample["account"]
            if wanted and wanted not in {n.lower() for n in [account, *names.get(account, [])] if n}:
                continue
            key = (pid, account, sample["limit_key"])
            series = out.get(key)
            if series is None:
                row = meta.get(key) or {}
                series = out[key] = {
                    "provider": pid, "account": account, "user": (names.get(account) or [""])[0],
                    "limit_key": sample["limit_key"], "label": row.get("label") or sample["limit_key"],
                    "unit": row.get("unit"), "window_minutes": row.get("window_minutes"), "points": []}
            series["points"].append({"t": sample["ts"], "used_fraction": sample["used_fraction"],
                                     "remaining": sample["remaining"]})
    return list(out.values())


# The quota reset hint (magpie quota_reset_hint.go)

def reset_back(provider: str, now: Optional[float] = None) -> Optional[float]:
    """The first known allowance reset of ``provider`` when every account of it
    in use is held at a spent usage window (magpie ``quotaResetBack``): each
    account is back when its last spent window renews, the provider when its
    first account is. ``None`` when any account may answer sooner, or one's
    reset isn't known: an agent is never told to wait for a quota then."""
    now = time.time() if now is None else now
    from openprogram.models.listing.provider_status import in_use, keys_of
    from openprogram.models.usage.quota import KIND_WINDOWED, STATUS_EXHAUSTED, default_store, report_kind
    reports = {r.account: r for r in default_store.reports(provider)}
    try:
        accounts = [k["credential_id"] for k in in_use(keys_of(provider))]
    except Exception:  # noqa: BLE001 - no credential list: the reports alone
        accounts = []
    if not accounts:
        accounts = list(reports)
    back: Optional[float] = None
    for account in accounts:
        report = reports.get(account)
        if report is None or report_kind(report.limits) != KIND_WINDOWED:
            return None
        spent = [lim for lim in report.limits if lim.status == STATUS_EXHAUSTED
                 and lim.limit_key.rsplit(":", 1)[-1] not in ("balance", "key_limit", "credits")]
        if not spent or any(lim.resets_at is None or lim.resets_at <= now for lim in spent):
            return None
        until = max(float(lim.resets_at) for lim in spent)
        back = until if back is None or until < back else back
    return back


def go_duration(seconds: float) -> str:
    """Whole seconds as Go's ``Duration.String`` writes them: ``1h2m3s``, ``4m0s``, ``9s``."""
    total = int(seconds)
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h}h{m}m{s}s"
    if m:
        return f"{m}m{s}s"
    return f"{s}s"


def quota_reset_hint(message: str, back: Optional[float], now: Optional[float] = None) -> str:
    """``message`` with the countdown to ``back`` on OpenProgram's own line
    (magpie ``quotaResetHint``): Claude Code shows the error's text but no
    reset header, so its user learns when the plan's window renews."""
    now = time.time() if now is None else now
    if not message or back is None or back <= now or "(reset after " in message:
        return message
    return f"{message}\nopenprogram: (reset after {go_duration(math.ceil(back - now))})"


def with_reset_hint(error: Any, provider: str, now: Optional[float] = None) -> Any:
    """A gateway error refused for a spent quota, with :func:`quota_reset_hint`
    on its message; any other error as it was."""
    if getattr(error, "status", None) != 429 or not provider:
        return error
    try:
        back = reset_back(provider, now)
    except Exception:  # noqa: BLE001 - no hint is better than no answer
        return error
    told = quota_reset_hint(error.message, back, now)
    if told != error.message:
        error.message = told
        error.args = (told,)
    return error


# Accounts (magpie accounts_list.go)

def _query_yes(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes")


def accounts(provider: str = "", models: str = "") -> list[dict[str, Any]]:
    """Every account and key of every connected provider (magpie
    ``accountsList``), named by its identifiers alone: its credential id, the
    name it is shown by, a sign-in's email, its plan, whether routing may send
    to it. ``models`` ``1`` adds the ids of the models the gateway serves on
    it; ``full`` the rows ``/models`` lists of them, each id ``provider/model``."""
    from openprogram.models.listing.provider_status import connected_providers, is_subscription, keys_of, plan_of
    from .conversion import enabled_model_refs
    from openprogram.models.auth.held_accounts import refused_efforts
    from .agent_accounts import agents_on
    from .model_information import model_object
    full = str(models or "").strip().lower() == "full"
    with_models = full or _query_yes(models)
    rows = enabled_model_refs() if with_models else []
    only = provider.strip().lower()
    out: list[dict[str, Any]] = []
    for row in connected_providers():
        pid = row["id"]
        if only and only != pid.lower():
            continue
        served = [r for r in rows if r.get("provider") == pid]
        for key in keys_of(pid):
            kind = "key" if key.get("kind") in ("api_key", "token") else "account"
            listed: dict[str, Any] = {
                "provider": pid, "provider_name": row.get("label") or pid, "id": key["credential_id"],
                "pin": f"{pid}/{key['credential_id']}", "kind": kind, "label": key.get("account") or "",
                "on": bool(row.get("enabled")) and bool(key.get("enabled", True)),
            }
            agents = agents_on(pid, key["credential_id"])
            if agents:
                listed["agents"] = agents
            refused = refused_efforts(pid, key["credential_id"])
            if refused:
                listed["refused_efforts"] = refused
            if kind == "account" and key.get("email"):
                listed["user"] = key["email"]
            plan = plan_of(pid, [key]) if is_subscription(pid) else None
            if plan:
                listed["plan"] = plan
            if served:
                listed["models"] = ([model_object(r) for r in served] if full
                                    else [r["id"].split("/", 1)[1] for r in served])
            out.append(listed)
    return out


# Usage (magpie usage_api.go)

def period_since(period: str, now: Optional[float] = None) -> tuple[str, Optional[float]]:
    """A ``?period=`` and when it starts, in this computer's days: ``today``,
    ``7d`` and ``30d`` count today as one, ``all`` has no start; another is
    ``30d`` (magpie ``PeriodOf``)."""
    now = time.time() if now is None else now
    period = period if period in PERIODS else "30d"
    if period == "all":
        return period, None
    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    back = {"today": 0, "7d": 6, "30d": 29}[period]
    return period, midnight - back * 86400


def _agent(kind: Optional[str], label: Optional[str]) -> str:
    return (label or "unknown") if kind == "harness" else OWN_AGENT


def _sums(row: Any) -> dict[str, Any]:
    return {"requests": row.events, "input_tokens": row.input_tokens, "output_tokens": row.output_tokens,
            "cache_read_tokens": row.cache_read_tokens, "cache_write_tokens": row.cache_write_tokens,
            "total_tokens": row.total_tokens, "cost": round(row.cost_total, 6), "cost_known": row.cost_known,
            "unpriced_requests": row.unknown_cost_events}


def usage_summary(period: str = "", now: Optional[float] = None) -> dict[str, Any]:
    """The usage of a period as the Usage page sums it (magpie ``usageSummary``):
    the totals, and by agent, provider, model, account and day. Read only;
    what was said in a call is never told."""
    now = time.time() if now is None else now
    period, since = period_since(period, now)
    ledger = _ledger()
    totals = ledger.query(since=since)
    by_agent: dict[str, dict[str, Any]] = {}
    for row in ledger.query(since=since, group_by=["call_kind", "call_label"]):
        agent = _agent(row.keys.get("call_kind"), row.keys.get("call_label"))
        sums = _sums(row)
        into = by_agent.get(agent)
        if into is None:
            by_agent[agent] = {"agent": agent, **sums}
            continue
        for name, value in sums.items():
            if name == "cost_known":
                into[name] = into[name] and value
            elif name == "cost":
                into[name] = round(into[name] + value, 6)
            else:
                into[name] += value
    by_provider = [{"provider": r.keys.get("provider") or "", **_sums(r)}
                   for r in ledger.query(since=since, group_by=["provider"])]
    by_model = [{"provider": r.keys.get("provider") or "", "model": r.keys.get("model_id") or "", **_sums(r)}
                for r in ledger.query(since=since, group_by=["provider", "model_id"])]
    by_account = [{"provider": r.keys.get("provider") or "", "account": r.keys.get("credential_id") or "",
                   **_sums(r)} for r in ledger.query(since=since, group_by=["provider", "credential_id"])]
    by_day = [{"day": datetime.fromtimestamp(int(r.keys.get("day") or 0) * 86400, timezone.utc).strftime("%Y-%m-%d"),
               **_sums(r)} for r in ledger.query(since=since, group_by=["day"])]
    order = lambda rows: sorted(rows, key=lambda r: r["total_tokens"], reverse=True)  # noqa: E731
    return {"object": "usage", "period": period, "since": since, "until": now,
            "totals": _sums(totals[0]) if totals else {},
            "by_agent": order(list(by_agent.values())), "by_provider": order(by_provider),
            "by_model": order(by_model), "by_account": order(by_account), "by_day": by_day}


_ROW_COLUMNS = ("rowid", "event_id", "ts", "call_kind", "call_label", "provider", "model_id", "credential_id",
                "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens",
                "cost_total", "cost_source", "token_source", "first_token_ms", "first_text_ms", "tokens_known")
#: The filters a usage page or feed takes (magpie ``FilterOf``'s that the ledger has).
FILTERS = ("agent", "provider", "model", "kind", "account", "via", "day")


def _filter_sql(query: Mapping[str, Any]) -> tuple[list[str], list[Any], dict[str, str]]:
    """The WHERE clauses of a page's filters, and the filters it named."""
    where: list[str] = []
    args: list[Any] = []
    named = {k: str(query.get(k) or "").strip() for k in FILTERS if str(query.get(k) or "").strip()}
    agent = named.get("agent")
    if agent:
        if agent.lower() == OWN_AGENT:
            where.append("call_kind != 'harness'")
        else:
            where.append("call_kind = 'harness' AND call_label = ?")
            args.append(agent)
    if named.get("provider"):
        where.append("provider = ?")
        args.append(named["provider"])
    model = named.get("model")
    if model:
        if "/" in model:
            pid, _, mid = model.partition("/")
            where.append("((provider = ? AND model_id = ?) OR model_id = ?)")
            args += [pid, mid, model]
        else:
            where.append("model_id = ?")
            args.append(model)
    if named.get("kind") == SEARCH_KIND:
        where.append("token_source = ?")
        args.append(SEARCH_KIND)
    elif named.get("kind"):
        where.append("call_kind = ?")
        args.append(named["kind"])
    if named.get("account"):
        where.append("credential_id = ?")
        args.append(named["account"])
    via = named.get("via")
    if via == REPORTED:
        where.append("token_source = ?")
        args.append(REPORTED)
    elif via == "gateway":
        where.append("call_kind = 'harness' AND COALESCE(token_source, '') != ?")
        args.append(REPORTED)
    elif via == OWN_AGENT:
        where.append("call_kind != 'harness'")
    if named.get("day"):
        try:
            start = datetime.strptime(named["day"], "%Y-%m-%d").timestamp()
        except ValueError as exc:
            raise StatusError(400, "invalid_day", "day is a date, YYYY-MM-DD", param="day") from exc
        where.append("ts >= ? AND ts < ?")
        args += [start, start + 86400]
    return where, args, named


def _row(r: Mapping[str, Any]) -> dict[str, Any]:
    from .trace import stamp
    kind = r["call_kind"]
    via = REPORTED if r["token_source"] == REPORTED else ("gateway" if kind == "harness" else OWN_AGENT)
    out = {"id": r["event_id"], "time": stamp(r["ts"]), "ts": r["ts"], "agent": _agent(kind, r["call_label"]),
           "kind": SEARCH_KIND if r["token_source"] == SEARCH_KIND else kind, "provider": r["provider"],
           "model": r["model_id"], "account": r["credential_id"] or "",
           "in": r["input_tokens"], "out": r["output_tokens"], "cache_read": r["cache_read_tokens"],
           "cache_write": r["cache_write_tokens"], "total": r["total_tokens"],
           "tokens_known": bool(r["tokens_known"]), "cost": r["cost_total"],
           "cost_known": (r["cost_source"] or "unknown") != "unknown", "via": via}
    if r["first_token_ms"] is not None:
        out["ttft_ms"] = r["first_token_ms"]
    if r["first_text_ms"] is not None:
        out["first_text_ms"] = r["first_text_ms"]
    return out


def _filter_tag(named: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(named, sort_keys=True).encode()).hexdigest()[:8]


def usage_requests(query: Mapping[str, Any], now: Optional[float] = None) -> dict[str, Any]:
    """The calls a page at a time, newest first (magpie ``usageRequests``):
    ``period``, ``offset``, ``limit`` (100, at most 1000) and the
    :data:`FILTERS`. With ``cursor`` they are told as changes after it
    instead (magpie ``usageFeed``): ``start`` reads them all, ``now`` is the
    cursor of this moment, oldest first, ``limit`` (500, at most 5000) a read."""
    if "cursor" in query:
        return _feed(str(query.get("cursor") or ""), query)
    now = time.time() if now is None else now
    period, since = period_since(str(query.get("period") or ""), now)
    try:
        offset = max(0, int(query.get("offset") or 0))
        limit = int(query.get("limit") or 100)
    except ValueError as exc:
        raise StatusError(400, "invalid_page", "offset and limit are whole numbers") from exc
    limit = min(max(limit, 1), 1000)
    where, args, named = _filter_sql(query)
    if since is not None:
        where.append("ts >= ?")
        args.append(since)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with _ledger().read() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM usage_events{clause}", args).fetchone()[0]
        rows = conn.execute(f"SELECT {', '.join(_ROW_COLUMNS)} FROM usage_events{clause} "
                            "ORDER BY ts DESC, rowid DESC LIMIT ? OFFSET ?", [*args, limit, offset]).fetchall()
    return {"object": "list", "period": period, "offset": offset, "limit": limit, "total": total,
            "filters": named, "data": [_row(r) for r in rows]}


def _feed(cursor: str, query: Mapping[str, Any]) -> dict[str, Any]:
    try:
        limit = int(query.get("limit") or 500)
    except ValueError as exc:
        raise StatusError(400, "invalid_page", "limit is a whole number") from exc
    limit = min(max(limit, 1), 5000)
    where, args, named = _filter_sql(query)
    tag = _filter_tag(named)
    with _ledger().read() as conn:
        top = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM usage_events").fetchone()[0]
        if cursor == "now":
            return {"object": "feed", "cursor": f"{top}.{tag}", "rows": [], "gone": [], "more": False}
        if cursor == "start":
            after = 0
        else:
            raw, _, was = cursor.partition(".")
            try:
                after = int(raw)
            except ValueError:
                after = -1
            if after < 0 or not was:
                raise StatusError(400, "cursor_invalid", "the cursor isn't one this feed gave: read from "
                                  "cursor=start or cursor=now", param="cursor")
            if was != tag:
                raise StatusError(400, "cursor_filter_changed", "the cursor was given for other filters: "
                                  "read again from cursor=start or cursor=now", param="cursor")
        clause = " AND ".join(["rowid > ?", *where])
        rows = conn.execute(f"SELECT {', '.join(_ROW_COLUMNS)} FROM usage_events WHERE {clause} "
                            "ORDER BY rowid LIMIT ?", [after, *args, limit + 1]).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    last = rows[-1]["rowid"] if rows else (after if more else max(after, top))
    return {"object": "feed", "cursor": f"{last}.{tag}", "rows": [_row(r) for r in rows], "gone": [],
            "more": more}


# Reported usage (magpie usage_ingest.go)

#: The most one post may carry, in bytes and records.
INGEST_MAX_BODY = 32 << 20
INGEST_MAX_RECORDS = 5000
#: The most of any token count one call may say: more than any model's window.
INGEST_MAX_TOKENS = 100_000_000
#: The longest a call may say it took: a day, in ms.
INGEST_MAX_MILLIS = 24 * 3600 * 1000
#: The most one call may say it cost, in USD.
INGEST_MAX_COST = 10_000.0
#: The longest a name (agent, provider, model, rid…) may be.
INGEST_MAX_TEXT = 256
#: How far ahead of this computer's clock a call may be dated.
INGEST_FUTURE_S = 3600.0
#: The earliest a call may be dated: 2000-01-01T00:00:00Z.
INGEST_EARLIEST = 946684800.0
#: The fields a reported record may carry (magpie ``ingestFields``).
INGEST_FIELDS = ("t", "agent", "provider", "model", "req", "served", "in", "out", "cache_read", "cache_write",
                 "cache_write_1h", "reasoning", "ms", "ttft_ms", "first_text_ms", "flow_ms", "status", "rid",
                 "cost", "effort", "session", "err")


def _fault(index: int, field: str, message: str) -> StatusError:
    where = f"record {index}: " if index >= 0 else ""
    return StatusError(400, "invalid_record", f"{where}{field}: {message}", param=field,
                       index=index if index >= 0 else None)


def _parse_time(value: str) -> float:
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Python reads at most microseconds: a longer fraction is cut
    head, dot, rest = text.partition(".")
    if dot:
        digits = len(rest) - len(rest.lstrip("0123456789"))
        text = f"{head}.{rest[:min(digits, 6)]}{rest[digits:]}"
    when = datetime.fromisoformat(text)
    if when.tzinfo is None or "T" not in value.upper():
        raise ValueError("no zone")
    return when.timestamp()


def parse_reported(index: int, raw: Any, now: float) -> dict[str, Any]:
    """One reported record, field by field, so what is wrong with it is said
    by the field's name (magpie ``parseReported``)."""
    if not isinstance(raw, dict):
        raise _fault(index, "record", "not a JSON object")
    for name in sorted(raw):
        if name not in INGEST_FIELDS:
            raise _fault(index, name, "not a field a reported record takes (" + ", ".join(INGEST_FIELDS) + ")")

    def text(name: str, need: bool) -> str:
        value = raw.get(name)
        if value is None:
            if need:
                raise _fault(index, name, "required")
            return ""
        if not isinstance(value, str):
            raise _fault(index, name, "must be a string")
        value = value.strip()
        if need and not value:
            raise _fault(index, name, "required")
        if name != "err" and len(value) > INGEST_MAX_TEXT:
            raise _fault(index, name, f"longer than {INGEST_MAX_TEXT} characters")
        if name != "err" and any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
            raise _fault(index, name, "has a control character")
        return value

    def whole(name: str, most: int, need: bool = False) -> int:
        value = raw.get(name)
        if value is None:
            if need:
                raise _fault(index, name, "required")
            return 0
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _fault(index, name, "must be a number")
        if isinstance(value, float) and not value.is_integer():
            raise _fault(index, name, "must be a whole number")
        value = int(value)
        if value < 0:
            raise _fault(index, name, "must not be negative")
        if value > most:
            raise _fault(index, name, f"over {most}, more than one call can be")
        return value

    rec: dict[str, Any] = {name: text(name, True) for name in ("rid", "agent", "provider", "model")}
    for name in ("req", "served", "effort", "session", "err"):
        rec[name] = text(name, False)
    rec["err"] = rec["err"][:4096]
    if raw.get("t") is None:
        raise _fault(index, "t", "required")
    if not isinstance(raw["t"], str):
        raise _fault(index, "t", "must be an RFC 3339 time, as a string")
    try:
        when = _parse_time(raw["t"])
    except ValueError as exc:
        raise _fault(index, "t", "must be an RFC 3339 time (2026-10-13T08:00:00Z)") from exc
    if when > now + INGEST_FUTURE_S:
        raise _fault(index, "t", "is in the future")
    if when < INGEST_EARLIEST:
        raise _fault(index, "t", "is before 2000-01-01T00:00:00Z, the earliest a call may be dated")
    rec["t"] = when
    for name in ("in", "out", "cache_read", "cache_write", "cache_write_1h", "reasoning"):
        rec[name] = whole(name, INGEST_MAX_TOKENS)
    if rec["cache_write_1h"] > rec["cache_write"]:
        raise _fault(index, "cache_write_1h", "more than cache_write, which counts it")
    rec["ms"] = whole("ms", INGEST_MAX_MILLIS)
    rec["ttft_ms"] = whole("ttft_ms", INGEST_MAX_MILLIS)
    rec["first_text_ms"] = whole("first_text_ms", INGEST_MAX_MILLIS)
    has_ms = raw.get("ms") is not None
    if has_ms and rec["first_text_ms"] > rec["ms"]:
        raise _fault(index, "first_text_ms", "after ms, the end of the call it is in")
    if rec["ttft_ms"] > 0 and rec["first_text_ms"] > 0 and rec["first_text_ms"] < rec["ttft_ms"]:
        raise _fault(index, "first_text_ms", "before ttft_ms: the first text is content too, so it can't come "
                                             "before the first content")
    rec["flow_ms"] = whole("flow_ms", INGEST_MAX_MILLIS)
    if has_ms and rec["flow_ms"] > rec["ms"] * 10 // 8 + 1:
        raise _fault(index, "flow_ms", "over ms×10/8: the content took longer to come than the call took")
    status = whole("status", 599, need=True)
    if status < 100:
        raise _fault(index, "status", "must be an HTTP status, 100 to 599")
    rec["status"] = status
    rec["counted"] = any(raw.get(k) is not None for k in ("in", "out", "cache_read", "cache_write"))
    rec["cost"] = None
    if raw.get("cost") is not None:
        cost = raw["cost"]
        if isinstance(cost, bool) or not isinstance(cost, (int, float)):
            raise _fault(index, "cost", "must be a number of USD")
        if not math.isfinite(cost) or cost < 0:
            raise _fault(index, "cost", "must not be negative")
        if cost > INGEST_MAX_COST:
            raise _fault(index, "cost", f"over {INGEST_MAX_COST:g} USD, more than one call can cost")
        rec["cost"] = float(cost)
    return rec


def parse_ingest(body: bytes, now: float) -> list[dict[str, Any]]:
    """A post's records: one object, or an array of them; the first bad one
    is the answer (magpie ``parseIngest``)."""
    text = body.strip()
    if text[:1] == b"[":
        try:
            raws = json.loads(text)
        except ValueError as exc:
            raise _fault(-1, "body", f"not a JSON array of records: {exc}") from exc
        if not raws:
            raise _fault(-1, "body", "the array has no records")
        if len(raws) > INGEST_MAX_RECORDS:
            raise _fault(-1, "body", f"{len(raws)} records: send at most {INGEST_MAX_RECORDS} a post")
    elif text[:1] == b"{":
        try:
            raws = [json.loads(text)]
        except ValueError as exc:
            raise _fault(-1, "body", f"not a JSON record: {exc}") from exc
    else:
        raise _fault(-1, "body", "send a JSON record, or an array of them")
    return [parse_reported(i, raw, now) for i, raw in enumerate(raws)]


def _event_id(rid: str) -> str:
    return "reported-" + hashlib.sha256(rid.encode("utf-8")).hexdigest()[:32]


def _priced(rec: dict[str, Any]) -> tuple[dict[str, float], str]:
    """A record's cost: what it said, else OpenProgram's price of its model, else unknown."""
    zero = {"cost_input": 0.0, "cost_output": 0.0, "cost_cache_read": 0.0, "cost_cache_write": 0.0,
            "cost_total": 0.0}
    if rec["cost"] is not None:
        return {**zero, "cost_total": rec["cost"]}, "provider_reported"
    try:
        from openprogram.models.providers.catalog.models import get_model
        from openprogram.models.providers.types import Usage
        from openprogram.models.usage.recorder import _cost_from_model
        model = get_model(rec["provider"], rec["model"])
        if model is None:
            return zero, "unknown"
        usage = Usage(input=rec["in"], output=rec["out"], cache_read=rec["cache_read"],
                      cache_write=rec["cache_write"], tokens_reported=True)
        return _cost_from_model(model, usage)
    except Exception:  # noqa: BLE001 - a model that can't be priced is unknown
        return zero, "unknown"


def ingest(body: bytes, now: Optional[float] = None) -> dict[str, Any]:
    """Write the calls an agent made itself into the ledger beside the
    gateway's (magpie ``usageIngest``): counted in the totals, told apart as
    ``via=reported``. A record's ``rid`` is kept as its event's id, so one
    already reported is skipped, after a restart too. A record with no cost is
    priced at OpenProgram's prices. A batch is all or nothing: one bad record
    raises :class:`StatusError` naming it and its field, and none is written.
    The ledger keeps a call's tokens, cost and times to first content and
    text; its ``session``, ``status``, ``err`` and the other fields are
    checked and not kept (the ledger's sessions are OpenProgram's own)."""
    from openprogram.models.usage.event import UsageEvent
    now = time.time() if now is None else now
    records = parse_ingest(body, now)
    ids = [_event_id(r["rid"]) for r in records]
    ledger = _ledger()
    with ledger.read() as conn:
        known: set[str] = set()
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            known |= {row[0] for row in conn.execute(
                f"SELECT event_id FROM usage_events WHERE event_id IN ({', '.join('?' for _ in chunk)})", chunk)}
    events, results = [], []
    for index, (rec, event_id) in enumerate(zip(records, ids)):
        if event_id in known:
            results.append({"index": index, "rid": rec["rid"], "status": "skipped"})
            continue
        known.add(event_id)
        cost, source = _priced(rec)
        counts = (rec["in"], rec["out"], rec["cache_read"], rec["cache_write"])
        events.append(UsageEvent(
            event_id=event_id, ts=rec["t"], call_kind="harness", call_label=rec["agent"],
            provider=rec["provider"], model_id=rec["model"], input_tokens=rec["in"], output_tokens=rec["out"],
            cache_read_tokens=rec["cache_read"], cache_write_tokens=rec["cache_write"], total_tokens=sum(counts),
            tokens_known=rec["counted"],
            token_source=REPORTED, cost_source=source,
            first_token_ms=rec["ttft_ms"] or None, first_text_ms=rec["first_text_ms"] or None, **cost))
        results.append({"index": index, "rid": rec["rid"], "status": "accepted"})
    if events:
        ledger.append_many(events)
    accepted = sum(1 for r in results if r["status"] == "accepted")
    return {"accepted": accepted, "skipped": len(results) - accepted, "records": results}


# The status line (magpie statusline.go)

def statusline(model: str = "", only: Iterable[str] = (), now: Optional[float] = None) -> dict[str, Any]:
    """The line Claude Code's status line shows, as the status line script
    prints it (``agents/claude_statusline.py``), and the cards it shows."""
    from .agents import claude_statusline as line
    now = time.time() if now is None else now
    only = [o for o in only if o and o.strip()]
    made = line.read(_db(), now)
    text = line.line(made["rows"], model, only, now, served=made["served"], names=made["names"])
    shown = line.cards(made["rows"], model, only, served=made["served"], names=made["names"])
    accounts = []
    for card in shown:
        windows = []
        for w in card["windows"]:
            resets = w.get("resets_at")
            started = resets is not None and float(resets) <= now
            windows.append({"name": w.get("label") or w.get("limit_key"), "limit_key": w.get("limit_key"),
                            "used_fraction": 0.0 if started else w.get("used_fraction"),
                            "window_minutes": w.get("window_minutes"), "resets_at": resets})
        accounts.append({"provider": card["provider"], "account": card["account"], "name": card["name"],
                         "last_served_at": card["last_served_at"], "last": card["last"], "windows": windows})
    return {"text": text, "model": model, "accounts": accounts}


__all__ = ["OWN_AGENT", "PERIODS", "StatusError", "accounts", "go_duration", "ingest", "parse_ingest",
           "parse_reported", "quota_cards", "quota_history", "quota_reset_hint", "quotas", "reset_back",
           "statusline", "usage_requests", "usage_summary", "with_reset_hint"]
