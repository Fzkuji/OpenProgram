const { contextBridge, ipcRenderer, webUtils } = require("electron");

// Channels that every web tab, bookmark folder or menu owner subscribes to
// would add one Electron listener each and trip its 10-listener warning.
// Each channel keeps one listener and fans out to its subscribers, in
// subscription order; a subscriber that throws does not starve the rest.
const fanOuts = new Map();
function fanOut(channel, cb) {
  let entry = fanOuts.get(channel);
  if (!entry) {
    const subscribers = new Set();
    const listener = (_event, payload) => {
      for (const subscriber of [...subscribers]) {
        try { subscriber(payload); } catch (error) { queueMicrotask(() => { throw error; }); }
      }
    };
    entry = { subscribers, listener };
    fanOuts.set(channel, entry);
    ipcRenderer.on(channel, listener);
  }
  const own = (payload) => cb(payload);
  entry.subscribers.add(own);
  return () => {
    entry.subscribers.delete(own);
    if (entry.subscribers.size || fanOuts.get(channel) !== entry) return;
    ipcRenderer.removeListener(channel, entry.listener);
    fanOuts.delete(channel);
  };
}

const windowIdArgument = process.argv.find((argument) =>
  argument.startsWith("--openprogram-window-id="),
);
const windowId = windowIdArgument
  ? windowIdArgument.slice("--openprogram-window-id=".length)
  : "main";
const surfaceArgument = process.argv.find((argument) =>
  argument.startsWith("--openprogram-surface="),
);
const overlaySurface = surfaceArgument
  ? surfaceArgument.slice("--openprogram-surface=".length)
  : "";

// Chromium emits resize for application zoom as well as window resizing.
// Notify only; native coordinates and current zoom remain owned by main.
if ((process.platform === "darwin" || process.platform === "win32") && !overlaySurface && typeof window !== "undefined") {
  const syncWindowChrome = () => ipcRenderer.send("window:sync-chrome");
  window.addEventListener("resize", syncWindowChrome);
}

// The OS appearance as the main process reads it. "Auto" follows this, not the
// page's prefers-color-scheme: a debugger attached to the page can override the
// media query (Playwright forces "light" on every page it adopts) but not this.
// The window is created with the value (--openprogram-system-dark, from
// main/windows/system-appearance.js), so the first frame is right without a
// synchronous IPC, and the main process announces every change. A page
// reloaded after the OS changed confirms the value once, asynchronously.
const systemDarkArgument = process.argv.find((argument) =>
  argument.startsWith("--openprogram-system-dark="),
);
let systemDark = systemDarkArgument
  ? systemDarkArgument.slice("--openprogram-system-dark=".length) === "1"
  : undefined;
function readSystemDark() {
  return typeof systemDark === "boolean" ? systemDark : undefined;
}
ipcRenderer.on("theme:system-changed", (_event, dark) => {
  if (typeof dark === "boolean") systemDark = dark;
});
Promise.resolve()
  .then(() => ipcRenderer.invoke("theme:system-dark"))
  .then((dark) => {
    if (typeof dark !== "boolean" || dark === systemDark) return;
    systemDark = dark;
    // The page's subscribers hear it as they hear any OS change.
    fanOuts.get("theme:system-changed")?.listener(null, dark);
  })
  .catch(() => { /* The page falls back to its media query. */ });

// A tab-transfer token, minted here so pointer-down needs no synchronous IPC:
// the token must exist before a same-tick dragstart reads it. The main
// process registers the transfer under it, or answers tab-transfer:rejected.
function transferToken() {
  const bytes = new Uint8Array(16);
  globalThis.crypto.getRandomValues(bytes);
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

contextBridge.exposeInMainWorld("openprogramDesktop", {
  isDesktop: true,
  writeClipboardText: (text) => ipcRenderer.invoke("clipboard:write-text", text),
  platform: process.platform,
  windowId,
  refreshOwnerAuth: () => ipcRenderer.invoke("owner-auth:refresh"),
  // The wait page's button; the main process answers no other page.
  restartWorker: () => ipcRenderer.invoke("worker:restart"),
  relaunchForPermissions: () => ipcRenderer.invoke("system-access:relaunch"),
  nativeActionCue: (cue) => ipcRenderer.send("native:action-cue", cue),
  nativeControl: (data) => ipcRenderer.send("native:control", data),
  // The keys in force, for the App menu, the screenshot key and web pages (main/keybindings.js).
  setKeybindings: (payload) => ipcRenderer.send("keybindings:set", payload),
  // The floating bar of a demonstration recording: of the App's browser
  // everywhere, of the whole computer on macOS (lib/recording/).
  recording: {
    browser: true,
    openBar: (options) => ipcRenderer.invoke("recording:open-bar", options),
    barOpen: () => ipcRenderer.invoke("recording:bar-open"),
    flush: () => ipcRenderer.invoke("recording:flush"),
    askStop: () => ipcRenderer.invoke("recording:ask-stop"),
    onStopAsked: (cb) => fanOut("recording:stop-asked", cb),
    finish: (result) => ipcRenderer.send("recording:finish", result),
    onFinished: (cb) => fanOut("recording:finished", cb),
  },
  // The screenshot tool (main/windows/screenshot.js). An App page starts it
  // and hears the screenshots sent to its conversation; the overlay and pin
  // pages use the rest, and the main process answers only them.
  screenshot: {
    start: () => ipcRenderer.invoke("screenshot:start"),
    onAttach: (cb) => fanOut("screenshot:attach", cb),
    frame: () => ipcRenderer.invoke("screenshot:frame"),
    windows: () => ipcRenderer.invoke("screenshot:windows"),
    painted: (started) => ipcRenderer.send("screenshot:painted", started),
    selecting: () => ipcRenderer.send("screenshot:selecting"),
    finish: (result) => ipcRenderer.invoke("screenshot:finish", result),
    onBegin: (cb) => fanOut("screenshot:begin", cb),
    onEnd: (cb) => fanOut("screenshot:end", cb),
    onRelease: (cb) => fanOut("screenshot:release", cb),
    pinImage: () => ipcRenderer.invoke("screenshot:pin-image"),
    pinDrag: (phase) => ipcRenderer.send("screenshot:pin-drag", phase),
    pinWheel: (wheel) => ipcRenderer.send("screenshot:pin-wheel", wheel),
    pinMenu: (labels) => ipcRenderer.send("screenshot:pin-menu", labels),
    pinClose: () => ipcRenderer.send("screenshot:pin-close"),
  },
  // Floating Spotlight-style Quick Entry overlay (main/windows/quick-entry.js).
  quickEntry: {
    toggle: () => ipcRenderer.invoke("quick-entry:toggle"),
    getContext: () => ipcRenderer.invoke("quick-entry:context"),
    submit: (payload) => ipcRenderer.invoke("quick-entry:submit", payload),
    resize: (height) => ipcRenderer.send("quick-entry:resize", height),
    close: () => ipcRenderer.send("quick-entry:close"),
    onShow: (cb) => fanOut("quick-entry:show", cb),
    // The main process holds a prompt, or a Live Control message, until the page says it listens.
    onDeliver: (cb) => {
      const stop = fanOut("quick-entry:deliver", cb);
      ipcRenderer.send("quick-entry:listening");
      return stop;
    },
  },
  // Dictation in any program (main/windows/dictation.js).
  dictation: {
    current: () => ipcRenderer.invoke("dictation:current"),
    insert: (payload) => ipcRenderer.invoke("dictation:insert", payload),
    failed: (id) => ipcRenderer.send("dictation:failed", id),
    close: () => ipcRenderer.send("dictation:close"),
    openSettings: (page) => ipcRenderer.send("dictation:settings", page),
    onRun: (cb) => fanOut("dictation:run", cb),
    onFinish: (cb) => fanOut("dictation:finish", cb),
  },
  // Floating Live Control / Frameless Floating Composer (main/windows/live-control-bar.js, macOS and Windows).
  // The toolbar beside text selected in any program (main/windows/selection-toolbar.js).
  selectionToolbar: {
    settings: (patch) => ipcRenderer.invoke("selection-toolbar:settings", patch),
    onChanged: (cb) => fanOut("selection-toolbar:changed", cb),
    // The toolbar's own page.
    ready: () => ipcRenderer.invoke("selection-toolbar:current"),
    onRun: (cb) => fanOut("selection-toolbar:run", cb),
    resize: (id, size) => ipcRenderer.send("selection-toolbar:resize", id, size),
    hover: (over) => ipcRenderer.send("selection-toolbar:hover", over === true),
    act: (id, action) => ipcRenderer.send("selection-toolbar:act", id, action),
    copy: (text) => ipcRenderer.send("selection-toolbar:copy", text),
    replace: (id, text) => ipcRenderer.invoke("selection-toolbar:replace", id, text),
  },
  liveControl: process.platform === "darwin" || process.platform === "win32" ? {
    openBar: (options) => ipcRenderer.invoke("live-control:open-bar", options),
    enterFloating: (options) => ipcRenderer.invoke("live-control:enter-floating", options),
    exitFloating: (payload) => ipcRenderer.invoke("live-control:exit-floating", payload),
    getHandoff: () => ipcRenderer.invoke("live-control:get-handoff"),
    floatingReady: () => ipcRenderer.send("live-control:floating-ready"),
    syncDraft: (payload) => ipcRenderer.send("live-control:sync-draft", payload),
    closeBar: () => ipcRenderer.send("live-control:close-bar"),
    toggle: (options) => ipcRenderer.invoke("live-control:toggle", options),
    moveBarBy: (dx, dy, x, y, origin) => ipcRenderer.send("live-control:move-bar-by", dx, dy, x, y, origin),
    resizeBar: (height) => ipcRenderer.send("live-control:resize-bar", height),
    isOpen: () => ipcRenderer.invoke("live-control:is-open"),
    openSession: (sessionId) => ipcRenderer.invoke("live-control:open-session", sessionId),
    showPage: () => ipcRenderer.invoke("live-control:show-page"),
    onOpenSession: (cb) => fanOut("live-control:open-session", cb),
    onToggleInline: (cb) => fanOut("live-control:toggle-inline", cb),
    takeHandoffFiles: () => ipcRenderer.invoke("live-control:take-handoff-files"),
    onHandoffFiles: (cb) => fanOut("live-control:handoff-files", cb),
    onHandoffDraft: (cb) => fanOut("live-control:handoff-draft", cb),
    onComposerWidth: (cb) => fanOut("live-control:composer-width", cb),
    onComposerMotion: (cb) => fanOut("live-control:composer-motion", cb),
    composerPainted: (id) => ipcRenderer.send("live-control:composer-painted", id),
    onFloatingShown: (cb) => fanOut("live-control:floating-shown", cb),
    onFloatingRevealed: (cb) => fanOut("live-control:floating-revealed", cb),
    onFloatingReturning: (cb) => fanOut("live-control:floating-returning", cb),
    onFloatingExiting: (cb) => fanOut("live-control:floating-exiting", cb),
    onFloatingExited: (cb) => fanOut("live-control:floating-exited", cb),
  } : undefined,
  // Video of one pane of this page: `arm` lets the page's next request for
  // its own display stream through; the rest writes the encoded file.
  paneRecording: {
    arm: (tabId) => ipcRenderer.invoke("pane-recording:arm", tabId),
    open: (id, filePath) => ipcRenderer.invoke("pane-recording:open", id, filePath),
    write: (id, chunk) => ipcRenderer.invoke("pane-recording:write", id, chunk),
    close: (id, discard) => ipcRenderer.invoke("pane-recording:close", id, discard),
  },
  selfUpdateCapture: (nonce) => ipcRenderer.invoke("self-update:ui-capture", nonce),
  selfUpdateReopen: {
    getState: () => ipcRenderer.invoke("self-update:reopen-state"),
    sessionLoaded: (sessionId) => ipcRenderer.invoke("self-update:session-loaded", sessionId),
    onState: (callback) => {
      const listener = (_event, state) => callback(state);
      ipcRenderer.on("self-update:reopen-state", listener);
      return () => ipcRenderer.removeListener("self-update:reopen-state", listener);
    },
  },
  // Electron removed the renderer's legacy File.path property. This is the
  // supported path boundary for a File explicitly selected or dropped by
  // the user; it does not expose general filesystem access to the renderer.
  getPathForFile: (file) => webUtils.getPathForFile(file),
  openExternal: (url) => ipcRenderer.send("desktop:open-external", url),
  openFileInDefaultApp: (filePath) => ipcRenderer.invoke("files:open-default", filePath),
  // The code editors installed on this computer; `open` takes a file, at a
  // line where one is known, or a folder.
  editors: {
    list: () => ipcRenderer.invoke("editors:list"),
    choose: (id) => ipcRenderer.invoke("editors:choose", id),
    // One more editor, described by the user: `{name, command}`, or null to remove it.
    setCustom: (editor) => ipcRenderer.invoke("editors:set-custom", editor),
    pickProgram: () => ipcRenderer.invoke("editors:pick-program"),
    open: (target, options) => ipcRenderer.invoke("editors:open", target, options),
  },
  // The language chosen in the page, for the tray menu (main/app-language.js).
  setLanguage: (language) => ipcRenderer.send("app:language", language),
  // The view and the hiding of personal information, for the check marks of
  // the native menus, which ask the page to switch them (main/app-interface.js).
  interfaceView: {
    set: (state) => ipcRenderer.send("interface:state", state),
    onToggle: (cb) => fanOut("interface:toggle", cb),
  },
  // Folders and files opened from the Explorer menu (main/windows/open-path.js).
  onChatLink: (cb) => fanOut("chat-link:deliver", cb),
  // A conversation in a small window above other programs (main/windows/small-window.js).
  openSmallWindow: (sessionId, holders, onlyOpen) =>
    ipcRenderer.invoke("window:open-small", sessionId, holders, onlyOpen === true),
  // The window closed last, when it closed after `newerThan` (main/windows/closed-windows.js).
  reopenClosedWindow: (newerThan) => ipcRenderer.invoke("window:reopen-closed", newerThan),
  knownWindows: () => ipcRenderer.invoke("window:known-ids"),
  onOpenPath: (cb) => fanOut("open-path:deliver", cb),
  // A settings page another surface of the App asks for (main/windows/dictation.js).
  onOpenSettings: (cb) => fanOut("settings:open", cb),
  // main/windows/window-shell.js. Without a value they answer the state; the last two are on Windows only.
  pinWindow: (pinned) => ipcRenderer.invoke("window:pin", pinned),
  startAtLogin: process.platform === "win32"
    ? (enabled) => ipcRenderer.invoke("app:start-at-login", enabled) : undefined,
  explorerMenu: process.platform === "win32"
    ? (enabled) => ipcRenderer.invoke("app:explorer-menu", enabled) : undefined,
  // Close this window (Chrome parity: closing the last tab closes the window).
  closeWindow: () => ipcRenderer.send("window:close-self"),
  // Move this window by a pixel delta (single-tab drag = move the window).
  moveWindowBy: (dx, dy) => ipcRenderer.send("window:move-by", dx, dy),
  // Window-level interface zoom controls and change notifications.
  zoom: {
    get: () => ipcRenderer.invoke("window:zoom-get"),
    step: (action) => ipcRenderer.invoke("window:zoom-action", action),
    onChanged: (cb) => fanOut("window:zoom-changed", cb),
  },
  // A snapshot of a region of this page (CSS px): a small thumbnail for the
  // window overview.
  captureRegion: (rect) => ipcRenderer.invoke("window:capture-region", rect),
  // Another application's window inside a tab (main/windows/embedded-windows.js).
  embeddedWindow: {
    host: () => ipcRenderer.invoke("embedded-window:host"),
    captureSource: (windowId) => ipcRenderer.invoke("embedded-window:source", windowId),
    setCount: (count) => ipcRenderer.send("embedded-window:count", count),
    setShortcutCapture: (active) => ipcRenderer.send("embedded-window:shortcuts", Boolean(active)),
    onRelease: (callback) => {
      const listener = () => callback();
      ipcRenderer.on("embedded-window:release", listener);
      return () => ipcRenderer.removeListener("embedded-window:release", listener);
    },
    released: () => ipcRenderer.send("embedded-window:released"),
    onHostChanged: (callback) => {
      const listener = (_event, host) => callback(host);
      ipcRenderer.on("embedded-window:host-changed", listener);
      return () => ipcRenderer.removeListener("embedded-window:host-changed", listener);
    },
  },
  webTab: {
    ensure: (id, url) => ipcRenderer.send("webtab:ensure", id, url),
    navigate: (id, url) => ipcRenderer.send("webtab:navigate", id, url),
    activate: (id, url, requireVisible) =>
      ipcRenderer.invoke("webtab:activate", id, url, requireVisible),
    resolve: (id) => ipcRenderer.invoke("webtab:resolve", id),
    inspect: (id) => ipcRenderer.invoke("webtab:inspect", id),
    preview: (id, allowBackground) =>
      ipcRenderer.invoke("webtab:preview", id, allowBackground),
    setBounds: (id, bounds) => ipcRenderer.send("webtab:set-bounds", id, bounds),
    show: (id) => ipcRenderer.send("webtab:show", id),
    hide: (id) => ipcRenderer.send("webtab:hide", id),
    syncVisible: (items) => ipcRenderer.send("webtab:sync-visible", items),
    destroy: (id) => ipcRenderer.send("webtab:destroy", id),
    destroyConfirmed: (id) => ipcRenderer.invoke("webtab:destroy-confirmed", id),
    reload: (id, options) => ipcRenderer.send("webtab:reload", id, options),
    stop: (id) => ipcRenderer.send("webtab:stop", id),
    goBack: (id) => ipcRenderer.send("webtab:go-back", id),
    goForward: (id) => ipcRenderer.send("webtab:go-forward", id),
    find: (id, query, options) => ipcRenderer.send("webtab:find", id, query, options),
    stopFind: (id, action) => ipcRenderer.send("webtab:stop-find", id, action),
    pickElement: (id) => ipcRenderer.invoke("webtab:pick-element", id),
    pickRegion: (id) => ipcRenderer.invoke("webtab:pick-region", id),
    cancelPick: (id) => ipcRenderer.send("webtab:cancel-pick", id),
    annotate: (id, action, options) => ipcRenderer.invoke("webtab:annotate", id, action, options),
    onAnnotateEvent: (cb) => fanOut("webtab:annotate-event", cb),
    zoom: (id, action) => ipcRenderer.invoke("webtab:zoom", id, action),
    print: (id) => ipcRenderer.invoke("webtab:print", id),
    capture: (id, mode) => ipcRenderer.invoke("webtab:capture", id, mode),
    showAction: (id, marker) => ipcRenderer.invoke("webtab:show-action", id, marker),
    setControlGlow: (id, held) => ipcRenderer.send("webtab:control-glow", id, held),
    setControlOverlay: (id, payload) => ipcRenderer.send("webtab:control-overlay", id, payload),
    onControlOverlayEvent: (cb) => fanOut("webtab:control-overlay-event", cb),
    setPipZoom: (id, width, height) => ipcRenderer.send("webtab:set-pip-zoom", id, width, height),
    onState: (cb) => fanOut("webtab:state", cb),
    onPopup: (cb) => fanOut("webtab:popup", cb),
    onFindResult: (cb) => fanOut("webtab:find-result", cb),
    onCommand: (cb) => fanOut("webtab:command", cb),
  },
  // Native OS menus return only the selected action ID to this renderer.
  contextMenu: {
    popup: (opts) => ipcRenderer.invoke("native-menu:popup", opts),
    close: (requestId) => ipcRenderer.send("native-menu:close", requestId),
  },
  // Main-menu overlay. The ⋮ menu is a top-layer WebContentsView (so it
  // covers native web tabs a DOM menu can't). open() from the real UI
  // window, choose()/close() from the overlay document, onAction() back on
  // the real UI window. One preload serves both documents.
  mainMenu: {
    open: (opts) => ipcRenderer.send("main-menu:open", opts),
    close: () => ipcRenderer.send("main-menu:close"),
    scheduleClose: (delay) => ipcRenderer.send("main-menu:schedule-close", delay),
    cancelClose: () => ipcRenderer.send("main-menu:cancel-close"),
    choose: (id, options) => ipcRenderer.send("main-menu:choose", id, options),
    updateItems: (items) => ipcRenderer.send("main-menu:update-items", items),
    getInitialState: () => ipcRenderer.invoke("main-menu:initial-state"),
    // Overlay document reports its measured panel size so the host view can
    // resize to fit (labels never wrap, rows never clip).
    resize: (size) => ipcRenderer.send("main-menu:resize", size),
    onUpdate: (cb) => {
      const listener = (_event, state) => cb(state);
      ipcRenderer.on("main-menu:update", listener);
      return () => ipcRenderer.removeListener("main-menu:update", listener);
    },
    onAction: (cb) => fanOut("main-menu:action", cb),
    onClosed: (cb) => {
      const listener = () => cb();
      ipcRenderer.on("main-menu:closed", listener);
      return () => ipcRenderer.removeListener("main-menu:closed", listener);
    },
  },
  ...(overlaySurface === "browser-control" ? {
    browserControlOverlay: {
      ready: () => ipcRenderer.send("webtab:control-overlay-ready"),
      event: (payload) => ipcRenderer.send("webtab:control-overlay-event", payload),
      onUpdate: (cb) => {
        const listener = (_event, payload) => cb(payload);
        ipcRenderer.on("webtab:control-overlay-update", listener);
        return () => ipcRenderer.removeListener("webtab:control-overlay-update", listener);
      },
    },
  } : {}),
  ...(overlaySurface === "agent-control" ? {
    agentControlOverlay: {
      ready: () => ipcRenderer.send("agent-control:ready"),
      onUpdate: (cb) => {
        const listener = (_event, payload) => cb(payload);
        ipcRenderer.on("agent-control:update", listener);
        return () => ipcRenderer.removeListener("agent-control:update", listener);
      },
    },
  } : {}),
  history: {
    list: (options) => ipcRenderer.invoke("history:list", options),
    remove: (url, visitedAt) =>
      ipcRenderer.invoke("history:delete", url, visitedAt),
    clear: () => ipcRenderer.invoke("history:clear"),
  },
  downloads: {
    list: (options) => ipcRenderer.invoke("downloads:list", options),
    open: (id) => ipcRenderer.invoke("downloads:open", id),
    show: (id) => ipcRenderer.invoke("downloads:show", id),
    cancel: (id) => ipcRenderer.invoke("downloads:cancel", id),
    clear: () => ipcRenderer.invoke("downloads:clear"),
    onChanged: (cb) => {
      const listener = (_event, entry) => cb(entry);
      ipcRenderer.on("downloads:changed", listener);
      return () => ipcRenderer.removeListener("downloads:changed", listener);
    },
  },
  attention: {
    getPrefs: () => ipcRenderer.invoke("attention:get-prefs"),
    setPrefs: (patch) => ipcRenderer.invoke("attention:set-prefs", patch),
    sounds: () => ipcRenderer.invoke("attention:sounds"),
    previewSound: (sound) => ipcRenderer.invoke("attention:preview-sound", sound),
    onPrefs: (cb) => fanOut("attention:prefs", cb),
    notify: (request) => ipcRenderer.send("attention:notify", request),
    reportBusy: (busy) => ipcRenderer.send("attention:busy", Boolean(busy)),
    reportWaiting: (count) => ipcRenderer.send("attention:waiting", Number(count) || 0),
    onOpenSession: (cb) => fanOut("attention:open-session", cb),
  },
  updates: {
    getState: () => ipcRenderer.invoke("updates:get-state"),
    check: () => ipcRenderer.invoke("updates:check"),
    setChannel: (channel) =>
      ipcRenderer.invoke("updates:set-channel", channel === "preview" ? "preview" : "stable"),
    setAutomaticChecks: (enabled) =>
      ipcRenderer.invoke("updates:set-automatic-checks", Boolean(enabled)),
    download: () => ipcRenderer.invoke("updates:download"),
    install: () => ipcRenderer.invoke("updates:install"),
    installWhenIdle: () => ipcRenderer.invoke("updates:install-when-idle"),
    cancelScheduledInstall: () => ipcRenderer.invoke("updates:cancel-scheduled-install"),
    setAutoInstall: (mode) =>
      ipcRenderer.invoke("updates:set-auto-install", String(mode)),
    openRelease: () => ipcRenderer.invoke("updates:open-release"),
    onState: (cb) => subscribe("updates:state")(cb),
  },
  browserImport: {
    listSources: () => ipcRenderer.invoke("browser-import:list-sources"),
    run: (request) => ipcRenderer.invoke("browser-import:run", request),
    cancel: (requestId) => ipcRenderer.invoke("browser-import:cancel", requestId),
  },
  browserData: {
    clear: (options) => ipcRenderer.invoke("browser-data:clear", options),
  },
  theme: {
    setChrome: (payload) => ipcRenderer.send("theme:set-chrome", payload),
    trace: (payload) => ipcRenderer.send("theme:trace", payload),
    systemDark: readSystemDark,
    onSystemChange: (cb) => subscribe("theme:system-changed")(cb),
  },
  terminal: {
    start: (request) => ipcRenderer.invoke("terminal:start", request),
    write: (id, data) => ipcRenderer.send("terminal:write", id, data),
    resize: (id, cols, rows) => ipcRenderer.send("terminal:resize", id, cols, rows),
    stop: (id) => ipcRenderer.send("terminal:stop", id),
    // What earlier runs of the App left of a terminal's text, and its end.
    history: (id) => ipcRenderer.invoke("terminal:history", id),
    forget: (id) => ipcRenderer.send("terminal:forget", id),
    shells: () => ipcRenderer.invoke("terminal:shells"),
    setDefaultShell: (id) => ipcRenderer.invoke("terminal:set-default-shell", id),
    setClaudeShell: (id) => ipcRenderer.invoke("terminal:set-claude-shell", id),
    // Whether the text and the folder are kept for the next start; without a value the state.
    keepText: (keep) => ipcRenderer.invoke("terminal:keep-text", keep),
    onData: (cb) => {
      const listener = (_event, payload) => cb(payload);
      ipcRenderer.on("terminal:data", listener);
      return () => ipcRenderer.removeListener("terminal:data", listener);
    },
  },
  pointerFollow: {
    start(held, onCursor, onReleased) {
      const cursor = (_event, point) => onCursor(point);
      const released = () => onReleased();
      ipcRenderer.on("pointer-follow:cursor", cursor);
      ipcRenderer.on("pointer-follow:released", released);
      ipcRenderer.send("pointer-follow:start", held);
      return () => {
        ipcRenderer.removeListener("pointer-follow:cursor", cursor);
        ipcRenderer.removeListener("pointer-follow:released", released);
        ipcRenderer.send("pointer-follow:stop");
      };
    },
  },
  tabTransfer: {
    // Returns the token at once (pointer/mouse down, before a same-tick
    // dragstart). Messages from this page arrive in order, so every later
    // call with the token reaches the main process after the prepare.
    prepare: (payload) => {
      const token = transferToken();
      ipcRenderer.send("tab-transfer:prepare", token, payload);
      return token;
    },
    inspect: (token) => ipcRenderer.invoke("tab-transfer:inspect", token),
    accept: (token, placement) =>
      ipcRenderer.invoke("tab-transfer:accept", token, placement),
    reject: (token, reason, duplicateId) =>
      ipcRenderer.invoke("tab-transfer:reject", token, reason, duplicateId),
    status: (token) => ipcRenderer.invoke("tab-transfer:status", token),
    journalOpened: (token, role) =>
      ipcRenderer.invoke("tab-transfer:journal-opened", token, role),
    journalFinalized: (token, role, ownerWindowId) =>
      ipcRenderer.invoke("tab-transfer:journal-finalized", token, role, ownerWindowId),
    destinationReady: (token, ok) =>
      ipcRenderer.invoke("tab-transfer:destination-ready", token, ok),
    sourceRemoved: (token, ok, sourceEmpty) =>
      ipcRenderer.invoke("tab-transfer:source-removed", token, { ok, sourceEmpty }),
    destinationUndone: (token, ok) =>
      ipcRenderer.invoke("tab-transfer:destination-undone", token, ok),
    cancel: (token) => ipcRenderer.invoke("tab-transfer:cancel", token),
    detach: (token, small) => ipcRenderer.invoke("tab-transfer:detach", token, small === true),
    deliverToMain: (token) => ipcRenderer.invoke("tab-transfer:deliver-main", token),
    windowAtCursor: () => ipcRenderer.invoke("tab-transfer:window-at-cursor"),
    deliver: (token, targetWindowId) =>
      ipcRenderer.invoke("tab-transfer:deliver", token, targetWindowId),
    claimPending: (id) => ipcRenderer.invoke("tab-transfer:claim-pending", id),
    pendingTerminal: (id) => ipcRenderer.invoke("tab-transfer:pending-terminal", id),
    onRemoveSource: subscribe("tab-transfer:remove-source"),
    onUndoDestination: subscribe("tab-transfer:undo-destination"),
    onCommitted: subscribe("tab-transfer:committed"),
    onRejected: subscribe("tab-transfer:rejected"),
    onRolledBack: subscribe("tab-transfer:rolled-back"),
    onFinalizeOrphaned: subscribe("tab-transfer:finalize-orphaned"),
    onStageIncoming: subscribe("tab-transfer:stage-incoming"),
    // Cross-window drop cue: this window is (or is no longer) the hover target
    // of a drag happening in another window. cb(true) on enter, cb(false) on
    // leave. Mirrors onStageIncoming.
    onTransferHover: (cb) => {
      const enter = (_e) => cb(true);
      const leave = (_e) => cb(false);
      ipcRenderer.on("tab-transfer:hover-enter", enter);
      ipcRenderer.on("tab-transfer:hover-leave", leave);
      return () => {
        ipcRenderer.removeListener("tab-transfer:hover-enter", enter);
        ipcRenderer.removeListener("tab-transfer:hover-leave", leave);
      };
    },
  },
});

function subscribe(channel) {
  return (cb) => fanOut(channel, cb);
}

// Menu shortcuts re-dispatched as DOM events for the renderer app.
ipcRenderer.on("menu:new-tab", () =>
  window.dispatchEvent(new CustomEvent("op-desktop-new-tab"))
);
ipcRenderer.on("menu:close-tab", () =>
  window.dispatchEvent(new CustomEvent("op-desktop-close-tab"))
);
ipcRenderer.on("menu:reload", () =>
  window.dispatchEvent(new CustomEvent("op-desktop-reload", { detail: { hard: false } }))
);
ipcRenderer.on("menu:force-reload", () =>
  window.dispatchEvent(new CustomEvent("op-desktop-reload", { detail: { hard: true } }))
);

// Opaque Agent tickets and exact-instance human operations only. The native
// host checks the sender and redeems tickets; no owner credentials cross here.
contextBridge.exposeInMainWorld("openprogramTerminals", {
  windowId,
  agentTicket: (ticket) => ipcRenderer.invoke("terminal:agent-ticket", ticket),
  resource: (action, request = {}) => ipcRenderer.invoke("terminal:resource", action, request),
  onResource: subscribe("terminal:resource"),
  // Output as it is written ({id, generation, data}); a view reads from its
  // cursor when told, instead of on a timer.
  onData: subscribe("terminal:data"),
});
