"use client";

/** What `/rewind` and double-Escape open: every message of the conversation
 *  that can be gone back to, oldest first with the newest selected. */
import { useEffect, useMemo, useRef, useState } from "react";

import { Badge } from "@/components/ui/badge";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ITEM_TWO_LINE, MENU_TRAILING, itemCls } from "@/components/ui/menu/menu-styles";
import { AGO, useNow } from "@/lib/clock/use-now";
import { useTranslation } from "@/lib/i18n";
import { closeRewindPicker, pickRewindPoint } from "@/lib/chat/rewind/rewind-actions";
import { pickerLabel, type RewindPoint } from "@/lib/chat/rewind/rewind-logic";
import { pointDiffStats, pointExactTimeText, pointFilesLabel, pointTimeText } from "@/lib/chat/rewind/rewind-point-stats";
import { useRewindStore } from "@/lib/chat/rewind/rewind-store";
import { parseAttachments } from "@/lib/chat/transcript/message-attachments";

function labelOf(point: RewindPoint): string {
  const parsed = parseAttachments(point.user_text || point.summary || "");
  return pickerLabel(parsed.text, parsed.attachments.map(item => item.filename));
}

export function RewindPicker({ now: nowOverride }: { now?: number } = {}) {
  const { text } = useTranslation();
  const picker = useRewindStore(s => s.picker);
  const points = picker?.points ?? null;
  const [selected, setSelected] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);
  const anchors = useMemo(
    () => (points ?? [])
      .map(point => (typeof point.created_at === "number" && point.created_at > 0 ? point.created_at * 1000 : NaN))
      .filter(Number.isFinite),
    [points],
  );
  const liveNow = useNow(nowOverride === undefined && anchors.length > 0 ? AGO : null, anchors);
  const now = nowOverride ?? liveNow;
  useEffect(() => {
    if (points) setSelected(Math.max(0, points.length - 1));
  }, [points]);
  useEffect(() => {
    listRef.current?.querySelector<HTMLElement>(`[data-index="${selected}"]`)?.scrollIntoView?.({ block: "nearest" });
  }, [selected, points]);
  if (!picker) return null;
  const pick = (point: RewindPoint | undefined) => {
    if (point) pickRewindPoint(picker.sessionId, point);
  };
  return (
    <Dialog open onOpenChange={next => { if (!next) closeRewindPicker(); }}>
      <DialogContent
        showCloseButton={false}
        aria-label={text("Rewind session", "回退对话")}
        className="sm:max-w-xl"
        onOpenAutoFocus={event => {
          event.preventDefault();
          listRef.current?.focus();
        }}
      >
        <DialogHeader>
          <DialogTitle>{text("Rewind", "回退")}</DialogTitle>
          <DialogDescription>
            {text("Go back to an earlier message in this conversation.", "回到这段对话里更早的一条消息。")}
          </DialogDescription>
        </DialogHeader>
        <div
          ref={listRef}
          role="listbox"
          tabIndex={0}
          aria-label={text("Messages", "消息")}
          aria-activedescendant={points?.length ? `rewind-point-${selected}` : undefined}
          className="flex max-h-[50vh] flex-col overflow-y-auto outline-none"
          onKeyDown={event => {
            if (!points?.length) return;
            if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              const step = event.key === "ArrowDown" ? 1 : -1;
              setSelected(index => Math.min(points.length - 1, Math.max(0, index + step)));
            } else if (event.key === "Enter") {
              event.preventDefault();
              pick(points[selected]);
            }
          }}
        >
          {points === null ? null : points.length === 0 ? (
            <p className="px-1.5 py-1 text-fs-sm italic text-text-muted">{text("Nothing to rewind to yet", "还没有可回退的消息")}</p>
          ) : points.map((point, index) => {
            const stats = pointDiffStats(point);
            const hasLineDiff = Boolean(stats && (stats.additions > 0 || stats.deletions > 0));
            const hasMeta = Boolean(stats || point.code_available === false);
            const time = pointTimeText(point, text, now);
            const exactTime = pointExactTimeText(point, text);
            return (
              <div
                key={point.msg_id}
                id={`rewind-point-${index}`}
                data-index={index}
                role="option"
                aria-selected={index === selected}
                className={hasMeta ? `${itemCls(index === selected)} ${ITEM_TWO_LINE}` : itemCls(index === selected)}
                onMouseEnter={() => setSelected(index)}
                onClick={() => pick(point)}
              >
                <div className="min-w-0 flex-1">
                  <span className="block truncate">{labelOf(point)}</span>
                  {hasMeta ? (
                    <div className="mt-1 flex flex-wrap items-center gap-1.5">
                      {stats && stats.files > 0 ? (
                        <Badge variant="muted" data-rewind-files="">
                          {pointFilesLabel(stats.files, text)}
                        </Badge>
                      ) : null}
                      {hasLineDiff && stats ? (
                        <span
                          className="inline-flex items-center gap-1 font-mono text-fs-xs"
                          data-rewind-diff=""
                        >
                          <span className="text-(--git-added)">+{stats.additions}</span>
                          <span className="text-(--git-removed)">−{stats.deletions}</span>
                        </span>
                      ) : null}
                      {point.code_available === false ? (
                        <Badge variant="muted" data-rewind-code-unavailable="">
                          {text("Conversation only", "仅对话")}
                        </Badge>
                      ) : null}
                    </div>
                  ) : null}
                </div>
                {time ? (
                  <span
                    className={`${MENU_TRAILING} text-fs-xs text-text-muted`}
                    data-tip={exactTime || undefined}
                    data-rewind-time=""
                  >
                    {time}
                  </span>
                ) : null}
              </div>
            );
          })}
        </div>
      </DialogContent>
    </Dialog>
  );
}
