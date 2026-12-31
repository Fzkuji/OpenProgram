/**
 * Images, PDFs and Office files attached from the terminal.
 *
 * Three ways in, as in Claude Code and Codex: paste (or drag, which
 * terminals deliver as a pasted path) the path of such a file; type
 * `@path` to one and send; or press the image-paste key to take an
 * image from the clipboard. The input shows a short placeholder such as
 * `[Image #1]`; deleting it drops the attachment. On send each
 * placeholder becomes the same `[attachment: name (ext, N KB) …]`
 * marker the web composer writes, so the server stores and shows it the
 * same way: an image goes as bytes for the model, a PDF or an Office file
 * goes as its path for the agent's `read` tool (the Electron composer's rule).
 */
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync } from 'fs';
import { homedir, tmpdir } from 'os';
import { basename, extname, join, posix, win32 } from 'path';
import { fileURLToPath } from 'url';
import { extractAttachmentMentions } from '../../../web/lib/chat/send/attachment-marker.ts';
import { execFileNoThrow } from '../runtime/utils/execFileNoThrow.js';
import type { Attachment } from '../ws/wire.generated.js';
import { backendBase, backendFetch } from './backend.js';
import { tr } from '../i18n.js';

export const IMAGE_TYPES: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  webp: 'image/webp',
};
export const PDF_TYPE = 'application/pdf';
/** Documents, workbooks and presentations the agent's `read` tool opens (programs/tools/files/_office.py),
 *  without the suffixes other kinds of file have too (`.dot`, `.pot`, `.pps`). */
const OFFICE_TYPES: Record<string, string> = {
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  pptx: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
  doc: 'application/msword', xls: 'application/vnd.ms-excel', ppt: 'application/vnd.ms-powerpoint',
  odt: 'application/vnd.oasis.opendocument.text', ods: 'application/vnd.oasis.opendocument.spreadsheet',
  odp: 'application/vnd.oasis.opendocument.presentation', rtf: 'application/rtf',
  docm: 'application/vnd.ms-word.document.macroEnabled.12', xlsm: 'application/vnd.ms-excel.sheet.macroEnabled.12',
  pptm: 'application/vnd.ms-powerpoint.presentation.macroEnabled.12',
  xlsb: 'application/vnd.ms-excel.sheet.binary.macroEnabled.12',
  dotx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.template',
  xltx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.template',
  potx: 'application/vnd.openxmlformats-officedocument.presentationml.template',
  ppsx: 'application/vnd.openxmlformats-officedocument.presentationml.slideshow',
  dotm: 'application/vnd.ms-word.template.macroEnabled.12', xltm: 'application/vnd.ms-excel.template.macroEnabled.12',
  potm: 'application/vnd.ms-powerpoint.template.macroEnabled.12', ppsm: 'application/vnd.ms-powerpoint.slideshow.macroEnabled.12',
  ott: 'application/vnd.oasis.opendocument.text-template', ots: 'application/vnd.oasis.opendocument.spreadsheet-template',
  otp: 'application/vnd.oasis.opendocument.presentation-template',
};

/** The server's own cap for a stored attachment (attachments.MAX_ATTACH_MB);
 *  it scales an image to what the model sees. */
export const MAX_FILE_BYTES = 32 * 1024 * 1024;

export type AttachmentKind = 'image' | 'pdf' | 'office';

export interface PendingAttachment {
  /** `[Image #1]`, `[PDF #2]`, `[File #3]` — the text the input shows. */
  label: string;
  kind: AttachmentKind;
  filename: string;
  mediaType: string;
  sizeBytes: number;
  /** Absolute source path when the file came from disk. */
  path?: string;
  /** base64 bytes, images only. */
  data?: string;
}

const extOf = (name: string): string => extname(name).slice(1).toLowerCase();

export function attachableKind(path: string): AttachmentKind | null {
  const ext = extOf(path);
  if (Object.hasOwn(IMAGE_TYPES, ext)) return 'image';
  if (ext === 'pdf') return 'pdf';
  if (Object.hasOwn(OFFICE_TYPES, ext)) return 'office';
  return null;
}

const pathRules = (platform: NodeJS.Platform) => (platform === 'win32' ? win32 : posix);

/** One pasted token as a path: quotes, `\ ` escapes, `file://` and `~`.
 *  On Windows a backslash separates folders and escapes nothing. */
export function unescapePath(
  token: string,
  home: string = homedir(),
  platform: NodeJS.Platform = process.platform,
): string {
  const windows = platform === 'win32';
  let t = token.trim();
  if ((t.startsWith('"') && t.endsWith('"')) || (t.startsWith("'") && t.endsWith("'"))) {
    t = t.slice(1, -1);
  } else if (!windows) {
    t = t.replace(/\\(.)/g, '$1');
  }
  if (t.startsWith('file://')) {
    try {
      t = windows ? fileURLToPath(t, { windows }) : decodeURIComponent(new URL(t).pathname);
    } catch { /* keep as typed */ }
  }
  if (t === '~' || t.startsWith('~/') || (windows && t.startsWith('~\\'))) t = pathRules(platform).join(home, t.slice(1));
  return t;
}

/** Split pasted text into path tokens (newlines, or spaces outside
 *  quotes and escapes — the shape a drag of several files takes). An
 *  apostrophe inside a Windows path (`C:\Users\O'Neil`) is no quote. */
export function pathTokens(text: string, platform: NodeJS.Platform = process.platform): string[] {
  const windows = platform === 'win32';
  const out: string[] = [];
  let current = '';
  let quote: string | null = null;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i]!;
    if (quote) {
      current += ch;
      if (ch === quote) quote = null;
    } else if (!windows && ch === '\\' && i + 1 < text.length) {
      current += ch + text[++i];
    } else if ((ch === '"' || ch === "'") && (!windows || !current)) {
      quote = ch;
      current += ch;
    } else if (/\s/.test(ch)) {
      if (current) out.push(current);
      current = '';
    } else {
      current += ch;
    }
  }
  if (current) out.push(current);
  return out;
}

/**
 * The files a paste names, when every token is an existing image, PDF or
 * Office file; otherwise null and the paste stays text.
 */
export function pastedAttachmentPaths(
  text: string,
  exists: (path: string) => boolean = existsSync,
  cwd: string = process.cwd(),
  platform: NodeJS.Platform = process.platform,
): string[] | null {
  const rules = pathRules(platform);
  const trimmed = text.trim();
  if (!trimmed || trimmed.length > 4096) return null;
  const tokens = pathTokens(trimmed, platform);
  if (!tokens.length) return null;
  const paths: string[] = [];
  for (const token of tokens) {
    const raw = unescapePath(token, undefined, platform);
    const path = rules.isAbsolute(raw) ? raw : rules.resolve(cwd, raw);
    if (!attachableKind(path) || !exists(path)) return null;
    paths.push(path);
  }
  return paths;
}

const LABELS: Record<AttachmentKind, string> = { get image() { return tr('Image', '图片'); }, pdf: 'PDF', get office() { return tr('File', '文件'); } };
const labelFor = (kind: AttachmentKind, n: number) => `[${LABELS[kind]} #${n}]`;

export function nextAttachmentNumber(existing: PendingAttachment[]): number {
  let max = 0;
  for (const a of existing) {
    const m = /#(\d+)\]$/.exec(a.label);
    if (m) max = Math.max(max, Number(m[1]));
  }
  return max + 1;
}

/** `text` with its `own` attachments numbered after `others`. */
export function relabelled(
  text: string, own: PendingAttachment[], others: PendingAttachment[],
): { text: string; attachments: PendingAttachment[] } {
  if (!own.some((a) => others.some((b) => b.label === a.label))) return { text, attachments: own };
  let next = nextAttachmentNumber([...others, ...own]);
  let out = text;
  const attachments = own.map((a) => {
    const label = labelFor(a.kind, next++);
    out = out.split(a.label).join(label);
    return { ...a, label };
  });
  return { text: out, attachments };
}

export interface AttachFs {
  size: (path: string) => number;
  read: (path: string) => Buffer;
}

const realFs: AttachFs = {
  size: (path) => statSync(path).size,
  read: (path) => readFileSync(path),
};

/** Read a file from disk as an attachment, or say why it cannot be. */
export function attachmentFromPath(
  path: string,
  number: number,
  fs: AttachFs = realFs,
): PendingAttachment | { error: string } {
  const kind = attachableKind(path);
  const filename = basename(path);
  if (!kind) return { error: tr(`${filename}: only images, PDFs and Office files can be attached`, `${filename}：只能附加图片、PDF 和 Office 文件`) };
  let size: number;
  try {
    size = fs.size(path);
  } catch {
    return { error: tr(`${filename}: cannot be read`, `${filename}：无法读取`) };
  }
  if (size > MAX_FILE_BYTES) return { error: tr(`${filename}: too large to attach (up to 32 MB)`, `${filename}：过大，无法附加（上限 32 MB）`) };
  const base: PendingAttachment = {
    label: labelFor(kind, number),
    kind,
    filename,
    mediaType: kind === 'image' ? IMAGE_TYPES[extOf(path)]! : kind === 'pdf' ? PDF_TYPE : OFFICE_TYPES[extOf(path)]!,
    sizeBytes: size,
    path,
  };
  if (kind !== 'image') return base;
  try {
    return { ...base, data: fs.read(path).toString('base64') };
  } catch {
    return { error: tr(`${filename}: cannot be read`, `${filename}：无法读取`) };
  }
}

/** An image taken from the clipboard (no source path). */
export function attachmentFromBytes(bytes: Buffer, number: number): PendingAttachment | { error: string } {
  if (bytes.length > MAX_FILE_BYTES) return { error: tr('clipboard image is too large to attach (up to 32 MB)', '剪贴板中的图片过大，无法附加（上限 32 MB）') };
  return {
    label: labelFor('image', number),
    kind: 'image',
    filename: `image-${number}.png`,
    mediaType: 'image/png',
    sizeBytes: bytes.length,
    data: bytes.toString('base64'),
  };
}

const safeMarkerText = (value: string): string => (value || '').trim().replace(/[[\]()]+/g, '_') || 'file';

/** The web composer's marker for one attachment. */
export function attachmentMarker(a: PendingAttachment): string {
  const ext = safeMarkerText(extOf(a.filename) || (a.kind === 'pdf' ? 'pdf' : 'png'));
  const meta = `${ext}, ${Math.max(1, Math.round(a.sizeBytes / 1024))} KB`;
  const name = safeMarkerText(a.filename);
  return a.path
    ? `[attachment: ${name} (${meta}) @json ${JSON.stringify(a.path)}]`
    : `[attachment: ${name} (${meta})]`;
}

/**
 * The message as sent: placeholders still in the text become markers,
 * attachments whose placeholder was deleted are dropped.
 */
export function buildOutgoing(
  text: string,
  attachments: PendingAttachment[],
): { text: string; attachments: Attachment[] } {
  let out = text;
  const payload: Attachment[] = [];
  for (const a of attachments) {
    if (!out.includes(a.label)) continue;
    out = out.split(a.label).join(attachmentMarker(a));
    if (a.kind === 'image' && a.data) {
      payload.push({
        type: 'image',
        data: a.data,
        media_type: a.mediaType,
        filename: a.filename,
        source_path: a.path,
      });
    }
  }
  return { text: out, attachments: payload };
}

const IMAGE_READ_MS = 20_000;

/** The bytes of an image the conversation keeps, or null when they cannot be read. */
export async function keptImage(path: string, sessionId: string): Promise<Buffer | null> {
  try {
    const query = new URLSearchParams({ path, session_id: sessionId });
    const answer = await backendFetch(`${backendBase()}/api/file-raw?${query}`, { signal: AbortSignal.timeout(IMAGE_READ_MS) });
    return answer.ok ? Buffer.from(await answer.arrayBuffer()) : null;
  } catch {
    return null;
  }
}

/**
 * A stored message for the input again, the opposite of `buildOutgoing`: the
 * marker of each image, PDF and Office file becomes a placeholder. The model
 * is shown an image only from its bytes, which `readImage` reads from the
 * place the message names. An image without them, named in `unread`, and every
 * other marker stay as text.
 */
export async function messageAgain(
  stored: string, readImage: (path: string) => Promise<Buffer | null>,
): Promise<{ text: string; attachments: PendingAttachment[]; unread: string[] }> {
  const attachments: PendingAttachment[] = [];
  const unread: string[] = [];
  let text = stored;
  for (const { raw, filename, kb, path, previewPath } of extractAttachmentMentions(stored, true).mentions) {
    const kind = attachableKind(filename);
    if (!raw || !path || !kind) continue;
    const base = { label: labelFor(kind, attachments.length + 1), kind, filename };
    if (kind === 'image') {
      const bytes = await readImage(previewPath || path);
      if (!bytes?.length || bytes.length > MAX_FILE_BYTES) {
        unread.push(filename);
        continue;
      }
      attachments.push({ ...base, mediaType: IMAGE_TYPES[extOf(filename)]!, sizeBytes: bytes.length, data: bytes.toString('base64') });
    } else {
      attachments.push({ ...base, mediaType: kind === 'pdf' ? PDF_TYPE : OFFICE_TYPES[extOf(filename)]!, sizeBytes: Number(kb) * 1024, path });
    }
    text = text.replace(raw, () => base.label);
  }
  return { text, attachments, unread };
}

/** `@path` tokens in a message that name an image, PDF or Office file on disk. */
export function mentionedAttachmentPaths(
  text: string,
  exists: (path: string) => boolean = existsSync,
  cwd: string = process.cwd(),
  platform: NodeJS.Platform = process.platform,
): Array<{ token: string; path: string }> {
  const rules = pathRules(platform);
  const found: Array<{ token: string; path: string }> = [];
  for (const m of text.matchAll(/(^|\s)@("[^"]+"|'[^']+'|(?:\\.|\S)+)/g)) {
    const token = `@${m[2]}`;
    const raw = unescapePath(m[2]!, undefined, platform);
    const path = rules.isAbsolute(raw) ? raw : rules.resolve(cwd, raw);
    if (attachableKind(path) && exists(path)) found.push({ token, path });
  }
  return found;
}

type Exec = typeof execFileNoThrow;

/**
 * Read an image from the system clipboard into PNG bytes, or null when
 * the clipboard holds none. macOS through osascript, Linux through
 * wl-paste or xclip, Windows through PowerShell — the tools Claude Code
 * and Codex use.
 */
export async function readClipboardImage(
  exec: Exec = execFileNoThrow,
  platform: NodeJS.Platform = process.platform,
): Promise<Buffer | null> {
  const dir = mkdtempSync(join(tmpdir(), 'openprogram-paste-'));
  const file = join(dir, 'clipboard.png');
  const take = (): Buffer | null => {
    try {
      const bytes = readFileSync(file);
      return bytes.length ? bytes : null;
    } catch {
      return null;
    }
  };
  try {
    if (platform === 'darwin') {
      await exec('osascript', [
        '-e', 'set png_data to (the clipboard as «class PNGf»)',
        '-e', `set fp to open for access POSIX file ${JSON.stringify(file)} with write permission`,
        '-e', 'write png_data to fp',
        '-e', 'close access fp',
      ], { timeout: 3000 });
      return take();
    }
    if (platform === 'win32') {
      const script = [
        'Add-Type -AssemblyName System.Windows.Forms',
        'Add-Type -AssemblyName System.Drawing',
        '$i = [Windows.Forms.Clipboard]::GetImage()',
        `if ($i) { $i.Save('${file.replace(/'/g, "''")}', [Drawing.Imaging.ImageFormat]::Png) }`,
      ].join('; ');
      await exec('powershell', ['-NoProfile', '-STA', '-Command', script], { timeout: 5000 });
      return take();
    }
    const quoted = `'${file.replace(/'/g, `'\\''`)}'`;
    for (const command of [
      `wl-paste --no-newline --type image/png > ${quoted}`,
      `xclip -selection clipboard -t image/png -o > ${quoted}`,
    ]) {
      const result = await exec('sh', ['-c', command], { timeout: 3000 });
      if (result.code === 0) {
        const bytes = take();
        if (bytes) return bytes;
      }
    }
    return null;
  } finally {
    try { rmSync(dir, { recursive: true, force: true }); } catch { /* temp dir */ }
  }
}
