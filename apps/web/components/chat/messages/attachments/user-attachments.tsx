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
 * typed text clean. It runs at DISPLAY time only: it parses ``msg.content``
 * into ``{ attachments, text }`` without mutating what was sent to the
 * model. Legacy ``<file>`` / ``[attached:]`` forms are still recognised so
 * historical messages render cleanly too.
 */
import { useState } from "react";

import { useTranslation } from "@/lib/i18n";
import { absRawFileUrl } from "@/lib/files/files-shared";
import { extractAttachmentMentions } from "@/lib/chat/send/attachment-marker";
import { AttachmentPreview } from "./attachment-preview";
import type { RecordingInfo } from "../../recording/recording-card";
import { useRowSessionId } from "../list/transcript-view-scope";

export interface ParsedAttachment {
  /** Original wire representation, preserved by the message editor. */
  raw?: string;
  filename: string;
  /** dim secondary line, e.g. ``pdf · 1531 KB`` or ``text file``. */
  meta: string;
  kind: "binary" | "file";
  /** Absolute path on the worker's disk, once one exists. Empty while a
   *  browser upload's optimistic bubble is still in flight (the backend
   *  appends the encoded path when the bytes land) — a chip with no path
   *  renders, it just isn't clickable yet. */
  path: string;
  /** Original local path kept for provenance when ``path`` points at an
   * immutable session preview copy. */
  sourcePath?: string;
}

const IMAGE_EXTS = new Set(["png", "jpg", "jpeg", "gif", "webp", "svg", "ico", "bmp"]);

function extOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
}

export function isImageAttachment(a: ParsedAttachment): boolean {
  return IMAGE_EXTS.has(extOf(a.filename));
}

// Legacy whole-file inline blocks — older messages dumped the file body
// into the prose as <file name="x">…</file> (uploaded text doc) or
// <file path="x">…</file> (expanded @-mention). The current design never
// inlines a file body (every file is referenced by path), but these stay
// so historical chats still render a clean chip instead of a wall of text.
const FILE_BLOCK = /<file (?:name|path)="([^"]*)">[\s\S]*?<\/file>/g;
// The backend's one-time head preview: <attachment-preview …>…</…>. It's
// for the MODEL (a first look at the file); the user sees a chip, so strip
// the whole block from the bubble. Stripped BEFORE the mention scan so any
// "[attachment:" inside previewed file content can't spawn a false chip.
const PREVIEW_BLOCK = /<attachment-preview[^>]*>[\s\S]*?<\/attachment-preview>/g;
// A demonstration recording: the step lines and instructions are for the
// model; the bubble shows a recording card built from the opening tag.
const RECORDING_BLOCK = /<recorded-demonstration([^>]*)>[\s\S]*?<\/recorded-demonstration>/g;

function recordingAttr(attrs: string, name: string): string {
  return new RegExp(`\\b${name}="([^"]*)"`).exec(attrs)?.[1] ?? "";
}
// Current path-bearing markers use an escaped JSON string so legal path
// delimiters and trailing spaces round-trip. `extractAttachmentMentions`
// also accepts historical unquoted markers and optimistic path-less uploads.
// Nothing else names a file: a reply's markers are checked on the server
// against the same lexicon, so a form only this parser knew would let the
// model's own text draw a card for any path.

/** Split raw message content into attachment chips + the cleaned prose.
 *  Same lexicon in both directions, so the assistant's own ``send_file``
 *  attachments render through this too. */
export function parseAttachments(
  content: string | null | undefined,
  includeRaw = false,
): { attachments: ParsedAttachment[]; text: string; recordings: RecordingInfo[] } {
  if (!content) return { attachments: [], text: content || "", recordings: [] };
  const attachments: ParsedAttachment[] = [];
  const recordings: RecordingInfo[] = [];
  let text = content;

  text = text.replace(RECORDING_BLOCK, (_m, attrs: string) => {
    const id = recordingAttr(attrs, "id");
    if (id) {
      recordings.push({
        id,
        steps: Number(recordingAttr(attrs, "steps")) || 0,
        duration_ms: Number(recordingAttr(attrs, "duration_ms")) || 0,
        images: Number(recordingAttr(attrs, "images")) || 0,
        ...(includeRaw ? { raw: _m } : {}),
      });
    }
    return "";
  });

  // Strip the model-only head preview first so its file content can't be
  // mistaken for prose or spawn a false chip. It produces no chip itself —
  // the chip comes from the matching [attachment:] mention.
  text = text.replace(PREVIEW_BLOCK, "");

  // <file …> blocks come first in the composer's prefix. Strip the
  // (potentially huge) inlined content from the display — the user typed
  // a short prompt, not the file body.
  text = text.replace(FILE_BLOCK, (_m, name: string) => {
    attachments.push({
      ...(includeRaw ? { raw: _m } : {}), filename: name || "file", meta: "", kind: "file", path: "",
    });
    return "";
  });

  // [attachment: NAME (EXT, N KB[, COUNT])] mentions (optionally with a
  // backend-injected encoded or historical path). COUNT is the scope badge or an
  // oversize note.
  const extracted = extractAttachmentMentions(text, includeRaw);
  for (const mention of extracted.mentions) {
    attachments.push({
      ...(includeRaw ? { raw: mention.raw } : {}),
      filename: mention.filename,
      meta: `${mention.ext} · ${mention.kb} KB`
        + (mention.count ? ` · ${mention.count}` : ""),
      kind: "binary",
      path: mention.previewPath || mention.path,
      ...(mention.previewPath ? { sourcePath: mention.path } : {}),
    });
  }
  text = extracted.text;

  // The prefix was joined with "\n" and separated from the prose by
  // "\n\n"; after removing the markers, collapse the leftover blank lines.
  text = text.replace(/\n{3,}/g, "\n\n").trim();
  return { attachments, text, recordings };
}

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
