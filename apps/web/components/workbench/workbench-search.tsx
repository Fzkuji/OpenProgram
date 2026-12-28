"use client";

import { useMemo, useState } from "react";
import { Search, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { itemCls, MENU_NOTE, POPOVER_SURFACE } from "@/components/ui/menu/menu-styles";
import {
  isFileNode, isGroupNode, isLinkNode, isTextNode, nodeTitle, searchNodes,
  type CanvasDoc, type CanvasNode,
} from "@/lib/workbench/json-canvas";
import { cn } from "@/lib/utils";

export interface WorkbenchSearchProps {
  doc: CanvasDoc;
  text: (en: string, zh: string) => string;
  nodeKindLabel?: (node: CanvasNode) => string | undefined;
  onJump: (node: CanvasNode) => void;
  onClose: () => void;
}

function nodeSubtitle(node: CanvasNode): string {
  if (isFileNode(node)) return node.file;
  if (isLinkNode(node)) return node.url;
  if (isGroupNode(node)) return typeof node.label === "string" ? node.label : "";
  if (isTextNode(node)) {
    const lines = String(node.text ?? "").split("\n").map((l) => l.trim()).filter(Boolean);
    return lines.length > 1 ? lines[1].slice(0, 80) : "";
  }
  if (typeof node.cwd === "string" && node.cwd) return node.cwd;
  if (typeof node.sessionId === "string" && node.sessionId) return node.sessionId;
  return "";
}

function nodeBadge(node: CanvasNode, custom?: (node: CanvasNode) => string | undefined): string {
  const fromHost = custom?.(node);
  if (fromHost) return fromHost;
  if (isFileNode(node)) return node.file.endsWith("/") ? "FOLDER" : "FILE";
  if (isLinkNode(node)) return "LINK";
  if (isGroupNode(node)) return "GROUP";
  if (isTextNode(node)) return "NOTE";
  return node.type.toUpperCase();
}

export function WorkbenchSearch({ doc, text, nodeKindLabel, onJump, onClose }: WorkbenchSearchProps) {
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);

  const matches = useMemo(() => searchNodes(doc, query), [doc, query]);
  const safeIndex = matches.length > 0 ? Math.min(activeIndex, matches.length - 1) : 0;

  const select = (node: CanvasNode | undefined) => {
    if (!node) return;
    onJump(node);
  };

  return (
    <div
      className={cn(
        "absolute top-4 left-16 z-10 flex w-[min(320px,calc(100%-80px))] flex-col gap-1 rounded-xl p-1",
        POPOVER_SURFACE,
      )}
      role="search"
      aria-label={text("Search cards on the board", "搜索画布卡片")}
      data-chrome
    >
      <div className="flex items-center gap-1">
        <div className="relative flex min-w-0 flex-1 items-center">
          <Search size={14} strokeWidth={2} className="pointer-events-none absolute left-2 text-text-muted" aria-hidden="true" />
          <Input
            autoFocus
            value={query}
            aria-label={text("Find a card", "查找卡片")}
            placeholder={text("Find note, file, link, group…", "查找便签、文件、链接、分组…")}
            className="h-(--ui-button-h-sm) bg-bg-input pl-7 text-fs-sm"
            onChange={(event) => {
              setQuery(event.currentTarget.value);
              setActiveIndex(0);
            }}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.stopPropagation();
                onClose();
              } else if (event.key === "ArrowDown") {
                event.preventDefault();
                setActiveIndex((prev) => (matches.length ? (prev + 1) % matches.length : 0));
              } else if (event.key === "ArrowUp") {
                event.preventDefault();
                setActiveIndex((prev) => (matches.length ? (prev - 1 + matches.length) % matches.length : 0));
              } else if (event.key === "Enter") {
                event.preventDefault();
                select(matches[safeIndex]);
              }
            }}
          />
        </div>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={text("Close search", "关闭搜索")}
          onClick={onClose}
        >
          <X size={14} strokeWidth={2} aria-hidden="true" />
        </Button>
      </div>

      <div className="flex max-h-64 flex-col gap-0.5 overflow-y-auto">
        {matches.length === 0 ? (
          <span className={MENU_NOTE}>{text("No matching cards", "没有匹配的卡片")}</span>
        ) : (
          matches.slice(0, 40).map((node, index) => {
            const title = nodeTitle(node) || text("Untitled", "未命名");
            const subtitle = nodeSubtitle(node);
            const isActive = index === safeIndex;
            return (
              <button
                key={node.id}
                type="button"
                className={cn(itemCls(isActive), "h-auto w-full flex-col items-start gap-0.5 py-1 text-left")}
                onMouseEnter={() => setActiveIndex(index)}
                onClick={() => select(node)}
              >
                <span className="flex w-full min-w-0 items-center gap-1.5">
                  <span className="shrink-0 rounded-xs bg-bg-tertiary px-1 font-mono text-fs-2xs font-medium text-text-muted">
                    {nodeBadge(node, nodeKindLabel)}
                  </span>
                  <span className="min-w-0 flex-1 truncate text-fs-sm text-text-bright">{title}</span>
                </span>
                {subtitle && subtitle !== title && (
                  <span className="w-full truncate text-fs-xs text-text-muted">{subtitle}</span>
                )}
              </button>
            );
          })
        )}
      </div>
    </div>
  );
}
