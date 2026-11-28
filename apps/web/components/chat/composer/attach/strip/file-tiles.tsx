"use client";

/**
 * Composer file attachments: the ``PendingDoc`` record for non-image
 * drops and the preview modal that opens when an attached file or
 * image is clicked. The tiles themselves render in ``attachment-strip``.
 */

import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "@/lib/i18n";
import { Pencil } from "lucide-react";
import { Button } from "@/components/ui/button";
import { formatAttachmentSize, imagePreviewDataUrl, type PendingImage } from "../image/image-attach";
import { ImageAnnotator } from "../image/image-annotator";

export interface PendingDoc {
  id: string;
  filename: string;
  /** Original native path when Electron supplied this File. */
  sourcePath?: string;
  /** Bounded first-level listing, only for folders. */
  directoryListing?: string;
  /** Lower-cased extension without the dot — used for the badge.
   *  Empty when the file has no recognizable extension. */
  ext: string;
  /** Decoded text content — used ONLY for the local preview modal,
   *  never sent to the model (every file is delivered by path, not
   *  inlined). ``null`` for binaries / oversize / read errors. */
  content: string | null;
  /** Raw base64 of the file (no data-URL prefix). Set for any file
   *  under the size cap; sent as a ``type:"document"`` attachment so
   *  the backend persists it under the session workdir and the message
   *  references it by path. */
  dataB64?: string | null;
  /** MIME type of the file, forwarded as the document media_type. */
  mediaType?: string;
  /** Raw size in bytes — surfaced in the tile's hover title. */
  sizeBytes: number;
  /** True while the file is still being read. Shows a subtle
   *  shimmer in place of the badge until reading finishes. */
  loading?: boolean;
  /** Monotonic insertion rank shared with images in the same chat. */
  order?: number;
  /** Set on an attachment a rewind put back. */
  refillId?: number;
  /** Read failure shown on this item; blocks send. */
  error?: string;
}

export function FilePreviewModal(props: { doc?: PendingDoc; image?: PendingImage; sessionId?: string | null; onClose: () => void; onReplaceImage?: (file: File) => Promise<void> | void }) {
  // A selected native file can be outside the session file-access scope.
  // Preview its captured content without requesting backend path access.
  return <LocalFilePreviewModal {...props} />;
}

function LocalFilePreviewModal({
  doc, image, onClose, onReplaceImage,
}: {
  doc?: PendingDoc;
  image?: PendingImage;
  onClose: () => void;
  onReplaceImage?: (file: File) => Promise<void> | void;
}) {
  const { text } = useTranslation();
  const [annotating, setAnnotating] = useState(false);
  const imageSrc = image ? imagePreviewDataUrl(image.attachment) || image.previewUrl || "" : "";
  const dialogRef = useRef<HTMLDivElement>(null);
  const [pdfUrl, setPdfUrl] = useState<string | null>(null);
  useEffect(() => {
    if (!doc?.dataB64 || (doc.ext !== "pdf" && doc.mediaType !== "application/pdf")) return;
    const bytes = Uint8Array.from(atob(doc.dataB64), char => char.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
    setPdfUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [doc?.dataB64, doc?.ext, doc?.mediaType]);
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    dialogRef.current?.querySelector<HTMLButtonElement>("button")?.focus();
    function onKey(e: KeyboardEvent) {
      if (annotating) return;
      if (e.key === "Escape") { e.stopPropagation(); onClose(); }
      // Keep keyboard focus on the preview's own buttons.
      if (e.key === "Tab") {
        e.preventDefault();
        const buttons = Array.from(dialogRef.current?.querySelectorAll<HTMLButtonElement>("button") ?? []);
        const at = buttons.indexOf(document.activeElement as HTMLButtonElement);
        buttons[(at + (e.shiftKey ? buttons.length - 1 : 1)) % buttons.length]?.focus();
      }
    }
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      if (previous?.isConnected) previous.focus();
    };
  }, [onClose, annotating]);
  if (typeof document === "undefined") return null;
  return createPortal(
    <div
      data-native-view-occluder="true"
      onClick={onClose}
      style={{
        position: "fixed",
        inset: 0,
        zIndex: 10_001,
        background: "rgba(0,0,0,0.55)",
        backdropFilter: "blur(2px)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        animation: "overlayIn 140ms ease-out",
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={image?.attachment.filename || doc?.filename || text("Attachment preview", "附件预览")}
        onClick={(e) => e.stopPropagation()}
        style={{
          width: "min(720px, 90vw)",
          maxHeight: "80vh",
          background: "var(--bg-secondary)",
          border: "1px solid var(--border)",
          borderRadius: "var(--radius-xl)",
          display: "flex",
          flexDirection: "column",
          overflow: "hidden",
        }}
      >
        <div
          style={{
            padding: "12px 16px",
            borderBottom: "1px solid var(--border)",
            display: "flex",
            alignItems: "center",
            gap: 8,
          }}
        >
          <span style={{
            fontSize: "var(--fs-sm)",
            color: "var(--text-primary)",
            flex: 1,
            overflowWrap: "anywhere",
            whiteSpace: "normal",
          }}>
            {image?.attachment.filename || doc?.filename || ""}
          </span>
          {onReplaceImage && imageSrc ? (
            <Button variant="ghost" size="icon-xs" onClick={() => setAnnotating(true)} aria-label={text("Annotate", "标注")}>
              <Pencil />
            </Button>
          ) : null}
          <button
            type="button"
            onClick={onClose}
            aria-label={text("Close preview", "关闭预览")}
            style={{
              width: 26, height: 26,
              border: "none",
              borderRadius: 13,
              background: "transparent",
              color: "var(--text-muted)",
              cursor: "pointer",
              fontSize: "var(--fs-title)",
              lineHeight: 1,
            }}
          >×</button>
        </div>
        <div style={{ padding: "10px 16px 0", fontSize: "var(--fs-xs)", color: "var(--text-muted)", overflowWrap: "anywhere" }}>
          <div>{formatAttachmentSize(image?.sizeBytes ?? doc?.sizeBytes, { folder: doc?.ext === "folder" })}</div>
          <div>{image ? text("An original copy is saved with the message when sent.", "发送后，原图副本保存在聊天中。")
            : doc?.sourcePath ? text("Reference to the original file", "引用原文件")
            : text("A copy is saved with the message when sent.", "发送后，文件副本保存在聊天中。")}</div>
          {doc?.sourcePath && <div>{doc.sourcePath}</div>}
          {(image?.error || doc?.error) && <div role="alert">{image?.error || doc?.error}</div>}
        </div>
        <div
          style={{
            flex: 1,
            overflow: "auto",
            padding: 16,
            fontFamily: "var(--font-mono)",
            fontSize: "var(--fs-xs)",
            lineHeight: 1.5,
            color: "var(--text-primary)",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          {image && (imagePreviewDataUrl(image.attachment) || image.previewUrl) ? (
            <img
              src={imagePreviewDataUrl(image.attachment) || image.previewUrl || ""}
              alt={image.attachment.filename || text("image", "图片")}
              style={{
                display: "block",
                maxWidth: "100%",
                maxHeight: "60vh",
                margin: "0 auto",
                objectFit: "contain",
              }}
            />
          ) : pdfUrl ? (
            <iframe title={doc?.filename || "PDF"} src={pdfUrl} style={{width:"100%",height:"55vh",border:0}} />
          ) : doc?.content === null || doc == null ? (
            <span style={{ color: "var(--text-muted)" }}>
              {text(
                "No text preview. The assistant can read this file when the task requires it.",
                "此文件没有文字预览。助手会根据任务需要读取。",
              )}
            </span>
          ) : doc.content || (
            <span style={{ color: "var(--text-muted)" }}>{text("(empty)", "（空）")}</span>
          )}
        </div>
      </div>
      {annotating && image && onReplaceImage ? (
        <ImageAnnotator
          src={imageSrc}
          filename={image.attachment.filename || "image.png"}
          onCancel={() => setAnnotating(false)}
          onSave={(file) => { setAnnotating(false); void Promise.resolve(onReplaceImage(file)).then(onClose); }}
        />
      ) : null}
    </div>,
    document.body,
  );
}
