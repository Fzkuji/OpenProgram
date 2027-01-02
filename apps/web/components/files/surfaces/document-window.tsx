"use client";
import type { FileSectionNavigation } from "@/lib/tabs/panes/file-section-requests";
import { useCallback, useEffect, useId, useMemo, useRef, useState, lazy, Suspense } from "react";
import { Code, Columns2, Download, ExternalLink, Eye, FileOutput, Globe, History, PencilLine, RotateCw, SquareCode, X } from "lucide-react";
import { FileTextIcon, RefreshCwIcon } from "@/components/animated-icons";
import { useActionIconAnimation } from "@/components/chat/messages/bubbles/use-action-icon-animation";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { platformKeys } from "@/lib/shortcut-keys";
import { useEffectEvent } from "@/lib/hooks/use-effect-event";
import { EditorArea, FileViewer, NumberedCode } from "../file-viewer";
import { canDownloadDisk, getOrCreateDocumentController } from "@/lib/files/document/document-controller";
import { documentNotice, documentReadOutcome, noticeTells } from "@/lib/files/document/document-notice";
import { isTextBlob, UNKNOWN_ENCODING, type DocumentHistoryEntry, type DocumentHistoryPage } from "@/lib/files/document/document-types";
import styles from "./document-window.module.css";

import { describeFileFormat, isMarkdownPath, officeCapability } from "@/lib/documents/file-formats";
import { canBrowseLocalFiles } from "@/lib/files/local-file-url";
import { lineInView } from "@/lib/files/code-editors";
import { useChatFilesHere, useProjectFolderHere } from "@/lib/files/files-here";
import { OpenInEditorButton, useOpenInEditor, type EditorTarget } from "../open-in-editor";
import { openHtmlPage, projectFileAbsolutePath } from "@/lib/files/open-html-page";
import { fileName, isAbsolutePath } from "@/lib/files/prose-file-paths";
import { parsePlace, placeText, type Place } from "@/lib/files/file-place";
import { rawFileUrl, absRawFileUrl } from "@/lib/files/files-shared";
import { freeName } from "@/lib/files/upload-free";
import * as officeEditor from "@/lib/documents/office-editor";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { OfficeContent } from "./office-content";
import { OfficeSurface, type ReadSelection } from "./office-surface";
import { DocumentNoticeBar } from "./document-notice";
import { useDocumentRequests } from "./document-requests";
import { convertRasterToPng } from "@/lib/documents/raster-format";
import * as pdfSurface from "./pdf-surface";
import { RasterSurface } from "./raster-surface";
const { PdfSurface } = pdfSurface;
import { DEFAULT_RASTER_COLOR, type RasterEditorInstance } from "@/lib/documents/raster-editor";

const HtmlPreview = lazy(() => import("../preview/html-preview").then((module) => ({ default: module.HtmlPreview })));
const SvgSurface = lazy(() => import("./svg-surface").then((module) => ({ default: module.SvgSurface })));
import { confirmAction } from "@/components/ui/confirm-dialog";
import { Button, buttonVariants } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { SimpleSelect } from "@/components/ui/select";
import { MoreMenu, type MoreItem, PreviewToolbar, useToolbarFits } from "../preview/toolbar/preview-toolbar";
import { cn } from "@/lib/utils";
import { retryDelay } from "@/lib/abilities/kept-read";
import { showToast } from "@/lib/format-utils/toast";
import { useChanged } from "@/lib/net/ws/changes";

/** Close every tab showing this file; false when no tab shows it. */
function closeFileTabs(projectId: string, path: string, sessionId: string | undefined): boolean {
  const tabs = useCenterTabs.getState();
  const open = tabs.tabs.filter(tab => tab.kind === "file" && tab.path === path
    && (tab.projectId || "") === projectId && (tab.fileSessionId || undefined) === (sessionId || undefined));
  for (const tab of open) tabs.closeTab(tab.id);
  return open.length > 0;
}

/** Toolbar actions are the app's raised buttons on the 28px sm tier. */
const BUTTON = cn(buttonVariants({ variant: "elevated", size: "sm" }), styles.button);

interface VersionPreview { blob: Blob; content?: string; version?: string; side?: "before" | "after"; disk?: boolean; }

interface PromptDialogState {
  title: string;
  description: string;
  placeholder?: string;
  confirmLabel: string;
  mono?: boolean;
  validate?: (value: string) => string | null;
  onConfirm: (value: string) => void | Promise<void>;
}

function DocumentToolbarActions({
  requestItems,
  showConvertOffice,
  officeFormat,
  convertOfficeDisabled,
  onConvertOffice,
  showConvertPng,
  convertPngDisabled,
  onConvertPng,
  refreshDisabled,
  onRefresh,
  refreshSpinning,
  canOpenPage,
  openPageDisabled,
  onOpenPage,
  editorTarget,
  editorDisabled,
  canDownload,
  downloadHref,
  downloadName,
  showHistory,
  historyOpen,
  onToggleHistory,
}: {
  /** Asking for a change and a translation (document-requests.tsx). */
  requestItems: MoreItem[];
  showConvertOffice: boolean;
  officeFormat?: string;
  convertOfficeDisabled: boolean;
  onConvertOffice: () => void;
  showConvertPng: boolean;
  convertPngDisabled: boolean;
  onConvertPng: () => void;
  refreshDisabled: boolean;
  onRefresh: () => void;
  refreshSpinning: boolean;
  canOpenPage: boolean;
  openPageDisabled: boolean;
  onOpenPage: () => void;
  /** What a code editor opens; null for a file that is not text. */
  editorTarget: EditorTarget | null;
  editorDisabled: boolean;
  canDownload: boolean;
  downloadHref: string;
  downloadName: string;
  showHistory: boolean;
  historyOpen: boolean;
  onToggleHistory: () => void;
}) {
  const { text } = useTranslation();
  const { ref: refreshIconRef, handlers: refreshIconHandlers } = useActionIconAnimation(refreshSpinning);
  const convertInline = useToolbarFits(560);
  const secondaryInline = useToolbarFits(440);
  const codeEditor = useOpenInEditor(editorTarget ?? { path: "" });
  const convertOfficeLabel = officeFormat
    ? text(`Convert to ${officeFormat.toUpperCase()}`, `转换为 ${officeFormat.toUpperCase()}`)
    : "";
  const convertPngLabel = text("Convert to PNG", "转换为 PNG");

  const overflowItems: MoreItem[] = [];
  if (showConvertOffice && !convertInline) {
    overflowItems.push({
      key: "convert-office",
      label: convertOfficeLabel,
      icon: FileOutput,
      disabled: convertOfficeDisabled,
      onSelect: onConvertOffice,
    });
  }
  if (showConvertPng && !convertInline) {
    overflowItems.push({
      key: "convert-png",
      label: convertPngLabel,
      icon: FileOutput,
      disabled: convertPngDisabled,
      onSelect: onConvertPng,
    });
  }
  if (!secondaryInline) {
    overflowItems.push(...requestItems);
    const hasConvert = overflowItems.length > 0;
    overflowItems.push({
      key: "refresh",
      label: text("Refresh", "刷新"),
      icon: RotateCw,
      disabled: refreshDisabled,
      onSelect: onRefresh,
      separated: hasConvert,
    });
    if (canOpenPage) {
      overflowItems.push({
        key: "open-page",
        label: text("Open in browser tab", "在网页标签页打开"),
        icon: ExternalLink,
        disabled: openPageDisabled,
        onSelect: onOpenPage,
      });
    }
    if (editorTarget && codeEditor.current) {
      overflowItems.push({
        key: "open-in-editor",
        label: codeEditor.label,
        icon: SquareCode,
        disabled: editorDisabled,
        onSelect: () => void codeEditor.open(),
      });
    }
    if (canDownload) {
      overflowItems.push({
        key: "download",
        label: text("Download", "下载"),
        icon: Download,
        href: downloadHref,
        download: downloadName,
      });
    }
    if (showHistory) {
      overflowItems.push({
        key: "history",
        label: text("History", "历史"),
        icon: History,
        checked: historyOpen,
        onSelect: onToggleHistory,
      });
    }
  }

  return (
    <>
      {showConvertOffice && convertInline && (
        <button type="button" className={BUTTON} disabled={convertOfficeDisabled} onClick={onConvertOffice}>
          {convertOfficeLabel}
        </button>
      )}
      {showConvertPng && convertInline && (
        <button type="button" className={BUTTON} disabled={convertPngDisabled} onClick={onConvertPng}>
          {convertPngLabel}
        </button>
      )}
      <div className="ml-auto flex shrink-0 items-center gap-1 md:ml-0">
        {secondaryInline && (
          <>
            {requestItems.map(({ key, label, icon: Icon, checked, disabled, onSelect }) => <button key={key} type="button" className={styles.iconButton}
              disabled={disabled} aria-pressed={checked} aria-label={label} data-tip={label} onClick={onSelect}>
              {Icon ? <Icon size={14} aria-hidden /> : null}<span className="sr-only">{label}</span>
            </button>)}
            <button type="button" className={styles.iconButton} disabled={refreshDisabled}
              aria-label={text("Refresh", "刷新")} data-tip={text("Refresh", "刷新")}
              onClick={onRefresh} {...refreshIconHandlers}>
              <RefreshCwIcon ref={refreshIconRef} size={14} aria-hidden /><span className="sr-only">{text("Refresh", "刷新")}</span>
            </button>
            {canOpenPage && <button type="button" className={styles.iconButton} disabled={openPageDisabled}
              aria-label={text("View page", "网页预览")} data-tip={text("Open in browser tab", "在网页标签页打开")}
              onClick={onOpenPage}>
              <ExternalLink size={14} aria-hidden /><span className="sr-only">{text("View page", "网页预览")}</span>
            </button>}
            {editorTarget && <OpenInEditorButton {...editorTarget} disabled={editorDisabled} />}
            {canDownload && <a className={styles.iconButton} href={downloadHref}
              download={downloadName} aria-label={text("Download disk file", "下载磁盘文件")} data-tip={text("Download", "下载")}>
              <Download size={14} aria-hidden /><span className="sr-only">{text("Download disk file", "下载磁盘文件")}</span>
            </a>}
            {showHistory && <button type="button" className={styles.iconButton} aria-expanded={historyOpen}
              aria-label={text("History", "历史")} data-tip={text("History", "历史")}
              onClick={onToggleHistory}>
              <History size={14} aria-hidden /><span className="sr-only">{text("History", "历史")}</span>
            </button>}
          </>
        )}
        <MoreMenu items={overflowItems} />
      </div>
    </>
  );
}

export function DocumentWindow({ projectId, path, sessionId, readOnly = false, paneVisible = true, sectionNavigation, previewSessionId, line, lineSequence = 0, onPageOpened, onGone }: {
  projectId: string; path: string; sessionId?: string; readOnly?: boolean; paneVisible?: boolean; sectionNavigation?: FileSectionNavigation;
  /** The chat this file previews for; an HTML page opens beside it. */
  previewSessionId?: string;
  /** Text files: shows the source at this line. ``lineSequence`` changes when it is asked for again. */
  line?: number;
  lineSequence?: number;
  onPageOpened?: () => void;
  /** A window outside the tabs (an attachment preview) closes itself when the file is gone. */
  onGone?: () => void;
}) {
  const onGoneRef = useRef(onGone);
  useEffect(() => { onGoneRef.current = onGone; }, [onGone]);
  const { text } = useTranslation();
  const controller = useMemo(() => getOrCreateDocumentController({ projectId, path, sessionId, readOnly }),
    [projectId, path, sessionId, readOnly]);
  const [state, setState] = useState(controller.getState());
  /** Says what failed, unless the notice does. */
  const report = useCallback((failure: unknown) => {
    if (!noticeTells(controller.getState(), failure)) showToast(failure instanceof Error ? failure.message : String(failure), { tone: "error" });
  }, [controller]);
  const host = useRef<HTMLDivElement>(null);
  // An editable Office file has no Preview/Edit switch: it opens writable.
  const format = describeFileFormat(path);
  const office = officeCapability(path);
  const officeAlwaysEdit = !readOnly && format.visualEditor === "office" && !!office?.editable;
  const restingMode = officeAlwaysEdit ? "edit" : "preview";
  const [chosenMode, setMode] = useState<"preview" | "split" | "edit" | "source" | "html-preview">(restingMode);
  // A change could not be stored in an encoding that is not known.
  const unknownEncoding = state.snapshot?.encoding === UNKNOWN_ENCODING;
  const fixedText = readOnly || unknownEncoding;
  const mode = unknownEncoding && (chosenMode === "edit" || chosenMode === "split") ? restingMode : chosenMode;
  const currentBytes = state.draft ?? state.snapshot?.bytes;
  const isSvg = format.visualEditor === "svg";
  const isText = !isSvg && (currentBytes ? isTextBlob(currentBytes) : format.textEditable);
  const [converting, setConverting] = useState(false);
  const conversion = useRef<{ path: string; key: string; bytes: File } | null>(null);
  const imageConversion = useRef<{ source: Blob; path: string; key: string; bytes: File } | null>(null);
  const conversionAbort = useRef<AbortController | null>(null);
  useEffect(() => () => conversionAbort.current?.abort(), []);
  const [editorOpened, setEditorOpened] = useState(false);
  const [content, setContent] = useState("");
  const [decodedBytes, setDecodedBytes] = useState<Blob | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [history, setHistory] = useState<DocumentHistoryEntry[]>([]);
  const [historyCursor, setHistoryCursor] = useState<string | null>(null);
  const [historyIndex, setHistoryIndex] = useState<DocumentHistoryPage["model_index"]>();
  const [selected, setSelected] = useState<VersionPreview | null>(null);
  const [promptState, setPromptState] = useState<PromptDialogState | null>(null);
  const [promptValue, setPromptValue] = useState("");
  const [promptError, setPromptError] = useState<string | null>(null);
  const promptErrorId = useId();
  function openPrompt(config: PromptDialogState & { initialValue: string }) {
    const { initialValue, ...rest } = config;
    setPromptValue(initialValue);
    setPromptError(null);
    setPromptState(rest);
  }
  useEffect(() => {
    setMode(restingMode);
    setSelected(null);
    setEditorOpened(false);
  }, [projectId, path, sessionId, restingMode]);
  // The line asked for, until another view is chosen.
  const [leftLine, setLeftLine] = useState<string | null>(null);
  const lineKey = line ? `${projectId}\n${path}\n${line}\n${lineSequence}` : null;
  const shownLine = lineKey !== null && leftLine !== lineKey ? line! : null;
  const [askedLine, setAskedLine] = useState(lineKey);
  if (askedLine !== lineKey) {
    setAskedLine(lineKey);
    if (lineKey !== null) { setMode(restingMode); setSelected(null); }
  }
  const selectionRequest = useRef(0);
  const sectionNavigationRef = useRef(sectionNavigation);
  useEffect(() => { sectionNavigationRef.current = sectionNavigation; }, [sectionNavigation]);
  // The place a link names (a page, a slide, a sheet and row): the reader goes there, or its number is shown.
  const [place, setPlace] = useState<{ file: string; sequence: number; at: Place } | null>(null);
  const placeFile = `${projectId}\n${path}\n${sessionId ?? ""}`;
  const shownPlace = place?.file === placeFile ? place : null;
  const shownCell = useMemo(() => (shownPlace?.at.cell ? { at: shownPlace.at.cell } : undefined), [shownPlace]);
  const answerSectionRequest = useEffectEvent(() => {
    if (!sectionNavigation) return;
    selectionRequest.current++;
    setSelected(null);
    setMode(restingMode);
    if (!state.snapshot && state.status === "error") sectionNavigation.consume(sectionNavigation.request.sequence);
    const at = parsePlace(sectionNavigation.request.fragment);
    if (at) {
      setPlace({ file: placeFile, sequence: sectionNavigation.request.sequence, at });
      sectionNavigation.consume(sectionNavigation.request.sequence);
    } else if (!isMarkdownPath(path) || !isText) {
      report(text("Section not found.", "未找到章节。"));
      sectionNavigation.consume(sectionNavigation.request.sequence);
    }
  });
  const sectionSequence = sectionNavigation?.request.sequence;
  useEffect(() => answerSectionRequest(), [sectionSequence, isText]);
  const editedBytes = useRef<Blob | null>(null);
  const rasterEditor = useRef<RasterEditorInstance | null>(null);
  const [rasterReady, setRasterReady] = useState(false);
  const [cropping, setCropping] = useState(false);
  const [rasterColor, setRasterColor] = useState(DEFAULT_RASTER_COLOR);
  const [rasterStroke, setRasterStroke] = useState(0);
  const isPdf = format.visualEditor === "pdf";
  const isOffice = format.visualEditor === "office";
  const isMedia = format.preview === "audio" || format.preview === "video";
  const isRaster = format.visualEditor === "raster";
  const isHtml = format.richFormat === "html";
  const isWorkbench = format.richFormat === "workbench";
  const canSplit = !fixedText && format.supportsSplit && isText;
  const isSplit = canSplit && mode === "split" && !selected;
  const atLine = shownLine !== null && isText && mode === restingMode && !selected && !!state.snapshot;

  const officeReadOnly = readOnly || !office?.editable;
  const officeHasParked = isOffice && !selected
    && Boolean(officeEditor.hasParkedOfficeEditorForIdentity?.(controller.identity, officeReadOnly));
  // When ONLYOFFICE availability is already warm-cached, mount OfficeSurface on Frame 0
  // before `controller.load()` finishes so `<OfficeContent>` renders immediately without
  // waiting for disk byte reads or unmounting once bytes arrive.
  const officeReadyEarly = isOffice && !selected && !currentBytes && !state.error && state.status !== "error"
    && Boolean(controller.identity) && !controller.hasLocalChanges()
    && !officeHasParked
    && Boolean(officeEditor.peekCachedOfficeHostAvailability?.()?.available);

  useEffect(() => {
    if (isOffice && !selected) {
      officeEditor.prefetchOfficeHost?.();
      if (!officeReadyEarly && !officeHasParked && controller.identity && !controller.hasLocalChanges()) {
        officeEditor.prefetchOfficePreview?.(controller.identity);
      }
    }
    if (isPdf && !selected) pdfSurface.prefetchPdfSurface?.();
  }, [controller, isOffice, isPdf, officeHasParked, officeReadyEarly, selected]);

  useEffect(() => controller.subscribe(setState), [controller]);
  // Opening reads the file until it answers: a network failure or a 5xx is
  // asked again, quietly, with backoff. A file that is gone closes its tab;
  // any other refusal is a fact about the file: the notice has it, with Retry,
  // which opens it once more.
  const [opening, setOpening] = useState(0);
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const selections = selectionRequest;
    const read = (attempt: number) => {
      void controller.load().catch((failure: unknown) => {
        if (!active) return;
        const outcome = documentReadOutcome(failure);
        if (outcome === "retry") {
          console.warn("document read failed; reading again", { path, failure });
          timer = setTimeout(() => read(attempt + 1), retryDelay(attempt));
          return;
        }
        if (outcome === "gone" && !controller.hasLocalChanges()) {
          if (onGoneRef.current) { onGoneRef.current(); return; }
          if (closeFileTabs(projectId, path, sessionId)) return;
        }
        report(failure);
        const navigation = sectionNavigationRef.current;
        navigation?.consume(navigation.request.sequence);
      });
    };
    read(0);
    return () => { active = false; if (timer) clearTimeout(timer); selections.current++; };
  }, [controller, projectId, path, sessionId, opening, report]);
  useEffect(() => {
    let active = true;
    if (currentBytes && currentBytes !== editedBytes.current && (isText || isSvg)) {
      void currentBytes.text().then((value) => { if (active) { setContent(value); setDecodedBytes(currentBytes); } });
    }
    return () => { active = false; };
  }, [currentBytes, isText, isSvg]);

  // The file is looked at again only when the Worker says it changed on
  // disk: the first look asks it to follow the file and names the key its
  // `files` frames carry (host/file_changes.py). A reconnect counts as a
  // change, and a hidden window looks once it shows.
  const [watchEntry, setWatchEntry] = useState<{ target: string; key: string | null } | null>(null);
  const hasSnapshot = !!state.snapshot;
  const watchTarget = hasSnapshot ? `${projectId}:${path}:${sessionId ?? ""}` : null;
  const watchKey = watchTarget && watchEntry?.target === watchTarget ? watchEntry.key : null;
  const checkAbort = useRef<AbortController | null>(null);
  useEffect(() => {
    const abort = new AbortController();
    checkAbort.current = abort;
    if (watchTarget) void (async () => {
      try {
        const key = await controller.follow(abort.signal);
        if (abort.signal.aborted) return;
        setWatchEntry({ target: watchTarget, key });
        // A change made before the Worker began following it.
        await controller.checkForUpdates(abort.signal);
      } catch (failure) {
        if (!abort.signal.aborted) console.warn("file updates not followed", { path, failure });
      }
    })();
    return () => { abort.abort(); };
  }, [controller, path, watchTarget]);
  useChanged("files", async () => {
    const abort = checkAbort.current;
    if (!abort || abort.signal.aborted) return;
    try { await controller.checkForUpdates(abort.signal); }
    catch (failure) { if (!abort.signal.aborted) console.warn("file update check failed", { path, failure }); }
  }, watchKey ? [watchKey] : []);

  // Open workbench (.canvas) tabs reload seamlessly when an Agent or external
  // tool updates the file on disk, as long as there are no unsaved local edits.
  const autoReloadedVersion = useRef<string | null>(null);
  useEffect(() => {
    if (!isWorkbench || readOnly || !state.externalChanged || state.restoring || state.renaming || selected) return;
    if (controller.hasLocalChanges()) return;
    const version = state.snapshot?.diskVersion ?? "";
    if (autoReloadedVersion.current === version) return;
    autoReloadedVersion.current = version;
    void controller.refresh().catch((failure) => {
      console.warn("workbench auto-reload failed", { path, failure });
    });
  }, [controller, isWorkbench, path, readOnly, selected, state.externalChanged, state.renaming, state.restoring, state.snapshot?.diskVersion]);

  async function refresh() {
    await perform(async () => {
      await controller.refresh();
      selectionRequest.current++; setSelected(null);
    });
  }

  /** The file on this computer's disk with these edits saved to it, for
   *  another program to read; null where it has no local path. */
  async function savedDiskPath(): Promise<string | null> {
    if (!readOnly && controller.hasLocalChanges()) await controller.flush();
    const absolute = readOnly ? path : await projectFileAbsolutePath(projectId, path);
    return absolute && isAbsolutePath(absolute) ? absolute : null;
  }

  const readSelection = useRef<ReadSelection | null>(null);
  const documentRequests = useDocumentRequests({ readSelection, controller, state, projectId, path, sessionId, readOnly, savedPath: savedDiskPath,
    openedFrom: previewSessionId ?? sessionId, active: (isOffice || isPdf) && !selected, report });
  const notice = documentNotice(state, documentRequests);

  // Another program and a page read the file from this computer's disk.
  const folderHere = useProjectFolderHere(projectId);
  const chatHere = useChatFilesHere(sessionId);
  const fileHere = projectId ? folderHere : chatHere;
  // HTML is a page: it renders in a browser tab, which loads its relative
  // assets from disk. Saving first makes the page show these edits.
  const canOpenPage = isHtml && fileHere && canBrowseLocalFiles();
  async function openPage() {
    await perform(async () => {
      const absolute = await savedDiskPath();
      if (!absolute) throw new Error(text("This file has no local disk path to open.", "这个文件没有可打开的本地路径。"));
      openHtmlPage(absolute, previewSessionId);
      onPageOpened?.();
    });
  }

  /** The picture's path for the chat, whose tools read it from disk; what
   *  went wrong is said, and there is then no path. */
  async function savedImagePath(): Promise<string | null> {
    let saved: string | null = null;
    await perform(async () => {
      saved = await savedDiskPath();
      if (!saved) throw new Error(text("The path of this file could not be read.", "无法读取这个文件的路径。"));
    });
    return saved;
  }

  async function perform(action: () => Promise<unknown>) {
    try { await action(); } catch (failure) { report(failure); }
  }
  async function imageCommand(action: (editor: RasterEditorInstance) => Promise<unknown>) {
    if (rasterEditor.current) await perform(() => action(rasterEditor.current!));
  }
  async function openHistory(cursor?: string) {
    setHistoryOpen(true);
    await perform(async () => {
      const page = await controller.listHistory(25, cursor);
      setHistory((previous) => cursor ? [...previous, ...page.entries] : page.entries);
      setHistoryCursor(page.next_cursor ?? null);
      setHistoryIndex(page.model_index);
    });
  }
  async function previewVersion(version: string, side: "before" | "after") {
    const request = ++selectionRequest.current;
    await perform(async () => {
      const { bytes } = await controller.historyContent(version, side);
      const content = isTextBlob(bytes) ? await bytes.text() : undefined;
      if (request === selectionRequest.current) setSelected({ blob: bytes, content, version, side });
    });
  }
  async function runConvert(target: string) {
    if (converting || !office?.conversionRequired || !currentBytes || readOnly) return;
    setConverting(true);
    const abort = new AbortController(); conversionAbort.current = abort;
    try {
      if (!conversion.current || conversion.current.path !== target) {
        const bytes = await officeEditor.convertOfficeDocument(controller, currentBytes, fileName(path), office.format, abort.signal);
        conversion.current = { path: target, bytes, key: crypto.randomUUID() };
      }
      abort.signal.throwIfAborted();
      await controller.publishNewDocument(target, conversion.current.bytes, conversion.current.key);
      if (!abort.signal.aborted) useCenterTabs.getState().openFileTab(projectId, target);
    } catch (failure) {
      if (!abort.signal.aborted) report(failure instanceof Error && failure.name === "OfficeNotInstalledError"
        ? text("Converting needs Office document support. Install it from the bar above the document, then convert again.", "转换需要 Office 文档支持。请在文档上方的提示栏中安装，然后再次转换。")
        : failure instanceof Error && failure.name === "OfficeDisabledError"
        ? text("ONLYOFFICE is turned off. Turn it on in Applications, then convert again.", "ONLYOFFICE 已关闭。请在“应用”中开启，然后再次转换。")
        : failure instanceof Error && /^local_\w+_required$/.test(failure.message)
        ? text("A file is converted on the computer that runs OpenProgram.", "请在运行 OpenProgram 的电脑上转换文件。")
        : failure);
    } finally { if (!abort.signal.aborted) setConverting(false); }
  }
  function convert() {
    if (converting || !office?.conversionRequired || !currentBytes || readOnly) return;
    const expectedExt = `.${office.format}`;
    openPrompt({
      title: text("Save converted file as", "将转换后的文件保存为"),
      description: text(`Enter a target path ending in ${expectedExt}.`, `请输入以 ${expectedExt} 结尾的目标路径。`),
      placeholder: path.replace(/\.[^.]+$/, expectedExt),
      confirmLabel: text("Convert", "转换"),
      initialValue: path.replace(/\.[^.]+$/, expectedExt),
      mono: true,
      validate: (value) => (
        value.trim().toLowerCase().endsWith(expectedExt)
          ? null
          : text(`The new file must use ${expectedExt}.`, `新文件必须使用 ${expectedExt} 扩展名。`)
      ),
      onConfirm: (value) => runConvert(value.trim()),
    });
  }
  async function runConvertImage(target: string) {
    if (converting || !currentBytes || readOnly) return;
    setConverting(true);
    const abort = new AbortController(); conversionAbort.current = abort;
    try {
      await controller.flush();
      const bytes = controller.getState().draft ?? controller.getState().snapshot?.bytes;
      if (!bytes) throw new Error("Image content is unavailable.");
      if (!imageConversion.current || imageConversion.current.path !== target || imageConversion.current.source !== bytes) {
        const output = await convertRasterToPng(bytes, fileName(target), abort.signal);
        imageConversion.current = { source: bytes, path: target, key: crypto.randomUUID(), bytes: output };
      }
      abort.signal.throwIfAborted();
      await controller.publishNewDocument(target, imageConversion.current.bytes, imageConversion.current.key);
      if (!abort.signal.aborted) useCenterTabs.getState().openFileTab(projectId, target);
    } catch (failure) {
      if (!abort.signal.aborted) report(failure);
    } finally { if (!abort.signal.aborted) setConverting(false); }
  }
  function convertImage() {
    if (converting || !currentBytes || readOnly) return;
    openPrompt({
      title: text("Save PNG copy as", "将 PNG 副本保存为"),
      description: text("Choose a new .png file path.", "请输入新的 .png 文件路径。"),
      placeholder: path.replace(/\.[^.]+$/, ".png"),
      confirmLabel: text("Convert", "转换"),
      initialValue: path.replace(/\.[^.]+$/, ".png"),
      mono: true,
      validate: (value) => {
        const trimmed = value.trim();
        return trimmed.toLowerCase().endsWith(".png") && trimmed !== path
          ? null
          : text("Choose a different .png file path.", "请选择另一个 .png 文件路径。");
      },
      onConfirm: (value) => runConvertImage(value.trim()),
    });
  }
  async function showCurrent() {
    await perform(async () => {
      if ((isOffice || (isSvg && mode === "edit")) && !readOnly) await controller.flush();
      selectionRequest.current++; setSelected(null); setMode(restingMode); setLeftLine(lineKey);
    });
  }
  async function switchMode(nextMode: "preview" | "split" | "edit" | "source" | "html-preview") {
    if (isSvg && mode === "edit" && nextMode !== "edit" && !readOnly) {
      await perform(() => controller.flush());
    }
    setSelected(null);
    setLeftLine(lineKey);
    if (nextMode === "edit" || nextMode === "split" || (isSvg && nextMode === "source")) setEditorOpened(true);
    setMode(nextMode);
  }
  async function restore(version: string, side: "before" | "after" = "after") {
    if (!(await confirmAction({
      title: text("Restore this version?", "恢复此版本？"),
      confirmLabel: text("Restore", "恢复"),
    }))) return;
    await perform(async () => { await controller.restore(version, side); showCurrent(); await openHistory(); });
  }
  async function showDisk() {
    await perform(async () => {
      const disk = await controller.readDisk();
      setSelected({ blob: disk.bytes, content: isTextBlob(disk.bytes) ? await disk.bytes.text() : undefined, disk: true });
    });
  }
  async function saveCopy(target: string) {
    const draft = controller.currentDraft();
    if (!draft) return;
    await perform(async () => {
      await controller.publishNewDocument(target, draft, crypto.randomUUID());
      useCenterTabs.getState().openFileTab(projectId, target);
      // The copy holds this draft now; one that was edited meanwhile stays.
      if (controller.currentDraft() === draft) await controller.discardDraft();
    });
  }
  function askForCopy() {
    const name = fileName(path);
    openPrompt({
      title: text("Save a copy as", "将副本保存为"),
      description: text("The copy gets your changes. This file is then shown as it is on disk.", "副本包含你的修改，此文件随后显示磁盘上的内容。"),
      confirmLabel: text("Save", "保存"),
      initialValue: path.slice(0, path.length - name.length) + freeName(name, 2),
      mono: true,
      validate: (value) => value === path ? text("Choose a different file path.", "请选择其他文件路径。") : null,
      onConfirm: saveCopy,
    });
  }
  function exportDraft() {
    if (!state.draft) return;
    const url = URL.createObjectURL(state.draft);
    const link = document.createElement("a");
    link.href = url; link.download = fileName(path);
    document.body.appendChild(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }
  async function saveAsUtf8() {
    if (unknownEncoding && (await currentBytes?.text())?.includes("\ufffd") && !(await confirmAction({
      title: text("Save without the characters that cannot be read?", "保存并丢失无法读取的字符？"),
      description: text("The characters shown as \ufffd are stored as \ufffd and are lost.", "显示为 \ufffd 的字符将存储为 \ufffd，原内容会丢失。")
        + (state.snapshot?.fits?.length ? text(" If another encoding shows them correctly, choose it in the notice first.", "如果有编码能正确显示它们，请先在提示栏中选择该编码。") : ""),
      confirmLabel: text("Save as UTF-8", "保存为 UTF-8"),
      destructive: true,
    }))) return;
    await perform(() => controller.saveAsUtf8());
  }
  async function discard() {
    if (!(await confirmAction({
      title: text("Discard your local changes?", "丢弃本地修改？"),
      description: text("The file is read again from disk.", "将重新读取磁盘文件。"),
      confirmLabel: text("Discard", "丢弃"),
      destructive: true,
    }))) return;
    await perform(async () => { await controller.discardDraft(); showCurrent(); });
  }
  const snapshot = state.snapshot ? { project_id: projectId, path,
    content: isText ? content : undefined, binary: !isText,
    size: currentBytes?.size ?? 0, mtime: state.snapshot.mtime ?? 0, revision: state.snapshot.revision } : null;
  const showModeSwitch = !isOffice && (isHtml || isSvg || (!fixedText && (isText || isRaster)));
  const canConvertPng = !readOnly && isRaster && format.ext !== "png" && !selected;
  const canDownload = isMedia || (state.identity === controller.identity && canDownloadDisk(state));
  const dirtyOrSaving = !readOnly && !isPdf && (state.status === "saving" || state.status === "dirty");

  return <div ref={host} className={styles.window} data-document-window="true" onKeyDown={(event) => {
    if (!readOnly && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
      event.preventDefault();
      void perform(() => controller.flush());
    }
  }}>
    <PreviewToolbar label={text("Document", "文档")} className="gap-1.5 px-2.5">
      <span className={`${styles.title} max-[760px]:hidden`} data-tip={path}><FileTextIcon size={16} aria-hidden />{fileName(path)}</span>
      {dirtyOrSaving && (state.status === "dirty" ? (
        <Button type="button" variant="default" size="sm" aria-label={text("Save document", "保存文档")}
          data-tip={text(`Save changes (${platformKeys("⌘")}S)`, `保存修改 (${platformKeys("⌘")}S)`)} onClick={() => void perform(() => controller.flush())}>
          {text("Save", "保存")}
        </Button>
      ) : (
        <span className={styles.statusPill} role="status">{text("Saving…", "保存中…")}</span>
      ))}
      {/* The modes are icon buttons like Refresh and Download beside them,
          the chosen one held pressed: one size with the rest of the row. */}
      {showModeSwitch && <div className="flex shrink-0 items-center gap-1" role="group" aria-label={text("View", "视图")}>
        {isHtml ? <button type="button" className={styles.iconButton}
          aria-pressed={mode === "preview" && !selected} aria-label={text("Source", "源代码")} data-tip={text("Source", "源代码")}
          onClick={() => void showCurrent()}><Code size={14} aria-hidden /><span className="sr-only">{text("View", "视图")}</span></button>
          : <button type="button" className={styles.iconButton}
          aria-pressed={mode === "preview" && !selected && !(atLine && format.richFormat)} aria-label={text("Preview", "预览")} data-tip={text("Preview", "预览")}
          onClick={() => void showCurrent()}><Eye size={14} aria-hidden /><span className="sr-only">{text("Preview", "预览")}</span></button>}
        {isHtml && <button type="button" className={styles.iconButton} disabled={!state.snapshot || state.restoring || state.renaming}
          aria-pressed={mode === "html-preview" && !selected} aria-label={text("Page preview", "网页视图")} data-tip={text("Page preview", "网页视图")}
          onClick={() => void switchMode("html-preview")}><Globe size={14} aria-hidden /><span className="sr-only">{text("Page preview", "网页视图")}</span></button>}
        {canSplit && <button type="button" className={styles.iconButton} disabled={!state.snapshot || state.restoring || state.renaming}
          aria-pressed={mode === "split" && !selected} aria-label={text("Split", "分屏")} data-tip={text("Split", "分屏")}
          onClick={() => void switchMode("split")}><Columns2 size={14} aria-hidden /><span className="sr-only">{text("Split", "分屏")}</span></button>}
        {!fixedText && (isText || isRaster || isSvg) && <button type="button" className={styles.iconButton} disabled={!state.snapshot || state.restoring || state.renaming}
          aria-pressed={mode === "edit" && !selected} aria-label={text("Edit", "编辑")} data-tip={text("Edit", "编辑")}
          onClick={() => void switchMode("edit")}><PencilLine size={14} aria-hidden /><span className="sr-only">{text("Edit", "编辑")}</span></button>}
        {isSvg && <button type="button" className={styles.iconButton} disabled={!state.snapshot || state.restoring || state.renaming}
          aria-pressed={mode === "source" && !selected} aria-label={text("Source", "源码")} data-tip={text("Source", "源码")}
          onClick={() => void switchMode("source")}><Code size={14} aria-hidden /><span className="sr-only">{text("Source", "源码")}</span></button>}
        <span className={styles.sep} aria-hidden />
      </div>}
      <DocumentToolbarActions
        requestItems={documentRequests.items}
        showConvertOffice={!readOnly && Boolean(office?.conversionRequired) && !selected}
        officeFormat={office?.format}
        convertOfficeDisabled={!currentBytes || converting}
        onConvertOffice={convert}
        showConvertPng={canConvertPng}
        convertPngDisabled={!currentBytes || converting || state.restoring || state.renaming}
        onConvertPng={convertImage}
        refreshDisabled={!state.snapshot || state.restoring || state.renaming}
        onRefresh={() => void refresh()}
        refreshSpinning={state.restoring || state.renaming}
        canOpenPage={canOpenPage}
        openPageDisabled={state.restoring || state.renaming}
        onOpenPage={() => void openPage()}
        editorTarget={fileHere && (isText || isHtml || isSvg) ? { path: savedDiskPath, line: () => lineInView(host.current) } : null}
        editorDisabled={!state.snapshot || state.restoring || state.renaming}
        canDownload={canDownload}
        downloadHref={readOnly ? absRawFileUrl(path, sessionId) : rawFileUrl(projectId, path)}
        downloadName={fileName(path)}
        showHistory={!readOnly}
        historyOpen={historyOpen}
        onToggleHistory={() => { if (historyOpen) setHistoryOpen(false); else void openHistory(); }}
      />
    </PreviewToolbar>
    {documentRequests.dialog}
    {notice && <DocumentNoticeBar notice={notice} actions={{
      refresh: () => void refresh(), saveCopy: askForCopy, showDisk: () => void showDisk(), exportDraft, discard: () => void discard(),
      retry: () => { if (state.snapshot) void perform(() => controller.flush()); else setOpening((turn) => turn + 1); },
      saveAsUtf8: () => void saveAsUtf8(), readAs: (encoding) => void perform(() => controller.refresh(encoding)),
      busy: state.restoring || state.renaming,
      showExternal: documentRequests.showExternal, change: documentRequests.change,
    }} />}
    {documentRequests.note}
    {shownPlace && !(isPdf && shownPlace.at.page) && <div className={styles.subtoolbar} role="status">
      <span>{text(`The link points to ${placeText(shownPlace.at, text)}.`, `链接指向${placeText(shownPlace.at, text)}。`)}</span>
      <button type="button" className={styles.toolButton} onClick={() => setPlace(null)}>{text("Close", "关闭")}</button>
    </div>}
    {selected && <div className={styles.subtoolbar}>
      <span>{selected.disk ? text("Disk version", "磁盘版本") : text("History version", "历史版本")}</span>
      <button type="button" className={styles.toolButton} onClick={showCurrent}>{text("Back to current file", "返回当前文件")}</button>
      {selected.version && <button type="button" className={styles.toolButton} disabled={state.restoring || state.renaming}
        onClick={() => void restore(selected.version!, selected.side)}>{text("Restore this version", "恢复此版本")}</button>}
    </div>}
    {isRaster && editorOpened && mode === "edit" && !selected && <fieldset className={styles.subtoolbar} role="toolbar" aria-label={text("Image tools", "图片工具")} disabled={!rasterReady || state.restoring || state.renaming} style={{border:0,margin:0}}>
      {cropping ? <>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(async editor => {await editor.applyCrop();setCropping(false);})}>{text("Apply crop", "应用裁剪")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(async editor => {await editor.cancelTool();setCropping(false);})}>{text("Cancel crop", "取消裁剪")}</button>
      </> : <>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.rotate())}>{text("Rotate", "旋转")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.flip("horizontal"))}>{text("Flip H", "水平翻转")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.flip("vertical"))}>{text("Flip V", "垂直翻转")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(async editor => {await editor.startCrop();setCropping(true);})}>{text("Crop", "裁剪")}</button>
        <span className={styles.sep} aria-hidden="true" />
        <button type="button" className={styles.toolButton} onClick={() => openPrompt({
          title: text("Add text", "添加文字"),
          description: text("Enter the text to place on the image.", "请输入要添加到图片上的文字。"),
          placeholder: text("Text to add", "要添加的文字"),
          confirmLabel: text("Add", "添加"),
          initialValue: "",
          onConfirm: (value) => imageCommand((editor) => editor.addText(value.trim())),
        })}>{text("Text", "文字")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.addShape("rect"))}>{text("Shape", "形状")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.addShape("circle"))}>{text("Circle", "圆形")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.addShape("line"))}>{text("Line", "直线")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.addShape("arrow"))}>{text("Arrow", "箭头")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.draw())}>{text("Draw", "绘制")}</button>
        <span className={styles.sep} aria-hidden="true" />
        <input
          type="color"
          aria-label={text("Color", "颜色")}
          className="h-(--ui-button-h-sm) w-(--ui-button-h-sm) shrink-0 cursor-pointer rounded-md border border-(--border) bg-(--bg-input) p-0.5"
          value={rasterColor}
          onChange={(event) => {
            const next = event.target.value;
            setRasterColor(next);
            void imageCommand((editor) => editor.setStyle({ color: next }));
          }}
        />
        <SimpleSelect
          size="sm"
          className="w-24 shrink-0"
          aria-label={text("Stroke width", "线宽")}
          value={String(rasterStroke)}
          onValueChange={(value) => {
            const next = Number(value);
            setRasterStroke(next);
            void imageCommand((editor) => editor.setStyle({ strokeWidth: next }));
          }}
          options={[
            { value: "0", label: text("Auto", "自动") },
            { value: "2", label: "2px" },
            { value: "4", label: "4px" },
            { value: "8", label: "8px" },
            { value: "14", label: "14px" },
          ]}
        />
        <span className={styles.sep} aria-hidden="true" />
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.deleteSelected())}>{text("Delete", "删除")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.undo())}>{text("Undo", "撤销")}</button>
        <button type="button" className={styles.toolButton} onClick={() => void imageCommand(editor => editor.redo())}>{text("Redo", "重做")}</button>
      </>}
    </fieldset>}
    <div className={styles.bodyHost}>
      {isRaster && currentBytes && editorOpened && <div className="h-full min-h-0 overflow-auto" hidden={mode !== "edit" || Boolean(selected)}>
        <RasterSurface key={state.editorRevision} controller={controller} bytes={currentBytes} path={path} readOnly={readOnly} mode={mode === "edit" ? "edit" : "preview"} onReady={(value) => { rasterEditor.current = value; setRasterReady(Boolean(value)); }} />
      </div>}
      {isSvg && currentBytes && editorOpened && !fixedText && <div className="h-full min-h-0 overflow-auto" hidden={mode !== "edit" || Boolean(selected)}>
        <Suspense fallback={null}>
          <SvgSurface
            key={state.editorRevision}
            controller={controller}
            bytes={currentBytes}
            path={path}
            readOnly={readOnly}
            mode={mode === "split" ? "preview" : mode}
            onSwitchToSource={() => void switchMode("source")}
          />
        </Suspense>
      </div>}

      {isPdf && currentBytes ? <><div className="h-full min-h-0 overflow-auto" hidden={Boolean(selected)}><PdfSurface saveStatus={state.status} page={shownPlace?.at.page} pageSequence={shownPlace?.sequence} key={state.editorRevision} controller={controller} bytes={currentBytes} path={path} readOnly={readOnly} hideDownload requests={documentRequests.requests} asking={documentRequests.asking} before={documentRequests.asking ? documentRequests.before : undefined} /></div>{selected && <div className="h-full min-h-0 overflow-auto"><FileViewer projectId={projectId} path={path} abs={readOnly} sessionId={sessionId} sourceBlob={selected.blob} inDocumentWindow snapshot={{ project_id: projectId, path, binary: true, size: selected.blob.size, mtime: 0 }} /></div>}</> : isOffice && (currentBytes || officeReadyEarly) ? <><div className="relative h-full min-h-0 overflow-hidden" hidden={Boolean(selected)}><div className="h-full min-h-0 overflow-auto" inert={documentRequests.asking || documentRequests.pointing}><OfficeSurface onEditor={(read) => { readSelection.current = read; }} requests={documentRequests.requests} key={state.editorRevision} controller={controller} bytes={currentBytes} path={path} place={shownPlace?.at} readOnly={officeReadOnly} paneVisible={paneVisible && !selected} mode={mode === "edit" ? "edit" : "preview"} /></div>
        {/* The editor keeps its place behind the content that is picked from. */}
        {documentRequests.asking && currentBytes && <div className="absolute inset-0 z-(--z-sticky) overflow-auto bg-(--bg-primary)"><OfficeContent key={state.editorRevision} controller={controller} bytes={currentBytes} path={path}
          place={documentRequests.near?.place ?? shownPlace?.at} pick={documentRequests.near?.pick} requests={documentRequests.requests} asking before={documentRequests.before} /></div>}
        {documentRequests.pointed}</div>{selected && <div className="h-full min-h-0 overflow-auto"><OfficeSurface key={`${selected.version ?? "disk"}:${selected.side ?? "after"}`} controller={controller} bytes={selected.blob} path={path} readOnly={true} mode="preview" earlier /></div>}</> : selected ? <div className="h-full min-h-0 overflow-auto"><FileViewer projectId={projectId} path={path} abs={readOnly} sessionId={sessionId} sourceBlob={selected.blob} inDocumentWindow
        snapshot={{ project_id: projectId, path, content: selected.content, binary: selected.content === undefined, size: selected.blob.size, mtime: 0 }} /></div> : <div className={isSplit ? `${styles.splitPane} grid grid-cols-2 h-full min-h-0 overflow-hidden` : "h-full min-h-0 overflow-auto"}>
      {!isRaster && editorOpened && (!unknownEncoding || isSvg) && <div hidden={(isSvg ? mode !== "source" : mode !== "edit" && !isSplit) || Boolean(selected)} style={isSplit ? undefined : { height: "100%" }}>
        {fixedText && isSvg ? (
          <NumberedCode content={content} path={path} />
        ) : (
          <fieldset disabled={state.restoring || state.renaming} style={{ border: 0, margin: 0, padding: 0, height: "100%" }}>
            <EditorArea value={content} path={path} onChange={(value) => {
              setContent(value);
              controller.update(value);
              // The editor already owns this generation's text. Only bytes
              // loaded from disk, history, or another editor need decoding.
              editedBytes.current = controller.currentDraft();
            }} />
          </fieldset>
        )}
      </div>}
      {isHtml && (mode === "html-preview" || isSplit) && currentBytes && <div style={isSplit ? undefined : { height: "100%" }}>
        <Suspense fallback={null}>
          <HtmlPreview projectId={projectId} path={path} readOnly={readOnly} sessionId={sessionId} draftContent={content} hasLocalChanges={controller.hasLocalChanges() || isSplit} />
        </Suspense>
      </div>}
      <div hidden={(mode === "edit" && (isRaster || isSvg || editorOpened)) || (isSvg && mode === "source") || (isHtml && (mode === "html-preview" || isSplit)) || Boolean(selected)} style={isSplit ? undefined : { height: "100%" }}>
        {atLine ? (
          decodedBytes ? <NumberedCode key={lineKey} content={content} path={path} line={shownLine} /> : null
        ) : (snapshot || isMedia) ? <FileViewer projectId={projectId} path={path} abs={readOnly} sessionId={sessionId}
          sectionNavigation={(mode === "preview" || mode === "split") && (decodedBytes === currentBytes || editedBytes.current === currentBytes) ? sectionNavigation : undefined}
          onDraftChange={!fixedText ? (value) => {
            setContent(value);
            controller.update(value);
            editedBytes.current = controller.currentDraft();
          } : undefined}
          inDocumentWindow
          cell={shownCell}
          svgSource={isSvg ? content : undefined}
          snapshot={snapshot} sourceBlob={isMedia ? undefined : currentBytes} savedPath={savedImagePath} /> : null}
      </div>
      </div>}
    </div>
    <MotionDrawer open={historyOpen}>
      <aside className={styles.history} aria-label={text("Document history", "文档历史")}>
        <div className={styles.historyHeader}>
          <span>{text("Document history", "文档历史")}</span>
          <Button type="button" variant="ghost" size="icon-xs" aria-label={text("Close history", "关闭历史")}
            onClick={() => setHistoryOpen(false)}>
            <X className="size-3.5" aria-hidden="true" />
          </Button>
        </div>
        {!history.length && !historyCursor && (!historyIndex || historyIndex.state === "complete") && <span className={styles.entryTime}>{text("No retained versions.", "暂无保留的版本。")}</span>}
        {historyIndex?.state === "partial" && <button type="button" className={styles.toolButton} onClick={() => void openHistory()}>
          {text("Continue loading history", "继续加载历史")}</button>}
        {historyIndex?.state === "unavailable" && <span className={styles.entryTime}>{text("Some older model versions are unavailable.", "部分旧模型修改版本不可用。")}</span>}
        {history.map((entry) => <div className={styles.entry} key={entry.version_id}>
          <span className={styles.entryActor}>{entry.actor === "user" ? text("You", "你") : entry.actor === "model" ? text("Model", "模型") : entry.actor || text("Version", "版本")}</span>
          {entry.created_at && <time className={styles.entryTime} dateTime={new Date(entry.created_at * 1000).toISOString()}>{dateText(text, entry.created_at, "exact")}</time>}
          {entry.actor === "model" && entry.status !== "committed" && <span className={styles.entryTime}>{text("After version unavailable", "修改后版本不可用")}</span>}
          <div className="ml-auto inline-flex items-center gap-1">
            <button type="button" className={styles.toolButton} disabled={entry.actor === "model" && (!entry.before_revision || entry.before_revision === "absent")}
              onClick={() => void previewVersion(entry.version_id, "before")}>{text("Before", "之前")}</button>
            <button type="button" className={styles.toolButton} disabled={entry.actor === "model" && (!entry.after_revision || entry.after_revision === "absent")}
              onClick={() => void previewVersion(entry.version_id, "after")}>{text("After", "之后")}</button>
            <button type="button" className={styles.toolButton} disabled={state.restoring || state.renaming || (entry.actor === "model" && (!entry.after_revision || entry.after_revision === "absent"))}
              onClick={() => void restore(entry.version_id)}>{text("Restore", "恢复")}</button>
          </div>
        </div>)}
        {historyCursor && <button type="button" className={styles.toolButton} onClick={() => void openHistory(historyCursor)}>{text("Load more", "加载更多")}</button>}
      </aside>
    </MotionDrawer>
    <Dialog open={Boolean(promptState)} onOpenChange={(open) => { if (!open) { setPromptState(null); setPromptError(null); } }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{promptState?.title}</DialogTitle>
          <DialogDescription>{promptState?.description}</DialogDescription>
        </DialogHeader>
        <form
          className="flex flex-col gap-3"
          onSubmit={(event) => {
            event.preventDefault();
            if (!promptState) return;
            const trimmed = promptValue.trim();
            if (!trimmed) return;
            const validationError = promptState.validate?.(trimmed) ?? null;
            if (validationError) {
              setPromptError(validationError);
              return;
            }
            const run = promptState.onConfirm;
            setPromptState(null);
            setPromptError(null);
            void run(trimmed);
          }}
        >
          <Input
            autoFocus
            className={promptState?.mono ? "font-mono" : undefined}
            value={promptValue}
            placeholder={promptState?.placeholder}
            aria-label={promptState?.title}
            aria-invalid={Boolean(promptError) || undefined}
            aria-describedby={promptError ? promptErrorId : undefined}
            onChange={(event) => {
              setPromptValue(event.target.value);
              if (promptError) setPromptError(null);
            }}
          />
          {promptError ? <p id={promptErrorId} role="alert" className="m-0 text-fs-xs text-(--error-document)">{promptError}</p> : null}
          <DialogFooter>
            <Button type="button" variant="elevated" onClick={() => { setPromptState(null); setPromptError(null); }}>
              {text("Cancel", "取消")}
            </Button>
            <Button type="submit" variant="default" disabled={!promptValue.trim()}>
              {promptState?.confirmLabel}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  </div>;
}
