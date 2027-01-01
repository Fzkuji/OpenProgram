"use client";

import { Braces, ChevronsDownUp, ChevronsUpDown, Minimize2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { PreviewToolbar, ToolbarButton, ToolbarFilter, ToolbarSeparator, ToolbarSpacer } from "./toolbar/preview-toolbar";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { translateText, useTranslation } from "@/lib/i18n";
import { fileExtension } from "@/lib/documents/file-formats";
import {
  formatJsonPath,
  parseJsonInput,
  setJsonValueAtPath,
  type JsonPathSegment,
} from "@/lib/documents/json-edit";
import previewStyles from "./preview.module.css";

type ParsedStructured =
  | { ok: true; kind: "json" | "jsonl"; value: unknown }
  | { ok: false; kind: "json" | "jsonl" | "yaml"; error?: string };

const ROW_HEIGHT = 24;
const OVERSCAN = 20;
const DEFAULT_VIEWPORT_HEIGHT = 560;
const MAX_CHILDREN_PER_NODE = 500;
const MAX_FLAT_ROWS = 100_000;

const messageOf = (failure: unknown) => failure instanceof Error ? failure.message : String(failure);

function parseStructured(source: string, ext: string): ParsedStructured {
  if (ext === "jsonl" || ext === "ndjson") {
    const items: unknown[] = [];
    const lines = source.split(/\r?\n/);
    for (let i = 0; i < lines.length; i++) {
      const trimmed = lines[i].trim();
      if (!trimmed) continue;
      try {
        items.push(JSON.parse(trimmed));
      } catch (failure) {
        return {
          ok: false,
          kind: "jsonl",
          error: translateText(`Line ${i + 1}: ${messageOf(failure)}`, `第 ${i + 1} 行：${messageOf(failure)}`),
        };
      }
    }
    return { ok: true, kind: "jsonl", value: items };
  }
  if (ext === "json") {
    try {
      return { ok: true, kind: "json", value: JSON.parse(source) };
    } catch (failure) {
      return {
        ok: false,
        kind: "json",
        error: messageOf(failure),
      };
    }
  }
  return { ok: false, kind: "yaml" };
}

function summarizeValue(value: unknown): string {
  if (value === null) return "null";
  if (Array.isArray(value)) return `Array(${value.length})`;
  if (typeof value === "object") return `Object(${Object.keys(value as Record<string, unknown>).length})`;
  if (typeof value === "string") return JSON.stringify(value);
  return String(value);
}

type FlatJsonRow =
  | {
      kind: "container";
      nodeKey: string;
      label?: string;
      value: unknown;
      depth: number;
      path: JsonPathSegment[];
      open: boolean;
    }
  | {
      kind: "leaf";
      nodeKey: string;
      label?: string;
      value: unknown;
      depth: number;
      path: JsonPathSegment[];
    }
  | {
      kind: "more";
      nodeKey: string;
      depth: number;
      remaining: number;
    };

function flattenJsonTree(
  rootValue: unknown,
  defaultExpandedDepth: number,
  overrides: ReadonlyMap<string, boolean>,
  filter: string,
): FlatJsonRow[] {
  const rows: FlatJsonRow[] = [];

  const visit = (
    value: unknown,
    depth: number,
    path: JsonPathSegment[],
    nodeKey: string,
    label?: string,
  ): void => {
    if (rows.length >= MAX_FLAT_ROWS) return;
    const isContainer = value !== null && typeof value === "object";
    if (!isContainer) {
      if (filter) {
        const hay = `${label ?? ""} ${summarizeValue(value)}`.toLowerCase();
        if (!hay.includes(filter)) return;
      }
      rows.push({ kind: "leaf", nodeKey, label, value, depth, path });
      return;
    }

    const override = overrides.get(nodeKey);
    const expanded = override !== undefined ? override : depth < defaultExpandedDepth;
    const open = Boolean(filter) || expanded;
    rows.push({ kind: "container", nodeKey, label, value, depth, path, open });
    if (!open) return;

    if (Array.isArray(value)) {
      const limit = Math.min(value.length, MAX_CHILDREN_PER_NODE);
      for (let idx = 0; idx < limit && rows.length < MAX_FLAT_ROWS; idx++) {
        visit(value[idx], depth + 1, [...path, idx], `${nodeKey}/${idx}`, String(idx));
      }
      if (value.length > MAX_CHILDREN_PER_NODE && rows.length < MAX_FLAT_ROWS) {
        rows.push({ kind: "more", nodeKey: `${nodeKey}/__more`, depth: depth + 1, remaining: value.length - MAX_CHILDREN_PER_NODE });
      }
    } else {
      const entries = Object.entries(value as Record<string, unknown>);
      const limit = Math.min(entries.length, MAX_CHILDREN_PER_NODE);
      for (let idx = 0; idx < limit && rows.length < MAX_FLAT_ROWS; idx++) {
        const [k, v] = entries[idx];
        visit(v, depth + 1, [...path, k], `${nodeKey}/${k}`, k);
      }
      if (entries.length > MAX_CHILDREN_PER_NODE && rows.length < MAX_FLAT_ROWS) {
        rows.push({ kind: "more", nodeKey: `${nodeKey}/__more`, depth: depth + 1, remaining: entries.length - MAX_CHILDREN_PER_NODE });
      }
    }
  };

  visit(rootValue, 0, [], "$");
  return rows;
}

/** Virtualized collapsible tree preview for JSON / JSONL (with optional Format
 *  JSON action), falling back to `fallback` when YAML or invalid syntax needs
 *  plain/highlighted lines. */
export function StructuredDataPreview({
  source,
  path,
  onChange,
  fallback,
}: {
  source: string;
  path: string;
  onChange?: (next: string) => void;
  fallback: React.ReactNode;
}) {
  const { text } = useTranslation();
  const ext = fileExtension(path);
  const parsed = useMemo(() => parseStructured(source, ext), [source, ext]);
  const [filter, setFilter] = useState("");
  const [defaultDepth, setDefaultDepth] = useState(2);
  const [overrides, setOverrides] = useState<Map<string, boolean>>(() => new Map());
  const [editing, setEditing] = useState<{ nodeKey: string; path: JsonPathSegment[]; value: string } | null>(null);
  const [copied, setCopied] = useState<{ nodeKey: string; kind: "val" | "path" } | null>(null);

  const scrollRef = useRef<HTMLDivElement>(null);
  const scrollRafRef = useRef<number>(0);
  const [viewport, setViewport] = useState({ scrollTop: 0, height: DEFAULT_VIEWPORT_HEIGHT });

  const normalizedFilter = filter.trim().toLowerCase();
  const flatRows = useMemo(
    () => (parsed.ok ? flattenJsonTree(parsed.value, defaultDepth, overrides, normalizedFilter) : []),
    [parsed, defaultDepth, overrides, normalizedFilter],
  );

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    if (typeof ResizeObserver === "undefined") {
      const h = el.clientHeight;
      if (h > 0) setViewport((prev) => (prev.height === h ? prev : { ...prev, height: h }));
      return;
    }
    const observer = new ResizeObserver((entries) => {
      const measured = entries[entries.length - 1]?.contentRect?.height;
      if (measured && measured > 0) {
        const h = Math.round(measured);
        setViewport((prev) => (prev.height === h ? prev : { ...prev, height: h }));
      }
    });
    observer.observe(el);
    return () => {
      observer.disconnect();
      if (scrollRafRef.current) {
        cancelAnimationFrame(scrollRafRef.current);
        scrollRafRef.current = 0;
      }
    };
  }, [parsed.ok]);

  const onScroll = useCallback(() => {
    if (scrollRafRef.current) return;
    scrollRafRef.current = requestAnimationFrame(() => {
      scrollRafRef.current = 0;
      const el = scrollRef.current;
      if (!el) return;
      const top = el.scrollTop;
      const h = el.clientHeight || DEFAULT_VIEWPORT_HEIGHT;
      setViewport((prev) => (prev.scrollTop === top && prev.height === h ? prev : { scrollTop: top, height: h }));
    });
  }, []);

  if (!parsed.ok) {
    return (
      <div className="flex h-full min-h-0 flex-col">
        {parsed.error ? (
          <div role="alert" className="border-b border-(--border-light) bg-(--bg-secondary) px-3 py-1.5 text-fs-xs">
            {text("Syntax error:", "语法错误：")} {parsed.error}
          </div>
        ) : null}
        <div className="min-h-0 flex-1 overflow-auto">{fallback}</div>
      </div>
    );
  }

  const canEditJson = Boolean(onChange && parsed.kind === "json");
  const commitLeaf = (pathSegments: JsonPathSegment[], raw: string) => {
    if (canEditJson && onChange) {
      const updated = setJsonValueAtPath(parsed.value, pathSegments, parseJsonInput(raw));
      onChange(JSON.stringify(updated, null, 2) + "\n");
    }
    setEditing(null);
  };

  const toggleNode = (nodeKey: string, currentOpen: boolean) => {
    setOverrides((prev) => {
      const next = new Map(prev);
      next.set(nodeKey, !currentOpen);
      return next;
    });
  };

  const copyText = (nodeKey: string, kind: "val" | "path", payload: string) => {
    void navigator.clipboard?.writeText(payload).then(() => {
      setCopied({ nodeKey, kind });
      setTimeout(() => setCopied((cur) => (cur?.nodeKey === nodeKey && cur.kind === kind ? null : cur)), 1200);
    }).catch(() => undefined);
  };

  const startIdx = Math.max(0, Math.floor(viewport.scrollTop / ROW_HEIGHT) - OVERSCAN);
  const endIdx = Math.min(flatRows.length, Math.ceil((viewport.scrollTop + viewport.height) / ROW_HEIGHT) + OVERSCAN);
  const visibleRows = flatRows.slice(startIdx, endIdx);
  const totalHeight = flatRows.length * ROW_HEIGHT;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PreviewToolbar label={text("Data controls", "数据控制")}>
        <ToolbarFilter
          value={filter}
          onChange={(value) => {
            setFilter(value);
            if (scrollRef.current) scrollRef.current.scrollTop = 0;
            setViewport((prev) => (prev.scrollTop === 0 ? prev : { ...prev, scrollTop: 0 }));
          }}
          placeholder={text("Filter keys or values", "筛选键或值")}
        />
        <ToolbarSeparator />
        <ToolbarButton
          icon={ChevronsUpDown}
          label={text("Expand all", "全部展开")}
          onClick={() => { setDefaultDepth(8); setOverrides(new Map()); }}
        />
        <ToolbarButton
          icon={ChevronsDownUp}
          label={text("Collapse all", "全部折叠")}
          onClick={() => { setDefaultDepth(1); setOverrides(new Map()); }}
        />
        {canEditJson ? (
          <>
            <ToolbarSeparator />
            <ToolbarButton icon={Braces} label={text("Format JSON", "格式化")} onClick={() => onChange!(JSON.stringify(parsed.value, null, 2) + "\n")} />
            <ToolbarButton icon={Minimize2} label={text("Minify", "压缩")} onClick={() => onChange!(JSON.stringify(parsed.value) + "\n")} />
          </>
        ) : null}
        <ToolbarSpacer />
        <span className={previewStyles.meta}>{summarizeValue(parsed.value)}</span>
      </PreviewToolbar>
      <div ref={scrollRef} onScroll={onScroll} className="min-h-0 flex-1 overflow-auto p-3">
        <div style={{ height: totalHeight, position: "relative" }}>
          <div style={{ transform: `translateY(${startIdx * ROW_HEIGHT}px)` }}>
            {visibleRows.map((row) => {
              if (row.kind === "more") {
                return (
                  <div
                    key={row.nodeKey}
                    style={{ height: ROW_HEIGHT, paddingLeft: row.depth * 14 }}
                    className="flex items-center font-mono text-fs-xs text-(--text-muted)"
                  >
                    {text(`… ${row.remaining} more items`, `… 还有 ${row.remaining} 项`)}
                  </div>
                );
              }
              if (row.kind === "container") {
                return (
                  <div
                    key={row.nodeKey}
                    style={{ height: ROW_HEIGHT }}
                    className="group flex items-center pr-2 hover:bg-(--bg-hover)"
                  >
                    <button
                      type="button"
                      onClick={() => toggleNode(row.nodeKey, row.open)}
                      className="flex min-w-0 flex-1 cursor-pointer items-center justify-start gap-1.5 border-0 bg-transparent py-0.5 text-left font-mono text-fs-xs text-(--text-primary)"
                      style={{ paddingLeft: row.depth * 14 }}
                    >
                      <span className="w-3 shrink-0 text-(--text-muted)">{row.open ? "▾" : "▸"}</span>
                      {row.label !== undefined ? <span className="text-(--text-secondary)">{row.label}:</span> : null}
                      <span className="text-(--text-muted)">{summarizeValue(row.value)}</span>
                    </button>
                    {row.path.length > 0 ? (
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        className="opacity-0 transition-opacity group-hover:opacity-100 focus:opacity-100"
                        onClick={() => copyText(row.nodeKey, "path", formatJsonPath(row.path))}
                      >
                        {copied?.nodeKey === row.nodeKey && copied.kind === "path" ? text("Copied", "已复制") : text("Path", "路径")}
                      </Button>
                    ) : null}
                  </div>
                );
              }
              const isEditing = editing?.nodeKey === row.nodeKey;
              const startValue = typeof row.value === "string" ? row.value : String(row.value);
              return (
                <div
                  key={row.nodeKey}
                  style={{ height: ROW_HEIGHT, paddingLeft: row.depth * 14 }}
                  className="group flex items-center gap-2 rounded-xs pr-2 font-mono text-fs-xs hover:bg-(--bg-hover)"
                  onDoubleClick={() => {
                    if (canEditJson) setEditing({ nodeKey: row.nodeKey, path: row.path, value: startValue });
                  }}
                >
                  {row.label !== undefined ? <span className="shrink-0 text-(--text-secondary)">{row.label}:</span> : null}
                  {isEditing ? (
                    <Input
                      autoFocus
                      aria-label={text(`Edit ${formatJsonPath(row.path)}`, `编辑 ${formatJsonPath(row.path)}`)}
                      value={editing.value}
                      onChange={(event) => setEditing({ ...editing, value: event.target.value })}
                      onBlur={() => commitLeaf(row.path, editing.value)}
                      onKeyDown={(event) => {
                        if (event.key === "Enter") commitLeaf(row.path, editing.value);
                        if (event.key === "Escape") setEditing(null);
                      }}
                      className="h-(--ui-button-h-xs) min-w-32 flex-1 font-mono text-fs-xs"
                    />
                  ) : (
                    <span
                      className={`truncate ${
                        typeof row.value === "string"
                          ? "text-(--hl-string)"
                          : typeof row.value === "number"
                            ? "text-(--hl-number)"
                            : typeof row.value === "boolean"
                              ? "text-(--hl-keyword)"
                              : "text-(--text-muted)"
                      }`}
                    >
                      {summarizeValue(row.value)}
                    </span>
                  )}
                  <span className="ml-auto inline-flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
                    <Button
                      type="button"
                      variant="ghost"
                      size="xs"
                      onClick={() => copyText(row.nodeKey, "val", typeof row.value === "string" ? row.value : JSON.stringify(row.value))}
                    >
                      {copied?.nodeKey === row.nodeKey && copied.kind === "val" ? text("Copied", "已复制") : text("Copy", "复制")}
                    </Button>
                    {row.path.length > 0 ? (
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        onClick={() => copyText(row.nodeKey, "path", formatJsonPath(row.path))}
                      >
                        {copied?.nodeKey === row.nodeKey && copied.kind === "path" ? text("Copied", "已复制") : text("Path", "路径")}
                      </Button>
                    ) : null}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}

export default StructuredDataPreview;
