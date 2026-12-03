"use client";

import { useMemo, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { delimiterForPath, parseDelimited, serializeDelimited } from "@/lib/documents/tabular";
import previewStyles from "./preview.module.css";

type SortState = { col: number; dir: "asc" | "desc" } | null;
const PAGE_SIZE = 300;

/** Interactive CSV / TSV table preview with sort, filter, pagination,
 *  and optional inline cell editing persisted via `onChange`. */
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
  const [limit, setLimit] = useState(PAGE_SIZE);
  const [editing, setEditing] = useState<{ row: number; col: number; value: string } | null>(null);

  const header = rows[0] ?? [];
  const colCount = useMemo(
    () => rows.reduce((max, row) => Math.max(max, row.length), header.length),
    [rows, header.length],
  );
  const dataRows = useMemo(
    () => rows.slice(1).map((cells, idx) => ({ rowIndex: idx + 1, cells })),
    [rows],
  );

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

  const visible = filtered.slice(0, limit);

  const commitCell = (rowIndex: number, colIndex: number, nextValue: string, closeEdit = true) => {
    if (!onChange) return;
    const nextRows = rows.map((row) => [...row]);
    while (nextRows.length <= rowIndex) nextRows.push([]);
    while (nextRows[rowIndex].length <= colIndex) nextRows[rowIndex].push("");
    if (nextRows[rowIndex][colIndex] !== nextValue) {
      nextRows[rowIndex][colIndex] = nextValue;
      onChange(serializeDelimited(nextRows, delimiter));
    }
    if (closeEdit) setEditing(null);
  };

  const stepEdit = (rowIndex: number, colIndex: number, currentValue: string, direction: "down" | "next" | "prev") => {
    commitCell(rowIndex, colIndex, currentValue, false);
    const visPos = rowIndex === 0 ? -1 : visible.findIndex((entry) => entry.rowIndex === rowIndex);
    if (direction === "down") {
      if (rowIndex === 0 && visible.length > 0) {
        const nextEntry = visible[0];
        setEditing({ row: nextEntry.rowIndex, col: colIndex, value: nextEntry.cells[colIndex] ?? "" });
      } else if (visPos >= 0 && visPos + 1 < visible.length) {
        const nextEntry = visible[visPos + 1];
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
    if (nextVisPos >= 0 && nextVisPos < visible.length) {
      const nextEntry = visible[nextVisPos];
      setEditing({ row: nextEntry.rowIndex, col: nextCol, value: nextEntry.cells[nextCol] ?? "" });
      return;
    }
    setEditing(null);
  };

  const addRow = () => {
    if (!onChange) return;
    const nextRows = rows.length ? rows.map((row) => [...row]) : [Array.from({ length: Math.max(1, colCount) }, (_, i) => `col_${i + 1}`)];
    nextRows.push(Array.from({ length: Math.max(1, colCount) }, () => ""));
    onChange(serializeDelimited(nextRows, delimiter));
  };

  const addColumn = () => {
    if (!onChange) return;
    const nextRows = rows.length ? rows.map((row) => [...row]) : [[]];
    const nextColIndex = colCount + 1;
    nextRows[0] = [...nextRows[0]];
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
          <button type="button" onClick={addRow}>
            {text("Add row", "添加行")}
          </button>
        ) : null}
      </div>
    );
  }

  return (
    <div className="@container flex h-full min-h-0 flex-col">
      <div className={previewStyles.subtoolbar}>
        <input
          type="search"
          value={query}
          onChange={(event) => { setQuery(event.target.value); setLimit(PAGE_SIZE); }}
          placeholder={text("Filter rows…", "筛选行…")}
          aria-label={text("Filter table rows", "筛选表格行")}
          className="w-40"
        />
        <span className={previewStyles.meta}>
          {text(`${filtered.length} rows × ${colCount} cols`, `${filtered.length} 行 × ${colCount} 列`)}
        </span>
        <span className="flex-1" />
        {onChange ? (
          <span className={`${previewStyles.meta} hidden @min-[560px]:inline`}>
            {text("Double-click to edit · Tab / Enter to move", "双击单元格或表头编辑 · Tab/Enter 切换")}
          </span>
        ) : null}
        {onChange ? (
          <div className="inline-flex shrink-0 items-center gap-0.5">
            <button type="button" onClick={addRow}>
              {text("Add row", "添加行")}
            </button>
            <button type="button" onClick={addColumn}>
              {text("Add col", "添加列")}
            </button>
          </div>
        ) : null}
      </div>
      <div className="min-h-0 flex-1 overflow-auto">
        <table className="w-full border-collapse text-left font-mono text-fs-xs">
          <thead className="sticky top-0 z-10 bg-(--bg-secondary)">
            <tr>
              <th className="w-12 border-b border-r border-(--border-subtle) px-2 py-1.5 text-right font-medium text-(--text-muted)">#</th>
              {Array.from({ length: colCount }, (_, colIndex) => {
                const label = header[colIndex] ?? "";
                const activeSort = sort?.col === colIndex ? sort.dir : null;
                const isHeaderEditing = editing?.row === 0 && editing?.col === colIndex;
                return (
                  <th
                    key={colIndex}
                    onDoubleClick={() => {
                      if (onChange) setEditing({ row: 0, col: colIndex, value: label });
                    }}
                    className="border-b border-r border-(--border-subtle) px-2 py-1.5 font-medium text-(--text-primary)"
                  >
                    {isHeaderEditing ? (
                      <input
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
                        className="w-full"
                      />
                    ) : (
                      <button
                        type="button"
                        onClick={() => toggleSort(colIndex)}
                        className="flex w-full items-center justify-between gap-1 border-0 bg-transparent p-0 text-left font-medium text-(--text-primary)"
                      >
                        <span className="truncate">{label || `Col ${colIndex + 1}`}</span>
                        {activeSort ? <span>{activeSort === "asc" ? "↑" : "↓"}</span> : null}
                      </button>
                    )}
                  </th>
                );
              })}
              {onChange ? <th className="w-10 border-b border-(--border-subtle) px-1 py-1.5" /> : null}
            </tr>
          </thead>
          <tbody>
            {visible.map(({ rowIndex, cells }) => (
              <tr key={rowIndex} className="hover:bg-(--bg-hover)">
                <td className="border-b border-r border-(--border-subtle) px-2 py-1 text-right text-(--text-muted)">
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
                      className={`max-w-72 border-b border-r border-(--border-subtle) px-2 py-1 text-(--text-primary) ${numeric ? "text-right" : ""}`}
                    >
                      {isEditing ? (
                        <input
                          autoFocus
                          value={editing.value}
                          onChange={(event) => setEditing({ ...editing, value: event.target.value })}
                          onBlur={() => commitCell(rowIndex, colIndex, editing.value)}
                          onKeyDown={(event) => {
                            if (event.key === "Enter") { event.preventDefault(); stepEdit(rowIndex, colIndex, editing.value, "down"); }
                            else if (event.key === "Tab") { event.preventDefault(); stepEdit(rowIndex, colIndex, editing.value, event.shiftKey ? "prev" : "next"); }
                            else if (event.key === "Escape") setEditing(null);
                          }}
                          className="w-full"
                        />
                      ) : (
                        <span className="block truncate">{cell}</span>
                      )}
                    </td>
                  );
                })}
                {onChange ? (
                  <td className="border-b border-(--border-subtle) px-1 py-1 text-center">
                    <button
                      type="button"
                      className="opacity-45 hover:opacity-100 focus:opacity-100"
                      aria-label={text(`Delete row ${rowIndex}`, `删除第 ${rowIndex} 行`)}
                      onClick={() => deleteRow(rowIndex)}
                    >
                      ×
                    </button>
                  </td>
                ) : null}
              </tr>
            ))}
          </tbody>
        </table>
        {filtered.length > limit ? (
          <div className="flex justify-center border-t border-(--border-subtle) p-3">
            <button type="button" onClick={() => setLimit((value) => value + PAGE_SIZE)}>
              {text(`Show more (${filtered.length - limit} remaining)`, `显示更多（还剩 ${filtered.length - limit} 行）`)}
            </button>
          </div>
        ) : null}
      </div>
    </div>
  );
}

export default TabularPreview;
