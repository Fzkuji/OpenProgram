/** Persist only the terminal editor's text, keyed by conversation and
 * branch. The editor retains attachment contents for this process only. */
import type { PendingAttachment } from './attachments.js';
import { mkdirSync, readFileSync, writeFileSync } from 'fs';
import { dirname, join } from 'path';
import { tuiStateDir } from './stateDir.js';

const SCHEMA_VERSION = 1;
const NEW_KEY = '__new__';

interface DraftBlob {
  v: number;
  drafts: Record<string, string>;
}

function path(): string {
  return join(tuiStateDir(), 'tui_drafts.json');
}

function read(): DraftBlob {
  try {
    const raw = readFileSync(path(), 'utf-8');
    const parsed = JSON.parse(raw) as DraftBlob;
    if (parsed && parsed.v === SCHEMA_VERSION
        && parsed.drafts && typeof parsed.drafts === 'object') {
      return parsed;
    }
  } catch {
    /* missing / corrupt — fall through to empty */
  }
  return { v: SCHEMA_VERSION, drafts: {} };
}

function write(blob: DraftBlob): void {
  try {
    mkdirSync(dirname(path()), { recursive: true });
    writeFileSync(path(), JSON.stringify(blob, null, 2), 'utf-8');
  } catch {
    /* best-effort; don't crash the UI over a draft write */
  }
}

/** Return the draft text for ``sessionId`` (or the ``__new__`` slot
 *  when ``sessionId`` is undefined / null). Empty string if none. */
export function getDraft(sessionId: string | null | undefined): string {
  const key = sessionId || NEW_KEY;
  return read().drafts[key] ?? '';
}

/** Persist the draft text for ``sessionId``. Empty strings prune the
 *  entry so the file doesn't grow unboundedly. */
export function setDraft(sessionId: string | null | undefined,
                         value: string): void {
  const key = sessionId || NEW_KEY;
  const blob = read();
  if (value) {
    blob.drafts[key] = value;
  } else {
    delete blob.drafts[key];
  }
  write(blob);
}

/** Drop the entry for ``sessionId``. Called after a successful send
 *  so the next typing-around starts clean. */
export function clearDraft(sessionId: string | null | undefined): void {
  setDraft(sessionId, '');
}

/** Keep files in this terminal only. When a conversation's first read
 * identifies its branch, the old editor unmounts before the new one reads
 * the draft. Transfer that last edit exactly once, including its files. */
export class EditorDrafts {
  private readonly files = new Map<string, PendingAttachment[]>();
  private readonly sources = new Map<string, string>();

  identifyBranch(unassigned: string, selected: string): void {
    this.sources.set(selected, unassigned);
  }

  open(key: string): { text: string; files: PendingAttachment[] } {
    const source = this.sources.get(key);
    if (source) {
      this.sources.delete(key);
      const text = getDraft(source);
      if (text) {
        this.save(key, text, this.files.get(source) ?? []);
        clearDraft(source);
      }
      this.files.delete(source);
    }
    return { text: getDraft(key), files: this.files.get(key) ?? [] };
  }

  save(key: string, text: string, files: PendingAttachment[]): void {
    const placed = files.filter(file => text.includes(file.label));
    if (placed.length) this.files.set(key, placed);
    else this.files.delete(key);
    if (getDraft(key) !== text) setDraft(key, text);
  }
}
