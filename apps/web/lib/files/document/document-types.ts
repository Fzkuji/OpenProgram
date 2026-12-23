import type { IndexedDbDocumentDraftStore } from "../drafts/file-draft-store";
import type { Utf16Encoding } from "./text-encoding";
export type DocumentIdentity =
  | { kind: "project"; projectId: string; path: string }
  | { kind: "attachment"; sessionId: string; path: string; readOnly: true };

/** `encoding` is set only for text in another encoding than UTF-8. An editor
 *  writes UTF-8, so such a document is shown read-only. */
export interface DocumentSnapshot { bytes: Blob; revision: string; mtime?: number; binary?: boolean; encoding?: Utf16Encoding; diskVersion?: string; }
export interface DocumentHistoryEntry { version_id: string; project_id: string; path: string; editor_id?: string; actor?: string; created_at?: number; status?: string; before_revision?: string; after_revision?: string; }
export interface DocumentHistoryPage { entries: DocumentHistoryEntry[]; next_cursor?: string | null; model_index?: { state: "partial" | "complete" | "unavailable"; unavailable_count?: number }; }
export interface DocumentControllerOptions { projectId?: string; path: string; sessionId?: string; readOnly?: boolean; editorId?: string; fetchImpl?: typeof fetch; draftStore?: IndexedDbDocumentDraftStore; debounceMs?: number; maxDebounceMs?: number; }

/** The small surface the document owner needs from a rich editor.  The
 * renderer never publishes bytes directly; onSave is installed by the
 * controller owner and is awaited by the native editor. */
export interface RichDocumentEditor {
  save?(targetExt?: string, options?: { commitPendingInput?: boolean }): Promise<unknown>;
  flushPendingSaves(): Promise<void>;
  setReadonly(readonly: boolean): void;
  setInputEnabled?(enabled: boolean): void;
  destroy(): Promise<void> | void;
  getState?: () => { dirty?: boolean; readonly?: boolean; destroyed?: boolean; status?: string };
}
