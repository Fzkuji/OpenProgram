"use client";

/**
 * Session Overview panel — right-sidebar view derived from persisted tool calls
 * (`get_session_artifacts`) plus live transcript rows:
 * - Outputs: files touched by write/edit/apply_patch, deduplicated, newest first.
 * - Subagents: label + status, clicking opens its row in the conversation.
 * - Sources: files read + URLs from web_search/fetch, deduplicated.
 */
import { memo, useCallback, useDeferredValue, useEffect, useMemo, useState, type MouseEvent } from "react";
import { ExternalLink, FileCode2, FileText, GitBranch, Globe, RefreshCw } from "lucide-react";

import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { useSessionStore } from "@/lib/session-store";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { onReconnected } from "@/lib/net/ws/changes";
import { useCurrentProject } from "@/lib/files/files-shared";
import {
  EMPTY_SESSION_ARTIFACTS,
  mergeLiveSessionArtifacts,
  resolveOverviewFileTarget,
  safeHttpUrl,
  type OverviewOutput,
  type OverviewSource,
  type OverviewSubagent,
  type SessionArtifacts,
} from "@/lib/chat/session-overview";
import type { ChatMsg } from "@/lib/chat/transcript/model/rows";
import { inspectSubAgent } from "@/components/chat/composer/inspect-sub-agent";
import { SectionHeader } from "@/components/sidebar/sessions/section-header";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Turning } from "@/components/ui/spinner";
import { HoverTip } from "@/components/ui/tooltip";
import { SidebarNotice } from "../sidebar-notice";
import { useRailPanelActivity } from "../use-deferred-rail-active";
import styles from "./session-overview-panel.module.css";

const NO_ROWS: Record<string, ChatMsg> = {};
const NO_ORDER: string[] = [];

function statusVariant(status: string): BadgeVariant {
  const s = status.toLowerCase();
  if (s === "running" || s === "queued" || s === "pending") return "accent";
  if (s === "completed" || s === "done") return "success";
  if (s === "errored" || s === "failed" || s === "stalled") return "destructive";
  if (s === "cancelled" || s === "stopped") return "warning";
  return "muted";
}

function statusLabel(status: string, text: (en: string, zh: string) => string): string {
  switch (status.toLowerCase()) {
    case "running": return text("Running", "运行中");
    case "queued":
    case "pending": return text("Queued", "排队中");
    case "cancelling": return text("Cancelling", "正在取消");
    case "completed":
    case "done": return text("Done", "已完成");
    case "errored":
    case "failed": return text("Failed", "失败");
    case "stalled": return text("Stalled", "停滞");
    case "cancelled":
    case "stopped": return text("Stopped", "已停止");
    default: return status;
  }
}

type ProjectRef = { id: string; path: string } | null;

const ROW_BASE_CLASS = cn(styles.row, "ui-list-item w-full text-left");
const FILE_ROW_CLASS = cn(ROW_BASE_CLASS, "disabled:cursor-default disabled:opacity-60");
const URL_ROW_CLASS = cn(ROW_BASE_CLASS, "no-underline");

// Memoized section lists keep collapsing one section or refreshing loading state
// from re-rendering hundreds of unchanged rows. Row tooltips delegate to the
// app-wide singleton ControlTips via `data-tip` instead of mounting one Radix
// HoverTip + Slot + 6 hooks per row.
const OverviewOutputsList = memo(function OverviewOutputsList({
  items,
  effectiveProject,
  onOpenFile,
  emptyLabel,
}: {
  items: readonly OverviewOutput[];
  effectiveProject: ProjectRef;
  onOpenFile: (rawPath: string) => void;
  emptyLabel: string;
}) {
  if (items.length === 0) {
    return <p className="px-2 py-1.5 text-fs-xs text-text-muted">{emptyLabel}</p>;
  }
  return (
    <div className={cn("flex flex-col gap-px", styles.sectionList)}>
      {items.map((item) => {
        const target = resolveOverviewFileTarget(item.path, effectiveProject);
        return (
          <button
            key={item.path}
            type="button"
            disabled={!target}
            data-tip={item.path}
            onClick={() => onOpenFile(item.path)}
            className={FILE_ROW_CLASS}
          >
            <FileCode2 size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
            <span className="min-w-0 flex-1 truncate text-fs-sm text-text-primary">
              {item.name}
            </span>
            <span className="shrink-0 text-fs-xs text-text-muted">
              {item.tool}
            </span>
          </button>
        );
      })}
    </div>
  );
});

const OverviewSubagentsList = memo(function OverviewSubagentsList({
  items,
  onFocusSubagent,
  text,
  emptyLabel,
}: {
  items: readonly OverviewSubagent[];
  onFocusSubagent: (item: OverviewSubagent, event: MouseEvent) => void;
  text: (en: string, zh: string) => string;
  emptyLabel: string;
}) {
  if (items.length === 0) {
    return <p className="px-2 py-1.5 text-fs-xs text-text-muted">{emptyLabel}</p>;
  }
  return (
    <div className={cn("flex flex-col gap-px", styles.sectionList)}>
      {items.map((item) => (
        <button
          key={item.id}
          type="button"
          data-tip={item.label}
          onClick={(event) => onFocusSubagent(item, event)}
          className={ROW_BASE_CLASS}
        >
          <GitBranch size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
          <span className="min-w-0 flex-1 truncate text-fs-sm text-text-primary">
            {item.label}
          </span>
          <Badge variant={statusVariant(item.status)} dot>
            {statusLabel(item.status, text)}
          </Badge>
        </button>
      ))}
    </div>
  );
});

const OverviewSourcesList = memo(function OverviewSourcesList({
  items,
  effectiveProject,
  onOpenFile,
  emptyLabel,
}: {
  items: readonly OverviewSource[];
  effectiveProject: ProjectRef;
  onOpenFile: (rawPath: string) => void;
  emptyLabel: string;
}) {
  if (items.length === 0) {
    return <p className="px-2 py-1.5 text-fs-xs text-text-muted">{emptyLabel}</p>;
  }
  return (
    <div className={cn("flex flex-col gap-px", styles.sectionList)}>
      {items.map((item) => {
        if (item.kind === "url") {
          const url = safeHttpUrl(item.target);
          if (!url) return null;
          return (
            <a
              key={`url:${url}`}
              href={url}
              target="_blank"
              rel="noopener noreferrer"
              data-tip={url}
              className={URL_ROW_CLASS}
            >
              <Globe size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
              <span className="min-w-0 flex-1 truncate text-fs-sm text-text-primary">
                {item.label}
              </span>
              <ExternalLink size={12} className="shrink-0 text-text-muted" aria-hidden="true" />
            </a>
          );
        }
        const target = resolveOverviewFileTarget(item.target, effectiveProject);
        return (
          <button
            key={`file:${item.target}`}
            type="button"
            disabled={!target}
            data-tip={item.target}
            onClick={() => onOpenFile(item.target)}
            className={FILE_ROW_CLASS}
          >
            <FileText size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
            <span className="min-w-0 flex-1 truncate text-fs-sm text-text-primary">
              {item.label}
            </span>
            <span className="shrink-0 text-fs-xs text-text-muted">
              {item.tool}
            </span>
          </button>
        );
      })}
    </div>
  );
});

export const SessionOverviewPanel = memo(function SessionOverviewPanel({
  sessionId,
  active,
}: {
  sessionId: string | null;
  active: boolean;
}) {
  const { text } = useTranslation();
  const { live, keepRendered } = useRailPanelActivity(active);
  const currentProject = useCurrentProject(keepRendered && sessionId ? { sessionId, chatKey: sessionId } : undefined);
  const [snapshot, setSnapshot] = useState<SessionArtifacts | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});

  // Subscribe to live transcript rows only while the panel is visible (and
  // defer Frame-0 open/tab-switch scans until rail motion settles).
  const rowMap = useSessionStore((s) => (keepRendered && sessionId ? s.rowsByView[sessionId] ?? NO_ROWS : NO_ROWS));
  const rowOrder = useSessionStore((s) => (keepRendered && sessionId ? s.messageOrder[sessionId] ?? NO_ORDER : NO_ORDER));
  const isRunning = useSessionStore((s) => Boolean(live && sessionId && s.runningTasks[sessionId]));

  const fetchArtifacts = useCallback(async (signal?: AbortSignal) => {
    if (!sessionId) {
      setSnapshot(null);
      setError(null);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const reply = await wsRequest<SessionArtifacts>(
        "get_session_artifacts",
        { session_id: sessionId },
        "session_artifacts",
        (data) => data.session_id === sessionId,
        12_000,
        { requestId: true, signal },
      );
      if (signal?.aborted) return;
      if (reply) setSnapshot(reply);
    } catch (err) {
      if (signal?.aborted) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [sessionId]);

  useEffect(() => {
    if (!live || !sessionId) return;
    const controller = new AbortController();
    void Promise.resolve().then(() => {
      if (!controller.signal.aborted) void fetchArtifacts(controller.signal);
    });
    const offReconnect = onReconnected(() => {
      void fetchArtifacts(controller.signal);
    });
    return () => {
      controller.abort();
      offReconnect();
    };
  }, [live, sessionId, fetchArtifacts]);

  // Refresh once a running turn finishes so persisted tool outputs/subagents settle.
  useEffect(() => {
    if (!live || !sessionId || isRunning) return;
    if (snapshot?.session_id !== sessionId) return;
    let cancelled = false;
    void Promise.resolve().then(() => {
      if (!cancelled) void fetchArtifacts();
    });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isRunning]);

  const liveRows = useMemo<ChatMsg[]>(() => {
    if (!keepRendered || !sessionId) return [];
    if (rowOrder.length) return rowOrder.map((id) => rowMap[id]).filter(Boolean);
    return Object.values(rowMap);
  }, [keepRendered, sessionId, rowMap, rowOrder]);
  const deferredLiveRows = useDeferredValue(liveRows);

  const data = useMemo(() => {
    if (!sessionId) return EMPTY_SESSION_ARTIFACTS;
    const base = snapshot?.session_id === sessionId ? snapshot : null;
    if (!keepRendered) return base ?? EMPTY_SESSION_ARTIFACTS;
    return mergeLiveSessionArtifacts(base, deferredLiveRows);
  }, [sessionId, keepRendered, snapshot, deferredLiveRows]);

  const effectiveProject = useMemo(() => {
    if (currentProject?.id && currentProject.path) {
      return { id: currentProject.id, path: currentProject.path };
    }
    if (data.project_id && data.project_path) {
      return { id: data.project_id, path: data.project_path };
    }
    return null;
  }, [currentProject, data.project_id, data.project_path]);

  const openFile = useCallback((rawPath: string) => {
    const target = resolveOverviewFileTarget(rawPath, effectiveProject);
    if (!target) return;
    useCenterTabs.getState().openFileTab(target.projectId, target.path);
  }, [effectiveProject]);

  // The sub-agent's row in the conversation opens; its branch only when that row is not loaded.
  const focusSubagent = useCallback((item: OverviewSubagent, event: MouseEvent) => {
    if (!sessionId) return;
    void inspectSubAgent({
      key: item.job_id || item.head_msg_id || item.card_id || item.id,
      cardId: item.card_id ?? "",
      anchorId: item.anchor_id ?? "",
      targetSessionId: item.session_id || sessionId,
      headId: item.head_msg_id ?? "",
      jobId: item.job_id ?? "",
    }, sessionId, event);
  }, [sessionId]);

  const toggle = useCallback((key: string) => {
    setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }));
  }, []);
  const toggleOutputs = useCallback(() => toggle("outputs"), [toggle]);
  const toggleSubagents = useCallback(() => toggle("subagents"), [toggle]);
  const toggleSources = useCallback(() => toggle("sources"), [toggle]);

  if (!sessionId) {
    return (
      <div className="flex h-full flex-col">
        <SidebarNotice>{text("Open a conversation to see its overview.", "打开一个对话以查看概览。")}</SidebarNotice>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex shrink-0 items-center justify-end px-2 pb-1">
        <HoverTip label={text("Refresh overview", "刷新概览")}>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            onClick={() => void fetchArtifacts()}
            disabled={loading}
            aria-label={text("Refresh overview", "刷新概览")}
          >
            <Turning active={loading}>
              <RefreshCw size={14} aria-hidden="true" />
            </Turning>
          </Button>
        </HoverTip>
      </div>

      {error && (
        <div role="alert" className="px-4 py-1 text-fs-xs text-accent-orange">
          {error}
        </div>
      )}

      <div className={cn("flex min-h-0 flex-1 flex-col overflow-y-auto px-2 pb-4", styles.scroller)}>
        {loading && !snapshot && !liveRows.length ? (
          <DelayedLoading loading rows={4} compact className="px-2 py-2" />
        ) : (
          <>
            {/* Outputs */}
            <section className="group/sec">
              <SectionHeader
                name={<>{text("Outputs", "输出")} <span className="text-text-muted">{data.outputs.length}</span></>}
                collapsible
                collapsed={Boolean(collapsed.outputs)}
                onToggle={toggleOutputs}
              />
              <MotionDrawer open={!collapsed.outputs}>
                <OverviewOutputsList
                  items={data.outputs}
                  effectiveProject={effectiveProject}
                  onOpenFile={openFile}
                  emptyLabel={text("No files written or edited yet.", "暂无写入或编辑的文件。")}
                />
              </MotionDrawer>
            </section>

            {/* Subagents */}
            <section className="group/sec">
              <SectionHeader
                name={<>{text("Subagents", "子 Agent")} <span className="text-text-muted">{data.subagents.length}</span></>}
                collapsible
                collapsed={Boolean(collapsed.subagents)}
                onToggle={toggleSubagents}
              />
              <MotionDrawer open={!collapsed.subagents}>
                <OverviewSubagentsList
                  items={data.subagents}
                  onFocusSubagent={focusSubagent}
                  text={text}
                  emptyLabel={text("No subagents in this conversation.", "此对话暂无子 Agent。")}
                />
              </MotionDrawer>
            </section>

            {/* Sources */}
            <section className="group/sec">
              <SectionHeader
                name={<>{text("Sources", "来源")} <span className="text-text-muted">{data.sources.length}</span></>}
                collapsible
                collapsed={Boolean(collapsed.sources)}
                onToggle={toggleSources}
              />
              <MotionDrawer open={!collapsed.sources}>
                <OverviewSourcesList
                  items={data.sources}
                  effectiveProject={effectiveProject}
                  onOpenFile={openFile}
                  emptyLabel={text("No files read or web URLs yet.", "暂无读取的文件或网页来源。")}
                />
              </MotionDrawer>
            </section>
          </>
        )}
      </div>
    </div>
  );
});
