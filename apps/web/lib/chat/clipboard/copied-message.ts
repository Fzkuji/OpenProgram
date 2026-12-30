/**
 * A copied message keeps its files.
 *
 * The clipboard itself carries the message's text, so it pastes anywhere.
 * What the text cannot carry (the images and files attached to the message,
 * and the local images its markdown shows) is remembered here, next to the
 * exact text that was copied. When that same text is pasted into a composer,
 * the files are attached again, so the new message has what the copied one
 * had and the model reads the images as images.
 *
 * Kept in localStorage: a copy in one window pastes in another. One entry,
 * replaced by the next copy, forgotten after a day. A copy from a private chat
 * is kept in this window's memory only, and pastes with its files only here.
 */
import { extractAttachmentMentions } from "../send/attachment-marker.ts";
import { stripProviderMarkers } from "../markdown/provider-markers.ts";
import { isAbsolutePath } from "../../files/prose-file-paths.ts";
import { readLocal, removeLocal, writeLocal } from "../../storage/local-storage.ts";
import { isPrivateChat } from "../private-chats.ts";

export interface CopiedFile {
  filename: string;
  /** An absolute path on the worker's disk, or an http(s) address. */
  source: string;
}

export interface CopiedMessage {
  text: string;
  sessionId: string | null;
  files: CopiedFile[];
  at: number;
}

const KEY = "openprogram:copied-message";
const KEEP_MS = 24 * 60 * 60 * 1000;
const MAX_FILES = 20;
const MARKDOWN_IMAGE = /!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+"[^"]*")?\s*\)/g;
const HTML_IMAGE = /<img\b[^>]*\bsrc=["']([^"']+)["']/gi;
const MODEL_ONLY = /<attachment-preview[^>]*>[\s\S]*?<\/attachment-preview>/g;

function nameOf(source: string): string {
  const clean = source.split(/[?#]/)[0];
  const name = clean.split(/[\\/]/).pop() ?? "";
  try { return decodeURIComponent(name) || "image"; } catch { return name || "image"; }
}

function isRemote(source: string): boolean {
  return /^https?:\/\//i.test(source);
}

/** What a message's raw content copies as: the text people read, and the
 *  files it carries (attachment markers, then the images its text shows). */
export function copiedParts(content: string): { text: string; files: CopiedFile[] } {
  const extracted = extractAttachmentMentions(content.replace(MODEL_ONLY, ""));
  const files: CopiedFile[] = [];
  const seen = new Set<string>();
  const add = (filename: string, source: string) => {
    if (!source || seen.has(source) || files.length >= MAX_FILES) return;
    seen.add(source);
    files.push({ filename, source });
  };
  for (const mention of extracted.mentions) add(mention.filename, mention.previewPath || mention.path);
  const text = stripProviderMarkers(extracted.text).replace(/\n{3,}/g, "\n\n").trim();
  for (const pattern of [MARKDOWN_IMAGE, HTML_IMAGE]) {
    for (const found of text.matchAll(pattern)) {
      const source = found[1];
      if (isAbsolutePath(source) || isRemote(source)) add(nameOf(source), source);
    }
  }
  return { text: text || files.map((file) => file.filename).join("\n"), files };
}

function same(a: string, b: string): boolean {
  const flat = (value: string) => value.replace(/\r\n/g, "\n").trim();
  return flat(a) === flat(b);
}

/** What was copied last here, when it is a private chat's. */
let privateCopy: CopiedMessage | null = null;

export function rememberCopiedMessage(text: string, sessionId: string | null, files: CopiedFile[]): void {
  const entry: CopiedMessage = { text, sessionId, files, at: Date.now() };
  privateCopy = files.length && isPrivateChat(sessionId) ? entry : null;
  try {
    if (!files.length || privateCopy) { removeLocal(KEY); return; }
    writeLocal(KEY, JSON.stringify(entry));
  } catch { /* Storage unavailable: the text still copies. */ }
}

/** The files of the copied message, when ``pasted`` is that message's text. */
export function copiedFilesFor(pasted: string, now = Date.now()): CopiedMessage | null {
  if (!pasted.trim()) return null;
  try {
    const here = privateCopy && same(privateCopy.text, pasted);
    const raw = here ? null : readLocal(KEY);
    if (!here && !raw) return null;
    const entry = here ? privateCopy : JSON.parse(raw!) as CopiedMessage;
    if (!entry || typeof entry.text !== "string" || !Array.isArray(entry.files)) return null;
    if (now - Number(entry.at) > KEEP_MS || !same(entry.text, pasted)) return null;
    return entry;
  } catch { return null; }
}

/** Read the remembered files again. A file that is gone, or an address the
 *  browser may not read, is left out and counted in ``missing``. */
export async function loadCopiedFiles(entry: CopiedMessage): Promise<{ files: File[]; missing: number }> {
  const sid = entry.sessionId ? `&session_id=${encodeURIComponent(entry.sessionId)}` : "";
  const loaded = await Promise.all(entry.files.map(async (file) => {
    try {
      const url = isRemote(file.source)
        ? file.source : `/api/file-raw?path=${encodeURIComponent(file.source)}${sid}`;
      const response = await fetch(url, { signal: AbortSignal.timeout(30000) });
      if (!response.ok) return null;
      const blob = await response.blob();
      return new File([blob], file.filename, { type: blob.type || "application/octet-stream" });
    } catch { return null; }
  }));
  const files = loaded.filter((file): file is File => file !== null);
  return { files, missing: loaded.length - files.length };
}
