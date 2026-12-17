"use client";

import React, { useState } from "react";
import { Folder } from "lucide-react";

import { useTranslation } from "@/lib/i18n";
import { FileTypeIcon } from "@/components/files/file-type-icon";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import {
  formatAttachmentLabel,
  formatAttachmentSize,
  type PendingImage,
} from "../image/image-attach";
import { FilePreviewModal, type PendingDoc } from "./file-tiles";
import {
  orderedComposerAttachments,
} from "../attachment-session-cache";
import styles from "./attachment-strip.module.css";

interface AttachmentStripProps {
  sessionId?: string | null;
  readOnly?: boolean;
  pendingImages: PendingImage[];
  pendingDocs: PendingDoc[];
  imageError: string | null;
  fileInputRef: React.RefObject<HTMLInputElement | null>;
  onFileInputChange: (e: React.ChangeEvent<HTMLInputElement>) => void;
  onRemoveImage: (id: string) => void;
  /** Present when a staged image can be annotated and replaced. */
  onReplaceImage?: (id: string, file: File) => Promise<void> | void;
  onRemoveDoc: (id: string) => void;
  onDismissError: () => void;
}

function extensionOfImage(image: PendingImage): string {
  const filename = image.attachment.filename || "";
  const dot = filename.lastIndexOf(".");
  if (dot > 0) return filename.slice(dot + 1).toLowerCase();
  return (image.attachment.media_type.split("/")[1] || "png").replace("jpeg", "jpg");
}

function itemMeta(
  label: string,
  size: string,
  loading: boolean | undefined,
  error: string | undefined,
  reading: string,
  failed: string,
): string {
  const base = size ? `${label} · ${size}` : label;
  if (loading) return `${base} · ${reading}`;
  if (error) return `${base} · ${failed}`;
  return base;
}

export function AttachmentStrip({
  readOnly = false,
  sessionId,
  pendingImages,
  pendingDocs,
  imageError,
  fileInputRef,
  onFileInputChange,
  onRemoveImage,
  onReplaceImage,
  onRemoveDoc,
  onDismissError,
}: AttachmentStripProps) {
  const { text } = useTranslation();
  const ordered = orderedComposerAttachments({
    images: pendingImages,
    docs: pendingDocs,
  });
  const [preview, setPreview] = useState<
    | { kind: "image"; item: PendingImage }
    | { kind: "doc"; item: PendingDoc }
    | null
  >(null);
  const failedName = ordered.find((entry) => entry.item.error)?.item;
  const failedLabel = failedName
    && ("filename" in failedName
      ? failedName.filename
      : failedName.attachment.filename || "file");

  if (ordered.length === 0 && !imageError) {
    return (
      <input
        ref={fileInputRef}
        type="file"
        accept="*/*"
        multiple
        onChange={onFileInputChange}
        className={styles.fileInput}
      />
    );
  }

  return (
    <>
      <input
        ref={fileInputRef}
        type="file"
        accept="*/*"
        multiple
        onChange={onFileInputChange}
        className={styles.fileInput}
      />
      <div className={styles.attachmentStrip} data-attachment-strip>
        {ordered.map((entry) => {
          if (entry.kind === "image") {
            const image = entry.item;
            const label = formatAttachmentLabel(extensionOfImage(image));
            const size = formatAttachmentSize(image.sizeBytes);
            const state = image.loading ? "loading" : image.error ? "error" : "ready";
            const name = image.attachment.filename || text("image", "图片");
            const metaText = itemMeta(
              label,
              size,
              image.loading,
              image.error,
              text("Reading…", "读取中…"),
              text("Read failed", "读取失败"),
            );
            if (image.previewUrl && !image.error) {
              const tileClass = [
                styles.imageTile,
                image.loading ? styles.attachmentItemPending : "",
              ].filter(Boolean).join(" ");
              return (
                <div
                  key={image.id}
                  className={tileClass}
                  data-attachment-id={image.id}
                  data-attachment-state={state}
                >
                  <HoverTip
                    label={<TipBody title={name} detail={metaText} />}
                    side="top"
                  >
                    <button
                      type="button"
                      className={styles.imagePreview}
                      data-attachment-preview
                      aria-label={`${name} · ${metaText} · ${text("click to preview", "点击预览")}`}
                      onClick={() => setPreview({ kind: "image", item: image })}
                    >
                      <img
                        src={image.previewUrl}
                        alt=""
                        className={styles.imageThumbImg}
                      />
                      <span className="sr-only">{`${name} · ${metaText}`}</span>
                    </button>
                  </HoverTip>
                  {!readOnly && <button
                    type="button"
                    className={styles.tileRemove}
                    data-attachment-remove
                    aria-label={`${text("Remove", "移除")} ${name}`}
                    onClick={() => onRemoveImage(image.id)}
                  >
                    <span className={styles.removeIcon} aria-hidden="true">×</span>
                  </button>}
                </div>
              );
            }
            const className = [
              styles.attachmentItem,
              image.loading ? styles.attachmentItemPending : "",
              image.error ? styles.attachmentItemError : "",
            ].filter(Boolean).join(" ");
            return (
              <div
                key={image.id}
                className={className}
                data-attachment-id={image.id}
                data-attachment-state={state}
              >
                <button
                  type="button"
                  className={styles.preview}
                  data-attachment-preview
                  aria-label={`${name} · ${size} · ${text("click to preview", "点击预览")}`}
                  onClick={() => setPreview({ kind: "image", item: image })}
                >
                  <span className={styles.iconWell} aria-hidden="true">
                    <FileTypeIcon name={name} size={20} />
                  </span>
                  <span className={styles.copy}>
                    <span className={styles.name}>{name}</span>
                    <span className={styles.meta}>{metaText}</span>
                  </span>
                </button>
                {!readOnly && <button
                  type="button"
                  className={styles.tileRemove}
                  data-attachment-remove
                  aria-label={`${text("Remove", "移除")} ${name}`}
                  onClick={() => onRemoveImage(image.id)}
                >
                  <span className={styles.removeIcon} aria-hidden="true">×</span>
                </button>}
              </div>
            );
          }
          const doc = entry.item;
          const folder = doc.ext === "folder";
          const knownFormat = ({ "application/pdf": "pdf", "text/csv": "csv", "application/json": "json", "text/plain": "txt" } as Record<string, string>)[doc.mediaType || ""];
          const rawLabel = formatAttachmentLabel(doc.ext || knownFormat || "");
          const label = rawLabel === "Folder" ? text("Folder", "文件夹") : rawLabel === "File" ? text("File", "文件") : rawLabel;
          const size = formatAttachmentSize(doc.sizeBytes, { folder });
          const state = doc.loading ? "loading" : doc.error ? "error" : "ready";
          const className = [
            styles.attachmentItem,
            doc.loading ? styles.attachmentItemPending : "",
            doc.error ? styles.attachmentItemError : "",
          ].filter(Boolean).join(" ");
          const metaText = itemMeta(
            label,
            size,
            doc.loading,
            doc.error,
            text("Reading…", "读取中…"),
            text("Read failed", "读取失败"),
          );
          return (
            <div
              key={doc.id}
              className={className}
              data-attachment-id={doc.id}
              data-attachment-state={state}
            >
              <button
                type="button"
                className={styles.preview}
                data-attachment-preview
                aria-label={`${doc.filename} · ${size || label} · ${text("click to preview", "点击预览")}`}
                onClick={() => setPreview({ kind: "doc", item: doc })}
              >
                <span className={styles.iconWell} aria-hidden="true">
                  {folder ? (
                    <Folder size={20} className={styles.folderIcon} />
                  ) : (
                    <FileTypeIcon name={doc.filename} size={20} />
                  )}
                </span>
                <span className={styles.copy}>
                  <span className={styles.name}>{doc.filename}</span>
                  <span className={styles.meta}>{metaText}</span>
                </span>
              </button>
              {!readOnly && <button
                type="button"
                className={styles.tileRemove}
                data-attachment-remove
                aria-label={`${text("Remove", "移除")} ${doc.filename}`}
                onClick={() => onRemoveDoc(doc.id)}
              >
                <span className={styles.removeIcon} aria-hidden="true">×</span>
              </button>}
            </div>
          );
        })}
        {(imageError || failedLabel) && (
          <div className={styles.errorNote}>
            {imageError || text(
              `Cannot read ${failedLabel}. Add it again or remove it.`,
              `无法读取 ${failedLabel}。请重新添加或移除。`,
            )}
            {imageError ? (
              <button
                type="button"
                onClick={onDismissError}
                aria-label={text("Dismiss image error", "关闭图片错误")}
                className={styles.remove}
              >
                ×
              </button>
            ) : null}
          </div>
        )}
      </div>
      {preview?.kind === "image" && (
        <FilePreviewModal
          sessionId={sessionId}
          image={preview.item}
          onClose={() => setPreview(null)}
          onReplaceImage={!readOnly && onReplaceImage && !preview.item.loading && !preview.item.error
            ? (file) => onReplaceImage(preview.item.id, file) : undefined}
        />
      )}
      {preview?.kind === "doc" && (
        <FilePreviewModal
          sessionId={sessionId}
          doc={preview.item}
          onClose={() => setPreview(null)}
        />
      )}
    </>
  );
}
