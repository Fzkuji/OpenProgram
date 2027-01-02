"use client";

import { useMemo, useState } from "react";

import { SettingsPage } from "../settings-ui";
import local from "./usage.module.css";
import { useSettingsData } from "@/lib/prefs/settings-cache";
import { usageUrls } from "@/lib/settings/settings-urls";
import { useTranslation } from "@/lib/i18n";
import { lastDays, type Text } from "@/lib/i18n/format";
import { ChartNoAxesColumn, Download } from "lucide-react";
import { ManageEmptyState, ManageSubnav } from "@/components/ui/manage-page";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { HoverTip } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import { StackedBarChart, type StackPoint } from "./stacked-bar-chart";

// ── API types ───────────────────────────────────────────────────────────────

type ModelRow = {
  model: string;
  provider: string;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  total_tokens: number;
  cost: number;
  events: number;
  /** A subscription's calls: the cost is the API list price, not billed. */
  included?: boolean;
  unpriced_events?: number;
};

/** What a source or function row's calls are billed (newer Workers). */
type CostSplit = {
  billed_cost?: number;
  included_cost?: number;
  unpriced_events?: number;
};

type Named = { en: string; zh: string };

type KindRow = CostSplit & {
  kind: string;
  /** What the kind is called (newer Workers). */
  name?: Named;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cost: number;
  events: number;
};

type TrendPoint = {
  ts: number;
  total_tokens: number;
  cost: number;
  events: number;
};

type LabelRow = CostSplit & {
  label: string;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cost: number;
  events: number;
};

type Summary = {
  totals: {
    input_tokens: number;
    output_tokens: number;
    cache_read_tokens: number;
    cache_write_tokens: number;
    total_tokens: number;
    cost: number;
    cost_known: boolean;
    unknown_cost_events: number;
    events: number;
    /** What pay-per-token providers charge (priced calls only). */
    billed_cost?: number;
    /** API list price of calls a subscription already covers. */
    included_cost?: number;
    /** Pay-per-token calls with no known price. */
    unpriced_events?: number;
    /** Calls a subscription covers that `included_cost` leaves out: their model has no list price. */
    included_unpriced?: number;
  };
  by_model: ModelRow[];
  by_kind: KindRow[];
  by_label: LabelRow[];
  /** What the kinds of the chart's series are called (newer Workers). */
  kind_names?: Record<string, Named>;
};

/** A name for each source: the rows' own, and the chart's series'. */
function sourceNames(summary: Summary | undefined, text: Text): Record<string, string> {
  const named = [...Object.entries(summary?.kind_names ?? {}), ...(summary?.by_kind ?? []).map((r) => [r.kind, r.name] as const)];
  const map = Object.fromEntries(named.flatMap(([kind, name]) => (name ? [[kind, text(name.en, name.zh)]] : [])));
  if (!map.unknown) map.unknown = text("Unknown", "未知");
  return map;
}

type GroupedTrendResp = {
  bucket: string;
  days: number;
  group: string;
  series?: Record<string, TrendPoint[]>;
  trend?: TrendPoint[];
};

// ── palette ─────────────────────────────────────────────────────────────────

const PALETTE = [
  "#e8537a", "#3b82f6", "#22c55e", "#f59e0b", "#a855f7",
  "#06b6d4", "#f97316", "#84cc16", "#6366f1", "#14b8a6",
  "#eab308", "#ec4899", "#0ea5e9", "#8b5cf6",
];

export function catColor(idx: number): string {
  return PALETTE[idx % PALETTE.length];
}

/** Resolve a summary row name to its trend series index so chart segments,
 *  legend dots, and breakdown bars share colors even when summary rows carry
 *  colon-delimited sub-kinds (e.g. `memory:organize` -> `memory`). */
export function resolveCategoryIndex(name: string, categories: readonly string[]): number {
  const exact = categories.indexOf(name);
  if (exact >= 0) return exact;
  const sep = name.indexOf(":");
  if (sep > 0) {
    const byPrefix = categories.indexOf(name.slice(0, sep));
    if (byPrefix >= 0) return byPrefix;
  }
  return -1;
}

// ── formatters ──────────────────────────────────────────────────────────────

export function fmtNum(n: number): string {
  if (n >= 1_000_000_000) return (n / 1_000_000_000).toFixed(1) + "B";
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + "M";
  if (n >= 1_000) return (n / 1_000).toFixed(1) + "K";
  return String(n);
}

export function fmtCost(c: number | null): string {
  if (c == null) return "—";
  if (c === 0) return "$0.00";
  if (c < 0.01) return "<$0.01";
  return "$" + c.toFixed(2);
}

/** A source or function row's cost as it is billed: "Included" when a
 *  subscription covers every call, else the billed sum (with unpriced calls),
 *  the list price of the covered calls on hover. Older Workers: the raw sum. */
function CostCell({ row, text }: { row: CostSplit & { cost: number }; text: Text }) {
  if (row.billed_cost == null) return <>{fmtCost(row.cost)}</>;
  const included = row.included_cost ?? 0;
  const unpriced = row.unpriced_events ?? 0;
  const tip = included > 0 ? text(`Subscriptions cover ${fmtCost(included)} at API prices`, `订阅已覆盖按 API 价约 ${fmtCost(included)}`) : "";
  const value = included > 0 && row.billed_cost === 0 && unpriced === 0
    ? text("Included", "套餐内")
    : fmtCost(row.billed_cost) + (unpriced ? ` · ${text(`${unpriced} unpriced`, `${unpriced} 次无价格`)}` : "");
  return tip ? <HoverTip label={tip}><span tabIndex={0}>{value}</span></HoverTip> : <>{value}</>;
}

// ── dimension tabs ──────────────────────────────────────────────────────────

type Dimension = "call_kind" | "model_id" | "call_label";
const DIMENSIONS: { key: Dimension; labelKey: "usage.dim.kind" | "usage.dim.model" | "usage.dim.label" }[] = [
  { key: "call_kind", labelKey: "usage.dim.kind" },
  { key: "model_id", labelKey: "usage.dim.model" },
  { key: "call_label", labelKey: "usage.dim.label" },
];

// ── Legend ───────────────────────────────────────────────────────────────────

function Legend({ categories, names }: { categories: string[]; names: Record<string, string> }) {
  return (
    <div className={local.legend}>
      {categories.map((cat, i) => (
        <span key={cat} className="inline-flex items-center gap-[5px]">
          <span
            className={local.legendDot}
            style={{ background: catColor(i) }}
          />
          {names[cat] ?? (cat || "—")}
        </span>
      ))}
    </div>
  );
}

// ── CategoryBars (horizontal) with per-category colors ──────────────────────

function CategoryBars({
  rows,
  categories,
  names,
}: {
  rows: { name: string; total_tokens: number; cost: number; events: number }[];
  categories: string[];
  names: Record<string, string>;
}) {
  const max = Math.max(...rows.map((r) => r.total_tokens), 1);
  return (
    <div className={local.barsWrap}>
      {rows.map((r) => {
        const ci = resolveCategoryIndex(r.name, categories);
        return (
          <div key={r.name} className="contents">
            <span className={local.barLabel}>{names[r.name] ?? (r.name || "—")}</span>
            <div className={local.barTrack}>
              <div
                className={local.barFill}
                style={{
                  transform: `translateX(-${100 - Math.max(0, Math.min(100, (r.total_tokens / max) * 100))}%)`,
                  background: ci >= 0 ? catColor(ci) : undefined,
                }}
              />
            </div>
            <span className={local.barValue}>{fmtNum(r.total_tokens)}</span>
          </div>
        );
      })}
    </div>
  );
}

// ── cost ────────────────────────────────────────────────────────────────────

type Card = { label: string; value: string; note?: string; tip?: string };

/** Est. cost as billed: the priced pay-per-token sum, how many such calls
 *  have no price, and (in a tooltip) what subscriptions cover at list price.
 *  One unpriced call never hides the total. Older Workers send only
 *  `cost` / `cost_known`; then an unknown cost still reads "Unknown". */
function costCard(totals: Summary["totals"], label: string, text: Text): Card {
  if (totals.billed_cost == null) {
    return { label, value: totals.cost_known ? fmtCost(totals.cost) : text("Unknown", "未知") };
  }
  const unpriced = totals.unpriced_events ?? 0;
  const included = totals.included_cost ?? 0;
  const left = totals.included_unpriced ?? 0;
  const covered = included > 0 ? text(`Subscriptions cover ${fmtCost(included)} at API prices`, `订阅已覆盖按 API 价约 ${fmtCost(included)}`) : "";
  const outside = left > 0 ? text(`${left} subscription calls have no API price`, `${left} 次订阅调用没有 API 价`) : "";
  return {
    label,
    value: fmtCost(totals.billed_cost),
    note: unpriced > 0 ? text(`${unpriced} calls unpriced`, `${unpriced} 次调用无价格`) : undefined,
    tip: [covered, outside].filter(Boolean).join(text("; ", "；")) || undefined,
  };
}

// ── main component ───────────────────────────────────────────────────────────


type PeriodDays = 7 | 30 | 90;
const PERIOD_OPTIONS: readonly PeriodDays[] = [7, 30, 90];
const DAY_SECONDS = 86_400;

function periodUsageUrls(days: PeriodDays, now = Date.now()) {
  if (days === 30) return usageUrls(now);
  const today = Math.floor(now / 1000 / DAY_SECONDS);
  const since = (today - days + 1) * DAY_SECONDS;
  const trend = (group: string) => `/api/usage/trend?bucket=day&days=${days}&group=${group}`;
  return {
    summary: `/api/usage/summary?since=${since}`,
    call_kind: trend("call_kind"),
    model_id: trend("model_id"),
    call_label: trend("call_label"),
  };
}

/** The period's calls as a table, one row each: the Worker sends at most this
 *  many, the newest first when there are more. */
const EXPORT_ROWS = 50_000;

export function usageExportUrl(days: PeriodDays, now = Date.now()): string {
  const since = (Math.floor(now / 1000 / DAY_SECONDS) - days + 1) * DAY_SECONDS;
  return `/api/usage/export?format=csv&since=${since}&limit=${EXPORT_ROWS}`;
}

const NO_NAMES: Record<string, string> = {};

export function TokenUsageSection() {
  const { t, text } = useTranslation();
  const [days, setDays] = useState<PeriodDays>(30);
  const [dim, setDim] = useState<Dimension>("call_kind");
  // Read as Settings opens (settings-urls) for the default 30d window, so
  // figures show at once and refresh behind; switching periods keeps the last
  // answer on screen while the new window loads.
  const urls = periodUsageUrls(days);
  const curSummary = useSettingsData<Summary>(urls.summary);
  const [prevSummary, setPrevSummary] = useState<Summary | undefined>(undefined);
  if (curSummary && curSummary !== prevSummary) {
    setPrevSummary(curSummary);
  }
  const summary = curSummary ?? prevSummary;
  const sources = useMemo(() => sourceNames(summary, text), [summary, text]);
  // A model or function is called what its id says, even one spelt like a source.
  const names = dim === "call_kind" ? sources : NO_NAMES;
  const curTrend = useSettingsData<GroupedTrendResp>(urls[dim]);
  const [prevTrend, setPrevTrend] = useState<GroupedTrendResp | undefined>(undefined);
  if (curTrend && curTrend !== prevTrend) {
    setPrevTrend(curTrend);
  }
  const shownTrend = curTrend ?? prevTrend;

  const totals = summary?.totals;

  const cards = useMemo<Card[]>(
    () =>
      totals
        ? [
            { label: t("usage.card.input"), value: fmtNum(totals.input_tokens) },
            { label: t("usage.card.output"), value: fmtNum(totals.output_tokens) },
            { label: t("usage.card.cache"), value: fmtNum(totals.cache_read_tokens) },
            { label: t("usage.card.total"), value: fmtNum(totals.total_tokens) },
            costCard(totals, t("usage.card.cost"), text),
            { label: t("usage.card.calls"), value: fmtNum(totals.events) },
          ]
        : [],
    [totals, t, text]
  );

  // current dimension's data
  const series = useMemo(() => shownTrend?.series ?? {}, [shownTrend]);
  const categories = useMemo(() => Object.keys(series), [series]);
  const points = useMemo<StackPoint[]>(() => {
    const days = Object.values(series)[0]?.length ?? 0;
    return Array.from({ length: days }, (_, d) => ({
      ts: series[categories[0]]?.[d]?.ts ?? 0,
      values: categories.map((cat) => series[cat]?.[d]?.total_tokens ?? 0),
    }));
  }, [series, categories]);

  // bar rows for current dimension from summary
  const barRows = useMemo(() => {
    if (!summary) return [];
    if (dim === "model_id") {
      return summary.by_model.map((r) => ({
        name: r.model,
        input_tokens: r.input_tokens,
        output_tokens: r.output_tokens,
        total_tokens: r.total_tokens,
        cost: r.cost,
        events: r.events,
      }));
    }
    if (dim === "call_label") {
      // Raw label (even empty) so the name matches the trend series key the
      // bar colours are looked up by; CategoryBars shows an empty name as "—".
      return summary.by_label.map((r) => ({
        name: r.label,
        input_tokens: r.input_tokens,
        output_tokens: r.output_tokens,
        total_tokens: r.total_tokens,
        cost: r.cost,
        events: r.events,
      }));
    }
    return summary.by_kind.map((r) => ({
      name: r.kind,
      input_tokens: r.input_tokens,
      output_tokens: r.output_tokens,
      total_tokens: r.total_tokens,
      cost: r.cost,
      events: r.events,
    }));
  }, [summary, dim]);

  return (
    <SettingsPage
      wide
      title={t("settings.tab.usage")}
      description={t("usage.desc")}
      bodyClassName={local.usagePage}
      actions={
        <div className="flex items-center gap-2">
          <ToggleGroup
            type="single"
            variant="segmented"
            value={String(days)}
            onValueChange={(value) => { if (value) setDays(Number(value) as PeriodDays); }}
            aria-label={text("Time period", "统计时段")}
          >
            {PERIOD_OPTIONS.map((period) => (
              <ToggleGroupItem key={period} value={String(period)}>
                {text(`${period}d`, `${period} 天`)}
              </ToggleGroupItem>
            ))}
          </ToggleGroup>
          {totals && totals.events > 0 ? (
            <HoverTip label={text("Every call of this period as a table for Excel or Numbers", "这段时间的每次调用，可用 Excel 或 Numbers 打开的表格")}>
              <Button asChild variant="elevated">
                <a href={usageExportUrl(days)} download={`openprogram-usage-${days}d.csv`}>
                  <Download aria-hidden="true" />
                  {text("Export CSV", "导出 CSV")}
                </a>
              </Button>
            </HoverTip>
          ) : null}
        </div>
      }
    >
        {(!summary || !shownTrend) && <DelayedLoading loading rows={5} />}
        {totals && totals.events === 0 && (
          <ManageEmptyState
            compact
            icon={<ChartNoAxesColumn />}
            title={text("No usage recorded yet", "暂无用量记录")}
            description={t("usage.empty")}
          />
        )}
        {totals && totals.events > 0 && shownTrend && (
          <>
            {/* stat cards */}
            <div className={local.section}>
              <h3 className={local.sectionTitle}>{lastDays(text, days)}</h3>
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
                {cards.map((c: Card) => (
                  <div key={c.label} className={local.card}>
                    {c.tip ? (
                      <HoverTip label={c.tip}><div className={local.cardValue} tabIndex={0}>{c.value}</div></HoverTip>
                    ) : <div className={local.cardValue}>{c.value}</div>}
                    <div className={local.cardLabel}>{c.label}{c.note ? <span className={local.cardNote}> · {c.note}</span> : null}</div>
                  </div>
                ))}
              </div>
            </div>

            {/* dimension tabs — the shared subnav (tablist + arrow keys) */}
            <ManageSubnav
              className={local.dimSubnav}
              tabs={DIMENSIONS.map((d) => ({ id: d.key, label: t(d.labelKey) }))}
              activeTab={dim}
              onTabChange={(id) => setDim(id as Dimension)}
              ariaLabel={text("Usage breakdown", "用量维度")}
              panelId="usage-breakdown"
            />

            {/* stacked bar chart + legend */}
            <div
              className={local.section}
              id="usage-breakdown"
              role="tabpanel"
              aria-labelledby={`usage-breakdown-tab-${dim}`}
            >
              <h3 className={local.sectionTitle}>{t("usage.trend")}</h3>
              <StackedBarChart
                points={points}
                colors={categories.map((_, i) => catColor(i))}
                format={(v) => fmtNum(Math.round(v))}
                formatTip={(v) => `${fmtNum(v)} tok`}
              />
              <Legend categories={categories} names={names} />
            </div>

            {/* horizontal breakdown bars */}
            {barRows.length > 0 && (
              <div className={local.section}>
                <CategoryBars rows={barRows} categories={categories} names={names} />
              </div>
            )}

            {/* By source table */}
            {(summary?.by_kind ?? []).length > 0 && (
              <div className={local.section}>
                <h3 className={local.sectionTitle}>{t("usage.byKind")}</h3>
                <div className="overflow-x-auto">
                  <table className={local.table}>
                    <thead>
                      <tr>
                        <th>{t("usage.col.source")}</th>
                        <th className={local.num}>{t("usage.col.input")}</th>
                        <th className={local.num}>{t("usage.col.output")}</th>
                        <th className={local.num}>{t("usage.col.calls")}</th>
                        <th className={local.num}>{t("usage.col.cost")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {summary!.by_kind.map((r) => (
                        <tr key={r.kind}>
                          <td className={local.modelCell}>{sources[r.kind] ?? r.kind}</td>
                          <td className={local.num}>{fmtNum(r.input_tokens)}</td>
                          <td className={local.num}>{fmtNum(r.output_tokens)}</td>
                          <td className={local.num}>{fmtNum(r.events)}</td>
                          <td className={local.num}><CostCell row={r} text={text} /></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {/* By model table */}
            {(summary?.by_model ?? []).length > 0 && (
              <div className={local.section}>
                <h3 className={local.sectionTitle}>{t("usage.byModel")}</h3>
                <div className="@container overflow-x-auto">
                  <table className={local.table}>
                    <thead>
                      <tr>
                        <th>{t("usage.col.model")}</th>
                        <th>{t("usage.col.provider")}</th>
                        <th className={local.num}>{t("usage.col.input")}</th>
                        <th className={local.num}>{t("usage.col.output")}</th>
                        <th className={cn(local.num, "@max-[640px]:hidden")}>{t("usage.col.cacheRead")}</th>
                        <th className={local.num}>{t("usage.col.calls")}</th>
                        <th className={local.num}>{t("usage.col.cost")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {summary!.by_model.map((r) => (
                        <tr key={`${r.provider}:${r.model}`}>
                          <td className={cn(local.modelCell, "max-w-[220px]")}>
                            <HoverTip label={r.model}><span className="block truncate">{r.model}</span></HoverTip>
                          </td>
                          <td className="max-w-[140px]">
                            <HoverTip label={r.provider}><span className="block truncate">{r.provider}</span></HoverTip>
                          </td>
                          <td className={local.num}>{fmtNum(r.input_tokens)}</td>
                          <td className={local.num}>{fmtNum(r.output_tokens)}</td>
                          <td className={cn(local.num, "@max-[640px]:hidden")}>{fmtNum(r.cache_read_tokens)}</td>
                          <td className={local.num}>{fmtNum(r.events)}</td>
                          <td className={local.num}>
                            {r.included ? (
                              <HoverTip label={text(`${fmtCost(r.cost)} at API prices`, `按 API 价约 ${fmtCost(r.cost)}`)}>
                                <span tabIndex={0}>{text("Included", "套餐内")}</span>
                              </HoverTip>
                            ) : r.unpriced_events ? `${fmtCost(r.cost)} · ${text(`${r.unpriced_events} unpriced`, `${r.unpriced_events} 次无价格`)}` : fmtCost(r.cost)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {/* By function table */}
            {(summary?.by_label ?? []).length > 0 && (
              <div className={local.section}>
                <h3 className={local.sectionTitle}>{t("usage.dim.label")}</h3>
                <div className="overflow-x-auto">
                  <table className={local.table}>
                    <thead>
                      <tr>
                        <th>{t("usage.col.function")}</th>
                        <th className={local.num}>{t("usage.col.input")}</th>
                        <th className={local.num}>{t("usage.col.output")}</th>
                        <th className={local.num}>{t("usage.col.calls")}</th>
                        <th className={local.num}>{t("usage.col.cost")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {summary!.by_label.map((r) => (
                        <tr key={r.label || "—"}>
                          <td className={local.modelCell}>{r.label || "—"}</td>
                          <td className={local.num}>{fmtNum(r.input_tokens)}</td>
                          <td className={local.num}>{fmtNum(r.output_tokens)}</td>
                          <td className={local.num}>{fmtNum(r.events)}</td>
                          <td className={local.num}><CostCell row={r} text={text} /></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </>
        )}
    </SettingsPage>
  );
}
