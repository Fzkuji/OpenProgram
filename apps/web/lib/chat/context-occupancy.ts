/**
 * How full a conversation's context is: the one reading the composer's
 * ring, its tip and the /context card all show, so they never disagree.
 *
 * A session's total and window are its last context_stats; before the
 * first one arrives, the card's cached snapshot (the session's GET
 * /context). A chat with no session shows the draft estimate. A window
 * that is not known is 0: the count alone, no limit and no percentage.
 */
import { formatTokens } from "../format-utils/token-count.ts";
import type { ContextBreakdown } from "./context-breakdown-cache";

/** A session's context_stats as the store keeps them. */
export interface ContextStats {
  total_used?: number;
  context?: number;
  input?: number;
  cache_read?: number;
  cache_create?: number;
  cache_read_total?: number;
  cache_hit_rate?: number | null;
  last_turn_hit_rate?: number | null;
  basis?: string | null;
}

export interface CacheHitSummary {
  /** Hit ratio in [0, 1]. */
  rate: number;
  /** Cached prompt tokens read on the latest request (or cumulative fallback). */
  cached: number;
  /** Cumulative cached prompt tokens read on the branch, when known. */
  totalCached?: number;
}

export interface ContextOccupancy {
  used: number;
  /** 0 when the model's window is not known. */
  window: number;
  /** "estimated" when the count is an estimate, not a measured request. */
  basis?: string | null;
}

/** A snapshot made from context_stats alone, for a session with none yet. */
export function statsSnapshot(
  stats: ContextStats | undefined,
  window: number | undefined,
): ContextBreakdown | null {
  if (stats == null && !window) return null;
  // An older record (a replayed context_stats) has no total_used: the last
  // request's prompt size stands in for it.
  const used = stats?.total_used
    ?? (stats ? stats.context || (stats.input || 0) + (stats.cache_read || 0) : 0);
  return {
    total_used: used,
    window: window || null,
    context_window: window || null,
    basis: stats?.basis ?? undefined,
    ...(stats?.cache_read !== undefined ? { cache_read: stats.cache_read } : {}),
    ...(stats?.cache_create !== undefined ? { cache_create: stats.cache_create } : {}),
    ...(stats?.cache_read_total !== undefined ? { cache_read_total: stats.cache_read_total } : {}),
    ...(stats?.cache_hit_rate !== undefined ? { cache_hit_rate: stats.cache_hit_rate } : {}),
    ...(stats?.last_turn_hit_rate !== undefined ? { last_turn_hit_rate: stats.last_turn_hit_rate } : {}),
  };
}

/** Resolve live KV-cache hit ratio & cached token count on one consistent scope:
 *  per-turn (`last_turn_hit_rate` + `cache_read`) when a turn reading is known,
 *  falling back to cumulative branch stats (`cache_hit_rate` + `cache_read_total`)
 *  only when per-turn stats are absent. */
export function cacheHitSummaryOf(
  stats?: ContextStats | null,
  breakdown?: ContextBreakdown | null,
): CacheHitSummary | null {
  const totalCached = stats?.cache_read_total ?? breakdown?.cache_read_total;
  const pickRate = (v: number | null | undefined): number | null =>
    typeof v === "number" && Number.isFinite(v) ? Math.max(0, Math.min(1, v)) : null;

  const hasPerTurn =
    pickRate(stats?.last_turn_hit_rate) !== null
    || pickRate(breakdown?.last_turn_hit_rate) !== null
    || stats?.cache_read !== undefined
    || breakdown?.cache_read !== undefined;

  if (hasPerTurn) {
    const turnCached = Math.max(0, stats?.cache_read ?? breakdown?.cache_read ?? 0);
    let turnRate = pickRate(stats?.last_turn_hit_rate) ?? pickRate(breakdown?.last_turn_hit_rate);
    if (turnRate === null && stats) {
      const denom = (stats.input || 0) + (stats.cache_read || 0) + (stats.cache_create || 0);
      if (denom > 0) turnRate = Math.max(0, Math.min(1, turnCached / denom));
    }
    if (turnCached <= 0 && (turnRate === null || turnRate <= 0)) return null;
    return {
      rate: turnRate ?? 0,
      cached: turnCached,
      ...(typeof totalCached === "number" && totalCached > 0 ? { totalCached } : {}),
    };
  }

  const cumRate = pickRate(stats?.cache_hit_rate) ?? pickRate(breakdown?.cache_hit_rate);
  const cumCached = Math.max(0, totalCached ?? 0);
  if ((cumRate === null || cumRate <= 0) && cumCached <= 0) return null;
  return {
    rate: cumRate ?? 0,
    cached: cumCached,
    ...(cumCached > 0 ? { totalCached: cumCached } : {}),
  };
}

/** The snapshot a session is shown from. Its total and window are the
 *  last context_stats (the server pushes one whenever occupancy moves);
 *  the cached card snapshot adds the categories, and stands alone until
 *  the first context_stats arrives. */
export function occupancySnapshot(
  cached: ContextBreakdown | null,
  stats: ContextStats | undefined,
  window: number | undefined,
): ContextBreakdown | null {
  if (stats == null) return cached ?? statsSnapshot(stats, window);
  const fromStats = statsSnapshot(stats, window)!;
  if (!cached) return fromStats;
  const used = fromStats.total_used ?? 0;
  return {
    ...cached,
    ...fromStats,
    free_space: fromStats.window ? Math.max(0, fromStats.window - used) : null,
  };
}

export function occupancyOf(data: ContextBreakdown | null | undefined): ContextOccupancy {
  const window = data?.window || data?.context_window || 0;
  // A snapshot without a total gives the free space instead; with neither,
  // nothing is known to be used (never "the whole window").
  const used = data?.total_used
    ?? (window > 0 && typeof data?.free_space === "number" ? window - data.free_space : 0);
  return { used, window: window > 0 ? window : 0, basis: data?.basis ?? null };
}

export { formatTokens };

/** The ring's tip: "Context used / window (pct)", or the count alone when
 *  the window is unknown; " · est." for an estimate; optional KV-cache hit
 *  rate (" · 87% cached"); then provider · model. */
export function contextTip(
  occupancy: ContextOccupancy,
  metaLine = "",
  cache?: { rate: number; cached?: number } | null,
): string {
  const { used, window } = occupancy;
  const head = window > 0
    ? `Context ${formatTokens(used)} / ${formatTokens(window)} (${(Math.max(0, Math.min(1, used / window)) * 100).toFixed(0)}%)`
    : `Context ${formatTokens(used)}`;
  const cachePart = cache && cache.rate > 0
    ? ` · ${Math.round(Math.max(0, Math.min(1, cache.rate)) * 100)}% cached`
    : "";
  return head + (occupancy.basis === "estimated" ? " · est." : "") + cachePart + (metaLine ? ` · ${metaLine}` : "");
}
