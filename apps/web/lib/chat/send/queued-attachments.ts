import type { PendingImage } from "@/components/chat/composer/attach/image/image-attach";
import type { PendingDoc } from "@/components/chat/composer/attach/strip/file-tiles";
import { beginsReply } from "../../research/command.ts";
import { buildAttachmentEnvelope } from "./attachment-marker.ts";

export type QueuedRecording = { id: string; placeholder: string };

export interface QueuedAttachments {
  images?: PendingImage[];
  docs?: PendingDoc[];
}

/** Attachment IDs, in payload order, without paths or file contents. */
export function queuedAttachmentIds({ images = [], docs = [] }: QueuedAttachments): string[] {
  return [...images, ...docs].map(file => file.id);
}

/** A restored file or an explicit replacement needs usable bytes, or
 * a native path for a document that the worker reads directly. */
export function queuedFilesReady({ images = [], docs = [] }: QueuedAttachments): boolean {
  return images.length + docs.length > 0
    && images.every(image => !image?.loading && !image?.error && typeof image?.attachment?.data === "string" && image.attachment.data.length > 0)
    && docs.every(doc => doc && !doc.loading && !doc.error
      && (doc.sourcePath || (typeof doc.dataB64 === "string" && (doc.dataB64.length > 0 || doc.sizeBytes === 0))));
}

/** Queue owns its bytes; composer cleanup may revoke the original object URL. */
export function snapshotQueuedAttachments({ images = [], docs = [] }: QueuedAttachments) {
  return {
    images: images.map(image => ({
      ...image,
      attachment: { ...image.attachment },
      previewUrl: `data:${image.attachment.media_type};base64,${image.attachment.data}`,
    })),
    docs: docs.map(doc => ({ ...doc })),
  };
}

export function queuedHasAttachments(row: QueuedAttachments): boolean {
  return Boolean(row.images?.length || row.docs?.length);
}

/** Direct sends and recovered drafts must frame attachments identically:
 * even a different separator would change the original request fingerprint. */
export function queuedMessagePayload(row: QueuedAttachments & { text: string; recording?: QueuedRecording }) {
  const { mentions, imagesPayload, docsPayload } = buildAttachmentEnvelope(row.images ?? [], row.docs ?? []);
  const files = mentions.join("\n");
  // A command is known by its first word: its files follow it.
  const text = !files ? row.text : beginsReply(row.text) ? `${row.text}\n\n${files}` : `${files}\n\n${row.text}`;
  return {
    text: row.recording ? [text, row.recording.placeholder].filter(Boolean).join("\n\n") : text,
    ...(row.recording ? { recording: row.recording.id } : {}),
    attachments: [...imagesPayload, ...docsPayload],
    hasAttachments: queuedHasAttachments(row),
  };
}
