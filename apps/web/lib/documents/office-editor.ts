"use client";

import type { DocumentController, } from "@/lib/files/document/document-controller";
import type { DocumentIdentity, RichDocumentEditor } from "@/lib/files/document/document-types";
import { editorKind, type EditorKind, type EditorSelection } from "./editor-selection";
import { fidelityCheckable, incompleteRead, type IncompleteRead } from "./office-fidelity";
import { translateText } from "@/lib/i18n";

export interface OfficeEditorInstance extends RichDocumentEditor {
  save(targetExt?: string, options?: { commitPendingInput?: boolean }): Promise<File>;
  getState(): { dirty: boolean; readonly: boolean; destroyed: boolean; status?: string };
  invokePlugin?(plugin: string, payload: unknown): Promise<unknown>;
  /** What is selected; null from an editor that cannot tell. Text typed in a cell is taken into the document first. */
  readSelection?(kind: EditorKind): Promise<EditorSelection | null>;
  /** Notify the editor whether its enclosing file pane is visible (pauses deferred background probes while hidden). */
  setPaneVisible?(visible: boolean): void;
  /** Destroy the underlying host immediately, bypassing the warm close-and-reopen pool. */
  destroyNow?(): Promise<void>;
}

/** Live handle exposed to companion integrations (such as allowlisted AI live
 *  commands) while an Office editor is actively mounted for a document. */
export interface ActiveOfficeEditorHandle {
  readonly identity: DocumentIdentity;
  readonly identityKey: string;
  readonly fileName: string;
  readonly kind: EditorKind;
  readonly pluginGuid: string | null;
  isEditable(): boolean;
  invokePlugin(payload: unknown, timeoutMs?: number): Promise<unknown>;
  readSelection?(): Promise<EditorSelection | null>;
  flush(): Promise<void>;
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
interface OfficeMount {
  activate(): Promise<OfficeEditorInstance>;
  destroy(): Promise<void>;
  getState?(): { id?: string; origin?: string; phase?: string; error?: Error };
}
interface OfficeApi { mountOfficeEditor(container: HTMLElement, options: Record<string, unknown>): OfficeMount; }
export interface HostAvailability { available: boolean; installable?: boolean; downloadBytes?: number; moduleUrl?: string; hostUrl?: string; packageVersion?: string; hostBuildId?: string; assetManifestDigest?: string; reason?: string; selection?: SelectionPlugin; }

/** The server's answer while the built-in `office_editor` application is disabled. */
export const OFFICE_EDITOR_DISABLED = "office_editor_disabled";

const OFFICE_PREFETCH_TTL_MS = 30_000;
const WARM_HOST_CACHE_TTL_MS = 30_000;
const DEFAULT_DEFERRED_FIDELITY_DELAY_MS = 4000;
const STANDBY_PREWARM_DELAY_MS = 1000;
const MAX_PARKED_OFFICE_EDITORS = 2;
const PARKED_OFFICE_TTL_MS = 45_000;
const OFFICE_PREVIEW_WARM_TTL_MS = 15_000;
const MAX_PREVIEW_WARM_ENTRIES = 32;

const OFFICE_EDITOR_EXT_RE = /\.(docx|pptx|xlsx|odt|odp|ods|doc|ppt|xls)$/i;
const OFFICE_CONTENT_EXT_RE = /\.(docx|pptx|xlsx|odt|odp|ods|doc|ppt|xls|docm|dotx|dotm|xlsm|xltx|xltm|xlsb|pptm|potx|potm|ppsx|ppsm|pps|ott|ots|otp|rtf|wps|et|dps)$/i;

/** Whether `path` is an Office document format that benefits from Office prewarming or preview warmup. */
export function isOfficeDocumentPath(path: string): boolean {
  return OFFICE_CONTENT_EXT_RE.test(path);
}

const ACTIVE_EDITORS_GLOBAL_KEY = Symbol.for("openprogram.office.activeEditors");

function identityKeyOf(identity: DocumentIdentity): string {
  return identity.kind === "project"
    ? `project:${identity.projectId}:${identity.path}`
    : `attachment:${identity.sessionId}:${identity.path}`;
}

function parkKeyOf(identityKey: string, versionToken: string, readonly: boolean): string {
  return `${identityKey}\0${versionToken}\0${readonly ? "ro" : "rw"}`;
}

function controllerVersionToken(controller: DocumentController | null | undefined, explicit?: string): string {
  if (explicit) return explicit;
  const snapshot = controller?.getState?.()?.snapshot;
  return snapshot?.revision || snapshot?.diskVersion || "";
}

type MoveBeforeCapable = HTMLElement & { moveBefore?: (node: Node, child: Node | null) => void };

function supportsMoveBefore(): boolean {
  return typeof HTMLElement !== "undefined" && typeof (HTMLElement.prototype as MoveBeforeCapable).moveBefore === "function";
}

function moveBeforeNode(parent: HTMLElement, node: Node, child: Node | null = null): void {
  (parent as MoveBeforeCapable).moveBefore!(node, child);
}

function isLiveIframe(node: Element | null | undefined): node is HTMLIFrameElement {
  return Boolean(node && node.tagName === "IFRAME" && node.isConnected);
}

// ---------------------------------------------------------------------------
// Active mounted Office editor registry (O1/O2 integration bridge)
// ---------------------------------------------------------------------------

const activeOfficeEditors = new Map<string, ActiveOfficeEditorHandle>();
const activeEditorListeners = new Set<() => void>();

function notifyActiveEditors(): void {
  for (const listener of activeEditorListeners) {
    try { listener(); } catch { /* ignore subscriber errors */ }
  }
}

export function getActiveOfficeEditor(identityKey: string): ActiveOfficeEditorHandle | null {
  return activeOfficeEditors.get(identityKey) ?? null;
}

export function listActiveOfficeEditors(): ActiveOfficeEditorHandle[] {
  return [...activeOfficeEditors.values()];
}

export function subscribeActiveOfficeEditors(listener: () => void): () => void {
  activeEditorListeners.add(listener);
  return () => { activeEditorListeners.delete(listener); };
}

(globalThis as Record<symbol, unknown>)[ACTIVE_EDITORS_GLOBAL_KEY] = {
  get: getActiveOfficeEditor,
  list: listActiveOfficeEditors,
  subscribe: subscribeActiveOfficeEditors,
};

// ---------------------------------------------------------------------------
// Hidden DOM parking root & warm pools (standby host + closed-editor reuse)
// ---------------------------------------------------------------------------

let parkingRoot: HTMLDivElement | null = null;
let pageHideInstalled = false;

function getParkingRoot(): HTMLDivElement | null {
  if (typeof document === "undefined" || !document.body) return null;
  if (parkingRoot && parkingRoot.isConnected) return parkingRoot;
  const root = document.createElement("div");
  root.setAttribute("data-office-warm-pool", "true");
  root.setAttribute("aria-hidden", "true");
  Object.assign(root.style, {
    position: "fixed",
    top: "0",
    left: "0",
    width: "960px",
    height: "640px",
    overflow: "hidden",
    visibility: "hidden",
    pointerEvents: "none",
    zIndex: "-1",
    contain: "strict",
  });
  document.body.appendChild(root);
  parkingRoot = root;
  if (!pageHideInstalled && typeof window !== "undefined") {
    pageHideInstalled = true;
    window.addEventListener("pagehide", () => { clearAllWarmPools(); });
  }
  return root;
}

function createParkingSlot(): HTMLDivElement | null {
  const root = getParkingRoot();
  if (!root) return null;
  const slot = document.createElement("div");
  Object.assign(slot.style, { width: "100%", height: "100%" });
  root.appendChild(slot);
  return slot;
}

interface StandbyHostEntry {
  mount: OfficeMount;
  slot: HTMLDivElement;
  options: Record<string, unknown>;
  moduleUrl: string;
  packageVersion: string;
  hostBuildId: string;
  assetManifestDigest: string;
  destroyed: boolean;
}

let standbyHost: StandbyHostEntry | null = null;
let standbyPrewarmTimer: ReturnType<typeof setTimeout> | null = null;
let standbyPrewarmIdle: number | null = null;

function cancelStandbyPrewarmSchedule(): void {
  if (standbyPrewarmTimer !== null) {
    clearTimeout(standbyPrewarmTimer);
    standbyPrewarmTimer = null;
  }
  if (standbyPrewarmIdle !== null && typeof cancelIdleCallback === "function") {
    cancelIdleCallback(standbyPrewarmIdle);
    standbyPrewarmIdle = null;
  }
}

function discardStandbyHost(): void {
  cancelStandbyPrewarmSchedule();
  const entry = standbyHost;
  if (!entry) return;
  standbyHost = null;
  entry.destroyed = true;
  void Promise.resolve(entry.mount.destroy()).catch(() => undefined).finally(() => {
    entry.slot.remove();
  });
}

/** Pre-mount one lightweight `office-host.html` iframe in `waiting-for-activation`
 *  (zero WASM / `sdk-all.js` RAM) so the next newly opened Office file skips host
 *  loading, runtime-manifest hashing, and MessageChannel setup. */
export async function prewarmOfficeHost(availability: HostAvailability): Promise<boolean> {
  if (!supportsMoveBefore()) return false;
  if (!availability.available || !availability.hostUrl || !availability.moduleUrl) return false;
  if (typeof document !== "undefined" && document.visibilityState === "hidden") return false;
  if (standbyHost && !standbyHost.destroyed) {
    const phase = standbyHost.mount.getState?.()?.phase;
    if (phase !== "error" && phase !== "destroyed") return true;
    discardStandbyHost();
  }
  const slot = createParkingSlot();
  if (!slot) return false;
  try {
    const api = await loadApi(availability.moduleUrl);
    if (standbyHost && !standbyHost.destroyed) {
      slot.remove();
      return true;
    }
    const entryRef: { current: StandbyHostEntry | null } = { current: null };
    const mutableOptions: Record<string, unknown> = {
      hostUrl: availability.hostUrl,
      expectedHostIdentity: {
        packageVersion: availability.packageVersion ?? "",
        hostBuildId: availability.hostBuildId ?? "",
        assetManifestDigest: availability.assetManifestDigest ?? "",
      },
      emptyType: "docx",
      fileName: "standby.docx",
      mode: "edit",
      readonly: false,
      canReturnToPreview: false,
      saveBehavior: "callback",
      onSave: async () => true,
      onError: () => {
        if (entryRef.current && standbyHost === entryRef.current) discardStandbyHost();
      },
    };
    const mount = api.mountOfficeEditor(slot, mutableOptions);
    const iframe = slot.querySelector(":scope > iframe");
    if (!isLiveIframe(iframe)) {
      void Promise.resolve(mount.destroy()).catch(() => undefined);
      slot.remove();
      return false;
    }
    const entry: StandbyHostEntry = {
      mount,
      slot,
      options: mutableOptions,
      moduleUrl: availability.moduleUrl,
      packageVersion: availability.packageVersion ?? "",
      hostBuildId: availability.hostBuildId ?? "",
      assetManifestDigest: availability.assetManifestDigest ?? "",
      destroyed: false,
    };
    entryRef.current = entry;
    standbyHost = entry;
    return true;
  } catch {
    slot.remove();
    return false;
  }
}

/** Schedule a single idle standby host prewarm after a real editor finishes booting. */
export function scheduleOfficeHostPrewarm(availability: HostAvailability, delayMs = STANDBY_PREWARM_DELAY_MS): void {
  if (!supportsMoveBefore() || !availability.available || !availability.hostUrl || !availability.moduleUrl) return;
  if (standbyHost && !standbyHost.destroyed) return;
  cancelStandbyPrewarmSchedule();
  const launch = () => {
    standbyPrewarmTimer = null;
    standbyPrewarmIdle = null;
    void prewarmOfficeHost(availability);
  };
  standbyPrewarmTimer = setTimeout(() => {
    standbyPrewarmTimer = null;
    if (typeof requestIdleCallback === "function") {
      standbyPrewarmIdle = requestIdleCallback(() => launch(), { timeout: 2000 });
    } else {
      launch();
    }
  }, delayMs);
}

function claimStandbyHost(
  targetContainer: HTMLElement,
  realOptions: Record<string, unknown>,
  identityMeta: { moduleUrl: string; packageVersion: string; hostBuildId: string; assetManifestDigest: string },
): OfficeMount | null {
  if (!supportsMoveBefore()) return null;
  const entry = standbyHost;
  if (!entry || entry.destroyed) return null;
  const phase = entry.mount.getState?.()?.phase;
  const identityMatches = entry.moduleUrl === identityMeta.moduleUrl
    && entry.packageVersion === identityMeta.packageVersion
    && entry.hostBuildId === identityMeta.hostBuildId
    && entry.assetManifestDigest === identityMeta.assetManifestDigest;
  const iframe = entry.slot.querySelector(":scope > iframe");
  if (!identityMatches || phase === "error" || phase === "destroyed" || !isLiveIframe(iframe)) {
    discardStandbyHost();
    return null;
  }
  standbyHost = null;
  entry.destroyed = true;
  try {
    targetContainer.replaceChildren();
    targetContainer.classList.add("office-editor-host");
    targetContainer.style.width ||= "100%";
    targetContainer.style.height ||= "100%";
    targetContainer.style.minWidth ||= "0";
    targetContainer.style.minHeight ||= "0";
    moveBeforeNode(targetContainer, iframe, null);
    if (typeof realOptions.fileName === "string") iframe.title = realOptions.fileName;
    entry.slot.remove();
    delete entry.options.emptyType;
    delete entry.options.plugins;
    delete entry.options.onPluginReady;
    Object.assign(entry.options, realOptions);
    return entry.mount;
  } catch {
    void Promise.resolve(entry.mount.destroy()).catch(() => undefined);
    entry.slot.remove();
    return null;
  }
}

interface LiveEditorBinding {
  container: HTMLElement;
  controller: DocumentController | null;
  generation: number;
  onError?: (error: Error) => void;
  onReadonlyChange?: (readonly: boolean) => void;
  isVisible: () => boolean;
  detach: (() => void) | null;
  active: boolean;
}

interface ParkedOfficeEntry {
  key: string;
  identityKey: string;
  versionToken: string;
  readonly: boolean;
  iframe: HTMLIFrameElement;
  slot: HTMLDivElement;
  editor: OfficeEditorInstance;
  bound: OfficeEditorInstance;
  liveBinding: LiveEditorBinding;
  registerActive: () => void;
  rearmFidelityIfNeeded: (defer: boolean, delayMs?: number) => void;
  realDestroy: () => Promise<void>;
  timer: ReturnType<typeof setTimeout>;
}

const parkedOfficePool = new Map<string, ParkedOfficeEntry>();

function destroyParkedEntry(entry: ParkedOfficeEntry): void {
  clearTimeout(entry.timer);
  if (parkedOfficePool.get(entry.key) === entry) parkedOfficePool.delete(entry.key);
  void entry.realDestroy().catch(() => undefined).finally(() => {
    entry.slot.remove();
  });
}

/** Evict parked closed editors (all, or for one document identity). */
export function evictParkedOfficeEditors(identityKey?: string): void {
  for (const entry of [...parkedOfficePool.values()]) {
    if (!identityKey || entry.identityKey === identityKey) destroyParkedEntry(entry);
  }
}

/** Whether a live parked ONLYOFFICE iframe is ready for instant re-claim for this exact file revision. */
export function hasParkedOfficeEditor(identity: DocumentIdentity | null | undefined, versionToken: string | undefined, readonly: boolean): boolean {
  if (!identity || !versionToken || !supportsMoveBefore()) return false;
  const key = parkKeyOf(identityKeyOf(identity), versionToken, readonly);
  const entry = parkedOfficePool.get(key);
  if (!entry) return false;
  if (entry.editor.getState().destroyed || !entry.iframe.isConnected || entry.editor.getState().status !== "ready") {
    destroyParkedEntry(entry);
    return false;
  }
  return true;
}

/** Whether any live ready parked ONLYOFFICE iframe currently exists for this document identity and mode
 *  (revision is still validated by `tryReclaimParkedOfficeEditor` once disk metadata loads). */
export function hasParkedOfficeEditorForIdentity(identity: DocumentIdentity | null | undefined, readonly: boolean): boolean {
  if (!identity || !supportsMoveBefore()) return false;
  const idKey = identityKeyOf(identity);
  for (const entry of [...parkedOfficePool.values()]) {
    if (entry.identityKey !== idKey || entry.readonly !== readonly) continue;
    if (entry.editor.getState().destroyed || !entry.iframe.isConnected || entry.editor.getState().status !== "ready") {
      destroyParkedEntry(entry);
      continue;
    }
    return true;
  }
  return false;
}

export interface ReclaimParkedOfficeOptions {
  container: HTMLElement;
  controller: DocumentController;
  readonly?: boolean;
  earlier?: boolean;
  exportOnly?: boolean;
  allowWarmPark?: boolean;
  revision?: string;
  generation?: number;
  isVisible?: () => boolean;
  deferFidelityCheck?: boolean;
  fidelityProbeDelayMs?: number;
  onError?: (error: Error) => void;
  onReadonlyChange?: (readonly: boolean) => void;
}

/** Attempt to re-claim an exact-revision live parked ONLYOFFICE iframe without
 *  performing any network roundtrip; returns null if unavailable or invalidated. */
export function tryReclaimParkedOfficeEditor(options: ReclaimParkedOfficeOptions): OfficeEditorInstance | null {
  const identity = options.controller.identity;
  const identityKey = identity ? identityKeyOf(identity) : null;
  if (!identityKey || options.exportOnly || options.earlier) return null;
  const versionToken = controllerVersionToken(options.controller, options.revision);
  // Evict any parked entry for this file whose disk revision changed so stale bytes never linger.
  for (const candidate of [...parkedOfficePool.values()]) {
    if (candidate.identityKey === identityKey && candidate.versionToken !== versionToken) {
      destroyParkedEntry(candidate);
    }
  }
  if (!options.allowWarmPark || !versionToken || !supportsMoveBefore()) return null;
  const key = parkKeyOf(identityKey, versionToken, Boolean(options.readonly));
  const parked = parkedOfficePool.get(key);
  if (!parked) return null;
  clearTimeout(parked.timer);
  parkedOfficePool.delete(key);
  if (parked.editor.getState().destroyed || !parked.iframe.isConnected || parked.editor.getState().status !== "ready") {
    destroyParkedEntry(parked);
    return null;
  }
  const generation = options.generation ?? options.controller.getState().editorRevision;
  try {
    options.container.replaceChildren();
    options.container.classList.add("office-editor-host");
    options.container.style.width ||= "100%";
    options.container.style.height ||= "100%";
    options.container.style.minWidth ||= "0";
    options.container.style.minHeight ||= "0";
    moveBeforeNode(options.container, parked.iframe, null);
    parked.iframe.removeAttribute("aria-hidden");
    parked.slot.remove();
    parked.liveBinding.container = options.container;
    parked.liveBinding.controller = options.controller;
    parked.liveBinding.generation = generation;
    parked.liveBinding.onError = options.onError;
    parked.liveBinding.onReadonlyChange = options.onReadonlyChange;
    parked.liveBinding.isVisible = options.isVisible ?? (() => true);
    parked.liveBinding.active = true;
    if (!options.readonly) {
      parked.liveBinding.detach = options.controller.attachRichEditor(parked.bound, generation);
    } else {
      parked.liveBinding.detach = null;
    }
    parked.registerActive();
    options.onReadonlyChange?.(parked.editor.getState().readonly);
    parked.rearmFidelityIfNeeded(Boolean(options.deferFidelityCheck), options.fidelityProbeDelayMs);
    return parked.bound;
  } catch {
    destroyParkedEntry(parked);
    return null;
  }
}

function isReadOnlyPluginPayload(payload: unknown): boolean {
  if (!payload || typeof payload !== "object") return false;
  const record = payload as Record<string, unknown>;
  const op = record.command ?? record.action ?? record.op ?? record.type;
  if (typeof op === "string") {
    return op === "read" || op === "read_selection" || op === "inspect" || op === "get_state" || op === "checkpoint";
  }
  return Boolean(record.checkpoint === true || ("editor" in record && Object.keys(record).every((k) => k === "editor" || k === "editable" || k === "checkpoint")));
}

function clearAllWarmPools(): void {
  discardStandbyHost();
  evictParkedOfficeEditors();
}

// ---------------------------------------------------------------------------
// Host availability prefetch & immutable module cache
// ---------------------------------------------------------------------------

const apiCache = new Map<string, Promise<OfficeApi>>();
const preconnectedOrigins = new Set<string>();
const previewWarmCache = new Map<string, number>();
let idlePrewarmStarted = false;
let officeOpenStarted = false;
let prefetchedHost: {
  sessionId: string;
  createdAt: number;
  promise: Promise<HostAvailability>;
  consumed: boolean;
  opportunistic: boolean;
  resolved?: HostAvailability;
} | null = null;

function withRequestedSession(value: HostAvailability, cachedSessionId: string, requestedSessionId: string): HostAvailability {
  if (!value.hostUrl || cachedSessionId === requestedSessionId || !value.hostUrl.includes(cachedSessionId)) return value;
  return { ...value, hostUrl: value.hostUrl.replace(cachedSessionId, requestedSessionId) };
}

function isHealthyCachedHost(entry: NonNullable<typeof prefetchedHost>, now = Date.now()): boolean {
  return entry.resolved?.available === true
    && Boolean(entry.resolved.hostUrl)
    && now - entry.createdAt < WARM_HOST_CACHE_TTL_MS;
}

/** Synchronously inspect a warm, healthy Office host availability result without triggering network I/O.
 *  Returns null when uncached, expired, disabled, or installable. */
export function peekCachedOfficeHostAvailability(): HostAvailability | null {
  if (!prefetchedHost || !isHealthyCachedHost(prefetchedHost)) return null;
  return prefetchedHost.resolved ?? null;
}

function preconnectOfficeOrigin(hostUrl: string): void {
  if (typeof document === "undefined" || !document.head) return;
  try {
    const origin = new URL(hostUrl, window.location?.href ?? "http://localhost").origin;
    if (!origin || origin === "null" || preconnectedOrigins.has(origin)) return;
    preconnectedOrigins.add(origin);
    const link = document.createElement("link");
    link.rel = "preconnect";
    link.href = origin;
    document.head.appendChild(link);
  } catch {
    // Ignore invalid URLs in non-browser test environments.
  }
}

async function fetchOfficeHostAvailability(sessionId: string, fetcher: typeof fetch, signal?: AbortSignal): Promise<HostAvailability> {
  const response = await fetcher(`/api/documents/office-host?session_id=${encodeURIComponent(sessionId)}`, { signal });
  if (!response.ok) throw new Error(`Office resources are unavailable (${response.status}).`);
  const value = await response.json() as HostAvailability;
  if (value.reason === OFFICE_EDITOR_DISABLED) return value;
  if ((!value.available || !value.hostUrl) && !value.installable) throw new Error(value.reason ?? "Office editing is unavailable.");
  return value;
}

function raceSignal<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return promise;
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(signal.reason);
    signal.addEventListener("abort", onAbort, { once: true });
    promise.then(
      (value) => { signal.removeEventListener("abort", onAbort); resolve(value); },
      (error) => { signal.removeEventListener("abort", onAbort); reject(error); },
    );
  });
}

/** Clear cached host availability, preview warm markers, and warm pools so the next check hits the Worker fresh. */
export function invalidateOfficeHostCache(): void {
  prefetchedHost = null;
  previewWarmCache.clear();
  idlePrewarmStarted = false;
  officeOpenStarted = false;
  clearAllWarmPools();
}

function startHostPrefetch(fetcher: typeof fetch, opportunistic: boolean): Promise<HostAvailability> | null {
  if (typeof fetcher !== "function") return null;
  const now = Date.now();
  if (fetcher === fetch && prefetchedHost) {
    if (isHealthyCachedHost(prefetchedHost, now)) return prefetchedHost.promise;
    if (!prefetchedHost.consumed && now - prefetchedHost.createdAt < OFFICE_PREFETCH_TTL_MS) {
      return prefetchedHost.promise;
    }
  }
  const sessionId = crypto.randomUUID().replace(/-/g, "").slice(0, 20);
  const promise = fetchOfficeHostAvailability(sessionId, fetcher);
  const entry: NonNullable<typeof prefetchedHost> = {
    sessionId,
    createdAt: now,
    promise,
    consumed: false,
    opportunistic,
  };
  if (fetcher === fetch) prefetchedHost = entry;
  void promise.then((value) => {
    entry.resolved = value;
    if (value.available && value.moduleUrl) void loadApi(value.moduleUrl).catch(() => undefined);
    if (value.available && value.hostUrl) preconnectOfficeOrigin(value.hostUrl);
    if (opportunistic && !value.available && prefetchedHost === entry) {
      prefetchedHost = null;
      if (value.reason === OFFICE_EDITOR_DISABLED) discardStandbyHost();
    }
  }, () => {
    if (opportunistic && prefetchedHost === entry) prefetchedHost = null;
  });
  return promise;
}

/** Start host availability + immutable parent module loading in parallel with
 *  document byte fetches so opening an Office tab avoids sequential hops. */
export function prefetchOfficeHost(fetcher: typeof fetch = fetch): Promise<HostAvailability> | null {
  return startHostPrefetch(fetcher, false);
}

/** Opportunistically pre-warm ONLYOFFICE host availability, immutable parent module,
 *  and one lightweight `waiting-for-activation` standby iframe during idle time so
 *  the very first cold Office document skips host boot, manifest hashing, and
 *  MessageChannel setup completely. Safe no-op when hidden, disabled, or installable. */
function isDocumentHidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

export async function prewarmOfficeRuntimeOnIdle(fetcher: typeof fetch = fetch): Promise<boolean> {
  if (idlePrewarmStarted || officeOpenStarted) return false;
  if (typeof window === "undefined" || typeof document === "undefined") return false;
  if (isDocumentHidden()) return false;
  if (window.location?.pathname?.startsWith("/applications")) return false;
  idlePrewarmStarted = true;
  const pending = startHostPrefetch(fetcher, true);
  if (!pending) return false;
  try {
    const value = await pending;
    if (!value.available || !value.hostUrl || !value.moduleUrl) return false;
    if (isDocumentHidden() || officeOpenStarted) return false;
    return await prewarmOfficeHost(value);
  } catch {
    return false;
  }
}

function officePreviewUrlForIdentity(identity: DocumentIdentity): string {
  const query = identity.kind === "project"
    ? new URLSearchParams({ project_id: identity.projectId, path: identity.path })
    : new URLSearchParams({ path: identity.path, ...(identity.sessionId ? { session_id: identity.sessionId } : {}) });
  return `/api/documents/office-preview?${query}`;
}

/** Fire a deduplicated, read-only request to warm the Worker's extracted preview LRU
 *  cache for `identity` so `<OfficeContent>` renders on the very first frame. */
export function prefetchOfficePreview(identity: DocumentIdentity, fetcher: typeof fetch = fetch): void {
  if (typeof fetcher !== "function") return;
  const url = officePreviewUrlForIdentity(identity);
  const now = Date.now();
  const prev = previewWarmCache.get(url);
  if (prev !== undefined && now - prev < OFFICE_PREVIEW_WARM_TTL_MS) return;
  previewWarmCache.set(url, now);
  if (previewWarmCache.size > MAX_PREVIEW_WARM_ENTRIES) {
    const oldest = previewWarmCache.keys().next().value;
    if (oldest !== undefined) previewWarmCache.delete(oldest);
  }
  try {
    const request = fetcher(url, { priority: "low" } as RequestInit);
    void Promise.resolve(request).catch(() => {
      if (previewWarmCache.get(url) === now) previewWarmCache.delete(url);
    });
  } catch {
    if (previewWarmCache.get(url) === now) previewWarmCache.delete(url);
  }
}

/** Triggered on pointerover / pointerdown over an Office file entry in the file tree,
 *  explorer, or chat links: warms availability + immutable module + standby host, and
 *  (on pointerdown) primes the Worker's preview LRU before `click` even fires. */
export function prefetchOfficeDocumentIntent(options: {
  path: string;
  projectId?: string | null;
  sessionId?: string | null;
  warmPreview?: boolean;
  fetcher?: typeof fetch;
}): void {
  if (!isOfficeDocumentPath(options.path)) return;
  const fetcher = options.fetcher ?? fetch;
  if (OFFICE_EDITOR_EXT_RE.test(options.path)) {
    const pending = startHostPrefetch(fetcher, true);
    if (pending && (!standbyHost || standbyHost.destroyed)) {
      void pending.then((value) => {
        if (value.available && value.hostUrl && value.moduleUrl && (!standbyHost || standbyHost.destroyed)) {
          void prewarmOfficeHost(value);
        }
      }, () => undefined);
    }
  }
  if (options.warmPreview) {
    if (options.projectId) {
      prefetchOfficePreview({ kind: "project", projectId: options.projectId, path: options.path }, fetcher);
    } else if (options.sessionId) {
      prefetchOfficePreview({ kind: "attachment", sessionId: options.sessionId, path: options.path, readOnly: true }, fetcher);
    }
  }
}

export async function officeHostAvailability(sessionId: string, fetcher: typeof fetch = fetch, signal?: AbortSignal): Promise<HostAvailability> {
  if (fetcher === fetch) officeOpenStarted = true;
  if (fetcher === fetch && prefetchedHost) {
    const entry = prefetchedHost;
    const now = Date.now();
    const age = now - entry.createdAt;
    const usable = !entry.consumed
      ? age < OFFICE_PREFETCH_TTL_MS
      : isHealthyCachedHost(entry, now);
    if (usable) {
      entry.consumed = true;
      try {
        const value = await raceSignal(entry.promise, signal);
        const healthy = value.available === true && Boolean(value.hostUrl);
        if (healthy) entry.resolved = value;
        else if (prefetchedHost === entry) prefetchedHost = null;
        return healthy ? withRequestedSession(value, entry.sessionId, sessionId) : value;
      } catch (error) {
        if (prefetchedHost === entry) prefetchedHost = null;
        throw error;
      }
    }
    if (prefetchedHost === entry) prefetchedHost = null;
  }
  const value = await fetchOfficeHostAvailability(sessionId, fetcher, signal);
  if (fetcher === fetch && value.available && value.hostUrl) {
    prefetchedHost = {
      sessionId,
      createdAt: Date.now(),
      promise: Promise.resolve(value),
      consumed: true,
      opportunistic: false,
      resolved: value,
    };
    if (value.moduleUrl) void loadApi(value.moduleUrl).catch(() => undefined);
    preconnectOfficeOrigin(value.hostUrl);
  }
  return value;
}

function loadApi(url: string): Promise<OfficeApi> {
  if (!/^\/api\/documents\/office-module\/[a-f0-9]{64}\.js$/.test(url))
    return Promise.reject(new Error("The Office module identity is invalid."));
  const cached = apiCache.get(url);
  if (cached) return cached;
  const pending = (import(/* webpackIgnore: true */ url) as Promise<OfficeApi>).catch((error) => {
    if (apiCache.get(url) === pending) apiCache.delete(url);
    throw error;
  });
  apiCache.set(url, pending);
  return pending;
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
  /** Whether `bytes` represent an earlier history/disk preview rather than the live document. */
  earlier?: boolean;
  /** Allow clean unmodified editors to park in the short-TTL close-and-reopen pool. */
  allowWarmPark?: boolean;
  /** Explicit document revision/version token used to validate warm parked reuse. */
  revision?: string;
  /** Whether the enclosing file pane is currently visible. */
  isVisible?: () => boolean;
  generation?: number;
  /** Defer the export-based slide/sheet completeness check until after the
   *  editor is visible (still gating any save before completeness passes). */
  deferFidelityCheck?: boolean;
  /** Optional delay before running the deferred background fidelity probe. */
  fidelityProbeDelayMs?: number;
  /** Lets `readSelection` tell what is selected. */
  selection?: SelectionPlugin;
  signal?: AbortSignal;
  onError?: (error: Error) => void;
  onReadonlyChange?: (readonly: boolean) => void;
}

export async function createBoundOfficeEditor(options: OfficeEditorOptions): Promise<OfficeEditorInstance> {
  officeOpenStarted = true;
  if (options.bytes.size > 64 * 1024 * 1024) throw new Error("Office preview supports files up to 64 MiB. Download the file to open it locally.");
  options.signal?.throwIfAborted();
  const generation = options.generation ?? options.controller.getState().editorRevision;
  const identity = options.controller.identity;
  const identityKey = identity ? identityKeyOf(identity) : null;
  const versionToken = controllerVersionToken(options.controller, options.revision);

  // 1. Check the warm parked close-and-reopen pool first (instant ~0-5ms re-claim!).
  const reclaimed = tryReclaimParkedOfficeEditor(options);
  if (reclaimed) return reclaimed;

  const api = await loadApi(options.moduleUrl);
  options.signal?.throwIfAborted();
  let readyResolve!: () => void;
  let readyReject!: (error: Error) => void;
  const ready = new Promise<void>((resolve, reject) => { readyResolve = resolve; readyReject = reject; });
  void ready.catch(() => undefined);
  // While the engine's reading of the file is being checked, its export is
  // compared, never kept, and its dirty notices are its own.
  let probing = false;
  let destroyed = false;
  let userDirty = false;
  let hasEverBeenEdited = false;
  let sawDirtyDuringProbe = false;
  const checkable = !options.readonly && !options.exportOnly && fidelityCheckable(options.fileName);
  let fidelityState: "unchecked" | "checking" | "ok" | "failed" = checkable ? "unchecked" : "ok";
  let fidelityError: IncompleteReadError | null = null;
  let fidelityPromise: Promise<void> | null = null;
  let fidelityTimer: ReturnType<typeof setTimeout> | null = null;
  let fidelityIdle: number | null = null;
  const clearFidelitySchedule = () => {
    if (fidelityTimer !== null) {
      clearTimeout(fidelityTimer);
      fidelityTimer = null;
    }
    if (fidelityIdle !== null && typeof cancelIdleCallback === "function") {
      cancelIdleCallback(fidelityIdle);
      fidelityIdle = null;
    }
  };
  const liveBinding: LiveEditorBinding = {
    container: options.container,
    controller: options.controller,
    generation,
    onError: options.onError,
    onReadonlyChange: options.onReadonlyChange,
    isVisible: options.isVisible ?? (() => true),
    detach: null,
    active: true,
  };
  let boundRef: OfficeEditorInstance | null = null;
  let activeHandle: ActiveOfficeEditorHandle | null = null;
  const unregisterActive = () => {
    if (identityKey && activeHandle && activeOfficeEditors.get(identityKey) === activeHandle) {
      activeOfficeEditors.delete(identityKey);
      notifyActiveEditors();
    }
  };
  const failDeferredFidelity = (missing: IncompleteRead) => {
    if (fidelityState === "failed") return fidelityError!;
    fidelityState = "failed";
    fidelityError = new IncompleteReadError(missing, options.fileName);
    clearFidelitySchedule();
    destroyed = true;
    unregisterActive();
    const instance = boundRef;
    void Promise.resolve(instance?.destroyNow ? instance.destroyNow() : instance ? instance.destroy() : destroy()).catch(() => undefined);
    liveBinding.onError?.(fidelityError);
    return fidelityError;
  };
  const { selection } = options;
  let pluginReady!: (ready: true) => void;
  const pluginStarted = new Promise<true>((resolve) => { pluginReady = resolve; });
  // The host reports a failed call of the plugin a second time, as an error of the editor. The caller has it already,
  // so what comes meanwhile waits until the call has ended, and only other errors are passed on.
  let reading = 0, held: Error[] = [];
  const readingEnded = (failure?: unknown) => {
    held = held.filter((error) => error.message !== (failure as Error | undefined)?.message);
    if (--reading) return;
    for (const error of held.splice(0)) liveBinding.onError?.(error);
  };
  const mountOptions: Record<string, unknown> = {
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
      if (options.exportOnly || probing || !liveBinding.active || !liveBinding.controller) return true;
      if (fidelityState === "checking" && fidelityPromise) await fidelityPromise;
      if (fidelityState === "failed") throw fidelityError ?? new Error("Incomplete read.");
      if (fidelityState === "unchecked") {
        clearFidelitySchedule();
        const missing = await incompleteRead(options.bytes, file, options.fileName);
        if (missing) throw failDeferredFidelity(missing);
        fidelityState = "ok";
      }
      hasEverBeenEdited = true;
      await liveBinding.controller.stageRichExport(file, liveBinding.generation);
      return true;
    },
    onDirtyChange: (dirty: boolean, instance: OfficeEditorInstance) => {
      if (options.exportOnly || !liveBinding.active || !liveBinding.controller) return;
      if (probing) {
        if (dirty) {
          sawDirtyDuringProbe = true;
          hasEverBeenEdited = true;
        }
        return;
      }
      if (dirty) {
        userDirty = true;
        hasEverBeenEdited = true;
        clearFidelitySchedule();
      }
      liveBinding.controller.markRichEditorDirty(dirty, instance);
    },
    ...(selection ? {
      plugins: { configUrls: [selection.configUrl], autostart: [selection.plugin] },
      onPluginReady: (plugin: string) => { if (plugin === selection.plugin) pluginReady(true); },
    } : {}),
    onReady: () => readyResolve(),
    onStateChange: (state: { readonly: boolean }) => {
      if (!liveBinding.active) return;
      liveBinding.onReadonlyChange?.(state.readonly);
      if (activeHandle && identityKey && activeOfficeEditors.get(identityKey) === activeHandle) {
        notifyActiveEditors();
      }
    },
    onError: (error: Error) => {
      readyReject(error);
      if (!liveBinding.active) return;
      if (reading) held.push(error);
      else liveBinding.onError?.(error);
    },
  };
  const mount = (!options.exportOnly ? claimStandbyHost(options.container, mountOptions, {
    moduleUrl: options.moduleUrl,
    packageVersion: options.packageVersion ?? "",
    hostBuildId: options.hostBuildId ?? "",
    assetManifestDigest: options.assetManifestDigest ?? "",
  }) : null) ?? api.mountOfficeEditor(options.container, mountOptions);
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
  const rawSave = typeof editor.save === "function" ? editor.save.bind(editor) : undefined;
  const invokeSelectionPlugin = async (payload: unknown, timeoutMs = PLUGIN_ANSWER): Promise<unknown> => {
    if (!selection || !editor.invokePlugin || !await within(pluginStarted, PLUGIN_START)) return null;
    reading++;
    const asked = editor.invokePlugin(selection.plugin, payload);
    void asked.then(() => readingEnded(), readingEnded);
    return await within(asked, timeoutMs);
  };
  const bound: OfficeEditorInstance = Object.assign(editor, {
    setInputEnabled(enabled: boolean) {
      liveBinding.container.toggleAttribute("inert", !enabled);
      liveBinding.container.setAttribute("aria-disabled", String(!enabled));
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
  boundRef = bound;
  const needsFidelityProbe = checkable && editor.getState().readonly === false;
  if (!needsFidelityProbe) {
    fidelityState = "ok";
  } else if (!options.deferFidelityCheck) {
    let missing: IncompleteRead | null = null;
    probing = true;
    fidelityState = "checking";
    try {
      const exported = await bound.save(undefined, { commitPendingInput: false });
      missing = await incompleteRead(options.bytes, exported, options.fileName);
    } catch (error) {
      // An engine that cannot export at all cannot overwrite anything either.
      if (options.signal?.aborted) { await bound.destroy(); throw error; }
    } finally { probing = false; }
    if (missing) {
      fidelityState = "failed";
      fidelityError = new IncompleteReadError(missing, options.fileName);
      await bound.destroy();
      throw fidelityError;
    }
    fidelityState = "ok";
  }

  let scheduleDeferredProbe: ((explicitDelayMs?: number) => void) | null = null;
  if (needsFidelityProbe && rawSave) {
    const runDeferredProbe = () => {
      fidelityTimer = null;
      fidelityIdle = null;
      if (destroyed || !liveBinding.active || userDirty || fidelityState !== "unchecked" || editor.getState().readonly !== false) return;
      if (!liveBinding.isVisible()) return;
      fidelityState = "checking";
      probing = true;
      sawDirtyDuringProbe = false;
      fidelityPromise = (async () => {
        let missing: IncompleteRead | null = null;
        try {
          const exported = await rawSave(undefined, { commitPendingInput: false });
          if (destroyed) return;
          missing = await incompleteRead(options.bytes, exported, options.fileName);
        } catch {
          // An engine that cannot export at all cannot overwrite anything either.
        } finally {
          probing = false;
          fidelityPromise = null;
        }
        if (destroyed) return;
        if (missing) {
          failDeferredFidelity(missing);
          return;
        }
        fidelityState = "ok";
        if (sawDirtyDuringProbe && liveBinding.active && liveBinding.controller) {
          sawDirtyDuringProbe = false;
          liveBinding.controller.markRichEditorDirty(true, bound);
        }
      })();
    };
    scheduleDeferredProbe = (explicitDelayMs?: number) => {
      clearFidelitySchedule();
      if (destroyed || !liveBinding.active || userDirty || fidelityState !== "unchecked" || !liveBinding.isVisible()) return;
      const delay = explicitDelayMs ?? options.fidelityProbeDelayMs ?? DEFAULT_DEFERRED_FIDELITY_DELAY_MS;
      const useIdle = explicitDelayMs === undefined && options.fidelityProbeDelayMs === undefined && typeof requestIdleCallback === "function";
      fidelityTimer = setTimeout(() => {
        fidelityTimer = null;
        if (destroyed || !liveBinding.active || userDirty || fidelityState !== "unchecked" || !liveBinding.isVisible()) return;
        if (useIdle) {
          fidelityIdle = requestIdleCallback(() => runDeferredProbe(), { timeout: 2000 });
        } else {
          runDeferredProbe();
        }
      }, delay);
    };
  }

  bound.setPaneVisible = (visible: boolean) => {
    liveBinding.isVisible = () => visible;
    if (!visible) {
      clearFidelitySchedule();
    } else if (options.deferFidelityCheck && scheduleDeferredProbe && fidelityState === "unchecked" && !userDirty) {
      scheduleDeferredProbe();
    }
  };

  const kind = editorKind(options.fileName);
  const registerActive = () => {
    if (!identity || !identityKey || options.exportOnly || options.earlier) return;
    activeHandle ??= {
      identity,
      identityKey,
      fileName: options.fileName,
      kind,
      pluginGuid: selection?.plugin ?? null,
      isEditable: () => liveBinding.active && !destroyed && editor.getState().readonly === false,
      invokePlugin: async (payload: unknown, timeoutMs = PLUGIN_ANSWER) => {
        if (!liveBinding.active || destroyed) throw new Error("Office editor is no longer active.");
        if (!isReadOnlyPluginPayload(payload)) {
          hasEverBeenEdited = true;
          clearFidelitySchedule();
        }
        const answer = await invokeSelectionPlugin(payload, timeoutMs);
        if (answer === null) throw new Error("Office editor plugin is unavailable.");
        return answer;
      },
      readSelection: () => bound.readSelection ? bound.readSelection(kind) : Promise.resolve(null),
      flush: async () => {
        if (!liveBinding.active || !liveBinding.controller) return;
        await liveBinding.controller.flush();
      },
    };
    activeOfficeEditors.set(identityKey, activeHandle);
    notifyActiveEditors();
  };

  const baseDestroy = bound.destroy.bind(bound);
  const realDestroy = async () => {
    destroyed = true;
    liveBinding.active = false;
    clearFidelitySchedule();
    unregisterActive();
    const detach = liveBinding.detach;
    liveBinding.detach = null;
    liveBinding.controller = null;
    try {
      await baseDestroy();
    } finally {
      detach?.();
    }
  };

  const tryParkForReuse = (): boolean => {
    if (!options.allowWarmPark || options.exportOnly || options.earlier || !identityKey || !supportsMoveBefore()) return false;
    if (destroyed || hasEverBeenEdited || fidelityState === "failed" || probing) return false;
    const ctrl = liveBinding.controller;
    const ctrlState = ctrl?.getState?.();
    if (ctrlState?.restoring || ctrlState?.renaming || ctrlState?.externalChanged || ctrlState?.draft || ctrlState?.status === "error") return false;
    if (ctrl?.hasLocalChanges?.() || editor.getState().dirty || editor.getState().status !== "ready" || editor.getState().destroyed) return false;
    const currentVersion = controllerVersionToken(ctrl, versionToken);
    if (!currentVersion) return false;
    const iframe = liveBinding.container.querySelector(":scope > iframe");
    if (!isLiveIframe(iframe)) return false;
    const slot = createParkingSlot();
    if (!slot) return false;
    const key = parkKeyOf(identityKey, currentVersion, Boolean(options.readonly));
    try {
      moveBeforeNode(slot, iframe, null);
    } catch {
      slot.remove();
      return false;
    }
    iframe.setAttribute("aria-hidden", "true");
    const existing = parkedOfficePool.get(key);
    if (existing) destroyParkedEntry(existing);
    clearFidelitySchedule();
    unregisterActive();
    const detach = liveBinding.detach;
    liveBinding.detach = null;
    liveBinding.active = false;
    liveBinding.controller = null;
    liveBinding.onError = undefined;
    liveBinding.onReadonlyChange = undefined;
    detach?.();
    const entry: ParkedOfficeEntry = {
      key,
      identityKey,
      versionToken: currentVersion,
      readonly: Boolean(options.readonly),
      iframe,
      slot,
      editor,
      bound,
      liveBinding,
      registerActive,
      rearmFidelityIfNeeded: (defer, delayMs) => {
        if (defer && scheduleDeferredProbe && fidelityState === "unchecked" && !userDirty) {
          scheduleDeferredProbe(delayMs);
        }
      },
      realDestroy,
      timer: setTimeout(() => destroyParkedEntry(entry), PARKED_OFFICE_TTL_MS),
    };
    parkedOfficePool.set(key, entry);
    while (parkedOfficePool.size > MAX_PARKED_OFFICE_EDITORS) {
      const oldest = parkedOfficePool.values().next().value;
      if (!oldest) break;
      destroyParkedEntry(oldest);
    }
    return true;
  };

  if (!options.readonly && !options.exportOnly) {
    if (selection && editor.invokePlugin && kind === "cell") {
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
        if (fidelityPromise) await fidelityPromise;
        if (fidelityState === "failed") throw fidelityError ?? new Error("Incomplete read.");
        // Sample before serialization. A newer edit must not be counted as saved.
        const current = await point(false);
        const file = await save(target, settings);
        exported = current;
        return file;
      };
    } else if (needsFidelityProbe && options.deferFidelityCheck && rawSave) {
      bound.save = async (target, settings) => {
        if (fidelityPromise) await fidelityPromise;
        if (fidelityState === "failed") throw fidelityError ?? new Error("Incomplete read.");
        return rawSave(target, settings);
      };
    }
    try {
      liveBinding.detach = options.controller.attachRichEditor(bound, generation);
    } catch (error) {
      destroyed = true;
      clearFidelitySchedule();
      await baseDestroy();
      throw error;
    }
  }

  bound.destroyNow = realDestroy;
  bound.destroy = async () => {
    if (destroyed) return;
    if (!liveBinding.active) return;
    if (tryParkForReuse()) return;
    await realDestroy();
  };

  registerActive();
  if (options.deferFidelityCheck && scheduleDeferredProbe) {
    scheduleDeferredProbe();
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
