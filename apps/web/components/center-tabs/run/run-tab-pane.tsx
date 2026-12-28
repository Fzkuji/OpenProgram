"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { MessageSquare, RefreshCw, Workflow } from "lucide-react";

import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { SimpleSelect, type SimpleSelectOption } from "@/components/ui/select";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { HoverTip } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { openSession } from "@/lib/tabs/navigation/open-session";
import {
  subscribeRunDagTurnEnd,
  subscribeRunDagUpdate,
  type RunDagPayload,
} from "@/lib/execution/run-dag-events";
import { layoutRunDag } from "@/lib/execution/run-dag-layout";
import { RunDagGraph } from "./run-dag-graph";
import { RunNodeInspector } from "./run-node-inspector";
import styles from "./run-tab-pane.module.css";

const SESSION_SCOPE_VALUE = "__session__";

function overallBadge(
  summary: { total: number; running: number; error: number; interrupted: number; paused: number },
  text: ReturnType<typeof useTranslation>["text"],
): {
  variant: BadgeVariant;
  label: string;
} {
  if (summary.total === 0) return { variant: "muted", label: text("Empty", "空") };
  if (summary.running > 0) return { variant: "accent", label: text("Running", "运行中") };
  if (summary.error > 0) return { variant: "destructive", label: text(`${summary.error} error`, `${summary.error} 错误`) };
  if (summary.interrupted > 0) return { variant: "warning", label: text("Interrupted", "已中断") };
  if (summary.paused > 0) return { variant: "warning", label: text("Paused", "已暂停") };
  return { variant: "success", label: text("Completed", "已完成") };
}

export function RunTabPane({
  sessionId,
  rootNodeId,
}: {
  sessionId: string;
  rootNodeId?: string;
}) {
  const { text } = useTranslation();
  const baseRoot = rootNodeId || "";
  const [overrideRoot, setOverrideRoot] = useState<{ base: string; value: string } | null>(null);
  const selectedRoot = overrideRoot && overrideRoot.base === baseRoot ? overrideRoot.value : baseRoot;
  const setSelectedRoot = useCallback((value: string) => {
    setOverrideRoot({ base: baseRoot, value });
  }, [baseRoot]);
  const [payload, setPayload] = useState<RunDagPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [viewMode, setViewMode] = useState<"graph" | "tree">("graph");
  const activeAbortRef = useRef<AbortController | null>(null);
  const refetchTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const hasPayloadRef = useRef(false);

  useEffect(() => {
    hasPayloadRef.current = Boolean(payload);
  }, [payload]);

  const fetchDag = useCallback(async (targetRoot: string) => {
    if (!sessionId) {
      setLoading(false);
      setError(text("No session selected.", "未选择对话。"));
      return;
    }
    activeAbortRef.current?.abort();
    const controller = new AbortController();
    activeAbortRef.current = controller;
    if (!hasPayloadRef.current) setLoading(true);
    const res = await wsRequest<RunDagPayload>(
      "get_run_dag",
      {
        session_id: sessionId,
        ...(targetRoot ? { root_node_id: targetRoot } : {}),
      },
      "run_dag",
      (data) => data.session_id === sessionId,
      30_000,
      { requestId: true, signal: controller.signal },
    );
    if (controller.signal.aborted) return;
    setLoading(false);
    if (!res) {
      setError(text("Unable to load run graph. Check connection and try again.", "无法加载运行图，请检查连接后重试。"));
      return;
    }
    if (!res.ok) {
      setError(res.error || text("Failed to project execution DAG.", "投影执行 DAG 失败。"));
      return;
    }
    setError(null);
    setPayload(res);
  }, [sessionId, text]);

  const scheduleRefetch = useCallback((targetRoot: string) => {
    if (refetchTimerRef.current) clearTimeout(refetchTimerRef.current);
    refetchTimerRef.current = setTimeout(() => {
      refetchTimerRef.current = null;
      void fetchDag(targetRoot);
    }, 250);
  }, [fetchDag]);

  useEffect(() => {
    let cancelled = false;
    void Promise.resolve().then(() => {
      if (!cancelled) void fetchDag(selectedRoot);
    });
    return () => {
      cancelled = true;
      activeAbortRef.current?.abort();
      if (refetchTimerRef.current) clearTimeout(refetchTimerRef.current);
    };
    // Re-fetch when session or selected run root changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, selectedRoot]);

  // Re-fetch on socket reconnect so a run that progressed while disconnected catches up.
  useEffect(() => {
    const onConnect = () => scheduleRefetch(selectedRoot);
    window.addEventListener("op:browser-connection", onConnect);
    return () => window.removeEventListener("op:browser-connection", onConnect);
  }, [scheduleRefetch, selectedRoot]);

  // Live updates from `tree_update` frames emitted during active program/workflow runs.
  useEffect(() => {
    const offTree = subscribeRunDagUpdate((event) => {
      if (event.sessionId !== sessionId) return;
      const matchesRoot = !selectedRoot
        || event.tree.path === selectedRoot
        || event.msgId === selectedRoot;
      if (selectedRoot && matchesRoot) {
        setPayload((current) => {
          if (!current) return current;
          return { ...current, tree: event.tree };
        });
      }
      scheduleRefetch(selectedRoot);
    });
    const offEnd = subscribeRunDagTurnEnd((event) => {
      if (event.sessionId !== sessionId) return;
      scheduleRefetch(selectedRoot);
    });
    return () => {
      offTree();
      offEnd();
    };
  }, [scheduleRefetch, selectedRoot, sessionId]);

  const layout = useMemo(
    () => layoutRunDag(payload?.tree ?? null, payload?.graph ?? []),
    [payload?.graph, payload?.tree],
  );

  // Derive a valid node selection so the inspector shows something immediately.
  const effectiveSelectedNodeId =
    selectedNodeId && layout.byId.has(selectedNodeId)
      ? selectedNodeId
      : (layout.nodes[0]?.id ?? null);

  const selectedItem = effectiveSelectedNodeId ? layout.byId.get(effectiveSelectedNodeId) ?? null : null;
  const parentItem = selectedItem?.parentId ? layout.byId.get(selectedItem.parentId) ?? null : null;
  const childItems = useMemo(
    () => (selectedItem ? selectedItem.childIds.flatMap((id) => {
      const child = layout.byId.get(id);
      return child ? [child] : [];
    }) : []),
    [layout.byId, selectedItem],
  );

  const scopeOptions = useMemo<SimpleSelectOption<string>[]>(() => {
    const options: SimpleSelectOption<string>[] = [
      { value: SESSION_SCOPE_VALUE, label: text("Full session graph", "完整对话图") },
    ];
    for (const run of payload?.runs ?? []) {
      options.push({
        value: run.id,
        label: `${run.name} (${run.status})`,
      });
    }
    if (selectedRoot && !(payload?.runs ?? []).some((r) => r.id === selectedRoot)) {
      options.push({ value: selectedRoot, label: selectedRoot });
    }
    return options;
  }, [payload?.runs, selectedRoot, text]);

  const badge = overallBadge(layout.summary, text);

  return (
    <section className={cn(styles.page, "flex h-full min-h-0 flex-col")} aria-label={text("Run graph", "运行图")}>
      <header className={cn(styles.header, "flex min-w-0 shrink-0 items-center justify-between gap-2 px-3 py-2")}>
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <Workflow size={16} className="shrink-0 text-text-muted" aria-hidden="true" />
          <SimpleSelect
            size="sm"
            value={selectedRoot || SESSION_SCOPE_VALUE}
            onValueChange={(value) => {
              setSelectedNodeId(null);
              setSelectedRoot(value === SESSION_SCOPE_VALUE ? "" : value);
            }}
            options={scopeOptions}
            aria-label={text("Select run", "选择运行")}
            className="max-w-[260px]"
          />
          <Badge variant={badge.variant} dot>
            {badge.label}
          </Badge>
          {layout.summary.total > 0 ? (
            <span className={cn(styles.stats, "inline-flex items-center gap-2 whitespace-nowrap")}>
              {text(`${layout.summary.total} nodes`, `${layout.summary.total} 个节点`)}
              {layout.summary.duration_ms > 0
                ? ` · ${(layout.summary.duration_ms / 1000).toFixed(layout.summary.duration_ms < 10_000 ? 2 : 1)}s`
                : ""}
            </span>
          ) : null}
        </div>

        <div className="flex min-w-0 items-center gap-2">
          <Tabs value={viewMode} onValueChange={(v) => setViewMode(v as "graph" | "tree")}>
            <TabsList>
              <TabsTrigger value="graph">{text("Graph", "图")}</TabsTrigger>
              <TabsTrigger value="tree">{text("Tree", "树")}</TabsTrigger>
            </TabsList>
          </Tabs>

          <HoverTip label={text("Refresh", "刷新")}>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={text("Refresh", "刷新")}
              onClick={() => void fetchDag(selectedRoot)}
            >
              <RefreshCw />
            </Button>
          </HoverTip>

          {sessionId ? (
            <HoverTip label={text("Open chat", "打开对话")}>
              <Button
                type="button"
                variant="elevated"
                size="sm"
                onClick={() => openSession(sessionId)}
              >
                <MessageSquare />
                <span>{text("Chat", "对话")}</span>
              </Button>
            </HoverTip>
          ) : null}
        </div>
      </header>

      {payload?.truncated ? (
        <div className={cn(styles.notice, "shrink-0 px-3 py-1.5")}>
          {text("Large node inputs or outputs were truncated for display.", "较大的节点输入或输出已截断显示。")}
        </div>
      ) : null}

      {error ? (
        <div className={cn(styles.emptyState, "flex flex-1 flex-col items-center justify-center gap-2.5 px-5 py-8 text-center")}>
          <p>{error}</p>
          <Button type="button" variant="elevated" size="sm" onClick={() => void fetchDag(selectedRoot)}>
            {text("Retry", "重试")}
          </Button>
        </div>
      ) : loading && !payload ? (
        <div className={cn(styles.emptyState, "flex flex-1 flex-col items-center justify-center gap-2.5 px-5 py-8 text-center")}>
          <span>{text("Loading execution graph…", "正在加载执行图…")}</span>
        </div>
      ) : layout.nodes.length === 0 ? (
        <div className={cn(styles.emptyState, "flex flex-1 flex-col items-center justify-center gap-2.5 px-5 py-8 text-center")}>
          <span>{text("No recorded execution nodes for this run yet.", "当前运行尚未记录执行节点。")}</span>
          {sessionId ? (
            <Button type="button" variant="elevated" size="sm" onClick={() => openSession(sessionId)}>
              {text("Open chat", "打开对话")}
            </Button>
          ) : null}
        </div>
      ) : (
        <div className="grid min-h-0 min-w-0 flex-1 grid-cols-1 grid-rows-[minmax(220px,1fr)_minmax(200px,42%)] @[780px]:grid-cols-[minmax(0,1fr)_minmax(280px,360px)] @[780px]:grid-rows-1">
          <RunDagGraph
            layout={layout}
            selectedId={effectiveSelectedNodeId}
            viewMode={viewMode}
            onSelectNode={setSelectedNodeId}
          />
          <RunNodeInspector
            item={selectedItem}
            parent={parentItem}
            childrenItems={childItems}
            onSelectNode={setSelectedNodeId}
          />
        </div>
      )}
    </section>
  );
}
