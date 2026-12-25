"use client";

/**
 * Composer file attachments: the ``PendingDoc`` record for non-image
 * drops and the preview modal that opens when an attached file or
 * image is clicked. The tiles themselves render in ``attachment-strip``.
 */

import React, { useEffect, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { Pencil, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { HoverTip } from "@/components/ui/tooltip";
import { formatAttachmentSize, imagePreviewDataUrl, type PendingImage } from "../image/image-attach";
import { shellPart } from "@/components/shell-part";

const ImageAnnotator = shellPart(() => import("../image/image-annotator").then((m) => m.ImageAnnotator));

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
  const [pdfUrl, setPdfUrl] = useState<string | null>(null);
  useEffect(() => {
    if (!doc?.dataB64 || (doc.ext !== "pdf" && doc.mediaType !== "application/pdf")) return;
    const bytes = Uint8Array.from(atob(doc.dataB64), char => char.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
    setPdfUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [doc?.dataB64, doc?.ext, doc?.mediaType]);

  const title = image?.attachment.filename || doc?.filename || text("Attachment preview", "附件预览");
  return (
    <>
      <Dialog open onOpenChange={(open) => { if (!open && !annotating) onClose(); }}>
        <DialogContent
          showCloseButton={false}
          onEscapeKeyDown={(event) => { if (annotating) event.preventDefault(); }}
          onPointerDownOutside={(event) => { if (annotating) event.preventDefault(); }}
          className="flex max-h-[80vh] w-[min(720px,90vw)] max-w-[min(720px,90vw)] flex-col gap-0 overflow-hidden rounded-xl border border-border bg-bg-secondary p-0 sm:max-w-[min(720px,90vw)]"
        >
          <div className="flex items-center gap-2 border-b border-border px-4 py-2.5">
            <DialogTitle className="min-w-0 flex-1 break-words text-fs-sm font-medium text-text-primary">
              {title}
            </DialogTitle>
            <DialogDescription className="sr-only">
              {text("Attachment preview", "附件预览")}
            </DialogDescription>
            {onReplaceImage && imageSrc ? (
              <HoverTip label={text("Annotate", "标注")}>
                <Button variant="ghost" size="icon-xs" onClick={() => setAnnotating(true)} aria-label={text("Annotate", "标注")}>
                  <Pencil size={14} />
                </Button>
              </HoverTip>
            ) : null}
            <HoverTip label={text("Close preview", "关闭预览")}>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                onClick={onClose}
                aria-label={text("Close preview", "关闭预览")}
              >
                <X size={14} />
              </Button>
            </HoverTip>
          </div>
          <div className="break-words px-4 pt-2.5 text-fs-xs text-text-muted">
            <div>{formatAttachmentSize(image?.sizeBytes ?? doc?.sizeBytes, { folder: doc?.ext === "folder" })}</div>
            <div>{image ? text("An original copy is saved with the message when sent.", "发送后，原图副本保存在聊天中。")
              : doc?.sourcePath ? text("Reference to the original file", "引用原文件")
              : text("A copy is saved with the message when sent.", "发送后，文件副本保存在聊天中。")}</div>
            {doc?.sourcePath && <div>{doc.sourcePath}</div>}
            {(image?.error || doc?.error) && (
              <div role="alert" className="mt-1 text-[var(--accent-red)]">
                {image?.error || doc?.error}
              </div>
            )}
          </div>
          <div className="flex-1 overflow-auto p-4 font-mono text-fs-xs leading-[1.5] whitespace-pre-wrap break-words text-text-primary">
            {image && (imagePreviewDataUrl(image.attachment) || image.previewUrl) ? (
              <img
                src={imagePreviewDataUrl(image.attachment) || image.previewUrl || ""}
                alt={image.attachment.filename || text("image", "图片")}
                className="mx-auto block max-h-[60vh] max-w-full object-contain"
              />
            ) : pdfUrl ? (
              <iframe title={doc?.filename || "PDF"} src={pdfUrl} className="h-[55vh] w-full border-0" />
            ) : doc?.content === null || doc == null ? (
              <span className="text-text-muted">
                {text(
                  "No text preview. The assistant can read this file when the task requires it.",
                  "此文件没有文字预览。助手会根据任务需要读取。",
                )}
              </span>
            ) : doc.content || (
              <span className="text-text-muted">{text("(empty)", "（空）")}</span>
            )}
          </div>
        </DialogContent>
      </Dialog>
      {annotating && image && onReplaceImage ? (
        <ImageAnnotator
          src={imageSrc}
          filename={image.attachment.filename || "image.png"}
          onCancel={() => setAnnotating(false)}
          onSave={(file) => { setAnnotating(false); void Promise.resolve(onReplaceImage(file)).then(onClose); }}
        />
      ) : null}
    </>
  );
}
