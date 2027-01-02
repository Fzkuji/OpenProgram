"use client";

import { ArrowUpRight, CornerDownRight } from "lucide-react";

import { Badge, type BadgeVariant } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { formatIoValue, type PositionedRunNode } from "@/lib/execution/run-dag-layout";
import { cn } from "@/lib/utils";
import styles from "./run-tab-pane.module.css";

function statusBadgeVariant(tone: PositionedRunNode["statusTone"]): BadgeVariant {
  if (tone === "running") return "accent";
  if (tone === "error") return "destructive";
  if (tone === "interrupted" || tone === "paused") return "warning";
  return "success";
}

function statusLabel(
  tone: PositionedRunNode["statusTone"],
  text: ReturnType<typeof useTranslation>["text"],
): string {
  if (tone === "running") return text("Running", "运行中");
  if (tone === "error") return text("Error", "失败");
  if (tone === "interrupted") return text("Interrupted", "已中断");
  if (tone === "paused") return text("Paused", "已暂停");
  return text("Completed", "已完成");
}

function formatDuration(ms?: number): string {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)} s`;
}

export function RunNodeInspector({
  item,
  parent,
  childrenItems,
  onSelectNode,
}: {
  item: PositionedRunNode | null;
  parent: PositionedRunNode | null;
  childrenItems: PositionedRunNode[];
  onSelectNode: (id: string) => void;
}) {
  const { text } = useTranslation();

  if (!item) {
    return (
      <aside className={cn(styles.inspectorPane, "flex min-h-0 min-w-0 flex-col overflow-hidden")} aria-label={text("Node inspector", "节点检查器")}>
        <div className={cn(styles.emptyState, "flex flex-1 flex-col items-center justify-center gap-2.5 px-5 py-8 text-center")}>
          <span>{text("Select a node to inspect its inputs, outputs, and status.", "选择一个节点以查看其输入、输出和状态。")}</span>
        </div>
      </aside>
    );
  }

  const { node } = item;
  const inputText = formatIoValue(node.params);
  const rawOutput =
    node.output !== undefined && node.output !== null && String(node.output).length > 0
      ? node.output
      : node.stream_preview || node.raw_reply;
  const outputText = formatIoValue(rawOutput);
  const isStreamingPreview =
    item.statusTone === "running" &&
    !(node.output !== undefined && node.output !== null && String(node.output).trim()) &&
    Boolean(node.stream_preview);
  const duration = formatDuration(node.duration_ms);
  const hasUsage =
    node.stream_snapshot && typeof node.stream_snapshot === "object"
      ? false
      : Boolean((node as unknown as { usage?: unknown }).usage);
  const usageText = hasUsage ? formatIoValue((node as unknown as { usage?: unknown }).usage) : "";

  return (
    <aside className={cn(styles.inspectorPane, "flex min-h-0 min-w-0 flex-col overflow-hidden")} aria-label={text("Node inspector", "节点检查器")}>
      <div className={cn(styles.inspectorHeader, "flex shrink-0 flex-col gap-1.5 px-3.5 py-3")}>
        <div className="flex min-w-0 items-center gap-2">
          <h3 className={cn(styles.inspectorTitle, "m-0 min-w-0 flex-1 break-words")}>{node.name || item.id}</h3>
          <Badge variant={statusBadgeVariant(item.statusTone)} dot>
            {statusLabel(item.statusTone, text)}
          </Badge>
        </div>
        <div className={cn(styles.inspectorPathRow, "flex min-w-0 items-center gap-1")}>
          <span className="min-w-0 flex-1 truncate" data-tip={item.id}>
            {item.id}
          </span>
          <CopyButton value={item.id} label={text("Copy node ID", "复制节点 ID")} />
        </div>
      </div>

      <div className="flex min-h-0 flex-1 flex-col gap-3.5 overflow-auto px-3.5 py-3">
        <dl className={cn(styles.metaGrid, "m-0 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1")}>
          <dt>{text("Type", "类型")}</dt>
          <dd className="m-0 break-words">{node.node_type || item.kindLabel}</dd>
          {duration ? (
            <>
              <dt>{text("Duration", "耗时")}</dt>
              <dd className="m-0 break-words">{duration}</dd>
            </>
          ) : null}
          {node.expose && node.expose !== "full" ? (
            <>
              <dt>{text("Expose", "可见性")}</dt>
              <dd className="m-0 break-words">{node.expose}</dd>
            </>
          ) : null}
          {typeof item.lane === "number" ? (
            <>
              <dt>{text("Lane", "泳道")}</dt>
              <dd className="m-0 break-words">{item.lane}</dd>
            </>
          ) : null}
          {node.start_time ? (
            <>
              <dt>{text("Started", "开始")}</dt>
              <dd className="m-0 break-words">{dateText(text, node.start_time, "time")}</dd>
            </>
          ) : null}
          {node.end_time ? (
            <>
              <dt>{text("Ended", "结束")}</dt>
              <dd className="m-0 break-words">{dateText(text, node.end_time, "time")}</dd>
            </>
          ) : null}
        </dl>

        {node.error ? (
          <section className="flex min-w-0 flex-col gap-1.5">
            <div className="flex items-center justify-between gap-1.5">
              <span className={styles.sectionTitle}>{text("Error", "错误")}</span>
              <CopyButton value={String(node.error)} label={text("Copy error", "复制错误")} />
            </div>
            <pre className={cn(styles.errorBlock, "m-0 whitespace-pre-wrap break-words px-3 py-2.5")}>{String(node.error)}</pre>
          </section>
        ) : null}

        <section className="flex min-w-0 flex-col gap-1.5">
          <div className="flex items-center justify-between gap-1.5">
            <span className={styles.sectionTitle}>{text("Inputs", "输入")}</span>
            {inputText ? <CopyButton value={inputText} label={text("Copy inputs", "复制输入")} /> : null}
          </div>
          {inputText ? (
            <pre className={cn(styles.codeBlock, "m-0 max-h-[320px] overflow-auto whitespace-pre-wrap break-words px-3 py-2.5")}>{inputText}</pre>
          ) : (
            <span className="text-fs-xs text-text-muted">{text("No recorded inputs.", "没有记录输入。")}</span>
          )}
        </section>

        <section className="flex min-w-0 flex-col gap-1.5">
          <div className="flex items-center justify-between gap-1.5">
            <span className={styles.sectionTitle}>
              {isStreamingPreview ? text("Output (streaming)", "输出（流式）") : text("Output", "输出")}
            </span>
            {outputText ? <CopyButton value={outputText} label={text("Copy output", "复制输出")} /> : null}
          </div>
          {outputText ? (
            <pre className={cn(styles.codeBlock, "m-0 max-h-[320px] overflow-auto whitespace-pre-wrap break-words px-3 py-2.5")}>{outputText}</pre>
          ) : (
            <span className="text-fs-xs text-text-muted">
              {item.statusTone === "running"
                ? text("Waiting for output…", "等待输出…")
                : text("No recorded output.", "没有记录输出。")}
            </span>
          )}
        </section>

        {usageText ? (
          <section className="flex min-w-0 flex-col gap-1.5">
            <div className="flex items-center justify-between gap-1.5">
              <span className={styles.sectionTitle}>{text("Usage", "用量")}</span>
            </div>
            <pre className={cn(styles.codeBlock, "m-0 max-h-[320px] overflow-auto whitespace-pre-wrap break-words px-3 py-2.5")}>{usageText}</pre>
          </section>
        ) : null}

        {(parent || childrenItems.length > 0) ? (
          <section className="flex min-w-0 flex-col gap-1.5">
            <span className={styles.sectionTitle}>{text("Connections", "关联节点")}</span>
            <div className="flex flex-wrap gap-1.5">
              {parent ? (
                <Button type="button" variant="elevated" size="xs" onClick={() => onSelectNode(parent.id)}>
                  <ArrowUpRight />
                  <span>{text("Caller", "调用方")}: {parent.node.name || parent.id}</span>
                </Button>
              ) : null}
              {childrenItems.map((child) => (
                <Button key={child.id} type="button" variant="ghost" size="xs" onClick={() => onSelectNode(child.id)}>
                  <CornerDownRight />
                  <span>{child.node.name || child.id}</span>
                </Button>
              ))}
            </div>
          </section>
        ) : null}
      </div>
    </aside>
  );
}
