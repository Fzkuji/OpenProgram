"use client";

/** System events in the transcript: the one-line event row and the
 *  compaction row. A compaction leaves the messages it covered in place,
 *  drawn like any other; where it ran there is one line, and its summary
 *  opens from that line. */
import { useId, useState } from "react";
import { AlertTriangle, ChevronDown, Minimize2 } from "lucide-react";
import { type ChatMsg } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { CopyButton } from "@/components/ui/copy-button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { HoverTip } from "@/components/ui/tooltip";
import { renderMarkdown, useMarkdownReady } from "../../bubbles/markdown";
import { formatMessageTime } from "@/lib/chat/transcript/message-time";

function formatEventTime(timestamp?: number): string {
  if (typeof timestamp !== "number" || !Number.isFinite(timestamp) || timestamp <= 0) {
    return "";
  }
  const value = new Date(timestamp > 1e12 ? timestamp : timestamp * 1000);
  return formatMessageTime(value);
}

/** Split "Context compaction failed: <detail>" (or Chinese "：") into a
 *  short divider headline and an expandable detail payload so long API errors
 *  never break the centred hairline layout. */
function splitErrorDetail(content: string): { headline: string; detail: string } {
  const enIdx = content.indexOf(": ");
  if (enIdx > 0 && enIdx < 64) {
    return { headline: content.slice(0, enIdx), detail: content.slice(enIdx + 2).trim() };
  }
  const zhIdx = content.indexOf("：");
  if (zhIdx > 0 && zhIdx < 40) {
    return { headline: content.slice(0, zhIdx), detail: content.slice(zhIdx + 1).trim() };
  }
  return { headline: content, detail: "" };
}

export function SystemEventRow({ msg }: { msg: ChatMsg }) {
  const { text } = useTranslation();
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const label = msg.kind === "unreadable"
    ? text("Part of this conversation could not be read", "这段对话有一部分无法读取")
    : msg.content || "";
  const hm = formatEventTime(msg.timestamp);
  const isError = msg.status === "error";
  const isCompactionError = isError && msg.kind === "compaction";
  const { headline, detail } = isCompactionError
    ? splitErrorDetail(label)
    : { headline: label, detail: "" };

  return (
    <div
      className="message system-event"
      data-msg-id={msg.id}
      data-kind={msg.kind}
      data-slot={msg.slot || ""}
      data-tone={isError ? "error" : undefined}
    >
      <div className="system-event-bar">
        <span className="system-event-rule" aria-hidden />
        <span className="system-event-content">
          {isError ? (
            <AlertTriangle size={14} strokeWidth={1.75} className="system-event-icon" aria-hidden="true" />
          ) : null}
          <HoverTip label={hm} disabled={!hm}>
            <span className="system-event-text">
              {isCompactionError ? headline : `${headline}${hm ? ` · ${hm}` : ""}`}
            </span>
          </HoverTip>
          {detail ? (
            <>
              <span className="compaction-card-sep" aria-hidden="true">·</span>
              <button
                type="button"
                className="text-hit compaction-summary-toggle system-event-toggle"
                aria-expanded={open}
                aria-controls={panelId}
                onClick={() => setOpen((v) => !v)}
              >
                <MorphLabel text={open ? text("Hide details", "隐藏详情") : text("Details", "查看详情")} />
                <ChevronDown size={12} className="compaction-summary-chev" aria-hidden="true" />
              </button>
            </>
          ) : null}
        </span>
        <span className="system-event-rule" aria-hidden />
      </div>
      {detail ? (
        <MotionDrawer open={open}>
          <div id={panelId} className="message compaction-card" data-kind="compaction" data-slot="card">
            <div className="compaction-card-body compaction-error-body">
              <CopyButton
                value={detail}
                label={text("Copy error", "复制错误")}
                className="compaction-card-copy"
              />
              <div className="compaction-card-scroll">
                <pre className="compaction-error-detail">{detail}</pre>
              </div>
            </div>
          </div>
        </MotionDrawer>
      ) : null}
    </div>
  );
}

export function CompactionCard({ msg }: { msg: ChatMsg }) {
  const { text } = useTranslation();
  useMarkdownReady();
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const n = msg.summarisedCount;
  const hm = formatEventTime(msg.timestamp);
  const summaryText = msg.content || "";
  const title = typeof n === "number"
    ? text(`Compacted ${n} earlier messages`, `已压缩 ${n} 条更早的消息`)
    : text("Compacted earlier messages", "已压缩更早的消息");
  return (
    <div className="message compaction-row" data-msg-id={msg.id} data-kind="compaction">
      <div className="compaction-card-bar" data-slot="orig">
        <span className="compaction-card-rule" aria-hidden="true" />
        <span className="compaction-card-content">
          <Minimize2 size={12} className="compaction-card-icon" aria-hidden="true" />
          <HoverTip label={hm} disabled={!hm}>
            <span className="compaction-card-info">
              {title}
            </span>
          </HoverTip>
          <span className="compaction-card-sep" aria-hidden="true">·</span>
          <button
            type="button"
            className="text-hit compaction-summary-toggle"
            aria-expanded={open}
            aria-controls={panelId}
            onClick={() => setOpen((v) => !v)}
          >
            <MorphLabel text={open ? text("Hide summary", "隐藏摘要") : text("Show summary", "显示摘要")} />
            <ChevronDown size={12} className="compaction-summary-chev" aria-hidden="true" />
          </button>
        </span>
        <span className="compaction-card-rule" aria-hidden="true" />
      </div>
      <MotionDrawer open={open}>
        <div
          id={panelId}
          className="message compaction-card"
          data-kind="compaction"
          data-slot="card"
        >
          <div className="compaction-card-body">
            {summaryText ? (
              <CopyButton
                value={summaryText}
                label={text("Copy summary", "复制摘要")}
                className="compaction-card-copy"
              />
            ) : null}
            <div className="compaction-card-scroll">
              <div
                className="compaction-card-md"
                dangerouslySetInnerHTML={{ __html: renderMarkdown(summaryText) }}
              />
            </div>
          </div>
        </div>
      </MotionDrawer>
    </div>
  );
}
