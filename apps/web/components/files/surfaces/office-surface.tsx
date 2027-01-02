"use client";

import { FileText } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { officeCapability } from "@/lib/documents/file-formats";
import { fileName } from "@/lib/files/prose-file-paths";
import type { Place } from "@/lib/files/file-place";
import type { DocumentRequests } from "../preview/place-request";
import { useEffectEvent } from "@/lib/hooks/use-effect-event";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { DocumentController } from "@/lib/files/document/document-controller";
import * as officeEditor from "@/lib/documents/office-editor";
import type { IncompleteReadError as IncompleteReadFailure, OfficeEditorInstance } from "@/lib/documents/office-editor";
const { createBoundOfficeEditor, IncompleteReadError, OFFICE_EDITOR_DISABLED, officeHostAvailability } = officeEditor;
import { editorKind, type EditorSelection } from "@/lib/documents/editor-selection";
import { OfficeContent } from "./office-content";
import styles from "./document-window.module.css";
import officeStyles from "./office-surface.module.css";
import { buttonVariants } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

/** Toolbar actions are the app's raised buttons (Undo / Review). */
const BUTTON = cn(buttonVariants({ variant: "elevated", size: "xs" }), styles.button);

/** Two-tier hidden Office iframe policy:
 *  - Keep up to 4 clean hidden ONLYOFFICE iframes warm during active tab switching
 *    so cycling DOCX + PPTX + XLSX + extra tabs never triggers mid-switch reboots.
 *  - After 60 s of continuous inactivity, hibernate older clean hidden editors
 *    beyond the 2 most recent so long sessions bound background OOPIF RAM/timers. */
const MAX_IMMEDIATE_WARM_HIDDEN_OFFICE_EDITORS = 4;
const MAX_IDLE_WARM_HIDDEN_OFFICE_EDITORS = 2;
const HIDDEN_OFFICE_IDLE_TIMEOUT_MS = 60_000;
type HiddenOfficeEntry = {
  id: symbol;
  hiddenAt: number;
  timer: ReturnType<typeof setTimeout> | null;
  isClean: () => boolean;
  hibernate: () => void;
};
const hiddenOfficeLru: HiddenOfficeEntry[] = [];

function clearHiddenEntryTimer(entry: HiddenOfficeEntry): void {
  if (entry.timer !== null) {
    clearTimeout(entry.timer);
    entry.timer = null;
  }
}

function removeHiddenOfficeEntry(id: symbol): void {
  const index = hiddenOfficeLru.findIndex((entry) => entry.id === id);
  if (index >= 0) {
    clearHiddenEntryTimer(hiddenOfficeLru[index]!);
    hiddenOfficeLru.splice(index, 1);
  }
}

function sweepHiddenOfficeLru(cap: number, minIdleMs = 0): void {
  const now = Date.now();
  let cleanHidden = 0;
  for (const candidate of hiddenOfficeLru) {
    if (candidate.isClean()) cleanHidden++;
  }
  for (let i = 0; i < hiddenOfficeLru.length && cleanHidden > cap; ) {
    const candidate = hiddenOfficeLru[i]!;
    if (!candidate.isClean() || (minIdleMs > 0 && now - candidate.hiddenAt < minIdleMs)) {
      i++;
      continue;
    }
    clearHiddenEntryTimer(candidate);
    hiddenOfficeLru.splice(i, 1);
    cleanHidden--;
    candidate.hibernate();
  }
}

function registerHiddenOfficeEntry(entry: Omit<HiddenOfficeEntry, "hiddenAt" | "timer">): void {
  removeHiddenOfficeEntry(entry.id);
  const full: HiddenOfficeEntry = {
    ...entry,
    hiddenAt: Date.now(),
    timer: setTimeout(() => {
      full.timer = null;
      sweepHiddenOfficeLru(MAX_IDLE_WARM_HIDDEN_OFFICE_EDITORS, HIDDEN_OFFICE_IDLE_TIMEOUT_MS);
    }, HIDDEN_OFFICE_IDLE_TIMEOUT_MS),
  };
  hiddenOfficeLru.push(full);
  sweepHiddenOfficeLru(MAX_IMMEDIATE_WARM_HIDDEN_OFFICE_EDITORS);
}

type OfficeSurfaceProps = {
  controller: DocumentController; bytes?: Blob; path: string; readOnly: boolean; mode: "preview" | "edit";
  /** `bytes` are an earlier version, not what the path holds now. */
  earlier?: boolean;
  /** Whether the enclosing file pane is currently visible. Hidden clean tabs beyond
   *  the warm LRU cap hibernate their ONLYOFFICE iframe until revisited. */
  paneVisible?: boolean;
  /** The slide, or the sheet and row, a link names. ONLYOFFICE opens at its own first one; the content shown
   *  without it goes there. */
  place?: Place;
  /** What the user picks in the content shown without ONLYOFFICE can be asked to change. */
  requests?: DocumentRequests;
  /** Gets what tells the editor's selection while an editor is open, and null without one. */
  onEditor?: (readSelection: ReadSelection | null) => void;
};
export type ReadSelection = () => Promise<EditorSelection | null>;

export function OfficeSurface(props: OfficeSurfaceProps) {
  // The editor does not take these formats, so their content alone is shown.
  return officeCapability(props.path) ? <OfficeEditorSurface {...props} /> : <div className="h-full overflow-auto"><OfficeContent {...props} /></div>;
}

function OfficeEditorSurface({ controller, bytes, path, readOnly, mode, earlier, paneVisible = true, place, requests, onEditor }: OfficeSurfaceProps) {
  const { text } = useTranslation();
  const router = useAppRouter();
  const [needsInstall, setNeedsInstall] = useState(false);
  // The ONLYOFFICE application is disabled: the content alone is shown.
  const [disabled, setDisabled] = useState(false);
  const [installRequested, setInstallRequested] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const hasBytes = Boolean(bytes);
  const snapshot = controller?.getState?.()?.snapshot;
  const versionToken = snapshot?.revision || snapshot?.diskVersion || "";
  const canInstantReclaim = !earlier && attempt === 0 && hasBytes
    && Boolean(officeEditor.hasParkedOfficeEditor?.(controller?.identity, versionToken, readOnly));
  const [phase, setPhase] = useState<"resources" | "install" | "document">(() =>
    !earlier && attempt === 0 && !canInstantReclaim && officeEditor.peekCachedOfficeHostAvailability?.()?.available
      ? "document"
      : "resources",
  );
  // How far the download is: the Features page's job for the Office row, which this install is.
  const [progressState, setProgressState] = useState<{ key: string; value: number } | null>(null);
  const [hibernated, setHibernated] = useState(false);
  if (paneVisible && hibernated) setHibernated(false);
  const surfaceId = useRef<symbol | null>(null);
  const host = useRef<HTMLDivElement>(null);
  const editor = useRef<OfficeEditorInstance | null>(null);
  const hibernatingRef = useRef(false);
  const paneVisibleRef = useRef(paneVisible);
  const currentMode = useRef(mode);
  currentMode.current = mode;
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [opened, setOpened] = useState(false);
  const [confirmedReadonly, setConfirmedReadonly] = useState(true);
  const wantReadonly = readOnly || mode === "preview";
  const busy = !error && (loading || confirmedReadonly !== wantReadonly);
  // The editor opens on the bytes and mode of that moment; later edits and
  // mode switches go through the open editor instead of reopening it.
  const editorOpening = useEffectEvent(() => ({ bytes, mode }));
  // A language switch must not reopen the editor and drop its state.
  const message = useEffectEvent(text);
  const announce = useEffectEvent((read: ReadSelection | null) => onEditor?.(read));
  const formatIncompleteRead = useEffectEvent((failure: IncompleteReadFailure) => {
    const { expected, kept } = failure.read;
    const sheets = /\.(xlsx|xlsm|xltx)$/i.test(path);
    return sheets
      ? message(`The built-in editor read only ${kept} of the ${expected} sheets in this file, so it was not opened. The file was not changed. Download it or open it in Excel.`,
        `内置编辑器只读出此文件 ${expected} 个工作表中的 ${kept} 个，所以没有打开。文件没有被改动。可以下载，或在 Excel 中打开。`)
      : message(`The built-in editor read only ${kept} of the ${expected} slides in this file, so it was not opened. The file was not changed. Download it or open it in PowerPoint or Keynote.`,
        `内置编辑器只读出此文件 ${expected} 页幻灯片中的 ${kept} 页，所以没有打开。文件没有被改动。可以下载，或在 PowerPoint、Keynote 中打开。`);
  });
  const isCleanForHibernation = useEffectEvent(() => {
    if (earlier) return false;
    if (controller?.hasLocalChanges?.()) return false;
    if (editor.current?.getState?.().dirty) return false;
    return Boolean(editor.current);
  });
  useEffect(() => {
    paneVisibleRef.current = paneVisible;
    editor.current?.setPaneVisible?.(paneVisible);
    const id = surfaceId.current ??= Symbol("office-surface");
    if (paneVisible) {
      hibernatingRef.current = false;
      removeHiddenOfficeEntry(id);
      return;
    }
    if (earlier || hibernated || !opened) return;
    registerHiddenOfficeEntry({
      id,
      isClean: isCleanForHibernation,
      hibernate: () => {
        hibernatingRef.current = true;
        setHibernated(true);
      },
    });
    return () => removeHiddenOfficeEntry(id);
  }, [paneVisible, earlier, hibernated, opened]);
  useEffect(() => () => {
    if (surfaceId.current) removeHiddenOfficeEntry(surfaceId.current);
  }, []);
  // Evacuate a clean live ONLYOFFICE iframe into the warm close-and-reopen pool
  // before React detaches `host` from the DOM (removing an iframe from the
  // document immediately unloads its browsing context).
  useLayoutEffect(() => () => {
    const instance = editor.current;
    if (!instance || hibernatingRef.current) return;
    editor.current = null;
    void instance.destroy();
  }, [controller, path, readOnly, attempt, installRequested, earlier, hibernated, hasBytes]);
  useEffect(() => {
    if (hibernated) return;
    if (!hasBytes) {
      if (!officeEditor.peekCachedOfficeHostAvailability?.()?.available) {
        officeEditor.prefetchOfficeHost?.();
      }
      return;
    }
    let active = true;
    const abort = new AbortController();
    const session = crypto.randomUUID().replace(/-/g, "").slice(0, 20);
    const { bytes: openingBytes, mode: openingMode } = editorOpening();
    if (!openingBytes) return;
    const openingSnapshot = controller?.getState?.()?.snapshot;
    const openingVersionToken = openingSnapshot?.revision || openingSnapshot?.diskVersion || "";
    const handleEditorError = (failure: Error) => {
      if (!active) return;
      if (failure instanceof IncompleteReadError) {
        editor.current = null;
        announce(null);
        setOpened(false);
        setError(formatIncompleteRead(failure));
        return;
      }
      setError(failure.message);
    };
    const handleReadonlyChange = (value: boolean) => { if (active) setConfirmedReadonly(value); };
    const cleanupEditor = () => {
      active = false;
      abort.abort();
      announce(null);
      const instance = editor.current;
      editor.current = null;
      if (!instance) return;
      if (hibernatingRef.current && instance.destroyNow) {
        void instance.destroyNow();
        return;
      }
      void instance.destroy();
    };
    // Re-claim a live parked iframe synchronously before starting any async work
    // so warm close-and-reopen never flashes `<OfficeContent>` or triggers a
    // redundant `/api/documents/office-preview` fetch.
    const reclaimed = !earlier && attempt === 0 && host.current
      ? officeEditor.tryReclaimParkedOfficeEditor?.({
        container: host.current,
        controller,
        readonly: readOnly,
        earlier,
        allowWarmPark: true,
        revision: openingVersionToken,
        isVisible: () => paneVisibleRef.current,
        deferFidelityCheck: true,
        onReadonlyChange: handleReadonlyChange,
        onError: handleEditorError,
      }) ?? null
      : null;
    if (reclaimed) {
      editor.current = reclaimed;
      setError(null);
      setNeedsInstall(false);
      setDisabled(false);
      setPhase("document");
      setOpened(true);
      reclaimed.setReadonly(readOnly || currentMode.current === "preview");
      setLoading(false);
      announce(async () => await reclaimed.readSelection?.(editorKind(path)) ?? null);
      return cleanupEditor;
    }
    setError(null);
    setOpened(false);
    setNeedsInstall(false);
    setDisabled(false);
    setLoading(true);
    const cachedReady = !earlier && attempt === 0 && Boolean(officeEditor.peekCachedOfficeHostAvailability?.()?.available);
    setPhase(cachedReady ? "document" : "resources");
    setConfirmedReadonly(true);
    void (async () => {
      try {
        let available = await officeHostAvailability(session, fetch, abort.signal);
        if (!active) return;
        if (available.reason === OFFICE_EDITOR_DISABLED) { setDisabled(true); setLoading(false); return; }
        if (!available.available && available.installable) {
          if (!installRequested) { setNeedsInstall(true); setLoading(false); return; }
          setPhase("install");
          const result = await fetch("/api/documents/office-install", { method: "POST", signal: abort.signal });
          if (!result.ok) {
            const failure = await result.json().catch(() => ({})) as { code?: string; version?: string | null; updateTo?: string | null };
            // Cancelled on the Features page: offer the install again.
            if (failure.code === "office_install_cancelled") { if (active) setInstallRequested(false); return; }
            // No release this version reads carries the Office files: a retry cannot help, an update can.
            if (failure.code === "office_release_missing") throw new Error(failure.updateTo
              ? message(`OpenProgram ${failure.version} cannot download Office support: releases before ${failure.updateTo} do not include it. Update OpenProgram to ${failure.updateTo} or newer, then install again.`,
                `OpenProgram ${failure.version} 无法下载 Office 支持：${failure.updateTo} 之前的版本不包含它。请把 OpenProgram 更新到 ${failure.updateTo} 或更高版本后再安装。`)
              : message("No OpenProgram release offers the Office files this version needs. Update OpenProgram to the newest version, then install again.",
                "没有任何 OpenProgram 版本提供此版本所需的 Office 文件。请把 OpenProgram 更新到最新版本后再安装。"));
            throw new Error(message("Installation failed. Check your connection and available disk space, then retry.", "安装失败，请检查网络和可用磁盘空间后重试。"));
          }
          available = await officeHostAvailability(session, fetch, abort.signal);
          if (!available.available) throw new Error(message("Office installation is unavailable.", "Office 安装尚不可用。"));
        }
        if (!active || !host.current) return;
        setPhase("document");
        const instance = await createBoundOfficeEditor({ container: host.current, controller, bytes: openingBytes,
          fileName: fileName(path), hostUrl: available.hostUrl!, readonly: readOnly, initialMode: openingMode, moduleUrl: available.moduleUrl ?? "",
          packageVersion: available.packageVersion, hostBuildId: available.hostBuildId,
          assetManifestDigest: available.assetManifestDigest, selection: earlier ? undefined : available.selection, signal: abort.signal,
          earlier,
          allowWarmPark: !earlier,
          revision: openingVersionToken,
          isVisible: () => paneVisibleRef.current,
          deferFidelityCheck: true,
          onReadonlyChange: handleReadonlyChange,
          onError: handleEditorError });
        if (!active) { await (instance.destroyNow ? instance.destroyNow() : instance.destroy()); return; }
        editor.current = instance;
        setOpened(true);
        instance.setReadonly(readOnly || currentMode.current === "preview");
        setLoading(false);
        announce(async () => await instance.readSelection?.(editorKind(path)) ?? null);
        // After a real ONLYOFFICE iframe finishes opening cleanly, prewarm one standby
        // `waiting-for-activation` host in idle time for the next brand-new Office file.
        if (available?.available && host.current?.querySelector(":scope > iframe")) {
          officeEditor.scheduleOfficeHostPrewarm?.(available);
        }
      } catch (failure) {
        if (!active) return;
        if (failure instanceof IncompleteReadError) {
          setError(formatIncompleteRead(failure));
        } else setError(failure instanceof Error ? failure.message : String(failure));
        setLoading(false);
      }
    })();
    return cleanupEditor;
  }, [controller, path, readOnly, attempt, installRequested, earlier, hibernated, hasBytes]);
  useEffect(() => { if (editor.current) editor.current.setReadonly(wantReadonly); }, [wantReadonly]);
  const installing = loading && phase === "install";
  const progressKey = `${JSON.stringify(controller?.identity ?? null)}:${path}:${attempt}:${installRequested}`;
  const installProgress = installing && progressState?.key === progressKey ? progressState.value : null;
  useEffect(() => {
    if (!installing) return;
    let active = true;
    const read = async () => {
      const report = await fetch("/api/features").then((response) => response.json()).catch(() => null) as
        { features?: { id: string; progress: number | null }[] } | null;
      const progress = report?.features?.find((row) => row.id === "office")?.progress;
      if (active && typeof progress === "number") setProgressState({ key: progressKey, value: progress });
    };
    const poll = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      void read();
    };
    poll();
    const timer = setInterval(poll, 1000);
    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden) void read();
    };
    if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVisibility);
    return () => {
      active = false;
      clearInterval(timer);
      if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [installing, progressKey]);
  useEffect(() => { host.current?.toggleAttribute("inert", busy); }, [busy]);
  const startupError = error !== null && !opened;
  // The Worker offers the editor only to the computer it runs on: a phone or another computer gets the content.
  const elsewhere = startupError && /^local_\w+_required$/.test(error);
  // Without the editor the content is shown below the bar that says why.
  const withContent = disabled || needsInstall || startupError;
  const showOpeningPreview = phase === "document" && loading && !withContent && !hibernated && !canInstantReclaim;
  const content = <div className="min-h-0 flex-1 overflow-auto"><OfficeContent controller={controller} bytes={bytes} path={path} earlier={earlier} place={place} requests={requests} /></div>;
  const bar = "flex flex-wrap items-center gap-2 border-b border-(--border-light) bg-(--bg-secondary) px-3 py-2 text-fs-xs";
  return <div className={`office-editor-surface relative flex h-full min-h-[320px] flex-col overflow-hidden`}>
    <div ref={host} data-office-editor="true" aria-busy={busy} hidden={withContent} className="min-h-0 flex-1"
      style={{ display: withContent ? "none" : undefined, visibility: loading ? "hidden" : "visible" }} />
    {showOpeningPreview && <div data-office-opening-preview="true" className={officeStyles.officeOpeningPreview}>
      <OfficeContent controller={controller} bytes={bytes} path={path} earlier={earlier} place={place} silentError />
    </div>}
    {error && !startupError && <div role="alert" className={`${styles.error} ${officeStyles.officeRuntimeError}`}>{error}</div>}
    {disabled ? <div className="flex min-h-0 flex-1 flex-col">
      <div role="status" className={bar}>
        <FileText size={16} strokeWidth={1.25} aria-hidden="true" />
        <span className={officeStyles.officeLoadingTitle}>{text("ONLYOFFICE is turned off", "ONLYOFFICE 已关闭")}</span>
        <span className={officeStyles.officeLoadingDetail}>{text("Below is the content without its layout. Turn it on in Applications to see and edit the file as it is.", "下面显示不带版式的内容。在“应用”中开启后，可按原样查看和编辑此文件。")}</span>
        <button type="button" className={BUTTON} onClick={() => router.push("/applications")}>{text("Open Applications", "打开“应用”")}</button>
      </div>
      {content}
    </div> : needsInstall ? <div className="flex min-h-0 flex-1 flex-col">
      <div className={bar}>
        <FileText size={16} strokeWidth={1.25} aria-hidden="true" />
        <span className={officeStyles.officeLoadingTitle}>{text("Install Office document support", "安装 Office 文档支持")}</span>
        <span className={officeStyles.officeLoadingDetail}>{text("Below is the content without its layout. ONLYOFFICE shows and edits the file as it is, on this device. Optional download: about 699 MiB.", "下面显示不带版式的内容。ONLYOFFICE 可在本机按原样查看和编辑此文件。可选下载约 699 MiB。")}</span>
        <a href="https://github.com/ONLYOFFICE/DocumentServer/blob/master/LICENSE.txt" target="_blank" rel="noreferrer" className={officeStyles.officeLoadingDetail}>{text("ONLYOFFICE license (AGPLv3)", "ONLYOFFICE 许可证（AGPLv3）")}</a>
        {dismissed ? <button type="button" className={BUTTON} onClick={() => setDismissed(false)}>{text("Installation options", "安装选项")}</button> : <div className="flex gap-[8px] mt-[4px]">
          <button type="button" className={BUTTON} onClick={() => setDismissed(true)}>{text("Cancel", "取消")}</button>
          <button type="button" className={BUTTON} onClick={() => setInstallRequested(true)}>{text("Install", "安装")}</button>
        </div>}
      </div>
      {content}
    </div> : elsewhere ? <div className="flex min-h-0 flex-1 flex-col">
      <div role="status" className={bar}>
        <FileText size={16} strokeWidth={1.25} aria-hidden="true" />
        <span className={officeStyles.officeLoadingDetail}>{text("This is the content without its layout. The file can be edited on the computer that runs OpenProgram.", "这里显示不带版式的内容。可在运行 OpenProgram 的电脑上编辑此文件。")}</span>
      </div>
      {content}
    </div> : startupError ? <div className="flex min-h-0 flex-1 flex-col">
      <div role="alert" className={bar}>
        <FileText size={16} strokeWidth={1.25} aria-hidden="true" />
        <span className={officeStyles.officeLoadingTitle}>{text("The editor could not open this document. Below is its content without its layout.", "编辑器无法打开此文档。下面显示不带版式的内容。")}</span>
        <span className={officeStyles.officeLoadingDetail}>{error}</span>
        <button type="button" className={BUTTON} onClick={() => setAttempt(value => value + 1)}>{text("Retry", "重试")}</button>
      </div>
      {content}
    </div> : installing && <div role="status" className={officeStyles.officeLoading}>
      {/* The install the user asked for shows its progress; opening a
          document says nothing while it opens. */}
      {/* The span turns, not the svg: an SVG element turns on the main thread. */}
      <Spinner className="size-6 [&>svg]:stroke-[1.5]" />
      <span className={officeStyles.officeLoadingTitle}>{text("Downloading and installing Office support…", "正在下载并安装 Office 支持…")}{installProgress == null ? "" : ` ${Math.round(installProgress * 100)}%`}</span>
      <span className={officeStyles.officeLoadingDetail}>{fileName(path)}</span>
    </div>}
  </div>;
}
