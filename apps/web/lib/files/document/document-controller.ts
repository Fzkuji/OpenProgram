import { IndexedDbDocumentDraftStore, type DocumentDraftPending, type DocumentDraftRecord } from "../drafts/file-draft-store";
import { readLocal, removeLocal, writeLocal } from "@/lib/storage/local-storage";
import { changedText, documentIdentityKey, isTextBlob, TEXT_TYPE, type DocumentControllerOptions, type DocumentHistoryPage, type DocumentIdentity, type DocumentSnapshot, type RichDocumentEditor } from "./document-types";
import { documentControllers as controllers } from "./document-controller-registry";
import { describeFileFormat } from "@/lib/documents/file-formats";
import { translateText as text } from "@/lib/i18n";

export type DocumentStatus = "idle" | "dirty" | "saving" | "error" | "closed";
/** `status` is the HTTP status of the answer that said so, `code` the Worker's name for the reason. */
export type DocumentError = Error & { status?: number; code?: string };
/** The project read limit does not apply to the separate disk download. */
class OversizedProjectFile extends Error {
  readonly status = 413;
  readonly code = "PAYLOAD_TOO_LARGE";
}
export interface DocumentControllerState {
  identity: DocumentIdentity;
  snapshot: DocumentSnapshot | null;
  draft: Blob | null;
  generation: number;
  editorRevision: number;
  status: DocumentStatus;
  /** What failed last, until a save succeeds or the file is read again. */
  error: DocumentError | null;
  restoring: boolean;
  renaming: boolean;
  /** The file has another content than the version the draft was made from. */
  externalChanged: boolean;
}
export function canDownloadDisk(state: DocumentControllerState): boolean {
  return Boolean(state.snapshot || (state.status === "error" && state.error instanceof OversizedProjectFile));
}
export type DocumentListener = (state: DocumentControllerState) => void;
const richEditorListeners = new Set<() => void>();
function notifyRichEditorsChanged(): void {
  for (const listener of richEditorListeners) {
    try { listener(); } catch { /* Listener isolation. */ }
  }
}
export function subscribeRichEditors(listener: () => void): () => void {
  richEditorListeners.add(listener);
  return () => { richEditorListeners.delete(listener); };
}
const renames = new Set<{ projectId: string; paths: string[] }>();
function matchesRename(identity: DocumentIdentity, rename: { projectId: string; paths: string[] }): boolean {
  return identity.kind === "project" && identity.projectId === rename.projectId &&
    rename.paths.some((path) => identity.path === path || identity.path.startsWith(`${path}/`));
}
const binaryStore = new IndexedDbDocumentDraftStore();
const blobOf = (value: Blob | Uint8Array | string): Blob => value instanceof Blob
  ? value.slice(0, value.size, value.type)
  : new Blob([typeof value === "string" ? value : new Uint8Array(value)],
    typeof value === "string" ? { type: TEXT_TYPE } : undefined);
/** What the Worker answered. It names an encoding exactly when that is a text. */
async function contentOf(response: Response): Promise<Pick<DocumentSnapshot, "bytes" | "encoding" | "fits">> {
  const encoding = response.headers.get("x-document-encoding") ?? undefined;
  const fits = response.headers.get("x-document-fits")?.split(",").filter(Boolean);
  const bytes = await response.blob();
  return { bytes: bytes.slice(0, bytes.size, encoding ? TEXT_TYPE : "application/octet-stream"), encoding, fits };
}
const revisionValid = (value: unknown): value is string => typeof value === "string" && /^(?:[a-f0-9]{64}|absent)$/.test(value);
const asError = (error: unknown): DocumentError => error instanceof Error ? error : new Error(String(error));

function identityFor(options: DocumentControllerOptions): DocumentIdentity {
  // Absolute attachment paths are not project-relative paths and must stay absolute.
  if (options.readOnly) return { kind: "attachment", sessionId: options.sessionId ?? "", path: options.path, readOnly: true };
  const path = options.path.replace(/\\/g, "/");
  if (!options.projectId || !path || path.startsWith("/") || path.split("/").some((part) => !part || part === "." || part === ".."))
    throw new Error("A project and a relative document path are required.");
  return { kind: "project", projectId: options.projectId, path };
}

/** Text typed just before the page went. IndexedDB does not finish a write
 *  begun then; localStorage does. The next page moves it to the draft store. */
interface LeftDraft { text: string; baselineRevision: string; editorId: string; generation: number }
const leftDraftKey = (identity: DocumentIdentity) => `openprogram.leftDraft.${documentIdentityKey(identity)}`;
function readLeftDraft(identity: DocumentIdentity): LeftDraft | null {
  try { return JSON.parse(readLocal(leftDraftKey(identity)) ?? "null") as LeftDraft | null; } catch { return null; }
}

/** One document's durable draft and serial publication, independent of React. */
export class DocumentController {
  readonly identity: DocumentIdentity;
  private readonly fetcher: typeof fetch;
  private readonly debounceMs: number;
  private readonly maxDebounceMs: number;
  private readonly store: IndexedDbDocumentDraftStore;
  private editorId: string;
  private listeners = new Set<DocumentListener>();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private maxTimer: ReturnType<typeof setTimeout> | null = null;
  private request: Promise<void> | null = null;
  private restoreTask: Promise<void> | null = null;
  private storageQueue: Promise<unknown> = Promise.resolve();
  private loading: Promise<DocumentSnapshot> | null = null;
  private initialized = false;
  private localLoaded = false;
  private baselineRevision = "";
  private storageVersion = 0;
  /** Text the draft store does not hold yet. */
  private unstored: string | null = null;
  private pending: DocumentDraftPending | undefined;
  private closeRequested = false;
  private richEditor: RichDocumentEditor | null = null;
  private richGeneration = 0;
  private richDirty = false;
  private richLeaseRevoked = false;
  private finalization: Promise<void> | null = null;
  private refreshTask: Promise<void> | null = null;
  private richExport: Promise<void> | null = null;
  private richExportTimer: ReturnType<typeof setTimeout> | null = null;
  private richExportMaxTimer: ReturnType<typeof setTimeout> | null = null;
  private state: DocumentControllerState;

  constructor(options: DocumentControllerOptions) {
    this.identity = identityFor(options);
    this.fetcher = options.fetchImpl ?? ((input, init) => globalThis.fetch(input, init));
    this.store = options.draftStore ?? binaryStore;
    this.editorId = options.editorId ?? crypto.randomUUID();
    this.debounceMs = options.debounceMs ?? 300;
    this.maxDebounceMs = options.maxDebounceMs ?? 2000;
    this.state = { identity: this.identity, snapshot: null, draft: null, generation: 0, editorRevision: 0,
      status: "idle", error: null, restoring: false,
      externalChanged: false,
      renaming: [...renames].some((rename) => matchesRename(this.identity, rename)) };
    controllers.set(documentIdentityKey(this.identity), this);
  }

  getState(): DocumentControllerState { return this.state; }
  currentDraft(): Blob | null { return this.state.draft; }
  exportDraft(): Blob | null { return this.state.draft; }
  subscribe(listener: DocumentListener): () => void {
    this.listeners.add(listener);
    listener(this.state);
    return () => this.release(listener);
  }
  release(listener?: DocumentListener): void {
    if (listener) this.listeners.delete(listener);
    if (!this.listeners.size) this.keepDraft();
    if (!this.listeners.size && !this.state.draft && !this.pending && !this.request && !this.restoreTask && !this.refreshTask && !this.richEditor && this.initialized)
      this.evict();
  }
  private evict(): void {
    const key = documentIdentityKey(this.identity);
    if (controllers.get(key) === this) controllers.delete(key);
  }
  private setState(patch: Partial<DocumentControllerState>): void {
    this.state = { ...this.state, ...patch };
    for (const listener of this.listeners) listener(this.state);
  }
  private fail(error: unknown): void {
    this.setState({ status: "error", error: asError(error) });
  }
  private clearTimers(): void {
    if (this.timer) clearTimeout(this.timer);
    if (this.maxTimer) clearTimeout(this.maxTimer);
    this.timer = this.maxTimer = null;
    if (this.richExportTimer) clearTimeout(this.richExportTimer);
    if (this.richExportMaxTimer) clearTimeout(this.richExportMaxTimer);
    this.richExportTimer = this.richExportMaxTimer = null;
  }

  /** Queue current state rather than a stale captured draft. New input cannot
   * be deleted by the completion of an older request or storage transaction. */
  private persistCurrent(): Promise<void> {
    if (this.identity.kind !== "project") return Promise.resolve();
    const identity = this.identity;
    const task = this.storageQueue.then(async () => {
      const key = documentIdentityKey(identity);
      const { generation } = this.state;
      if (!this.state.draft && !this.pending) {
        if (this.storageVersion) await this.store.delete(key, this.storageVersion);
        this.storageVersion = 0;
      } else {
        const record: DocumentDraftRecord = {
          key, projectId: identity.projectId, path: identity.path,
          latestDraft: this.state.draft ?? this.pending!.bytes,
          baselineRevision: this.baselineRevision, generation: this.state.generation,
          editorId: this.editorId, pending: this.pending, updatedAt: Date.now(),
          storageVersion: this.storageVersion,
        };
        this.storageVersion = await this.store.put(record);
      }
      if (generation === this.state.generation) this.dropLeftDraft();
    });
    this.storageQueue = task.catch((error) => { this.fail(error); });
    return task;
  }

  private writeDraft(): void { void this.persistCurrent().catch(() => undefined); }

  /** The editor is left or the page hidden: a draft still waiting for the
   *  pause is stored now. */
  keepDraft(): void { if (this.timer || this.maxTimer) this.writeDraft(); }

  /** The page goes, maybe before the draft store has answered. */
  leavePage(): void {
    if (this.unstored !== null) writeLocal(leftDraftKey(this.identity), JSON.stringify({ text: this.unstored,
      baselineRevision: this.baselineRevision, editorId: this.editorId, generation: this.state.generation } satisfies LeftDraft));
    this.keepDraft();
  }

  private dropLeftDraft(): void {
    this.unstored = null;
    if (readLeftDraft(this.identity)?.editorId === this.editorId) removeLocal(leftDraftKey(this.identity));
  }

  private async loadLocal(): Promise<void> {
    if (this.localLoaded || this.identity.kind !== "project") return;
    const record = await this.store.get(documentIdentityKey(this.identity));
    if (record) {
      if (!revisionValid(record.baselineRevision) || !(record.latestDraft instanceof Blob))
        throw new Error(text("The local draft of this file cannot be read. It has been kept.", "无法读取此文件的本地草稿，草稿已保留。"));
      this.baselineRevision = record.baselineRevision;
      this.editorId = record.editorId;
      this.storageVersion = record.storageVersion ?? 0;
      this.pending = record.pending;
      this.setState({ draft: record.latestDraft, generation: record.generation, status: "dirty" });
    }
    const left = readLeftDraft(this.identity);
    // Another window's draft, or a later one, is not replaced.
    if (left && (!record || (record.editorId === left.editorId && record.generation < left.generation))) {
      this.baselineRevision = left.baselineRevision;
      this.editorId = left.editorId;
      this.setState({ draft: blobOf(left.text), generation: left.generation, status: "dirty" });
      this.writeDraft();
    } else if (left) removeLocal(leftDraftKey(this.identity));
    this.localLoaded = true;
  }

  async hydrate(input: Omit<DocumentSnapshot, "bytes"> & { bytes: Blob | Uint8Array | string }): Promise<void> {
    await this.loadLocal();
    const snapshot = { ...input, bytes: blobOf(input.bytes) };
    if (!this.state.draft && !this.pending) this.baselineRevision = input.revision;
    this.initialized = true;
    this.setState({ snapshot, status: this.state.draft ? "dirty" : "idle", error: null,
      // An operation that was never answered may be what changed the file; sending it again tells.
      externalChanged: Boolean(this.state.draft) && !this.pending && this.baselineRevision !== input.revision });
    if (this.identity.kind === "project" && !revisionValid(this.baselineRevision))
      this.fail(new Error(text("It is not known which version of the file this draft was made from. Export the draft or discard it.", "无法确定此草稿基于文件的哪个版本。请导出或丢弃草稿。")));
  }

  /** `readAs` is the encoding the person chose for a file whose own is not known. */
  async readDisk(signal?: AbortSignal, readAs = this.state.snapshot?.readAs): Promise<DocumentSnapshot> {
    const identity = this.identity;
    const params = identity.kind === "project"
      ? new URLSearchParams({ project_id: identity.projectId, path: identity.path })
      : new URLSearchParams({ session_id: identity.sessionId, path: identity.path });
    if (describeFileFormat(identity.path).mayBeText) params.set("text", "true");
    if (readAs) params.set("encoding", readAs);
    const response = await this.fetcher(`${identity.kind === "project" ? "/api/documents/content" : "/api/file-raw"}?${params}`, { cache: "no-store", signal });
    const diskVersion = response.headers.get("x-document-version") || undefined;
    if (identity.kind === "project" && response.status === 413 && !response.redirected &&
        response.headers.get("content-type")?.split(";")[0].trim().toLowerCase() === "application/json") {
      const problem: unknown = await response.json().catch(() => null);
      if (problem && typeof problem === "object" && "error" in problem && problem.error === "PAYLOAD_TOO_LARGE")
        throw new OversizedProjectFile(text("This file is too large to open. You can download the original.", "文件过大，无法打开。你可以下载原文件。"));
    }
    if (!response.ok) throw Object.assign(new Error(text(`Unable to read document (${response.status}).`, `无法读取文件（${response.status}）。`)), { status: response.status });
    if (identity.kind === "attachment") return { ...await contentOf(response), revision: "", diskVersion };
    const revision = response.headers.get("x-document-revision");
    if (!revisionValid(revision)) throw new Error("The document revision is missing or invalid.");
    const content = await contentOf(response);
    return { ...content, readAs: readAs && content.fits?.includes(readAs) ? readAs : undefined, revision, diskVersion };
  }

  load(): Promise<DocumentSnapshot> {
    if (this.initialized && this.state.snapshot) return Promise.resolve(this.state.snapshot);
    if (this.loading) return this.loading;
    if (this.state.error instanceof OversizedProjectFile) this.setState({ status: "idle", error: null });
    if (this.state.renaming) return Promise.reject(new Error("This document is being renamed."));
    const task = (async () => {
      await this.loadLocal();
      const snapshot = await this.readDisk();
      await this.hydrate(snapshot);
      return snapshot;
    })();
    this.loading = task.catch((error) => { this.fail(error); throw error; }).finally(() => { this.loading = null; });
    return this.loading;
  }

  update(value: Blob | Uint8Array | string): void {
    if (this.identity.kind !== "project" || this.state.status === "closed" || this.state.restoring || this.state.renaming) return;
    if (!this.initialized) { this.fail(new Error("Wait for the document to finish loading before editing.")); return; }
    const draft = blobOf(value);
    this.unstored = typeof value === "string" ? value : null;
    this.setState({ draft, generation: this.state.generation + 1, status: "dirty" });
    // The draft reaches the store when typing pauses, or at once when it is
    // left (keepDraft), closed or saved.
    const save = () => {
      // A save on its way takes this draft up only when it is answered. After
      // one that failed since the last letter, and over a changed file, none is sent.
      if (this.request || this.state.status !== "dirty" || this.state.externalChanged) this.writeDraft();
      void this.drain(false).catch(() => undefined);
    };
    if (this.timer) clearTimeout(this.timer);
    this.timer = setTimeout(() => { this.timer = null; save(); }, this.debounceMs);
    if (!this.maxTimer) this.maxTimer = setTimeout(() => { this.maxTimer = null; save(); }, this.maxDebounceMs);
  }

  /** Attach the one native engine owned by this document generation. */
  attachRichEditor(editor: RichDocumentEditor, generation = this.state.editorRevision): () => void {
    if (this.richEditor && this.richEditor !== editor) throw new Error("This document already owns an editor.");
    if (generation !== this.state.editorRevision || this.state.status === "closed")
      throw new Error("This document editor is no longer active.");
    this.richEditor = editor;
    this.richGeneration = generation;
    this.richLeaseRevoked = false;
    this.richDirty = Boolean(editor.getState?.().dirty);
    notifyRichEditorsChanged();
    if (typeof editor.invokePlugin === "function" && typeof window !== "undefined") {
      void import("@/lib/documents/office-live-commands").then((mod) => {
        mod.installOfficeLiveCommandBridge();
        mod.syncLiveOfficeEditors();
      }).catch(() => undefined);
    }
    return () => {
      if (this.richEditor !== editor) return;
      this.richEditor = null;
      this.richDirty = false;
      notifyRichEditorsChanged();
      this.release();
    };
  }
  /** The currently attached rich document editor, if any. */
  getRichEditor(): RichDocumentEditor | null {
    return this.richLeaseRevoked ? null : this.richEditor;
  }
  markRichEditorDirty(dirty: boolean, editor?: RichDocumentEditor): void {
    if (editor && editor !== this.richEditor) return;
    this.richDirty = dirty;
    if (dirty && this.state.status !== "closed") this.setState({ status: "dirty" });
    if (dirty) this.scheduleRichExport();
  }
  private scheduleRichExport(): void {
    if (!this.richEditor || this.richExport) return;
    if (this.richExportTimer) clearTimeout(this.richExportTimer);
    this.richExportTimer = setTimeout(() => { this.richExportTimer = null; void this.exportRichEditor().catch(() => undefined); }, this.debounceMs);
    if (!this.richExportMaxTimer) this.richExportMaxTimer = setTimeout(() => {
      this.richExportMaxTimer = null;
      if (this.richExportTimer) clearTimeout(this.richExportTimer);
      this.richExportTimer = null;
      void this.exportRichEditor().catch(() => undefined);
    }, this.maxDebounceMs);
  }
  private async exportRichEditor(): Promise<void> {
    if (!this.richEditor || !this.richDirty || this.state.status === "closed") return;
    const editor = this.richEditor;
    this.richExport = Promise.resolve().then(async () => {
      if (!editor.save) throw new Error("The Office editor cannot export the dirty document.");
      await editor.save(undefined, { commitPendingInput: false });
      await editor.flushPendingSaves();
      this.richDirty = Boolean(editor.getState?.().dirty);
    }).catch((error) => { this.fail(error); throw error; }).finally(() => {
      this.richExport = null;
      if (this.richDirty && this.state.status !== "error") this.scheduleRichExport();
    });
    await this.richExport;
  }
  async resetRichEditor(): Promise<void> {
    const editor = this.richEditor;
    const nextRevision = this.state.editorRevision + 1;
    this.richGeneration = nextRevision;
    this.richLeaseRevoked = true;
    this.richDirty = false;
    if (this.richExportTimer) clearTimeout(this.richExportTimer);
    if (this.richExportMaxTimer) clearTimeout(this.richExportMaxTimer);
    this.richExportTimer = this.richExportMaxTimer = null;
    this.setState({ editorRevision: nextRevision });
    if (!editor) return;
    try {
      await editor.destroy();
      if (this.richEditor === editor) this.richEditor = null;
      notifyRichEditorsChanged();
    } catch (error) {
      if (this.richEditor !== editor) this.richEditor = editor;
      throw error;
    }
  }
  /** Called by the native onSave callback. It acknowledges only after the
   * bytes have reached the existing durable draft store. */
  async stageRichExport(bytes: Blob | Uint8Array | string, generation = this.richGeneration): Promise<void> {
    if (!this.richEditor || this.richLeaseRevoked || generation !== this.richGeneration || this.state.status === "closed")
      throw new Error("The Office editor generation is no longer active.");
    const draft = blobOf(bytes);
    this.setState({ draft, generation: this.state.generation + 1, status: "dirty" });
    await this.persistCurrent();
    void this.drain(false).catch(() => undefined);
  }

  /** Send what is not saved. `asked` is false for the automatic save, which sends nothing after a failure or over a
   *  file that has changed; one that was asked for is sent, and the Worker compares. */
  private drain(asked: boolean): Promise<void> {
    if (this.request) return this.request;
    // Before a request is installed: whoever waits for that one takes the draft for saved.
    if (!asked && (this.state.status === "error" || this.state.externalChanged)) return Promise.resolve();
    // Install the serial request before digest, persistence, or network awaits.
    const task = Promise.resolve().then(async () => {
      if (this.state.status === "closed") return;
      if (!this.pending && !this.state.draft) {
        await this.persistCurrent();
        // Nothing is left to save, so nothing is left that failed.
        if (this.state.status === "error" && this.state.snapshot) this.setState({ status: "idle", error: null });
        return;
      }
      if (!revisionValid(this.baselineRevision) && this.identity.kind === "project") {
        await this.persistCurrent();
        throw new Error("The original document revision is unavailable; the draft was retained.");
      }
      while (this.pending || this.state.draft) {
        const waiting = this.pending;
        const operation = this.pending ??= {
          kind: "content", bytes: this.state.draft!, baseline: this.baselineRevision,
          key: crypto.randomUUID(), editor: this.editorId, close: this.closeRequested,
          generation: this.state.generation,
        };
        // One that could not be stored was not sent: the next save starts anew.
        await this.persistCurrent().catch((error) => { this.pending = waiting; throw error; });
        this.setState({ status: "saving" });
        const result = await this.send(operation);
        // A saved text gets the encoding of its file, a restored version has its own.
        const encoding = operation.kind === "restore" ? operation.encoding : this.state.snapshot?.encoding;
        this.baselineRevision = result.revision;
        this.pending = undefined;
        const newer = this.state.generation !== operation.generation;
        this.setState({ snapshot: { bytes: operation.bytes, encoding, revision: result.revision, mtime: result.mtime },
          draft: newer ? this.state.draft : null, status: newer ? "dirty" : "idle", error: null, externalChanged: false });
        await this.persistCurrent();
      }
    }).catch((error) => { this.fail(error); throw error; });
    this.request = task.finally(() => { this.request = null; this.release(); });
    return this.request;
  }

  hasLocalChanges(): boolean {
    return Boolean(this.state.draft || this.pending || this.request || this.richDirty
      || this.richEditor?.getState?.().dirty || this.state.status === "dirty" || this.state.status === "saving");
  }

  /** Edits the file does not hold yet: a draft, a native editor's change
   *  not yet exported, or a save that failed. A save already on its way is
   *  not one; closing waits for it and asks nothing. */
  hasUnsavedChanges(): boolean {
    return Boolean(this.state.draft || this.pending || this.richDirty
      || this.richEditor?.getState?.().dirty
      || this.state.status === "dirty" || this.state.status === "error");
  }

  /** A close has begun: the document is on its way out and a new view of
   *  the same file gets a fresh controller instead. */
  isClosing(): boolean { return this.closeRequested; }

  canReplacePreview(): boolean {
    // A native editor is written only for changes it reported. Closing,
    // refreshing or replacing it never exports what nobody changed: the
    // engine's copy is its reading of the file, not the file.
    return !this.hasLocalChanges();
  }

  /** What the Worker says of the file without reading it, asked for within four seconds. */
  private async stat(signal?: AbortSignal): Promise<{ version?: unknown; watch?: unknown }> {
    const identity = this.identity;
    const params = identity.kind === "project"
      ? new URLSearchParams({ project_id: identity.projectId, path: identity.path })
      : new URLSearchParams({ session_id: identity.sessionId, path: identity.path });
    const soon = AbortSignal.timeout(4000);
    const response = await this.fetcher(`/api/documents/stat?${params}`, { cache: "no-store", signal: signal ? AbortSignal.any([signal, soon]) : soon });
    if (!response.ok) throw new Error(`Unable to check file updates (${response.status}).`);
    return await response.json() as { version?: unknown; watch?: unknown };
  }

  /** Compare the file with the version the draft was made from. A file that
   *  is known to have changed is not looked at again until it is read. */
  async checkForUpdates(signal?: AbortSignal): Promise<void> {
    if (this.request) await this.request.catch(() => undefined);
    const { snapshot, status, externalChanged } = this.state;
    // The answer to an operation still to be sent again says whether the file is its own.
    if (!snapshot || status === "closed" || externalChanged || this.pending) return;
    const { version } = await this.stat(signal);
    if (typeof version !== "string" || !version) throw new Error("File update status is unavailable.");
    if (version === snapshot.diskVersion) return;
    // An attachment has no revision: its version alone says that it changed.
    const disk = this.identity.kind === "project" ? await this.readDisk(signal) : null;
    if (signal?.aborted) return;
    // Saved or read again meanwhile: what was read here is compared with neither.
    if (this.request || this.state.snapshot !== snapshot) return this.checkForUpdates(signal);
    if (disk?.revision === this.baselineRevision) this.setState({ snapshot: { ...snapshot, diskVersion: disk.diskVersion } });
    else this.setState({ externalChanged: true });
  }

  /** Ask the Worker to announce changes to this file; returns the key its
   *  `files` change frames carry (openprogram/host/file_changes.py). */
  async follow(signal?: AbortSignal): Promise<string | null> {
    const { watch } = await this.stat(signal);
    return typeof watch === "string" && watch ? watch : null;
  }

  /** Read disk again without publishing or discarding an editor's local state. */
  refresh(readAs?: string): Promise<void> {
    if (this.refreshTask) return this.refreshTask;
    const task = (async () => {
      await this.load();
      if (this.state.restoring || this.state.renaming || this.state.status === "closed") return;
      if (this.hasLocalChanges()) throw new Error(text("Save or discard your local changes before refreshing. Your draft was retained.", "请先保存或丢弃本地修改，再刷新。草稿已保留。"));
      this.setState({ restoring: true });
      this.richEditor?.setInputEnabled?.(false);
      try {
        const disk = await this.readDisk(undefined, readAs);
        if (this.hasLocalChanges()) throw new Error(text("Your local changes have been kept. Refresh again after saving.", "本地修改已保留。请在保存后重新刷新。"));
        await this.resetRichEditor();
        this.baselineRevision = disk.revision;
        this.setState({ snapshot: disk, draft: null, status: "idle", error: null, externalChanged: false });
      } finally { this.richEditor?.setInputEnabled?.(true); this.setState({ restoring: false }); }
    })();
    this.refreshTask = task.finally(() => { this.refreshTask = null; this.release(); });
    return this.refreshTask;
  }

  /** Store the text in UTF-8, whatever the file is in, and read the file again: a declaration in it names utf-8 now.
   *  Until both are done the draft is as it was. */
  async saveAsUtf8(): Promise<void> {
    if (this.refreshTask) await this.refreshTask.catch(() => undefined);
    this.setState({ restoring: true });
    this.richEditor?.setInputEnabled?.(false);
    this.keepDraft();
    try {
      await this.flushRichEditor();
      if (this.request) await this.request.catch(() => undefined);
      const bytes = this.state.draft ?? this.state.snapshot?.bytes;
      if (!bytes) throw new Error("Wait for the document to finish loading before saving it.");
      const task = (async () => {
        await this.send({ kind: "content", bytes, baseline: this.baselineRevision, key: crypto.randomUUID(),
          editor: this.editorId, close: true, generation: this.state.generation }, this.identity, "utf-8");
        const disk = await this.readDisk();
        await this.resetRichEditor();
        this.baselineRevision = disk.revision;
        this.pending = undefined;
        this.setState({ snapshot: disk, draft: null, status: "idle", error: null, externalChanged: false });
        await this.persistCurrent();
      })();
      this.request = task.finally(() => { this.request = null; this.release(); });
      await this.request;
    } finally { this.richEditor?.setInputEnabled?.(true); this.setState({ restoring: false }); }
  }

  async publishNewDocument(path: string, bytes: Blob, idempotencyKey: string): Promise<void> {
    if (this.identity.kind !== "project") throw new Error("This attachment is read-only.");
    const identity = identityFor({ projectId: this.identity.projectId, path });
    if (identity.path === this.identity.path) throw new Error(text("Choose a different file path.", "请选择其他文件路径。"));
    await this.send({ kind: "content", bytes, baseline: "absent", key: idempotencyKey,
      editor: this.editorId, close: true, generation: 0 }, identity);
  }

  private async send(operation: DocumentDraftPending, identity: DocumentIdentity = this.identity, textForm: "true" | "utf-8" = "true"): Promise<{ revision: string; mtime?: number }> {
    if (identity.kind !== "project") throw new Error("This attachment is read-only.");
    const url = operation.kind === "restore" ? "/api/documents/history/restore"
      : `/api/documents/content?${new URLSearchParams({ project_id: identity.projectId, path: identity.path })}`;
    const init: RequestInit = operation.kind === "restore" ? {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ project_id: identity.projectId, path: identity.path,
        version: operation.version, side: operation.side, baseline_revision: operation.baseline,
        idempotency_key: operation.key, editor_id: operation.editor }),
    } : {
      method: "PUT", body: operation.bytes,
      headers: { "content-type": operation.bytes.type || "application/octet-stream",
        "x-baseline-revision": operation.baseline, "idempotency-key": operation.key,
        "x-editor-id": operation.editor, "x-history-close": String(operation.close),
        // The file keeps its own encoding and line ends, and with "utf-8" the line ends alone.
        ...(isTextBlob(operation.bytes) ? { "x-document-text": textForm } : {}) },
    };
    let response: Response | undefined;
    for (let attempt = 0; attempt < 2; attempt++) {
      try { response = await this.fetcher(url, init); }
      catch (error) { if (attempt === 1) throw error; continue; }
      if (response.status < 500 || attempt === 1) break;
    }
    if (!response?.ok) {
      const answer = await response?.json().catch(() => null) as { error?: string; error_code?: string; message?: string } | null | undefined;
      const code = answer?.error_code ?? answer?.error;
      const conflict = code === "CONFLICT";
      const refused = response?.status === 422;
      const error: DocumentError = Object.assign(new Error((refused && answer?.message) || (conflict
        ? identity === this.identity ? changedText(text, Boolean(this.state.draft))
          : text("The destination already exists. Choose a different file path.", "目标文件已存在。请选择其他路径。")
        : text(`The file may not have been saved (${response?.status ?? "offline"}).`, `无法确认文件是否已保存（${response?.status ?? "离线"}）。`))), { status: response?.status, code });
      // The answer is about this content: what is written next is saved in its place.
      if ((refused || conflict) && this.pending === operation) { this.pending = undefined; this.writeDraft(); }
      if (conflict && identity === this.identity) this.setState({ externalChanged: true, error });
      throw error;
    }
    const result = await response.json() as { ok?: boolean; status?: string; revision?: string; mtime?: number };
    if (result.ok !== true || result.status !== "committed" || !revisionValid(result.revision))
      throw new Error(text("The file may not have been saved. Your changes have been kept.", "无法确认文件是否已保存。修改已保留。"));
    return { revision: result.revision, mtime: result.mtime };
  }

  async flush(): Promise<void> {
    if (this.state.renaming) throw new Error(text("Wait until the file has been renamed.", "请等待文件重命名完成。"));
    this.clearTimers();
    if (this.loading) {
      try { await this.loading; }
      catch (error) {
        if (!this.localLoaded || this.state.draft || this.pending) throw error;
      }
    }
    if (this.restoreTask) await this.restoreTask;
    if (this.identity.kind === "attachment") return;
    await this.flushRichEditor();
    await this.drain(true);
  }
  private async flushRichEditor(): Promise<void> {
    this.clearTimers();
    if (this.richExport) await this.richExport.catch(() => undefined);
    const editor = this.richEditor;
    if (!editor || this.richLeaseRevoked || this.richGeneration !== this.state.editorRevision) return;
    if (editor.commitPendingChanges) {
      const changed = await editor.commitPendingChanges();
      if (this.richEditor !== editor || this.richLeaseRevoked || this.richGeneration !== this.state.editorRevision)
        throw new Error("The document editor changed while committing its input.");
      // Finishing a cell may also have scheduled an autosave.
      this.clearTimers();
      if (changed) this.richDirty = true;
    }
    if (!this.richDirty) return;
    if (!editor.save) throw new Error("The Office editor cannot export the dirty document.");
    await editor.save();
    await editor.flushPendingSaves();
    this.richDirty = Boolean(editor.getState?.().dirty);
  }
  async discard(): Promise<void> {
    if (this.richEditor) await this.resetRichEditor();
    this.clearTimers();
    if (this.restoreTask) await this.restoreTask.catch(() => undefined);
    if (this.request) await this.request.catch(() => undefined);
    await this.storageQueue;
    if (this.identity.kind === "project") await this.store.delete(documentIdentityKey(this.identity), this.storageVersion);
    this.storageVersion = 0;
    this.pending = undefined;
    this.dropLeftDraft();
    this.richDirty = false;
    this.setState({ draft: null, status: "idle", error: null });
  }
  async discardDraft(): Promise<void> { await this.reloadDisk(); }
  async reloadDisk(): Promise<void> {
    if (this.refreshTask) await this.refreshTask.catch(() => undefined);
    if (this.restoreTask) await this.restoreTask.catch(() => undefined);
    this.setState({ restoring: true });
    this.clearTimers();
    try {
      if (this.request) await this.request.catch(() => undefined);
      const disk = await this.readDisk();
      await this.discard();
      await this.resetRichEditor();
      this.richGeneration = this.state.generation + 1;
      this.baselineRevision = disk.revision;
      this.setState({ snapshot: disk, draft: null, status: "idle", error: null, externalChanged: false });
    } finally { this.setState({ restoring: false }); }
  }
  async listHistory(limit = 25, cursor?: string): Promise<DocumentHistoryPage> {
    if (this.identity.kind !== "project") return { entries: [] };
    const params = new URLSearchParams({ project_id: this.identity.projectId, path: this.identity.path, limit: String(limit) });
    if (cursor) params.set("cursor", cursor);
    const response = await this.fetcher(`/api/documents/history?${params}`);
    if (!response.ok) throw new Error(text("The history of this file could not be loaded.", "无法加载此文件的历史。"));
    return await response.json() as DocumentHistoryPage;
  }
  async historyContent(version: string, side: "before" | "after" = "after"): Promise<Pick<DocumentSnapshot, "bytes" | "encoding">> {
    if (this.identity.kind !== "project") throw new Error("History is unavailable for this attachment.");
    const params = new URLSearchParams({ project_id: this.identity.projectId, path: this.identity.path, version, side });
    if (describeFileFormat(this.identity.path).mayBeText) params.set("text", "true");
    const response = await this.fetcher(`/api/documents/history/content?${params}`);
    if (!response.ok) throw new Error(text("This version could not be read.", "无法读取此版本。"));
    return contentOf(response);
  }
  restore(version: string, side: "before" | "after" = "after"): Promise<void> {
    if (this.refreshTask) return Promise.reject(new Error(text("Wait until the file has been refreshed.", "请等待文件刷新完成。")));
    if (this.state.renaming) return Promise.reject(new Error(text("Wait until the file has been renamed.", "请等待文件重命名完成。")));
    if (this.restoreTask) return this.restoreTask;
    this.setState({ restoring: true });
    this.richEditor?.setInputEnabled?.(false);
    const task = Promise.resolve().then(async () => {
      await this.flushRichEditor();
      await this.drain(true);
      this.pending = { kind: "restore", ...await this.historyContent(version, side), baseline: this.baselineRevision,
        key: crypto.randomUUID(), editor: this.editorId, close: true,
        generation: this.state.generation, version, side };
      await this.persistCurrent();
      await this.drain(true);
      await this.resetRichEditor();
    });
    this.restoreTask = task.finally(() => { this.restoreTask = null; this.richEditor?.setInputEnabled?.(true); this.setState({ restoring: false }); });
    return this.restoreTask;
  }
  async prepareRename(): Promise<void> {
    this.setState({ renaming: true });
    if (this.refreshTask) await this.refreshTask;
    this.richEditor?.setInputEnabled?.(false);
    await this.flushRichEditor();
    // Finish reads started before the rename barrier so preflight sees any
    // recovered draft. New controllers cannot begin reads through the barrier.
    if (this.loading) await this.loading.catch(() => undefined);
  }
  async finishRename(succeeded: boolean): Promise<void> {
    this.richEditor?.setInputEnabled?.(true);
    if (succeeded && !this.state.draft && !this.pending) {
      this.clearTimers();
      this.setState({ status: "closed" });
      const editor = this.richEditor;
      try {
        await editor?.destroy();
        if (this.richEditor === editor) this.richEditor = null;
        this.evict();
      } catch (error) { this.setState({ error: asError(error) }); }
    } else this.setState({ renaming: false });
  }
  async close(): Promise<void> {
    if (this.finalization) return this.finalization;
    this.finalization = (async () => {
      this.closeRequested = true;
      const editor = this.richEditor;
      editor?.setInputEnabled?.(false);
      try {
        if (this.refreshTask) await this.refreshTask;
        await this.flush();
        if (editor) {
          await editor.destroy();
          if (this.richEditor === editor) this.richEditor = null;
          notifyRichEditorsChanged();
        }
      } catch (error) {
        this.closeRequested = false;
        editor?.setInputEnabled?.(true);
        this.fail(error);
        throw error;
      }
      this.setState({ status: "closed" });
      this.evict();
      this.listeners.clear();
    })().finally(() => { this.finalization = null; });
    return this.finalization;
  }
}
if (typeof window !== "undefined") {
  window.addEventListener?.("pagehide", () => { for (const controller of controllers.values()) controller.leavePage(); });
  window.document?.addEventListener?.("visibilitychange", () => {
    if (document.hidden) for (const controller of controllers.values()) controller.keepDraft();
  });
}
/** Freeze affected editors for the entire structured server rename. The
 * caller releases this barrier in finally, including compensation failures. */
export async function beginDocumentRename(projectId: string, oldPath: string, newPath: string): Promise<(succeeded: boolean) => Promise<void>> {
  const rename = { projectId, paths: [oldPath, newPath] };
  renames.add(rename);
  const affected = [...controllers.values()].filter((controller) => matchesRename(controller.identity, rename));
  const results = await Promise.allSettled(affected.map((controller) => controller.prepareRename()));
  const failed = results.find((result) => result.status === "rejected");
  if (failed?.status === "rejected") {
    renames.delete(rename);
    await Promise.all(affected.map((controller) => controller.finishRename(false)));
    throw failed.reason;
  }
  return async (succeeded) => {
    renames.delete(rename);
    await Promise.all([...controllers.values()].filter((controller) => matchesRename(controller.identity, rename))
      .map((controller) => controller.finishRename(succeeded)));
  };
}
export function getOrCreateDocumentController(options: DocumentControllerOptions): DocumentController {
  const identity = identityFor(options);
  const existing = controllers.get(documentIdentityKey(identity));
  return existing && !existing.isClosing() ? existing : new DocumentController(options);
}
export function lookupDocumentController(identity: DocumentIdentity): DocumentController | null {
  return controllers.get(documentIdentityKey(identity)) ?? null;
}
export async function closeDocumentController(identity: DocumentIdentity): Promise<void> {
  await lookupDocumentController(identity)?.close();
}
export { controllers as documentControllers };
