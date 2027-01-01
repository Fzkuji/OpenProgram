"use client";

/**
 * The one toolbar every file preview draws above its content.
 *
 * Its rules follow toolbars that hold up across sizes (Adobe Spectrum's
 * action group, GitHub Primer's action bar, Chrome's PDF viewer):
 * - one row, never wrapping and never scrolling sideways;
 * - commands are icon buttons with a tooltip, the file tab's own
 *   buttons' size and ink (28px, 14px lucide icons, muted until hovered);
 * - what does not fit moves into a trailing "More" menu: each control
 *   says from which width it shows (``useToolbarFits``), and the menu
 *   lists the rest;
 * - a choice of modes is a row of these buttons, the chosen one pressed;
 * - search opens a find bar under the toolbar instead of taking room in it.
 */

import { createContext, Fragment, useContext, useLayoutEffect, useRef, useState, type ComponentType, type ReactNode, type Ref } from "react";
import { ChevronDown, ChevronLeft, ChevronRight, ChevronUp, Minus, MoreHorizontal, Plus, Search, X } from "lucide-react";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { SearchInput } from "@/components/ui/search-input";

const ROW = cn(itemCls(false), MENU_ITEM_STATES);
import { useTranslation } from "@/lib/i18n";
import { platformKeys } from "@/lib/shortcut-keys";
import { canvasPanesMoving, onCanvasMotionChange } from "@/lib/tabs/canvas/canvas-motion";
import { onRailMotionChange, railsMoving } from "@/lib/tabs/canvas/rail-motion";
import { cn } from "@/lib/utils";
import styles from "./preview-toolbar.module.css";

export type ToolbarIcon = ComponentType<{ size?: number; className?: string; "aria-hidden"?: boolean | "true" }>;

const Width = createContext(Number.POSITIVE_INFINITY);

/** Whether the toolbar is at least ``min`` pixels wide. */
export function useToolbarFits(min: number): boolean {
  return useContext(Width) >= min;
}

export function PreviewToolbar({ label, children, className }: { label: string; children: ReactNode; className?: string }) {
  const host = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(Number.POSITIVE_INFINITY);
  useLayoutEffect(() => {
    const element = host.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    let pendingWidth: number | null = null;
    let flushRaf = 0;
    const commit = (next: number) => setWidth((prev) => (prev === next ? prev : next));
    const flush = () => {
      if (pendingWidth === null || railsMoving() || canvasPanesMoving()) return;
      const next = pendingWidth;
      pendingWidth = null;
      if (flushRaf) cancelAnimationFrame(flushRaf);
      if (typeof requestAnimationFrame === "function") {
        flushRaf = requestAnimationFrame(() => {
          flushRaf = 0;
          if (railsMoving() || canvasPanesMoving()) {
            pendingWidth = next;
            return;
          }
          commit(next);
        });
      } else {
        commit(next);
      }
    };
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.round(entry.contentRect.width);
      // Defer per-pixel toolbar React re-renders during 200ms rail transitions
      // or split-pane drags; apply once cleanly when motion settles.
      if (railsMoving() || canvasPanesMoving()) {
        pendingWidth = next;
        return;
      }
      pendingWidth = null;
      commit(next);
    });
    observer.observe(element);
    const offRail = onRailMotionChange(flush);
    const offCanvas = onCanvasMotionChange(flush);
    return () => {
      offRail();
      offCanvas();
      if (flushRaf && typeof cancelAnimationFrame === "function") cancelAnimationFrame(flushRaf);
      observer.disconnect();
    };
  }, []);
  return (
    <div ref={host} role="toolbar" aria-label={label} className={cn(styles.bar, "flex shrink-0 items-center gap-0.5 overflow-hidden px-2", className)}>
      <Width.Provider value={width}>{children}</Width.Provider>
    </div>
  );
}

/** Pushes what follows to the toolbar's end. */
export function ToolbarSpacer() {
  return <span className="min-w-2 flex-1" aria-hidden="true" />;
}

export function ToolbarSeparator() {
  return <span className={cn(styles.separator, "mx-1 shrink-0")} aria-hidden="true" />;
}

export function ToolbarButton({ icon: Icon, label, onClick, pressed, disabled, showLabel = false, tip, keys, href, download }: {
  icon: ToolbarIcon;
  label: string;
  onClick?: () => void;
  /** A toggle: held lit while on. */
  pressed?: boolean;
  disabled?: boolean;
  /** The label beside the icon, for a command that reads better named. */
  showLabel?: boolean;
  tip?: string;
  keys?: string;
  href?: string;
  download?: string;
}) {
  const common = {
    // data-slot keeps the previews' own plain-button rules (preview.module.css) off it.
    "data-slot": "toolbar-button",
    className: cn(styles.button, showLabel ? "gap-1.5 px-2" : "w-(--ui-button-h-sm)", "inline-flex shrink-0 items-center justify-center"),
    "aria-label": showLabel ? undefined : label,
    "data-tip": tip ?? label,
    "data-tip-keys": keys,
  };
  const body = <><Icon size={14} aria-hidden="true" />{showLabel && <span>{label}</span>}</>;
  if (href) return <a {...common} href={href} download={download}>{body}</a>;
  return <button type="button" {...common} aria-pressed={pressed} disabled={disabled} onClick={onClick}>{body}</button>;
}

/** A choice of modes: a row of toolbar buttons, the chosen one held
 *  pressed. Not the capsule switch: framed inside a toolbar its options
 *  never line up with the buttons beside it. */
export function ToolbarChoice<T extends string | number>({ label, value, options, onChange, showLabels = false, disabled }: {
  label: string;
  value: T;
  options: { value: T; label: string; icon: ToolbarIcon }[];
  onChange: (value: T) => void;
  /** Each option's name beside its icon, where there is room. */
  showLabels?: boolean;
  disabled?: boolean;
}) {
  return (
    <span className="inline-flex shrink-0 items-center gap-0.5" role="group" aria-label={label}>
      {options.map((option) => (
        <ToolbarButton key={String(option.value)} icon={option.icon} label={option.label} showLabel={showLabels}
          pressed={option.value === value} disabled={disabled} onClick={() => onChange(option.value)} />
      ))}
    </span>
  );
}

/** ‹ [page] / total › — the page field takes a number and Enter. */
export function PageStepper({ page, total, onGo, disabled }: { page: number; total: number; onGo: (page: number) => void; disabled?: boolean }) {
  const { text } = useTranslation();
  return (
    <span className="inline-flex shrink-0 items-center">
      <ToolbarButton icon={ChevronLeft} label={text("Previous page", "上一页")} disabled={disabled || page <= 1} onClick={() => onGo(page - 1)} />
      <span className={cn(styles.pageField, "inline-flex items-center gap-1 whitespace-nowrap px-1")}>
        <input key={page} data-slot="toolbar-input" aria-label={text("Page", "页码")} inputMode="numeric" defaultValue={page} disabled={disabled}
          onFocus={(event) => event.currentTarget.select()}
          onKeyDown={(event) => { if (event.key === "Enter") { onGo(Number(event.currentTarget.value)); event.currentTarget.blur(); } }}
          onBlur={(event) => { event.currentTarget.value = String(page); }}
          style={{ width: `${Math.max(2, String(total).length) + 1.5}ch` }} />
        <span aria-hidden="true">/</span>
        <span aria-label={text("Pages", "总页数")}>{total || "–"}</span>
      </span>
      <ToolbarButton icon={ChevronRight} label={text("Next page", "下一页")} disabled={disabled || page >= total} onClick={() => onGo(page + 1)} />
    </span>
  );
}

/** − [61% ▾] + — the percentage opens the fit choices and preset levels. */
export function ZoomMenu({ percent, readout, onStep, choices, onPick, disabled, compact = false }: {
  percent: number;
  /** What the button reads instead of the percentage ("Fit"). */
  readout?: string;
  onStep: (direction: 1 | -1) => void;
  /** ``separated``: a line above the row. */
  choices: { value: string; label: string; separated?: boolean; checked?: boolean }[];
  onPick: (value: string) => void;
  disabled?: boolean;
  /** No − and + beside it: the menu alone. */
  compact?: boolean;
}) {
  const { text } = useTranslation();
  return (
    <span className="inline-flex shrink-0 items-center">
      {!compact && <ToolbarButton icon={Minus} label={text("Zoom out", "缩小")} disabled={disabled} onClick={() => onStep(-1)} />}
      <DropdownMenu>
        <DropdownMenuTrigger asChild disabled={disabled}>
          <button type="button" data-slot="toolbar-button" className={cn(styles.button, styles.readout, "inline-flex shrink-0 items-center justify-center gap-0.5 px-1.5")}
            aria-label={text(`Zoom ${readout ?? `${percent}%`}`, `缩放 ${readout ?? `${percent}%`}`)} data-tip={text("Zoom", "缩放")}>
            <span>{readout ?? `${percent}%`}</span><ChevronDown size={12} aria-hidden="true" />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="center" className={cn(MENU_PANEL, "min-w-36")}>
          {choices.map((choice, index) => (
            <Fragment key={choice.value}>
              {index > 0 && choice.separated && <DropdownMenuSeparator className={MENU_SEPARATOR} />}
              <DropdownMenuItem role={choice.checked === undefined ? "menuitem" : "menuitemradio"} aria-checked={choice.checked} className={ROW} onSelect={() => onPick(choice.value)}>
                <MenuRow
                  label={choice.label}
                  checked={choices.some((row) => row.checked !== undefined) ? Boolean(choice.checked) : undefined}
                />
              </DropdownMenuItem>
            </Fragment>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
      {!compact && <ToolbarButton icon={Plus} label={text("Zoom in", "放大")} disabled={disabled} onClick={() => onStep(1)} />}
    </span>
  );
}

export interface MoreItem {
  key: string;
  label: string;
  icon?: ToolbarIcon;
  onSelect?: () => void;
  /** A toggle row: a check while on. */
  checked?: boolean;
  disabled?: boolean;
  /** A line above this row. */
  separated?: boolean;
  href?: string;
  download?: string;
}

/** The trailing "More" menu: whatever the toolbar has no room for, then
 *  the settings that never need a button of their own. */
export function MoreMenu({ items }: { items: (MoreItem | false | null | undefined)[] }) {
  const { text } = useTranslation();
  const rows = items.filter((item): item is MoreItem => Boolean(item));
  if (!rows.length) return null;
  const toggles = rows.some((row) => row.checked !== undefined);
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button type="button" data-slot="toolbar-button" className={cn(styles.button, "inline-flex w-(--ui-button-h-sm) shrink-0 items-center justify-center")}
          aria-label={text("More", "更多")} data-tip={text("More", "更多")}>
          <MoreHorizontal size={14} aria-hidden="true" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className={cn(MENU_PANEL, "min-w-48")}>
        {rows.map((row) => {
          const body = (
            <MenuRow
              icon={row.icon ? <row.icon size={16} aria-hidden="true" /> : undefined}
              label={row.label}
              checked={toggles ? Boolean(row.checked) : undefined}
            />
          );
          return (
            <Fragment key={row.key}>
              {row.separated && <DropdownMenuSeparator className={MENU_SEPARATOR} />}
              {row.href
                ? <DropdownMenuItem asChild className={ROW} disabled={row.disabled}><a href={row.href} download={row.download}>{body}</a></DropdownMenuItem>
                : <DropdownMenuItem role={row.checked === undefined ? "menuitem" : "menuitemcheckbox"} aria-checked={row.checked} className={ROW} disabled={row.disabled} onSelect={(event) => { if (row.checked !== undefined) event.preventDefault(); row.onSelect?.(); }}>{body}</DropdownMenuItem>}
            </Fragment>
          );
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** The search toggle; the find bar itself is ``FindBar``, under the toolbar. */
export function SearchToggle({ open, onToggle, keys }: { open: boolean; onToggle: () => void; keys?: string }) {
  const { text } = useTranslation();
  return <ToolbarButton icon={Search} label={text("Find", "查找")} pressed={open} onClick={onToggle} keys={keys} />;
}

/** A find bar under the toolbar, like a browser's: the query, the match
 *  count, previous and next, and a close button. Enter is next, Shift+Enter
 *  previous, Escape closes. */
export function FindBar({ value, onChange, onNext, onPrevious, onClose, count, placeholder, disabled, inputRef, children }: {
  value: string;
  inputRef?: Ref<HTMLInputElement>;
  /** More controls after next and previous (replace, match case). */
  children?: ReactNode;
  onChange: (value: string) => void;
  onNext: () => void;
  onPrevious: () => void;
  onClose: () => void;
  /** Matches; ``current`` when the reader steps through them one by one. */
  count?: { current?: number; total: number } | null;
  placeholder?: string;
  disabled?: boolean;
}) {
  const { text } = useTranslation();
  const has = Boolean(value.trim());
  return (
    <div className={cn(styles.findBar, "@container shrink-0 px-2")} role="search">
      <div className="flex items-center gap-1 @max-[480px]:flex-wrap">
        <div className="flex min-w-0 flex-1 items-center gap-1 @max-[480px]:order-1 @max-[480px]:basis-[calc(100%-36px)]">
          <span className={cn(styles.field, "flex min-w-0 flex-1 items-center gap-1.5 px-2")}>
            <Search size={14} aria-hidden="true" />
            <input ref={inputRef} autoFocus data-slot="toolbar-input" value={value} placeholder={placeholder ?? text("Find", "查找")} aria-label={placeholder ?? text("Find", "查找")}
              className="min-w-0 flex-1"
              onChange={(event) => onChange(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") { event.preventDefault(); if (event.shiftKey) onPrevious(); else onNext(); }
                if (event.key === "Escape") { event.preventDefault(); onClose(); }
              }} />
            {has && count && <span className={cn(styles.count, "shrink-0 whitespace-nowrap")} aria-live="polite">
              {!count.total ? text("No matches", "无匹配") : count.current ? `${count.current} / ${count.total}` : text(`${count.total} matches`, `${count.total} 处`)}</span>}
          </span>
          <ToolbarButton icon={ChevronUp} label={text("Previous match", "上一个")} disabled={disabled || !has} onClick={onPrevious} keys={platformKeys("⇧↵")} />
          <ToolbarButton icon={ChevronDown} label={text("Next match", "下一个")} disabled={disabled || !has} onClick={onNext} keys="↵" />
        </div>
        {children ? (
          <div className="flex min-w-0 shrink-0 items-center gap-1 @max-[480px]:order-3 @max-[480px]:w-full">
            {children}
          </div>
        ) : null}
        <span className="shrink-0 @max-[480px]:order-2">
          <ToolbarButton icon={X} label={text("Close", "关闭")} onClick={onClose} keys="Esc" />
        </span>
      </div>
    </div>
  );
}

/** A filter field inside the toolbar (rows of a table, keys of a tree):
 *  it narrows what is shown, so it stays in view rather than in a find bar. */
export function ToolbarFilter({ value, onChange, placeholder }: { value: string; onChange: (value: string) => void; placeholder: string }) {
  return (
    <SearchInput
      value={value}
      onChange={onChange}
      placeholder={placeholder}
      aria-label={placeholder}
      className="h-(--ui-button-h-sm) w-48 min-w-28 shrink"
    />
  );
}
