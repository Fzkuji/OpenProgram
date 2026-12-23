"use client";

// Settings → Third-Party Harnesses → Sessions: the sessions by the folder they
// ran in (the most recently used folder open, the others folded), a row's
// details on a click, and moving sessions to OpenProgram's trash, one by its
// trash button or many by Select. A move asks nothing: the trash puts them back
// (the toast's Undo, or Restore in the Trash segment); only Empty Trash, which
// erases, confirms. A session that can't be moved now (running, held open by its
// agent, kept by an app) shows its control disabled, the reason in its tip.
// After yetone/magpie's Sessions page (internal/gui, sessions-manage.test.cjs).
// Backed by openprogram/models/usage/harnesses/manage.py.

import { Fragment, useMemo, useState } from "react";
import { ChevronRight, Trash2 } from "lucide-react";

import usage from "../token-usage/usage.module.css";
import { fmtCost, fmtNum } from "../token-usage";
import { ProviderIcon } from "../providers/icons/provider-icon";
import local from "./harnesses.module.css";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { CopyButton } from "@/components/ui/copy-button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { HoverTip } from "@/components/ui/tooltip";
import { formatBytes } from "@/lib/files/archive";
import { useSettingsData } from "@/lib/prefs/settings-cache";
import { harnessSessionUrl } from "@/lib/settings/settings-urls";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type Totals = {
  calls: number;
  input_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cost: number;
  unpriced_calls: number;
};

export type Session = Totals & {
  agent: string;
  id: string;
  title: string;
  first_prompt: string;
  cwd: string;
  branch: string;
  client: string;
  models: string[];
  first_ts: number;
  last_ts: number;
  resume: string;
  path?: string;
  files?: number;
  size?: number;
  deletable?: boolean;
  /** Why it can't be moved to the trash now: running, open, app, cowork, gone. */
  undeletable?: string;
};

export type Trashed = {
  key: string;
  agent: string;
  id: string;
  title: string;
  cwd: string;
  last: number | null;
  deleted: number;
  size: number;
  files: number;
};

type Detail = { messages: number | null; files: number; size: number; paths: string[] };

/** Each harness's mark: the maker whose models it runs. */
export const ICON: Record<string, string> = { claude_code: "anthropic", codex: "openai", agy: "antigravity", antigravity: "antigravity-color" };
/** A folder shows this many sessions until asked for all. */
const SHOWN = 20;

export const sessionKey = (s: { agent: string; id: string }) => `${s.agent}:${s.id}`;

export function folderName(path: string): string {
  return path.split("/").filter(Boolean).pop() ?? "";
}

function cost(value: number, unpriced: number): string {
  return fmtCost(value) + (unpriced > 0 ? "+" : "");
}

function useAgo() {
  const { text } = useTranslation();
  return (ts: number) => {
    const s = Date.now() / 1000 - ts;
    if (s < 60) return text("just now", "刚刚");
    if (s < 3600) return text(`${Math.max(1, Math.round(s / 60))}m ago`, `${Math.max(1, Math.round(s / 60))} 分钟前`);
    if (s < 86400) return text(`${Math.round(s / 3600)}h ago`, `${Math.round(s / 3600)} 小时前`);
    return text(`${Math.round(s / 86400)}d ago`, `${Math.round(s / 86400)} 天前`);
  };
}

function filesText(text: (en: string, zh: string) => string, files: number, size: number): string {
  return text(`${files} ${files === 1 ? "file" : "files"}`, `${files} 个文件`) + ` · ${formatBytes(size)}`;
}

type Group = { cwd: string; sessions: Session[] };

export function SessionList({
  sessions,
  selecting,
  selected,
  onSelect,
  onDelete,
  clientName,
  label,
}: {
  sessions: Session[];
  selecting: boolean;
  selected: Set<string>;
  onSelect: (keys: string[], on: boolean) => void;
  onDelete: (sessions: Session[]) => void;
  clientName: (client: string) => string;
  label: (agent: string) => string;
}) {
  const { text } = useTranslation();
  const ago = useAgo();
  // A folder the person opened or folded; the rest follow the default (the newest open).
  const [folded, setFolded] = useState<Record<string, boolean>>({});
  const [full, setFull] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState<string | null>(null);

  const groups = useMemo(() => {
    const byCwd = new Map<string, Group>();
    for (const s of sessions) {
      const group = byCwd.get(s.cwd) ?? { cwd: s.cwd, sessions: [] };
      group.sessions.push(s);
      byCwd.set(s.cwd, group);
    }
    return [...byCwd.values()];
  }, [sessions]);

  const why = (s: Session) => {
    const where = clientName(s.client) || label(s.agent);
    switch (s.undeletable) {
      case "running": return text(`Still running in ${where}. Delete it once it stops.`, `还在 ${where} 里运行，停下后再删除。`);
      case "open": return text(`Open in ${where}. Close it there to delete it.`, `正在 ${where} 里打开，在那里关掉后再删除。`);
      case "app": return text("The Antigravity app keeps this conversation in its own database. Delete it in the app.", "Antigravity 桌面版把这个对话存在自己的数据库里，请在 App 里删除。");
      case "cowork": return text("A Cowork session the Claude desktop app keeps. Delete it in the app.", "这是 Claude 桌面版保存的 Cowork 会话，请在 App 里删除。");
      default: return text("Its files are gone.", "它的文件已经不在了。");
    }
  };

  return (
    <div className={local.sessions}>
      {groups.map((g, gi) => {
        const open = folded[g.cwd] ?? gi === 0;
        const deletable = g.sessions.filter((s) => s.deletable).map(sessionKey);
        const picked = deletable.filter((k) => selected.has(k)).length;
        const shown = full.has(g.cwd) ? g.sessions : g.sessions.slice(0, SHOWN);
        return (
          <div key={g.cwd} className={local.group}>
            <div className={local.folder}>
              {selecting && (
                <Checkbox
                  checked={picked > 0 && picked === deletable.length ? true : picked > 0 ? "indeterminate" : false}
                  disabled={deletable.length === 0}
                  onCheckedChange={(on) => onSelect(deletable, on === true)}
                  aria-label={text(`Select the sessions in ${folderName(g.cwd) || "this folder"}`, `选择 ${folderName(g.cwd) || "这个文件夹"} 里的会话`)}
                />
              )}
              <button
                type="button"
                className={local.folderToggle}
                aria-expanded={open}
                onClick={() => setFolded((f) => ({ ...f, [g.cwd]: !open }))}
              >
                <ChevronRight className={cn("op-disclosure-chev", local.chevron)} data-open={open || undefined} aria-hidden="true" />
                <span className={local.folderName}>{folderName(g.cwd) || text("No folder", "没有文件夹")}</span>
                <span className={`${local.folderPath} max-[560px]:hidden`}>{g.cwd}</span>
                <span className={local.folderCount}>{g.sessions.length}</span>
              </button>
            </div>
            <MotionDrawer open={open} innerClassName="flex flex-col">
              {shown.map((s) => {
                const key = sessionKey(s);
                return (
                  <Fragment key={key}>
                    <div
                      className={`${local.session} grid-cols-[auto_minmax(0,1fr)_auto_auto_auto] max-[560px]:grid-cols-[auto_minmax(0,1fr)_auto_auto]`}
                      data-selecting={selecting || undefined}
                    >
                      {selecting && (
                        <HoverTip label={why(s)} disabled={!!s.deletable}>
                          <span className="inline-flex" tabIndex={s.deletable ? -1 : 0}>
                            <Checkbox
                              checked={selected.has(key)}
                              disabled={!s.deletable}
                              onCheckedChange={(on) => onSelect([key], on === true)}
                              aria-label={text(`Select ${s.title || "session"}`, `选择 ${s.title || "会话"}`)}
                            />
                          </span>
                        </HoverTip>
                      )}
                      <ProviderIcon id={ICON[s.agent] ?? s.agent} size={20} />
                      <button
                        type="button"
                        className={local.sessionMain}
                        aria-expanded={expanded === key}
                        onClick={() => (selecting && s.deletable
                          ? onSelect([key], !selected.has(key))
                          : setExpanded(expanded === key ? null : key))}
                      >
                        <div className={local.sessionTitle}>{s.title || text("Untitled session", "未命名会话")}</div>
                        <div className={local.sessionMeta}>
                          {[s.branch, s.models.slice(0, 2).join(", "), clientName(s.client), ago(s.last_ts)].filter(Boolean).join(" · ")}
                        </div>
                      </button>
                      <div className={`${local.sessionNum} max-[560px]:hidden`}>
                        {fmtNum(s.total_tokens)}
                        <div className={local.sessionMeta}>{text(`${s.calls.toLocaleString()} calls`, `${s.calls.toLocaleString()} 次调用`)}</div>
                      </div>
                      <div className={local.sessionNum}>{cost(s.cost, s.unpriced_calls)}</div>
                      <div className="flex items-center gap-[2px]">
                        {s.resume ? (
                          <CopyButton value={s.resume} label={text("Copy the command that continues it", "复制继续这个会话的命令")} size="icon-sm" />
                        ) : (
                          // the Antigravity app has no command that continues a conversation
                          <span className="w-[var(--ui-button-h-sm)]" />
                        )}
                        {s.deletable ? (
                          <HoverTip label={text("Move to Trash", "移到回收站")}>
                            <Button variant="ghost" size="icon-sm" aria-label={text("Move to Trash", "移到回收站")} onClick={() => onDelete([s])}>
                              <Trash2 />
                            </Button>
                          </HoverTip>
                        ) : (
                          // a disabled button takes no pointer: the tip sits on a focusable wrapper
                          <HoverTip label={why(s)}>
                            <span tabIndex={0} className="inline-flex">
                              <Button variant="ghost" size="icon-sm" disabled aria-label={text("Move to Trash", "移到回收站")}>
                                <Trash2 />
                              </Button>
                            </span>
                          </HoverTip>
                        )}
                      </div>
                    </div>
                    <MotionDrawer open={expanded === key} slidePx={6} scaleFrom={0.99}>
                      <SessionDetail session={s} />
                    </MotionDrawer>
                  </Fragment>
                );
              })}
              {shown.length < g.sessions.length && (
                <Button variant="ghost" size="sm" className="self-start" onClick={() => setFull((f) => new Set(f).add(g.cwd))}>
                  {text(`Show all ${g.sessions.length}`, `显示全部 ${g.sessions.length} 个`)}
                </Button>
              )}
            </MotionDrawer>
          </div>
        );
      })}
    </div>
  );
}

function SessionDetail({ session: s }: { session: Session }) {
  const { text } = useTranslation();
  const detail = useSettingsData<Detail>(harnessSessionUrl(s.agent, s.id));
  const files = detail?.files ?? s.files ?? 0;
  const size = detail?.size ?? s.size ?? 0;
  const path = detail?.paths[0] ?? s.path ?? "";
  return (
    <dl className={`${local.detail} grid grid-cols-[110px_minmax(0,1fr)] max-[560px]:grid-cols-1 gap-x-[14px] gap-y-1.5 pt-1 pr-[14px] pb-[14px] pl-[44px] max-[560px]:pl-[14px]`}>
      <dt>{text("Session ID", "会话 ID")}</dt>
      <dd>{s.id}</dd>
      {s.resume && (
        <>
          <dt>{text("Resume", "继续")}</dt>
          <dd>{s.resume}</dd>
        </>
      )}
      {path && (
        <>
          <dt>{text("Files", "文件")}</dt>
          <dd>{path} · {filesText(text, files, size)}</dd>
        </>
      )}
      {detail?.messages != null && (
        <>
          <dt>{text("Messages", "消息")}</dt>
          <dd>{detail.messages.toLocaleString()}</dd>
        </>
      )}
    </dl>
  );
}

export function TrashList({
  trash,
  label,
  onRestore,
}: {
  trash: Trashed[];
  label: (agent: string) => string;
  onRestore: (entry: Trashed) => void;
}) {
  const { text } = useTranslation();
  const ago = useAgo();
  if (trash.length === 0) return <div className={usage.muted}>{text("The trash is empty.", "回收站是空的。")}</div>;
  return (
    <div className={local.sessions}>
      {trash.map((t) => (
        <div key={t.key} className={local.session} data-trash>
          <ProviderIcon id={ICON[t.agent] ?? t.agent} size={20} />
          <div className={local.sessionMain}>
            <div className={local.sessionTitle}>{t.title || text("Untitled session", "未命名会话")}</div>
            <div className={local.sessionMeta}>
              {[folderName(t.cwd), label(t.agent), text(`deleted ${ago(t.deleted)}`, `${ago(t.deleted)}删除`), filesText(text, t.files, t.size)].filter(Boolean).join(" · ")}
            </div>
          </div>
          <Button variant="elevated" size="sm" onClick={() => onRestore(t)}>{text("Restore", "恢复")}</Button>
        </div>
      ))}
    </div>
  );
}

export function SelectionBar({ count, onCancel, onDelete }: { count: number; onCancel: () => void; onDelete: () => void }) {
  const { text } = useTranslation();
  return (
    <div className={local.selectionBar} role="toolbar" aria-label={text("Selected sessions", "已选会话")}>
      <span className={local.selectionCount}>{text(`${count} selected`, `已选 ${count} 个`)}</span>
      <span className="flex-1" />
      <Button variant="elevated" size="sm" onClick={onCancel}>{text("Cancel", "取消")}</Button>
      <Button variant="destructive" size="sm" disabled={count === 0} onClick={onDelete}>{text("Move to Trash", "移到回收站")}</Button>
    </div>
  );
}
