"use client";

import { useMemo, useState } from "react";
import { useTranslation } from "@/lib/i18n";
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
          error: `Line ${i + 1}: ${failure instanceof Error ? failure.message : String(failure)}`,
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
        error: failure instanceof Error ? failure.message : String(failure),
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
          <input
            autoFocus
            aria-label={text(`Edit ${formatJsonPath(path)}`, `编辑 ${formatJsonPath(path)}`)}
            value={editingValue}
            onChange={(event) => setEditingValue(event.target.value)}
            onBlur={() => commitEdit(editingValue)}
            onKeyDown={(event) => {
              if (event.key === "Enter") commitEdit(editingValue);
              if (event.key === "Escape") setEditingValue(null);
            }}
            className="min-w-32 flex-1"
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
          <button
            type="button"
            onClick={() => copyText("val", typeof value === "string" ? value : JSON.stringify(value))}
          >
            {copiedKey === "val" ? text("Copied", "已复制") : text("Copy", "复制")}
          </button>
          {path.length > 0 ? (
            <button type="button" onClick={() => copyText("path", formatJsonPath(path))}>
              {copiedKey === "path" ? text("Copied", "已复制") : text("Path", "路径")}
            </button>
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
          className="flex min-w-0 flex-1 items-center gap-1.5 border-0 bg-transparent py-0.5 text-left font-mono text-fs-xs text-(--text-primary)"
          style={{ paddingLeft: depth * 14 }}
        >
          <span className="w-3 shrink-0 text-(--text-muted)">{open ? "▾" : "▸"}</span>
          {label !== undefined ? <span className="text-(--text-secondary)">{label}:</span> : null}
          <span className="text-(--text-muted)">{summarizeValue(value)}</span>
        </button>
        {path.length > 0 ? (
          <button
            type="button"
            className="opacity-0 transition-opacity group-hover:opacity-100 focus:opacity-100"
            onClick={() => copyText("path", formatJsonPath(path))}
          >
            {copiedKey === "path" ? text("Copied", "已复制") : text("Path", "路径")}
          </button>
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
          … {entries.length - 500} more items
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
          <div role="alert" className="border-b border-(--border-subtle) bg-(--bg-secondary) px-3 py-1.5 text-fs-xs">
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
      <div className={previewStyles.subtoolbar}>
        <input
          type="search"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
          placeholder={text("Filter keys or values…", "筛选键或值…")}
          aria-label={text("Filter JSON tree", "筛选 JSON 树")}
          className="w-40"
        />
        <span className={previewStyles.sep} aria-hidden="true" />
        <div className="inline-flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            onClick={() => { setDefaultDepth(8); setExpandGen((g) => g + 1); }}
          >
            {text("Expand all", "全部展开")}
          </button>
          <button
            type="button"
            onClick={() => { setDefaultDepth(1); setExpandGen((g) => g + 1); }}
          >
            {text("Collapse all", "全部折叠")}
          </button>
        </div>
        {canEditJson ? (
          <>
            <span className={previewStyles.sep} aria-hidden="true" />
            <div className="inline-flex shrink-0 items-center gap-0.5">
              <button
                type="button"
                onClick={() => onChange!(JSON.stringify(parsed.value, null, 2) + "\n")}
              >
                {text("Format JSON", "格式化")}
              </button>
              <button
                type="button"
                onClick={() => onChange!(JSON.stringify(parsed.value) + "\n")}
              >
                {text("Minify", "压缩")}
              </button>
            </div>
          </>
        ) : null}
        <span className="flex-1" />
        <span className={previewStyles.meta}>{summarizeValue(parsed.value)}</span>
      </div>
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
