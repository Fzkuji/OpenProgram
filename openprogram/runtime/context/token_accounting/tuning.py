"""The settings that would have cost the user's own calls the fewest tokens.

Two settings trade tokens against each other in ways that depend on how one
person works: the share of the window automatic compaction runs at
(``context.auto_compact_percent``, at the latest at
``context.auto_compact_token_limit``), and how long an Anthropic prompt cache
lives (``models.prompt_cache_ttl``). Compacting sooner reads less on every
call but pays for more summaries and for reading back what they left out;
an hour's cache costs more to write and pays off only for someone who comes
back to a conversation after more than five minutes.

:func:`tune` replays each setting on the user's own calls of the period
from the usage ledger: the same conversations, growing by the same amounts
at the same times, compacted or read from the cache as the setting would
have had them. What it answers holds for this user only.

Tokens are weighed by what the model's vendor charges for them against a
plain input token (the catalog's prices, else the vendor's usual ratios),
which is what both a subscription's quota and an API bill count. A setting
is advised only when it saves at least :data:`SAME_COST` of the period.

The same history says how often a resting conversation's five-minute cache
is worth reading once more to keep it (:func:`refreshes_for`), which
``conversation/cache_refresh.py`` does.

After magpie's tune (yetone/magpie, MIT).
"""
from __future__ import annotations

import math
import statistics
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from openprogram.models.usage.event import (
    CALL_KIND_CHAT,
    CALL_KIND_EXEC,
    CALL_KIND_SUBAGENT,
)
from openprogram.runtime.context.token_accounting.budget import output_reserve_for

# The calls a conversation is made of; compactions, titles and the like
# are the replay's own business.
TURN_KINDS = (CALL_KIND_CHAT, CALL_KIND_EXEC, CALL_KIND_SUBAGENT)
# Fewer calls than this say too little about a habit.
MIN_CALLS = 50
# A prompt that drops to under this share of the one before, from at least
# DROP_FROM tokens, was compacted.
DROP_SHARE = 0.6
DROP_FROM = 20_000
# The calls after a compaction its rework (what is read back) is counted over.
REWORK_CALLS = 10
# Settings within this share of each other cost the same; a change is
# advised only when it saves at least this much.
SAME_COST = 0.03
# The compaction shares tried, in percent of the window.
PERCENTS = tuple(range(50, 96, 5))
FIVE_MINUTES_S = 300
HOUR_S = 3600
# A five-minute cache is refreshed this long after the request that last read
# it, and for this long after the conversation came to rest.
REFRESH_EVERY_S = 270
REFRESH_FOR_S = 1800
# Fewer pauses than this say too little about when the user comes back.
MIN_PAUSES = 20
# The cache lifetime applies to these APIs (explicit cache markers).
CACHE_LIFETIME_APIS = frozenset({"anthropic-messages", "bedrock-converse-stream"})

#: Ordered occupancy bands for CLM-Epoch budget awareness and compaction.
OccupancyBand = Literal["normal", "soft_warn", "soft_commit", "hard_compact"]
OCCUPANCY_BANDS: tuple[OccupancyBand, ...] = (
    "normal",
    "soft_warn",
    "soft_commit",
    "hard_compact",
)
#: Default minimum share of the hard compaction limit reserved as intra-turn headroom.
INTRA_TURN_MIN_HEADROOM_SHARE = 0.10
#: Default multiplier applied to max(last 3 step growths) for burst safety margin.
INTRA_TURN_RECENT_STEP_MULTIPLIER = 2.0
#: Number of recent step sizes inspected when computing burst safety margin.
INTRA_TURN_RECENT_STEP_WINDOW = 3


@dataclass(frozen=True)
class CLMBudgetSnapshot:
    """Single-source-of-truth CLM-Epoch budget thresholds and occupancy state."""

    tokens: int
    window: int
    soft_warn: int
    soft_commit: int
    hard_compact: int
    band: OccupancyBand
    occupancy_ratio: float
    headroom_to_hard: int
    safety_margin: int
    urgent: bool


@dataclass(frozen=True)
class CLMCompactionStats:
    """Observed CLM self-commit vs harness compaction telemetry over a period."""

    clm_epoch_commits: int = 0
    harness_compactions: int = 0
    self_commit_share: float = 0.0
    tokens_saved_clm: int = 0
    tokens_saved_harness: int = 0
    unexpected_breaks: int = 0


@dataclass(frozen=True)
class Call:
    """One model call of a conversation, as the replay sees it."""

    ts: float
    stream: str  # the conversation it is in
    model: str  # "provider/model_id"
    api: str
    prompt: int  # all of it: input, cache read and cache write
    out: int
    turn: str = ""  # the execution it is made in: calls of one are not a pause


def calls_from(rows: Iterable[dict]) -> list[Call]:
    """The ledger's rows as calls, leaving out those with no prompt."""
    out: list[Call] = []
    for r in rows:
        prompt = (r.get("input_tokens") or 0) + (r.get("cache_read_tokens") or 0) + (
            r.get("cache_write_tokens") or 0
        )
        if prompt <= 0 or not r.get("session_id"):
            continue
        out.append(Call(
            ts=float(r["ts"]),
            stream=str(r["session_id"]),
            model=f"{r.get('provider') or ''}/{r.get('model_id') or ''}",
            api=str(r.get("api") or ""),
            prompt=int(prompt),
            out=int(r.get("output_tokens") or 0),
            turn=str(r.get("execution_id") or ""),
        ))
    return out


@dataclass(frozen=True)
class Weights:
    """What a vendor charges for each kind of token against one of plain input."""

    read: float
    write: float
    write_hour: float
    out: float


ANTHROPIC_WEIGHTS = Weights(read=0.1, write=1.25, write_hour=2.0, out=5.0)
OTHER_WEIGHTS = Weights(read=0.1, write=1.0, write_hour=1.0, out=8.0)

Weigh = Callable[[str, str], Weights]  # (model, api) -> weights


def weights_for(model: str, api: str) -> Weights:
    """The catalog's prices as ratios to input, else the vendor's usual ones.
    Only Anthropic's API charges more for an hour's cache write (twice input)."""
    usual = ANTHROPIC_WEIGHTS if api in CACHE_LIFETIME_APIS else OTHER_WEIGHTS
    try:
        from openprogram.models.providers.catalog.models import get_model

        provider, _, model_id = model.partition("/")
        found = get_model(provider, model_id)
    except Exception:
        found = None
    cost = found.cost if found is not None else None
    if cost is None or not cost.input:
        return usual

    def ratio(price: float | None, fallback: float) -> float:
        return price / cost.input if price is not None else fallback

    write = ratio(cost.cache_write, usual.write)
    return Weights(
        read=ratio(cost.cache_read, usual.read),
        write=write,
        write_hour=usual.write_hour if api in CACHE_LIFETIME_APIS else write,
        out=ratio(cost.output, usual.out),
    )


@dataclass
class Facts:
    """What the replay found of the user's habits, said beside the advice."""

    calls: int = 0
    conversations: int = 0
    compactions: int = 0
    peak: int = 0  # the median prompt a compaction was made at
    after: int = 0  # the median prompt right after one
    growth: int = 0  # the median a prompt grows by from one call to the next
    rework: int = 0  # what a compaction costs to read back, in the calls after it
    quick: float = 0.0  # of the gaps between calls, the share under 5 minutes
    pause: float = 0.0  # between 5 minutes and an hour
    away: float = 0.0  # over an hour


@dataclass(frozen=True)
class Point:
    """One setting tried, and what the period would have cost with it."""

    percent: int
    cost: float
    compactions: int


@dataclass
class CompactionAdvice:
    """The compaction share advised for one model."""

    model: str
    window: int
    current: int
    best: int
    cost: float  # the period's weighted tokens with ``current``
    low: float  # with ``best``
    curve: list[Point] = field(default_factory=list)
    facts: Facts = field(default_factory=Facts)
    limit: int = 0  # the token limit ``current`` runs with, 0 for none


@dataclass
class CacheAdvice:
    """The prompt cache lifetime advised for the calls it applies to."""

    current: str
    best: str
    cost: float
    low: float
    five_minutes: float
    one_hour: float
    facts: Facts = field(default_factory=Facts)


@dataclass
class Tuning:
    days: float
    compaction: list[CompactionAdvice] = field(default_factory=list)
    cache: CacheAdvice | None = None
    clm: CLMCompactionStats | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _median(xs: Sequence[int]) -> int:
    return int(statistics.median_low(xs)) if xs else 0


def _compacted(prev: int, cur: int) -> bool:
    return prev >= DROP_FROM and cur < DROP_SHARE * prev


def streams(calls: Iterable[Call]) -> list[list[Call]]:
    """Calls grouped by conversation, each oldest first."""
    by: dict[str, list[Call]] = defaultdict(list)
    for c in calls:
        by[c.stream].append(c)
    return [sorted(by[k], key=lambda c: c.ts) for k in sorted(by)]


def observe(ss: list[list[Call]]) -> Facts:
    """How the conversations grow, what their compactions came to, and how
    long the user leaves between calls."""
    f = Facts()
    peaks: list[int] = []
    afters: list[int] = []
    growths: list[int] = []
    reworks: list[int] = []
    gaps = quick = pause = 0
    for s in ss:
        f.conversations += 1
        f.calls += len(s)
        grew: list[int] = []
        cuts: list[int] = []
        for i in range(1, len(s)):
            gaps += 1
            gap = s[i].ts - s[i - 1].ts
            quick += gap <= FIVE_MINUTES_S
            pause += FIVE_MINUTES_S < gap <= HOUR_S
            if _compacted(s[i - 1].prompt, s[i].prompt):
                peaks.append(s[i - 1].prompt)
                afters.append(s[i].prompt)
                cuts.append(i)
            elif s[i].prompt >= s[i - 1].prompt:
                grew.append(s[i].prompt - s[i - 1].prompt)
        growths.extend(grew)
        usual = _median(grew)
        # what the calls after a compaction read back beyond the usual
        # growth: the files and results the summary left out
        for at in cuts:
            end = at + REWORK_CALLS
            if end >= len(s) or any(
                _compacted(s[j - 1].prompt, s[j].prompt) for j in range(at + 1, end + 1)
            ):
                continue
            reworks.append(max(0, s[end].prompt - s[at].prompt - REWORK_CALLS * usual))
    f.compactions = len(peaks)
    f.peak, f.after = _median(peaks), _median(afters)
    f.growth, f.rework = _median(growths), _median(reworks)
    if gaps:
        f.quick, f.pause = quick / gaps, pause / gaps
        f.away = 1 - f.quick - f.pause
    return f


def replay_compaction(
    ss: list[list[Call]], threshold: int, after: int, base: int, rework: int,
    w: Weights, write: float,
) -> tuple[float, int]:
    """What the conversations would have cost compacting past ``threshold``,
    and how many compactions that makes. Each prompt grows by what it grew
    by, the recorded compactions left out; a compaction reads the whole
    prompt and writes a summary (``after`` less ``base``, as output), the
    next call writes the summary to the cache and the ones after read back
    ``rework``."""
    cost, made = 0.0, 0
    summary = max(0, after - base)
    for s in ss:
        ctx = s[0].prompt
        cost += ctx * write + s[0].out * w.out
        for i in range(1, len(s)):
            grew = s[i].prompt - s[i - 1].prompt
            if grew < 0 or _compacted(s[i - 1].prompt, s[i].prompt):
                grew = 0
            if ctx + grew > threshold and ctx > after:
                cost += ctx * w.read + summary * w.out + (summary + rework) * write
                ctx = after + rework
                made += 1
            cost += ctx * w.read + grew * write + s[i].out * w.out
            ctx += grew
    return cost, made


def _threshold(percent: int, window: int, limit: int = 0) -> int:
    """The prompt automatic compaction runs at for ``percent`` of ``window``,
    at the latest at ``limit`` tokens, 0 for none (the engine counts the
    reply's reserve in both)."""
    at = int(percent / 100 * window)
    return (min(at, limit) if limit else at) - output_reserve_for(window)


def hard_compact_tokens(
    window: int,
    *,
    auto_compact_pct: float | None = None,
    token_limit: int | None = None,
    output_reserve: int | None = None,
    include_output_reserve: bool = True,
) -> int:
    """Effective hard automatic compaction threshold in tokens for ``window``.

    When ``include_output_reserve`` is True (default), returns the total-window
    occupancy threshold matching ``settings.auto_compact_tokens(window)`` and
    ``DefaultContextEngine.should_auto_compact``. When False, subtracts
    :func:`output_reserve_for` so callers comparing raw prompt input tokens
    exclude the reply reserve.

    Passing ``auto_compact_pct`` overrides live settings (matching
    ``DefaultContextEngine(auto_compact_pct=...)``); ``token_limit`` applies on
    top only when explicitly given alongside it.
    """
    if window <= 0:
        return 0
    if auto_compact_pct is not None:
        pct = max(0.0, min(1.0, float(auto_compact_pct)))
        raw = int(window * pct)
        if token_limit is not None and token_limit > 0:
            raw = min(raw, int(token_limit))
    else:
        from openprogram.state.settings import setting_value

        pct_int = int(setting_value("context.auto_compact_percent"))
        share = window * pct_int // 100
        limit = (
            int(token_limit)
            if token_limit is not None
            else int(setting_value("context.auto_compact_token_limit") or 0)
        )
        raw = min(share, limit) if limit > 0 else share
    if not include_output_reserve:
        return max(0, raw - output_reserve_for(window, output_reserve))
    return max(0, raw)


def _clm_ratios(
    *,
    warn_ratio: float | None = None,
    commit_ratio: float | None = None,
) -> tuple[float, float]:
    from openprogram.state.settings import clm_compaction_settings

    overrides: dict[str, Any] = {}
    if warn_ratio is not None:
        overrides["clm_soft_warn_ratio"] = warn_ratio
    if commit_ratio is not None:
        overrides["clm_soft_commit_ratio"] = commit_ratio
    cfg = clm_compaction_settings(overrides=overrides or None)
    return cfg.clm_soft_warn_ratio, cfg.clm_soft_commit_ratio


def _clm_threshold_pair(
    window: int,
    *,
    warn_ratio: float | None = None,
    commit_ratio: float | None = None,
    auto_compact_pct: float | None = None,
    token_limit: int | None = None,
    output_reserve: int | None = None,
    include_output_reserve: bool = True,
) -> tuple[int, int, int]:
    """Return ``(soft_warn, soft_commit, hard_compact)`` strictly ordered when ``hard > 0``."""
    hard = hard_compact_tokens(
        window,
        auto_compact_pct=auto_compact_pct,
        token_limit=token_limit,
        output_reserve=output_reserve,
        include_output_reserve=include_output_reserve,
    )
    if hard <= 0:
        return 0, 0, 0
    w_ratio, c_ratio = _clm_ratios(warn_ratio=warn_ratio, commit_ratio=commit_ratio)
    commit = int(hard * c_ratio)
    warn = int(hard * w_ratio)
    if hard >= 4:
        commit = max(2, min(hard - 1, commit))
        warn = max(1, min(commit - 1, warn))
    else:
        commit = min(hard, commit)
        warn = min(commit, warn)
    return warn, commit, hard


def soft_warn_tokens(
    window: int,
    *,
    ratio: float | None = None,
    auto_compact_pct: float | None = None,
    token_limit: int | None = None,
    output_reserve: int | None = None,
    include_output_reserve: bool = True,
) -> int:
    """Token threshold where the first CLM-Epoch budget awareness cue fires."""
    warn, _commit, _hard = _clm_threshold_pair(
        window,
        warn_ratio=ratio,
        auto_compact_pct=auto_compact_pct,
        token_limit=token_limit,
        output_reserve=output_reserve,
        include_output_reserve=include_output_reserve,
    )
    return warn


def soft_commit_tokens(
    window: int,
    *,
    ratio: float | None = None,
    auto_compact_pct: float | None = None,
    token_limit: int | None = None,
    output_reserve: int | None = None,
    include_output_reserve: bool = True,
) -> int:
    """Token threshold where the stronger CLM-Epoch commit cue fires."""
    _warn, commit, _hard = _clm_threshold_pair(
        window,
        commit_ratio=ratio,
        auto_compact_pct=auto_compact_pct,
        token_limit=token_limit,
        output_reserve=output_reserve,
        include_output_reserve=include_output_reserve,
    )
    return commit


def occupancy_band(
    tokens: int,
    window: int,
    *,
    warn_ratio: float | None = None,
    commit_ratio: float | None = None,
    auto_compact_pct: float | None = None,
    token_limit: int | None = None,
    output_reserve: int | None = None,
    include_output_reserve: bool = True,
) -> OccupancyBand:
    """Classify ``tokens`` inside ``window`` into ``normal``, ``soft_warn``,
    ``soft_commit``, or ``hard_compact``."""
    if window <= 0 or tokens <= 0:
        return "normal"
    warn, commit, hard = _clm_threshold_pair(
        window,
        warn_ratio=warn_ratio,
        commit_ratio=commit_ratio,
        auto_compact_pct=auto_compact_pct,
        token_limit=token_limit,
        output_reserve=output_reserve,
        include_output_reserve=include_output_reserve,
    )
    if hard <= 0:
        return "normal"
    if tokens >= hard:
        return "hard_compact"
    if tokens >= commit:
        return "soft_commit"
    if tokens >= warn:
        return "soft_warn"
    return "normal"


def intra_turn_safety_margin(
    window: int,
    *,
    recent_step_tokens: Sequence[int] = (),
    hard_limit: int | None = None,
    auto_compact_pct: float | None = None,
    token_limit: int | None = None,
    min_share: float = INTRA_TURN_MIN_HEADROOM_SHARE,
    recent_multiplier: float = INTRA_TURN_RECENT_STEP_MULTIPLIER,
    output_reserve: int | None = None,
    include_output_reserve: bool = True,
) -> int:
    """Headroom (in tokens) before ``hard_limit`` at which an active tool loop
    should urgently compact/commit to avoid intra-turn overshoot.

    Follows CLM Appendix G's adaptive headroom formula:
    ``max(min_share * hard_limit, recent_multiplier * max(last 3 steps))``,
    capped to ``hard_limit // 2`` so urgency never triggers below 50% of the
    effective hard compaction limit even after a single oversized tool step.
    """
    limit = (
        hard_compact_tokens(
            window,
            auto_compact_pct=auto_compact_pct,
            token_limit=token_limit,
            output_reserve=output_reserve,
            include_output_reserve=include_output_reserve,
        )
        if hard_limit is None
        else max(0, int(hard_limit))
    )
    if limit <= 0:
        return 0
    share = max(0.0, min(0.5, float(min_share)))
    floor_margin = int(limit * share)
    recent = [max(0, int(step)) for step in tuple(recent_step_tokens)[-INTRA_TURN_RECENT_STEP_WINDOW:]]
    burst_margin = int(max(recent, default=0) * max(0.0, float(recent_multiplier)))
    return min(limit // 2, max(floor_margin, burst_margin))


def intra_turn_urgent(
    tokens: int,
    window: int,
    *,
    recent_step_tokens: Sequence[int] = (),
    auto_compact_pct: float | None = None,
    token_limit: int | None = None,
    min_share: float = INTRA_TURN_MIN_HEADROOM_SHARE,
    recent_multiplier: float = INTRA_TURN_RECENT_STEP_MULTIPLIER,
    output_reserve: int | None = None,
    include_output_reserve: bool = True,
) -> bool:
    """Whether remaining headroom below hard compaction is within the adaptive
    intra-turn safety margin."""
    if window <= 0 or tokens <= 0:
        return False
    hard = hard_compact_tokens(
        window,
        auto_compact_pct=auto_compact_pct,
        token_limit=token_limit,
        output_reserve=output_reserve,
        include_output_reserve=include_output_reserve,
    )
    if hard <= 0:
        return False
    headroom = max(0, hard - int(tokens))
    margin = intra_turn_safety_margin(
        window,
        recent_step_tokens=recent_step_tokens,
        hard_limit=hard,
        min_share=min_share,
        recent_multiplier=recent_multiplier,
    )
    return int(tokens) >= hard or headroom <= margin


def clm_budget_snapshot(
    tokens: int,
    window: int,
    *,
    recent_step_tokens: Sequence[int] = (),
    warn_ratio: float | None = None,
    commit_ratio: float | None = None,
    auto_compact_pct: float | None = None,
    token_limit: int | None = None,
    min_share: float = INTRA_TURN_MIN_HEADROOM_SHARE,
    recent_multiplier: float = INTRA_TURN_RECENT_STEP_MULTIPLIER,
    output_reserve: int | None = None,
    include_output_reserve: bool = True,
) -> CLMBudgetSnapshot:
    """Compute all CLM-Epoch threshold numbers, occupancy band, and adaptive
    intra-turn urgency in one consistent snapshot."""
    used = max(0, int(tokens))
    warn, commit, hard = _clm_threshold_pair(
        window,
        warn_ratio=warn_ratio,
        commit_ratio=commit_ratio,
        auto_compact_pct=auto_compact_pct,
        token_limit=token_limit,
        output_reserve=output_reserve,
        include_output_reserve=include_output_reserve,
    )
    if window <= 0 or hard <= 0:
        return CLMBudgetSnapshot(
            tokens=used,
            window=max(0, int(window)),
            soft_warn=0,
            soft_commit=0,
            hard_compact=0,
            band="normal",
            occupancy_ratio=0.0,
            headroom_to_hard=0,
            safety_margin=0,
            urgent=False,
        )
    if used >= hard:
        band: OccupancyBand = "hard_compact"
    elif used >= commit:
        band = "soft_commit"
    elif used >= warn:
        band = "soft_warn"
    else:
        band = "normal"
    headroom = max(0, hard - used)
    margin = intra_turn_safety_margin(
        window,
        recent_step_tokens=recent_step_tokens,
        hard_limit=hard,
        min_share=min_share,
        recent_multiplier=recent_multiplier,
    )
    return CLMBudgetSnapshot(
        tokens=used,
        window=int(window),
        soft_warn=warn,
        soft_commit=commit,
        hard_compact=hard,
        band=band,
        occupancy_ratio=round(used / hard, 4),
        headroom_to_hard=headroom,
        safety_margin=margin,
        urgent=(used > 0 and (used >= hard or headroom <= margin)),
    )


def observe_clm_compactions(rows: Iterable[dict[str, Any]]) -> CLMCompactionStats:
    """Summarize CLM self-commit vs harness compaction transitions and token
    savings from ledger rows carrying ``expected`` and ``break_cause``.

    Previous prompt sizes are tracked per lane
    ``(session_id, call_kind, call_label, agent_id)`` so interleaved
    ``exec``, ``goal_verification``, or subagent calls on the same session do
    not distort token savings on the primary chat lane.
    """
    from openprogram.models.usage.prefix_fingerprint import (
        EXPECTED_CLM_EPOCH_COMMIT,
        EXPECTED_COMPACTION,
        HISTORY_NOT_CACHED,
    )

    prev_by_lane: dict[tuple[str, str, str, str], int] = {}
    clm_commits = 0
    harness_compactions = 0
    tokens_saved_clm = 0
    tokens_saved_harness = 0
    unexpected_breaks = 0

    for row in rows:
        sid = str(row.get("session_id") or "")
        lane_key = (
            sid,
            str(row.get("call_kind") or ""),
            str(row.get("call_label") or ""),
            str(row.get("agent_id") or ""),
        )
        prompt = int(
            (row.get("input_tokens") or 0)
            + (row.get("cache_read_tokens") or 0)
            + (row.get("cache_write_tokens") or 0)
        )
        prev = prev_by_lane.get(lane_key)
        if sid and prompt > 0:
            prev_by_lane[lane_key] = prompt
        cause = str(row.get("break_cause") or "").strip()
        if not cause:
            continue
        expected_raw = str(row.get("expected") or "").strip()
        expected_set = {part for part in expected_raw.split(",") if part}
        saved = max(0, prev - prompt) if (prev is not None and prompt > 0) else 0
        if EXPECTED_CLM_EPOCH_COMMIT in expected_set:
            clm_commits += 1
            tokens_saved_clm += saved
        elif EXPECTED_COMPACTION in expected_set:
            harness_compactions += 1
            tokens_saved_harness += saved
        elif not expected_set and cause not in {"ttl", "server", HISTORY_NOT_CACHED}:
            unexpected_breaks += 1

    total = clm_commits + harness_compactions
    share = round(clm_commits / total, 4) if total > 0 else 0.0
    return CLMCompactionStats(
        clm_epoch_commits=clm_commits,
        harness_compactions=harness_compactions,
        self_commit_share=share,
        tokens_saved_clm=tokens_saved_clm,
        tokens_saved_harness=tokens_saved_harness,
        unexpected_breaks=unexpected_breaks,
    )


def _cheaper_enough(cost: float, low: float) -> bool:
    return cost > 0 and (cost - low) / cost >= SAME_COST


def advise_compaction(
    calls: list[Call], *, window: int, current: int, limit: int = 0, own_limit: int = 0,
    weigh: Weigh = weights_for,
) -> CompactionAdvice | None:
    """The compaction share for one model's calls, or None with too little to
    go on. ``limit`` is the token limit in effect beside ``current``;
    ``own_limit`` the one the user set, which stays beside a share advised
    (the default one goes once a share is set)."""
    ss = streams(calls)
    f = observe(ss)
    if f.calls < MIN_CALLS or window <= 0:
        return None
    w = weigh(calls[0].model, calls[0].api)
    base = _median([s[0].prompt for s in ss])
    # with no compaction seen, a summary comes to some 10K over the start
    after = f.after or base + 10_000
    rework = f.rework if f.compactions >= 5 else max(f.rework, 10_000)
    # a share that leaves little room over the summary compacts over and
    # over: keep half the summary's size, or twenty calls' growth, free
    floor = after + max(after // 2, 20 * f.growth)

    def run(percent: int, limit: int) -> Point:
        cost, made = replay_compaction(
            ss, max(after + 1, _threshold(percent, window, limit)), after, base, rework, w, w.write
        )
        return Point(percent=percent, cost=cost, compactions=made)

    now = run(current, limit)
    curve = [run(p, own_limit) for p in PERCENTS if _threshold(p, window, own_limit) >= floor]
    if not curve:
        return None
    low = min(p.cost for p in curve)
    # of the shares within 1% of the cheapest, the largest: fewer
    # compactions lose less of what the conversation knew
    best = max((p for p in curve if p.cost <= low * 1.01), key=lambda p: p.percent)
    advice = CompactionAdvice(
        model=calls[0].model, window=window, current=current, best=current,
        cost=now.cost, low=now.cost, curve=curve, facts=f, limit=limit,
    )
    if _cheaper_enough(now.cost, best.cost):
        advice.best, advice.low = best.percent, best.cost
    return advice


def pauses(ss: list[list[Call]], now: float) -> list[float]:
    """How long each conversation rested, where the five-minute cache came up
    for a refresh; infinite for one not taken up again within
    :data:`REFRESH_FOR_S`. A tool that ran long inside a turn is no pause."""
    found: list[float] = []
    for s in ss:
        for before, after in zip(s, s[1:]):
            gap = after.ts - before.ts
            if gap > REFRESH_EVERY_S and not (before.turn and before.turn == after.turn):
                found.append(gap)
        if s and now - s[-1].ts > REFRESH_FOR_S:
            found.append(math.inf)
    return found


def refreshes_for(rests: Sequence[float], read: float, write: float) -> int:
    """How many times to read a resting conversation's cache to keep it.

    ``read`` and ``write`` are what its prompt costs from the cache and
    written again. Each refresh costs one read, and a user who comes back
    while the cache is kept saves a write less a read. The count is the one
    that would have saved most over ``rests``, 0 when none saves. With too
    few of them it may spend up to a quarter of what an expired cache costs.
    """
    miss = write - read
    if miss <= 0 or read < 0:
        return 0
    most = REFRESH_FOR_S // REFRESH_EVERY_S
    if read:
        most = min(most, int(miss / read))
    if len(rests) < MIN_PAUSES:
        return min(most, int(miss / (4 * read))) if read else most

    def saved(count: int) -> float:
        total = 0.0
        for gap in rests:
            total -= read * (count if math.isinf(gap) else min(count, gap // REFRESH_EVERY_S))
            if FIVE_MINUTES_S < gap <= count * REFRESH_EVERY_S + FIVE_MINUTES_S:
                total += miss
        return total

    return max(range(most + 1), key=lambda count: (saved(count), -count))


def replay_cache(
    ss: list[list[Call]], ttl_s: float, hour: bool, weigh: Weigh, *, now: float | None = None,
) -> float:
    """What the conversations would have cost with the cache kept ``ttl_s``:
    a call within it of the one before reads what that one sent and writes
    what it adds; one after it, or after a compaction, writes it all again.
    With ``now``, a resting conversation's cache is refreshed as often as
    :func:`refreshes_for` says, each time for a read of its prompt."""
    cost = 0.0
    rests = pauses(ss, now) if now is not None else []
    for s in ss:
        w = weigh(s[0].model, s[0].api)
        write = w.write_hour if hour else w.write
        cost += s[0].prompt * write
        count = refreshes_for(rests, w.read, write) if now is not None else 0
        if now is not None and now - s[-1].ts > REFRESH_FOR_S:
            cost += count * s[-1].prompt * w.read
        for i in range(1, len(s)):
            p, c = s[i - 1].prompt, s[i].prompt
            gap, kept = s[i].ts - s[i - 1].ts, ttl_s
            if count and not (s[i].turn and s[i].turn == s[i - 1].turn):
                cost += min(count, gap // REFRESH_EVERY_S) * p * w.read
                kept += count * REFRESH_EVERY_S
            if gap > kept or _compacted(p, c):
                cost += c * write
            elif c >= p:
                cost += p * w.read + (c - p) * write
            else:
                cost += c * w.read
    return cost


def advise_cache(
    calls: list[Call], *, current: str, weigh: Weigh = weights_for, refreshed_until: float | None = None,
) -> CacheAdvice | None:
    """The prompt cache lifetime for the calls it applies to, or None with too
    little. ``refreshed_until`` is now when resting conversations' five-minute
    caches are refreshed, None when they are not."""
    applies = [c for c in calls if c.api in CACHE_LIFETIME_APIS]
    ss = streams(applies)
    f = observe(ss)
    if f.calls < MIN_CALLS:
        return None
    short = replay_cache(ss, FIVE_MINUTES_S, False, weigh, now=refreshed_until)
    hour = replay_cache(ss, HOUR_S, True, weigh)
    cost = hour if current == "1h" else short
    best, low = ("1h", hour) if hour < short else ("5m", short)
    if not _cheaper_enough(cost, low):
        best, low = current, cost
    return CacheAdvice(
        current=current, best=best, cost=cost, low=low,
        five_minutes=short, one_hour=hour, facts=f,
    )


def _window_of(model: str) -> int:
    try:
        from openprogram.models.providers.catalog.models import get_model

        provider, _, model_id = model.partition("/")
        found = get_model(provider, model_id)
    except Exception:
        return 0
    return int(found.context_window) if found is not None else 0


def tune(
    *, days: float = 30.0, ledger: Any = None, now: float | None = None,
    window_of: Callable[[str], int] = _window_of, weigh: Weigh = weights_for,
) -> Tuning:
    """Replay the settings on the user's calls of the last ``days``."""
    from openprogram.state.settings import setting_is_stored, setting_value

    if ledger is None:
        from openprogram.models.usage.ledger import default_ledger as ledger
    now = time.time() if now is None else now
    since = now - days * 86400
    calls = calls_from(ledger.calls(since=since, call_kinds=TURN_KINDS))
    result = Tuning(days=days)
    current = int(setting_value("context.auto_compact_percent"))
    limit = int(setting_value("context.auto_compact_token_limit"))
    own_limit = limit if setting_is_stored("context.auto_compact_token_limit") else 0
    by_model: dict[str, list[Call]] = defaultdict(list)
    for c in calls:
        by_model[c.model].append(c)
    for model, own in sorted(by_model.items()):
        advice = advise_compaction(own, window=window_of(model), current=current, limit=limit,
                                   own_limit=own_limit, weigh=weigh)
        if advice is not None:
            result.compaction.append(advice)
    result.cache = advise_cache(
        calls, current=str(setting_value("models.prompt_cache_ttl")), weigh=weigh,
        refreshed_until=now if setting_value("models.prompt_cache_refresh") else None,
    )
    if hasattr(ledger, "read"):
        try:
            placeholders = ", ".join("?" for _ in TURN_KINDS)
            with ledger.read() as conn:
                event_rows = conn.execute(
                    "SELECT session_id, agent_id, call_kind, call_label, "
                    "input_tokens, cache_read_tokens, cache_write_tokens, "
                    "expected, break_cause FROM usage_events "
                    f"WHERE tokens_known = 1 AND ts >= ? AND call_kind IN ({placeholders}) ORDER BY ts",
                    (since, *TURN_KINDS),
                ).fetchall()
            result.clm = observe_clm_compactions(dict(r) for r in event_rows)
        except Exception:
            result.clm = None
    return result


__all__ = [
    "CLMBudgetSnapshot",
    "CLMCompactionStats",
    "CacheAdvice",
    "Call",
    "CompactionAdvice",
    "Facts",
    "INTRA_TURN_MIN_HEADROOM_SHARE",
    "INTRA_TURN_RECENT_STEP_MULTIPLIER",
    "INTRA_TURN_RECENT_STEP_WINDOW",
    "OCCUPANCY_BANDS",
    "OccupancyBand",
    "Point",
    "Tuning",
    "Weights",
    "advise_cache",
    "advise_compaction",
    "calls_from",
    "clm_budget_snapshot",
    "hard_compact_tokens",
    "intra_turn_safety_margin",
    "intra_turn_urgent",
    "observe",
    "observe_clm_compactions",
    "occupancy_band",
    "pauses",
    "refreshes_for",
    "replay_cache",
    "replay_compaction",
    "soft_commit_tokens",
    "soft_warn_tokens",
    "streams",
    "tune",
    "weights_for",
]
