// Desktop bridge api responsibilities.
import type { StoredAttachments } from "@/components/chat/composer/attach/attachment-session-cache";
import "@/lib/net/ws/ws-events";
import type { DesktopAttentionApi, DesktopBrowserDataApi, DesktopBrowserImportApi, DesktopDownloadsApi, DesktopHistoryApi, DesktopMainMenuApi, DesktopNativeMenuApi, DesktopTerminalApi, DesktopThemeApi, DesktopUpdateApi, DesktopWebTabApi } from "@/lib/desktop/desktop-bridge-types";
import type { DesktopTabTransferApi } from "@/lib/desktop/desktop-transfer-types";
import type { DesktopKeybindings } from "@/lib/keybindings/desktop";


export interface DesktopBridge {
  readonly isDesktop: true;
  readonly platform?: "darwin" | "win32" | "linux";
  readonly windowId: string;
  writeClipboardText?(text: string): Promise<void>;
  /** One-time owner token after worker credential rotation. Never persisted. */
  refreshOwnerAuth?(): Promise<string | null>;
  /** Restart the desktop shell and worker so new OS TCC permissions apply immediately. */
  relaunchForPermissions?(): Promise<boolean>;
  /** Absolute native path for a user-selected/dropped File. */
  getPathForFile?(file: File): string;
  /** shell.openExternal — http/https only. */
  openExternal(url: string): void;
  /** Open a local file in the app the system opens it with, or in the code
   *  editor when it is a script the system would run; false for a folder, a
   *  missing file or a program. */
  openFileInDefaultApp?(path: string): Promise<boolean>;
  /** Open the OS-native folder chooser attached to this window via Electron's
   *  `dialog.showOpenDialog`, avoiding a worker subprocess round-trip. Absent
   *  in older shells, which fall back to `POST /api/pick-folder`. */
  pickFolder?(start?: string): Promise<{ path: string | null; unsupported?: boolean }>;
  /** The code editors installed on this computer. */
  editors?: DesktopEditorsApi;
  /** The language in force, for the App's tray menu. Absent in older shells. */
  setLanguage?(language: string): void;
  /** The view and the hiding of personal information, for the check marks of
   *  the App's View menu and tray menu, which ask the page to switch them.
   *  Absent in older shells. */
  interfaceView?: {
    set(state: { simple: boolean; hidePersonal: boolean }): void;
    onToggle(cb: (name: "simple" | "hidePersonal") => void): () => void;
  };
  /** Folders and files the system asks the App to open. Absent in older shells. */
  onOpenPath?(cb: (target: OpenPathPayload) => void): () => void;
  /** A settings page the App asks for, as "voice". Absent in older shells. */
  onOpenSettings?(cb: (page: string) => void): () => void;
  /** Links that prepare a new conversation (openprogram://new?…). Absent in older shells. */
  onChatLink?(cb: (link: string) => void): () => void;
  /** Keep this window above the others; without a value, whether it is; null where the
   *  desktop leaves that to the user (Wayland). Absent in older shells. */
  pinWindow?(pinned?: boolean): Promise<boolean | null>;
  /** A conversation in a small window above other programs: in the open one of `holders`,
   *  else in a new one, unless only an open one will do. Absent in older shells. */
  openSmallWindow?(sessionId: string, holders: string[], onlyOpen?: boolean): Promise<boolean>;
  /** Open the window closed last, when it closed after `newerThan`; false when there is none. */
  reopenClosedWindow?(newerThan: number): Promise<boolean>;
  /** The windows that are open or can come back; null in any window but the main one. */
  knownWindows?(): Promise<string[] | null>;
  /** Open the App at sign-in; without a value, whether it does. Windows only;
   *  null where this App cannot be started so (a source checkout). */
  startAtLogin?(enabled?: boolean): Promise<boolean | null>;
  /** "Open with OpenProgram" in the Explorer menu; without a value, whether it is
   *  on. Windows only; null where this App has no such entry (a source checkout). */
  explorerMenu?(enabled?: boolean): Promise<boolean | null>;
  /** Close this window (last tab closed → close window). */
  closeWindow?(): void;
  /** Move this window by a pixel delta (single-tab drag = move window). */
  moveWindowBy?(dx: number, dy: number): void;
  /** Window-level interface zoom controls and change notifications. */
  zoom?: DesktopZoomApi;
  /** A small JPEG of a region of this page (CSS px), for overview thumbnails. */
  captureRegion?(rect: { x: number; y: number; width: number; height: number }): Promise<string | null>;
  /** Video of one pane of this page (or an owned web tab's own frame). Absent in shells older than this build. */
  paneRecording?: {
    arm(tabId?: string): Promise<boolean>;
    open(id: string, filePath: string): Promise<boolean>;
    write(id: string, chunk: ArrayBuffer): Promise<boolean>;
    close(id: string, discard?: boolean): Promise<{ path: string; bytes: number } | null>;
  };
  /** Another application's window inside a tab. Absent in shells older than this build. */
  embeddedWindow?: {
    host(): Promise<import("@/lib/desktop/embedded-window/embedded-window").EmbedHost | null>;
    /** The capture source id of a window, for getUserMedia; null when it has none. */
    captureSource(windowId: number): Promise<string | null>;
    setCount(count: number): void;
    /** Ignore App menu shortcuts while typing into a focused embedded window. */
    setShortcutCapture?(active: boolean): void;
    /** The App window is closing: give the windows back, then call `released`. */
    onRelease(callback: () => void): () => void;
    released(): void;
    /** The App window moved or was resized; returns the unsubscribe. */
    onHostChanged(callback: (host: import("@/lib/desktop/embedded-window/embedded-window").EmbedHost) => void): () => void;
  };
  webTab: DesktopWebTabApi;
  tabTransfer: DesktopTabTransferApi;
  /** Keeps reporting the cursor (page CSS px) while a right or middle button
   *  stays down, past the window's edge too. macOS only; returns the stop. */
  pointerFollow?: {
    start(
      held: number,
      onCursor: (point: { x: number; y: number }) => void,
      onReleased: () => void,
    ): () => void;
  };
  /** Top-layer ⋮ menu overlay. Absent in shells older than this build. */
  mainMenu?: DesktopMainMenuApi;
  contextMenu?: DesktopNativeMenuApi;
  /** Absent in shells older than the browsing-history build. */
  history?: DesktopHistoryApi;
  /** Desktop-only download history and active download controls. */
  downloads?: DesktopDownloadsApi;
  updates: DesktopUpdateApi;
  /** Notifications and keep-awake. Absent in shells older than this build. */
  attention?: DesktopAttentionApi;
  /** Desktop-only, explicit import from a detected local browser profile. */
  browserImport?: DesktopBrowserImportApi;
  /** Desktop-only clearing of the built-in browser profile. */
  browserData?: DesktopBrowserDataApi;
  /** Desktop-only local PTY. Never exposed by the Web server. */
  terminal?: DesktopTerminalApi;
  /** Keep the native window background aligned with the resolved web theme. */
  theme?: DesktopThemeApi;
  /** Draw the agent cursor at a screen point an Agent step acts on in a
   *  desktop app. Absent in shells older than this build. */
  nativeActionCue?(cue: NativeActionCue): void;
  /** Lay the control overlay (glowing edge, control badge, agent cursor)
   *  over the desktop app window an Agent controls, or take it down.
   *  Absent in shells older than this build. */
  nativeControl?(control: NativeControl): void;
  /** The keys in force: the main process rebuilds the App menu, moves the
   *  system-wide screenshot key and matches web page keys with them
   *  (lib/keybindings/desktop.ts, apps/desktop/main/keybindings.js). */
  setKeybindings?(keys: DesktopKeybindings): void;
  /** The floating bar of a demonstration recording. Absent in shells older
   *  than this build; shells before `browser` have it on macOS only. */
  recording?: DesktopRecordingApi;
  /** The screenshot tool. Absent in shells older than this build. */
  screenshot?: DesktopScreenshotApi;
  /** Floating Spotlight-style Quick Entry overlay. Absent in older shells. */
  quickEntry?: DesktopQuickEntryApi;
  /** The dictation box over other programs. Absent in older shells. */
  dictation?: DesktopDictationApi;
  /** The toolbar beside text selected in any program. Absent in older shells. */
  selectionToolbar?: DesktopSelectionToolbarApi;
  /** Floating Live Control HUD. Absent in older shells. */
  liveControl?: DesktopLiveControlApi;
}

export interface FloatingComposerBounds {
  x: number;
  y: number;
  width: number;
  height: number;
  clientLeft?: number;
  clientTop?: number;
  clientBottom?: number;
}

export interface FloatingComposerFiles {
  draftKey: string;
  files: StoredAttachments;
  pendingOnly?: boolean;
}

export interface FloatingComposerDraftPayload {
  draftKey?: string;
  draftText?: string;
  /** Why the server ended the session, when it was not the user's own stop. */
  reason?: string;
}

export interface FloatingComposerHandoff {
  sessionId?: string;
  draftKey?: string;
  draftText?: string;
  pendingProjectId?: string | null;
  composerSettings?: Record<string, unknown> | null;
  /** The App window Live Control was started from. */
  windowId?: string;
  minHeight?: number;
  targetWidth?: number;
  /** Whether the system has already allowed the App the microphone. Absent in older shells. */
  microphoneGranted?: boolean;
}

export interface DesktopLiveControlApi {
  openBar(options?: { mode?: string; targetApp?: string; sessionId?: string }): Promise<boolean>;
  enterFloating?(options?: {
    sessionId?: string;
    draftKey?: string;
    draftText?: string;
    pendingProjectId?: string | null;
    composerSettings?: Record<string, unknown> | null;
    windowId?: string;
    composerBounds?: FloatingComposerBounds;
    reducedMotion?: boolean;
  }): Promise<boolean>;
  exitFloating?(payload?: FloatingComposerDraftPayload): Promise<boolean>;
  getHandoff?(): Promise<FloatingComposerHandoff | null>;
  floatingReady?(): void;
  syncDraft?(payload: FloatingComposerDraftPayload | FloatingComposerFiles): void;
  takeHandoffFiles?(): Promise<FloatingComposerFiles | null>;
  onHandoffFiles?(cb: (payload: FloatingComposerFiles) => void): () => void;
  closeBar(): void;
  toggle(options?: { mode?: string; targetApp?: string; sessionId?: string }): Promise<boolean>;
  /** Screen deltas in DIPs and the grip centre in the composer's CSS pixels. */
  moveBarBy?(dx: number, dy: number, gripX: number, gripY: number, origin?: { x: number; y: number }): void;
  resizeBar(height: number): void;
  isOpen(): Promise<boolean>;
  openSession?(sessionId: string): Promise<boolean>;
  /** Show this window again behind the bar, without the keyboard; false when no bar is open. */
  showPage?(): Promise<boolean>;
  onOpenSession?(cb: (payload: { sessionId: string }) => void): () => void;
  onToggleInline?(cb: () => void): () => void;
  onHandoffDraft?(cb: (payload: { draftKey: string; draftText: string }) => void): () => void;
  onComposerWidth?(cb: (width: number) => void): () => void;
  onComposerMotion?(cb: (payload: { draftKey: string | null; paintId?: number }) => void): () => void;
  composerPainted?(paintId: number): void;
  /** Acknowledge a visible editor after the prepared native window has been shown. */
  onFloatingShown?(cb: (paintId: number) => void): () => void;
  onFloatingRevealed?(cb: () => void): () => void;
  /** Native exit has begun. Stop audio now and hold the visible details. */
  onFloatingReturning?(cb: () => void): () => void;
  /** The editor reached its home position. Fold the voice drawers now. */
  onFloatingExiting?(cb: () => void): () => void;
  onFloatingExited?(cb: (payload?: FloatingComposerDraftPayload) => void): () => void;
}

export interface QuickEntryAppContext {
  appName: string;
  windowTitle?: string;
  /** The window, when a picture of it can be sent along (Windows). */
  windowId?: number;
  /** The text selected in that window (Windows). */
  selection?: string;
}

export interface OpenPathPayload {
  kind: "folder" | "file";
  /** Absolute path. */
  path: string;
}

export interface QuickEntryDeliverPayload {
  text: string;
  mode: "new-chat" | "session" | "current";
  projectId?: string | null;
  sessionId?: string | null;
  appContext?: QuickEntryAppContext | null;
  autoSend?: boolean;
  /** The picture of the window the user asked for; null when it could not be taken. */
  picture?: { png: Uint8Array; name: string } | null;
}

export interface DesktopQuickEntryApi {
  toggle?(): Promise<boolean>;
  getContext(): Promise<QuickEntryAppContext | null>;
  submit(payload: {
    text: string;
    mode: "new-chat" | "session";
    projectId?: string | null;
    sessionId?: string | null;
    appContext?: QuickEntryAppContext | null;
    includeContext?: boolean;
    includePicture?: boolean;
    autoSend?: boolean;
  }): Promise<boolean>;
  resize?(height: number): void;
  close(): void;
  onShow(cb: (ctx: QuickEntryAppContext | null) => void): () => void;
  onDeliver(cb: (payload: QuickEntryDeliverPayload) => void): () => void;
}

/** One use of the dictation box (apps/desktop/main/windows/dictation.js). */
export interface DictationRun {
  id: number;
  mode: "dictate" | "rewrite";
  /** The program the text goes to; "" when it is not known. */
  app: string;
  /** The text to rewrite; "" while dictating. */
  selection: string;
  /** `selection` is the copied text, and the result is copied too. */
  copied: boolean;
  /** Opened by a button rather than its shortcut: the microphone waits for its button. Absent in older shells. */
  typed?: boolean;
  /** Why the box cannot start; "" when it can. */
  refused: "" | "password" | "elevated" | "no-selection" | "too-long";
}

export interface SelectionToolbarSettings {
  enabled: boolean;
  /** The programs where the toolbar stays away, by the name the system shows for them. */
  excluded: string[];
  /** The language "Translate" writes, by its English name; "" for the interface's. */
  translateTo: string;
}

export interface SelectionRun {
  id: number;
  app: string;
  selection: string;
  /** Opened by its shortcut, with the keyboard in it. */
  keyboard: boolean;
  translateTo: string;
}

export interface DesktopSelectionToolbarApi {
  /** The settings, after the change when one is given; null outside the App's own pages. Rejects when it cannot be kept. */
  settings(patch?: Partial<SelectionToolbarSettings>): Promise<SelectionToolbarSettings | null>;
  onChanged(cb: (settings: SelectionToolbarSettings) => void): () => void;
  /** The toolbar's page listens now. */
  ready(): Promise<null>;
  onRun(cb: (run: SelectionRun | null) => void): () => void;
  /** The size drawn, in CSS px: the window is placed with it, and shown the first time. */
  resize(id: number, size: { width: number; height: number }): void;
  hover(over: boolean): void;
  act(id: number, action: "answer" | "answered" | "rewrite" | "ask" | "exclude" | "disable" | "settings" | "close"): void;
  copy(text: string): void;
  /** Write the text over the selection; null when done, else why it is on the clipboard instead. */
  replace(id: number, text: string): Promise<string | null>;
}

export interface DesktopDictationApi {
  current(): Promise<DictationRun | null>;
  /** Write the text at the cursor; null when done, else why it is on the clipboard instead.
   *  With `keep` the box stays open after the text was written, and the answer is "written". */
  insert(payload: { id: number; text: string; keep?: boolean }): Promise<string | null>;
  /** The box shows an error and closes by itself a little later. */
  failed(id: number): void;
  close(): void;
  /** Close the box and open a settings page in the App's window. Absent in older shells. */
  openSettings?(page: string): void;
  /** A new run, or null when the box closed. */
  onRun(cb: (run: DictationRun | null) => void): () => void;
  /** The shortcut was pressed again, or released after it was held: the recording is done. */
  onFinish(cb: () => void): () => void;
}

/** One code editor found on this computer. */
export interface CodeEditor {
  id: string;
  name: string;
  /** Whether it opens a folder as a project. */
  folders: boolean;
}

export interface CodeEditorList {
  editors: CodeEditor[];
  /** The id of the editor in use: the one chosen last, else the first found. */
  current: string | null;
  /** The user's own editor, also while its program is missing. Absent in older shells. */
  custom?: CustomCodeEditor | null;
}

/** An editor described by a command line with `{file}`, `{line}` and `{column}`. */
export interface CustomCodeEditor {
  name: string;
  command: string;
}

export interface DesktopEditorsApi {
  list(): Promise<CodeEditorList>;
  choose(id: string): Promise<CodeEditorList>;
  /** Add, change or (null) remove the user's own editor; `error` names what is wrong. Absent in older shells. */
  setCustom?(editor: CustomCodeEditor | null): Promise<CodeEditorList & { ok: boolean; error?: string }>;
  /** The system's dialog for a program; null when it was closed. */
  pickProgram?(): Promise<string | null>;
  /** Open an absolute path, a file or a folder; false when nothing started. */
  open(path: string, options?: { editor?: string; line?: number; column?: number }): Promise<boolean>;
}

export type DesktopZoomAction = "in" | "out" | "reset";

export interface DesktopZoomState {
  factor: number;
  percent: number;
}

export interface DesktopZoomApi {
  get(): Promise<DesktopZoomState | null>;
  step(action: DesktopZoomAction): Promise<DesktopZoomState | null>;
  onChanged(cb: (state: DesktopZoomState) => void): () => void;
}

/** One display's frozen picture, as the overlay draws it. */
export interface ScreenshotFrame {
  started: number;
  /** Pixels of the display. */
  width: number;
  height: number;
  /** Pixels per CSS px. */
  scale: number;
  /** BGRA, rows of width * 4 bytes. */
  pixels: Uint8Array;
  /** Where the pointer was, in the overlay's CSS px; null on another display. */
  cursor: { x: number; y: number } | null;
  platform: string;
}

/** A window under the overlay, in its CSS px, front window first. */
export interface ScreenshotWindow {
  title: string;
  app: string;
  rect: { x: number; y: number; width: number; height: number };
}

export type ScreenshotAction = "copy" | "save" | "pin" | "send" | "cancel";

export interface DesktopScreenshotApi {
  /** Start a screenshot from an App page (the composer's + menu). */
  start(): Promise<boolean>;
  /** A screenshot the user sent to the conversation of this window. */
  onAttach(cb: (shot: { id: string; png: Uint8Array; name: string }) => void): () => void;
  // The overlay page.
  frame(): Promise<ScreenshotFrame | null>;
  windows(): Promise<ScreenshotWindow[]>;
  painted(started: number): void;
  selecting(): void;
  finish(result: { action: ScreenshotAction; png?: Uint8Array; rect?: { x: number; y: number; width: number; height: number } }): Promise<boolean>;
  onBegin(cb: () => void): () => void;
  onEnd(cb: () => void): () => void;
  onRelease(cb: () => void): () => void;
  // A pin.
  pinImage(): Promise<{ png: Uint8Array; width: number; height: number } | null>;
  pinDrag(phase: "start" | "end"): void;
  pinWheel(wheel: { deltaY: number; opacity: boolean }): void;
  pinMenu(labels: Record<string, string>): void;
  pinClose(): void;
}

/** What the recording bar is opened with. */
export interface RecordingBarOptions {
  id: string;
  maxSeconds: number;
  mic: boolean;
  deviceId?: string;
  /** The App's browser is recorded: the window stays, and its web tabs report the steps. */
  browser?: boolean;
}

/** The bar's result: the stopped recording's summary, or null when discarded. */
export interface RecordingFinished {
  id: string;
  summary: RecordingSummary | null;
  error?: string;
}

export interface RecordingSummary {
  id: string;
  purpose: string;
  steps: number;
  duration_ms: number;
  images: number;
  end_reason?: string;
  /** It was taken from the list of recordings, which keeps it when it is taken out of the message. */
  saved?: boolean;
}

export interface DesktopRecordingApi {
  /** This shell records what is done in the App's browser. */
  browser?: boolean;
  /** Whether a bar is open anywhere in the App. */
  barOpen?(): Promise<boolean>;
  /** Called by the bar before it stops the recording: posts the last steps. */
  flush?(): Promise<boolean>;
  /** End the recording as the bar's Stop does; false when no bar is open. */
  askStop?(): Promise<boolean>;
  /** The bar hears that here. */
  onStopAsked?(callback: () => void): () => void;
  /** Open the bar and move the calling window out of the way. */
  openBar(options: RecordingBarOptions): Promise<boolean>;
  /** Called by the bar: close it and tell the window that opened it. */
  finish(result: RecordingFinished): void;
  /** The window that opened the bar hears the result here. */
  onFinished(callback: (result: RecordingFinished) => void): () => void;
}

/** One Agent step in a desktop app: its screen point (points, origin at the
 *  top left of the main display) and the identity that dedupes the frame
 *  every App window receives. */
export interface NativeActionCue {
  session_id: string;
  x: number;
  y: number;
  sequence: number;
  at: number;
  action?: string;
}

/** Where the desktop app window an Agent controls is, in screen points, or
 *  (``active: false``) that control ended. Rects are [x, y, width, height];
 *  ``buttons`` is relative to the window, the rest are on screen. */
export interface NativeControlAnnotation {
  id: string;
  x: number;
  y: number;
  width: number;
  height: number;
  label: string;
  kind: "box" | "pin";
}

export interface NativeControl {
  session_id: string;
  window_id: number;
  active: boolean;
  app_name: string;
  frame: number[] | null;
  buttons: number[] | null;
  occluders: number[][];
  glow?: boolean;
  /** Live Control on Windows marks the display it works on until the session ends. */
  border?: boolean;
  annotations?: NativeControlAnnotation[];
  companionState?: "idle" | "listening" | "thinking" | "working" | "confirming" | "paused" | "error" | "stopped";
}

interface PendingWindowMove {
  dx: number;
  dy: number;
  raf: number;
}

type CoalescedMoveWindowBy = ((dx: number, dy: number) => void) & {
  /** Flush any queued rAF delta together with `(dx, dy)` immediately.
   *  Used by drag loops that already coalesce `pointermove` inside their own
   *  `requestAnimationFrame` callback so lone-tab window drags incur one frame
   *  of latency rather than two back-to-back rAF hops. */
  immediate?: (dx: number, dy: number) => void;
};

const bridgedCache = new WeakMap<DesktopBridge, DesktopBridge>();
const pendingWindowMoves = new WeakMap<DesktopBridge, PendingWindowMove>();

function pendingMoveFor(raw: DesktopBridge): PendingWindowMove {
  let state = pendingWindowMoves.get(raw);
  if (!state) {
    state = { dx: 0, dy: 0, raf: 0 };
    pendingWindowMoves.set(raw, state);
  }
  return state;
}

function wrapDesktopBridge(raw: DesktopBridge): DesktopBridge {
  const cached = bridgedCache.get(raw);
  if (cached) return cached;
  const state = pendingMoveFor(raw);
  const moveWindowBy: CoalescedMoveWindowBy = (x: number, y: number) => {
    const send = raw.moveWindowBy;
    if (typeof send !== "function") return;
    if (typeof requestAnimationFrame !== "function") { send(x, y); return; }
    state.dx += x;
    state.dy += y;
    if (!state.raf) state.raf = requestAnimationFrame(() => {
      state.raf = 0;
      const mx = state.dx, my = state.dy;
      state.dx = state.dy = 0;
      if (mx || my) raw.moveWindowBy?.(mx, my);
    });
  };
  moveWindowBy.immediate = (x: number, y: number) => {
    const send = raw.moveWindowBy;
    if (typeof send !== "function") return;
    if (state.raf && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(state.raf);
      state.raf = 0;
    }
    const mx = state.dx + x;
    const my = state.dy + y;
    state.dx = 0;
    state.dy = 0;
    if (mx || my) send(mx, my);
  };
  const wrapped = Object.create(raw, {
    moveWindowBy: {
      enumerable: true,
      configurable: true,
      get: () => (typeof raw.moveWindowBy === "function" ? moveWindowBy : raw.moveWindowBy),
    },
  }) as DesktopBridge;
  bridgedCache.set(raw, wrapped);
  return wrapped;
}

/** The preload-exposed bridge, or null outside the desktop shell. */
export function desktopBridge(): DesktopBridge | null {
  if (typeof window === "undefined") return null;
  const raw = window.openprogramDesktop ?? null;
  return raw ? wrapDesktopBridge(raw) : null;
}
