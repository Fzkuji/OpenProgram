"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { PDFDocumentProxy } from "pdfjs-dist";
import { fileName } from "@/lib/files/prose-file-paths";
import type { PDFViewer, EventBus, PDFLinkService } from "pdfjs-dist/web/pdf_viewer.mjs";
import type { DocumentController } from "@/lib/files/document/document-controller";
import { useTranslation } from "@/lib/i18n";
import { useEffectEvent } from "@/lib/hooks/use-effect-event";
import { readPreviewBytes } from "@/lib/documents/read-preview-bytes";
import { normalizePdfCopy } from "@/lib/documents/pdf-copy";
import { bindPdfEditor } from "@/lib/documents/pdf-editor";
import { PdfChanges, PdfRequests } from "./pdf-requests";
import type { DocumentRequests } from "./place-request";
import styles from "./pdf-preview.module.css";
import { cn } from "@/lib/utils";
import { Contrast, Download, GalleryVertical, Highlighter, ListTree, ImagePlus, MousePointer2, PanelLeft, PenLine, Redo2, Save, Type, Undo2, WrapText } from "lucide-react";
import { FindBar, MoreMenu, type MoreItem, PageStepper, PreviewToolbar, SearchToggle, ToolbarButton, ToolbarChoice, ToolbarSeparator, ToolbarSpacer, ZoomMenu, useToolbarFits } from "./toolbar/preview-toolbar";
import { platformKeys } from "@/lib/shortcut-keys";

const ROOT = "/document-assets/pdfjs/";
const MAX_PDF_BLOB_BYTES = 64 * 1024 * 1024;
const PDF_RANGE_CHUNK_BYTES = 65_536;
const PDF_MAX_CANVAS_PIXELS = 6_291_456;
/** Debounce delay (ms) after rapid zoom steps before committing one crisp
 *  PDF.js re-rasterize; intermediate steps animate on the GPU via transform
 *  at uncapped native refresh rate. */
const PDF_ZOOM_SETTLE_MS = 120;
/** Idle window (ms) after active wheel scrolling before draining newly entered
 *  pages' secondary DOM layers (.textLayer / annotationLayer / a11y sort). */
const PDF_SCROLL_IDLE_MS = 110;

interface PdfViewportElement extends HTMLDivElement {
  __opIsScrolling?: () => boolean;
  __opWhenScrollIdle?: (callback: () => void) => void;
  __opFlushScrollIdle?: () => void;
}

type PdfCoreModule = typeof import("pdfjs-dist");
type PdfViewerModule = typeof import("pdfjs-dist/web/pdf_viewer.mjs");
type PdfLibraries = readonly [PdfCoreModule, PdfViewerModule];

let pdfLibrariesPromise: Promise<PdfLibraries> | null = null;

function ensurePdfModulePreloads(): void {
  if (typeof document === "undefined" || !document.head) return;
  for (const name of ["pdf.mjs", "pdf_viewer.mjs"] as const) {
    const href = ROOT + name;
    if (document.head.querySelector(`link[rel="modulepreload"][href="${href}"]`)) continue;
    const link = document.createElement("link");
    link.rel = "modulepreload";
    link.href = href;
    document.head.appendChild(link);
  }
}

/** Preload `pdf.mjs` and `pdf_viewer.mjs` in parallel over the network via
 *  `<link rel="modulepreload">`, then evaluate `pdf.mjs` before `pdf_viewer.mjs`
 *  (which destructures `globalThis.pdfjsLib` at module evaluation time) and
 *  cache the resolved pair for the app lifetime. */
function loadPdfLibraries(): Promise<PdfLibraries> {
  if (pdfLibrariesPromise) return pdfLibrariesPromise;
  ensurePdfModulePreloads();
  const coreUrl = ROOT + "pdf.mjs";
  const viewerUrl = ROOT + "pdf_viewer.mjs";
  const pending = (async () => {
    const core = await import(/* webpackIgnore: true */ coreUrl) as PdfCoreModule;
    core.GlobalWorkerOptions.workerSrc = ROOT + "pdf.worker.mjs";
    const library = await import(/* webpackIgnore: true */ viewerUrl) as PdfViewerModule;
    return [core, library] as const;
  })().catch((error) => {
    if (pdfLibrariesPromise === pending) pdfLibrariesPromise = null;
    throw error;
  });
  pdfLibrariesPromise = pending;
  return pending;
}

/** Insert the scoped `pdf_viewer.css` stylesheet into `document.head` once globally
 *  instead of duplicating `<link>` nodes inside every mounted PDF tab. */
export function ensurePdfViewerCss(): void {
  if (typeof document === "undefined" || !document.head) return;
  if (document.head.querySelector('link[data-pdf-viewer-css="true"]')) return;
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = ROOT + "pdf_viewer.css";
  link.setAttribute("data-pdf-viewer-css", "true");
  document.head.appendChild(link);
}

/** Preload PDF.js modules and stylesheet before bytes finish arriving. */
export function prefetchPdfLibraries(): void {
  ensurePdfViewerCss();
  void loadPdfLibraries().catch(() => undefined);
}

function isStreamableHttpUrl(url: string): boolean {
  return /^(?:https?:\/\/|\/(?!\/))/.test(url);
}

async function blobToUint8Array(blob: Blob): Promise<Uint8Array> {
  if (blob.size > MAX_PDF_BLOB_BYTES) throw new Error("PREVIEW_RESOURCE_LIMIT");
  return new Uint8Array(await blob.arrayBuffer());
}

type Outline = Awaited<ReturnType<PDFDocumentProxy["getOutline"]>>;
type Runtime = { pdf: PDFDocumentProxy; viewer: PDFViewer; bus: EventBus; links: PDFLinkService; open: (bytes: Uint8Array) => ReturnType<typeof import("pdfjs-dist")["getDocument"]> };
type ObserveThumbnail = (element: Element, onVisible: () => void) => () => void;

export default function PdfPreview({ sourceUrl, bytes, path, controller, saveStatus, hideDownload = false, page: askedPage, pageSequence, requests, asking = false, before }: { sourceUrl: string;
  /** In-memory document bytes from DocumentWindow, avoiding a `fetch(blob:)` double-copy. */
  bytes?: Blob;
  path: string; controller?: DocumentController; saveStatus?: string; hideDownload?: boolean;
  /** The page to show, asked for again when `pageSequence` changes. */
  page?: number; pageSequence?: number;
  /** What is selected on the pages can be asked to change; `asking` says how. */
  requests?: DocumentRequests; asking?: boolean;
  /** The PDF before a change: what differs is marked. */
  before?: Blob }) {
  const { text } = useTranslation();
  const message = useEffectEvent(text);
  const host = useRef<PdfViewportElement>(null);
  const pages = useRef<HTMLDivElement>(null);
  const sidebarRef = useRef<HTMLElement>(null);
  const runtime = useRef<Runtime | null>(null);
  const pendingZoom = useRef<string | null>(null);
  const zoomRaf = useRef<number | null>(null);
  const zoomSessionRef = useRef<{
    baseScale: number;
    targetScale: number;
    anchorY: number;
    pendingValue: string;
    timer: ReturnType<typeof setTimeout> | null;
  } | null>(null);
  const [ready, setReady] = useState(false);
  // The same as `runtime`, once the pages are laid out.
  const [reader, setReader] = useState<Runtime | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  const [total, setTotal] = useState(0);
  const [scale, setScale] = useState(100);
  const [sidebar, setSidebar] = useState(false);
  const [sidebarMode, setSidebarMode] = useState<"pages" | "outline">("pages");
  const [outline, setOutline] = useState<Outline | null>(null);
  const [query, setQuery] = useState("");
  const activeSearch = useRef(false);
  const [matches, setMatches] = useState({ current: 0, total: 0 });
  const [cleanCopy, setCleanCopy] = useState(true);
  const cleanCopyRef = useRef(cleanCopy); cleanCopyRef.current = cleanCopy;
  const [mode, setMode] = useState(0);
  const modeRef = useRef(mode);
  const [inverted, setInverted] = useState(false);
  const [findOpen, setFindOpen] = useState(false);
  const findOpenRef = useRef(findOpen);
  /** The query the last search ran for: its match count shows while the field still holds it. */
  const [searchedFor, setSearchedFor] = useState("");

  const clearGpuZoomPreview = useCallback(() => {
    const pagesEl = pages.current;
    if (!pagesEl) return;
    if (pagesEl.style.transform) pagesEl.style.transform = "";
    if (pagesEl.style.transformOrigin) pagesEl.style.transformOrigin = "";
    if (pagesEl.style.willChange) pagesEl.style.willChange = "";
  }, []);

  const cancelZoomSession = useCallback(() => {
    const session = zoomSessionRef.current;
    if (session?.timer !== null && session?.timer !== undefined) {
      clearTimeout(session.timer);
    }
    zoomSessionRef.current = null;
    if (zoomRaf.current !== null) {
      cancelAnimationFrame(zoomRaf.current);
      zoomRaf.current = null;
    }
    pendingZoom.current = null;
    clearGpuZoomPreview();
  }, [clearGpuZoomPreview]);

  const applyZoom = useCallback((value: string) => {
    if (!runtime.current) return;
    const numericTarget = Number(value);
    const pagesEl = pages.current;
    // Numeric scale transitions (buttons, menu percentages, Ctrl/Meta+wheel)
    // preview immediately on the GPU via transform: scale() and commit ONE crisp
    // PDF.js re-rasterization after rapid steps settle.
    if (Number.isFinite(numericTarget) && numericTarget > 0 && pagesEl) {
      const existing = zoomSessionRef.current;
      const viewerScale = runtime.current.viewer.currentScale;
      const baseScale = existing?.baseScale
        ?? (typeof viewerScale === "number" && Number.isFinite(viewerScale) && viewerScale > 0 ? viewerScale : 1);
      const anchorY = existing?.anchorY ?? (host.current?.scrollTop ?? 0);
      if (existing?.timer !== null && existing?.timer !== undefined) {
        clearTimeout(existing.timer);
      }
      if (zoomRaf.current !== null) {
        cancelAnimationFrame(zoomRaf.current);
        zoomRaf.current = null;
      }
      pendingZoom.current = null;

      const ratio = numericTarget / baseScale;
      if (Math.abs(ratio - 1) < 1e-4) {
        clearGpuZoomPreview();
      } else {
        pagesEl.style.transformOrigin = anchorY > 0 ? `50% ${anchorY}px` : "top center";
        pagesEl.style.transform = `scale(${ratio})`;
        pagesEl.style.willChange = "transform";
      }
      setScale(Math.round(numericTarget * 100));

      const timer = setTimeout(() => {
        const active = zoomSessionRef.current;
        if (!active) return;
        const commitValue = active.pendingValue;
        zoomSessionRef.current = null;
        clearGpuZoomPreview();
        if (runtime.current) {
          runtime.current.viewer.currentScaleValue = commitValue;
        }
      }, PDF_ZOOM_SETTLE_MS);
      zoomSessionRef.current = { baseScale, targetScale: numericTarget, anchorY, pendingValue: value, timer };
      return;
    }

    // Symbolic presets ("page-width", "page-fit") commit cleanly on the next frame.
    cancelZoomSession();
    pendingZoom.current = value;
    zoomRaf.current = requestAnimationFrame(() => {
      zoomRaf.current = null;
      const next = pendingZoom.current;
      pendingZoom.current = null;
      if (next && runtime.current) runtime.current.viewer.currentScaleValue = next;
    });
  }, [cancelZoomSession, clearGpuZoomPreview]);

  // Track active 120Hz wheel scrolling on the PDF viewport so newly entering
  // pages defer heavy secondary DOM layers (.textLayer / annotationLayer /
  // a11y sort) until scroll pauses (~90ms) or pointer/Find/annotation input.
  useEffect(() => {
    const container = host.current;
    if (!container) return;
    let scrolling = false;
    let idleTimer: ReturnType<typeof setTimeout> | null = null;
    let drainRaf: number | null = null;
    let drainIdle: number | null = null;
    const deferred: Array<() => void> = [];

    const cancelScheduledDrain = () => {
      if (drainRaf !== null) { cancelAnimationFrame(drainRaf); drainRaf = null; }
      if (drainIdle !== null && typeof cancelIdleCallback === "function") {
        cancelIdleCallback(drainIdle);
        drainIdle = null;
      }
    };

    const scheduleNextDrain = () => {
      if (scrolling || deferred.length === 0 || drainRaf !== null || drainIdle !== null) return;
      if (typeof requestIdleCallback === "function") {
        drainIdle = requestIdleCallback(() => {
          drainIdle = null;
          drainNext();
        }, { timeout: 220 });
      } else {
        drainRaf = requestAnimationFrame(drainNext);
      }
    };

    const drainNext = () => {
      drainRaf = null;
      drainIdle = null;
      if (scrolling) return;
      const next = deferred.shift();
      if (next) next();
      if (deferred.length > 0 && !scrolling) {
        scheduleNextDrain();
      }
    };

    const flushAllNow = () => {
      scrolling = false;
      if (idleTimer !== null) { clearTimeout(idleTimer); idleTimer = null; }
      cancelScheduledDrain();
      while (deferred.length > 0) {
        deferred.shift()?.();
      }
    };

    container.__opIsScrolling = () => scrolling && !findOpenRef.current && modeRef.current === 0;
    container.__opWhenScrollIdle = (callback: () => void) => {
      if (!scrolling || findOpenRef.current || modeRef.current !== 0) {
        callback();
        return;
      }
      deferred.push(callback);
    };
    container.__opFlushScrollIdle = flushAllNow;

    const onWheel = (event: WheelEvent) => {
      if (event.ctrlKey || event.metaKey) {
        if (!runtime.current) return;
        event.preventDefault();
        const current = zoomSessionRef.current?.targetScale
          ?? (typeof runtime.current.viewer.currentScale === "number" && runtime.current.viewer.currentScale > 0
            ? runtime.current.viewer.currentScale
            : 1);
        const factor = event.deltaY < 0 ? 1.15 : 1 / 1.15;
        const clamped = Math.max(0.25, Math.min(4, Math.round(current * factor * 100) / 100));
        applyZoom(String(clamped));
        return;
      }
      if (findOpenRef.current || modeRef.current !== 0) return;
      scrolling = true;
      cancelScheduledDrain();
      if (idleTimer !== null) clearTimeout(idleTimer);
      idleTimer = setTimeout(() => {
        idleTimer = null;
        scrolling = false;
        scheduleNextDrain();
      }, PDF_SCROLL_IDLE_MS);
    };

    const onPointerDown = () => {
      if (scrolling || deferred.length > 0) flushAllNow();
    };

    container.addEventListener("wheel", onWheel, { passive: false });
    container.addEventListener("pointerdown", onPointerDown, { passive: true });
    return () => {
      container.removeEventListener("wheel", onWheel);
      container.removeEventListener("pointerdown", onPointerDown);
      if (idleTimer !== null) clearTimeout(idleTimer);
      cancelScheduledDrain();
      deferred.length = 0;
      delete container.__opIsScrolling;
      delete container.__opWhenScrollIdle;
      delete container.__opFlushScrollIdle;
    };
  }, [applyZoom]);

  useEffect(() => {
    findOpenRef.current = findOpen;
    modeRef.current = mode;
    if (findOpen || mode !== 0) {
      host.current?.__opFlushScrollIdle?.();
    }
  }, [findOpen, mode]);

  useEffect(() => {
    ensurePdfViewerCss();
    const abort = new AbortController();
    let task: ReturnType<typeof import("pdfjs-dist")["getDocument"]> | undefined;
    let editor: ReturnType<typeof bindPdfEditor> | undefined;
    let viewer: PDFViewer | undefined;
    const container = host.current!;
    setReady(false); setReader(null); setError(null); setPage(1); setTotal(0); setOutline(null); setMode(0);
    const copy = (event: ClipboardEvent) => {
      const selection = window.getSelection();
      const active = document.activeElement;
      if (!cleanCopyRef.current || !selection || selection.isCollapsed || !event.clipboardData ||
          active?.closest("input,textarea,[contenteditable=true]")) return;
      const layer = (node: Node | null) => (node instanceof Element ? node : node?.parentElement)?.closest(".textLayer");
      if (!container.contains(layer(selection.anchorNode) ?? null) || !container.contains(layer(selection.focusNode) ?? null)) return;
      event.clipboardData.setData("text/plain", normalizePdfCopy(selection.toString()));
      event.preventDefault(); event.stopImmediatePropagation();
    };
    window.addEventListener("copy", copy, { capture: true, signal: abort.signal });
    void (async () => {
      try {
        const useRangeStreaming = !bytes && isStreamableHttpUrl(sourceUrl);
        const libsTask = loadPdfLibraries();
        const bytesTask = bytes
          ? blobToUint8Array(bytes)
          : useRangeStreaming
            ? Promise.resolve<Uint8Array | null>(null)
            : readPreviewBytes(sourceUrl, abort.signal);
        const [[core, library], initialData] = await Promise.all([libsTask, bytesTask]);
        if (abort.signal.aborted) return;
        const bus = new library.EventBus();
        const links = new library.PDFLinkService({ eventBus: bus, externalLinkTarget: 2, externalLinkRel: "noopener noreferrer nofollow" });
        const find = new library.PDFFindController({ eventBus: bus, linkService: links });
        const viewerOptions = { container, viewer: pages.current!, eventBus: bus, linkService: links, findController: find,
          annotationEditorMode: controller ? core.AnnotationEditorType.NONE : core.AnnotationEditorType.DISABLE,
          annotationMode: core.AnnotationMode.ENABLE, enablePermissions: true,
          annotationEditorHighlightColors: "yellow=#FFFF98,green=#A8F2A0,blue=#9FD8FF,pink=#FFC4DD",
          imageResourcesPath: ROOT + "images/", maxCanvasPixels: PDF_MAX_CANVAS_PIXELS, maxCanvasDim: 8192,
          // Keep detail canvas disabled in pdfjs-dist@6.3.289: enabling it re-rasterizes
          // a second tile canvas on scroll/zoom and triggers large forced-layout/style spikes.
          enableDetailCanvas: false, abortSignal: abort.signal };
        viewer = new library.PDFViewer(viewerOptions);
        links.setViewer(viewer);
        const currentViewer = viewer;
        bus.on("pagesinit", () => { if (abort.signal.aborted) return; currentViewer.currentScaleValue = "page-width"; setReady(true); setReader(runtime.current); }, { signal: abort.signal });
        bus.on("pagechanging", ({ pageNumber }: { pageNumber: number }) => setPage(pageNumber), { signal: abort.signal });
        bus.on("scalechanging", ({ scale: value }: { scale: number }) => { if (!zoomSessionRef.current) setScale(Math.round(value * 100)); }, { signal: abort.signal });
        bus.on("updatefindmatchescount", ({ matchesCount }: { matchesCount: typeof matches }) => { if (activeSearch.current) setMatches(matchesCount); }, { signal: abort.signal });
        bus.on("annotationeditormodechanged", ({ mode: value }: { mode: number }) => setMode(value), { signal: abort.signal });
        const documentOptions = { isEvalSupported: false, enableXfa: false,
          cMapUrl: ROOT + "cmaps/", cMapPacked: true, standardFontDataUrl: ROOT + "standard_fonts/", wasmUrl: ROOT + "wasm/" };
        const open = (data: Uint8Array) => core.getDocument({ data, ...documentOptions });
        task = initialData !== null
          ? open(initialData)
          : core.getDocument({
            url: sourceUrl,
            withCredentials: true,
            disableAutoFetch: true,
            rangeChunkSize: PDF_RANGE_CHUNK_BYTES,
            ...documentOptions,
          });
        const pdf = await task.promise;
        if (abort.signal.aborted) return;
        runtime.current = { pdf, viewer, bus, links, open };
        setTotal(pdf.numPages); links.setDocument(pdf); viewer.setDocument(pdf);
        if (controller) editor = bindPdfEditor(pdf, bus, container, controller);
        const entries = await pdf.getOutline();
        if (!abort.signal.aborted) setOutline(entries);
      } catch (failure) {
        if (abort.signal.aborted) return;
        setError(failure instanceof Error && failure.message === "PREVIEW_RESOURCE_LIMIT"
          ? message("This PDF is too large to preview (64 MiB limit).", "PDF 超过 64 MiB，无法预览。")
          : message("This PDF could not be opened. The file may be damaged, encrypted, or its local decoder unavailable.", "无法打开该 PDF。文件可能已损坏、已加密，或本地解码器不可用。"));
      }
    })();
    return () => {
      abort.abort();
      cancelZoomSession();
      runtime.current = null;
      void editor?.destroy();
      viewer?.setDocument(null!);
      void task?.destroy().catch(() => undefined);
    };
  }, [sourceUrl, bytes, controller, cancelZoomSession]);

  const go = useCallback((value: number) => { if (runtime.current && Number.isFinite(value)) runtime.current.viewer.currentPageNumber = Math.max(1, Math.min(runtime.current.pdf.numPages, value)); }, []);
  // Once the pages are laid out: before that the viewer keeps its first page.
  useEffect(() => {
    if (ready && askedPage && runtime.current) runtime.current.viewer.currentPageNumber = Math.max(1, Math.min(runtime.current.pdf.numPages, askedPage));
  }, [ready, askedPage, pageSequence]);
  function search(previous = false) {
    host.current?.__opFlushScrollIdle?.();
    activeSearch.current = Boolean(query.trim());
    setSearchedFor(query.trim());
    runtime.current?.bus.dispatch("find", { source: host.current, type: "again", query, caseSensitive: false, entireWord: false, highlightAll: true, findPrevious: previous, matchDiacritics: false });
  }
  function annotate(value: number) {
    if (value !== 0) host.current?.__opFlushScrollIdle?.();
    const viewer = runtime.current?.viewer;
    if (viewer && (viewer.annotationEditorMode as unknown) !== -1) viewer.annotationEditorMode = { mode: value };
  }
  function renderOutline(items: NonNullable<Outline>) {
    return <ul>{items.map((item, index) => <li key={index}><button type="button" disabled={!item.dest} onClick={() => { if (item.dest) void runtime.current?.links.goToDestination(item.dest); }}>{item.title}</button>{item.items.length > 0 && renderOutline(item.items)}</li>)}</ul>;
  }
  return <div data-pdf-reader className={styles.reader} style={{ height: "100%", minHeight: 320, display: "flex", flexDirection: "column" }}
    onKeyDown={(event) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "f") { event.preventDefault(); setFindOpen(true); }
      // Escape closes the find bar from the pages too (a search moves the focus there).
      else if (event.key === "Escape" && findOpen && !event.defaultPrevented) { setFindOpen(false); setQuery(""); setSearchedFor(""); runtime.current?.bus.dispatch("find", { query: "", type: "", highlightAll: true }); }
    }}>
    <PreviewToolbar label={text("PDF controls", "PDF 控制")}>
      <PdfToolbarBody ready={ready} page={page} total={total} scale={scale} sidebar={sidebar} onSidebar={() => setSidebar(!sidebar)}
        onGo={go} onZoom={applyZoom} mode={mode} onMode={annotate} editable={Boolean(controller)} saveStatus={controller ? saveStatus : undefined}
        onEdit={(name) => runtime.current?.bus.dispatch("editingaction", { name })} onSave={() => void controller?.flush().catch(() => undefined)}
        findOpen={findOpen} onFind={() => setFindOpen(!findOpen)} inverted={inverted} onInvert={() => setInverted((value) => !value)}
        cleanCopy={cleanCopy} onCleanCopy={() => setCleanCopy((value) => !value)}
        download={hideDownload ? undefined : { href: sourceUrl, name: fileName(path) }} />
    </PreviewToolbar>
    {findOpen && <FindBar value={query} disabled={!ready} placeholder={text("Find in PDF", "在 PDF 中查找")}
      count={searchedFor && searchedFor === query.trim() ? matches : null}
      onChange={(value) => { setQuery(value); activeSearch.current = false; setMatches({ current: 0, total: 0 }); runtime.current?.bus.dispatch("find", { query: "", type: "", highlightAll: true }); }}
      onNext={() => search()} onPrevious={() => search(true)}
      onClose={() => { setFindOpen(false); setQuery(""); setSearchedFor(""); activeSearch.current = false; runtime.current?.bus.dispatch("find", { query: "", type: "", highlightAll: true }); host.current?.focus(); }} />}
    {reader && before && <PdfChanges pdf={reader.pdf} bus={reader.bus} open={reader.open} host={host} before={before} onGo={go} />}
    {requests && <PdfRequests host={host} viewer={reader?.viewer ?? null} requests={requests} asking={asking && !before} />}
    {error && <div role="alert" className={styles.alert}>{error} <a href={sourceUrl} download={fileName(path)} className="underline">{text("Download original", "下载原文件")}</a></div>}
    <div style={{ position: "relative", flex: 1, minHeight: 0, display: "flex" }}>
      {sidebar && <aside ref={sidebarRef} className={styles.sidebar} aria-label={text("PDF navigation", "PDF 导航")}><div className="mb-2 flex"><ToolbarChoice label={text("Navigation view", "导航视图")} value={sidebarMode} onChange={setSidebarMode} showLabels options={[{ value: "pages", label: text("Pages", "页面"), icon: GalleryVertical }, { value: "outline", label: text("Outline", "目录"), icon: ListTree }]} /></div>{sidebarMode === "outline" ? (outline?.length ? renderOutline(outline) : outline ? <p>{text("No outline", "没有目录")}</p> : null) : <ThumbnailList pdf={reader?.pdf} total={total} page={page} rootRef={sidebarRef} onGo={go} />}</aside>}
      <div style={{ position: "relative", flex: 1, minWidth: 0 }}>
        <div ref={host} data-pdf-viewport="" className={`${styles.viewport} ${inverted ? styles.inverted : ""}`} style={{ position: "absolute", inset: 0, overflow: "auto" }} tabIndex={0} aria-label={text("PDF pages", "PDF 页面")}><div ref={pages} className="pdfViewer" /></div>
        {mode !== 0 && <p role="status" className={cn(styles.hint, "pointer-events-none absolute bottom-4 left-1/2 -translate-x-1/2")}>{mode === 9 ? text("Select text to highlight", "选中文字添加高亮") : mode === 15 ? text("Draw freehand ink on a page", "在页面上手绘涂鸦") : mode === 13 ? text("Click a page to add an image stamp", "点击页面插入图片批注") : text("Click a page to add a text note", "点击页面添加文字批注")}</p>}
      </div>
    </div>
  </div>;
}

const MODES = [
  { value: 0, en: "Read", zh: "阅读", icon: MousePointer2 },
  { value: 9, en: "Highlight", zh: "高亮", icon: Highlighter },
  { value: 3, en: "Text note", zh: "文字批注", icon: Type },
  { value: 15, en: "Draw", zh: "手绘", icon: PenLine },
  { value: 13, en: "Image stamp", zh: "图片批注", icon: ImagePlus },
];

/** The PDF toolbar's contents, by width: page and zoom always; the
 *  annotation modes as icons from 560px and named from 900px; undo and
 *  redo from 640px; the save state from 760px. The rest, and whatever
 *  is out of room, is in the More menu. */
function PdfToolbarBody(props: {
  ready: boolean; page: number; total: number; scale: number;
  sidebar: boolean; onSidebar(): void; onGo(page: number): void; onZoom(value: string): void;
  mode: number; onMode(mode: number): void; editable: boolean; saveStatus?: string;
  onEdit(name: "undo" | "redo"): void; onSave(): void;
  findOpen: boolean; onFind(): void; inverted: boolean; onInvert(): void; cleanCopy: boolean; onCleanCopy(): void;
  download?: { href: string; name: string };
}) {
  const { text } = useTranslation();
  const modesShown = useToolbarFits(560);
  const modesNamed = useToolbarFits(900);
  const historyShown = useToolbarFits(640);
  const statusShown = useToolbarFits(760);
  const zoomSteps = useToolbarFits(400);
  const { ready, scale } = props;
  const status = props.saveStatus === "idle" ? text("Saved", "已保存") : props.saveStatus === "saving" ? text("Saving…", "保存中…")
    : props.saveStatus === "dirty" ? text("Unsaved changes", "有未保存的修改")
      : props.saveStatus === "error" ? text("Save failed", "保存失败") : "";
  return <>
    <ToolbarButton icon={PanelLeft} label={text("Pages and outline", "页面和目录")} pressed={props.sidebar} onClick={props.onSidebar} />
    <ToolbarSeparator />
    <PageStepper page={props.page} total={props.total} disabled={!ready} onGo={(value) => { if (Number.isFinite(value)) props.onGo(value); }} />
    <ToolbarSeparator />
    <ZoomMenu percent={scale} disabled={!ready} compact={!zoomSteps}
      onStep={(direction) => props.onZoom(String(direction > 0 ? Math.min(4, scale / 100 + 0.25) : Math.max(0.25, scale / 100 - 0.25)))}
      onPick={props.onZoom}
      choices={[
        { value: "page-width", label: text("Fit width", "适合宽度") },
        { value: "page-fit", label: text("Fit page", "适合页面") },
        ...[50, 75, 100, 125, 150, 200].map((value, index) => ({ value: String(value / 100), label: `${value}%`, separated: index === 0 })),
      ]} />
    {props.editable && modesShown && <>
      <ToolbarSeparator />
      <ToolbarChoice label={text("Annotation mode", "批注模式")} value={props.mode} disabled={!ready} showLabels={modesNamed}
        onChange={props.onMode} options={MODES.map((mode) => ({ value: mode.value, label: text(mode.en, mode.zh), icon: mode.icon }))} />
    </>}
    {props.editable && historyShown && <>
      <ToolbarButton icon={Undo2} label={text("Undo", "撤销")} keys={platformKeys("⌘Z")} disabled={!ready} onClick={() => props.onEdit("undo")} />
      <ToolbarButton icon={Redo2} label={text("Redo", "重做")} keys={platformKeys("⇧⌘Z")} disabled={!ready} onClick={() => props.onEdit("redo")} />
    </>}
    <ToolbarSpacer />
    {props.editable && statusShown && status && <span role="status" className="shrink-0 whitespace-nowrap px-1 text-text-muted">{status}</span>}
    <SearchToggle open={props.findOpen} onToggle={props.onFind} keys={platformKeys("⌘F")} />
    <MoreMenu items={([
      props.editable && !modesShown && MODES.map((mode) => ({ key: `mode-${mode.value}`, label: text(mode.en, mode.zh), icon: mode.icon,
        checked: props.mode === mode.value, disabled: !ready, onSelect: () => props.onMode(mode.value) })),
      props.editable && !historyShown && [
        { key: "undo", label: text("Undo", "撤销"), icon: Undo2, disabled: !ready, onSelect: () => props.onEdit("undo"), separated: !modesShown },
        { key: "redo", label: text("Redo", "重做"), icon: Redo2, disabled: !ready, onSelect: () => props.onEdit("redo") },
      ],
      props.editable && [{ key: "save", label: statusShown || !status ? text("Save now", "立即保存") : `${text("Save now", "立即保存")} · ${status}`,
        icon: Save, disabled: !ready, onSelect: props.onSave, separated: true }],
      [{ key: "invert", label: text("Dark pages", "反色阅读"), icon: Contrast, checked: props.inverted, onSelect: props.onInvert, separated: !props.editable }],
      [{ key: "clean-copy", label: text("Copy without line breaks", "复制时去掉排版换行"), icon: WrapText, checked: props.cleanCopy, onSelect: props.onCleanCopy }],
      props.download && [{ key: "download", label: text("Download PDF", "下载 PDF"), icon: Download, href: props.download.href, download: props.download.name, separated: true }],
    ] as (MoreItem[] | false | undefined)[]).flatMap((group) => group || [])} />
  </>;
}

/** One shared IntersectionObserver for all page thumbnails in the sidebar,
 *  avoiding O(N) observer allocations on large documents. */
function ThumbnailList({ pdf, total, page, rootRef, onGo }: { pdf?: PDFDocumentProxy; total: number; page: number; rootRef: React.RefObject<HTMLElement | null>; onGo(page: number): void }) {
  const observerRef = useRef<IntersectionObserver | null>(null);
  const callbacksRef = useRef(new Map<Element, () => void>());

  const ensureObserver = useCallback(() => {
    if (observerRef.current) return observerRef.current;
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const callback = callbacksRef.current.get(entry.target);
        if (!callback) continue;
        callbacksRef.current.delete(entry.target);
        observer.unobserve(entry.target);
        callback();
      }
    }, { root: rootRef.current, rootMargin: "200px 0px" });
    observerRef.current = observer;
    return observer;
  }, [rootRef]);

  useEffect(() => {
    const callbacks = callbacksRef.current;
    return () => {
      observerRef.current?.disconnect();
      observerRef.current = null;
      callbacks.clear();
    };
  }, [pdf, rootRef]);

  const observe: ObserveThumbnail = useCallback((element, onVisible) => {
    const observer = ensureObserver();
    callbacksRef.current.set(element, onVisible);
    observer.observe(element);
    return () => {
      callbacksRef.current.delete(element);
      observerRef.current?.unobserve(element);
    };
  }, [ensureObserver]);

  return <>{Array.from({ length: total }, (_, index) => <Thumbnail key={index} pdf={pdf} page={index + 1} selected={page === index + 1} observe={observe} onClick={() => onGo(index + 1)} />)}</>;
}

function Thumbnail({ pdf, page, selected, observe, onClick }: { pdf?: PDFDocumentProxy; page: number; selected: boolean; observe: ObserveThumbnail; onClick(): void }) {
  const { text } = useTranslation();
  const canvas = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const element = canvas.current;
    if (!pdf || !element) return;
    let cancelled = false;
    let task: ReturnType<Awaited<ReturnType<PDFDocumentProxy["getPage"]>>["render"]> | undefined;
    const unobserve = observe(element, () => {
      void pdf.getPage(page).then(async handle => {
        if (cancelled) return;
        const original = handle.getViewport({ scale: 1 });
        const viewport = handle.getViewport({ scale: Math.min(120 / original.width, 160 / original.height) });
        element.width = Math.ceil(viewport.width); element.height = Math.ceil(viewport.height);
        task = handle.render({ canvas: element, viewport }); await task.promise;
      }).catch(() => undefined);
    });
    return () => { cancelled = true; unobserve(); task?.cancel(); };
  }, [pdf, page, observe]);
  return <button type="button" className={`${styles.thumbnail} flex flex-col items-center gap-[6px] w-full m-[8px_0] cursor-pointer rounded-sm border-0 bg-transparent p-1 text-fs-xs text-text-secondary`} aria-label={text(`Page ${page}`, `第 ${page} 页`)} aria-current={selected ? "page" : undefined} onClick={onClick}><canvas ref={canvas} style={{ maxWidth: 120, maxHeight: 160 }} /><span>{page}</span></button>;
}

export { PdfPreview };
