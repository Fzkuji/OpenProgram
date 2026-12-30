"use client";

/**
 * Floating menu for ``@`` mentions in the composer: open web tabs, running
 * apps, rich context mentions (``@symbol``, ``@diff`` / ``@staged`` / ``@git``,
 * ``@agent``), and files, each group under its own heading using shared
 * ``MenuRow`` / ``MENU_PANEL`` / ``itemCls`` primitives.
 *
 * Owns nothing of its own — the parent composer drives ``items``,
 * ``selectedIndex``, ``onPick``.
 */

import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "@/lib/i18n";
import { FileTypeIcon } from "@/components/files/file-type-icon";
import { TabFavicon } from "@/components/center-tabs/strip/tab-favicon";
import { FillIcon } from "@/components/ui/fill-icon";
import { MenuRow, type MenuGlyph } from "@/components/ui/menu/menu-parts";
import { GROUP_LABEL, itemCls, MENU_NOTE, MENU_PANEL } from "@/components/ui/menu/menu-styles";
import { cn } from "@/lib/utils";
import { searchProblemText, type SearchProblem } from "@/lib/files/search-problem";
import { windowIcons } from "@/lib/desktop/embedded-window/embedded-window";

import { mentionHost, mentionKey, parseMentionMode, type AgentMention, type GitMention, type Mention, type SymbolMention } from "./mention-sources";

export type FileMatch = Mention;
export type MentionNote = "warming" | "not_git";

type MentionGroup = "tab" | "window" | "app" | "category" | "symbol" | "git" | "agent" | "file";

function kindOf(item: Mention): MentionGroup {
  return item.kind ?? "file";
}

function shortFilePath(file: string): string {
  const parts = file.split("/");
  return parts.length > 2 ? `…/${parts.slice(-2).join("/")}` : file;
}

function symbolGlyph(symbolKind: string): MenuGlyph {
  const k = symbolKind.toLowerCase();
  if (k === "class" || k === "interface" || k === "struct" || k === "trait" || k === "enum" || k === "type") {
    return "structure";
  }
  return "code-square";
}

function gitGlyph(gitKind: GitMention["gitKind"]): MenuGlyph {
  if (gitKind === "log") return "git-graph";
  if (gitKind === "ref") return "git-branch";
  return "git-pull-request";
}

function agentGlyph(item: AgentMention): MenuGlyph {
  if (item.id === "explorer") return "magnifier";
  if (item.id === "verifier") return "shield-check";
  return item.builtin ? "stars" : "user-rounded";
}

function symbolRow(item: SymbolMention): React.ReactElement {
  return (
    <MenuRow
      glyph={symbolGlyph(item.symbolKind)}
      label={item.qualname}
      tag={item.symbolKind}
      trail={`${shortFilePath(item.file)}:${item.line}`}
    />
  );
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
  /** Category-specific status note (e.g. cold index warming, non-git dir). */
  note?: MentionNote | null;
}

export function FileMenu({
  items, selectedIndex, position, onHover, onPick, loading, query, problem, note,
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
  const parsedMode = parseMentionMode(query);
  const headings: Record<MentionGroup, string> = {
    tab: text("Tabs", "标签页"),
    window: text("Windows in tabs", "标签页里的窗口"),
    app: text("Running apps", "正在运行的应用"),
    category: text("Context", "上下文"),
    symbol: text("Symbols", "代码符号"),
    git: "Git",
    agent: text("Agents", "Agent"),
    file: text("Files", "文件"),
  };

  const emptyMessage = (() => {
    if (note === "warming") return text("Indexing symbols in the background…", "正在后台建立符号索引…");
    if (note === "not_git") return text("Not a Git repository", "当前目录不是 Git 仓库");
    if (parsedMode.mode === "symbol") {
      return parsedMode.query
        ? text(`No symbol matches "${parsedMode.query}"`, `没有匹配“${parsedMode.query}”的符号`)
        : text("Type a symbol name", "输入符号名称");
    }
    if (parsedMode.mode === "git") {
      return parsedMode.query
        ? text(`No Git ref matches "${parsedMode.query}"`, `没有匹配“${parsedMode.query}”的 Git 引用`)
        : text("No Git context available", "暂无可用的 Git 上下文");
    }
    if (parsedMode.mode === "agent") {
      return parsedMode.query
        ? text(`No Agent matches "${parsedMode.query}"`, `没有匹配“${parsedMode.query}”的 Agent`)
        : text("No Agents available", "暂无可用的 Agent");
    }
    return query
      ? text(`Nothing matches "${query}"`, `没有匹配“${query}”的内容`)
      : text("Type to search files", "输入以搜索文件");
  })();

  const renderRow = (item: Mention) => {
    if (item.kind === "category") {
      return (
        <MenuRow
          glyph={item.glyph}
          label={text(item.label, item.labelZh)}
          trail={item.prefix}
        />
      );
    }
    if (item.kind === "symbol") return symbolRow(item);
    if (item.kind === "git") {
      const label = item.labelZh ? text(item.label, item.labelZh) : item.label;
      const trail = item.gitKind === "ref" ? item.description : item.token;
      return (
        <MenuRow
          glyph={gitGlyph(item.gitKind)}
          label={label}
          tag={item.gitKind === "ref" ? item.token : undefined}
          trail={trail ? <span className="inline-block max-w-[180px] truncate align-bottom">{trail}</span> : undefined}
        />
      );
    }
    if (item.kind === "agent") {
      return (
        <MenuRow
          glyph={agentGlyph(item)}
          label={item.name}
          tag={item.readOnly ? text("Read-only", "只读") : undefined}
          trail={`@agent:${item.id}`}
        />
      );
    }
    if (item.kind === "tab") {
      return (
        <MenuRow
          icon={<FillIcon><TabFavicon url={item.faviconUrl} /></FillIcon>}
          label={item.title}
          trail={<span className="inline-block max-w-[180px] truncate align-bottom">{mentionHost(item.url)}</span>}
        />
      );
    }
    if (item.kind === "window") {
      const winIcon = windowIcons.get(item.windowId);
      return (
        <MenuRow
          glyph={winIcon ? undefined : "monitor"}
          icon={winIcon ? <FillIcon><img src={winIcon} alt="" width={16} height={16} className="block" /></FillIcon> : undefined}
          label={item.title}
          trail={<span className="inline-block max-w-[180px] truncate align-bottom">{item.app}</span>}
        />
      );
    }
    if (item.kind === "app") {
      return (
        <MenuRow
          glyph={item.icon ? undefined : "monitor"}
          icon={item.icon ? <FillIcon><img src={item.icon} alt="" width={16} height={16} className="block" /></FillIcon> : undefined}
          label={item.name}
          trail={<span className="inline-block max-w-[180px] truncate align-bottom">{item.bundle_id}</span>}
        />
      );
    }
    return (
      <MenuRow
        glyph={item.is_dir ? "folder-with-files" : undefined}
        icon={!item.is_dir ? <FillIcon><FileTypeIcon name={item.path} /></FillIcon> : undefined}
        label={`${item.path}${item.is_dir ? "/" : ""}`}
      />
    );
  };

  // Headings appear whenever non-file items are shown (mixed groups or dedicated category mode).
  const grouped = items.some((other) => kindOf(other) !== "file");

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
        <div role={note ? "status" : undefined} className={MENU_NOTE}>
          {emptyMessage}
        </div>
      ) : (
        items.map((item, i) => {
          const selected = i === selectedIndex;
          const kind = kindOf(item);
          const heading = kind !== kindOf(items[i - 1] ?? item) || i === 0 ? headings[kind] : null;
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
                className={cn(itemCls(selected), "whitespace-nowrap text-fs-xs")}
              >
                {renderRow(item)}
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
