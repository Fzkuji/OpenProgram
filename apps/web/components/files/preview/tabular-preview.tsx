"use client";

import { BetweenHorizontalEnd, BetweenVerticalEnd, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { PreviewToolbar, ToolbarButton, ToolbarFilter, ToolbarSpacer } from "./toolbar/preview-toolbar";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { delimiterForPath, parseDelimited, serializeDelimited } from "@/lib/documents/tabular";
import previewStyles from "./preview.module.css";

type SortState = { col: number; dir: "asc" | "desc" } | null;

/** Fixed virtual row height (px) for deterministic 120Hz windowing across
 *  arbitrarily large CSV / TSV files. */
const ROW_HEIGHT = 28;
const OVERSCAN = 15;
const DEFAULT_VIEWPORT_HEIGHT = 560;

/** Interactive CSV / TSV table preview with fixed-height row virtualization,
 *  sort, filter, and optional inline cell editing persisted via `onChange`. */
export function TabularPreview({
  source,
  path,
  onChange,
}: {
  source: string;
  path: string;
  onChange?: (next: string) => void;
}) {
  const { text } = useTranslation();
  const delimiter = delimiterForPath(path);
  const rows = useMemo(() => parseDelimited(source, delimiter), [source, delimiter]);
  const [query, setQuery] = useState("");
  const [sort, setSort] = useState<SortState>(null);
  const [editing, setEditing] = useState<{ row: number; col: number; value: string } | null>(null);

  const scrollRef = useRef<HTMLDivElement>(null);
  const scrollRafRef = useRef<number>(0);
  const [viewport, setViewport] = useState({ scrollTop: 0, height: DEFAULT_VIEWPORT_HEIGHT });

  const header = rows[0] ?? [];
  const colCount = useMemo(
    () => rows.reduce((max, row) => Math.max(max, row.length), header.length),
    [rows, header.length],
  );
  const dataRows = useMemo(
    () => rows.slice(1).map((cells, idx) => ({ rowIndex: idx + 1, cells })),
    [rows],
  );

  // Sample header + first 64 rows once to derive stable column min-widths so
  // column widths do not jitter horizontally as virtual rows scroll in/out.
  const colMinWidths = useMemo(() => {
    const sampleCount = Math.min(rows.length, 65);
    return Array.from({ length: colCount }, (_, colIndex) => {
      let maxChars = (header[colIndex] ?? "").length;
      for (let r = 1; r < sampleCount; r++) {
        const len = (rows[r]?.[colIndex] ?? "").length;
        if (len > maxChars) maxChars = len;
      }
      return Math.max(72, Math.min(288, maxChars * 7.5 + 28));
    });
  }, [rows, header, colCount]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    let result = q
      ? dataRows.filter((entry) => entry.cells.some((cell) => cell.toLowerCase().includes(q)))
      : dataRows;
    if (sort) {
      const { col, dir } = sort;
      result = [...result].sort((a, b) => {
        const av = a.cells[col] ?? "";
        const bv = b.cells[col] ?? "";
        const an = Number(av);
        const bn = Number(bv);
        const cmp =
          av !== "" && bv !== "" && Number.isFinite(an) && Number.isFinite(bn)
            ? an - bn
            : av.localeCompare(bv);
        return dir === "asc" ? cmp : -cmp;
      });
    }
    return result;
  }, [dataRows, query, sort]);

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
  }, [rows.length]);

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

  const totalRows = filtered.length;
  const startIdx = Math.max(0, Math.floor(viewport.scrollTop / ROW_HEIGHT) - OVERSCAN);
  const endIdx = Math.min(totalRows, Math.ceil((viewport.scrollTop + viewport.height) / ROW_HEIGHT) + OVERSCAN);
  const visibleSlice = filtered.slice(startIdx, endIdx);
  const topSpacerHeight = startIdx * ROW_HEIGHT;
  const bottomSpacerHeight = Math.max(0, (totalRows - endIdx) * ROW_HEIGHT);
  const totalCols = colCount + 1 + (onChange ? 1 : 0);

  const ensureRowVisible = (visIndex: number) => {
    const el = scrollRef.current;
    if (!el || visIndex < 0) return;
    const rowTop = visIndex * ROW_HEIGHT;
    const rowBottom = rowTop + ROW_HEIGHT;
    if (rowTop < el.scrollTop) {
      el.scrollTop = rowTop;
      setViewport((prev) => ({ ...prev, scrollTop: rowTop }));
    } else if (rowBottom > el.scrollTop + (el.clientHeight || DEFAULT_VIEWPORT_HEIGHT) - ROW_HEIGHT) {
      const nextTop = Math.max(0, rowBottom - (el.clientHeight || DEFAULT_VIEWPORT_HEIGHT) + ROW_HEIGHT);
      el.scrollTop = nextTop;
      setViewport((prev) => ({ ...prev, scrollTop: nextTop }));
    }
  };

  // Shallow-copy outer array and clone only the edited row to avoid O(N*M)
  // allocations on every cell commit in large spreadsheets.
  const commitCell = (rowIndex: number, colIndex: number, nextValue: string, closeEdit = true) => {
    if (!onChange) return;
    const current = rows[rowIndex]?.[colIndex] ?? "";
    if (current !== nextValue || rowIndex >= rows.length || (rows[rowIndex]?.length ?? 0) <= colIndex) {
      const nextRows = rows.slice();
      while (nextRows.length <= rowIndex) nextRows.push([]);
      const targetRow = nextRows[rowIndex].slice();
      while (targetRow.length <= colIndex) targetRow.push("");
      if (targetRow[colIndex] !== nextValue) {
        targetRow[colIndex] = nextValue;
        nextRows[rowIndex] = targetRow;
        onChange(serializeDelimited(nextRows, delimiter));
      }
    }
    if (closeEdit) setEditing(null);
  };

  const stepEdit = (rowIndex: number, colIndex: number, currentValue: string, direction: "down" | "next" | "prev") => {
    commitCell(rowIndex, colIndex, currentValue, false);
    const visPos = rowIndex === 0 ? -1 : filtered.findIndex((entry) => entry.rowIndex === rowIndex);
    if (direction === "down") {
      if (rowIndex === 0 && filtered.length > 0) {
        const nextEntry = filtered[0];
        ensureRowVisible(0);
        setEditing({ row: nextEntry.rowIndex, col: colIndex, value: nextEntry.cells[colIndex] ?? "" });
      } else if (visPos >= 0 && visPos + 1 < filtered.length) {
        const nextEntry = filtered[visPos + 1];
        ensureRowVisible(visPos + 1);
        setEditing({ row: nextEntry.rowIndex, col: colIndex, value: nextEntry.cells[colIndex] ?? "" });
      } else {
        setEditing(null);
      }
      return;
    }
    const delta = direction === "next" ? 1 : -1;
    let nextCol = colIndex + delta;
    let nextVisPos = visPos;
    if (nextCol >= colCount) {
      nextCol = 0;
      nextVisPos = rowIndex === 0 ? 0 : visPos + 1;
    } else if (nextCol < 0) {
      nextCol = colCount - 1;
      nextVisPos = visPos - 1;
    }
    if (rowIndex === 0 && direction === "prev" && colIndex === 0) {
      setEditing(null);
      return;
    }
    if (rowIndex === 0 && direction === "next" && colIndex + 1 < colCount) {
      setEditing({ row: 0, col: colIndex + 1, value: header[colIndex + 1] ?? "" });
      return;
    }
    if (rowIndex === 0 && direction === "prev") {
      setEditing({ row: 0, col: colIndex - 1, value: header[colIndex - 1] ?? "" });
      return;
    }
    if (nextVisPos === -1 && direction === "prev") {
      setEditing({ row: 0, col: nextCol, value: header[nextCol] ?? "" });
      return;
    }
    if (nextVisPos >= 0 && nextVisPos < filtered.length) {
      const nextEntry = filtered[nextVisPos];
      ensureRowVisible(nextVisPos);
      setEditing({ row: nextEntry.rowIndex, col: nextCol, value: nextEntry.cells[nextCol] ?? "" });
      return;
    }
    setEditing(null);
  };

  const addRow = () => {
    if (!onChange) return;
    const nextRows = rows.length ? rows.slice() : [Array.from({ length: Math.max(1, colCount) }, (_, i) => `col_${i + 1}`)];
    nextRows.push(Array.from({ length: Math.max(1, colCount) }, () => ""));
    onChange(serializeDelimited(nextRows, delimiter));
  };

  const addColumn = () => {
    if (!onChange) return;
    const nextRows = rows.length ? rows.map((row) => row.slice()) : [[]];
    const nextColIndex = colCount + 1;
    while (nextRows[0].length < colCount) nextRows[0].push("");
    nextRows[0].push(`col_${nextColIndex}`);
    for (let i = 1; i < nextRows.length; i++) {
      while (nextRows[i].length < nextColIndex) nextRows[i].push("");
    }
    onChange(serializeDelimited(nextRows, delimiter));
  };

  const deleteRow = (rowIndex: number) => {
    if (!onChange || rowIndex <= 0) return;
    const nextRows = rows.filter((_, i) => i !== rowIndex);
    onChange(serializeDelimited(nextRows, delimiter));
  };

  const toggleSort = (col: number) => {
    setSort((current) => {
      if (!current || current.col !== col) return { col, dir: "asc" };
      if (current.dir === "asc") return { col, dir: "desc" };
      return null;
    });
  };

  if (rows.length === 0) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 p-6 text-fs-sm text-(--text-muted)">
        <span>{text("Empty table", "空表格")}</span>
        {onChange ? (
          <Button type="button" variant="elevated" size="sm" onClick={addRow}>
            {text("Add row", "添加行")}
          </Button>
        ) : null}
      </div>
    );
  }

  return (
    <div className="@container flex h-full min-h-0 flex-col">
      <PreviewToolbar label={text("Table controls", "表格控制")}>
        <ToolbarFilter
          value={query}
          onChange={(value) => {
            setQuery(value);
            if (scrollRef.current) scrollRef.current.scrollTop = 0;
            setViewport((prev) => (prev.scrollTop === 0 ? prev : { ...prev, scrollTop: 0 }));
          }}
          placeholder={text("Filter rows", "筛选行")}
        />
        <span className={previewStyles.meta}>
          {text(`${filtered.length} rows × ${colCount} cols`, `${filtered.length} 行 × ${colCount} 列`)}
        </span>
        <ToolbarSpacer />
        {onChange ? (
          <span className={`${previewStyles.meta} hidden @min-[560px]:inline`}>
            {text("Double-click to edit · Tab / Enter to move", "双击单元格或表头编辑 · Tab/Enter 切换")}
          </span>
        ) : null}
        {onChange ? (
          <>
            <ToolbarButton icon={BetweenHorizontalEnd} label={text("Add row", "添加行")} onClick={addRow} />
            <ToolbarButton icon={BetweenVerticalEnd} label={text("Add column", "添加列")} onClick={addColumn} />
          </>
        ) : null}
      </PreviewToolbar>
      <div ref={scrollRef} onScroll={onScroll} className="min-h-0 flex-1 overflow-auto">
        <table className="w-full border-collapse text-left font-mono text-fs-xs">
          <thead className="sticky top-0 z-10 bg-(--bg-secondary)">
            <tr>
              <th className="w-12 border-b border-r border-(--border-light) px-2 py-1.5 text-right font-medium text-(--text-muted)">#</th>
              {Array.from({ length: colCount }, (_, colIndex) => {
                const label = header[colIndex] ?? "";
                const activeSort = sort?.col === colIndex ? sort.dir : null;
                const isHeaderEditing = editing?.row === 0 && editing?.col === colIndex;
                return (
                  <th
                    key={colIndex}
                    style={{ minWidth: colMinWidths[colIndex] }}
                    onDoubleClick={() => {
                      if (onChange) setEditing({ row: 0, col: colIndex, value: label });
                    }}
                    className="border-b border-r border-(--border-light) px-2 py-1.5 font-medium text-(--text-primary)"
                  >
                    {isHeaderEditing ? (
                      <Input
                        autoFocus
                        aria-label={text(`Rename column ${colIndex + 1}`, `重命名第 ${colIndex + 1} 列`)}
                        value={editing.value}
                        onChange={(event) => setEditing({ ...editing, value: event.target.value })}
                        onBlur={() => commitCell(0, colIndex, editing.value)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter") { event.preventDefault(); stepEdit(0, colIndex, editing.value, "down"); }
                          else if (event.key === "Tab") { event.preventDefault(); stepEdit(0, colIndex, editing.value, event.shiftKey ? "prev" : "next"); }
                          else if (event.key === "Escape") setEditing(null);
                        }}
                        className="h-(--ui-button-h-xs) w-full font-mono text-fs-xs"
                      />
                    ) : (
                      <button
                        type="button"
                        onClick={() => toggleSort(colIndex)}
                        className="flex w-full cursor-pointer items-center justify-between gap-1 border-0 bg-transparent p-0 text-left font-medium text-(--text-primary)"
                      >
                        <span className="truncate">{label || text(`Col ${colIndex + 1}`, `第 ${colIndex + 1} 列`)}</span>
                        {activeSort ? <span>{activeSort === "asc" ? "↑" : "↓"}</span> : null}
                      </button>
                    )}
                  </th>
                );
              })}
              {onChange ? <th className="w-10 border-b border-(--border-light) px-1 py-1.5" /> : null}
            </tr>
          </thead>
          <tbody>
            {topSpacerHeight > 0 ? (
              <tr aria-hidden="true" data-virtual-spacer="top" style={{ height: topSpacerHeight }}>
                <td colSpan={totalCols} className="border-0 p-0" />
              </tr>
            ) : null}
            {visibleSlice.map(({ rowIndex, cells }) => (
              <tr key={rowIndex} style={{ height: ROW_HEIGHT }} className="hover:bg-(--bg-hover)">
                <td className="border-b border-r border-(--border-light) px-2 py-0.5 text-right text-(--text-muted)">
                  {rowIndex}
                </td>
                {Array.from({ length: colCount }, (_, colIndex) => {
                  const cell = cells[colIndex] ?? "";
                  const isEditing = editing?.row === rowIndex && editing?.col === colIndex;
                  const numeric = cell !== "" && Number.isFinite(Number(cell));
                  return (
                    <td
                      key={colIndex}
                      onDoubleClick={() => {
                        if (onChange) setEditing({ row: rowIndex, col: colIndex, value: cell });
                      }}
                      className={`max-w-72 border-b border-r border-(--border-light) px-2 py-0.5 text-(--text-primary) ${numeric ? "text-right" : ""}`}
                    >
                      {isEditing ? (
                        <Input
                          autoFocus
                          value={editing.value}
                          onChange={(event) => setEditing({ ...editing, value: event.target.value })}
                          onBlur={() => commitCell(rowIndex, colIndex, editing.value)}
                          onKeyDown={(event) => {
                            if (event.key === "Enter") { event.preventDefault(); stepEdit(rowIndex, colIndex, editing.value, "down"); }
                            else if (event.key === "Tab") { event.preventDefault(); stepEdit(rowIndex, colIndex, editing.value, event.shiftKey ? "prev" : "next"); }
                            else if (event.key === "Escape") setEditing(null);
                          }}
                          className="h-(--ui-button-h-xs) w-full font-mono text-fs-xs"
                        />
                      ) : (
                        <span className="block truncate">{cell}</span>
                      )}
                    </td>
                  );
                })}
                {onChange ? (
                  <td className="border-b border-(--border-light) px-1 py-0.5 text-center">
                    <button
                      type="button"
                      className="inline-flex size-(--ui-control-inline) cursor-pointer items-center justify-center rounded-sm border-0 bg-transparent text-text-muted opacity-45 transition-opacity hover:bg-(--bg-hover) hover:text-text-bright hover:opacity-100 focus-visible:opacity-100"
                      aria-label={text(`Delete row ${rowIndex}`, `删除第 ${rowIndex} 行`)}
                      onClick={() => deleteRow(rowIndex)}
                    >
                      <X size={12} aria-hidden="true" />
                    </button>
                  </td>
                ) : null}
              </tr>
            ))}
            {bottomSpacerHeight > 0 ? (
              <tr aria-hidden="true" data-virtual-spacer="bottom" style={{ height: bottomSpacerHeight }}>
                <td colSpan={totalCols} className="border-0 p-0" />
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default TabularPreview;
