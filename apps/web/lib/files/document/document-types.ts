import type { IndexedDbDocumentDraftStore } from "../drafts/file-draft-store";
export type DocumentIdentity =
  | { kind: "project"; projectId: string; path: string }
  | { kind: "attachment"; sessionId: string; path: string; readOnly: true };
/** The key of a document among the open ones, and of its stored draft. */
export const documentIdentityKey = (identity: DocumentIdentity) => identity.kind === "project"
  ? `project:${identity.projectId}:${identity.path}` : `attachment:${identity.sessionId}:${identity.path}`;

/** The type of a Blob that holds a text: what the Worker gave as one, and what
 *  an editor hands over as a string. It is UTF-8, whatever the file is in. */
export const TEXT_TYPE = "text/plain;charset=utf-8";
export const isTextBlob = (blob: Blob): boolean => blob.type.startsWith("text/plain");

/** The Worker's name for the encoding of a text that can be shown, but not stored again as it was. */
export const UNKNOWN_ENCODING = "unknown";
/** The Worker's code for a text that the encoding of its file cannot hold. It can be saved as UTF-8. */
export const NOT_IN_ENCODING = "NOT_IN_ENCODING";

/** What the notice of a file changed by another program and a save refused for that reason both say. */
export const changedText = (text: (en: string, zh: string) => string, draft: boolean): string => draft
  ? text("Another program changed this file. Your changes are kept.", "其他程序修改了此文件。你的修改已保留。")
  : text("Another program changed this file.", "其他程序修改了此文件。");

/** `encoding` is the one the file has when it holds a text; the Worker stores a saved text in it. Of an unknown one
 *  `fits` names those the file may be read in, and `readAs` the one of them the person chose. */
export interface DocumentSnapshot { bytes: Blob; encoding?: string; fits?: string[]; readAs?: string; revision: string; mtime?: number; diskVersion?: string; }
export interface DocumentHistoryEntry { version_id: string; project_id: string; path: string; editor_id?: string; actor?: string; created_at?: number; status?: string; before_revision?: string; after_revision?: string; }
export interface DocumentHistoryPage { entries: DocumentHistoryEntry[]; next_cursor?: string | null; model_index?: { state: "partial" | "complete" | "unavailable"; unavailable_count?: number }; }
export interface DocumentControllerOptions { projectId?: string; path: string; sessionId?: string; readOnly?: boolean; editorId?: string; fetchImpl?: typeof fetch; draftStore?: IndexedDbDocumentDraftStore; debounceMs?: number; maxDebounceMs?: number; }

/** The small surface the document owner needs from a rich editor.  The
 * renderer never publishes bytes directly; onSave is installed by the
 * controller owner and is awaited by the native editor. */
export interface RichDocumentEditor {
  save?(targetExt?: string, options?: { commitPendingInput?: boolean }): Promise<unknown>;
  /** Finish active input and report changes since the last export, including native undo. */
  commitPendingChanges?(): Promise<boolean>;
  flushPendingSaves(): Promise<void>;
  setReadonly(readonly: boolean): void;
  setInputEnabled?(enabled: boolean): void;
  invokePlugin?(plugin: string, payload: unknown): Promise<unknown>;
  destroy(): Promise<void> | void;
  getState?: () => { dirty?: boolean; readonly?: boolean; destroyed?: boolean; status?: string };
}
