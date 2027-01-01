"use client";

import { ListTree } from "lucide-react";
import { PreviewToolbar, ToolbarButton, ToolbarSeparator, ToolbarSpacer } from "./toolbar/preview-toolbar";
import { memo, useState, type ReactNode } from "react";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { sectionKey } from "@/lib/format-utils/obsidian-document";
import { useTranslation } from "@/lib/i18n";
import previewStyles from "./preview.module.css";

export interface MarkdownHeadingItem {
  level: number;
  title: string;
  key: string;
}

/** Extract H1–H4 headings outside fenced code blocks, matching the
 *  section keys produced by the document renderer. */
export function extractMarkdownHeadings(body: string): MarkdownHeadingItem[] {
  const result: MarkdownHeadingItem[] = [];
  const used = new Set<string>();
  let inFence = false;
  for (const line of body.split(/\r?\n/)) {
    if (/^\s*(?:```|~~~)/.test(line)) {
      inFence = !inFence;
      continue;
    }
    if (inFence) continue;
    const m = /^(#{1,4})\s+(.+?)\s*#*\s*$/.exec(line);
    if (!m) continue;
    const title = m[2]
      .replace(/%%[\s\S]*?%%/g, "")
      .replace(/\[([^\]\n]+)\]\([^)\n]+\)/g, "$1")
      .replace(/[*_`~]/g, "")
      .trim();
    if (!title) continue;
    const base = sectionKey(title);
    let key = base;
    for (let suffix = 1; used.has(key); suffix++) key = `${base}-${suffix}`;
    used.add(key);
    result.push({ level: m[1].length, title, key });
  }
  return result;
}

export function estimateReadingMinutes(body: string): number {
  const cjk = (body.match(/[\u4e00-\u9fff\u3040-\u30ff]/g) ?? []).length;
  const words = (body.replace(/[\u4e00-\u9fff\u3040-\u30ff]/g, " ").match(/\S+/g) ?? []).length;
  return Math.max(1, Math.round(cjk / 350 + words / 220));
}

export const DocumentOutlineBar = memo(function DocumentOutlineBar({
  headings,
  readMinutes,
  onSelect,
  extraLeft,
  extraRight,
}: {
  headings: MarkdownHeadingItem[];
  readMinutes?: number;
  onSelect: (key: string) => void;
  extraLeft?: ReactNode;
  extraRight?: ReactNode;
}) {
  const { text } = useTranslation();
  const [outlineOpen, setOutlineOpen] = useState(false);
  const showOutline = headings.length >= 2;
  if (!showOutline && !extraLeft && !extraRight) return null;

  return (
    <div className={`${previewStyles.controls} relative z-20 flex flex-col`}>
      <PreviewToolbar label={text("Document controls", "文档控制")}>
        {extraLeft}
        {extraLeft && showOutline ? <ToolbarSeparator /> : null}
        {showOutline ? (
          <ToolbarButton icon={ListTree} label={`${text("Outline", "大纲")} (${headings.length})`} showLabel
            pressed={outlineOpen} onClick={() => setOutlineOpen((v) => !v)} />
        ) : null}
        <ToolbarSpacer />
        {readMinutes !== undefined && showOutline ? (
          <span className={previewStyles.meta}>
            {text(`~${readMinutes} min read`, `约 ${readMinutes} 分钟阅读`)}
          </span>
        ) : null}
        {extraRight}
      </PreviewToolbar>
      {showOutline ? (
        <div
          data-outline-overlay=""
          className="pointer-events-none absolute inset-x-0 top-full z-20"
          style={{ transform: "translateZ(0)", willChange: "transform", contain: "layout style" }}
        >
          <MotionDrawer open={outlineOpen}>
            <nav
              style={{ contain: "layout paint" }}
              className="pointer-events-auto max-h-52 overflow-auto border-b border-(--border-light) bg-(--bg-secondary) px-3 py-2 shadow-md"
              aria-label={text("Document outline", "文档大纲")}
            >
              <ul className="space-y-0.5">
                {headings.map((item) => (
                  <li key={item.key} style={{ paddingLeft: (item.level - 1) * 12 }}>
                    <button
                      type="button"
                      onClick={() => { onSelect(item.key); setOutlineOpen(false); }}
                      className="flex w-full cursor-pointer items-center justify-start truncate rounded-sm border-0 bg-transparent px-2 py-1 text-left text-fs-xs text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-bright"
                    >
                      {item.title}
                    </button>
                  </li>
                ))}
              </ul>
            </nav>
          </MotionDrawer>
        </div>
      ) : null}
    </div>
  );
});
