// Frameless transparent floating Composer / Live Control window (macOS and Windows).
//
// Supports two lifecycles:
// 1. Legacy HUD (`open` / `toggle` / `close`) kept for compatibility.
// 2. Frameless Floating Composer morph (`enterFloating` / `exitFloating`):
//    - Measures the main window's Composer screen bounds and spawns a
//      frameless, transparent, shadowless BrowserWindow rendering the exact
//      real Composer component at that screen position.
//    - Fades the main window and glides the opaque Composer to bottom-centre
//      on the same animation clock. Resize only after reaching either destination.
//    - The six-dot button moves the window by screen deltas. The rest of
//      the title strip remains a native drag region.
//    - On exit (or unexpected close), glides the floating Composer back to
//      its saved home coordinates inside the main window, restores the main
//      window, notifies it (`live-control:floating-exited`), and closes the
//      floating window cleanly.
const { systemDarkArgument } = require("./system-appearance");

const BAR_WIDTH = 560;
const DEFAULT_HEIGHT = 76;
const MIN_HEIGHT = 64;
const MAX_HEIGHT = 340;
// The resting width follows the default chat column. The initial width comes from the editor.
const FLOATING_WIDTH = 900;
// Keep the floating BrowserWindow's CSS viewport strictly above PHONE_MAX_WIDTH
// (760px in apps/web/app/styles/base/phone.css) so desktop popovers and inputs
// NEVER switch to mobile touch-sheet geometry even when a narrow chat pane is
// detached. Extra horizontal room is 100% transparent around the exact-width box.
const MIN_DESKTOP_VIEWPORT_WIDTH = 780;
// Match the actual rendered floating Composer height (env row + LiveControlStrip
// + input + controls row) so initial mount causes zero height-resize flicker.
const FLOATING_DEFAULT_HEIGHT = 184;
const FLOATING_MAX_HEIGHT = 560;
// Pre-allocated transparent headroom for the 38px + 1px LiveControlStrip, the 120px the
// conversation adds to the box and the 12px the page keeps free above them, so that
// both open and close inside the floating BrowserWindow with 0 window resizes.
const LIVE_STRIP_HEADROOM = 172;
// Distance from the bottom of the floating BrowserWindow to the bottom edge of
// `.controlsRow`: `.stage` padding-bottom (12px) + `[data-composer-input-area]`
// padding-bottom (12px) = 24px CSS px.
const FLOATING_BOTTOM_INSET = 24;
const GUTTER = 24;
const BOTTOM_MARGIN = 18;
const MORPH_MS = 240; // --motion-slow
// Match the voice drawers that expand and fold after each glide.
const EXPAND_MS = 220;
const COLLAPSE_MS = 160;
// Keep the bar over the original editor until the host has painted the handoff.
const HOME_PAINT_TIMEOUT_MS = 250;
// Showing an Electron window can precede its first visible frame on a cold launch.
const COVER_PAINT_TIMEOUT_MS = 1500;
// Twice as often as a 60 Hz display draws, so that each picture finds a new position.
const FRAME_MS = 8;
// A moment in which the App was busy is not caught up in one leap.
const LONGEST_FRAME_MS = 24;
const READY_FALLBACK_MS = 12000;

function easeInOutCubic(t) {
  return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(2 - 2 * t, 3) / 2;
}

/** Call `draw` with the share of `durationMs` that is over, up to 1, and then `onDone`. */
function animate(win, durationMs, draw, onDone) {
  let last = performance.now();
  let elapsed = 0;
  const timer = setInterval(() => {
    if (!win || win.isDestroyed?.()) {
      clearInterval(timer);
      onDone?.();
      return;
    }
    const now = performance.now();
    elapsed += Math.min(LONGEST_FRAME_MS, now - last);
    last = now;
    const share = Math.min(1, elapsed / durationMs);
    draw(share);
    if (share >= 1) {
      clearInterval(timer);
      onDone?.();
    }
  }, FRAME_MS);
  return timer;
}

// Keep the app fade and translation together, even for a centred editor.
// The editor inside this transparent surface changes size only after arrival.
function animateComposer(win, from, to, durationMs, setProgress, onDone) {
  if (!win || win.isDestroyed?.() || durationMs <= 0) {
    if (win && !win.isDestroyed?.()) win.setBounds(to);
    setProgress(1);
    onDone?.();
    return null;
  }
  const dw = Math.abs(to.width - from.width);
  const dh = Math.abs(to.height - from.height);
  // When only x/y change (typical morph glide), use setPosition() on macOS so
  // CoreAnimation slides the existing IOSurface without reallocating the
  // transparent backing store on every frame (eliminates flicker & WindowServer lag).
  const positionOnly = dw < 2 && dh < 2 && typeof win.setPosition === "function";
  let shownX = null;
  let shownY = null;
  return animate(win, durationMs, (share) => {
    const p = easeInOutCubic(share);
    setProgress(p);
    const nextX = Math.round(from.x + (to.x - from.x) * p);
    const nextY = Math.round(from.y + (to.y - from.y) * p);
    if (positionOnly) {
      if (nextX === shownX && nextY === shownY) return;
      shownX = nextX;
      shownY = nextY;
      win.setPosition(nextX, nextY);
    } else {
      win.setBounds({
        x: nextX,
        y: nextY,
        width: Math.round(from.width + (to.width - from.width) * p),
        height: Math.round(from.height + (to.height - from.height) * p),
      });
    }
  }, onDone);
}

/** Whether the system has already allowed the App the microphone, so that opening it asks nothing. */
function systemMicrophoneGranted() {
  try {
    return require("electron").systemPreferences?.getMediaAccessStatus?.("microphone") === "granted";
  } catch {
    return false;
  }
}

/** Where Live Control can operate the desktop. */
const SUPPORTED_PLATFORMS = new Set(["darwin", "win32"]);

function createLiveControlBar({
  BrowserWindow,
  ipcMain,
  path,
  screen,
  uiOrigin,
  ownsPage = () => true,
  targetWindow = () => null,
  ensureMainWindow = null,
  // Sends to a window whose page may still be loading (quick-entry.js).
  deliver = async () => false,
  onCloseSession = null,
  // The bar opened or closed (the tray's check mark).
  onChange = null,
  // The system-wide shortcut of Settings → Keyboard shortcuts; `onShortcutRefused` hears of one another program holds.
  app = null,
  globalShortcut = null,
  onShortcutRefused = null,
  microphoneGranted = systemMicrophoneGranted,
  platform = process.platform,
  morphMs = MORPH_MS,
  readyFallbackMs = READY_FALLBACK_MS,
}) {
  let bar = null;
  let closingBar = null;
  let currentHeight = DEFAULT_HEIGHT;
  let currentZoom = 1;
  let floatingMode = false;
  let floatingRevealed = false;
  let glideStarted = false;
  let detailsRevealed = false;
  let reducedMotion = false;
  let floatingHandoff = null;
  // Keep file bytes out of the frequent microphone checks and text edits.
  let pendingFiles = null;
  let filesMounted = false;
  let homeMainWin = null;
  let restoringMainWin = null;
  let homeComposerBounds = null;
  let homeEditorWidth = 0;
  let editorWidth = 0;
  let homeExitNotified = false;
  // The home window is on screen again behind the bar, because a page in it is shown.
  let homeShown = false;
  // Other windows whose page started Live Control while the bar was open: they are told of its end too.
  const waitingPages = new Set();
  let activeMorphTimer = null;
  let movingComposerKey = null;
  let nextPaintId = 0;
  let pendingPaint = null;
  let readyFallbackTimer = null;
  let pendingReveal = null;
  let pendingResizeHeight = null;
  let exitingFloating = false;
  let registeredAccelerator = null;
  let refusedAccelerator = null;

  function isOpen() {
    return Boolean(bar && !bar.isDestroyed());
  }

  function clearMorphTimer() {
    if (activeMorphTimer) {
      clearInterval(activeMorphTimer);
      activeMorphTimer = null;
    }
  }

  // Keep fractional progress for a mid-flight reversal. Send only changes
  // in the displayed width, without resizing the native backing surface.
  function setEditorWidth(win, width) {
    const previous = Math.round(editorWidth);
    editorWidth = width;
    if (previous !== Math.round(width)) win.webContents.send("live-control:composer-width", Math.round(width));
  }

  function resizeEditor(win, to, duration, onDone) {
    const from = editorWidth;
    if (duration <= 0) {
      setEditorWidth(win, to);
      onDone();
      return;
    }
    // The voice drawers also need their full duration when the widths match.
    activeMorphTimer = animate(win, duration, (share) => {
      const p = 1 - Math.pow(1 - share, 3);
      setEditorWidth(win, from + (to - from) * p);
    }, () => {
      activeMorphTimer = null;
      onDone();
    });
  }

  // Only the originating editor is invisible while the opaque bar moves.
  // Keep it mounted so layout, drafts and pending file reads survive.
  function setMovingComposer(win, draftKey, paintId) {
    if (movingComposerKey === draftKey && !paintId) return;
    movingComposerKey = draftKey;
    if (win && !win.isDestroyed?.()) {
      win.webContents?.send?.("live-control:composer-motion", { draftKey, paintId });
    }
  }

  function cancelPaintWait() {
    if (pendingPaint) clearTimeout(pendingPaint.timer);
    pendingPaint = null;
  }

  function waitForPaint(win, timeout, ready) {
    const id = ++nextPaintId;
    const done = (painted) => {
      if (pendingPaint?.id !== id) return;
      cancelPaintWait();
      ready(painted);
    };
    pendingPaint = {
      id, sender: win.webContents, done,
      timer: setTimeout(() => done(false), timeout),
    };
    return id;
  }

  function paintHomeComposer(win, draftKey, ready) {
    if (movingComposerKey === draftKey || !win || win.isDestroyed?.()) {
      setMovingComposer(win, draftKey);
      ready(true);
      return;
    }
    const timeout = draftKey ? COVER_PAINT_TIMEOUT_MS : HOME_PAINT_TIMEOUT_MS;
    setMovingComposer(win, draftKey, waitForPaint(win, timeout, ready));
  }

  function clearReadyFallbackTimer() {
    if (readyFallbackTimer) {
      clearTimeout(readyFallbackTimer);
      readyFallbackTimer = null;
    }
  }

  function floatAbove(win) {
    // Electron's default process-type change briefly hides every app window
    // and the Dock icon, before the floating renderer has even started.
    if (platform === "darwin") {
      win.setVisibleOnAllWorkspaces?.(true, { visibleOnFullScreen: true, skipTransformProcessType: true });
    }
    if (platform === "win32") {
      // Above the border of the display (main/worker/display-overlays.js) and full-screen programs. Left out of
      // the pictures the model gets, which show what lies under the bar.
      win.setAlwaysOnTop(true, "screen-saver", 1);
      win.setContentProtection?.(true);
    } else {
      win.setAlwaysOnTop(true, "floating");
    }
  }

  function changed() {
    try { onChange?.(isOpen()); } catch { /* the bar does not depend on it */ }
    if (isOpen()) return;
    for (const page of waitingPages) {
      try { if (!page.isDestroyed?.()) page.send("live-control:floating-exited"); } catch { /* the window has closed */ }
    }
    waitingPages.clear();
  }

  /** A bar whose page crashed shows nothing and stops nothing: it closes, which ends the session. */
  function closeWhenCrashed(win) {
    win.webContents?.on?.("render-process-gone", () => {
      if (!win.isDestroyed?.()) win.destroy?.();
    });
  }

  function draftExitPayload() {
    if (!floatingHandoff) return undefined;
    const out = {};
    if (typeof floatingHandoff.draftKey === "string" && floatingHandoff.draftKey) {
      out.draftKey = floatingHandoff.draftKey;
    }
    if (typeof floatingHandoff.draftText === "string") {
      out.draftText = floatingHandoff.draftText;
    }
    if (floatingHandoff.reason) out.reason = floatingHandoff.reason;
    return Object.keys(out).length > 0 ? out : undefined;
  }

  function notifyHomeExited(win) {
    if (homeExitNotified || !win || win.isDestroyed?.()) return;
    homeExitNotified = true;
    const payload = draftExitPayload();
    if (payload) {
      win.webContents?.send?.("live-control:floating-exited", payload);
    } else {
      win.webContents?.send?.("live-control:floating-exited");
    }
  }

  function restoreHomeWindowImmediate() {
    const win = homeMainWin || restoringMainWin;
    setMovingComposer(win, null);
    homeMainWin = null;
    restoringMainWin = null;
    homeComposerBounds = null;
    if (!win || win.isDestroyed?.()) return;
    win.setOpacity?.(1);
    if (win.isMinimized?.()) win.restore();
    win.show?.();
    win.focus?.();
    notifyHomeExited(win);
  }

  function anchorBounds(area, width, height, zoom) {
    const winWidth = Math.round((width + GUTTER * 2) * zoom);
    const winHeight = Math.round((height + GUTTER * 2) * zoom);
    return {
      width: winWidth,
      height: winHeight,
      x: Math.round(area.x + (area.width - winWidth) / 2),
      y: Math.round(area.y + area.height - winHeight + GUTTER * zoom - BOTTOM_MARGIN),
    };
  }

  function open(event, options = {}) {
    if (!SUPPORTED_PLATFORMS.has(platform)) return false;
    if (isOpen()) {
      if (!floatingMode || floatingRevealed) bar.showInactive?.();
      return true;
    }
    floatingMode = false;
    const nearWin = event?.sender ? BrowserWindow.fromWebContents(event.sender) : targetWindow();
    const near = nearWin && !nearWin.isDestroyed?.() ? nearWin.getBounds() : null;
    const display = near ? screen.getDisplayMatching(near) : screen.getPrimaryDisplay();
    const area = display.workArea;
    currentZoom = Number(event?.sender?.getZoomFactor?.()) || 1;
    currentHeight = DEFAULT_HEIGHT;
    const bounds = anchorBounds(area, BAR_WIDTH, currentHeight, currentZoom);

    const query = new URLSearchParams();
    if (typeof options?.mode === "string" && options.mode) query.set("mode", options.mode);
    if (typeof options?.targetApp === "string" && options.targetApp) query.set("targetApp", options.targetApp);
    if (typeof options?.sessionId === "string" && options.sessionId.trim()) {
      query.set("sessionId", options.sessionId.trim());
    }
    const suffix = query.toString() ? `?${query.toString()}` : "";

    const win = new BrowserWindow({
      ...bounds,
      frame: false,
      transparent: true,
      resizable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      hasShadow: false,
      alwaysOnTop: true,
      show: false,
      webPreferences: {
        preload: path.join(__dirname, "..", "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
        additionalArguments: [
          "--openprogram-window-id=live-control-bar",
          "--openprogram-surface=live-control-bar",
          systemDarkArgument(),
        ],
      },
    });
    floatAbove(win);
    if (typeof win.setMenuBarVisibility === "function") win.setMenuBarVisibility(false);
    bar = win;
    changed();
    closeWhenCrashed(win);
    win.once("ready-to-show", () => {
      if (!win.isDestroyed()) {
        if (typeof win.showInactive === "function") win.showInactive();
        else win.show();
      }
    });
    win.on("closed", () => {
      if (bar === win) bar = null;
      if (closingBar === win) closingBar = null;
      changed();
      if (typeof onCloseSession === "function") {
        try { void onCloseSession(); } catch { /* best-effort cleanup */ }
      }
    });
    win.loadURL(`${uiOrigin()}/menu-overlay/live-control${suffix}`).catch(() => {});
    return true;
  }

  function enterFloating(event, options = {}) {
    if (!SUPPORTED_PLATFORMS.has(platform)) return false;
    if (isOpen()) {
      if (!floatingMode || floatingRevealed) bar.show?.();
      if (event?.sender && event.sender !== homeMainWin?.webContents) waitingPages.add(event.sender);
      return true;
    }
    clearMorphTimer();
    cancelPaintWait();
    clearReadyFallbackTimer();
    exitingFloating = false;
    floatingMode = true;
    pendingFiles = null;
    filesMounted = false;
    reducedMotion = options?.reducedMotion === true;
    floatingRevealed = false;
    glideStarted = false;
    detailsRevealed = false;
    homeExitNotified = false;
    homeShown = false;
    restoringMainWin = null;
    pendingResizeHeight = null;

    const mainWin = (event?.sender && typeof BrowserWindow.fromWebContents === "function"
      ? BrowserWindow.fromWebContents(event.sender)
      : null) || targetWindow();
    homeMainWin = mainWin && !mainWin.isDestroyed?.() ? mainWin : null;
    const mainBounds = homeMainWin ? homeMainWin.getBounds() : null;
    const display = mainBounds ? screen.getDisplayMatching(mainBounds) : screen.getPrimaryDisplay();
    const area = display.workArea;
    currentZoom = Number(event?.sender?.getZoomFactor?.()) || 1;

    const cb = options?.composerBounds;
    const cbHeight = cb && Number.isFinite(cb.height) && cb.height > 0 ? Math.ceil(cb.height) : 0;
    currentHeight = cbHeight > 0
      ? Math.max(FLOATING_DEFAULT_HEIGHT, Math.min(FLOATING_MAX_HEIGHT, cbHeight + LIVE_STRIP_HEADROOM))
      : FLOATING_DEFAULT_HEIGHT;

    // Keep a single transparent backing surface for both sizes. The renderer
    // interpolates the editor width while the native window only changes position.
    const maxBoxWidth = Math.max(1, Math.floor(area.width / currentZoom) - GUTTER * 2);
    const targetWidth = Math.min(maxBoxWidth, FLOATING_WIDTH);
    const exactBoxWidth = cb && Number.isFinite(cb.width) && cb.width > 0
      ? Math.min(maxBoxWidth, Math.round(cb.width))
      : targetWidth;
    const stageContentWidth = Math.max(exactBoxWidth, targetWidth, MIN_DESKTOP_VIEWPORT_WIDTH - GUTTER * 2);
    const targetBounds = anchorBounds(area, stageContentWidth, currentHeight, currentZoom);

    let startBounds = targetBounds;
    if (cb && Number.isFinite(cb.height)) {
      const contentBounds = homeMainWin?.getContentBounds?.() ?? mainBounds;
      const boxScreenLeft = contentBounds && Number.isFinite(cb.clientLeft)
        ? contentBounds.x + cb.clientLeft * currentZoom
        : Number.isFinite(cb.x)
          ? cb.x
          : null;
      const boxScreenBottom = contentBounds && Number.isFinite(cb.clientBottom)
        ? contentBounds.y + cb.clientBottom * currentZoom
        : contentBounds && Number.isFinite(cb.clientTop)
          ? contentBounds.y + (cb.clientTop + cb.height - 12) * currentZoom
          : Number.isFinite(cb.y)
            ? cb.y + (cb.height - 12) * currentZoom
            : null;
      if (boxScreenLeft !== null && boxScreenBottom !== null) {
        const sidePadPx = Math.round(((stageContentWidth - exactBoxWidth) / 2 + GUTTER) * currentZoom);
        const bottomInsetPx = Math.round(FLOATING_BOTTOM_INSET * currentZoom);
        const winW = targetBounds.width;
        const winH = targetBounds.height;
        startBounds = {
          x: Math.round(boxScreenLeft - sidePadPx),
          y: Math.round(boxScreenBottom + bottomInsetPx - winH),
          width: winW,
          height: winH,
        };
      }
    }
    homeComposerBounds = { ...startBounds };
    homeEditorWidth = editorWidth = exactBoxWidth;

    const sessionId = typeof options?.sessionId === "string" ? options.sessionId.trim() : "";
    const draftKey = typeof options?.draftKey === "string" ? options.draftKey.trim() : "";
    floatingHandoff = {
      sessionId,
      draftKey: draftKey || sessionId || "",
      draftText: typeof options?.draftText === "string" ? options.draftText : "",
      pendingProjectId: typeof options?.pendingProjectId === "string" ? options.pendingProjectId : null,
      composerSettings: options?.composerSettings && typeof options.composerSettings === "object"
        ? options.composerSettings
        : null,
      // The App window it was started from: pages open there.
      windowId: typeof options?.windowId === "string" ? options.windowId : "",
      minHeight: currentHeight,
      targetWidth,
    };

    const query = new URLSearchParams();
    if (sessionId) query.set("sessionId", sessionId);
    if (draftKey && draftKey !== sessionId) query.set("draftKey", draftKey);
    query.set("width", String(exactBoxWidth));
    const suffix = query.toString() ? `?${query.toString()}` : "";

    const win = new BrowserWindow({
      ...startBounds,
      frame: false,
      transparent: true,
      resizable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      hasShadow: false,
      alwaysOnTop: true,
      show: false,
      webPreferences: {
        preload: path.join(__dirname, "..", "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
        // Keep rAF running at full 60fps while `show: false` so the floating
        // Composer hydrates, paints 2x rAF, and fires `floating-ready` quickly.
        backgroundThrottling: false,
        additionalArguments: [
          "--openprogram-window-id=live-control-bar",
          "--openprogram-surface=live-control-bar",
          systemDarkArgument(),
        ],
      },
    });
    win.webContents?.setZoomFactor?.(currentZoom);
    win.webContents?.on?.("dom-ready", () => {
      if (!win.isDestroyed?.()) win.webContents?.setZoomFactor?.(currentZoom);
    });
    floatAbove(win);
    if (typeof win.setMenuBarVisibility === "function") win.setMenuBarVisibility(false);
    bar = win;
    changed();
    closeWhenCrashed(win);

    // If the user brings the app back from the Dock, restore its editor too.
    const onHomeShown = () => {
      if (bar !== win || exitingFloating || mainWin !== homeMainWin) return;
      homeShown = true;
      setMovingComposer(mainWin, null);
    };
    const revealFloatingWindow = () => {
      if (floatingRevealed || bar !== win || win.isDestroyed?.() || exitingFloating) {
        return;
      }
      floatingRevealed = true;
      pendingReveal = null;
      clearReadyFallbackTimer();
      win.webContents?.setZoomFactor?.(currentZoom);
      // AppKit may move the transparent padding above the Dock on show.
      // Align the window before its first visible frame, while the original
      // editor still covers the entire loading interval.
      win.setOpacity?.(platform === "darwin" ? 0 : 1);
      if (typeof win.show === "function") win.show();
      else win.showInactive?.();
      if (platform === "darwin") {
        const shown = win.getBounds();
        if (shown.x !== startBounds.x || shown.y !== startBounds.y) {
          win.setPosition(startBounds.x, startBounds.y);
        }
        win.setOpacity?.(1);
      }
      const main = homeMainWin;
      const glide = (painted) => {
        if (bar !== win || win.isDestroyed?.() || exitingFloating) return;
        if (!painted) return exitFloating();
        glideStarted = true;
        const duration = reducedMotion ? 0 : morphMs;
        activeMorphTimer = animateComposer(win, startBounds, targetBounds, duration, (p) => {
          if (main && !main.isDestroyed?.() && !homeShown) main.setOpacity?.(1 - p);
        }, () => {
          activeMorphTimer = null;
          if (bar !== win || exitingFloating || win.isDestroyed?.()) return;
          if (main && !main.isDestroyed?.() && !homeShown) {
            main.hide?.();
            main.setOpacity?.(1);
            main.once?.("show", onHomeShown);
          }
          // Pin the current width before opening the voice strip. The React
          // reveal must not jump straight to the final layout.
          detailsRevealed = true;
          if (targetWidth !== exactBoxWidth) win.webContents.send("live-control:composer-width", exactBoxWidth);
          win.webContents.send("live-control:floating-revealed");
          resizeEditor(win, targetWidth, Math.min(duration, EXPAND_MS), () => {
            if (bar !== win || exitingFloating || pendingResizeHeight === null) return;
            const deferred = pendingResizeHeight;
            pendingResizeHeight = null;
            resize(deferred);
          });
        });
      };
      // A pre-show paint proves layout, not visibility. Keep the original in
      // place until this specific window confirms a frame after show().
      const paintId = waitForPaint(win, COVER_PAINT_TIMEOUT_MS, (covered) => {
        if (bar !== win || win.isDestroyed?.() || exitingFloating) return;
        if (!covered || win.isVisible?.() === false) return exitFloating();
        if (!reducedMotion && morphMs > 0 && main && !homeShown && floatingHandoff?.draftKey) {
          paintHomeComposer(main, floatingHandoff.draftKey, glide);
        } else glide(true);
      });
      win.webContents.send("live-control:floating-shown", paintId);
    };
    pendingReveal = revealFloatingWindow;

    // Electron can report ready-to-show for the empty Suspense shell. Only
    // the renderer can confirm an editor was painted. Never show it on timeout.
    const cancelUnpainted = () => {
      if (bar !== win || floatingRevealed || exitingFloating || win.isDestroyed?.()) return;
      exitFloating();
    };
    readyFallbackTimer = setTimeout(cancelUnpainted, readyFallbackMs);
    readyFallbackTimer.unref?.();
    win.once("ready-to-show", () => {
      if (!win.isDestroyed?.()) win.webContents?.setZoomFactor?.(currentZoom);
    });

    win.on("closed", () => {
      const unexpected = !exitingFloating;
      mainWin?.removeListener?.("show", onHomeShown);
      clearMorphTimer();
      cancelPaintWait();
      clearReadyFallbackTimer();
      if (pendingReveal === revealFloatingWindow) pendingReveal = null;
      if (bar === win) bar = null;
      if (closingBar === win) closingBar = null;
      changed();
      floatingMode = false;
      pendingFiles = null;
      if (!floatingRevealed) floatingHandoff = null;
      floatingRevealed = false;
      exitingFloating = false;
      pendingResizeHeight = null;
      restoreHomeWindowImmediate();
      floatingHandoff = null;
      if (unexpected && typeof onCloseSession === "function") {
        try { void onCloseSession(); } catch { /* best-effort cleanup */ }
      }
    });

    win.loadURL(`${uiOrigin()}/menu-overlay/live-composer${suffix}`).catch(cancelUnpainted);
    return true;
  }

  function exitFloating(payload = null) {
    if (payload && typeof payload === "object") {
      floatingHandoff = {
        ...(floatingHandoff || {}),
        ...(typeof payload.draftKey === "string" && payload.draftKey ? { draftKey: payload.draftKey } : {}),
        ...(typeof payload.draftText === "string" ? { draftText: payload.draftText } : {}),
        ...(typeof payload.reason === "string" ? { reason: payload.reason } : {}),
      };
    }
    if (!isOpen()) {
      restoreHomeWindowImmediate();
      return true;
    }
    if (exitingFloating) {
      return true;
    }
    exitingFloating = true;
    clearMorphTimer();
    cancelPaintWait();
    clearReadyFallbackTimer();
    pendingReveal = null;
    const win = bar;

    // The tray, shortcut, home menu and floating editor share one stop.
    // End audio now, independently of the return and drawer animations.
    win.webContents.send("live-control:floating-returning");
    try { void onCloseSession?.(); } catch { /* the window must still close */ }

    // If exit was triggered before the floating window ever revealed, the main
    // window is still visible at full opacity — notify and close immediately.
    if (!floatingRevealed) {
      // Edits made in the main window while loading are newer than the handoff.
      floatingHandoff = null;
      const mainToKeep = homeMainWin;
      homeMainWin = null;
      homeComposerBounds = null;
      if (mainToKeep && !mainToKeep.isDestroyed?.()) {
        mainToKeep.setOpacity?.(1);
        notifyHomeExited(mainToKeep);
      }
      bar = null;
      if (win && !win.isDestroyed?.()) {
        closingBar = win;
        win.close();
      }
      return true;
    }

    // Paint the draft beneath the returning bar now. Its editor and file
    // readers are still active until the transition actually finishes.
    const draft = draftExitPayload();
    if (draft?.draftKey && typeof draft.draftText === "string" && !homeMainWin?.isDestroyed?.()) {
      homeMainWin?.webContents?.send?.("live-control:handoff-draft", {
        draftKey: draft.draftKey, draftText: draft.draftText,
      });
    }

    const from = win.getBounds();
    const to = homeComposerBounds
      ? {
          x: homeComposerBounds.x,
          y: homeComposerBounds.y + (homeComposerBounds.height - from.height),
          width: from.width,
          height: from.height,
        }
      : from;

    const winToRestore = homeMainWin && !homeMainWin.isDestroyed?.() ? homeMainWin : null;
    homeMainWin = null;
    homeComposerBounds = null;
    const finish = () => {
      notifyHomeExited(winToRestore);
      restoringMainWin = null;
      if (winToRestore && !winToRestore.isDestroyed?.()) {
        winToRestore.setOpacity?.(1);
        winToRestore.focus?.();
      }
      if (bar === win) bar = null;
      if (win && !win.isDestroyed?.()) {
        closingBar = win;
        win.close();
      }
    };

    // Keep the current opacity if the direction changes during entry.
    const shown = homeShown ? 1 : winToRestore?.isVisible?.() ? winToRestore.getOpacity?.() ?? 1 : 0;
    const duration = reducedMotion || !glideStarted ? 0 : morphMs;
    if (winToRestore) {
      restoringMainWin = winToRestore;
      winToRestore.setOpacity?.(shown);
      if (winToRestore.isMinimized?.()) winToRestore.restore();
      if (typeof winToRestore.showInactive === "function") winToRestore.showInactive();
      else winToRestore.show?.();
    }
    activeMorphTimer = animateComposer(win, from, to, duration, (p) => {
      if (winToRestore && !winToRestore.isDestroyed?.() && shown < 1) {
        winToRestore.setOpacity?.(shown + (1 - shown) * p);
      }
    }, () => {
      activeMorphTimer = null;
      if (bar !== win || win.isDestroyed?.()) return;
      // Hold the displayed width while travelling, even if interrupted in
      // the middle of expansion. Collapse at the original centre and bottom.
      win.webContents.send("live-control:floating-exiting");
      resizeEditor(win, homeEditorWidth, detailsRevealed ? Math.min(duration, COLLAPSE_MS) : 0, () => {
        paintHomeComposer(winToRestore, null, finish);
      });
    });
    return true;
  }

  function close() {
    if (floatingMode && isOpen()) {
      return exitFloating();
    }
    const win = bar;
    bar = null;
    if (win && !win.isDestroyed()) {
      closingBar = win;
      win.close();
    } else if (typeof onCloseSession === "function") {
      try { void onCloseSession(); } catch { /* best-effort cleanup */ }
    }
    return true;
  }

  function toggle(event, options) {
    if (!SUPPORTED_PLATFORMS.has(platform)) return false;
    if (isOpen()) {
      close();
      return false;
    }
    open(event, options);
    return true;
  }

  /**
   * Start Live Control in the conversation the main window shows, or end it:
   * the tray's item and the shortcut. The session ends at once, before the
   * bar has gone back to its place.
   */
  async function startOrStop() {
    if (!SUPPORTED_PLATFORMS.has(platform)) return false;
    if (isOpen()) {
      if (!floatingMode) {
        try { void onCloseSession?.(); } catch { /* the closing window ends it too */ }
      }
      close();
      return false;
    }
    const context = await ensureMainWindow?.();
    return deliver(context?.win, "live-control:toggle-inline");
  }

  function registerShortcut(accelerator) {
    if (registeredAccelerator) {
      try { globalShortcut?.unregister(registeredAccelerator); } catch { /* released by the system */ }
    }
    registeredAccelerator = null;
    if (!accelerator || !globalShortcut) return false;
    try {
      if (globalShortcut.register(accelerator, () => { void startOrStop().catch(() => {}); })) {
        registeredAccelerator = accelerator;
        refusedAccelerator = null;
        return true;
      }
    } catch { /* a key Electron cannot register */ }
    if (refusedAccelerator !== accelerator) {
      refusedAccelerator = accelerator;
      onShortcutRefused?.(accelerator);
    }
    return false;
  }
  app?.on?.("will-quit", () => registerShortcut(null));

  function resize(height) {
    if (!isOpen()) return false;
    const numeric = Number(height);
    if (!Number.isFinite(numeric)) return false;
    const maxH = floatingMode ? FLOATING_MAX_HEIGHT : MAX_HEIGHT;
    const clamped = Math.max(MIN_HEIGHT, Math.min(maxH, Math.round(numeric)));
    // Never fight the morph glide with concurrent setBounds() calls — apply once settled.
    if (activeMorphTimer || pendingPaint || exitingFloating || (floatingMode && !floatingRevealed)) {
      pendingResizeHeight = clamped;
      return true;
    }
    if (Math.abs(clamped - currentHeight) < 2) return true;
    currentHeight = clamped;
    const oldBounds = bar.getBounds();
    const newWinHeight = Math.round((currentHeight + GUTTER * 2) * currentZoom);
    if (Math.abs(newWinHeight - oldBounds.height) < 2) return true;
    const newY = Math.round(oldBounds.y + oldBounds.height - newWinHeight);
    bar.setBounds({ x: oldBounds.x, y: newY, width: oldBounds.width, height: newWinHeight });
    return true;
  }

  function openSession(sessionId) {
    const sid = typeof sessionId === "string" ? sessionId.trim() : "";
    if (!sid) return false;
    const existing = typeof targetWindow === "function" ? targetWindow() : null;
    if (existing && !existing.isDestroyed?.()) {
      if (existing.isMinimized?.()) existing.restore();
      existing.show?.();
      existing.focus?.();
      existing.webContents?.send?.("live-control:open-session", { sessionId: sid });
      return true;
    }
    if (typeof ensureMainWindow === "function") {
      // The gate resolves to the window's context, `{ win, ... }`.
      return Promise.resolve(ensureMainWindow())
        .then((context) => deliver(context?.win, "live-control:open-session", { sessionId: sid }))
        .catch(() => false);
    }
    return false;
  }

  /** Show the window whose page Live Control opened, behind the bar; the keyboard stays where it is. */
  function showPage(event) {
    if (!isOpen() || exitingFloating) return false;
    const win = BrowserWindow.fromWebContents?.(event.sender);
    if (!win || win.isDestroyed?.()) return false;
    if (win === homeMainWin) {
      homeShown = true;
      setMovingComposer(win, null);
      win.setOpacity?.(1);
    }
    if (win.isMinimized?.()) win.restore();
    win.showInactive?.();
    return true;
  }

  const fromBar = (event) => Boolean(isOpen() && event?.sender === bar.webContents);
  const ownsSender = (event) => Boolean(
    fromBar(event)
    || (closingBar && !closingBar.isDestroyed() && event?.sender === closingBar.webContents)
  );

  ipcMain.handle("live-control:open-bar", (event, options) => {
    if (!ownsPage(event)) return false;
    return open(event, options);
  });
  ipcMain.handle("live-control:enter-floating", (event, options) => {
    if (!ownsPage(event)) return false;
    return enterFloating(event, options);
  });
  ipcMain.handle("live-control:exit-floating", (event, payload) => {
    if (!ownsPage(event) && !fromBar(event)) return false;
    return exitFloating(payload);
  });
  ipcMain.handle("live-control:get-handoff", (event) => {
    if (!fromBar(event)) return null;
    return floatingHandoff ? { ...floatingHandoff, microphoneGranted: microphoneGranted() } : null;
  });
  ipcMain.handle("live-control:toggle", (event, options) => {
    if (!ownsPage(event)) return false;
    return toggle(event, options);
  });
  ipcMain.handle("live-control:is-open", (event) => {
    if (!ownsPage(event) && !fromBar(event)) return false;
    return isOpen();
  });
  ipcMain.handle("live-control:open-session", (event, sessionId) => {
    if (!ownsPage(event) && !fromBar(event)) return false;
    return openSession(sessionId);
  });
  ipcMain.handle("live-control:show-page", (event) => {
    if (!ownsPage(event) || fromBar(event)) return false;
    return showPage(event);
  });
  ipcMain.on("live-control:composer-painted", (event, paintId) => {
    if (pendingPaint && event.sender === pendingPaint.sender && pendingPaint.id === paintId) {
      pendingPaint.done(true);
    }
  });
  ipcMain.on("live-control:floating-ready", (event) => {
    if (!fromBar(event)) return;
    pendingReveal?.();
  });
  ipcMain.handle("live-control:take-handoff-files", (event) => {
    if (!fromBar(event) || !floatingHandoff) return null;
    filesMounted = true;
    const files = pendingFiles;
    pendingFiles = null;
    return files;
  });
  ipcMain.on("live-control:sync-draft", (event, payload) => {
    if (!payload || !floatingHandoff || !isOpen() || payload.draftKey !== floatingHandoff.draftKey) return;
    // The home pane owns edits while the bar loads. Once shown the bar
    // owns them until it closes, including during the return animation.
    const fromHome = !exitingFloating && homeMainWin
      && event.sender === homeMainWin.webContents && ownsPage(event);
    if (!fromHome && !(floatingRevealed && fromBar(event))) return;
    const receiver = fromHome ? bar : (homeMainWin || restoringMainWin);
    if (!receiver || receiver.isDestroyed?.()) return;
    const { draftKey, draftText, files } = payload;
    if (files && Array.isArray(files.images) && Array.isArray(files.docs)) {
      // A read begun at home may finish after the user has edited files
      // in the bar. It can only complete placeholders that still exist.
      if (fromHome && floatingRevealed) {
        receiver.webContents.send("live-control:handoff-files", { draftKey, files, pendingOnly: true });
        return;
      }
      if (fromHome && !filesMounted) pendingFiles = { draftKey, files };
      else receiver.webContents.send("live-control:handoff-files", { draftKey, files });
    }
    if (typeof draftText !== "string" || (fromHome && floatingRevealed)) return;
    floatingHandoff.draftText = draftText;
    if (fromHome || exitingFloating) {
      receiver.webContents.send("live-control:handoff-draft", { draftKey, draftText });
    }
  });
  ipcMain.on("live-control:close-bar", (event) => {
    if (!ownsPage(event) && !fromBar(event)) return;
    close();
  });
  ipcMain.on("live-control:move-bar-by", (event, dx, dy, gripX, gripY, origin) => {
    if (!fromBar(event) || !floatingMode || !detailsRevealed || exitingFloating) return;
    const frame = event.senderFrame;
    if (!frame || frame !== event.sender.mainFrame || frame.url.split(/[?#]/, 1)[0] !== `${uiOrigin()}/menu-overlay/live-composer`) return;
    if (![dx, dy].every(Number.isSafeInteger) || ![gripX, gripY].every(Number.isFinite)) return;
    const bounds = bar.getBounds();
    const x = Math.round(gripX * currentZoom);
    const y = Math.round(gripY * currentZoom);
    if (x < 0 || y < 0 || x > bounds.width || y > bounds.height) return;
    // Keep the grab button reachable on the destination display. The window
    // itself may straddle screens, including those with negative coordinates.
    // Use the original screen position throughout a drag. Reapplying deltas
    // to clamped positions loses slow movement at the edge of each display.
    const start = origin === undefined ? bounds : origin;
    if (!start || ![start.x, start.y].every(Number.isSafeInteger)) return;
    const point = { x: start.x + x + dx, y: start.y + y + dy };
    if (Math.abs(point.x) > 0x7fffffff || Math.abs(point.y) > 0x7fffffff) return;
    const area = screen.getDisplayNearestPoint(point).workArea;
    const inset = Math.ceil(12 * currentZoom); // half the 24px grip
    const left = Math.max(area.x + inset, Math.min(area.x + area.width - inset, point.x)) - x;
    const top = Math.max(area.y + inset, Math.min(area.y + area.height - inset, point.y)) - y;
    if (left !== bounds.x || top !== bounds.y) bar.setPosition(left, top);
  });
  ipcMain.on("live-control:resize-bar", (event, height) => {
    if (!fromBar(event)) return;
    resize(height);
  });

  return {
    open, enterFloating, exitFloating, close, toggle, resize, isOpen, openSession, ownsSender, registerShortcut, startOrStop,
  };
}

module.exports = {
  BAR_WIDTH,
  DEFAULT_HEIGHT,
  MIN_HEIGHT,
  MAX_HEIGHT,
  FLOATING_WIDTH,
  MIN_DESKTOP_VIEWPORT_WIDTH,
  FLOATING_DEFAULT_HEIGHT,
  FLOATING_MAX_HEIGHT,
  LIVE_STRIP_HEADROOM,
  FLOATING_BOTTOM_INSET,
  GUTTER,
  MORPH_MS,
  createLiveControlBar,
};
