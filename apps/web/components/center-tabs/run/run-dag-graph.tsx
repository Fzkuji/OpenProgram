"use client";

import { useMemo, useState } from "react";
import { Minus, Plus, RotateCcw } from "lucide-react";

import { Button } from "@/components/ui/button";
import { HoverTip } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import {
  relatedEdgeIds,
  type PositionedRunNode,
  type RunDagLayout,
} from "@/lib/execution/run-dag-layout";
import styles from "./run-tab-pane.module.css";

function dotClass(tone: PositionedRunNode["statusTone"]): string {
  if (tone === "running") return styles.dotRunning;
  if (tone === "error") return styles.dotError;
  if (tone === "interrupted") return styles.dotInterrupted;
  if (tone === "paused") return styles.dotPaused;
  return "";
}

function cardToneClass(tone: PositionedRunNode["statusTone"]): string {
  if (tone === "running") return styles.nodeCardRunning;
  if (tone === "error") return styles.nodeCardError;
  if (tone === "interrupted") return styles.nodeCardInterrupted;
  if (tone === "paused") return styles.nodeCardPaused;
  return "";
}

function shortDuration(ms?: number): string {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)}s`;
}

export function RunDagGraph({
  layout,
  selectedId,
  viewMode,
  onSelectNode,
}: {
  layout: RunDagLayout;
  selectedId: string | null;
  viewMode: "graph" | "tree";
  onSelectNode: (id: string) => void;
}) {
  const { text } = useTranslation();
  const [zoom, setZoom] = useState(1);

  const highlightedEdges = useMemo(
    () => relatedEdgeIds(layout, selectedId),
    [layout, selectedId],
  );

  if (viewMode === "tree") {
    return (
      <div className={cn(styles.canvasPane, "relative flex min-h-0 min-w-0 flex-col overflow-hidden")}>
        <div className="min-h-0 min-w-0 flex-1 overflow-auto" role="listbox" aria-label={text("Execution steps", "执行步骤")}>
          <div className="flex flex-col gap-1 p-3">
            {layout.nodes.map((item) => {
              const selected = item.id === selectedId;
              const dur = shortDuration(item.node.duration_ms);
              return (
                <button
                  key={item.id}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  className={cn(
                    styles.treeRow,
                    "flex w-full items-center gap-2 px-2.5 py-[7px]",
                    selected && styles.treeRowSelected,
                  )}
                  style={{ paddingLeft: `${10 + item.depth * 18}px` }}
                  onClick={() => onSelectNode(item.id)}
                >
                  <span className={cn(styles.statusDot, "size-[7px] shrink-0", dotClass(item.statusTone))} aria-hidden="true" />
                  <span className={cn(styles.nodeName, "min-w-0 flex-1 truncate")}>{item.node.name || item.id}</span>
                  <span className={cn(styles.nodeKind, "shrink-0")}>{item.kindLabel}</span>
                  {item.preview ? <span className="min-w-0 flex-1 truncate">{item.preview}</span> : null}
                  {dur ? <span className={cn(styles.nodeDuration, "shrink-0")}>{dur}</span> : null}
                </button>
              );
            })}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className={cn(styles.canvasPane, "relative flex min-h-0 min-w-0 flex-col overflow-hidden")}>
      <div className="min-h-0 min-w-0 flex-1 overflow-auto" aria-label={text("Execution DAG", "执行 DAG")}>
        <div
          className="relative origin-top-left"
          style={{
            width: Math.max(layout.width, 320),
            height: Math.max(layout.height, 240),
            transform: `scale(${zoom})`,
          }}
        >
          <svg
            className="pointer-events-none absolute inset-0 overflow-visible"
            width={Math.max(layout.width, 320)}
            height={Math.max(layout.height, 240)}
            aria-hidden="true"
          >
            {layout.edges.map((edge) => {
              const dx = Math.max(24, (edge.x2 - edge.x1) * 0.5);
              const d = `M ${edge.x1} ${edge.y1} C ${edge.x1 + dx} ${edge.y1}, ${edge.x2 - dx} ${edge.y2}, ${edge.x2} ${edge.y2}`;
              const highlighted = highlightedEdges.has(edge.id);
              return (
                <path
                  key={edge.id}
                  d={d}
                  className={cn(
                    styles.edge,
                    highlighted && styles.edgeHighlighted,
                    edge.error && styles.edgeError,
                    edge.active && styles.edgeActive,
                  )}
                />
              );
            })}
          </svg>

          {layout.nodes.map((item) => {
            const selected = item.id === selectedId;
            const dur = shortDuration(item.node.duration_ms);
            return (
              <button
                key={item.id}
                type="button"
                data-run-node-id={item.id}
                aria-pressed={selected}
                className={cn(
                  styles.nodeCard,
                  "absolute flex flex-col justify-between gap-1 overflow-hidden px-2.5 py-2",
                  cardToneClass(item.statusTone),
                  selected && styles.nodeCardSelected,
                )}
                style={{
                  left: item.x,
                  top: item.y,
                  width: item.width,
                  height: item.height,
                }}
                onClick={() => onSelectNode(item.id)}
              >
                <span className="flex min-w-0 items-center gap-1.5">
                  <span className={cn(styles.statusDot, "size-[7px] shrink-0", dotClass(item.statusTone))} aria-hidden="true" />
                  <span className={cn(styles.nodeName, "min-w-0 flex-1 truncate")}>{item.node.name || item.id}</span>
                  <span className={cn(styles.nodeKind, "shrink-0")}>{item.kindLabel}</span>
                </span>
                <span className={cn(styles.nodeMeta, "flex min-w-0 items-center gap-1.5")}>
                  <span className="min-w-0 flex-1 truncate">
                    {item.preview || item.id}
                  </span>
                  {dur ? <span className={cn(styles.nodeDuration, "shrink-0")}>{dur}</span> : null}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      <div className={cn(styles.zoomControls, "absolute right-3 bottom-3 inline-flex items-center gap-1 p-1")} role="toolbar" aria-label={text("Graph zoom", "图缩放")}>
        <HoverTip label={text("Zoom out", "缩小")}>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={text("Zoom out", "缩小")}
            onClick={() => setZoom((z) => Math.max(0.4, Math.round((z - 0.15) * 100) / 100))}
          >
            <Minus />
          </Button>
        </HoverTip>
        <span className={cn(styles.zoomLabel, "min-w-[42px] text-center")}>{Math.round(zoom * 100)}%</span>
        <HoverTip label={text("Zoom in", "放大")}>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={text("Zoom in", "放大")}
            onClick={() => setZoom((z) => Math.min(2, Math.round((z + 0.15) * 100) / 100))}
          >
            <Plus />
          </Button>
        </HoverTip>
        <HoverTip label={text("Reset zoom", "重置缩放")}>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={text("Reset zoom", "重置缩放")}
            onClick={() => setZoom(1)}
          >
            <RotateCcw />
          </Button>
        </HoverTip>
      </div>
    </div>
  );
}
