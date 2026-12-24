"use client";

import { Fragment, useEffect, useState } from "react";
import { MessageSquareText } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import type { DocumentIdentity } from "@/lib/files/document/document-types";
import { columnName, localizedMarks, sheetGrid, type OfficeBlock, type OfficeChart, type OfficePreviewPayload, type OfficeSheet } from "@/lib/documents/office-preview";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { cn } from "@/lib/utils";
import previewStyles from "./preview.module.css";

type Failure = { code: string; retry: boolean };
type Source =
  /** The file as it is on disk. */
  | { identity: DocumentIdentity; bytes?: undefined; name?: undefined }
  /** Bytes no path names: an earlier version, or a file inside an archive. */
  | { identity?: undefined; bytes: Blob; name: string };

function previewUrl({ identity, name }: Source): string {
  const query = identity === undefined ? new URLSearchParams({ path: name })
    : identity.kind === "project" ? new URLSearchParams({ project_id: identity.projectId, path: identity.path })
      : new URLSearchParams({ path: identity.path, ...(identity.sessionId ? { session_id: identity.sessionId } : {}) });
  return `/api/documents/office-preview?${query}`;
}

const NUMBER = /^-?[\d,.]+(e[+-]?\d+)?%?$/i;
const TABLE = "border-collapse text-left text-fs-xs";
const CELL = "border border-(--border-light) px-2 py-1 align-top whitespace-pre-wrap";

function Note({ children }: { children: React.ReactNode }) {
  return <p className="text-fs-xs text-(--text-muted)">{children}</p>;
}

function ChartTable({ chart }: { chart: OfficeChart }) {
  const { text } = useTranslation();
  const head = "border border-(--border-light) bg-(--bg-secondary) px-2 py-1 text-left font-normal text-(--text-muted)";
  return <div className="overflow-x-auto"><table className={TABLE}>
    <caption className="pb-1 text-left text-(--text-secondary)">{chart.title ? text(`Values of the chart “${chart.title}”`, `图表“${chart.title}”的数值`) : text("Values of a chart", "图表的数值")}</caption>
    {chart.rows.length ? <>
      <thead><tr><td className={head} />{chart.series.map((name, index) => <th key={index} scope="col" className={head}>{name || text("Series", "数据系列")}</th>)}</tr></thead>
      <tbody>{chart.rows.map(([label, ...values], index) => <tr key={index}>
        <th scope="row" className={head}>{label}</th>
        {values.map((value, at) => <td key={at} className={cn(CELL, NUMBER.test(value) && "text-right")}>{value}</td>)}
      </tr>)}</tbody>
    </> : null}
  </table></div>;
}

function Blocks({ blocks }: { blocks: OfficeBlock[] }) {
  const { text } = useTranslation();
  return <>{blocks.map((block, index) => {
    if (block.type === "table") {
      return <div key={index} className="overflow-x-auto">
        <table className={TABLE}><tbody>{block.rows.map((row, at) => <tr key={at}>
          {row.map((cell, column) => <td key={column} className={CELL}>{localizedMarks(cell, text)}</td>)}
        </tr>)}</tbody></table>
      </div>;
    }
    if (block.type === "chart") return <ChartTable key={index} chart={block.chart} />;
    if (block.type === "heading") {
      const Tag = (["h2", "h3", "h4"] as const)[Math.min(block.level ?? 1, 3) - 1]!;
      return <Tag key={index} className={cn("pt-2 font-semibold text-(--text-bright)", (block.level ?? 1) === 1 ? "text-fs-lg" : "text-fs-md")}>{block.text}</Tag>;
    }
    return <p key={index} className="flex gap-2 leading-relaxed whitespace-pre-wrap [overflow-wrap:anywhere]"
      style={block.indent ? { paddingInlineStart: `${block.indent * 1.25}rem` } : undefined}>
      {block.label ? <span className="shrink-0 text-(--text-muted)">{block.label === "-" ? "•" : block.label}</span> : null}
      <span className="min-w-0">{localizedMarks(block.text, text)}</span>
    </p>;
  })}</>;
}

function SheetTable({ sheet, formulas }: { sheet: OfficeSheet; formulas: boolean }) {
  const { text } = useTranslation();
  const { columns, rows } = sheetGrid(sheet);
  // A sheet may be a chart alone, which is described below.
  if (rows.length === 0) return sheet.charts.length ? null : <Note>{text("Empty sheet.", "空工作表。")}</Note>;
  const head = "border border-(--border-light) bg-(--bg-secondary) px-2 py-1 font-normal text-(--text-muted)";
  return <table className={TABLE}>
    <thead><tr><td className={head} />{Array.from({ length: columns }, (_, column) => <th key={column} scope="col" className={cn(head, "text-center")}>{columnName(column + 1)}</th>)}</tr></thead>
    <tbody>{rows.map((row) => row.gap
      ? <tr key={`gap-${row.number}`}><td colSpan={columns + 1} className={cn(head, "text-center")}>
        {text(`${row.gap} empty rows`, `${row.gap} 个空行`)}</td></tr>
      : <tr key={row.number}>
        <th scope="row" className={cn(head, "text-right")}>{row.number}</th>
        {row.cells.map((cell) => <td key={cell.column} colSpan={cell.columns} rowSpan={cell.rows} data-tip={cell.formula ? `=${cell.formula}` : undefined}
          className={cn(CELL, NUMBER.test(cell.text) && !(formulas && cell.formula) && "text-right", cell.columns && cell.columns > 1 && "text-center")}>
          {cell.formula && (formulas || !cell.text) ? <span className={formulas ? undefined : "text-(--text-muted)"}>={cell.formula}</span> : cell.text}
        </td>)}
      </tr>)}</tbody>
  </table>;
}

/** Read-only content of a document, workbook or presentation, without its layout: shown where ONLYOFFICE
 *  is turned off, not installed or cannot open the file, and for formats it does not take. */
export function OfficeFallbackPreview(source: Source) {
  const { text } = useTranslation();
  const url = previewUrl(source);
  const bytes = source.bytes;
  const [attempt, setAttempt] = useState(0);
  const key = `${url}#${attempt}`;
  const [result, setResult] = useState<{ key: string; bytes?: Blob; data?: OfficePreviewPayload; failure?: Failure } | null>(null);
  const [chosen, setChosen] = useState<{ url: string; index: number } | null>(null);
  const [formulas, setFormulas] = useState(false);

  useEffect(() => {
    const abort = new AbortController();
    const settle = (value: { data?: OfficePreviewPayload; failure?: Failure }) => {
      if (!abort.signal.aborted) setResult({ key, bytes, ...value });
    };
    void fetch(url, { signal: abort.signal, cache: "no-store", ...(bytes ? { method: "POST", body: bytes } : {}) }).then(async (response) => {
      if (response.ok) return settle({ data: await response.json() as OfficePreviewPayload });
      const body = await response.json().catch(() => ({})) as { code?: string };
      settle({ failure: { code: body.code ?? "", retry: response.status >= 500 } });
    }).catch(() => settle({ failure: { code: "", retry: true } }));
    return () => abort.abort();
  }, [url, bytes, key]);

  const active = result?.key === key && result.bytes === bytes ? result : null;
  if (active?.failure) {
    const reasons: Record<string, string> = {
      password: text("This file is protected by a password. Open it in the program it was made with, or save a copy without a password.",
        "此文件受密码保护。请用创建它的程序打开，或另存为不带密码的副本。"),
      needs_program: text("This file is in a format older than Office 97, or a binary workbook (.xlsb). It can be shown here when LibreOffice (free) or Microsoft Office is installed on the computer that runs OpenProgram.",
        "此文件的格式早于 Office 97，或是二进制工作簿（.xlsb）。运行 OpenProgram 的电脑上装有 LibreOffice（免费）或 Microsoft Office 时，才能在这里显示。"),
      too_large: text("This file is too large for the preview.", "此文件过大，无法预览。"),
      damaged: text("The content of this file cannot be read. It may be damaged, or not be the kind of file its name says.",
        "无法读取此文件的内容。文件可能已损坏，或与文件名所示的类型不符。"),
      unsupported: text("This file is not an Office document, although its name says so. Open it in another program, such as a browser or a text editor.",
        "此文件的名称像 Office 文档，内容却不是。请用浏览器或文本编辑器等其他程序打开。"),
      not_found: text("This file no longer exists.", "此文件已不存在。"),
    };
    return <div role="alert" className="mx-auto flex max-w-lg flex-col items-center gap-3 p-6 text-center text-fs-sm text-(--text-secondary)">
      <p>{reasons[active.failure.code] ?? text("The preview could not be loaded.", "无法加载预览。")}</p>
      {active.failure.retry ? <Button type="button" variant="elevated" size="sm" onClick={() => setAttempt((value) => value + 1)}>{text("Retry", "重试")}</Button> : null}
    </div>;
  }
  const data = active?.data;
  if (!data) return <DelayedLoading className="p-5" label={text("Loading preview", "正在加载预览")} />;
  const cut = data.truncated ? <Note>{text("Only the beginning is shown. Download the file to see all of it.", "仅显示开头部分。下载文件可查看全部内容。")}</Note> : null;

  if (data.kind === "docx") {
    return <div className="mx-auto w-full max-w-3xl space-y-3 p-5 text-fs-sm text-(--text-primary)">
      {data.blocks.length === 0 ? <Note>{text("Empty document.", "空文档。")}</Note> : <Blocks blocks={data.blocks} />}
      {data.notes.length ? <section className="space-y-1 border-t border-(--border-light) pt-3 text-fs-xs text-(--text-secondary)"
        aria-label={text("Notes and comments", "注释和批注")}>
        {data.notes.map((note, index) => <p key={index}>{localizedMarks(note, text)}</p>)}
      </section> : null}
      {cut}
    </div>;
  }

  if (data.kind === "xlsx") {
    const index = chosen?.url === url && chosen.index < data.sheets.length ? chosen.index : Math.max(0, data.sheets.findIndex((sheet) => !sheet.hidden));
    const sheet = data.sheets[index];
    const calculated = data.sheets.some((item) => item.rows.some((row) => row.cells.some((cell) => cell?.formula)));
    return <div className="flex h-full min-h-0 flex-col">
      {data.sheets.length > 1 || calculated ? <div className={previewStyles.subtoolbar}>
        {calculated ? <button type="button" className={previewStyles.subtoolbarButton} aria-pressed={formulas}
          onClick={() => setFormulas((value) => !value)}>{text("Show formulas", "显示公式")}</button> : null}
        {calculated && data.sheets.length > 1 ? <span className={previewStyles.sep} aria-hidden /> : null}
        {data.sheets.length > 1 ? <span className="inline-flex shrink-0 items-center gap-0.5" role="group" aria-label={text("Sheets", "工作表")}>
          {data.sheets.map((item, at) => <button key={item.name + at} type="button" className={previewStyles.subtoolbarButton}
            aria-pressed={at === index} onClick={() => setChosen({ url, index: at })}>
            {item.name}{item.hidden ? <span className="text-(--text-muted)">{text("(hidden)", "（隐藏）")}</span> : null}
          </button>)}
        </span> : null}
      </div> : null}
      {sheet ? <div key={index} className="min-h-0 flex-1 space-y-3 overflow-auto p-3 text-(--text-primary)">
        <SheetTable sheet={sheet} formulas={formulas} />
        {sheet.truncated ? <Note>{text("Only the first rows and columns are shown. Download the file to see all of them.", "仅显示前面的行和列。下载文件可查看全部内容。")}</Note> : null}
        {sheet.comments.length ? <ul className="space-y-1 text-fs-xs text-(--text-secondary)" aria-label={text("Comments", "批注")}>
          {sheet.comments.map((comment, at) => <li key={at} className="flex gap-2"><MessageSquareText size={14} aria-hidden className="mt-0.5 shrink-0" />
            <span><span className="text-(--text-bright)">{comment.cell}</span> {comment.text}</span></li>)}
        </ul> : null}
        {sheet.charts.map((chart, at) => typeof chart === "string" ? <p key={at} className="text-fs-xs text-(--text-secondary)">{localizedMarks(chart, text)}</p>
          : <ChartTable key={at} chart={chart} />)}
      </div> : null}
    </div>;
  }

  return <div className="mx-auto w-full max-w-3xl space-y-3 p-4 text-fs-sm text-(--text-primary)">
    {data.slides.length === 0 ? <Note>{text("This presentation has no slides.", "此演示文稿没有幻灯片。")}</Note> : data.slides.map((slide) => <Fragment key={slide.index}>
      <section className="space-y-2 rounded-md border border-(--border-light) bg-(--bg-secondary) p-4">
        <div className="flex items-center gap-2 text-fs-xs text-(--text-muted)">
          {text(`Slide ${slide.index}`, `第 ${slide.index} 页`)}{slide.hidden ? <Badge variant="secondary">{text("Hidden", "已隐藏")}</Badge> : null}
        </div>
        {slide.title ? <h4 className="text-fs-md font-semibold text-(--text-bright)">{slide.title}</h4> : null}
        <Blocks blocks={slide.blocks} />
        {slide.notes ? <p className="border-t border-(--border-light) pt-2 text-fs-xs whitespace-pre-wrap text-(--text-secondary)">
          <span className="text-(--text-muted)">{text("Speaker notes: ", "演讲者备注：")}</span>{slide.notes}</p> : null}
      </section>
    </Fragment>)}
    {cut}
  </div>;
}

export default OfficeFallbackPreview;
