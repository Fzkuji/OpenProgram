/**
 * A message's attachments, read out of its text for display.
 *
 * Every attached file is referenced in the message by path, not inlined:
 * whichever way it arrived, the message carries the same one-line
 * ``[attachment: paper.pdf (pdf, 1531 KB) @json "/abs/path"]`` mention.
 * ``parseAttachments`` splits raw ``msg.content`` into
 * ``{ attachments, text, recordings }`` at display time only, without
 * changing what was sent to the model. Legacy ``<file>`` / ``[attached:]``
 * forms are still recognised so historical messages render cleanly too.
 * The chips that draw the result are in
 * components/chat/messages/attachments/user-attachments.tsx.
 */
import { extractAttachmentMentions } from "@/lib/chat/send/attachment-marker";
import type { RecordingInfo } from "@/components/chat/recording/recording-card";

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
