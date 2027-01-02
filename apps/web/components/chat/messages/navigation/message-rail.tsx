"use client";

/**
 * 左缘消息导航（Codex 桌面端风格）。
 *
 * 聊天列左缘一列小横杠刻度，一条刻度 = 用户发过的一条消息；当前可视
 * 的那条加亮。整条 rail 接管指针：光标 Y 映射到最近的一条刻度（含缝隙），
 * 只有那一条突变加宽 + 加亮，跟手不滞后。同一条右侧弹出该条消息的
 * 预览卡（文本截断 + 附件 chips），绝不渲染全量列表。点击/Enter
 * 平滑滚到那条消息并闪一下。sticky 挂在滚动容器（#chatArea）里。
 * 钉为章节的那一轮（用户消息的 chapterPinnedAt，见 lib/chat/transcript/
 * chapter.ts）刻度是主题紫色、加粗，静息更长（CHAPTER_W），交互与其他刻度相同。
 * 回复里声明了任务的那一轮（lib/chat/transcript/task-blocks.ts）刻度和普通的
 * 一样长：只有章节更长。它的预览卡列出任务标题，点一条滚到那个任务块并展开。
 */
import { type RefObject, useEffect, useMemo, useRef, useState } from "react";
import { Paperclip } from "lucide-react";
import { useShallow } from "zustand/react/shallow";

import { useSessionStore } from "@/lib/session-store";
import { selectRowStructure } from "@/lib/chat/history/row-structure";
import { announceReaderSeek, whenAreaScrollSettles } from "@/lib/chat/history/chat-scroll";
import type { TurnFileSummary } from "@/lib/session-store/types";
import { Markdown } from "@/lib/format-utils/markdown";
import { parseAttachments } from "@/lib/chat/transcript/message-attachments";
import {
  shouldRenderTurnFiles,
  type FileWriteState,
} from "../turn-files/turn-files-presentation";
import {
  buildRailRows,
  packRailRow,
  unpackRailRow,
  type RailMsg,
  type RailTask,
} from "./message-rail-row";
import { useTaskStore, type TaskSegment } from "@/lib/chat/transcript/task-blocks";
import { revealTask } from "@/lib/chat/transcript/use-row-tasks";
import { fileName } from "@/lib/files/prose-file-paths";
import { useTranslation } from "@/lib/i18n";
import { afterNextPaint } from "@/lib/nav/after-paint";
import { onViewportMotionSettle, viewportMoving } from "@/lib/tabs/canvas/rail-motion";

const BASE_W = 9; // 静息宽度 px
const MAX_EXTRA_W = 27; // 放大最多再加的宽度 px：最长 36，和右上角控件竖条同宽
const CHAPTER_W = 18; // 钉为章节的刻度静息宽度 px：一眼能从普通刻度里挑出来
const CARD_LEAVE_MS = 160; // 从刻度移到预览卡里的任务条目，中间那段空隙不收卡
const NO_SEGMENTS: TaskSegment[] = [];
const GAP = 10; // 刻度间距 px（固定，不随消息数压缩；超长时 rail 内部滚动）

function isHiddenArea(el: HTMLElement): boolean {
  if (!el.isConnected) return true;
  if (el.closest?.('[data-file-pane-hidden], [data-rail-hidden], [hidden], [aria-hidden="true"], [inert]')) {
    return true;
  }
  const pane = el.closest?.(".center-pane-chat") as HTMLElement | null;
  return pane?.style?.contentVisibility === "hidden" || pane?.style?.display === "none";
}

function useUserMessages(sessionIdOverride?: string | null): RailMsg[] {
  const sessionId = useSessionStore((s) => sessionIdOverride === undefined ? s.currentSessionId : sessionIdOverride);
  const segments = useTaskStore((s) => (sessionId ? s.segmentsBySession[sessionId] : undefined) ?? NO_SEGMENTS);
  // Only rebuild for a change in this transcript or its tasks. A structural
  // change that left the previews identical keeps the existing DOM observers.
  const select = useMemo(() => selectRowStructure(sessionId, (ids, rows) =>
    buildRailRows(ids, rows, segments).map(packRailRow),
  ), [sessionId, segments]);
  const packed = useSessionStore(useShallow(select));
  return useMemo(() => packed.map(unpackRailRow), [packed]);
}

function scrollToMsg(
  msg: Pick<RailMsg, "id" | "steeringParentId">,
  onSeek?: (id: string) => void,
  areaEl?: HTMLElement | null,
  containerEl?: HTMLElement | null,
): void {
  const { id, steeringParentId } = msg;
  onSeek?.(steeringParentId ?? id);
  const container = containerEl ?? document.getElementById("chatMessages");
  if (!container) return;
  const cssEsc = (value: string) => (window.CSS && CSS.escape ? CSS.escape(value) : value);
  const esc = cssEsc(id);
  const el = container.querySelector(`[data-msg-id="${esc}"]`) as HTMLElement | null;
  const fallbackId = steeringParentId ? cssEsc(steeringParentId) : esc;
  const slot = el
    ? null
    : (container.querySelector(`[data-msg-slot="${fallbackId}"]`) as HTMLElement | null);
  const target = el ?? slot;
  if (!target) return;
  const flash = () => {
    const live = container.querySelector(`[data-msg-id="${esc}"]`) as HTMLElement | null;
    if (!live) return;
    if (!el) live.scrollIntoView({ behavior: "smooth", block: "start" });
    const bubble = (live.querySelector(".message-content, .bot-bubble") as HTMLElement) ?? live;
    // 橙色背景闪烁一下（滚到位后触发）。
    bubble.classList.remove("rail-flash");
    void bubble.offsetWidth;
    bubble.classList.add("rail-flash");
    window.setTimeout(() => bubble.classList.remove("rail-flash"), 1400);
  };

  const area = areaEl ?? document.getElementById("chatArea");
  // The reader is moving: a reply that grows meanwhile must not snap the
  // view back to the latest (a keyboard activation reaches no area listener).
  announceReaderSeek(target);
  target.scrollIntoView({ behavior: "smooth", block: "start" });
  // 等平滑滚动停下再闪：和 Jump to latest 同一条 scrollend / 700ms。
  if (area) whenAreaScrollSettles(area, flash);
  else window.setTimeout(flash, 400);
}

/** Clamp a translateY(-50%) preview card's `top` (relative to `.msg-rail-anchor`)
 *  inside the visible chat area above the floating composer. */
export function clampPreviewCardTop(
  rawTop: number,
  cardHeight: number,
  anchorTop: number,
  minViewportY: number,
  maxViewportY: number,
): number {
  if (
    !Number.isFinite(rawTop)
    || !Number.isFinite(cardHeight)
    || !Number.isFinite(anchorTop)
    || !Number.isFinite(minViewportY)
    || !Number.isFinite(maxViewportY)
  ) {
    return Number.isFinite(rawTop) ? rawTop : 0;
  }
  const half = cardHeight / 2;
  const minTop = minViewportY - anchorTop + half;
  const maxTop = maxViewportY - anchorTop - half;
  if (minTop > maxTop) return (minTop + maxTop) / 2;
  return Math.max(minTop, Math.min(rawTop, maxTop));
}

/** 单条消息的预览卡 — 只有悬停/聚焦那条才渲染（惰性解析附件）。 */
function PreviewCard({
  content,
  top,
  left,
  anchorEl,
  areaEl,
  composerHostEl,
  assistantSummary,
  assistantId,
  assistantTurnFiles,
  assistantFileWriteState = "none",
  tasks,
  onEnter,
  onLeave,
}: {
  /** The turn's tasks; an entry scrolls to that task's block and opens it. */
  tasks?: RailTask[];
  onEnter?: () => void;
  onLeave?: () => void;
  content: string;
  top: number;
  left: number;
  anchorEl: HTMLElement | null;
  areaEl: HTMLElement | null;
  composerHostEl: HTMLElement | null;
  assistantSummary?: string;
  assistantId?: string;
  assistantTurnFiles?: TurnFileSummary;
  assistantFileWriteState?: FileWriteState;
}) {
  const { attachments, text } = useMemo(
    () => parseAttachments(content),
    [content],
  );
  const { text: tr } = useTranslation();
  const cardRef = useRef<HTMLDivElement>(null);
  const [clampBounds, setClampBounds] = useState<{
    h: number;
    anchorTop: number;
    minY: number;
    maxY: number;
  } | null>(null);

  useEffect(() => {
    const card = cardRef.current;
    if (!card || !anchorEl || typeof ResizeObserver === "undefined") return;
    let cachedBounds: { anchorTop: number; minY: number; maxY: number } | null = null;
    let cachedH = 0;
    const readBounds = () => {
      const ar = anchorEl.getBoundingClientRect();
      const areaRect = areaEl?.getBoundingClientRect();
      const ia = (composerHostEl?.firstElementChild as HTMLElement | null)
        ?? (areaEl?.parentElement?.querySelector('[class*="inputArea"]') as HTMLElement | null)
        ?? document.querySelector<HTMLElement>('[class*="inputArea"]');
      const vh = typeof window.innerHeight === "number" && Number.isFinite(window.innerHeight) ? window.innerHeight : 800;
      const minY = (areaRect?.top ?? 0) + 8;
      const areaBottom = (areaRect?.bottom ?? vh) - 8;
      const composerTop = ia ? ia.getBoundingClientRect().top - 12 : areaBottom;
      const maxY = Math.min(areaBottom, composerTop > minY + 48 ? composerTop : areaBottom);
      return { anchorTop: ar.top, minY, maxY };
    };
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.target === card) {
          const block = entry.borderBoxSize?.[0]?.blockSize;
          cachedH = typeof block === "number"
            ? block
            : (typeof entry.contentRect?.height === "number"
              ? entry.contentRect.height
              : card.getBoundingClientRect().height);
        } else if (entry.target === areaEl) {
          cachedBounds = readBounds();
        }
      }
      if (!cachedBounds) cachedBounds = readBounds();
      const next = { h: cachedH, ...cachedBounds };
      setClampBounds((prev) => (
        prev
        && prev.h === next.h
        && prev.anchorTop === next.anchorTop
        && prev.minY === next.minY
        && prev.maxY === next.maxY
          ? prev
          : next
      ));
    });
    ro.observe(card);
    if (areaEl) ro.observe(areaEl);
    return () => {
      ro.disconnect();
    };
  }, [anchorEl, areaEl, composerHostEl]);

  const resolvedTop = clampBounds
    ? clampPreviewCardTop(top, clampBounds.h, clampBounds.anchorTop, clampBounds.minY, clampBounds.maxY)
    : top;

  const showFiles = Boolean(
    assistantId
    && assistantTurnFiles
    && shouldRenderTurnFiles(assistantTurnFiles, undefined, assistantFileWriteState),
  );
  const files = showFiles ? assistantTurnFiles!.files ?? [] : [];
  const totalAdded = files.reduce((sum, f) => sum + (f.added ?? 0), 0);
  const totalRemoved = files.reduce((sum, f) => sum + (f.removed ?? 0), 0);

  return (
    <div
      ref={cardRef}
      className={"msg-rail-card" + (tasks?.length ? " has-tasks" : "")}
      style={{ top: resolvedTop, left }}
      role="presentation"
      onMouseEnter={onEnter}
      onMouseLeave={onLeave}
    >
      {text ? (
        <div className="msg-rail-card-text">
          <Markdown source={text} escapeRawHtml />
        </div>
      ) : null}
      {attachments.length > 0 ? (
        <div className="msg-rail-card-meta">
          {attachments.slice(0, 2).map((item, idx) => (
            <span key={`${item.filename}:${idx}`} className="msg-rail-card-chip">
              <Paperclip size={12} className="shrink-0" aria-hidden="true" />
              <span className="truncate">{item.filename}</span>
            </span>
          ))}
          {attachments.length > 2 ? (
            <span className="msg-rail-card-chip">+{attachments.length - 2}</span>
          ) : null}
        </div>
      ) : null}
      {tasks?.length ? (
        <div className="msg-rail-card-tasks">
          {tasks.map((task) => (
            <button
              key={`${task.anchor}:${task.id}`}
              type="button"
              className="msg-rail-card-task"
              onClick={(event) => {
                event.stopPropagation();
                revealTask(task.id, task.anchor);
              }}
            >
              <span className="msg-rail-card-task-title">{task.title}</span>
              <small>
                {task.from !== undefined
                  ? (task.from === task.to ? `${task.from}` : `${task.from}–${task.to}`)
                  : task.steps
                    ? (task.steps === 1 ? tr("1 step", "1 步") : tr(`${task.steps} steps`, `${task.steps} 步`))
                    : ""}
              </small>
            </button>
          ))}
        </div>
      ) : null}
      {assistantSummary ? (
        <div className="msg-rail-card-reply">
          <Markdown source={assistantSummary} escapeRawHtml />
        </div>
      ) : null}
      {files.length > 0 ? (
        <div className="msg-rail-card-files">
          <div className="msg-rail-card-files-head">
            <span>
              {files.length === 1
                ? tr("1 file changed", "改动了 1 个文件")
                : tr(`${files.length} files changed`, `改动了 ${files.length} 个文件`)}
            </span>
            {(totalAdded > 0 || totalRemoved > 0) ? (
              <span className="msg-rail-card-files-diff">
                <span className="msg-rail-card-files-add">+{totalAdded}</span>
                <span className="msg-rail-card-files-del">−{totalRemoved}</span>
              </span>
            ) : null}
          </div>
          {files.slice(0, 3).map((file) => (
            <span key={file.path} className="msg-rail-card-files-name">
              {fileName(file.path)}
            </span>
          ))}
          {files.length > 3 ? (
            <span className="msg-rail-card-files-name">
              {tr(`+${files.length - 3} more`, `其余 ${files.length - 3} 个文件`)}
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

export function MessageRail({
  onSeek,
  sessionId,
  areaRef,
  containerRef,
  composerHostRef,
}: {
  onSeek?: (id: string) => void;
  sessionId?: string | null;
  areaRef?: RefObject<HTMLElement | null>;
  containerRef?: RefObject<HTMLElement | null>;
  composerHostRef?: RefObject<HTMLElement | null>;
}) {
  const msgs = useUserMessages(sessionId);
  // One message has nowhere to jump to, unless its replies hold several
  // task blocks: a Goal runs many turns under the message that set it.
  const hasRail = !(msgs.length < 2 && (msgs[0]?.tasks?.length ?? 0) < 2);
  const [activeId, setActiveId] = useState<string | null>(null);
  // 光标最靠近的刻度索引；null = 鼠标不在条上。预览卡、加宽、加亮
  // 都锁到这同一条，保证"指哪条就是哪条"。
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  // The card stays while the pointer crosses from a tick to its task entries.
  const leaveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const keepCard = () => {
    if (leaveTimer.current) clearTimeout(leaveTimer.current);
    leaveTimer.current = null;
  };
  const leaveRail = (hovered: number | null) => {
    keepCard();
    if (hovered == null || !msgs[hovered]?.tasks?.length) { setHoverIdx(null); return; }
    leaveTimer.current = setTimeout(() => setHoverIdx(null), CARD_LEAVE_MS);
  };
  useEffect(() => () => { if (leaveTimer.current) clearTimeout(leaveTimer.current); }, []);
  const railRef = useRef<HTMLDivElement>(null);
  const dashRefs = useRef<(HTMLButtonElement | null)[]>([]);
  // Cached vertical midpoints and anchor geometry for zero-reflow pointer hover
  // sweeps; invalidated on area/rail scroll, resize, or message count change.
  const hoverGeometryRef = useRef<{
    mids: number[];
    anchorTop: number;
    cardLeft: number;
  } | null>(null);
  const lastActiveIdxRef = useRef(0);
  // wheel 原生监听要用到 idxFromY，但它每次渲染重建；用 ref 转接。
  const idxFromYRef = useRef<((y: number) => number | null) | null>(null);

  useEffect(() => {
    hoverGeometryRef.current = null;
  }, [msgs.length]);

  // 当前可视消息跟随：滚动时取视口上缘 40% 处之前最近的一条用户消息。
  useEffect(() => {
    const area = areaRef ? areaRef.current : document.getElementById("chatArea");
    const container = containerRef ? containerRef.current : document.getElementById("chatMessages");
    if (!area || !container || msgs.length === 0) return;
    let raf = 0;
    let cancelInit: (() => void) | null = null;
    let dirtyWhileMoving = false;
    const cssEsc = (value: string) => (window.CSS && CSS.escape ? CSS.escape(value) : value);
    const measureAt = (index: number): number | null => {
      const m = msgs[index];
      if (!m) return null;
      const esc = cssEsc(m.id);
      const el = container.querySelector(`[data-msg-id="${esc}"]`)
        ?? container.querySelector(`[data-msg-slot="${esc}"]`);
      if (!el) return null;
      const rect = (el as HTMLElement).getBoundingClientRect();
      return rect.height < 1 ? null : rect.top;
    };
    const update = () => {
      raf = 0;
      cancelInit = null;
      // Width-reflow scroll clamping during rail/canvas/window moves must not
      // force layout reads mid-flight; sync once motion settles post-paint.
      if (viewportMoving()) {
        dirtyWhileMoving = true;
        return;
      }
      if (isHiddenArea(area)) return;
      const clientH = area.clientHeight;
      if (clientH <= 0) return;
      // 已滚到底：强制高亮最后一条（最后一条可能很短、顶部还没越过探测线，
      // 否则会卡在倒数第二条），同时跳过无用的 getBoundingClientRect 读取。
      if (area.scrollTop + clientH >= area.scrollHeight - 4) {
        lastActiveIdxRef.current = msgs.length - 1;
        setActiveId(msgs[msgs.length - 1]?.id ?? null);
        return;
      }
      const areaRect = area.getBoundingClientRect();
      const probe = areaRect.top + areaRect.height * 0.4;
      // Start near the previously active index so smooth scrolling only probes
      // O(1) adjacent messages instead of querying every message in the chat.
      const start = Math.max(0, Math.min(lastActiveIdxRef.current, msgs.length - 1));
      const startTop = measureAt(start);
      let currentIdx = 0;
      if (startTop !== null && startTop <= probe) {
        currentIdx = start;
        let i = start + 1;
        while (i < msgs.length) {
          const top = measureAt(i);
          if (top === null) { i += 1; continue; }
          if (top <= probe) { currentIdx = i; i += 1; }
          else break;
        }
      } else if (startTop !== null && startTop > probe) {
        let found = -1;
        for (let i = start - 1; i >= 0; i -= 1) {
          const top = measureAt(i);
          if (top === null) continue;
          if (top <= probe) { found = i; break; }
        }
        currentIdx = found >= 0 ? found : 0;
      } else {
        for (let i = 0; i < msgs.length; i += 1) {
          const top = measureAt(i);
          if (top === null) continue;
          if (top <= probe) currentIdx = i;
          else break;
        }
      }
      lastActiveIdxRef.current = currentIdx;
      setActiveId(msgs[currentIdx]?.id ?? null);
    };
    const onScroll = () => {
      hoverGeometryRef.current = null;
      if (cancelInit) { cancelInit(); cancelInit = null; }
      if (viewportMoving()) {
        dirtyWhileMoving = true;
        return;
      }
      if (!raf) raf = requestAnimationFrame(update);
    };
    // Defer initial / chat-switch sync post-paint when Blink's layout tree is
    // already clean, avoiding 10-72ms synchronous forced layouts on tab switch.
    if (viewportMoving()) dirtyWhileMoving = true;
    else cancelInit = afterNextPaint(update);
    area.addEventListener("scroll", onScroll, { passive: true });
    const offSettle = onViewportMotionSettle(() => {
      if (!dirtyWhileMoving) return;
      dirtyWhileMoving = false;
      if (cancelInit) { cancelInit(); cancelInit = null; }
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      update();
    });
    return () => {
      offSettle();
      area.removeEventListener("scroll", onScroll);
      if (cancelInit) cancelInit();
      if (raf) cancelAnimationFrame(raf);
    };
  }, [msgs]);

  // 条带封顶：尽量高（贴着 80vh 上限），但底缘停在 composer（含
  // Local/项目 chip 行）上方 12px——锚点 sticky 在 45%，纯 CSS 公式
  // 对不准真实 composer 高度，直接量几何算。
  useEffect(() => {
    if (!hasRail) return;
    const rail = railRef.current;
    const area = areaRef ? areaRef.current : document.getElementById("chatArea");
    const ia = (composerHostRef?.current?.firstElementChild as HTMLElement | null)
      ?? (area?.parentElement?.querySelector('[class*="inputArea"]') as HTMLElement | null)
      ?? document.querySelector('[class*="inputArea"]');
    if (!rail || !area || !ia) return;
    let lastMaxHeight = "";
    let lastAreaH = -1;
    let lastIaH = -1;
    let lastRailH = -1;
    let fitDirty = false;
    let fadeDirty = false;
    const syncFade = () => {
      if (isHiddenArea(area)) return;
      hoverGeometryRef.current = null;
      const top = rail.scrollTop;
      const clientH = rail.clientHeight;
      const scrollH = rail.scrollHeight;
      rail.classList.toggle("fade-top", top > 1);
      rail.classList.toggle("fade-bottom", top + clientH < scrollH - 1);
    };
    const fit = () => {
      if (isHiddenArea(area)) return;
      hoverGeometryRef.current = null;
      // Batch every geometry read before mutating rail.style.maxHeight to avoid
      // read-after-write forced reflows.
      const ar = area.getBoundingClientRect();
      if (ar.height <= 0) return;
      const iaTop = ia.getBoundingClientRect().top;
      const top = rail.scrollTop;
      const scrollH = rail.scrollHeight;
      const center = ar.top + ar.height * 0.45; // .msg-rail-anchor 的 sticky 位置
      const half = Math.min(center - ar.top - 16, iaTop - 12 - center);
      const nextMaxPx = Math.max(120, Math.round(half * 2));
      const nextMax = `${nextMaxPx}px`;
      if (nextMax !== lastMaxHeight) {
        lastMaxHeight = nextMax;
        rail.style.maxHeight = nextMax;
      }
      rail.classList.toggle("fade-top", top > 1);
      rail.classList.toggle("fade-bottom", top + Math.min(scrollH, nextMaxPx) < scrollH - 1);
    };
    const requestFit = () => {
      if (viewportMoving()) {
        fitDirty = true;
        return;
      }
      fit();
    };
    // Rely on post-layout ResizeObserver delivery (never force synchronous
    // area/ia getBoundingClientRect inside mount useEffect).
    const ro = new ResizeObserver((entries) => {
      if (isHiddenArea(area)) return;
      // Width-only resizes of the chat area (e.g. sidebar dragging) do not
      // change vertical geometry; skip fit()/syncFade() forced layout reads.
      let areaOrIaChanged = !entries || entries.length === 0;
      let railChanged = false;
      for (const entry of entries ?? []) {
        const h = entry.contentRect?.height;
        if (typeof h !== "number") {
          areaOrIaChanged = true;
          continue;
        }
        if (entry.target === area) {
          if (h <= 0) return;
          if (lastAreaH < 0 || Math.abs(h - lastAreaH) > 0.5) { lastAreaH = h; areaOrIaChanged = true; }
        } else if (entry.target === ia) {
          if (lastIaH < 0 || Math.abs(h - lastIaH) > 0.5) { lastIaH = h; areaOrIaChanged = true; }
        } else if (entry.target === rail) {
          if (lastRailH < 0 || Math.abs(h - lastRailH) > 0.5) { lastRailH = h; railChanged = true; }
        }
      }
      if (areaOrIaChanged) requestFit();
      else if (railChanged) {
        if (viewportMoving()) fadeDirty = true;
        else syncFade();
      }
    });
    ro.observe(area);
    ro.observe(ia);
    ro.observe(rail);
    rail.addEventListener("scroll", syncFade, { passive: true });
    // Flush post-paint so fit()/syncFade() never force a synchronous full-tree
    // UpdateLayoutTree inside fullscreen l.onfinish or drag release.
    const offSettle = onViewportMotionSettle(() => {
      if (!fitDirty && !fadeDirty) return;
      const needFit = fitDirty;
      fitDirty = false;
      fadeDirty = false;
      if (needFit) fit();
      else syncFade();
    });
    return () => {
      offSettle();
      ro.disconnect();
      rail.removeEventListener("scroll", syncFade);
    };
  }, [hasRail]);

  // 条带区域整块吞掉滚轮：条自己能滚就滚自己（0.5×，原生增量太冲），
  // 滚不动也绝不透传给聊天区——鼠标压在条带上时聊天永远不动。React
  // 的 onWheel 是 passive 的没法 preventDefault，挂原生监听。
  useEffect(() => {
    if (!hasRail) return;
    const rail = railRef.current;
    if (!rail) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      e.stopPropagation();
      if (rail.scrollHeight > rail.clientHeight) {
        rail.scrollTop += e.deltaY * 0.5;
        hoverGeometryRef.current = null;
        setHoverIdx(idxFromYRef.current?.(e.clientY) ?? null);
      }
    };
    rail.addEventListener("wheel", onWheel, { passive: false });
    return () => rail.removeEventListener("wheel", onWheel);
  }, [hasRail]);

  if (!hasRail) return null;

  // 以命中条为中心的直线坡度：命中条最长，向外每条线性递减，第 SPAN
  // 条归零（三角形凸包，非曲线）。基于离散 hoverIdx，跟手不滞后。
  const SPAN = 4; // 命中条向外第几条收回静息长度
  const widthAt = (i: number): number => {
    const rest = msgs[i]?.chapter ? CHAPTER_W : BASE_W;
    if (hoverIdx == null) return rest;
    const d = Math.abs(i - hoverIdx);
    const t = Math.max(0, 1 - d / SPAN);
    return Math.max(rest, BASE_W + MAX_EXTRA_W * t);
  };

  // 光标 Y → 视觉上最近的那条：直接比每个刻度的真实中点，鼠标落在
  // 线的上/下空白也命中最近的一条（不受 padding / gap 公式误差影响）。
  // Midpoints and anchor edges stay fixed during horizontal tick hover
  // animations, so cache them once per hover sweep and binary-search in
  // O(log N) with zero layout reads per pointermove or render.
  const ensureHoverGeometry = () => {
    const existing = hoverGeometryRef.current;
    if (existing && existing.mids.length === msgs.length) return existing;
    const mids = new Array<number>(msgs.length);
    for (let i = 0; i < msgs.length; i += 1) {
      const el = dashRefs.current[i];
      if (!el) { mids[i] = Number.NaN; continue; }
      const r = el.getBoundingClientRect();
      mids[i] = r.top + r.height / 2;
    }
    const anchor = railRef.current?.parentElement ?? null;
    const ar = anchor?.getBoundingClientRect();
    const railRect = railRef.current?.getBoundingClientRect();
    const next = {
      mids,
      anchorTop: ar?.top ?? 0,
      cardLeft: railRect && ar ? railRect.right - ar.left + 4 : 0,
    };
    hoverGeometryRef.current = next;
    return next;
  };
  const idxFromY = (clientY: number): number | null => {
    const { mids } = ensureHoverGeometry();
    if (mids.length === 0) return null;
    let lo = 0;
    let hi = mids.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      const y = mids[mid];
      if (Number.isNaN(y) || y < clientY) lo = mid + 1;
      else hi = mid;
    }
    let best: number | null = null;
    let bestD = Infinity;
    for (let i = Math.max(0, lo - 1); i <= Math.min(mids.length - 1, lo + 1); i += 1) {
      const y = mids[i];
      if (Number.isNaN(y)) continue;
      const d = Math.abs(clientY - y);
      if (d < bestD) { bestD = d; best = i; }
    }
    return best;
  };
  idxFromYRef.current = idxFromY;

  return (
    <div className="msg-rail-anchor">
      <div
        ref={railRef}
        className="msg-rail"
        // No scrollbar of any kind beside the ticks: the ticks are the
        // position, and the app's overlay thumb stood as a line next to them.
        data-scrollbar="none"
        style={{ gap: GAP }}
        onMouseEnter={() => { hoverGeometryRef.current = null; }}
        onMouseMove={(e) => { keepCard(); setHoverIdx(idxFromY(e.clientY)); }}
        onMouseLeave={() => { hoverGeometryRef.current = null; leaveRail(hoverIdx); }}
        onClick={(e) => {
          const i = idxFromY(e.clientY);
          const areaEl = areaRef ? areaRef.current : document.getElementById("chatArea");
          const containerEl = containerRef ? containerRef.current : document.getElementById("chatMessages");
          if (i != null && msgs[i]) scrollToMsg(msgs[i], onSeek, areaEl, containerEl);
        }}
      >
        {msgs.map((m, i) => (
          <button
            key={m.id}
            ref={(el) => {
              dashRefs.current[i] = el;
            }}
            type="button"
            className={
              "msg-rail-dash" +
              (m.id === activeId ? " active" : "") +
              (i === hoverIdx ? " hovered" : "") +
              (m.chapter ? " chapter" : "")
            }
            style={{
              width: widthAt(i),
              // Position in the conversation, 0 at the first turn and 1 at
              // the last: the stylesheet turns it into the tick's colour.
              ["--rail-at" as string]: msgs.length > 1 ? (i / (msgs.length - 1)).toFixed(3) : 0,
            }}
            aria-label={m.preview}
            onFocus={() => setHoverIdx(i)}
            onBlur={() => setHoverIdx((cur) => (cur === i ? null : cur))}
            onClick={(e) => {
              e.stopPropagation();
              const areaEl = areaRef ? areaRef.current : document.getElementById("chatArea");
              const containerEl = containerRef ? containerRef.current : document.getElementById("chatMessages");
              scrollToMsg(m, onSeek, areaEl, containerEl);
            }}
          />
        ))}
      </div>
      {hoverIdx != null && msgs[hoverIdx] ? (
        (() => {
          // 卡片是 rail 的兄弟（不被 rail 的 overflow 裁剪），绝对定位在
          // anchor 内。用命中条相对 anchor 的实时 rect 定位——rail 内部
          // 滚动后仍贴在命中那条右侧。
          const anchor = railRef.current?.parentElement ?? null;
          const areaEl = areaRef ? areaRef.current : document.getElementById("chatArea");
          const cached = hoverGeometryRef.current;
          let top = 0;
          let left = 0;
          if (cached && cached.mids.length === msgs.length && !Number.isNaN(cached.mids[hoverIdx])) {
            top = cached.mids[hoverIdx] - cached.anchorTop;
            left = cached.cardLeft;
          } else {
            const el = dashRefs.current[hoverIdx];
            const ar = anchor?.getBoundingClientRect();
            const r = el?.getBoundingClientRect();
            top = el && ar && r ? r.top - ar.top + r.height / 2 : 0;
            const rail = railRef.current?.getBoundingClientRect();
            // rail 宽度固定（message-rail.css），右缘不随坡度加宽而动；
            // 卡片从最长刻度右端再过 16px 起，也就是正文的左缘。
            left = rail && ar ? rail.right - ar.left + 4 : 0;
          }
          return (
            <PreviewCard
              content={msgs[hoverIdx].content}
              top={top}
              left={left}
              anchorEl={anchor}
              areaEl={areaEl}
              composerHostEl={composerHostRef?.current ?? null}
              assistantSummary={msgs[hoverIdx].assistantSummary}
              assistantId={msgs[hoverIdx].assistantId}
              assistantTurnFiles={msgs[hoverIdx].assistantTurnFiles}
              assistantFileWriteState={msgs[hoverIdx].assistantFileWriteState}
              tasks={msgs[hoverIdx].tasks}
              onEnter={keepCard}
              onLeave={() => setHoverIdx(null)}
            />
          );
        })()
      ) : null}
    </div>
  );
}
