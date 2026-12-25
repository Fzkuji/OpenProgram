"use client";

import { Braces, ChevronsDownUp, ChevronsUpDown, Minimize2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { PreviewToolbar, ToolbarButton, ToolbarFilter, ToolbarSeparator, ToolbarSpacer } from "./toolbar/preview-toolbar";
import { useMemo, useState } from "react";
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

function JsonNode({
  label,
  value,
  depth,
  defaultExpandedDepth,
  filter,
  path,
  canEdit,
  onCommitLeaf,
}: {
  label?: string;
  value: unknown;
  depth: number;
  defaultExpandedDepth: number;
  filter: string;
  path: JsonPathSegment[];
  canEdit: boolean;
  onCommitLeaf?: (path: JsonPathSegment[], nextValue: unknown) => void;
}) {
  const { text } = useTranslation();
  const isContainer = value !== null && typeof value === "object";
  const [expanded, setExpanded] = useState(depth < defaultExpandedDepth);
  const [editingValue, setEditingValue] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<"val" | "path" | null>(null);
  const entries = useMemo(() => {
    if (!isContainer) return [];
    return Array.isArray(value)
      ? value.map((item, idx) => [String(idx), item, idx] as const)
      : Object.entries(value as Record<string, unknown>).map(([k, v]) => [k, v, k] as const);
  }, [isContainer, value]);

  if (filter && !isContainer) {
    const hay = `${label ?? ""} ${summarizeValue(value)}`.toLowerCase();
    if (!hay.includes(filter)) return null;
  }

  const copyText = (kind: "val" | "path", payload: string) => {
    void navigator.clipboard?.writeText(payload).then(() => {
      setCopiedKey(kind);
      setTimeout(() => setCopiedKey(null), 1200);
    }).catch(() => undefined);
  };

  if (!isContainer) {
    const commitEdit = (raw: string) => {
      if (canEdit && onCommitLeaf) onCommitLeaf(path, parseJsonInput(raw));
      setEditingValue(null);
    };
    const startValue = typeof value === "string" ? value : String(value);
    return (
      <div
        className="group flex items-center gap-2 rounded-xs py-0.5 pr-2 font-mono text-fs-xs hover:bg-(--bg-hover)"
        style={{ paddingLeft: depth * 14 }}
        onDoubleClick={() => {
          if (canEdit && onCommitLeaf) setEditingValue(startValue);
        }}
      >
        {label !== undefined ? <span className="shrink-0 text-(--text-secondary)">{label}:</span> : null}
        {editingValue !== null ? (
          <Input
            autoFocus
            aria-label={text(`Edit ${formatJsonPath(path)}`, `编辑 ${formatJsonPath(path)}`)}
            value={editingValue}
            onChange={(event) => setEditingValue(event.target.value)}
            onBlur={() => commitEdit(editingValue)}
            onKeyDown={(event) => {
              if (event.key === "Enter") commitEdit(editingValue);
              if (event.key === "Escape") setEditingValue(null);
            }}
            className="h-(--ui-button-h-xs) min-w-32 flex-1 font-mono text-fs-xs"
          />
        ) : (
          <span
            className={
              typeof value === "string"
                ? "text-(--hl-string)"
                : typeof value === "number"
                  ? "text-(--hl-number)"
                  : typeof value === "boolean"
                    ? "text-(--hl-keyword)"
                    : "text-(--text-muted)"
            }
          >
            {summarizeValue(value)}
          </span>
        )}
        <span className="ml-auto inline-flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={() => copyText("val", typeof value === "string" ? value : JSON.stringify(value))}
          >
            {copiedKey === "val" ? text("Copied", "已复制") : text("Copy", "复制")}
          </Button>
          {path.length > 0 ? (
            <Button type="button" variant="ghost" size="xs" onClick={() => copyText("path", formatJsonPath(path))}>
              {copiedKey === "path" ? text("Copied", "已复制") : text("Path", "路径")}
            </Button>
          ) : null}
        </span>
      </div>
    );
  }

  const open = Boolean(filter) || expanded;

  return (
    <div>
      <div className="group flex items-center pr-2 hover:bg-(--bg-hover)">
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="flex min-w-0 flex-1 cursor-pointer items-center justify-start gap-1.5 border-0 bg-transparent py-0.5 text-left font-mono text-fs-xs text-(--text-primary)"
          style={{ paddingLeft: depth * 14 }}
        >
          <span className="w-3 shrink-0 text-(--text-muted)">{open ? "▾" : "▸"}</span>
          {label !== undefined ? <span className="text-(--text-secondary)">{label}:</span> : null}
          <span className="text-(--text-muted)">{summarizeValue(value)}</span>
        </button>
        {path.length > 0 ? (
          <Button
            type="button"
            variant="ghost"
            size="xs"
            className="opacity-0 transition-opacity group-hover:opacity-100 focus:opacity-100"
            onClick={() => copyText("path", formatJsonPath(path))}
          >
            {copiedKey === "path" ? text("Copied", "已复制") : text("Path", "路径")}
          </Button>
        ) : null}
      </div>
      {open
        ? entries.slice(0, 500).map(([childKey, childValue, seg]) => (
            <JsonNode
              key={childKey}
              label={childKey}
              value={childValue}
              depth={depth + 1}
              defaultExpandedDepth={defaultExpandedDepth}
              filter={filter}
              path={[...path, seg]}
              canEdit={canEdit}
              onCommitLeaf={onCommitLeaf}
            />
          ))
        : null}
      {open && entries.length > 500 ? (
        <div className="py-0.5 font-mono text-fs-xs text-(--text-muted)" style={{ paddingLeft: (depth + 1) * 14 }}>
          {text(`… ${entries.length - 500} more items`, `… 还有 ${entries.length - 500} 项`)}
        </div>
      ) : null}
    </div>
  );
}

/** Collapsible tree preview for JSON / JSONL (with optional Format JSON action),
 *  falling back to `fallbackCode` when YAML or invalid syntax needs plain/highlighted lines. */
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
  const [expandGen, setExpandGen] = useState(0);
  const [defaultDepth, setDefaultDepth] = useState(2);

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
  const commitLeaf = (pathSegments: JsonPathSegment[], nextValue: unknown) => {
    if (!onChange || parsed.kind !== "json") return;
    const updated = setJsonValueAtPath(parsed.value, pathSegments, nextValue);
    onChange(JSON.stringify(updated, null, 2) + "\n");
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PreviewToolbar label={text("Data controls", "数据控制")}>
        <ToolbarFilter value={filter} onChange={setFilter} placeholder={text("Filter keys or values", "筛选键或值")} />
        <ToolbarSeparator />
        <ToolbarButton icon={ChevronsUpDown} label={text("Expand all", "全部展开")} onClick={() => { setDefaultDepth(8); setExpandGen((g) => g + 1); }} />
        <ToolbarButton icon={ChevronsDownUp} label={text("Collapse all", "全部折叠")} onClick={() => { setDefaultDepth(1); setExpandGen((g) => g + 1); }} />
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
      <div className="min-h-0 flex-1 overflow-auto p-3">
        <JsonNode
          key={expandGen}
          value={parsed.value}
          depth={0}
          defaultExpandedDepth={defaultDepth}
          filter={filter.trim().toLowerCase()}
          path={[]}
          canEdit={canEditJson}
          onCommitLeaf={commitLeaf}
        />
      </div>
    </div>
  );
}

export default StructuredDataPreview;
