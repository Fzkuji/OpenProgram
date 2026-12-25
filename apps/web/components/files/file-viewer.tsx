"use client";
import type { FileSectionNavigation } from "@/lib/tabs/panes/file-section-requests";
import { fileName } from "@/lib/files/prose-file-paths";

/** Shared project, attachment and retained-version preview dispatch.
 * FileViewer owns the authorized source URL. Format adapters only consume that
 * source and never resolve project/session paths themselves. Large decoders
 * load when their format is opened, independently of chat startup.
 */
import { lazy, Suspense, useEffect, useMemo, useRef, useState } from "react";
import { Download } from "lucide-react";
import { describeFileFormat } from "@/lib/documents/file-formats";
import { isTextBlob } from "@/lib/files/document/document-types";
import { siblingPath } from "@/lib/model3d/model-formats";
import { translateText, useTranslation } from "@/lib/i18n";
import { useChanged } from "@/lib/net/ws/changes";
import { wsRequest } from "@/lib/net/ws/ws-request";
import {
  absFileReadUrl,
  absRawFileUrl,
  type FileReadResult,
  fileResponseMatchesOwner,
  rawFileUrl,
} from "@/lib/files/files-shared";
import { ImagePreview } from "./preview/image/image-preview";
import { MediaPreview } from "./preview/media-preview";
import { MarkdownPreview } from "./preview/markdown-preview";
import { EditorArea } from "./preview/text-editor";
import { NumberedCode } from "./preview/code-preview";
import styles from "./files-panel.module.css";
import previewStyles from "./preview/preview.module.css";

export { EditorArea, NumberedCode };

const PdfPreview = lazy(() => import("./preview/pdf-preview").then((module) => ({ default: module.PdfPreview })));
const ArchivePreview = lazy(() => import("./preview/archive-preview").then((module) => ({ default: module.ArchivePreview })));
const LayeredImagePreview = lazy(() => import("./preview/image/layered-image-preview").then((module) => ({ default: module.LayeredImagePreview })));
const SvgPreview = lazy(() => import("./preview/image/svg-preview").then((module) => ({ default: module.SvgPreview })));
const TabularPreview = lazy(() => import("./preview/tabular-preview").then((module) => ({ default: module.TabularPreview })));
const StructuredDataPreview = lazy(() => import("./preview/structured-data-preview").then((module) => ({ default: module.StructuredDataPreview })));
const NotebookPreview = lazy(() => import("./preview/notebook-preview").then((module) => ({ default: module.NotebookPreview })));
const MermaidPreview = lazy(() => import("./preview/mermaid-preview").then((module) => ({ default: module.MermaidPreview })));
const LatexPreview = lazy(() => import("./preview/latex-preview").then((module) => ({ default: module.LatexPreview })));
const DiffPreview = lazy(() => import("./preview/diff-preview").then((module) => ({ default: module.DiffPreview })));
const ModelPreview = lazy(() => import("./preview/model-preview").then((module) => ({ default: module.ModelPreview })));
const OfficeFallbackPreview = lazy(() => import("./preview/office-fallback-preview").then((module) => ({ default: module.OfficeFallbackPreview })));
const WorkbenchPreview = lazy(() => import("@/components/workbench/workbench-preview").then((module) => ({ default: module.WorkbenchPreview })));

/** The images `image_generate` can work from. */
const EDITABLE_IMAGES = new Set(["png", "jpg", "jpeg", "webp", "gif", "bmp"]);

/** Attachments already read, by session and path. An attachment does not
 *  change once sent, so a viewer opened again draws it on its first frame. */
const attachmentReads = new Map<string, FileReadResult>();
const ATTACHMENT_READS_KEPT = 32;
function rememberAttachment(key: string, read: FileReadResult): void {
  attachmentReads.delete(key);
  attachmentReads.set(key, read);
  while (attachmentReads.size > ATTACHMENT_READS_KEPT) {
    const oldest = attachmentReads.keys().next().value;
    if (oldest === undefined) break;
    attachmentReads.delete(oldest);
  }
}

function fmtSize(bytes: number): string {
  if (!Number.isFinite(bytes)) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function FileViewer({
  projectId,
  path,
  abs = false,
  sessionId,
  mdRendered = true,
  line,
  cell,
  sectionNavigation,
  draft,
  onDraftChange,
  onLoaded,
  snapshot,
  sourceBlob,
  savedPath,
  svgSource,
  inArchive = false,
  inDocumentWindow = false,
}: {
  projectId: string;
  path: string;
  /** ``path`` is an absolute worker-side path (a chat attachment), read
   *  through the attachment-root-checked HTTP routes instead of the
   *  project-scoped WS action. Never editable in this mode. */
  abs?: boolean;
  /** Scopes the attachment-root check to this session's bound project. */
  sessionId?: string;
  /** Markdown & rich-text files: true → rendered preview, false → source/editor. */
  mdRendered?: boolean;
  /** Text files: opens the source at this line. The file is then a working
   *  file, whose lines move, so it is read again rather than from memory. */
  line?: number;
  /** Notebooks: the preview goes to this cell, counted from 1. */
  cell?: { at: number };
  sectionNavigation?: FileSectionNavigation;
  /** The pane's editor buffer. When set (together with onDraftChange)
   *  the text body renders as the editable gutter+textarea and — for
   *  rendered previews — renders the draft, so an unsaved buffer never
   *  shows stale disk content. */
  draft?: string;
  onDraftChange?: (value: string) => void;
  /** Text files: fires when the read lands (null on failure) so the
   *  tab pane can seed its editor buffer / tell text from binary. */
  onLoaded?: (data: FileReadResult | null) => void;
  snapshot?: FileReadResult | null;
  sourceBlob?: Blob | null;
  /** With ``sourceBlob`` when that is what the file holds now, not an earlier
   *  version: saves the edits and answers the absolute path. */
  savedPath?: () => Promise<string | null>;
  /** Decoded XML text for `.svg` files when interactive sandbox preview is offered. */
  svgSource?: string;
  /** A member previewed from inside an archive: its bytes come in
   *  ``sourceBlob`` and an archive inside it is not opened again. */
  inArchive?: boolean;
  /** Hosted inside DocumentWindow which already renders its own header Download action. */
  inDocumentWindow?: boolean;
}) {
  const format = describeFileFormat(path);
  // Version endpoints return opaque bytes. SVG image decoding requires its
  // media type, and a text is UTF-8 whatever encoding it names. Rendering
  // remains inside img, never inline document markup.
  const blobUrl = useMemo(() => sourceBlob ? URL.createObjectURL(format.ext === "svg"
    ? sourceBlob.slice(0, sourceBlob.size, `image/svg+xml${isTextBlob(sourceBlob) ? ";charset=utf-8" : ""}`) : sourceBlob) : null, [sourceBlob, format.ext]);
  useEffect(() => () => { if (blobUrl) URL.revokeObjectURL(blobUrl); }, [blobUrl]);
  const rawUrl = abs
    ? absRawFileUrl(path, sessionId)
    : rawFileUrl(projectId, path);
  const sourceUrl = blobUrl ?? rawUrl;

  if (line !== undefined) {
    // The source at a line, also of a file with a picture of its own (SVG).
    return <TextViewer projectId={projectId} path={path} abs={abs} sessionId={sessionId} richFormat={null} rendered={false}
      line={line} downloadUrl={sourceUrl} />;
  }
  if (!inArchive && format.archive) {
    return (
      <Suspense fallback={<div className={styles.viewerHint} />}>
        <ArchivePreview source={abs ? { kind: "absolute", path, sessionId } : { kind: "project", projectId, path }} />
      </Suspense>
    );
  }
  if (format.preview === "image") {
    if (format.visualEditor === "svg") {
      return (
        <div className={previewStyles.preview}>
          <Suspense fallback={null}>
            <SvgPreview key={sourceUrl} sourceUrl={sourceUrl} path={path} svgSource={svgSource} hideDownload={inDocumentWindow} />
          </Suspense>
        </div>
      );
    }
    return <div className={previewStyles.preview}><ImagePreview key={sourceUrl} sourceUrl={sourceUrl} path={path} hideDownload={inDocumentWindow}
      editInChat={(!sourceBlob || !!savedPath) && !inArchive && EDITABLE_IMAGES.has(format.ext)} projectId={abs ? null : projectId} savedPath={savedPath} /></div>;
  }
  if (format.preview === "pdf" || format.preview === "layered-image") {
    return (
      <div className={previewStyles.preview}>
        <Suspense fallback={null}>
          {format.preview === "pdf"
            ? <PdfPreview key={sourceUrl} sourceUrl={sourceUrl} path={path} hideDownload={inDocumentWindow} />
            : <LayeredImagePreview key={sourceUrl} sourceUrl={sourceUrl} path={path} hideDownload={inDocumentWindow} />}
        </Suspense>
      </div>
    );
  }
  if (format.preview === "office") {
    return (
      <div className={`${previewStyles.preview} overflow-auto`}>
        <Suspense fallback={null}>
          {sourceBlob ? <OfficeFallbackPreview bytes={sourceBlob} name={path} />
            : <OfficeFallbackPreview identity={abs ? { kind: "attachment", sessionId: sessionId ?? "", path, readOnly: true } : { kind: "project", projectId, path }} />}
        </Suspense>
      </div>
    );
  }
  if (format.preview === "model3d") {
    const resolveSibling = abs ? undefined : (relative: string) => {
      const sibling = siblingPath(path, relative);
      return sibling === null ? null : rawFileUrl(projectId, sibling);
    };
    return (
      <div className={previewStyles.preview}>
        <Suspense fallback={null}>
          <ModelPreview key={sourceUrl} sourceUrl={sourceUrl} path={path} resolveSibling={resolveSibling} hideDownload={inDocumentWindow} />
        </Suspense>
      </div>
    );
  }
  if (format.preview === "audio" || format.preview === "video") {
    return <div className={previewStyles.preview}><MediaPreview key={sourceUrl + format.preview} sourceUrl={sourceUrl} path={path} kind={format.preview} hideDownload={inDocumentWindow} /></div>;
  }

  return (
    <TextViewer
      projectId={projectId}
      path={path}
      abs={abs}
      sessionId={sessionId}
      richFormat={format.richFormat}
      rendered={mdRendered}
      inDocumentWindow={inDocumentWindow}
      cell={cell}
      sectionNavigation={sectionNavigation}
      draft={draft}
      onDraftChange={onDraftChange}
      onLoaded={onLoaded}
      snapshot={snapshot}
      downloadUrl={blobUrl ?? rawUrl}
    />
  );
}

function TextViewer({
  projectId,
  path,
  abs,
  sessionId,
  richFormat,
  rendered,
  line,
  cell,
  inDocumentWindow = false,
  sectionNavigation,
  draft,
  onDraftChange,
  onLoaded,
  snapshot,
  downloadUrl,
}: {
  downloadUrl?: string;
  projectId: string;
  path: string;
  abs?: boolean;
  sessionId?: string;
  richFormat: ReturnType<typeof describeFileFormat>["richFormat"];
  rendered: boolean;
  line?: number;
  cell?: { at: number };
  inDocumentWindow?: boolean;
  sectionNavigation?: FileSectionNavigation;
  draft?: string;
  onDraftChange?: (value: string) => void;
  onLoaded?: (data: FileReadResult | null) => void;
  snapshot?: FileReadResult | null;
}) {
  const { text } = useTranslation();
  const attachmentKey = abs ? `${sessionId ?? ""}\n${path}` : null;
  const fresh = line !== undefined;
  const [loadedData, setData] = useState<FileReadResult | null>(
    () => (attachmentKey && !fresh ? attachmentReads.get(attachmentKey) ?? null : null),
  );
  const data = snapshot ?? loadedData;
  // A read that fails is asked again, quietly, with backoff; the viewer
  // keeps what it shows (or stays blank) meanwhile.
  const readKey = `${projectId}\n${path}\n${abs ? 1 : 0}\n${sessionId ?? ""}`;
  const [retryState, setRetry] = useState({ key: readKey, n: 0 });
  const retry = retryState.key === readKey ? retryState.n : 0;
  // Ref so a changing callback identity never re-triggers the fetch.
  const onLoadedRef = useRef(onLoaded);
  onLoadedRef.current = onLoaded;
  const readAgain = useRef<(() => Promise<void>) | null>(null);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    const failed = (reason: unknown) => {
      if (cancelled) return;
      console.warn("file read failed; reading again", { path, reason });
      onLoadedRef.current?.(null);
      clearTimeout(timer);
      timer = setTimeout(() => setRetry({ key: readKey, n: retry + 1 }), Math.min(30_000, 1000 * 2 ** retry));
    };
    if (snapshot) {
      setData(snapshot);
      onLoadedRef.current?.(snapshot);
      return;
    }
    if (abs) {
      // An attachment is immutable in practice: one read already held is
      // shown at once and not asked for again.
      const held = attachmentKey && !fresh ? attachmentReads.get(attachmentKey) : undefined;
      if (held) {
        setData(held);
        onLoadedRef.current?.(held);
        return;
      }
      if (retry === 0) setData(null);
      fetch(absFileReadUrl(path, sessionId))
        .then(async (r) => (r.ok ? await r.json() as FileReadResult : null))
        .then((res) => {
          if (cancelled) return;
          if (!res) { failed("no file"); return; }
          if (attachmentKey) rememberAttachment(attachmentKey, res);
          setData(res);
          onLoadedRef.current?.(res);
        })
        .catch(failed);
      return () => {
        cancelled = true;
        clearTimeout(timer);
      };
    }
    if (retry === 0) setData(null);
    const read = async () => {
      const res = await wsRequest<FileReadResult>(
        "project_file_read",
        { project_id: projectId, path },
        "project_file_read_result",
        (data) => fileResponseMatchesOwner(data as unknown as Record<string, unknown>, {
          project_id: projectId,
          path,
        }),
        4000,
        { signal: controller.signal },
      );
      if (cancelled) return;
      if (!res || res.project_id !== projectId || res.error || res.path !== path) {
        failed(res?.error ?? translateText("No reply from the worker.", "后端没有响应。"));
        return;
      }
      setData(res);
      onLoadedRef.current?.(res);
    };
    readAgain.current = read;
    void read();
    return () => {
      cancelled = true;
      readAgain.current = null;
      clearTimeout(timer);
      controller.abort();
    };
  }, [projectId, path, abs, sessionId, snapshot, attachmentKey, retry, readKey, fresh]);
  // The Worker tells the key of a file that changed; the text shown stays until the new one is here.
  useChanged("files", () => readAgain.current?.(), loadedData?.watch ? [loadedData.watch] : []);

  if (!data) return <div className={styles.viewerHint} />;

  if (data.binary || data.too_large || data.content === undefined) {
    return (
      <div className={styles.viewerHint}>
        <div className={styles.binaryCard}>
          <div className={styles.binaryName}>{fileName(path)}</div>
          <div className={styles.binaryMeta}>
            {fmtSize(data.size)}
            {data.binary
              ? ` · ${text("binary file", "二进制文件")}`
              : data.too_large
                ? ` · ${text("too large to preview (>1 MB)", "过大，无法预览（>1 MB）")}`
                : ""}
          </div>
          <a
            className={styles.downloadLink}
            href={downloadUrl ?? (abs ? absRawFileUrl(path, sessionId) : rawFileUrl(projectId, path))}
            download={fileName(path)}
          >
            <Download size={14} />
            {text("Download", "下载")}
          </a>
        </div>
      </div>
    );
  }

  const activeText = draft ?? data.content;
  const fallback = <NumberedCode content={activeText} path={path} line={line} />;

  if (rendered && richFormat) {
    switch (richFormat) {
      case "markdown":
        return <MarkdownPreview sectionNavigation={sectionNavigation} source={activeText} projectId={projectId} path={path} abs={abs} sessionId={sessionId} />;
      case "tabular":
        return (
          <div className={previewStyles.preview}>
            <Suspense fallback={null}>
              <TabularPreview source={activeText} path={path} onChange={!abs ? onDraftChange : undefined} />
            </Suspense>
          </div>
        );
      case "notebook":
        return (
          <div className={previewStyles.preview}>
            <Suspense fallback={null}>
              <NotebookPreview source={activeText} fallback={fallback} cell={cell} />
            </Suspense>
          </div>
        );
      case "json":
        return (
          <div className={previewStyles.preview}>
            <Suspense fallback={null}>
              <StructuredDataPreview source={activeText} path={path} onChange={!abs ? onDraftChange : undefined} fallback={fallback} />
            </Suspense>
          </div>
        );
      case "mermaid":
        return (
          <div className={previewStyles.preview}>
            <Suspense fallback={null}>
              <MermaidPreview source={activeText} path={path} hideDownload={inDocumentWindow} inDocumentWindow={inDocumentWindow} readOnly={abs} fallback={fallback} />
            </Suspense>
          </div>
        );
      case "latex":
        return (
          <div className={previewStyles.preview}>
            <Suspense fallback={null}>
              <LatexPreview source={activeText} inDocumentWindow={inDocumentWindow} readOnly={abs} fallback={fallback} />
            </Suspense>
          </div>
        );
      case "diff":
        return (
          <div className={previewStyles.preview}>
            <Suspense fallback={null}>
              <DiffPreview source={activeText} inDocumentWindow={inDocumentWindow} readOnly={abs} fallback={fallback} />
            </Suspense>
          </div>
        );
      case "workbench":
        return (
          <div className="flex h-full min-h-0 flex-1 flex-col">
            <Suspense fallback={null}>
              <WorkbenchPreview source={activeText} projectId={projectId} path={path} readOnly={abs} onChange={!abs ? onDraftChange : undefined} />
            </Suspense>
          </div>
        );
      case "html":
        break;
    }
  }

  // Default for text files: the editable buffer. Falls back to the
  // read-only listing for truncated reads (saving a 1 MB-cut buffer
  // would destroy the tail) and for the one frame before the pane
  // seeds its draft from this read.
  if (draft !== undefined && onDraftChange) {
    return <EditorArea value={draft} onChange={onDraftChange} path={path} />;
  }

  return (
    <div className="flex flex-1 min-h-0 flex-col overflow-hidden">
      {data.truncated ? (
        <div className={`${styles.truncatedNote} px-3 pt-2`}>
          {text("Truncated at 1 MB", "已在 1 MB 处截断")}
        </div>
      ) : null}
      <NumberedCode content={data.content} path={path} line={line} />
    </div>
  );
}
