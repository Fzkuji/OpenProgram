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
 * mention. The agent reads the file on demand with its ``read`` / ``pdf``
 * tools — the file body never enters the prompt.
 *
 * Rendering that mention raw in the bubble shows the user ``[attachment:
 * …]`` markers (and, for older chats, inlined ``<file>`` bodies) mixed
 * into their own prose. This module surfaces each attachment as a compact
 * chip — a thumbnail for images — that opens the real file, and keeps the
 * typed text clean. The mentions are read out of ``msg.content`` by
 * ``parseAttachments`` in lib/chat/transcript/message-attachments.ts.
 */
import { useState } from "react";

import { useTranslation } from "@/lib/i18n";
import { absRawFileUrl } from "@/lib/files/files-shared";
import { isImageAttachment, type ParsedAttachment } from "@/lib/chat/transcript/message-attachments";
import { AttachmentPreview } from "./attachment-preview";
import { useRowSessionId } from "../list/transcript-view-scope";

function FileGlyph() {
  return (
    <svg
      className="user-attach-glyph"
      width="14"
      height="14"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
      <polyline points="14 2 14 8 20 8" />
    </svg>
  );
}

/** Attachment chips. A chip with a path opens the real file in a
 *  preview overlay; images render as a thumbnail off the raw endpoint
 *  instead of a file glyph. A path-less chip (upload still in flight,
 *  legacy inlined `<file>` block, oversize file that was never stored)
 *  stays a plain label — there is nothing to open. */
export function AttachmentChips({
  items,
  sessionId: ownerSessionId,
  pendingPreviews,
}: {
  items: ParsedAttachment[];
  sessionId?: string | null;
  pendingPreviews?: ReadonlyMap<string, string>;
}) {
  const { text } = useTranslation();
  const rowSessionId = useRowSessionId();
  const sessionId = ownerSessionId === undefined ? rowSessionId : ownerSessionId;
  const [open, setOpen] = useState<ParsedAttachment | null>(null);
  if (items.length === 0) return null;
  return (
    <div className="user-attachments">
      {items.map((a, i) => {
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
                <FileGlyph />
              )}
              <span className="user-attach-name">{a.filename}</span>
              <span className="user-attach-meta">{label}</span>
            </span>
          );
        }
        return (
          <button
            key={key}
            type="button"
            className={
              "user-attach-chip user-attach-open"
              + (isImage ? " user-attach-image" : "")
            }
            title={`${a.filename} — ${a.sourcePath || a.path}`}
            onClick={() => setOpen(a)}
          >
            {isImage ? (
              <img
                className="user-attach-thumb"
                src={absRawFileUrl(a.path, sessionId ?? undefined)}
                alt={a.filename}
              />
            ) : (
              <FileGlyph />
            )}
            <span className="user-attach-name">{a.filename}</span>
            <span className="user-attach-meta">{label}</span>
          </button>
        );
      })}
      {open ? (
        <AttachmentPreview
          sessionId={sessionId}
          path={open.path}
          filename={open.filename}
          onClose={() => setOpen(null)}
        />
      ) : null}
    </div>
  );
}
