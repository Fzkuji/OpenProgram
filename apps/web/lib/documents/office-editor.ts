"use client";

import type { DocumentController, } from "@/lib/files/document/document-controller";
import type { RichDocumentEditor } from "@/lib/files/document/document-types";
import { editorKind, type EditorKind, type EditorSelection } from "./editor-selection";
import { fidelityCheckable, incompleteRead, type IncompleteRead } from "./office-fidelity";
import { translateText } from "@/lib/i18n";

export interface OfficeEditorInstance extends RichDocumentEditor {
  save(targetExt?: string, options?: { commitPendingInput?: boolean }): Promise<File>;
  getState(): { dirty: boolean; readonly: boolean; destroyed: boolean; status?: string };
  invokePlugin?(plugin: string, payload: unknown): Promise<unknown>;
  /** What is selected; null from an editor that cannot tell. Text typed in a cell is taken into the document first. */
  readSelection?(kind: EditorKind): Promise<EditorSelection | null>;
}

/** The plugin that reads the selection, as the host's availability names it. */
export interface SelectionPlugin { plugin: string; configUrl: string }

/** The plugin starts with the document; one that is not there by then does not come. */
const PLUGIN_START = 3000;
const PLUGIN_ANSWER = 10000;

/** The engine read the file with slides or sheets missing. It is not
 *  shown: what it would show is not the file, and what it would save
 *  would replace the file with the part it kept. */
export class IncompleteReadError extends Error {
  readonly read: IncompleteRead;
  constructor(read: IncompleteRead, fileName: string) {
    super(`The built-in editor read only ${read.kept} of the ${read.expected} ${/\.(xlsx|xlsm|xltx)$/i.test(fileName) ? "sheets" : "slides"} in this file, so it was not opened. The file was not changed.`);
    this.name = "IncompleteReadError";
    this.read = read;
  }
}
interface OfficeMount { activate(): Promise<OfficeEditorInstance>; destroy(): Promise<void>; }
interface OfficeApi { mountOfficeEditor(container: HTMLElement, options: Record<string, unknown>): OfficeMount; }
interface HostAvailability { available: boolean; installable?: boolean; downloadBytes?: number; moduleUrl?: string; hostUrl?: string; packageVersion?: string; hostBuildId?: string; assetManifestDigest?: string; reason?: string; selection?: SelectionPlugin; }

/** The server's answer while the built-in `office_editor` application is disabled. */
export const OFFICE_EDITOR_DISABLED = "office_editor_disabled";

export async function officeHostAvailability(sessionId: string, fetcher: typeof fetch = fetch, signal?: AbortSignal): Promise<HostAvailability> {
  const response = await fetcher(`/api/documents/office-host?session_id=${encodeURIComponent(sessionId)}`, { signal });
  if (!response.ok) throw new Error(`Office resources are unavailable (${response.status}).`);
  const value = await response.json() as HostAvailability;
  if (value.reason === OFFICE_EDITOR_DISABLED) return value;
  if ((!value.available || !value.hostUrl) && !value.installable) throw new Error(value.reason ?? "Office editing is unavailable.");
  return value;
}

async function loadApi(url: string): Promise<OfficeApi> {
  if (!/^\/api\/documents\/office-module\/[a-f0-9]{64}\.js$/.test(url))
    throw new Error("The Office module identity is invalid.");
  return import(/* webpackIgnore: true */ url) as Promise<OfficeApi>;
}

export interface OfficeEditorOptions {
  container: HTMLElement;
  controller: DocumentController;
  bytes: Blob;
  fileName: string;
  hostUrl: string;
  moduleUrl: string;
  initialMode?: "preview" | "edit";
  packageVersion?: string;
  hostBuildId?: string;
  assetManifestDigest?: string;
  readonly?: boolean;
  exportOnly?: boolean;
  generation?: number;
  /** Lets `readSelection` tell what is selected. */
  selection?: SelectionPlugin;
  signal?: AbortSignal;
  onError?: (error: Error) => void;
  onReadonlyChange?: (readonly: boolean) => void;
}

export async function createBoundOfficeEditor(options: OfficeEditorOptions): Promise<OfficeEditorInstance> {
  if (options.bytes.size > 64 * 1024 * 1024) throw new Error("Office preview supports files up to 64 MiB. Download the file to open it locally.");
  options.signal?.throwIfAborted();
  const api = await loadApi(options.moduleUrl);
  options.signal?.throwIfAborted();
  const generation = options.generation ?? options.controller.getState().editorRevision;
  let readyResolve!: () => void;
  let readyReject!: (error: Error) => void;
  const ready = new Promise<void>((resolve, reject) => { readyResolve = resolve; readyReject = reject; });
  void ready.catch(() => undefined);
  // While the engine's reading of the file is being checked, its export is
  // compared, never kept, and its dirty notices are its own.
  let probing = false;
  const { selection } = options;
  let pluginReady!: (ready: true) => void;
  const pluginStarted = new Promise<true>((resolve) => { pluginReady = resolve; });
  // The host reports a failed call of the plugin a second time, as an error of the editor. The caller has it already,
  // so what comes meanwhile waits until the call has ended, and only other errors are passed on.
  let reading = 0, held: Error[] = [];
  const readingEnded = (failure?: unknown) => {
    held = held.filter((error) => error.message !== (failure as Error | undefined)?.message);
    if (--reading) return;
    for (const error of held.splice(0)) options.onError?.(error);
  };
  const mount = api.mountOfficeEditor(options.container, {
    hostUrl: options.hostUrl,
    expectedHostIdentity: {
      packageVersion: options.packageVersion ?? "",
      hostBuildId: options.hostBuildId ?? "",
      assetManifestDigest: options.assetManifestDigest ?? "",
    },
    file: new File([options.bytes], options.fileName, { type: options.bytes.type || "application/octet-stream" }),
    fileName: options.fileName,
    mode: options.readonly || options.initialMode !== "edit" ? "readonly" : "edit",
    readonly: Boolean(options.readonly),
    // Preview uses the existing engine in readonly mode so native undo survives.
    canReturnToPreview: false,
    saveBehavior: options.readonly ? "download" : "callback",
    onSave: options.readonly ? undefined : async (file: File) => {
      if (!options.exportOnly && !probing) await options.controller.stageRichExport(file, generation);
      return true;
    },
    onDirtyChange: (dirty: boolean, instance: OfficeEditorInstance) => {
      if (!options.exportOnly && !probing) options.controller.markRichEditorDirty(dirty, instance);
    },
    ...(selection ? {
      plugins: { configUrls: [selection.configUrl], autostart: [selection.plugin] },
      onPluginReady: (plugin: string) => { if (plugin === selection.plugin) pluginReady(true); },
    } : {}),
    onReady: () => readyResolve(),
    onStateChange: (state: { readonly: boolean }) => options.onReadonlyChange?.(state.readonly),
    onError: (error: Error) => { readyReject(error); if (reading) held.push(error); else options.onError?.(error); },
  });
  let cleanup: Promise<void> | undefined;
  const destroy = () => cleanup ??= mount.destroy();
  let rejectStartup!: (error: unknown) => void;
  const stopped = new Promise<never>((_, reject) => { rejectStartup = reject; });
  const stop = (error: unknown) => {
    rejectStartup(error);
    void destroy().catch(() => undefined);
  };
  const abort = () => stop(options.signal!.reason);
  options.signal?.addEventListener("abort", abort, { once: true });
  const timeout = setTimeout(() => stop(new Error("The Office document did not finish loading.")), 45000);
  let editor: OfficeEditorInstance;
  try {
    const activated = mount.activate().then(async instance => {
      // Host activation can precede the native document's ready state.
      if (instance.getState().status !== "ready") await ready;
      return instance;
    });
    editor = await Promise.race([activated, stopped]);
    options.signal?.throwIfAborted();
  } catch (error) { await destroy(); throw error; }
  finally {
    clearTimeout(timeout);
    options.signal?.removeEventListener("abort", abort);
  }
  const bound: OfficeEditorInstance = Object.assign(editor, {
    setInputEnabled(enabled: boolean) {
      options.container.toggleAttribute("inert", !enabled);
      options.container.setAttribute("aria-disabled", String(!enabled));
      if (!enabled) (document.activeElement as HTMLElement | null)?.blur?.();
    },
    async readSelection(kind: EditorKind) {
      if (!selection || !editor.invokePlugin || !await within(pluginStarted, PLUGIN_START)) return null;
      reading++;
      const asked = editor.invokePlugin(selection.plugin, { editor: kind, editable: editor.getState().readonly === false });
      void asked.then(() => readingEnded(), readingEnded);
      const answer = await within(asked, PLUGIN_ANSWER);
      if (!answer || typeof answer !== "object") throw new Error("The editor did not tell what is selected.");
      return answer as EditorSelection;
    },
  });
  if (!options.readonly && !options.exportOnly && fidelityCheckable(options.fileName) && editor.getState().readonly === false) {
    let missing: IncompleteRead | null = null;
    probing = true;
    try {
      const exported = await bound.save(undefined, { commitPendingInput: false });
      missing = await incompleteRead(options.bytes, exported, options.fileName);
    } catch (error) {
      // An engine that cannot export at all cannot overwrite anything either.
      if (options.signal?.aborted) { await bound.destroy(); throw error; }
    } finally { probing = false; }
    if (missing) { await bound.destroy(); throw new IncompleteReadError(missing, options.fileName); }
  }
  if (!options.readonly && !options.exportOnly) {
    if (selection && editor.invokePlugin && editorKind(options.fileName) === "cell") {
      const invoke = editor.invokePlugin.bind(editor);
      const point = async (commit: boolean) => {
        const answer = await within(pluginStarted, PLUGIN_START)
          && await within(invoke(selection.plugin, { editor: "cell", checkpoint: true, editable: commit }), PLUGIN_ANSWER);
        if (!answer || typeof answer !== "object" || !("point" in answer) || typeof answer.point !== "string")
          throw new Error(translateText("Could not confirm the current cell edit. The spreadsheet is still open.", "无法确认当前单元格的修改，表格仍保持打开。"));
        return answer.point;
      };
      let exported = "start";
      bound.commitPendingChanges = async () => !editor.getState().readonly && await point(true) !== exported;
      const save = editor.save.bind(editor);
      bound.save = async (target, settings) => {
        // Sample before serialization. A newer edit must not be counted as saved.
        const current = await point(false);
        const file = await save(target, settings);
        exported = current;
        return file;
      };
    }
    try {
      const detach = options.controller.attachRichEditor(bound, generation);
      const destroy = bound.destroy.bind(bound);
      bound.destroy = async () => { await destroy(); detach(); };
    } catch (error) { await bound.destroy(); throw error; }
  }
  return bound;
}

/** What the promise gives, or null when it takes longer. */
function within<T>(promise: Promise<T>, milliseconds: number): Promise<T | null> {
  let timer: ReturnType<typeof setTimeout>;
  const late = new Promise<null>((resolve) => { timer = setTimeout(() => resolve(null), milliseconds); });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

/** Conversion uses a disposable engine with no publication rights to the source. */
export async function convertOfficeDocument(controller: DocumentController, bytes: Blob, fileName: string,
  targetFormat: string, signal: AbortSignal): Promise<File> {
  signal.throwIfAborted();
  const availability = await officeHostAvailability(crypto.randomUUID().replace(/-/g, "").slice(0, 20), fetch, signal);
  signal.throwIfAborted();
  if (!availability.available) {
    const disabled = availability.reason === OFFICE_EDITOR_DISABLED;
    const failure = new Error(disabled ? translateText("Turn on ONLYOFFICE in Applications before converting this file.", "请先在“应用”中启用 ONLYOFFICE，再转换此文件。")
      : translateText("Install Office document support before converting this file.", "请先安装 Office 文档支持，再转换此文件。"));
    failure.name = disabled ? "OfficeDisabledError" : "OfficeNotInstalledError";
    throw failure;
  }
  const container = document.createElement("div");
  Object.assign(container.style, { position: "fixed", width: "1024px", height: "768px",
    top: "0", left: "0", visibility: "hidden", pointerEvents: "none" });
  container.inert = true;
  document.body.appendChild(container);
  let editor: OfficeEditorInstance | undefined;
  try {
    editor = await createBoundOfficeEditor({ container, controller, bytes, fileName,
      hostUrl: availability.hostUrl!, moduleUrl: availability.moduleUrl ?? "",
      packageVersion: availability.packageVersion, hostBuildId: availability.hostBuildId,
      assetManifestDigest: availability.assetManifestDigest, initialMode: "edit", exportOnly: true, signal });
    signal.throwIfAborted();
    const converted = await editor.save(targetFormat);
    await editor.flushPendingSaves();
    signal.throwIfAborted();
    return converted;
  } finally {
    try { await editor?.destroy(); } finally { container.remove(); }
  }
}
