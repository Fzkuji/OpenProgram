"use client";

/** System events in the transcript: the one-line event row and the
 *  compaction row. A compaction leaves the messages it covered in place,
 *  drawn like any other; where it ran there is one line, and its summary
 *  opens from that line. */
import { useId, useMemo, useState, type ReactNode } from "react";
import { AlertTriangle, ChevronDown, ChevronRight, Minimize2 } from "lucide-react";
import { type ChatMsg } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { Badge } from "@/components/ui/badge";
import { CopyButton } from "@/components/ui/copy-button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { HoverTip } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import { renderMarkdown, useMarkdownReady } from "../../bubbles/markdown";
import { formatMessageTime } from "@/lib/chat/transcript/message-time";
import {
  formatCompactTokens,
  parseClmEpochSummary,
  type ParsedClmEpoch,
} from "./clm-epoch-parser";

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
  const hm = formatMessageTime(text, msg.timestamp);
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

function EpochSection({
  title,
  count,
  defaultOpen = false,
  children,
}: {
  title: string;
  count?: number;
  defaultOpen?: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const bodyId = useId();
  return (
    <div className="mt-2.5 border-t border-border pt-2">
      <button
        type="button"
        className="flex w-full items-center gap-1.5 py-0.5 text-left text-fs-xs font-medium text-text-primary hover:text-text-bright"
        aria-expanded={open}
        aria-controls={bodyId}
        onClick={() => setOpen((v) => !v)}
      >
        <ChevronRight
          size={12}
          className={cn("op-disclosure-chev shrink-0 text-text-muted", open && "rotate-90")}
          aria-hidden="true"
        />
        <span className="min-w-0 flex-1 truncate">{title}</span>
        {typeof count === "number" ? (
          <Badge variant="muted" className="h-4 px-1.5 text-fs-2xs">{count}</Badge>
        ) : null}
      </button>
      <MotionDrawer open={open} slidePx={4} scaleFrom={0.995}>
        <div id={bodyId} className="pt-1.5 pl-4">
          {children}
        </div>
      </MotionDrawer>
    </div>
  );
}

function ClmEpochBody({
  epoch,
  savedTokens,
}: {
  epoch: ParsedClmEpoch;
  savedTokens: number;
}) {
  const { text } = useTranslation();
  const workingHtml = useMemo(
    () => (epoch.workingContext ? renderMarkdown(epoch.workingContext) : ""),
    [epoch.workingContext],
  );
  const restoredHtml = useMemo(
    () => (epoch.restoredState ? renderMarkdown(epoch.restoredState) : ""),
    [epoch.restoredState],
  );

  return (
    <div className="compaction-epoch-body" data-clm-epoch={epoch.epochSeq}>
      <div className="mb-2.5 flex flex-wrap items-center gap-1.5">
        <Badge variant="secondary" className="h-5 text-fs-2xs">
          {text(`Epoch #${epoch.epochSeq}`, `纪元 #${epoch.epochSeq}`)}
        </Badge>
        {epoch.coveredTurns && epoch.coveredTurns !== "0" ? (
          <Badge variant="muted" className="h-5 text-fs-2xs">
            {text(`Turns ${epoch.coveredTurns}`, `轮次 ${epoch.coveredTurns}`)}
          </Badge>
        ) : null}
        {savedTokens > 0 ? (
          <Badge variant="success" className="h-5 text-fs-2xs">
            {text(`Saved ${formatCompactTokens(savedTokens)} tok`, `节省 ${formatCompactTokens(savedTokens)} tok`)}
          </Badge>
        ) : null}
        {epoch.directives.length > 0 ? (
          <Badge variant="accent" className="h-5 text-fs-2xs">
            {text(
              epoch.directives.length === 1 ? "1 directive" : `${epoch.directives.length} directives`,
              `${epoch.directives.length} 条指令`,
            )}
          </Badge>
        ) : null}
        {epoch.pinnedEvidence.length > 0 ? (
          <Badge variant="outline" className="h-5 text-fs-2xs">
            {text(
              epoch.pinnedEvidence.length === 1 ? "1 pin" : `${epoch.pinnedEvidence.length} pins`,
              `${epoch.pinnedEvidence.length} 项固定证据`,
            )}
          </Badge>
        ) : null}
        {epoch.archivedEpochs.length > 0 ? (
          <Badge variant="muted" className="h-5 text-fs-2xs">
            {text(
              epoch.archivedEpochs.length === 1 ? "1 archived" : `${epoch.archivedEpochs.length} archived`,
              `${epoch.archivedEpochs.length} 个归档纪元`,
            )}
          </Badge>
        ) : null}
      </div>

      {workingHtml ? (
        <div
          className="compaction-card-md"
          data-clm-zone="working-context"
          dangerouslySetInnerHTML={{ __html: workingHtml }}
        />
      ) : epoch.headerNote ? (
        <p className="text-fs-xs text-text-muted">{epoch.headerNote}</p>
      ) : null}

      {epoch.directives.length > 0 ? (
        <EpochSection
          title={text("Verified owner directives", "已验证的用户指令")}
          count={epoch.directives.length}
          defaultOpen
        >
          <ul className="m-0 list-disc space-y-1 pl-4 text-fs-xs text-text-primary" data-clm-zone="directives">
            {epoch.directives.map((d, index) => (
              <li key={d.id || `dir-${index}`} className="break-words">
                {d.text}
              </li>
            ))}
          </ul>
        </EpochSection>
      ) : null}

      {epoch.pinnedEvidence.length > 0 ? (
        <EpochSection
          title={text("Pinned evidence", "固定证据")}
          count={epoch.pinnedEvidence.length}
        >
          <div className="space-y-2" data-clm-zone="pinned-evidence">
            {epoch.pinnedEvidence.map((pin, index) => (
              <div
                key={`${pin.node || "pin"}-${index}`}
                className="rounded-sm border border-border bg-secondary p-2"
              >
                <div className="mb-1 flex flex-wrap items-center gap-1">
                  <span className="text-fs-xs font-medium text-text-primary">
                    {pin.label || pin.node || text("Pinned excerpt", "固定片段")}
                  </span>
                  {pin.tool ? (
                    <Badge variant="secondary" className="h-4 px-1.5 text-fs-2xs">{pin.tool}</Badge>
                  ) : null}
                  {pin.role && pin.role !== "unknown" ? (
                    <Badge variant="muted" className="h-4 px-1.5 text-fs-2xs">{pin.role}</Badge>
                  ) : null}
                  {pin.lines ? (
                    <Badge variant="outline" className="h-4 px-1.5 font-mono text-fs-2xs">L{pin.lines}</Badge>
                  ) : null}
                  {pin.truncated ? (
                    <Badge variant="warning" className="h-4 px-1.5 text-fs-2xs">
                      {text("truncated", "已截断")}
                    </Badge>
                  ) : null}
                </div>
                {pin.excerpt ? (
                  <pre className="m-0 max-h-36 overflow-auto whitespace-pre-wrap break-words font-mono text-fs-2xs text-text-muted">
                    {pin.excerpt}
                  </pre>
                ) : null}
              </div>
            ))}
          </div>
        </EpochSection>
      ) : null}

      {restoredHtml ? (
        <EpochSection title={text("Restored state", "恢复状态")}>
          <div
            className="compaction-card-md"
            data-clm-zone="restored-state"
            dangerouslySetInnerHTML={{ __html: restoredHtml }}
          />
        </EpochSection>
      ) : null}

      {epoch.archivedEpochs.length > 0 ? (
        <EpochSection
          title={text("Archived epochs", "归档纪元索引")}
          count={epoch.archivedEpochs.length}
        >
          <ul className="m-0 list-none space-y-1.5 p-0 text-fs-xs" data-clm-zone="archived-epochs">
            {epoch.archivedEpochs.map((entry, index) => (
              <li key={entry.id || `arch-${index}`} className="flex flex-wrap items-baseline gap-1.5">
                {entry.id ? (
                  <code className="rounded-xs bg-secondary px-1 py-0.5 font-mono text-fs-2xs text-text-primary">
                    {entry.id}
                  </code>
                ) : null}
                {entry.meta ? (
                  <span className="text-fs-2xs text-text-muted">{entry.meta}</span>
                ) : null}
                {entry.topic ? (
                  <span className="text-text-primary">{entry.topic}</span>
                ) : null}
              </li>
            ))}
          </ul>
        </EpochSection>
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
  const hm = formatMessageTime(text, msg.timestamp);
  const summaryText = msg.content || "";
  const clmEpoch = useMemo(() => parseClmEpochSummary(summaryText), [summaryText]);
  const savedTokens = clmEpoch
    ? (clmEpoch.tokensSaved > 0
      ? clmEpoch.tokensSaved
      : (typeof msg.tokensBefore === "number" && typeof msg.tokensAfter === "number"
        ? Math.max(0, msg.tokensBefore - msg.tokensAfter)
        : 0))
    : 0;
  const title = typeof n === "number"
    ? text(`Compacted ${n} earlier messages`, `已压缩 ${n} 条更早的消息`)
    : text("Compacted earlier messages", "已压缩更早的消息");
  return (
    <div className="message compaction-row" data-msg-id={msg.id} data-kind="compaction">
      <div className="compaction-card-bar" data-slot="orig">
        <span className="compaction-card-rule" aria-hidden="true" />
        <span className="compaction-card-content">
          <Minimize2 size={12} className="compaction-card-icon" aria-hidden="true" />
          {clmEpoch ? (
            <Badge variant="secondary" className="h-4 px-1.5 text-fs-2xs">
              {text(`Epoch #${clmEpoch.epochSeq}`, `纪元 #${clmEpoch.epochSeq}`)}
            </Badge>
          ) : null}
          <HoverTip label={hm} disabled={!hm}>
            <span className="compaction-card-info">
              {title}
            </span>
          </HoverTip>
          {savedTokens > 0 ? (
            <Badge variant="success" className="h-4 px-1.5 text-fs-2xs">
              {text(`-${formatCompactTokens(savedTokens)}`, `-${formatCompactTokens(savedTokens)}`)}
            </Badge>
          ) : null}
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
                value={clmEpoch?.workingContext || summaryText}
                label={text("Copy summary", "复制摘要")}
                className="compaction-card-copy"
              />
            ) : null}
            <div className="compaction-card-scroll">
              {clmEpoch ? (
                <ClmEpochBody epoch={clmEpoch} savedTokens={savedTokens} />
              ) : (
                <div
                  className="compaction-card-md"
                  dangerouslySetInnerHTML={{ __html: renderMarkdown(summaryText) }}
                />
              )}
            </div>
          </div>
        </div>
      </MotionDrawer>
    </div>
  );
}
