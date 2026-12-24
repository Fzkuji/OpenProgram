"use client";

/**
 * Floating menu for ``@`` mentions in the composer: open web tabs and
 * running apps (when the composer supplies them), then files, each group
 * under its own heading.
 *
 * Owns nothing of its own — the parent composer drives ``items``,
 * ``selectedIndex``, ``onPick``. Layout mirrors the slash menu (same
 * portal pattern, same row visuals via inline styles so it inherits
 * the page's CSS variables).
 */

import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "@/lib/i18n";
import { FileTypeIcon } from "@/components/files/file-type-icon";
import { SolarIcon } from "@/components/solar-icons";
import { TabFavicon } from "@/components/center-tabs/strip/tab-favicon";
import { FillIcon } from "@/components/ui/fill-icon";
import { GROUP_LABEL, itemCls, MENU_NOTE, MENU_PANEL } from "@/components/ui/menu/menu-styles";
import { cn } from "@/lib/utils";
import { searchProblemText, type SearchProblem } from "@/lib/files/search-problem";
import { windowIcons } from "@/lib/desktop/embedded-window/embedded-window";

import { mentionHost, mentionKey, type Mention } from "./mention-sources";

export type FileMatch = Mention;

function kindOf(item: Mention): "tab" | "window" | "app" | "file" {
  return item.kind ?? "file";
}

const VIEWPORT_MARGIN = 8;

/** Clamp menu `left` inside `[margin, viewportWidth - menuWidth - margin]`. */
export function clampMenuLeft(rawLeft: number, menuWidth: number, viewportWidth: number, margin = VIEWPORT_MARGIN): number {
  if (viewportWidth <= 0) return Math.max(margin, rawLeft);
  const maxLeft = Math.max(margin, viewportWidth - menuWidth - margin);
  return Math.min(Math.max(margin, rawLeft), maxLeft);
}

interface FileMenuProps {
  items: FileMatch[];
  selectedIndex: number;
  position: { left: number; top: number; bottom?: number } | null;
  onHover: (idx: number) => void;
  onPick: (item: FileMatch) => void;
  loading: boolean;
  query: string;
  /** Why the files are not all of them, or why there are none. */
  problem?: SearchProblem | null;
}

export function FileMenu({
  items, selectedIndex, position, onHover, onPick, loading, query, problem,
}: FileMenuProps) {
  const { text } = useTranslation();
  const panelRef = useRef<HTMLDivElement>(null);
  const itemRefs = useRef<Array<HTMLDivElement | null>>([]);
  const [box, setBox] = useState<{ width: number; vw: number } | null>(null);

  useEffect(() => {
    if (!position || typeof window === "undefined") return;
    const panel = panelRef.current;
    const measure = () => {
      const width = panel?.getBoundingClientRect().width
        ?? Math.min(260, Math.max(160, window.innerWidth - VIEWPORT_MARGIN * 2));
      setBox({ width, vw: window.innerWidth });
    };
    const raf = typeof window.requestAnimationFrame === "function"
      ? window.requestAnimationFrame(measure)
      : null;
    window.addEventListener("resize", measure);
    const ro = panel && typeof ResizeObserver !== "undefined" ? new ResizeObserver(measure) : null;
    if (panel && ro) ro.observe(panel);
    return () => {
      if (raf !== null) window.cancelAnimationFrame?.(raf);
      window.removeEventListener("resize", measure);
      ro?.disconnect();
    };
  }, [position, items.length, loading, query]);

  useEffect(() => {
    itemRefs.current[selectedIndex]?.scrollIntoView?.({ block: "nearest" });
  }, [selectedIndex, items.length]);

  if (!position || typeof document === "undefined") return null;

  const vw = box?.vw ?? window.innerWidth;
  const width = box?.width ?? Math.min(260, Math.max(160, vw - VIEWPORT_MARGIN * 2));
  const left = clampMenuLeft(position.left, width, vw);
  const content = (
    <div
      ref={panelRef}
      role="listbox"
      onMouseDown={(e) => e.preventDefault()}
      className={cn(
        MENU_PANEL,
        "fixed z-(--z-popover) min-w-[min(260px,calc(100vw-16px))] max-w-[min(480px,calc(100vw-16px))] max-h-[min(320px,calc(100vh-24px))] overflow-y-auto text-fs-xs leading-[19px]",
      )}
      style={{
        left,
        // `bottom` anchors the menu above the field so it grows upward.
        ...(position.bottom !== undefined ? { bottom: position.bottom } : { top: position.top }),
      }}
    >
      {loading && items.length === 0 ? (
        <div className={MENU_NOTE}>
          {text("Searching...", "搜索中...")}
        </div>
      ) : items.length === 0 ? problem ? null : (
        <div className={MENU_NOTE}>
          {query
            ? text(`Nothing matches "${query}"`, `没有匹配“${query}”的内容`)
            : text("Type to search files", "输入以搜索文件")}
        </div>
      ) : (
        items.map((item, i) => {
          const selected = i === selectedIndex;
          const kind = kindOf(item);
          const heading = kind !== kindOf(items[i - 1] ?? item) || i === 0
            ? { tab: text("Tabs", "标签页"), window: text("Windows in tabs", "标签页里的窗口"), app: text("Running apps", "正在运行的应用"), file: text("Files", "文件") }[kind]
            : null;
          // Headings appear only once tabs, windows or apps share the menu with files.
          const grouped = items.some((other) => kindOf(other) !== "file");
          return (
            <React.Fragment key={mentionKey(item)}>
            {grouped && heading && (
              <div
                role="presentation"
                className={cn(GROUP_LABEL, i === 0 && "pt-0.5")}
              >
                {heading}
              </div>
            )}
            <div
              ref={(node) => { itemRefs.current[i] = node; }}
              role="option"
              aria-selected={selected}
              onMouseEnter={() => onHover(i)}
              onClick={() => onPick(item)}
              className={cn(itemCls(selected), "whitespace-nowrap")}
            >
              <span
                aria-hidden
                className="inline-flex w-[16px] shrink-0 items-center justify-center text-text-muted"
              >
                {item.kind === "tab"
                  ? <FillIcon><TabFavicon url={item.faviconUrl} /></FillIcon>
                  : item.kind === "window"
                    ? windowIcons.get(item.windowId)
                      ? <FillIcon><img src={windowIcons.get(item.windowId)} alt="" width={16} height={16} className="block" /></FillIcon>
                      : <SolarIcon name="monitor" size={16} fit="fill" />
                  : item.kind === "app"
                    ? item.icon
                      ? <FillIcon><img src={item.icon} alt="" width={16} height={16} className="block" /></FillIcon>
                      : <SolarIcon name="monitor" size={16} fit="fill" />
                    : item.is_dir ? <SolarIcon name="folder-with-files" size={16} fit="fill" /> : <FillIcon><FileTypeIcon name={item.path} /></FillIcon>}
              </span>
              <span
                className={cn(
                  "min-w-0 flex-1 truncate",
                  (item.kind === "tab" || item.kind === "app" || item.kind === "window") && "font-sans",
                )}
              >
                {item.kind === "tab" || item.kind === "window" ? item.title : item.kind === "app" ? item.name : `${item.path}${item.is_dir ? "/" : ""}`}
              </span>
              {(item.kind === "tab" || item.kind === "app" || item.kind === "window") && (
                <span className="max-w-[180px] shrink-0 truncate text-text-muted">
                  {item.kind === "tab" ? mentionHost(item.url) : item.kind === "window" ? item.app : item.bundle_id}
                </span>
              )}
            </div>
            </React.Fragment>
          );
        })
      )}
      {problem && !loading ? (
        <div role="status" className={cn(MENU_NOTE, "whitespace-normal")}>{searchProblemText(text, problem)}</div>
      ) : null}
    </div>
  );
  return createPortal(content, document.body);
}
