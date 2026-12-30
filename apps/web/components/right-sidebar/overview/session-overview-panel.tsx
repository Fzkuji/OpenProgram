"use client";

/**
 * Session Overview panel — right-sidebar view derived from persisted tool calls
 * (`get_session_artifacts`) plus live transcript rows and branch state:
 * - Outputs: files touched by write/edit/apply_patch, deduplicated, newest first.
 * - Subagents: label + status, clicking focuses its branch or session.
 * - Sources: files read + URLs from web_search/fetch, deduplicated.
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import { ExternalLink, FileCode2, FileText, GitBranch, Globe, RefreshCw } from "lucide-react";

import { useTranslation } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { onReconnected } from "@/lib/net/ws/changes";
import { useCurrentProject } from "@/lib/files/files-shared";
import { useBranchLists } from "@/lib/chat/branch-lists";
import { switchBranch } from "@/lib/runtime-bridge/session/checkout";
import { navigate } from "@/lib/nav/navigate";
import {
  EMPTY_SESSION_ARTIFACTS,
  mergeLiveSessionArtifacts,
  resolveOverviewFileTarget,
  safeHttpUrl,
  type OverviewBranchRef,
  type OverviewSubagent,
  type SessionArtifacts,
} from "@/lib/chat/session-overview";
import type { ChatMsg } from "@/lib/chat/transcript/model/rows";
import { SectionHeader } from "@/components/sidebar/sessions/section-header";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Turning } from "@/components/ui/spinner";
import { HoverTip } from "@/components/ui/tooltip";
import { SidebarNotice } from "../sidebar-notice";

const NO_ROWS: Record<string, ChatMsg> = {};
const NO_ORDER: string[] = [];

function statusVariant(status: string): BadgeVariant {
  const s = status.toLowerCase();
  if (s === "running" || s === "active" || s === "queued" || s === "pending") return "accent";
  if (s === "completed" || s === "done") return "success";
  if (s === "errored" || s === "failed" || s === "stalled") return "destructive";
  if (s === "cancelled" || s === "stopped") return "warning";
  return "muted";
}

function statusLabel(status: string, text: (en: string, zh: string) => string): string {
  switch (status.toLowerCase()) {
    case "running": return text("Running", "运行中");
    case "active": return text("Active", "当前");
    case "queued":
    case "pending": return text("Pending", "等待中");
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

export function SessionOverviewPanel({
  sessionId,
  active,
}: {
  sessionId: string | null;
  active: boolean;
}) {
  const { text } = useTranslation();
  const currentProject = useCurrentProject(sessionId ? { sessionId, chatKey: sessionId } : undefined);
  const [snapshot, setSnapshot] = useState<SessionArtifacts | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});

  // Subscribe to live transcript rows only while the panel is visible.
  const rowMap = useSessionStore((s) => (active && sessionId ? s.rowsByView[sessionId] ?? NO_ROWS : NO_ROWS));
  const rowOrder = useSessionStore((s) => (active && sessionId ? s.messageOrder[sessionId] ?? NO_ORDER : NO_ORDER));
  const isRunning = useSessionStore((s) => Boolean(sessionId && s.runningTasks[sessionId]));
  const branchRows = useBranchLists((s) => (active && sessionId ? s.lists[sessionId]?.rows : undefined));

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
    if (!active || !sessionId) return;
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
  }, [active, sessionId, fetchArtifacts]);

  // Refresh once a running turn finishes so persisted tool outputs/subagents settle.
  useEffect(() => {
    if (!active || !sessionId || isRunning) return;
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
    if (!active || !sessionId) return [];
    if (rowOrder.length) return rowOrder.map((id) => rowMap[id]).filter(Boolean);
    return Object.values(rowMap);
  }, [active, sessionId, rowMap, rowOrder]);

  const branches = useMemo<OverviewBranchRef[]>(() => {
    if (!branchRows?.length) return [];
    return branchRows.map((row) => ({
      branchId: row.branch_id,
      head: row.head_msg_id ?? "",
      name: row.name || null,
      active: Boolean(row.active),
      updatedAt: row.updated_at ?? null,
      runtimeStarted: Boolean(row.runtime_started),
      subAgent: Boolean(row.sub_agent),
    }));
  }, [branchRows]);

  const data = useMemo(() => {
    if (!sessionId) return EMPTY_SESSION_ARTIFACTS;
    const base = snapshot?.session_id === sessionId ? snapshot : null;
    return mergeLiveSessionArtifacts(base, liveRows, branches);
  }, [sessionId, snapshot, liveRows, branches]);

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

  const focusSubagent = useCallback((item: OverviewSubagent) => {
    if (!sessionId) return;
    if (item.head_msg_id && (item.branch_id || !item.session_id || item.session_id === sessionId)) {
      void switchBranch(sessionId, item.head_msg_id, item.branch_id ?? undefined);
      return;
    }
    if (item.session_id && item.session_id !== sessionId) {
      navigate(`/s/${encodeURIComponent(item.session_id)}`);
    }
  }, [sessionId]);

  const toggle = (key: string) => setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }));

  if (!sessionId) {
    return (
      <div className="flex h-full flex-col">
        <SidebarNotice>{text("Open a conversation to see its overview.", "打开一个对话以查看概览。")}</SidebarNotice>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex shrink-0 items-center justify-between gap-2 px-3 pb-1">
        <span className="text-fs-sm font-medium text-text-secondary">
          {text("Overview", "概览")}
        </span>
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
      </div>

      {error && (
        <div role="alert" className="px-3 py-1 text-fs-xs text-accent-orange">
          {error}
        </div>
      )}

      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto px-1 pb-4">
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
                onToggle={() => toggle("outputs")}
              />
              <MotionDrawer open={!collapsed.outputs}>
                {data.outputs.length === 0 ? (
                  <p className="px-3 py-1.5 text-fs-xs text-text-muted">
                    {text("No files written or edited yet.", "暂无写入或编辑的文件。")}
                  </p>
                ) : (
                  <div className="flex flex-col gap-px px-1">
                    {data.outputs.map((item) => {
                      const target = resolveOverviewFileTarget(item.path, effectiveProject);
                      return (
                        <HoverTip key={item.path} label={item.path}>
                          <button
                            type="button"
                            disabled={!target}
                            onClick={() => openFile(item.path)}
                            className="ui-list-item w-full text-left disabled:cursor-default disabled:opacity-60"
                          >
                            <FileCode2 size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
                            <span className="min-w-0 flex-1 truncate text-fs-sm text-text-primary">
                              {item.name}
                            </span>
                            <span className="shrink-0 text-fs-xs text-text-muted">
                              {item.tool}
                            </span>
                          </button>
                        </HoverTip>
                      );
                    })}
                  </div>
                )}
              </MotionDrawer>
            </section>

            {/* Subagents */}
            <section className="group/sec">
              <SectionHeader
                name={<>{text("Subagents", "子 Agent")} <span className="text-text-muted">{data.subagents.length}</span></>}
                collapsible
                collapsed={Boolean(collapsed.subagents)}
                onToggle={() => toggle("subagents")}
              />
              <MotionDrawer open={!collapsed.subagents}>
                {data.subagents.length === 0 ? (
                  <p className="px-3 py-1.5 text-fs-xs text-text-muted">
                    {text("No subagents in this conversation.", "此对话暂无子 Agent。")}
                  </p>
                ) : (
                  <div className="flex flex-col gap-px px-1">
                    {data.subagents.map((item) => {
                      const clickable = Boolean(item.head_msg_id || (item.session_id && item.session_id !== sessionId));
                      return (
                        <HoverTip key={item.id} label={item.label}>
                          <button
                            type="button"
                            disabled={!clickable}
                            onClick={() => focusSubagent(item)}
                            className="ui-list-item w-full text-left disabled:cursor-default disabled:opacity-70"
                          >
                            <GitBranch size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
                            <span className="min-w-0 flex-1 truncate text-fs-sm text-text-primary">
                              {item.label}
                            </span>
                            <Badge variant={statusVariant(item.status)} dot>
                              {statusLabel(item.status, text)}
                            </Badge>
                          </button>
                        </HoverTip>
                      );
                    })}
                  </div>
                )}
              </MotionDrawer>
            </section>

            {/* Sources */}
            <section className="group/sec">
              <SectionHeader
                name={<>{text("Sources", "来源")} <span className="text-text-muted">{data.sources.length}</span></>}
                collapsible
                collapsed={Boolean(collapsed.sources)}
                onToggle={() => toggle("sources")}
              />
              <MotionDrawer open={!collapsed.sources}>
                {data.sources.length === 0 ? (
                  <p className="px-3 py-1.5 text-fs-xs text-text-muted">
                    {text("No files read or web URLs yet.", "暂无读取的文件或网页来源。")}
                  </p>
                ) : (
                  <div className="flex flex-col gap-px px-1">
                    {data.sources.map((item) => {
                      if (item.kind === "url") {
                        const url = safeHttpUrl(item.target);
                        if (!url) return null;
                        return (
                          <HoverTip key={`url:${url}`} label={url}>
                            <a
                              href={url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="ui-list-item w-full text-left no-underline"
                            >
                              <Globe size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
                              <span className="min-w-0 flex-1 truncate text-fs-sm text-text-primary">
                                {item.label}
                              </span>
                              <ExternalLink size={12} className="shrink-0 text-text-muted" aria-hidden="true" />
                            </a>
                          </HoverTip>
                        );
                      }
                      const target = resolveOverviewFileTarget(item.target, effectiveProject);
                      return (
                        <HoverTip key={`file:${item.target}`} label={item.target}>
                          <button
                            type="button"
                            disabled={!target}
                            onClick={() => openFile(item.target)}
                            className="ui-list-item w-full text-left disabled:cursor-default disabled:opacity-60"
                          >
                            <FileText size={14} className="shrink-0 text-text-muted" aria-hidden="true" />
                            <span className="min-w-0 flex-1 truncate text-fs-sm text-text-primary">
                              {item.label}
                            </span>
                            <span className="shrink-0 text-fs-xs text-text-muted">
                              {item.tool}
                            </span>
                          </button>
                        </HoverTip>
                      );
                    })}
                  </div>
                )}
              </MotionDrawer>
            </section>
          </>
        )}
      </div>
    </div>
  );
}
