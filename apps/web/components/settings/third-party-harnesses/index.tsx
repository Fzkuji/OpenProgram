"use client";

// Settings → Third-Party Harnesses: Claude Code's, Codex's and Antigravity's
// (agy's and the app's) sessions on this computer, read from their own files by the Worker
// (openprogram/models/usage/harnesses, GET /api/usage/harnesses). Kept apart
// from Token Usage so their cost never mixes with OpenProgram's own. Sessions
// move to OpenProgram's trash and back from here (sessions.tsx,
// POST /api/usage/harnesses/delete, /restore, /purge).

import { lazy, Suspense, useDeferredValue, useEffect, useMemo, useState } from "react";
import { Blocks } from "lucide-react";

import { SettingsPage } from "../settings-ui";
import { SchemaSettings } from "../sections/schema-settings";
import usage from "../token-usage/usage.module.css";
import { catColor, fmtCost, fmtNum } from "../token-usage";
import { StackedBarChart, type StackPoint } from "../token-usage/stacked-bar-chart";
import { ProviderIcon } from "../providers/icons/provider-icon";
import local from "./harnesses.module.css";
import { AcpAgents } from "./acp-agents";
import { HarnessModels } from "./harness-models";
import { RestoreOnQuit } from "./restore-on-quit";
import { ICON, SelectionBar, SessionList, TrashList, sessionKey, type Session, type Totals, type Trashed } from "./sessions";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { ManageEmptyState, ManageSubnav } from "@/components/ui/manage-page";
import { Progress } from "@/components/ui/progress";
import { SearchInput } from "@/components/ui/search-input";
import { HoverTip } from "@/components/ui/tooltip";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { showToast } from "@/lib/format-utils/toast";
import { jsonFetch } from "@/lib/net/fetch-client";
import { prefetchSettings, refreshSettings, setCachedSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { HARNESSES_URL } from "@/lib/settings/settings-urls";
import { useTranslation } from "@/lib/i18n";
import { countText, dateText, lastDays } from "@/lib/i18n/format";

type AgentRow = Totals & { agent: string; label: string; sessions: number };
type ModelRow = Totals & { agent: string; model: string };
type ClientRow = Totals & { agent: string; client: string };
type Quota = {
  agent: string;
  observed_at: number;
  plan: string | null;
  windows: { used_percent: number; window_minutes: number | null; resets_at: number | null }[];
  credits: number | null;
};
type Report = {
  enabled: boolean;
  agents: AgentRow[];
  by_model: ModelRow[];
  by_client: ClientRow[];
  trend: { day: string; agents: Record<string, { total_tokens: number; cost: number }> }[];
  quota: Quota[];
  sessions: Session[];
  trash?: Trashed[];
};

const DAYS = 30;
const BusMcpSection = lazy(() => import("./bus-mcp-section"));
/** Re-read while the page is open: the Worker reads only what was appended. */
const REREAD_MS = 10_000;
/** How long the Undo of a move to the trash stays up. */
const UNDO_MS = 6_000;
/** The segment that lists the trash. */
const TRASH = "trash";

type Moved = { moved: Trashed[]; refused: { id: string; reason: string }[] };

function cost(value: number, unpriced: number): string {
  return fmtCost(value) + (unpriced > 0 ? "+" : "");
}

/** Put trashed sessions back, then read the page again. */
async function restoreAll(keys: string[]): Promise<void> {
  for (const key of keys) {
    try {
      await jsonFetch("/api/usage/harnesses/restore", { method: "POST", body: JSON.stringify({ key }) });
    } catch (e) {
      console.warn("session not restored", key, e);
    }
  }
  await refreshSettings(HARNESSES_URL);
}

function dayStart(day: string): number {
  const [y, m, d] = day.split("-").map(Number);
  return new Date(y, m - 1, d).getTime() / 1000;
}

export function ThirdPartyHarnessesSection() {
  const { text } = useTranslation();
  const [section, setSection] = useState("clients");
  return (
    <SettingsPage
      title={text("Third-Party Clients", "第三方客户端")}
      description={text("Connect local clients and view their sessions and usage.", "连接本机客户端，查看对话与用量。")}
      bodyClassName={usage.usagePage}
      subnav={
        <ToggleGroup type="single" variant="segmented" value={section} onValueChange={(value) => { if (value) setSection(value); }} aria-label={text("Client settings", "客户端设置")}>
          <ToggleGroupItem value="clients">{text("Clients", "客户端")}</ToggleGroupItem>
          <ToggleGroupItem
            value="history"
            onPointerEnter={() => prefetchSettings(HARNESSES_URL)}
            onFocus={() => prefetchSettings(HARNESSES_URL)}
          >
            {text("Sessions and Usage", "对话与用量")}
          </ToggleGroupItem>
        </ToggleGroup>
      }
    >
      {section === "clients" ? <><HarnessModels /><Suspense fallback={null}><BusMcpSection /></Suspense><AcpAgents /><RestoreOnQuit /></> : <HarnessHistory />}
    </SettingsPage>
  );
}

function HarnessHistory() {
  const { text } = useTranslation();
  const data = useSettingsData<Report>(HARNESSES_URL);
  const [agent, setAgent] = useState("");
  const [query, setQuery] = useState("");
  // The field takes each key at once; the session list filters a render behind.
  const listQuery = useDeferredValue(query);
  const [selecting, setSelecting] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [emptying, setEmptying] = useState(false);
  // The models and apps tables follow the harness picked; the Trash segment shows them all.
  const shownAgent = agent === TRASH ? "" : agent;

  useEffect(() => {
    const poll = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refreshSettings(HARNESSES_URL);
    };
    const timer = window.setInterval(poll, REREAD_MS);
    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden) void refreshSettings(HARNESSES_URL);
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, []);

  const order = useMemo(() => (data?.agents ?? []).map((a) => a.agent), [data]);
  const color = (id: string) => catColor(Math.max(0, order.indexOf(id)));
  const label = (id: string) => data?.agents.find((a) => a.agent === id)?.label ?? id;

  const clientName = (client: string) => ({
    "cli": text("Terminal", "终端"),
    "claude-desktop": text("Claude desktop app", "Claude 桌面版"),
    "claude-vscode": "VS Code",
    "sdk-ts": text("SDK, another app", "SDK（其他应用）"),
    "sdk-py": text("SDK, another app", "SDK（其他应用）"),
    "Codex Desktop": text("Codex desktop app", "Codex 桌面版"),
    "codex_cli_rs": text("Terminal", "终端"),
    "codex_exec": "codex exec",
    "codex_vscode": "VS Code",
    "t3code": "T3 Code",
    "app": text("Antigravity app", "Antigravity 桌面版"),
    "insiders": "Antigravity Insiders",
  }[client] ?? client);

  const points = useMemo<StackPoint[]>(() => {
    const byDay = new Map((data?.trend ?? []).map((d) => [d.day, d.agents]));
    const today = new Date();
    return Array.from({ length: DAYS }, (_, i) => {
      const d = new Date(today.getFullYear(), today.getMonth(), today.getDate() - (DAYS - 1 - i));
      const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
      const day = byDay.get(key) ?? {};
      return { ts: dayStart(key), values: order.map((id) => day[id]?.total_tokens ?? 0) };
    });
  }, [data, order]);

  const sessions = useMemo(() => {
    const q = listQuery.trim().toLowerCase();
    return (data?.sessions ?? []).filter((s) =>
      (!shownAgent || s.agent === shownAgent)
      && (!q || [s.title, s.first_prompt, s.cwd, s.branch, ...s.models].some((v) => v.toLowerCase().includes(q))));
  }, [data, shownAgent, listQuery]);
  const trash = useMemo(() => {
    const q = listQuery.trim().toLowerCase();
    return (data?.trash ?? []).filter((t) => !q || [t.title, t.cwd].some((v) => v.toLowerCase().includes(q)));
  }, [data, listQuery]);

  function select(keys: string[], on: boolean) {
    setSelected((cur) => {
      const next = new Set(cur);
      for (const key of keys) {
        if (on) next.add(key);
        else next.delete(key);
      }
      return next;
    });
  }

  function stopSelecting() {
    setSelecting(false);
    setSelected(new Set());
  }

  // Moved at once, nothing asked: the toast's Undo (or Restore in the Trash) puts them back.
  async function moveToTrash(picked: Session[]) {
    const byAgent = new Map<string, string[]>();
    for (const s of picked) byAgent.set(s.agent, [...(byAgent.get(s.agent) ?? []), s.id]);
    const moved: Trashed[] = [];
    for (const [harness, ids] of byAgent) {
      try {
        const out = await jsonFetch<Moved>("/api/usage/harnesses/delete", { method: "POST", body: JSON.stringify({ agent: harness, ids }) });
        moved.push(...out.moved);
      } catch (e) {
        console.warn("sessions not moved to the trash", e);
      }
    }
    stopSelecting();
    if (moved.length > 0) {
      const gone = new Set(moved.map(sessionKey));
      setCachedSettings<Report>(HARNESSES_URL, (prev) => prev && {
        ...prev,
        sessions: prev.sessions.filter((s) => !gone.has(sessionKey(s))),
        trash: [...moved, ...(prev.trash ?? [])],
      });
      const keys = moved.map((t) => t.key);
      showToast(
        moved.length === 1
          ? text("Moved 1 session to Trash", "已将 1 个对话移到回收站")
          : text(`Moved ${moved.length} sessions to Trash`, `已将 ${moved.length} 个对话移到回收站`),
        { duration: UNDO_MS, action: { label: text("Undo", "撤销"), run: () => void restoreAll(keys) } },
      );
    }
    // Refused ones (started running since the list was read) come back with their reason.
    await refreshSettings(HARNESSES_URL);
  }

  async function restore(entry: Trashed) {
    setCachedSettings<Report>(HARNESSES_URL, (prev) => prev && { ...prev, trash: (prev.trash ?? []).filter((t) => t.key !== entry.key) });
    await restoreAll([entry.key]);
  }

  async function emptyTrash() {
    setEmptying(false);
    setCachedSettings<Report>(HARNESSES_URL, (prev) => prev && { ...prev, trash: [] });
    try {
      await jsonFetch("/api/usage/harnesses/purge", { method: "POST", body: JSON.stringify({ all: true }) });
    } catch (e) {
      console.warn("trash not emptied", e);
    }
    await refreshSettings(HARNESSES_URL);
  }
  const when = (ts: number) => dateText(text, ts, "dayTime");
  const estimateTip = text("At API list prices, not your subscription bill", "按 API 价格估算，不是订阅账单");

  const empty = data && data.agents.every((a) => a.calls === 0);
  const models = (data?.by_model ?? []).filter((r) => !shownAgent || r.agent === shownAgent);
  const clients = (data?.by_client ?? []).filter((r) => !shownAgent || r.agent === shownAgent);
  const trashCount = data?.trash?.length ?? 0;

  return (
    <>
      <SchemaSettings group="Harnesses" />
      {!data && <DelayedLoading delayMs={180} rows={4} />}
      {data && !data.enabled && (
        <ManageEmptyState
          compact
          icon={<Blocks />}
          title={text("Reading is turned off", "已关闭读取")}
          description={text(
            "Turn on reading above to see their sessions here.",
            "打开上方的读取开关后，这里会显示它们的对话。",
          )}
        />
      )}
      {data && data.enabled && empty && (
        <ManageEmptyState
          compact
          icon={<Blocks />}
          title={text("No Claude Code, Codex or Antigravity sessions", "没有 Claude Code、Codex 或 Antigravity 对话")}
          description={text(
            `Sessions from the last ${DAYS} days in ~/.claude, ~/.codex and ~/.gemini show here.`,
            `~/.claude、~/.codex 和 ~/.gemini 里最近 ${DAYS} 天的对话会显示在这里。`,
          )}
        />
      )}
      {data && data.enabled && !empty && (
        <>
          <div className={usage.section}>
            <h3 className={usage.sectionTitle}>{lastDays(text, DAYS)}</h3>
            <div className="grid grid-cols-[repeat(auto-fit,minmax(280px,1fr))] gap-3">
              {data.agents.map((a) => {
                const quota = data.quota.find((q) => q.agent === a.agent);
                return (
                  <div key={a.agent} className={usage.card}>
                    <div className="flex items-center gap-2">
                      <ProviderIcon id={ICON[a.agent] ?? a.agent} size={20} />
                      <span className={local.agentName}>{a.label}</span>
                      <span className={local.agentMeta}>{text(`${a.sessions} sessions`, `${a.sessions} 个对话`)}</span>
                    </div>
                    <div className="mt-2 mb-1 flex flex-wrap gap-x-6 gap-y-2">
                      <div><div className={usage.cardValue}>{fmtNum(a.total_tokens)}</div><div className={usage.cardLabel}>{text("Tokens", "Token")}</div></div>
                      <div><div className={usage.cardValue}>{fmtNum(a.output_tokens)}</div><div className={usage.cardLabel}>{text("Output", "输出")}</div></div>
                      <div>
                        <HoverTip label={estimateTip}><div className={usage.cardValue} tabIndex={0}>{cost(a.cost, a.unpriced_calls)}</div></HoverTip>
                        <div className={usage.cardLabel}>
                          {text("API estimate", "按 API 价估算")}
                          {a.unpriced_calls > 0 && <span className={usage.cardNote}> · {text(`${a.unpriced_calls} calls unpriced`, `${a.unpriced_calls} 次无价格`)}</span>}
                        </div>
                      </div>
                    </div>
                    {quota?.windows.map((w, i) => (
                      <div key={i} className={local.quota}>
                        <div className={local.quotaRow}>
                          <span>
                            {w.window_minutes && w.window_minutes >= 10080 ? text("Weekly limit", "每周额度")
                              : w.window_minutes && w.window_minutes <= 300 ? text("5-hour limit", "5 小时额度")
                              : text("Plan limit", "套餐额度")}
                            {quota.plan ? ` · ${quota.plan}` : ""}
                          </span>
                          <span>{text(`${Math.round(w.used_percent)}% used`, `已用 ${Math.round(w.used_percent)}%`)}</span>
                        </div>
                        <Progress
                          value={w.used_percent}
                          tone={w.used_percent >= 95 ? "danger" : w.used_percent >= 80 ? "warning" : "normal"}
                          className="h-1.5"
                          aria-label={text("Quota usage", "额度使用率")}
                        />
                        <div className={usage.cardLabel}>
                          {w.resets_at ? text(`Resets ${when(w.resets_at)}`, `${when(w.resets_at)} 重置`) + " · " : ""}
                          {quota.credits != null && i === 0 ? text(`Credits ${countText(text, quota.credits, "whole")}`, `点数 ${countText(text, quota.credits, "whole")}`) + " · " : ""}
                          {text(`as of ${when(quota.observed_at)}`, `截至 ${when(quota.observed_at)}`)}
                        </div>
                      </div>
                    ))}
                    {!quota && a.agent === "claude_code" && (
                      <div className={usage.cardLabel}>{text("Claude Code keeps no plan limits in its files.", "Claude Code 的文件里没有套餐额度。")}</div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          <div className={usage.section}>
            <h3 className={usage.sectionTitle}>{text("Daily tokens", "每日 Token")}</h3>
            <StackedBarChart
              points={points}
              colors={order.map(color)}
              format={(v) => fmtNum(Math.round(v))}
              formatTip={(v) => `${fmtNum(v)} tok`}
            />
            <div className={usage.legend}>
              {order.map((id) => (
                <span key={id} className="inline-flex items-center gap-[5px]">
                  <span className={usage.legendDot} style={{ background: color(id) }} />
                  {label(id)}
                </span>
              ))}
            </div>
          </div>

          <ManageSubnav
            className={`${usage.dimSubnav} flex-wrap gap-y-2! py-1.5!`}
            tabs={[
              { id: "", label: text("All", "全部") },
              ...data.agents.map((a) => ({ id: a.agent, label: a.label, count: a.sessions || undefined })),
              { id: TRASH, label: text("Trash", "回收站"), count: trashCount || undefined },
            ]}
            activeTab={agent}
            onTabChange={(id) => { setAgent(id); stopSelecting(); }}
            ariaLabel={text("Client", "客户端")}
            panelId="harness-sessions"
            end={
              <>
                <SearchInput value={query} onChange={setQuery} placeholder={text("Search sessions", "搜索对话")} className="w-[220px] max-w-full" />
                {agent === TRASH ? (
                  <Button variant="ghost" disabled={trashCount === 0} onClick={() => setEmptying(true)}>
                    {text("Empty Trash…", "清空回收站…")}
                  </Button>
                ) : (
                  <Button variant="ghost" aria-pressed={selecting} onClick={() => (selecting ? stopSelecting() : setSelecting(true))}>
                    {selecting ? text("Done", "完成") : text("Select", "选择")}
                  </Button>
                )}
              </>
            }
          />

          <div className={usage.section} id="harness-sessions" role="tabpanel">
            <h3 className={usage.sectionTitle}>{agent === TRASH ? text("Trash", "回收站") : text("Sessions", "对话")}</h3>
            {agent === TRASH ? (
              <TrashList trash={trash} label={label} onRestore={(t) => void restore(t)} />
            ) : sessions.length === 0 ? (
              <div className={usage.muted}>{text("No sessions match.", "没有匹配的对话。")}</div>
            ) : (
              <SessionList
                sessions={sessions}
                selecting={selecting}
                selected={selected}
                onSelect={select}
                onDelete={(picked) => void moveToTrash(picked)}
                clientName={clientName}
                label={label}
              />
            )}
            {selecting && agent !== TRASH && (
              <SelectionBar
                count={sessions.filter((s) => selected.has(sessionKey(s))).length}
                onCancel={stopSelecting}
                onDelete={() => void moveToTrash(sessions.filter((s) => selected.has(sessionKey(s))))}
              />
            )}
          </div>
          {emptying && (
            <ConfirmDialog
              title={text("Empty the trash?", "清空回收站？")}
              description={text(
                `${trashCount} deleted ${trashCount === 1 ? "session is" : "sessions are"} erased for good. This can't be undone.`,
                `回收站里的 ${trashCount} 个对话会被彻底删除，无法恢复。`,
              )}
              confirmLabel={text("Empty Trash", "清空回收站")}
              destructive
              onConfirm={() => void emptyTrash()}
              onCancel={() => setEmptying(false)}
            />
          )}

          {models.length > 0 && (
            <div className={usage.section}>
              <h3 className={usage.sectionTitle}>{text("By model", "按模型")}</h3>
              <div className="overflow-x-auto">
                <table className={usage.table}>
                  <thead>
                    <tr>
                      <th>{text("Model", "模型")}</th>
                      <th>{text("Client", "客户端")}</th>
                      <th className={usage.num}>{text("Input", "输入")}</th>
                      <th className={usage.num}>{text("Cache read", "缓存读取")}</th>
                      <th className={usage.num}>{text("Output", "输出")}</th>
                      <th className={usage.num}>{text("Calls", "调用")}</th>
                      <th className={usage.num}>{text("API estimate", "按 API 价估算")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {models.map((r) => (
                      <tr key={`${r.agent}:${r.model}`}>
                        <td className={usage.modelCell}>{r.model}</td>
                        <td>{label(r.agent)}</td>
                        <td className={usage.num}>{fmtNum(r.input_tokens + r.cache_write_tokens)}</td>
                        <td className={usage.num}>{fmtNum(r.cache_read_tokens)}</td>
                        <td className={usage.num}>{fmtNum(r.output_tokens)}</td>
                        <td className={usage.num}>{fmtNum(r.calls)}</td>
                        <td className={usage.num}>
                          {r.unpriced_calls === r.calls ? text("Unpriced", "无价格") : cost(r.cost, r.unpriced_calls)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {clients.length > 0 && (
            <div className={usage.section}>
              <h3 className={usage.sectionTitle}>{text("Started from", "启动来源")}</h3>
              <div className="overflow-x-auto">
                <table className={usage.table}>
                  <thead>
                    <tr>
                      <th>{text("App", "应用")}</th>
                      <th>{text("Client", "客户端")}</th>
                      <th className={usage.num}>{text("Calls", "调用")}</th>
                      <th className={usage.num}>{text("Tokens", "Token")}</th>
                      <th className={usage.num}>{text("API estimate", "按 API 价估算")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {clients.map((r) => (
                      <tr key={`${r.agent}:${r.client}`}>
                        <td className={usage.modelCell}>{clientName(r.client) || "—"}</td>
                        <td>{label(r.agent)}</td>
                        <td className={usage.num}>{fmtNum(r.calls)}</td>
                        <td className={usage.num}>{fmtNum(r.total_tokens)}</td>
                        <td className={usage.num}>{cost(r.cost, r.unpriced_calls)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}
    </>
  );
}
