"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { PDFDocumentProxy } from "pdfjs-dist";
import { fileName } from "@/lib/files/prose-file-paths";
import type { PDFViewer, EventBus, PDFLinkService } from "pdfjs-dist/web/pdf_viewer.mjs";
import type { DocumentController } from "@/lib/files/document/document-controller";
import { useTranslation } from "@/lib/i18n";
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
type Outline = Awaited<ReturnType<PDFDocumentProxy["getOutline"]>>;
type Runtime = { pdf: PDFDocumentProxy; viewer: PDFViewer; bus: EventBus; links: PDFLinkService; open: (bytes: Uint8Array) => ReturnType<typeof import("pdfjs-dist")["getDocument"]> };

export default function PdfPreview({ sourceUrl, path, controller, saveStatus, hideDownload = false, page: askedPage, pageSequence, requests, asking = false, before }: { sourceUrl: string; path: string; controller?: DocumentController; saveStatus?: string; hideDownload?: boolean;
  /** The page to show, asked for again when `pageSequence` changes. */
  page?: number; pageSequence?: number;
  /** What is selected on the pages can be asked to change; `asking` says how. */
  requests?: DocumentRequests; asking?: boolean;
  /** The PDF before a change: what differs is marked. */
  before?: Blob }) {
  const { text } = useTranslation();
  const host = useRef<HTMLDivElement>(null);
  const pages = useRef<HTMLDivElement>(null);
  const runtime = useRef<Runtime | null>(null);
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
  const [inverted, setInverted] = useState(false);
  const [findOpen, setFindOpen] = useState(false);
  /** The query the last search ran for: its match count shows while the field still holds it. */
  const [searchedFor, setSearchedFor] = useState("");

  useEffect(() => {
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
        const bytes = await readPreviewBytes(sourceUrl, abort.signal);
        const coreUrl = ROOT + "pdf.mjs", viewerUrl = ROOT + "pdf_viewer.mjs";
        const core = await import(/* webpackIgnore: true */ coreUrl) as typeof import("pdfjs-dist");
        const library = await import(/* webpackIgnore: true */ viewerUrl) as typeof import("pdfjs-dist/web/pdf_viewer.mjs");
        if (abort.signal.aborted) return;
        core.GlobalWorkerOptions.workerSrc = ROOT + "pdf.worker.mjs";
        const bus = new library.EventBus();
        const links = new library.PDFLinkService({ eventBus: bus, externalLinkTarget: 2, externalLinkRel: "noopener noreferrer nofollow" });
        const find = new library.PDFFindController({ eventBus: bus, linkService: links });
        const viewerOptions = { container, viewer: pages.current!, eventBus: bus, linkService: links, findController: find,
          annotationEditorMode: controller ? core.AnnotationEditorType.NONE : core.AnnotationEditorType.DISABLE,
          annotationMode: core.AnnotationMode.ENABLE, enablePermissions: true,
          annotationEditorHighlightColors: "yellow=#FFFF98,green=#A8F2A0,blue=#9FD8FF,pink=#FFC4DD",
          imageResourcesPath: ROOT + "images/", maxCanvasPixels: 16_000_000, maxCanvasDim: 8192,
          enableDetailCanvas: false, abortSignal: abort.signal };
        viewer = new library.PDFViewer(viewerOptions);
        links.setViewer(viewer);
        const currentViewer = viewer;
        bus.on("pagesinit", () => { if (abort.signal.aborted) return; currentViewer.currentScaleValue = "page-width"; setReady(true); setReader(runtime.current); }, { signal: abort.signal });
        bus.on("pagechanging", ({ pageNumber }: { pageNumber: number }) => setPage(pageNumber), { signal: abort.signal });
        bus.on("scalechanging", ({ scale: value }: { scale: number }) => setScale(Math.round(value * 100)), { signal: abort.signal });
        bus.on("updatefindmatchescount", ({ matchesCount }: { matchesCount: typeof matches }) => { if (activeSearch.current) setMatches(matchesCount); }, { signal: abort.signal });
        bus.on("annotationeditormodechanged", ({ mode: value }: { mode: number }) => setMode(value), { signal: abort.signal });
        const documentOptions = { isEvalSupported: false, enableXfa: false,
          cMapUrl: ROOT + "cmaps/", cMapPacked: true, standardFontDataUrl: ROOT + "standard_fonts/", wasmUrl: ROOT + "wasm/" };
        const open = (data: Uint8Array) => core.getDocument({ data, ...documentOptions });
        task = open(bytes);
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
          ? text("This PDF is too large to preview (64 MiB limit).", "PDF 超过 64 MiB，无法预览。")
          : text("This PDF could not be opened. The file may be damaged, encrypted, or its local decoder unavailable.", "无法打开该 PDF。文件可能已损坏、已加密，或本地解码器不可用。"));
      }
    })();
    return () => { abort.abort(); runtime.current = null; void editor?.destroy(); viewer?.setDocument(null!); void task?.destroy().catch(() => undefined); };
  }, [sourceUrl, controller, text]);

  const go = useCallback((value: number) => { if (runtime.current && Number.isFinite(value)) runtime.current.viewer.currentPageNumber = Math.max(1, Math.min(runtime.current.pdf.numPages, value)); }, []);
  // Once the pages are laid out: before that the viewer keeps its first page.
  useEffect(() => {
    if (ready && askedPage && runtime.current) runtime.current.viewer.currentPageNumber = Math.max(1, Math.min(runtime.current.pdf.numPages, askedPage));
  }, [ready, askedPage, pageSequence]);
  function zoom(value: string) { if (runtime.current) runtime.current.viewer.currentScaleValue = value; }
  function search(previous = false) {
    activeSearch.current = Boolean(query.trim());
    setSearchedFor(query.trim());
    runtime.current?.bus.dispatch("find", { source: host.current, type: "again", query, caseSensitive: false, entireWord: false, highlightAll: true, findPrevious: previous, matchDiacritics: false });
  }
  function annotate(value: number) {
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
    <link rel="stylesheet" href={ROOT + "pdf_viewer.css"} />
    <PreviewToolbar label={text("PDF controls", "PDF 控制")}>
      <PdfToolbarBody ready={ready} page={page} total={total} scale={scale} sidebar={sidebar} onSidebar={() => setSidebar(!sidebar)}
        onGo={go} onZoom={zoom} mode={mode} onMode={annotate} editable={Boolean(controller)} saveStatus={controller ? saveStatus : undefined}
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
      {sidebar && <aside className={styles.sidebar} aria-label={text("PDF navigation", "PDF 导航")}><div className="mb-2 flex"><ToolbarChoice label={text("Navigation view", "导航视图")} value={sidebarMode} onChange={setSidebarMode} showLabels options={[{ value: "pages", label: text("Pages", "页面"), icon: GalleryVertical }, { value: "outline", label: text("Outline", "目录"), icon: ListTree }]} /></div>{sidebarMode === "outline" ? (outline?.length ? renderOutline(outline) : outline ? <p>{text("No outline", "没有目录")}</p> : null) : Array.from({ length: total }, (_, index) => <Thumbnail key={index} pdf={runtime.current?.pdf} page={index + 1} selected={page === index + 1} onClick={() => go(index + 1)} />)}</aside>}
      <div style={{ position: "relative", flex: 1, minWidth: 0 }}>
        <div ref={host} className={`${styles.viewport} ${inverted ? styles.inverted : ""}`} style={{ position: "absolute", inset: 0, overflow: "auto" }} tabIndex={0} aria-label={text("PDF pages", "PDF 页面")}><div ref={pages} className="pdfViewer" /></div>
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
      : props.saveStatus === "error" || props.saveStatus === "conflict" ? text("Save failed", "保存失败") : "";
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

function Thumbnail({ pdf, page, selected, onClick }: { pdf?: PDFDocumentProxy; page: number; selected: boolean; onClick(): void }) {
  const { text } = useTranslation();
  const canvas = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const element = canvas.current;
    if (!pdf || !element) return;
    let cancelled = false;
    let task: ReturnType<Awaited<ReturnType<PDFDocumentProxy["getPage"]>>["render"]> | undefined;
    const observer = new IntersectionObserver(entries => {
      if (!entries.some(entry => entry.isIntersecting)) return;
      observer.disconnect();
      void pdf.getPage(page).then(async handle => {
        if (cancelled) return;
        const original = handle.getViewport({ scale: 1 });
        const viewport = handle.getViewport({ scale: Math.min(120 / original.width, 160 / original.height) });
        element.width = Math.ceil(viewport.width); element.height = Math.ceil(viewport.height);
        task = handle.render({ canvas: element, viewport }); await task.promise;
      }).catch(() => undefined);
    });
    observer.observe(element);
    return () => { cancelled = true; observer.disconnect(); task?.cancel(); };
  }, [pdf, page]);
  return <button type="button" className={`${styles.thumbnail} flex flex-col items-center gap-[6px] w-full m-[8px_0] cursor-pointer rounded-sm border-0 bg-transparent p-1 text-fs-xs text-text-secondary`} aria-label={text(`Page ${page}`, `第 ${page} 页`)} aria-current={selected ? "page" : undefined} onClick={onClick}><canvas ref={canvas} style={{ maxWidth: 120, maxHeight: 160 }} /><span>{page}</span></button>;
}

export { PdfPreview };
