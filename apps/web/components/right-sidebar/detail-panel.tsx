"use client";

import { memo, type ReactNode } from "react";
import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { CAPSULE_GROOVE, CAPSULE_OPTION, CHOSEN_OPTION } from "@/components/ui/capsule";
import { SlidingThumb } from "@/components/ui/sliding-thumb";
import { renderMarkdown, useMarkdownReady } from "../chat/messages/bubbles/markdown";
import { LlmNodeContent } from "../chat/messages/execution/llm-node-content";
import type { TNode } from "../chat/messages/execution/tree-types";
import { GuiToolDetail } from "./running/gui-tool-detail";
import { guiToolView } from "../chat/messages/execution/gui-tool-view";
import { useRailPanelActivity } from "./use-deferred-rail-active";

export const VIEW_DETAIL = "detail";
export const VIEW_CONTEXT = "context";

export const SessionViewSwitch = memo(function SessionViewSwitch({ current }: { current: string }) {
  const { text } = useTranslation();
  const selected = useSessionStore((state) => state.nodeSelected);
  const setRightDockView = useSessionStore((state) => state.setRightDockView);
  if (!selected) return null;

  const options = [
    { view: VIEW_DETAIL, label: text("Details", "详情") },
    { view: VIEW_CONTEXT, label: text("Context", "上下文") },
  ];
  return (
    <div className="session-view-switch">
      <div
        className={cn(CAPSULE_GROOVE, "w-full")}
        role="tablist"
        aria-label={text("Selected node views", "选中节点的视图")}
      >
        {options.map((option) => (
          <button
            key={option.view}
            type="button"
            role="tab"
            aria-selected={current === option.view}
            className={cn(CAPSULE_OPTION, "flex-1")}
            onClick={() => setRightDockView(option.view)}
          >
            {option.label}
          </button>
        ))}
        <SlidingThumb selector={CHOSEN_OPTION} />
      </div>
    </div>
  );
});

function looksLikeMarkdown(value: string): boolean {
  return /(^|\n)\s*(#{1,6}\s|[-*+]\s|\d+\.\s|>\s|\|)|```|\[[^\]]+\]\([^)]+\)|\*\*[^*]+\*\*/.test(
    value,
  );
}

function DetailBlock({
  title,
  value,
  danger,
}: {
  title: string;
  value: unknown;
  danger?: boolean;
}) {
  useMarkdownReady();
  if (value === undefined || value === null) return null;

  let body: ReactNode;
  if (typeof value !== "string") {
    body = <div className="detail-code">{JSON.stringify(value, null, 2)}</div>;
  } else {
    const trimmed = value.trim();
    let pretty: string | null = null;
    if (/^[[{]/.test(trimmed)) {
      try {
        pretty = JSON.stringify(JSON.parse(trimmed), null, 2);
      } catch {
        pretty = null;
      }
    }
    if (pretty !== null) {
      body = <div className="detail-code">{pretty}</div>;
    } else if (!danger && looksLikeMarkdown(value)) {
      body = (
        <div
          className="detail-code chat-text"
          style={{ whiteSpace: "normal", fontFamily: "inherit" }}
          dangerouslySetInnerHTML={{ __html: renderMarkdown(value) }}
        />
      );
    } else {
      body = (
        <div
          className="detail-code"
          style={danger ? { color: "var(--accent-red)" } : undefined}
        >
          {value}
        </div>
      );
    }
  }

  return (
    <div className="detail-section">
      <div className="detail-section-title">{title}</div>
      {body}
    </div>
  );
}

export const DetailPanel = memo(function DetailPanel({ active = true }: { active?: boolean } = {}) {
  const { t, text } = useTranslation();
  const { keepRendered } = useRailPanelActivity(active);
  const showNode = active || keepRendered;
  const node = useSessionStore((state) => (showNode ? state.detailNode : null));

  if (!node) {
    return (
      <div id="detailBody" className="detail-body">
        <div className="detail-empty">
          {t("right.no_execution")}
          <br />
          <span>{t("right.no_execution_hint")}</span>
        </div>
      </div>
    );
  }

  const statusIcon =
    node.status === "success" ? "✓" : node.status === "error" ? "✗" : "●";
  const statusLabels: Record<string, string> = {
    success: text("Success", "成功"),
    error: text("Error", "错误"),
    running: text("Running", "运行中"),
    pending: text("Pending", "等待中"),
    cancelled: text("Cancelled", "已取消"),
    not_run: text("Not run", "未运行"),
    unknown: text("Result unknown", "结果未知"),
  };
  const statusLabel = statusLabels[node.status] ?? node.status;
  const duration =
    node.duration_ms && node.duration_ms > 0
      ? `${Math.round(node.duration_ms)}ms`
      : node.status === "running"
        ? text("running…", "运行中…")
        : null;
  const filteredParams = node.params
    ? Object.fromEntries(
        Object.entries(node.params).filter(
          ([key]) => key !== "runtime" && key !== "callback",
        ),
      )
    : null;

  const guiView = guiToolView(node);

  return (
    <div id="detailBody" className="detail-body">
      {/* A GUI call states its outcome in the activity card; a second
          transport-level status here would contradict it. */}
      {guiView ? <GuiToolDetail node={node} view={guiView} /> : (
        <div className="detail-section">
          <div className="detail-section-title">{text("Status", "状态")}</div>
          <div className={`detail-badge ${node.status}`}>
            {statusIcon} {statusLabel}
            {duration ? <> &middot; {duration}</> : null}
          </div>
        </div>
      )}

      <div className="detail-section" data-internal>
        <div className="detail-section-title">{text("Path", "路径")}</div>
        <div className="detail-field-value">{node.path}</div>
      </div>

      <DetailBlock title={text("Prompt / Docstring", "提示词 / 说明")} value={node.prompt || null} />
      <DetailBlock
        title={text("Parameters", "参数")}
        value={
          filteredParams && Object.keys(filteredParams).length > 0
            ? filteredParams
            : null
        }
      />
      {node.node_type !== "exec" ? (
        <DetailBlock title={text("Output", "输出")} value={node.output ?? null} />
      ) : null}
      <DetailBlock title={text("Error", "错误")} value={node.error || null} danger />

      {node.node_type === "exec" ? (
        <>
          <DetailBlock
            title={text("LLM Input", "模型输入")}
            value={
              node.params?._content != null
                ? String(node.params._content)
                : null
            }
          />
          <div className="detail-section">
            <div className="detail-section-title">{text("Content", "内容")}</div>
            <LlmNodeContent
              nodeId={node.path}
              treeRoot={node.tree_root as TNode | undefined}
              fallbackText={node.raw_reply ?? (typeof node.output === "string" ? node.output : null)}
              fallbackThinking={node.thinking ?? null}
            />
          </div>
        </>
      ) : null}

      <DetailBlock
        title={text(`Attempts (${node.attempts?.length || 0})`, `尝试次数（${node.attempts?.length || 0}）`)}
        value={node.attempts && node.attempts.length > 0 ? node.attempts : null}
      />

      <div className="detail-section" data-internal>
        <div className="detail-section-title">{text("Render / Compress", "渲染 / 压缩")}</div>
        <div className="detail-field-value">
          {text("render", "渲染")}: {node.render || text("summary", "摘要")} | {text("compress", "压缩")}:{" "}
          {node.compress ? text("true", "是") : text("false", "否")}
        </div>
      </div>
    </div>
  );
});
