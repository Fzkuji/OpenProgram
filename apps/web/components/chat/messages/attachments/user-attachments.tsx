"use client";

/**
 * Attachment chips — for BOTH directions of the conversation.
 *
 * Every attached file is referenced in the message by PATH, not inlined:
 * its bytes are saved to the session workdir (uploads), used in place
 * (@-mentions / typed paths), downloaded to the channel account dir
 * (inbound Telegram / Discord / Slack), or produced by the agent and
 * registered with ``send_file``. Whichever it was, the message carries
 * the same one-line ``[attachment: paper.pdf (pdf, 1531 KB) @json "/abs/path"]``
 * mention. The agent reads the file on demand with its ``read``
 * tool — the file body never enters the prompt.
 *
 * Rendering that mention raw in the bubble shows the user ``[attachment:
 * …]`` markers (and, for older chats, inlined ``<file>`` bodies) mixed
 * into their own prose. This module surfaces each attachment as a compact
 * chip — a thumbnail for images — that opens the real file, and keeps the
 * typed text clean. The mentions are read out of ``msg.content`` by
 * ``parseAttachments`` in lib/chat/transcript/message-attachments.ts.
 */
import { lazy, Suspense, useState, type ReactNode } from "react";
import { Folder } from "lucide-react";

import { useTranslation } from "@/lib/i18n";
import { formatBytes } from "@/lib/files/archive";
import { absRawFileUrl } from "@/lib/files/files-shared";
import { isImageAttachment, type ParsedAttachment } from "@/lib/chat/transcript/message-attachments";
import { FileTypeIcon } from "@/components/files/file-type-icon";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import type { AudioAttachment } from "@/lib/chat/transcript/model/rows";
import { AttachmentPreview } from "./attachment-preview";
import { useRowSessionId } from "../list/transcript-view-scope";

const AudioAttachmentList = lazy(() =>
  import("./audio-attachment-card").then((m) => ({ default: m.AudioAttachmentList })),
);

const COLLAPSED_GRID_LIMIT = 4;

function isFolderAttachment(a: ParsedAttachment): boolean {
  const lower = a.meta.trim().toLowerCase();
  return lower.startsWith("folder") || lower.startsWith("文件夹");
}

function formatAttachMeta(
  meta: string,
  text: (en: string, zh: string) => string,
): string {
  if (!meta) return text("File", "文件");
  return meta
    .split(" · ")
    .map((part) => {
      const trimmed = part.trim();
      const kb = /^(\d+(?:\.\d+)?)\s*KB$/i.exec(trimmed);
      if (kb) return formatBytes(Math.round(Number(kb[1]) * 1024));
      if (trimmed.toLowerCase() === "folder") return text("Folder", "文件夹");
      if (/^[a-z0-9]{1,8}$/i.test(trimmed)) return trimmed.toUpperCase();
      return trimmed;
    })
    .filter(Boolean)
    .join(" · ");
}

function AttachIcon({
  attachment,
  size,
}: {
  attachment: ParsedAttachment;
  size: 14 | 20;
}) {
  if (isFolderAttachment(attachment)) {
    return <Folder size={size} className="user-attach-folder-icon" aria-hidden="true" />;
  }
  return <FileTypeIcon name={attachment.filename} size={size} />;
}

/** Attachment chips / macOS-style detached gallery + Finder file cards.
 *  Compact mode (default) stays slim inside queued/rail/editor surfaces;
 *  detached mode renders borderless rounded photos without resting filenames
 *  and subtle Finder-style file cards for UserBubble. */
export function AttachmentChips({
  items,
  audioAttachments,
  msgId,
  sessionId: ownerSessionId,
  pendingPreviews,
  variant = "compact",
}: {
  items: ParsedAttachment[];
  audioAttachments?: readonly AudioAttachment[];
  msgId?: string;
  sessionId?: string | null;
  pendingPreviews?: ReadonlyMap<string, string>;
  variant?: "compact" | "detached";
}) {
  const { text } = useTranslation();
  const rowSessionId = useRowSessionId();
  const sessionId = ownerSessionId === undefined ? rowSessionId : ownerSessionId;
  const [open, setOpen] = useState<ParsedAttachment | null>(null);
  const [brokenImages, setBrokenImages] = useState<ReadonlySet<string>>(() => new Set());
  const [expandedGallery, setExpandedGallery] = useState(false);

  const audioList = audioAttachments ?? [];
  const audioPaths = new Set(audioList.map((a) => a.path).filter((p): p is string => Boolean(p)));
  const visibleItems = audioPaths.size > 0
    ? items.filter((item) => !audioPaths.has(item.path) && !(item.sourcePath && audioPaths.has(item.sourcePath)))
    : items;

  if (visibleItems.length === 0 && audioList.length === 0) return null;

  const markBroken = (key: string) => {
    setBrokenImages((prev) => {
      if (prev.has(key)) return prev;
      const next = new Set(prev);
      next.add(key);
      return next;
    });
  };

  const previewable = visibleItems.filter((item): item is ParsedAttachment & { path: string } => Boolean(item.path));
  const openIndex = open ? Math.max(0, previewable.indexOf(open as ParsedAttachment & { path: string })) : 0;

  const previewModal = open ? (
    <AttachmentPreview
      sessionId={sessionId}
      path={open.path}
      filename={open.filename}
      items={previewable.map((item) => ({ path: item.path, filename: item.filename }))}
      initialIndex={openIndex}
      onClose={() => setOpen(null)}
    />
  ) : null;

  if (variant === "detached") {
    const images: { item: ParsedAttachment; key: string; src: string }[] = [];
    const files: { item: ParsedAttachment; key: string }[] = [];

    visibleItems.forEach((a, i) => {
      const key = `${a.filename}-${i}`;
      const isImage = isImageAttachment(a) && !brokenImages.has(key);
      const src = a.path
        ? absRawFileUrl(a.path, sessionId ?? undefined)
        : pendingPreviews?.get(a.filename);
      if (isImage && src) {
        images.push({ item: a, key, src });
      } else {
        files.push({ item: a, key });
      }
    });

    const wrapHoverTip = (
      title: string,
      detail: string,
      node: ReactNode,
      key: string,
    ) => (
      <HoverTip
        key={key}
        label={<TipBody title={title} detail={detail} />}
        side="top"
      >
        {node as React.ReactElement}
      </HoverTip>
    );

    const visibleImages = images.length > COLLAPSED_GRID_LIMIT && !expandedGallery
      ? images.slice(0, COLLAPSED_GRID_LIMIT)
      : images;
    const hiddenCount = images.length - visibleImages.length;

    return (
      <div className="user-attachments-detached">
        {images.length === 1 ? (() => {
          const only = images[0];
          const metaLabel = formatAttachMeta(only.item.meta, text);
          const media = (
            <img
              className="user-attach-photo-img"
              src={only.src}
              alt={only.item.filename}
              onError={() => markBroken(only.key)}
            />
          );
          if (!only.item.path) {
            return wrapHoverTip(
              only.item.filename,
              metaLabel,
              <span className="user-attach-photo-single" aria-label={`${only.item.filename} · ${metaLabel}`}>
                {media}
              </span>,
              only.key,
            );
          }
          return wrapHoverTip(
            only.item.filename,
            `${metaLabel} · ${text("Click to preview", "点击预览")}`,
            <button
              type="button"
              className="user-attach-photo-single"
              aria-label={`${only.item.filename} · ${metaLabel}`}
              onClick={() => setOpen(only.item)}
            >
              {media}
            </button>,
            only.key,
          );
        })() : null}

        {images.length > 1 ? (
          <div
            className={
              "user-attach-photo-grid "
              + (images.length === 2
                ? "is-count-2"
                : images.length === 3
                  ? "is-count-3"
                  : "is-count-4")
            }
          >
            {visibleImages.map((entry, idx) => {
              const isMoreTile = hiddenCount > 0 && idx === COLLAPSED_GRID_LIMIT - 1;
              const isHero = images.length === 3 && idx === 0;
              const metaLabel = formatAttachMeta(entry.item.meta, text);
              const tileClass = "user-attach-photo-tile" + (isHero ? " is-hero" : "");
              const tipTitle = isMoreTile
                ? text(`Show ${hiddenCount} more images`, `展开其余 ${hiddenCount} 张图片`)
                : entry.item.filename;
              const tipDetail = isMoreTile
                ? text(`${images.length} images total`, `共 ${images.length} 张图片`)
                : `${metaLabel} · ${text("Click to preview", "点击预览")}`;
              const thumb = (
                <>
                  <img
                    src={entry.src}
                    alt={entry.item.filename}
                    onError={() => markBroken(entry.key)}
                  />
                  {isMoreTile ? (
                    <span className="user-attach-more" aria-hidden="true">+{hiddenCount}</span>
                  ) : null}
                </>
              );
              if (!entry.item.path && !isMoreTile) {
                return wrapHoverTip(
                  tipTitle,
                  metaLabel,
                  <span className={tileClass} aria-label={`${entry.item.filename} · ${metaLabel}`}>
                    {thumb}
                  </span>,
                  entry.key,
                );
              }
              return wrapHoverTip(
                tipTitle,
                tipDetail,
                <button
                  type="button"
                  className={tileClass}
                  aria-label={isMoreTile
                    ? text(`Show ${hiddenCount} more images`, `展开其余 ${hiddenCount} 张图片`)
                    : `${entry.item.filename} · ${metaLabel}`}
                  onClick={() => {
                    if (isMoreTile) setExpandedGallery(true);
                    else setOpen(entry.item);
                  }}
                >
                  {thumb}
                </button>,
                entry.key,
              );
            })}
          </div>
        ) : null}

        {files.length > 0 ? (
          <div className="user-attach-files">
            {files.map(({ item: a, key }) => {
              const metaLabel = formatAttachMeta(a.meta, text);
              const tipDetail = a.sourcePath || a.path || metaLabel;
              const inner = (
                <>
                  <span className="user-attach-file-icon" aria-hidden="true">
                    <AttachIcon attachment={a} size={20} />
                  </span>
                  <span className="user-attach-file-copy">
                    <span className="user-attach-file-name">{a.filename}</span>
                    <span className="user-attach-file-meta">{metaLabel}</span>
                  </span>
                </>
              );
              if (!a.path) {
                return wrapHoverTip(
                  a.filename,
                  metaLabel,
                  <span className="user-attach-file-card">{inner}</span>,
                  key,
                );
              }
              return wrapHoverTip(
                a.filename,
                tipDetail,
                <button
                  type="button"
                  className="user-attach-file-card"
                  aria-label={`${a.filename} · ${metaLabel}`}
                  onClick={() => setOpen(a)}
                >
                  {inner}
                </button>,
                key,
              );
            })}
          </div>
        ) : null}

        {audioList.length > 0 ? (
          <Suspense fallback={null}>
            <AudioAttachmentList items={audioList} sessionId={sessionId} msgId={msgId} />
          </Suspense>
        ) : null}

        {previewModal}
      </div>
    );
  }

  return (
    <div className="user-attachments">
      {visibleItems.map((a, i) => {
        const key = `${a.filename}-${i}`;
        const label = a.meta || text("file", "文件");
        const isImage = isImageAttachment(a);
        if (!a.path) {
          const previewUrl = isImage ? pendingPreviews?.get(a.filename) : undefined;
          return (
            <span key={key} className={"user-attach-chip" + (previewUrl ? " user-attach-image" : "")}>
              {previewUrl ? (
                <img className="user-attach-thumb" src={previewUrl} alt={a.filename} />
              ) : (
                <AttachIcon attachment={a} size={14} />
              )}
              <span className="user-attach-name">{a.filename}</span>
              <span className="user-attach-meta">{label}</span>
            </span>
          );
        }
        return (
          <HoverTip
            key={key}
            label={<TipBody title={a.filename} detail={a.sourcePath || a.path} />}
            side="top"
          >
            <button
              type="button"
              className={
                "user-attach-chip user-attach-open"
                + (isImage ? " user-attach-image" : "")
              }
              onClick={() => setOpen(a)}
            >
              {isImage ? (
                <img
                  className="user-attach-thumb"
                  src={absRawFileUrl(a.path, sessionId ?? undefined)}
                  alt={a.filename}
                />
              ) : (
                <AttachIcon attachment={a} size={14} />
              )}
              <span className="user-attach-name">{a.filename}</span>
              <span className="user-attach-meta">{label}</span>
            </button>
          </HoverTip>
        );
      })}
      {previewModal}
    </div>
  );
}
