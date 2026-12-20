"use client";

import { useEffect, useRef, type ReactNode } from "react";
import { X } from "lucide-react";

import { useTranslation } from "@/lib/i18n";
import { useShortcutCaps } from "@/lib/keybindings/use-keybindings";
import { DEFAULT_RECENTS_VIEW, setRecentsView, useRecentsView, type RecentsShow } from "@/lib/prefs/recents-view";
import { useSessionStore } from "@/lib/session-store";
import { conversationTotals } from "@/lib/session-store/conversation-views";
import { MovesOn } from "../moves";
import { useWideList } from "../use-wide-list";
import { DensityToggle } from "../density-toggle";
import { useFreshCount, useRunningCount } from "../use-machine-load";
import styles from "../sidebar.module.css";

/** Every choice that leaves conversations out of the list, taken back. */
export function clearFilters() {
  const { status, project, source, lastActivity, show } = DEFAULT_RECENTS_VIEW;
  setRecentsView({ status, project, source, lastActivity, show });
}

/**
 * The line over the conversation list, the same in every grouping and at
 * every width, and always in view. All of it is about the whole list: how
 * many conversations there are, how many run, need the user or have a result
 * not looked at (a conversation is in one of these at most, each a press
 * away), then what the cards show and the filter.
 * Nothing here belongs to one computer, project or day.
 */
export function ListToolbar({ total, found, narrowed, unreadMenu, filter }: {
  /** The conversations there are, loaded or not. */
  total: number;
  /** The ones the list shows now. */
  found: number;
  /** A filter of the menu is on (project, source, time, archived). */
  narrowed: boolean;
  /** "Mark all as read", while the unread ones are shown. */
  unreadMenu: ReactNode;
  filter: ReactNode;
}) {
  const { text } = useTranslation();
  const { show, status } = useRecentsView();
  const running = useRunningCount();
  const unread = useFreshCount();
  const keys = useShortcutCaps("app.toggleActivity");
  const wide = useWideList();
  const loaded = useSessionStore((s) => {
    const totals = conversationTotals(s.conversations);
    return totals.count - totals.archived;
  });
  const attention = useSessionStore((s) => conversationTotals(s.conversations).attention.size);
  const chosen = <span aria-hidden="true" data-flip="chosen" data-flip-size="" className={styles.chosen} />;
  const chip = (key: RecentsShow, label: string, value: number, color: string, tipKeys?: string) => value || show === key ? (
    <button key={key} type="button" aria-pressed={show === key} aria-label={`${label} ${value}`} data-tip={label} data-tip-keys={tipKeys || undefined} data-list-show={key} data-flip={`chip:${key}`}
      className={styles.chip} onClick={() => setRecentsView({ show: show === key ? "all" : key })}>
      {show === key ? chosen : null}
      <i aria-hidden="true" style={{ background: color }} />
      <span className={show === key ? "hidden @min-[290px]:inline" : "hidden @min-[400px]:inline"}>{label}</span>
      <span className="tabular-nums">{value}</span>
    </button>
  ) : null;
  const mark = useRef<HTMLElement>(null);
  // Held at the top, with chats under it. Told to the scroller's box itself: it is no reason to render.
  useEffect(() => {
    const at = mark.current;
    if (!at || typeof IntersectionObserver === "undefined") return;
    const scroller = at.closest(".rail-scroll");
    const box = scroller?.parentElement;
    const observer = new IntersectionObserver(([{ isIntersecting, boundingClientRect, rootBounds }]) =>
      box?.toggleAttribute("data-list-held", !isIntersecting && !!rootBounds && boundingClientRect.top < rootBounds.top + 1),
    { root: scroller, rootMargin: "-5px 0px 0px" });
    observer.observe(at);
    return () => { observer.disconnect(); box?.removeAttribute("data-list-held"); };
  }, []);
  return (
    <>
    <i ref={mark} aria-hidden="true" className={styles.stuckMark} />
    <div className={styles.toolbar} role="toolbar" aria-label={text("Conversation list", "会话列表")} data-list-toolbar="" data-flip="toolbar">
      <MovesOn form={[narrowed, show, String(Math.max(total, loaded)).length, String(found).length, running && String(running).length, attention && String(attention).length, unread && String(unread).length].join()} />
        <div className="flex min-w-0 flex-1 items-center gap-[4px]">
          {narrowed ? (
            <button type="button" aria-pressed="true" className={styles.chip} data-list-narrowed="" data-flip="chip:all" onClick={clearFilters}
              data-tip={text("Clear the filters", "清除筛选")}>
              {show === "all" ? chosen : null}
              <span className="truncate">{status === "archived" ? text("Archived", "已归档") : text("Filtered", "已筛选")}</span>
              <span className="tabular-nums">{found}</span>
              <X size={12} aria-hidden="true" className="shrink-0" />
            </button>
          ) : (
            <button type="button" aria-pressed={show === "all"} className={styles.chip} data-list-show="all" data-flip="chip:all"
              onClick={() => setRecentsView({ show: "all" })}>
              {show === "all" ? chosen : null}
              <span className="shrink-0">{text("All", "全部")}</span>
              <span className="tabular-nums @max-[210px]:hidden">{Math.max(total, loaded)}</span>
            </button>
          )}
          {chip("running", text("Running", "运行中"), running, "var(--status-working)")}
          {chip("attention", text("Needs you", "需要处理"), attention, "var(--status-needs-input)")}
          {chip("unread", text("Unread", "未读"), unread, "var(--status-unread)", keys)}
        </div>
      {wide ? <DensityToggle /> : null}
      {show === "unread" ? <span data-flip="unread-menu">{unreadMenu}</span> : null}
      {filter}
    </div>
    </>
  );
}
