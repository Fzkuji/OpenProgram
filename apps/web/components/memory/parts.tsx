"use client";

/**
 * Memory page subcomponents — tab button, tree group rows,
 * editor panel, loading skeleton, empty state, placeholder.
 */
import { useEffect, useRef } from "react";
import { ChevronRight, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { HoverTip } from "@/components/ui/tooltip";

import { SolarIcon } from "@/components/solar-icons";
import { RailBadge, RailCount, RailItem } from "@/components/ui/secondary-rail";
import { parseFrontmatter, renderMarkdown } from "./markdown/markdown";
import { markOrigins, type TopicOrigins } from "./markdown/origin-marks";
import { Badge } from "@/components/ui/badge";
import { countTextLines } from "./markdown/format";
import { DocIcon } from "./icons";
import { useTranslation } from "@/lib/i18n";
import { agoText } from "@/lib/i18n/format";
import { ClockIcon, FileTextIcon } from "@/components/animated-icons";
import { ManageEmptyState } from "@/components/ui/manage-page";
import { cn } from "@/lib/utils";
import type { EditorState, TopicPage } from "./data/types";
import type { TopicFolder } from "./markdown/format";
import styles from "./memory-page.module.css";

/** One Memory section (Topics, Timeline, …) in the rail. */
export function TabButton({ active, onClick, icon, children }: { active: boolean; onClick: () => void; icon: React.ReactNode; children: React.ReactNode }) {
  return <RailItem icon={icon} label={children} active={active} onClick={onClick} />;
}

/** The folder glyph is the disclosure state, as in the main sidebar's
    project list: the same Solar folder, in --folder-color. */
export function FolderGlyph({ open }: { open: boolean }) {
  return <SolarIcon name={open ? "folder-open" : "folder"} size={16} motionPreset="none" className="text-[var(--folder-color)]" aria-hidden="true" />;
}

export function DocGlyph() {
  return <SolarIcon name="file-text" size={16} motionPreset="none" className="text-text-muted" aria-hidden="true" />;
}

/** One folder of the Topic tree and, while it is open, everything in it.
    The folder row only opens and closes; every file is listed by its own
    title, at its own depth. */
export function TopicTreeFolder({ folder, depth, expanded, onToggle, selected, onSelect, forceOpen }: {
  folder: TopicFolder;
  depth: number;
  expanded: Set<string>;
  onToggle: (path: string) => void;
  selected: TopicPage | null;
  forceOpen?: boolean;
  onSelect: (p: TopicPage) => void;
}) {
  const { text } = useTranslation();
  const isRoot = !folder.path;
  const isExpanded = isRoot || expanded.has(folder.path) || Boolean(forceOpen);
  const inner = isRoot ? depth : depth + 1;
  const children = (
    <div className="flex flex-col gap-px">
      {folder.folders.map((child) => (
        <TopicTreeFolder
          key={child.path}
          folder={child}
          depth={inner}
          expanded={expanded}
          onToggle={onToggle}
          selected={selected}
          onSelect={onSelect}
          forceOpen={forceOpen}
        />
      ))}
      {folder.pages.map((page) => (
        <RailItem
          key={page.path}
          depth={inner}
          icon={<DocGlyph />}
          label={page.title || page.path.split("/").pop()}
          // Inside its own type's folder the badge would only repeat the folder name.
          badge={page.type && page.type !== folder.name ? <RailBadge>{page.type}</RailBadge> : undefined}
          trailing={<RailCount>{agoText(text, page.mtime)}</RailCount>}
          active={selected?.path === page.path}
          onClick={() => onSelect(page)}
        />
      ))}
    </div>
  );
  if (isRoot) return children;
  return (
    <>
      <RailItem
        icon={<FolderGlyph open={isExpanded} />}
        label={folder.name}
        depth={depth}
        trailing={(
          <>
            <RailCount>{folder.count}</RailCount>
            <ChevronRight
              size={12}
              aria-hidden="true"
              className={cn("text-text-muted op-disclosure-chev", isExpanded && "rotate-90")}
            />
          </>
        )}
        aria-expanded={isExpanded}
        onClick={() => onToggle(folder.path)}
      />
      <MotionDrawer open={isExpanded}>{children}</MotionDrawer>
    </>
  );
}

export function EditorPanel({ title, badge, meta, leading, scrollToBlockId, state, onChange, onViewMode, onDelete, onPreviewClick, tools, notices, detail, loading, onKeyDown, readOnly, origins }: {
  title: string;
  badge?: React.ReactNode;
  leading?: React.ReactNode;
  scrollToBlockId?: string | null;
  /** Where the file and its paragraphs came from; marks the preview. */
  origins?: TopicOrigins | null;
  meta: string[];
  state: EditorState;
  onChange: (c: string) => void;
  tools?: React.ReactNode;
  notices?: React.ReactNode;
  detail?: React.ReactNode;
  loading?: boolean;
  readOnly?: boolean;
  onKeyDown?: React.KeyboardEventHandler<HTMLTextAreaElement>;
  onViewMode: (m: EditorState["viewMode"]) => void;
  onDelete?: () => void | Promise<void>;
  onPreviewClick?: (e: React.MouseEvent) => void;
}) {
  const { text } = useTranslation();
  const previewContainerRef = useRef<HTMLDivElement>(null);
  const { frontmatter, body } = parseFrontmatter(state.content);
  const lines = countTextLines(state.content);
  const words = state.content.trim() ? state.content.trim().split(/\s+/).length : 0;
  const previewHtml = state.viewMode === "preview"
    ? markOrigins(renderMarkdown(body), origins, text("Added by you", "你添加的"))
    : "";

  useEffect(() => {
    if (!scrollToBlockId || loading || state.viewMode !== "preview") return;
    const container = previewContainerRef.current;
    if (!container) return;
    const target = Array.from(container.querySelectorAll<HTMLElement>("[id]")).find(
      (el) => el.id === scrollToBlockId,
    );
    if (target && typeof target.scrollIntoView === "function") {
      target.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [scrollToBlockId, loading, state.viewMode, previewHtml]);

  return (
    <div className={styles.editor}>
      <div className={styles.editorHeader}>
        <div className={styles.editorHeaderLeft}>
          {leading}
          <DocIcon className={styles.fileIcon} size={14} />
          <div className="min-w-0 flex flex-1 flex-col gap-[5px]">
            <div className="min-w-0 flex items-center gap-[8px]">
              <HoverTip label={title}>
                <span className={styles.editorTitle}>{title}</span>
              </HoverTip>
              {badge}
              {origins?.origin === "outside" && (
                <Badge variant="secondary" data-origin="outside">
                  {text("Written outside OpenProgram · read only to memory", "OpenProgram 之外写的 · 记忆只读不改")}
                </Badge>
              )}
            </div>
            {meta.length > 0 && (
              <div className={styles.editorHeaderMeta}>
                {meta.map((m, i) => (
                  <span key={i} className={i === 0 ? "min-w-0 truncate" : "shrink-0"}>{m}</span>
                ))}
              </div>
            )}
          </div>
        </div>
        <div className={styles.editorActions}>
          <ToggleGroup type="single" variant="segmented" size="sm"
            value={state.viewMode === "history" ? "" : state.viewMode}
            onValueChange={(value: string) => { if (value) onViewMode(value as EditorState["viewMode"]); }}>
            <ToggleGroupItem value="edit">{text("Edit", "编辑")}</ToggleGroupItem>
            <ToggleGroupItem value="preview">{text("Preview", "预览")}</ToggleGroupItem>
          </ToggleGroup>
          {tools}
          {onDelete && (
            <HoverTip label={text("Delete topic", "删除主题")}>
              <Button type="button" variant="ghost" size="icon-sm" className="text-destructive" onClick={onDelete}
                aria-label={text("Delete topic", "删除主题")}
              >
                <Trash2 size={14} aria-hidden="true" />
              </Button>
            </HoverTip>
          )}
        </div>
      </div>
      {notices}
      {loading ? (
        <div className="flex min-h-0 flex-1 flex-col p-6">
          <DelayedLoading loading rows={5} />
        </div>
      ) : detail || (state.viewMode === "edit" ? (
        <textarea
          className={styles.textarea}
          aria-label={text("Memory source", "记忆源文本")}
          value={state.content}
          onChange={(e) => onChange(e.target.value)}
          spellCheck={false}
          readOnly={readOnly}
          onKeyDown={onKeyDown}
          placeholder={text("Empty...", "空内容...")}
        />
      ) : (
        <div ref={previewContainerRef} className="flex-1 overflow-y-auto min-h-0" onClick={onPreviewClick}>
          {Object.keys(frontmatter).length > 0 && (
            <div className={styles.frontmatter}>
              {Object.entries(frontmatter).map(([k, v]) => (
                <div key={k} className="contents">
                  <span className={styles.fmKey}>{k}</span>
                  <span className={styles.fmVal}>{v}</span>
                </div>
              ))}
            </div>
          )}
          {body ? (
            <div className={styles.markdown} dangerouslySetInnerHTML={{ __html: previewHtml }} />
          ) : (
            <div className={styles.previewEmpty}>{text("Nothing to preview", "没有可预览内容")}</div>
          )}
        </div>
      ))}
      {!loading && (
        <div className={styles.editorFooter}>
          <span>{localeTextCount(lines, text("line", "行"), text("lines", "行"))}</span>
          <span>{localeTextCount(words, text("word", "词"), text("words", "词"))}</span>
          <span>{localeTextCount(state.content.length, text("char", "字符"), text("chars", "字符"))}</span>
        </div>
      )}
    </div>
  );
}

function localeTextCount(count: number, singular: string, plural: string): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

function emptyIcon(icon: "doc" | "clock") {
  return icon === "doc" ? <FileTextIcon size={20} /> : <ClockIcon size={20} />;
}

export function EmptyState({ icon, text, sub }: { icon: "doc" | "clock"; text: string; sub: string }) {
  return <ManageEmptyState compact icon={emptyIcon(icon)} title={text} description={sub} />;
}

export function Placeholder({ icon, text }: { icon: "doc" | "clock"; text: string }) {
  return <ManageEmptyState icon={emptyIcon(icon)} title={text} />;
}
