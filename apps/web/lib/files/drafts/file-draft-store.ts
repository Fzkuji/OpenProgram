import { translateText as text } from "@/lib/i18n";
import { documentIdentityKey, TEXT_TYPE } from "../document/document-types.ts";
import { reportDraftPersistenceError } from "./file-state-shared.ts";

export interface DocumentDraftPending {
  kind: "content" | "restore";
  bytes: Blob;
  /** Of the version to restore, when that is a text. */
  encoding?: string;
  baseline: string;
  key: string;
  editor: string;
  close: boolean;
  generation: number;
  version?: string;
  side?: "before" | "after";
}
export interface DocumentDraftRecord {
  key: string;
  projectId: string;
  path: string;
  baselineRevision: string;
  latestDraft: Blob;
  generation: number;
  editorId: string;
  pending?: DocumentDraftPending;
  updatedAt: number;
  storageVersion?: number;
}

export interface DocumentDraftMetadata {
  key: string;
  projectId: string;
  path: string;
  bytes: number;
  storageVersion: number;
}

/** What the text editor before the document window kept, in the stores "drafts" and "project_index". */
interface EarlierTextDraft {
  key: string;
  projectId: string;
  path: string;
  draft: string;
  baselineContent: string;
  baselineRevision?: string | null;
  updatedAt: number;
}

function completeTransaction(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error ?? new Error("IndexedDB transaction failed"));
    tx.onabort = () => reject(tx.error ?? new Error("IndexedDB transaction aborted"));
  });
}

const draftBytes = (record: DocumentDraftRecord) => record.latestDraft.size + (record.pending?.bytes.size ?? 0);

function putDraft(tx: IDBTransaction, record: DocumentDraftRecord, storageVersion: number): void {
  tx.objectStore("document_drafts").put({ ...record, storageVersion });
  putMetadata(tx, record, storageVersion);
}

function putMetadata(tx: IDBTransaction, record: DocumentDraftRecord, storageVersion: number): void {
  tx.objectStore("document_draft_metadata").put({ key: record.key, projectId: record.projectId,
    path: record.path, bytes: draftBytes(record), storageVersion } satisfies DocumentDraftMetadata);
}

/** Move the drafts of the earlier text editor to those of the documents, all or none. The limits do not
 *  apply: their bytes are in this database already. A document that has a draft began it from the earlier one. */
async function moveEarlierDrafts(db: IDBDatabase): Promise<void> {
  const earlier = await requestResult<EarlierTextDraft[]>(db.transaction("drafts").objectStore("drafts").getAll());
  if (!earlier.length) return;
  const records = await Promise.all(earlier.map(async (entry): Promise<[string, DocumentDraftRecord]> => [entry.key, {
    key: documentIdentityKey({ kind: "project", projectId: entry.projectId, path: entry.path }),
    projectId: entry.projectId, path: entry.path,
    latestDraft: new Blob([entry.draft], { type: TEXT_TYPE }),
    // One without the version it was made from has that version's text.
    baselineRevision: entry.baselineRevision || await sha256(entry.baselineContent),
    generation: 1, editorId: crypto.randomUUID(), updatedAt: entry.updatedAt,
  }]));
  const tx = db.transaction(["drafts", "project_index", "document_drafts", "document_draft_metadata"], "readwrite");
  const done = completeTransaction(tx);
  // Another window may have moved them, and saved one, since they were read.
  const left = await requestResult(tx.objectStore("drafts").getAllKeys());
  const drafted = await requestResult(tx.objectStore("document_draft_metadata").getAllKeys());
  for (const [key, record] of records)
    if (left.includes(key) && !drafted.includes(record.key)) putDraft(tx, record, 1);
  tx.objectStore("drafts").clear();
  tx.objectStore("project_index").clear();
  await done;
}

async function sha256(content: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(content));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

let fileDraftDatabase: Promise<IDBDatabase> | null = null;
function openFileDraftDatabase(): Promise<IDBDatabase> {
  if (fileDraftDatabase) return fileDraftDatabase;
  fileDraftDatabase = new Promise<IDBDatabase>((resolve, reject) => {
    let rejected = false;
    const request = indexedDB.open("openprogram-file-drafts", 3);
    request.onupgradeneeded = () => {
      const db = request.result;
      // Version 1.16.1 reads both stores of the earlier drafts, also in a new database.
      if (!db.objectStoreNames.contains("drafts")) {
        const drafts = db.createObjectStore("drafts", { keyPath: "key" });
        drafts.createIndex("projectId", "projectId", { unique: false });
      }
      if (!db.objectStoreNames.contains("project_index"))
        db.createObjectStore("project_index", { keyPath: "projectId" });
      if (!db.objectStoreNames.contains("document_drafts"))
        db.createObjectStore("document_drafts", { keyPath: "key" });
      if (!db.objectStoreNames.contains("document_draft_metadata")) {
        db.createObjectStore("document_draft_metadata", { keyPath: "key" });
        // Recover metadata for drafts written by the earlier v2 implementation.
        const cursor = request.transaction!.objectStore("document_drafts").openCursor();
        cursor.onsuccess = () => {
          const item = cursor.result;
          if (!item) return;
          const record = item.value as DocumentDraftRecord;
          putMetadata(request.transaction!, record, record.storageVersion ?? 0);
          item.continue();
        };
      }
    };
    request.onblocked = () => {
      rejected = true;
      reject(new Error(text("Local draft storage is blocked by another window. Close that window and retry.", "本地草稿存储被另一个窗口占用。请关闭该窗口后重试。")));
    };
    request.onerror = () => reject(request.error ?? new Error("Unable to open local drafts"));
    request.onsuccess = () => {
      const db = request.result;
      if (rejected) { db.close(); return; }
      db.onversionchange = () => { db.close(); fileDraftDatabase = null; };
      resolve(db);
    };
  }).then(async (db) => {
    await moveEarlierDrafts(db).catch(() => reportDraftPersistenceError(text(
      "Unsaved changes of an earlier version could not be moved. They are kept, and the next start tries again.",
      "无法移动旧版本中未保存的更改。这些更改已保留，下次启动时会重试。")));
    return db;
  }).catch((error) => { fileDraftDatabase = null; throw error; });
  return fileDraftDatabase;
}

/** Per-file Blob operations never read or rewrite other documents' contents. */
export class IndexedDbDocumentDraftStore {
  static readonly maxBytes = 64 * 1024 * 1024;
  static readonly maxTotalBytes = 256 * 1024 * 1024;
  static readonly maxEntries = 32;

  async get(key: string): Promise<DocumentDraftRecord | null> {
    const db = await openFileDraftDatabase();
    const tx = db.transaction("document_drafts", "readonly");
    const done = completeTransaction(tx);
    const result = await requestResult(tx.objectStore("document_drafts").get(key));
    await done;
    return result ?? null;
  }

  async list(projectId: string, path: string): Promise<DocumentDraftMetadata[]> {
    const db = await openFileDraftDatabase();
    const tx = db.transaction("document_draft_metadata", "readonly");
    const done = completeTransaction(tx);
    const values = await requestResult<DocumentDraftMetadata[]>(tx.objectStore("document_draft_metadata").getAll());
    await done;
    return values.filter((entry) => entry.projectId === projectId &&
      (entry.path === path || entry.path.startsWith(`${path}/`)));
  }

  async put(record: DocumentDraftRecord): Promise<number> {
    if (record.latestDraft.size > IndexedDbDocumentDraftStore.maxBytes ||
        (record.pending?.bytes.size ?? 0) > IndexedDbDocumentDraftStore.maxBytes)
      throw new DraftStoreQuotaError(text("The local draft is larger than 64 MiB.", "本地草稿超过 64 MiB。"));
    const db = await openFileDraftDatabase();
    return new Promise<number>((resolve, reject) => {
      const tx = db.transaction(["document_drafts", "document_draft_metadata"], "readwrite");
      const query = tx.objectStore("document_draft_metadata").getAll();
      let version = 0;
      let failure: Error | null = null;
      query.onsuccess = () => {
        const entries = query.result as DocumentDraftMetadata[];
        const previous = entries.find((entry) => entry.key === record.key);
        if ((previous?.storageVersion ?? 0) !== (record.storageVersion ?? 0)) {
          failure = new Error(text("Another window changed this document draft. Export your changes before resolving it.", "另一个窗口更改了此文件的草稿。请先导出你的修改，再处理。"));
          tx.abort(); return;
        }
        const total = entries.reduce((sum, entry) => sum + (entry.key === record.key ? 0 : entry.bytes), draftBytes(record));
        if ((!previous && entries.length >= IndexedDbDocumentDraftStore.maxEntries) ||
            total > IndexedDbDocumentDraftStore.maxTotalBytes) {
          failure = new DraftStoreQuotaError(); tx.abort(); return;
        }
        version = (previous?.storageVersion ?? 0) + 1;
        putDraft(tx, record, version);
      };
      tx.oncomplete = () => resolve(version);
      tx.onerror = tx.onabort = () => reject(failure ?? tx.error ?? new Error("Unable to persist document draft"));
    });
  }

  async delete(key: string, expectedVersion?: number): Promise<void> {
    const db = await openFileDraftDatabase();
    return new Promise<void>((resolve, reject) => {
      const tx = db.transaction(["document_drafts", "document_draft_metadata"], "readwrite");
      const query = tx.objectStore("document_draft_metadata").get(key);
      let mismatch = false;
      query.onsuccess = () => {
        if (expectedVersion !== undefined && (query.result?.storageVersion ?? 0) !== expectedVersion) {
          mismatch = true; tx.abort(); return;
        }
        tx.objectStore("document_drafts").delete(key);
        tx.objectStore("document_draft_metadata").delete(key);
      };
      tx.oncomplete = () => resolve();
      tx.onerror = tx.onabort = () => reject(mismatch
        ? new Error(text("Another window changed this draft; it was retained.", "另一个窗口更改了此草稿，草稿已保留。"))
        : tx.error ?? new Error("Unable to remove local draft"));
    });
  }
}

class DraftStoreQuotaError extends Error {
  constructor(message = text("There is no room for more unsaved changes. Save or discard those of other files first.", "未保存的修改已达存储上限。请先保存或丢弃其他文件的修改。")) {
    super(message);
    this.name = "QuotaExceededError";
  }
}

function requestResult<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("IndexedDB request failed"));
  });
}
