"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { MessageSquareText } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import type { DocumentIdentity } from "@/lib/files/document/document-types";
import { columnName, localizedMarks, sheetGrid, type OfficeBlock, type OfficeChart, type OfficePreviewPayload, type OfficeSheet } from "@/lib/documents/office-preview";
import { blockKey, cellKey, documentChanges, type DocumentChanges } from "@/lib/documents/document-changes";
import { cellPlaces, holdingPlace, textPlaces } from "@/lib/documents/document-places";
import type { Place } from "@/lib/files/file-place";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { useEffectEvent } from "@/lib/hooks/use-effect-event";
import { cn } from "@/lib/utils";
import { PlacePicker } from "./place-picker";
import type { DocumentRequests } from "./place-request";
import placeStyles from "./document-places.module.css";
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

/** What a changed place said before; nothing for one that is new. */
function Was({ changes, at }: { changes?: DocumentChanges; at: string }) {
  const { text } = useTranslation();
  const before = changes?.before.get(at);
  if (changes?.looks.has(at)) return <span className={placeStyles.was}>{text("Its look was changed.", "格式已更改。")}</span>;
  return before?.trim() ? <span className={placeStyles.was}>{text("Before: ", "修改前：")}<del>{before}</del></span> : null;
}

/** The texts that are gone from in front of the place `at`. */
function Removed({ changes, at }: { changes?: DocumentChanges; at: string }) {
  const { text } = useTranslation();
  return changes?.removed.get(at)?.map((gone, index) => <p key={index} data-changed="" className={placeStyles.removed}>{text("Removed: ", "已删除：")}<del>{gone}</del></p>);
}

/** The class and the mark of a place that a change left different. */
const changedAt = (changes: DocumentChanges | undefined, at: string) => changes?.before.has(at) || changes?.looks.has(at) ? { "data-changed": "", className: placeStyles.changed } : undefined;

const DOCX_CHUNK_THRESHOLD = 40;
const DOCX_CHUNK_SIZE = 25;
const XLSX_CHUNK_THRESHOLD = 60;
const XLSX_CHUNK_SIZE = 50;
const PPTX_VIRTUALIZE_THRESHOLD = 8;

function renderBlock(block: OfficeBlock, index: number, list: string, changes: DocumentChanges | undefined, text: ReturnType<typeof useTranslation>["text"]) {
  const place = (value: string | undefined) => value ? { "data-pick": value } : undefined;
  const at = blockKey(list, index);
  const changed = changedAt(changes, at);
  const gone = changes?.removed.has(at) ? <Removed key={`${index}-gone`} changes={changes} at={at} /> : null;
  if (block.type === "table") {
    return [gone, <div key={index} {...changed} className={cn("overflow-x-auto", changed?.className)}>
      <table className={TABLE}><tbody>{block.rows.map((row, number) => <tr key={number}>
        {row.map((cell, column) => {
          const inTable = blockKey(list, index, number, column);
          const cellChanged = changedAt(changes, inTable);
          return <td key={column} {...place(block.places?.[number]?.[column])} {...cellChanged} className={cn(CELL, cellChanged?.className)}>
            {localizedMarks(cell, text)}<Was changes={changes} at={inTable} /></td>;
        })}
      </tr>)}</tbody></table>
    </div>];
  }
  if (block.type === "chart") return [gone, <div key={index} {...changed}><ChartTable chart={block.chart} /></div>];
  if (block.type === "heading") {
    const Tag = (["h2", "h3", "h4"] as const)[Math.min(block.level ?? 1, 3) - 1]!;
    return [gone, <Tag key={index} {...place(block.place)} {...changed} className={cn("pt-2 font-semibold text-(--text-bright)", (block.level ?? 1) === 1 ? "text-fs-lg" : "text-fs-md", changed?.className)}>
      {block.text}<Was changes={changes} at={at} /></Tag>];
  }
  return [gone, <p key={index} {...place(block.place)} {...changed} className={cn("flex gap-2 leading-relaxed whitespace-pre-wrap [overflow-wrap:anywhere]", changed?.className)}
    style={block.indent ? { paddingInlineStart: `${block.indent * 1.25}rem` } : undefined}>
    {block.label ? <span className="shrink-0 text-(--text-muted)">{block.label === "-" ? "•" : block.label}</span> : null}
    <span className="min-w-0">{localizedMarks(block.text, text)}<Was changes={changes} at={at} /></span>
  </p>];
}

function Blocks({ blocks, list, changes, chunked = false }: { blocks: OfficeBlock[]; /** The name of the blocks in the changes' keys. */ list: string; changes?: DocumentChanges; chunked?: boolean }) {
  const { text } = useTranslation();
  if (chunked && blocks.length > DOCX_CHUNK_THRESHOLD) {
    const groups: React.ReactNode[] = [];
    for (let start = 0; start < blocks.length; start += DOCX_CHUNK_SIZE) {
      const end = Math.min(blocks.length, start + DOCX_CHUNK_SIZE);
      const count = end - start;
      groups.push(
        <div key={`chunk-${start}`} className="space-y-3" style={{ contentVisibility: "auto", containIntrinsicSize: `auto ${count * 32}px` }}>
          {blocks.slice(start, end).map((block, offset) => renderBlock(block, start + offset, list, changes, text))}
        </div>,
      );
    }
    return <>{groups}<Removed changes={changes} at={`end:${list}`} /></>;
  }
  return <>{blocks.map((block, index) => renderBlock(block, index, list, changes, text))}<Removed changes={changes} at={`end:${list}`} /></>;
}

function SheetTable({ sheet, formulas, changes }: { sheet: OfficeSheet; formulas: boolean; changes?: DocumentChanges }) {
  const { text } = useTranslation();
  const { columns, rows } = sheetGrid(sheet);
  // A sheet may be a chart alone, which is described below.
  if (rows.length === 0) return sheet.charts.length ? null : <Note>{text("Empty sheet.", "空工作表。")}</Note>;
  const head = "border border-(--border-light) bg-(--bg-secondary) px-2 py-1 font-normal text-(--text-muted)";
  const renderRow = (row: (typeof rows)[number]) => row.gap
    ? <tr key={`gap-${row.number}`}><td colSpan={columns + 1} className={cn(head, "text-center")}>
      {text(`${row.gap} empty rows`, `${row.gap} 个空行`)}</td></tr>
    : [changes?.removed.has(cellKey(sheet.name, row.number, 0)) ? <tr key={`${row.number}-gone`}><td colSpan={columns + 1} className={CELL}><Removed changes={changes} at={cellKey(sheet.name, row.number, 0)} /></td></tr> : null,
    <tr key={row.number} data-row={row.number}>
      <th scope="row" className={cn(head, "text-right")}>{row.number}</th>
      {row.cells.map((cell) => {
        const at = cellKey(sheet.name, row.number, cell.column);
        const changed = changedAt(changes, at);
        return <td key={cell.column} colSpan={cell.columns} rowSpan={cell.rows} data-pick={`${row.number}:${cell.column}`} data-tip={cell.formula ? `=${cell.formula}` : undefined} {...changed}
          className={cn(CELL, NUMBER.test(cell.text) && !(formulas && cell.formula) && "text-right", cell.columns && cell.columns > 1 && "text-center", changed?.className)}>
          {cell.formula && (formulas || !cell.text) ? <span className={formulas ? undefined : "text-(--text-muted)"}>={cell.formula}</span> : cell.text}
          <Was changes={changes} at={at} />
        </td>;
      })}
    </tr>];
  const bodies: React.ReactNode[] = [];
  if (rows.length > XLSX_CHUNK_THRESHOLD) {
    for (let start = 0; start < rows.length; start += XLSX_CHUNK_SIZE) {
      const slice = rows.slice(start, start + XLSX_CHUNK_SIZE);
      bodies.push(
        <tbody key={`rows-${start}`} style={{ contentVisibility: "auto", containIntrinsicSize: `auto ${slice.length * 28}px` }}>
          {slice.map(renderRow)}
        </tbody>,
      );
    }
  } else {
    bodies.push(<tbody key="rows-0">{rows.map(renderRow)}</tbody>);
  }
  return <table className={TABLE}>
    <thead><tr><td className={head} />{Array.from({ length: columns }, (_, column) => <th key={column} scope="col" className={cn(head, "text-center")}>{columnName(column + 1)}</th>)}</tr></thead>
    {bodies}
  </table>;
}

/** Read-only content of a document, workbook or presentation, without its layout: shown where ONLYOFFICE
 *  is turned off, not installed or cannot open the file, and for formats it does not take. */
export function OfficeFallbackPreview({ place, pick, requests, asking = false, before, silentError = false, ...source }: Source & {
  /** The slide, or the sheet and row, to show first. */
  place?: Place;
  /** The paragraph to show first (`p12`, `slide3:p4`). */
  pick?: string;
  /** Lets the user pick a place and ask for a change there. */
  requests?: DocumentRequests;
  /** The user wants to ask for a change: how a place is picked is said above the content. */
  asking?: boolean;
  /** The document before a change; what differs from it is marked. */
  before?: Blob;
  /** Hide loading placeholders and error banners while rendered underneath an opening editor. */
  silentError?: boolean;
}) {
  const { text } = useTranslation();
  const url = previewUrl(source);
  const bytes = source.bytes;
  const [attempt, setAttempt] = useState(0);
  const key = `${url}#${attempt}`;
  const [result, setResult] = useState<{ key: string; bytes?: Blob; data?: OfficePreviewPayload; failure?: Failure } | null>(null);
  // A sheet chosen by hand, until a link names another place.
  const [chosen, setChosen] = useState<{ url: string; index: number; at?: Place } | null>(null);
  const shown = useRef<HTMLDivElement>(null);
  const [formulas, setFormulas] = useState(false);

  useEffect(() => {
    const abort = new AbortController();
    const settle = (value: { data?: OfficePreviewPayload; failure?: Failure }) => {
      if (!abort.signal.aborted) setResult({ key, bytes, ...value });
    };
    const requestInit: RequestInit = bytes
      ? { signal: abort.signal, cache: "no-store", method: "POST", body: bytes }
      : attempt > 0
        ? { signal: abort.signal, cache: "no-store" }
        : { signal: abort.signal };
    void fetch(url, requestInit).then(async (response) => {
      if (response.ok) return settle({ data: await response.json() as OfficePreviewPayload });
      const body = await response.json().catch(() => ({})) as { code?: string };
      settle({ failure: { code: body.code ?? "", retry: response.status >= 500 } });
    }).catch(() => settle({ failure: { code: "", retry: true } }));
    return () => abort.abort();
  }, [url, bytes, key, attempt]);

  const active = result?.key === key && result.bytes === bytes ? result : null;
  const loaded = !!active?.data;
  const [earlier, setEarlier] = useState<{ before: Blob; data: OfficePreviewPayload; /** The looks of what is shown now. */ looks?: Record<string, string> } | null>(null);
  const name = source.identity ? source.identity.path : source.name;
  useEffect(() => {
    if (!before) return;
    const abort = new AbortController();
    const read = (address: string, body?: Blob) => fetch(`${address}&looks=true`, { signal: abort.signal, cache: "no-store", ...(body ? { method: "POST", body } : {}) })
      .then(async (response) => response.ok ? await response.json() as OfficePreviewPayload : null);
    // Without the looks of what is shown now the texts are compared all the same.
    void Promise.all([read(previewUrl({ bytes: before, name }), before), read(url, bytes).catch(() => null)]).then(([data, own]) => {
      if (data && !abort.signal.aborted) setEarlier({ before, data, looks: own?.looks });
    }).catch((failure: unknown) => { if (!abort.signal.aborted) console.warn("the document before the change was not read", { name, failure }); });
    return () => abort.abort();
  }, [before, name, url, bytes]);
  const now = active?.data;
  const changes = useMemo(() => now && before && earlier?.before === before ? documentChanges(earlier.data, { ...now, looks: earlier.looks }) : undefined, [now, before, earlier]);
  const pickable = Boolean(requests) && now?.changeable !== false;
  const models = useMemo(() => !now || !pickable ? null
    : now.kind === "xlsx" ? now.sheets.map((item) => cellPlaces(item)) : [textPlaces(now)], [now, pickable]);
  /** The sheet with the first change; -1 without one. */
  const changedSheet = now?.kind === "xlsx" && changes && (changes.count || changes.looks.size) ? now.sheets.findIndex((item) => [...changes.before.keys(), ...changes.removed.keys(), ...changes.looks].some((at) => at.startsWith(`${item.name}!`) || at === `end:${item.name}`)) : -1;
  const turn = useRef(0);
  function showChange(next: number) {
    const marks = [...shown.current?.querySelectorAll<HTMLElement>("[data-changed]") ?? []];
    if (!marks.length) return;
    turn.current = (next + marks.length) % marks.length;
    marks[turn.current]!.scrollIntoView?.({ block: "center", inline: "nearest" });
  }
  const showFirst = useEffectEvent(() => showChange(0));
  useEffect(() => { if (changes?.count || changes?.looks.size) showFirst(); }, [changes]);
  useEffect(() => {
    if (!loaded || !pick) return;
    const shownPlaces = [...shown.current?.querySelectorAll<HTMLElement>("[data-pick]") ?? []];
    const id = holdingPlace(shownPlaces.map((element) => element.dataset.pick!), pick);
    shownPlaces.find((element) => element.dataset.pick === id)?.scrollIntoView?.({ block: "center" });
  }, [loaded, pick]);
  useEffect(() => {
    if (!loaded || !place || pick) return;
    const found = place.slide ? shown.current?.querySelector(`[data-slide="${place.slide}"]`)
      : place.row && place.row > 1 ? [...shown.current?.querySelectorAll<HTMLElement>("[data-row]") ?? []].find((row) => Number(row.dataset.row) >= place.row!) : null;
    found?.scrollIntoView({ block: "start" });
  }, [loaded, place, pick]);
  if (active?.failure) {
    if (silentError) return null;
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
  if (!data) return silentError ? null : <DelayedLoading className="p-5" label={text("Loading preview", "正在加载预览")} />;
  const said = changes ? <div role="status" className={previewStyles.subtoolbar}>
    <span>{changes.count === 0 && changes.looks.size ? changes.looks.size === 1 ? text("The text is the same as before; the look of 1 place was changed.", "文字与修改前相同；有 1 处的格式已更改。")
      : text(`The text is the same as before; the look of ${changes.looks.size} places was changed.`, `文字与修改前相同；有 ${changes.looks.size} 处的格式已更改。`)
      : changes.count === 0 ? text("The text is the same as before; what changed is its look or its pictures.", "文字与修改前相同；变化的是格式或图片。")
      : changes.count === 1 ? text("1 place differs from before.", "有 1 处与修改前不同。") : text(`${changes.count} places differ from before.`, `有 ${changes.count} 处与修改前不同。`)}</span>
    {changes.count + changes.looks.size > 1 ? <button type="button" className={previewStyles.subtoolbarButton} onClick={() => showChange(turn.current + 1)}>{text("Next", "下一处")}</button> : null}
  </div> : asking && requests ? <div role="status" className={previewStyles.subtoolbar}>
    <span className="truncate">{data.changeable === false
      ? text("Files of this format cannot be changed here. Save it as .docx, .xlsx or .pptx first.", "此格式的文件不能在这里修改。请先另存为 .docx、.xlsx 或 .pptx。")
      : data.kind === "xlsx" ? text("Click a cell or drag over several, then ask for a change.", "点击一个单元格，或拖动选中多个，然后请求修改。")
        : text("Click a paragraph or select words, then ask for a change. Shift+click takes all up to there.", "点击一个段落或选中文字，然后请求修改。按住 Shift 点击可选中一段。")}</span>
  </div> : null;
  const cut = data.truncated ? <Note>{text("Only the beginning is shown. Download the file to see all of it.", "仅显示开头部分。下载文件可查看全部内容。")}</Note> : null;

  if (data.kind === "docx") {
    return <div ref={shown}>{said ? <div className="sticky top-0 z-(--z-sticky)">{said}</div> : null}
    <PlacePicker model={models?.[0] ?? null} requests={requests} className="mx-auto w-full max-w-3xl space-y-3 p-5 text-fs-sm text-(--text-primary)">
      {data.blocks.length === 0 ? <Note>{text("Empty document.", "空文档。")}</Note> : <Blocks blocks={data.blocks} list="blocks" changes={changes} chunked />}
      {data.notes.length ? <section className="space-y-1 border-t border-(--border-light) pt-3 text-fs-xs text-(--text-secondary)"
        aria-label={text("Notes and comments", "注释和批注")}>
        {data.notes.map((note, index) => <p key={index} data-pick={data.note_places?.[index] || undefined} {...changedAt(changes, blockKey("notes", index))}>
          {localizedMarks(note, text)}<Was changes={changes} at={blockKey("notes", index)} /></p>)}
        <Removed changes={changes} at="end:notes" />
      </section> : null}
      {cut}
    </PlacePicker></div>;
  }

  if (data.kind === "xlsx") {
    const named = place?.sheet ? data.sheets.findIndex((sheet) => sheet.name === place.sheet) : -1;
    const index = chosen?.url === url && chosen.at === place && chosen.index < data.sheets.length ? chosen.index : named >= 0 ? named : changedSheet >= 0 ? changedSheet : Math.max(0, data.sheets.findIndex((sheet) => !sheet.hidden));
    const sheet = data.sheets[index];
    const calculated = data.sheets.some((item) => item.rows.some((row) => row.cells.some((cell) => cell?.formula)));
    return <div className="flex h-full min-h-0 flex-col">
      {said}
      {data.sheets.length > 1 || calculated ? <div className={previewStyles.subtoolbar}>
        {calculated ? <button type="button" className={previewStyles.subtoolbarButton} aria-pressed={formulas}
          onClick={() => setFormulas((value) => !value)}>{text("Show formulas", "显示公式")}</button> : null}
        {calculated && data.sheets.length > 1 ? <span className={previewStyles.sep} aria-hidden /> : null}
        {data.sheets.length > 1 ? <span className="inline-flex shrink-0 items-center gap-0.5" role="group" aria-label={text("Sheets", "工作表")}>
          {data.sheets.map((item, at) => <button key={item.name + at} type="button" className={previewStyles.subtoolbarButton}
            aria-pressed={at === index} onClick={() => setChosen({ url, index: at, at: place })}>
            {item.name}{item.hidden ? <span className="text-(--text-muted)">{text("(hidden)", "（隐藏）")}</span> : null}
          </button>)}
        </span> : null}
      </div> : null}
      {sheet ? <div key={index} ref={shown} className="min-h-0 flex-1 space-y-3 overflow-auto p-3 text-(--text-primary)">
        <PlacePicker model={models?.[index] ?? null} sheet={sheet} requests={requests}><SheetTable sheet={sheet} formulas={formulas} changes={changes} /></PlacePicker>
        <Removed changes={changes} at={`end:${sheet.name}`} />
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

  const virtualizeSlides = data.slides.length > PPTX_VIRTUALIZE_THRESHOLD;
  return <div ref={shown}>{said ? <div className="sticky top-0 z-(--z-sticky)">{said}</div> : null}
  <PlacePicker model={models?.[0] ?? null} requests={requests} className="mx-auto w-full max-w-3xl space-y-3 p-4 text-fs-sm text-(--text-primary)">
    {data.slides.length === 0 ? <Note>{text("This presentation has no slides.", "此演示文稿没有幻灯片。")}</Note> : data.slides.map((slide) => {
      const list = `slide${slide.index}`;
      const [title, notes] = [changedAt(changes, `${list}#title`), changedAt(changes, `${list}#notes`)];
      return <section key={slide.index} data-slide={slide.index} data-pick={data.changeable ? list : undefined}
        style={virtualizeSlides ? { contentVisibility: "auto", containIntrinsicSize: "auto 260px" } : undefined}
        className="space-y-2 rounded-md border border-(--border-light) bg-(--bg-secondary) p-4">
        <div className="flex items-center gap-2 text-fs-xs text-(--text-muted)">
          {text(`Slide ${slide.index}`, `第 ${slide.index} 页`)}<Removed changes={changes} at={list} />{slide.hidden ? <Badge variant="secondary">{text("Hidden", "已隐藏")}</Badge> : null}
        </div>
        {slide.title ? <h4 data-pick={slide.title_place || undefined} {...title} className={cn("text-fs-md font-semibold text-(--text-bright)", title?.className)}>{slide.title}<Was changes={changes} at={`${list}#title`} /></h4> : null}
        <Blocks blocks={slide.blocks} list={list} changes={changes} />
        {slide.notes ? <p data-pick={slide.notes_place || undefined} {...notes} className={cn("border-t border-(--border-light) pt-2 text-fs-xs whitespace-pre-wrap text-(--text-secondary)", notes?.className)}>
          <span className="text-(--text-muted)">{text("Speaker notes: ", "演讲者备注：")}</span>{slide.notes}<Was changes={changes} at={`${list}#notes`} /></p> : null}
      </section>;
    })}
    <Removed changes={changes} at="end:slides" />
    {cut}
  </PlacePicker></div>;
}

export default OfficeFallbackPreview;
