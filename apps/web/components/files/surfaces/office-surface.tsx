"use client";

import { FileText } from "lucide-react";
import { useTranslation } from "@/lib/i18n";
import { officeCapability } from "@/lib/documents/file-formats";
import { fileName } from "@/lib/files/prose-file-paths";
import type { Place } from "@/lib/files/file-place";
import type { DocumentRequests } from "../preview/place-request";
import { useEffectEvent } from "@/lib/hooks/use-effect-event";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { useEffect, useRef, useState } from "react";
import type { DocumentController } from "@/lib/files/document/document-controller";
import { createBoundOfficeEditor, IncompleteReadError, OFFICE_EDITOR_DISABLED, officeHostAvailability, type OfficeEditorInstance } from "@/lib/documents/office-editor";
import { editorKind, type EditorSelection } from "@/lib/documents/editor-selection";
import { OfficeContent } from "./office-content";
import styles from "./document-window.module.css";
import officeStyles from "./office-surface.module.css";
import { buttonVariants } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

/** Toolbar actions are the app's raised buttons (Undo / Review). */
const BUTTON = cn(buttonVariants({ variant: "elevated", size: "xs" }), styles.button);

type OfficeSurfaceProps = {
  controller: DocumentController; bytes: Blob; path: string; readOnly: boolean; mode: "preview" | "edit";
  /** `bytes` are an earlier version, not what the path holds now. */
  earlier?: boolean;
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

function OfficeEditorSurface({ controller, bytes, path, readOnly, mode, earlier, place, requests, onEditor }: OfficeSurfaceProps) {
  const { text } = useTranslation();
  const router = useAppRouter();
  const [needsInstall, setNeedsInstall] = useState(false);
  // The ONLYOFFICE application is disabled: the content alone is shown.
  const [disabled, setDisabled] = useState(false);
  const [installRequested, setInstallRequested] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [phase, setPhase] = useState<"resources" | "install" | "document">("resources");
  // How far the download is: the Features page's job for the Office row, which this install is.
  const [progressState, setProgressState] = useState<{ key: string; value: number } | null>(null);
  const host = useRef<HTMLDivElement>(null);
  const editor = useRef<OfficeEditorInstance | null>(null);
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
  useEffect(() => {
    let active = true;
    const abort = new AbortController();
    setError(null);
    setOpened(false);
    setNeedsInstall(false);
    setDisabled(false);
    setLoading(true);
    setPhase("resources");
    setConfirmedReadonly(true);
    const session = crypto.randomUUID().replace(/-/g, "").slice(0, 20);
    const { bytes: openingBytes, mode: openingMode } = editorOpening();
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
          onReadonlyChange: (value) => { if (active) setConfirmedReadonly(value); },
          onError: (failure) => { if (active) setError(failure.message); } });
        if (!active) { await instance.destroy(); return; }
        editor.current = instance;
        setOpened(true);
        instance.setReadonly(readOnly || currentMode.current === "preview");
        setLoading(false);
        announce(async () => await instance.readSelection?.(editorKind(path)) ?? null);
      } catch (failure) {
        if (!active) return;
        if (failure instanceof IncompleteReadError) {
          const { expected, kept } = failure.read;
          const sheets = /\.(xlsx|xlsm|xltx)$/i.test(path);
          setError(sheets
            ? message(`The built-in editor read only ${kept} of the ${expected} sheets in this file, so it was not opened. The file was not changed. Download it or open it in Excel.`,
              `内置编辑器只读出此文件 ${expected} 个工作表中的 ${kept} 个，所以没有打开。文件没有被改动。可以下载，或在 Excel 中打开。`)
            : message(`The built-in editor read only ${kept} of the ${expected} slides in this file, so it was not opened. The file was not changed. Download it or open it in PowerPoint or Keynote.`,
              `内置编辑器只读出此文件 ${expected} 页幻灯片中的 ${kept} 页，所以没有打开。文件没有被改动。可以下载，或在 PowerPoint、Keynote 中打开。`));
        } else setError(failure instanceof Error ? failure.message : String(failure));
        setLoading(false);
      }
    })();
    return () => { active = false; abort.abort(); announce(null); const instance = editor.current; editor.current = null; if (instance) void instance.destroy(); };
  }, [controller, path, readOnly, attempt, installRequested, earlier]);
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
    void read();
    const timer = setInterval(() => void read(), 1000);
    return () => { active = false; clearInterval(timer); };
  }, [installing, progressKey]);
  useEffect(() => { host.current?.toggleAttribute("inert", busy); }, [busy]);
  const startupError = error !== null && !opened;
  // The Worker offers the editor only to the computer it runs on: a phone or another computer gets the content.
  const elsewhere = startupError && /^local_\w+_required$/.test(error);
  // Without the editor the content is shown below the bar that says why.
  const withContent = disabled || needsInstall || startupError;
  const content = <div className="min-h-0 flex-1 overflow-auto"><OfficeContent controller={controller} bytes={bytes} path={path} earlier={earlier} place={place} requests={requests} /></div>;
  const bar = "flex flex-wrap items-center gap-2 border-b border-(--border-light) bg-(--bg-secondary) px-3 py-2 text-fs-xs";
  return <div className={`office-editor-surface relative flex h-full min-h-[320px] flex-col overflow-hidden`}>
    <div ref={host} data-office-editor="true" aria-busy={busy} hidden={withContent} className="min-h-0 flex-1"
      style={{ display: withContent ? "none" : undefined, visibility: loading ? "hidden" : "visible" }} />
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
