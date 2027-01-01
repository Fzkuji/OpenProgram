"use client";

import { useCallback, useEffect, useState, type RefObject } from "react";
import type { PDFDocumentProxy } from "pdfjs-dist";
import type { EventBus, PDFViewer } from "pdfjs-dist/web/pdf_viewer.mjs";
import { useTranslation } from "@/lib/i18n";
import { newLines } from "@/lib/documents/document-changes";
import { pdfPlace, type PickedPlace } from "@/lib/documents/document-places";
import { normalizePdfCopy } from "@/lib/documents/pdf-copy";
import { canvasPanesMoving } from "@/lib/tabs/canvas/canvas-motion";
import { railsMoving } from "@/lib/tabs/canvas/rail-motion";
import { PlaceRequest, type DocumentRequests } from "./place-request";
import styles from "./document-places.module.css";
import previewStyles from "./preview.module.css";

/** A selection that has not moved for this long is the one meant. */
const SETTLED_MS = 300;

interface Selected { at: PickedPlace; range: Range }

const pageOf = (node: Node | null): HTMLElement | null => {
  const element = node instanceof Element ? node : node?.parentElement;
  return element?.closest(".textLayer") ? element.closest<HTMLElement>(".page") : null;
};

/** The words selected on the pages, with the page and where on it they begin. */
function selectedWords(host: HTMLElement, viewer: PDFViewer): Selected | null {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || !selection.rangeCount) return null;
  const range = selection.getRangeAt(0).cloneRange();
  const [first, last] = [pageOf(range.startContainer), pageOf(range.endContainer) ?? pageOf(range.startContainer)];
  const words = normalizePdfCopy(selection.toString()).trim();
  if (!first || !last || !host.contains(first) || !words) return null;
  const [page, end] = [Number(first.dataset.pageNumber), Number(last.dataset.pageNumber)];
  const view = viewer.getPageView(page - 1) as { viewport?: { convertToPdfPoint(x: number, y: number): number[] } } | undefined;
  const [start, sheet] = [[...range.getClientRects()].find((rect) => rect.width > 0) ?? range.getBoundingClientRect(), first.getBoundingClientRect()];
  const [x = 0, y = 0] = view?.viewport?.convertToPdfPoint(start.left - sheet.left - first.clientLeft, start.bottom - sheet.top - first.clientTop) ?? [];
  return { at: pdfPlace(page, end, words, x, y), range };
}

/** Asks for a change of the words selected on the pages, as the quote button of a conversation does for a reply. */
export function PdfRequests({ host, viewer, requests, asking }: {
  host: RefObject<HTMLDivElement | null>;
  /** null until the pages are laid out. */
  viewer: PDFViewer | null;
  requests: DocumentRequests;
  asking: boolean;
}) {
  const { text } = useTranslation();
  const [selected, setSelected] = useState<Selected | null>(null);
  const [writing, setWriting] = useState(false);
  useEffect(() => {
    const pages = host.current;
    if (!pages || !viewer || writing) return;
    let down = false;
    // An annotation tool selects words too, to highlight them.
    const update = () => setSelected((viewer.annotationEditorMode as unknown) as number > 0 ? null : selectedWords(pages, viewer));
    const begin = (event: PointerEvent) => { if (event.target instanceof Node && pages.contains(event.target)) { down = true; setSelected(null); } };
    const end = () => { if (down) { down = false; update(); } };
    // On a touch screen the handles of the selection move it without a pointer event.
    let settled: ReturnType<typeof setTimeout> | undefined;
    const changed = () => {
      clearTimeout(settled);
      if (down) return;
      if (window.getSelection()?.isCollapsed) setSelected(null);
      else settled = setTimeout(update, SETTLED_MS);
    };
    const key = (event: KeyboardEvent) => {
      if (down || event.key === "Tab" || railsMoving() || canvasPanesMoving()) return;
      if (window.getSelection()?.isCollapsed) {
        setSelected((prev) => (prev === null ? prev : null));
        return;
      }
      update();
    };
    document.addEventListener("pointerdown", begin, true);
    document.addEventListener("pointerup", end, true);
    document.addEventListener("pointercancel", end, true);
    document.addEventListener("selectionchange", changed);
    pages.addEventListener("keyup", key);
    return () => {
      clearTimeout(settled);
      document.removeEventListener("pointerdown", begin, true);
      document.removeEventListener("pointerup", end, true);
      document.removeEventListener("pointercancel", end, true);
      document.removeEventListener("selectionchange", changed);
      pages.removeEventListener("keyup", key);
    };
  }, [host, viewer, writing]);
  const range = selected?.range;
  const anchor = useCallback(() => range?.getBoundingClientRect() ?? null, [range]);
  const bounds = () => host.current?.getBoundingClientRect() ?? null;
  return <>
    {asking && !selected ? <div role="status" className={previewStyles.subtoolbar}>
      <span className="truncate">{text("Select the words on the page, then ask for a change.", "在页面上选中文字，然后请求修改。")}</span></div> : null}
    <PlaceRequest at={selected?.at ?? null} anchor={anchor} bounds={bounds} writing={writing} onWriting={setWriting} requests={requests}
      onDone={() => { setWriting(false); setSelected(null); window.getSelection()?.removeAllRanges(); }} />
  </>;
}

const texts = async (pdf: PDFDocumentProxy, page: number): Promise<string[]> => page > pdf.numPages ? []
  : (await (await pdf.getPage(page)).getTextContent()).items.flatMap((item) => "str" in item ? [item.str] : []);

/** Marks the texts of the pages that were not there before the change, and lists those pages. */
export function PdfChanges({ pdf, bus, host, open, before, onGo }: {
  pdf: PDFDocumentProxy; bus: EventBus; host: RefObject<HTMLDivElement | null>;
  /** Opens the bytes of another PDF. */
  open: (bytes: Uint8Array) => { promise: Promise<PDFDocumentProxy>; destroy(): Promise<void> };
  before: Blob;
  onGo: (page: number) => void;
}) {
  const { text } = useTranslation();
  const [found, setFound] = useState<{ before: Blob; pages: Map<number, Set<string>>; whole: boolean } | null>(null);
  const now = found?.before === before ? found : null;
  useEffect(() => {
    let active = true;
    let task: ReturnType<typeof open> | undefined;
    void (async () => {
      task = open(new Uint8Array(await before.arrayBuffer()));
      const earlier = await task.promise;
      const pages = new Map<number, Set<string>>();
      for (let page = 1; page <= pdf.numPages && active; page++) {
        const [old, held] = await Promise.all([texts(earlier, page), texts(pdf, page)]);
        const changed = newLines(old, held);
        // A page where words are only gone differs too.
        if (changed.size || old.join("").replace(/\s/g, "") !== held.join("").replace(/\s/g, "")) pages.set(page, new Set([...changed].map((index) => held[index]!)));
      }
      if (active) setFound({ before, pages, whole: earlier.numPages === pdf.numPages });
    })().catch((failure: unknown) => { if (active) console.warn("the PDF before the change was not compared", failure); });
    return () => { active = false; void task?.destroy().catch(() => undefined); };
  }, [pdf, before, open]);
  useEffect(() => {
    if (!now) return;
    const abort = new AbortController();
    const marked = new Set<Element>();
    const mark = (page: HTMLElement) => {
      const said = now.pages.get(Number(page.dataset.pageNumber));
      if (said?.size) for (const span of page.querySelectorAll(".textLayer span")) {
        if (!span.childElementCount && said.has(span.textContent ?? "")) { span.classList.add(styles.changed!); marked.add(span); }
      }
    };
    for (const page of host.current?.querySelectorAll<HTMLElement>(".page") ?? []) mark(page);
    bus.on("textlayerrendered", ({ source }: { source: { div: HTMLElement } }) => mark(source.div), { signal: abort.signal });
    const first = [...now.pages.keys()][0];
    if (first) onGo(first);
    return () => { abort.abort(); for (const span of marked) span.classList.remove(styles.changed!); };
  }, [now, bus, host, onGo]);
  if (!now) return null;
  const pages = [...now.pages.keys()];
  return <div role="status" className={previewStyles.subtoolbar}>
    <span className="shrink-0">{pages.length === 0 ? text("The text is the same as before; what changed is its look or its pictures.", "文字与修改前相同；变化的是格式或图片。") : text("Pages that differ from before:", "与修改前不同的页：")}</span>
    {pages.map((page) => <button key={page} type="button" className={previewStyles.subtoolbarButton} aria-label={text(`Page ${page}`, `第 ${page} 页`)} onClick={() => onGo(page)}>{page}</button>)}
  </div>;
}
