// Frameless transparent floating Composer / Live Control window (macOS and Windows).
//
// Supports two lifecycles:
// 1. Legacy HUD (`open` / `toggle` / `close`) kept for compatibility.
// 2. Frameless Floating Composer morph (`enterFloating` / `exitFloating`):
//    - Measures the main window's Composer screen bounds and spawns a
//      frameless, transparent, shadowless BrowserWindow rendering the exact
//      real `<Composer floatingMode />` component at that screen position.
//    - Hides the main window so 95% of the desktop belongs to the target app,
//      gliding the frameless Composer cleanly to bottom-center.
//    - The user can drag the frameless Composer anywhere on any display via
//      its `-webkit-app-region: drag` grip.
//    - On exit (or unexpected close), glides the floating Composer back to
//      its saved home coordinates inside the main window, restores the main
//      window, notifies it (`live-control:floating-exited`), and closes the
//      floating window cleanly.
const { systemDarkArgument } = require("./system-appearance");

const BAR_WIDTH = 560;
const DEFAULT_HEIGHT = 76;
const MIN_HEIGHT = 64;
const MAX_HEIGHT = 340;
// Match --chat-column-max (900px) so the floating Composer never shrinks
// relative to the main window's Composer.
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
// Pre-allocated transparent headroom for the 38px + 1px LiveControlStrip, the 88px the
// conversation adds to the box and the 12px the page keeps free above them, so that
// both open and close inside the floating BrowserWindow with 0 window resizes.
const LIVE_STRIP_HEADROOM = 140;
// Distance from the bottom of the floating BrowserWindow to the bottom edge of
// `.controlsRow`: `.stage` padding-bottom (12px) + `[data-composer-input-area]`
// padding-bottom (12px) = 24px CSS px.
const FLOATING_BOTTOM_INSET = 24;
const GUTTER = 24;
const BOTTOM_MARGIN = 18;
const MORPH_MS = 320;
const FADE_MS = 200;
// What a window shows is on screen a few frames after `show()`. A glide that began before would start with a jump.
const REVEAL_SETTLE_MS = 50;
// Twice as often as a 60 Hz display draws, so that each picture finds a new position.
const FRAME_MS = 8;
// A moment in which the App was busy is not caught up in one leap.
const LONGEST_FRAME_MS = 24;
const READY_FALLBACK_MS = 2200;

function easeOutCubic(t) {
  return 1 - Math.pow(1 - t, 3);
}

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

function animateWindowOpacity(win, from, to, durationMs, onDone) {
  if (!win || win.isDestroyed?.()) {
    onDone?.();
    return null;
  }
  if (typeof win.setOpacity !== "function" || durationMs <= 0 || Math.abs(to - from) < 0.01) {
    if (typeof win.setOpacity === "function") win.setOpacity(to);
    onDone?.();
    return null;
  }
  win.setOpacity(from);
  return animate(win, durationMs, (share) => {
    win.setOpacity(Math.max(0, Math.min(1, from + (to - from) * easeOutCubic(share))));
  }, onDone);
}

function animateWindowBounds(win, from, to, durationMs, onDone) {
  if (!win || win.isDestroyed?.() || durationMs <= 0) {
    if (win && !win.isDestroyed?.()) win.setBounds(to);
    onDone?.();
    return null;
  }
  const dx = Math.abs(to.x - from.x);
  const dy = Math.abs(to.y - from.y);
  const dw = Math.abs(to.width - from.width);
  const dh = Math.abs(to.height - from.height);
  if (dx < 2 && dy < 2 && dw < 2 && dh < 2) {
    win.setBounds(to);
    onDone?.();
    return null;
  }
  // When only x/y change (typical morph glide), use setPosition() on macOS so
  // CoreAnimation slides the existing IOSurface without reallocating the
  // transparent backing store on every frame (eliminates flicker & WindowServer lag).
  const positionOnly = dw < 2 && dh < 2 && typeof win.setPosition === "function";
  let shownX = null;
  let shownY = null;
  return animate(win, durationMs, (share) => {
    const p = easeInOutCubic(share);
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
  fadeMs = FADE_MS,
  readyFallbackMs = READY_FALLBACK_MS,
}) {
  let bar = null;
  let closingBar = null;
  let currentHeight = DEFAULT_HEIGHT;
  let currentZoom = 1;
  let floatingMode = false;
  let floatingRevealed = false;
  let floatingHandoff = null;
  let homeMainWin = null;
  let restoringMainWin = null;
  let homeComposerBounds = null;
  let homeExitNotified = false;
  // The home window is on screen again behind the bar, because a page in it is shown.
  let homeShown = false;
  // Other windows whose page started Live Control while the bar was open: they are told of its end too.
  const waitingPages = new Set();
  let activeMorphTimer = null;
  let activeFadeTimer = null;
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

  function clearFadeTimer() {
    if (activeFadeTimer) {
      clearInterval(activeFadeTimer);
      activeFadeTimer = null;
    }
  }

  function clearReadyFallbackTimer() {
    if (readyFallbackTimer) {
      clearTimeout(readyFallbackTimer);
      readyFallbackTimer = null;
    }
  }

  function floatAbove(win) {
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
      if (typeof bar.showInactive === "function") bar.showInactive();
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
    if (platform === "darwin" && typeof win.setVisibleOnAllWorkspaces === "function") {
      win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
    }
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
      if (typeof bar.show === "function") bar.show();
      if (event?.sender && event.sender !== homeMainWin?.webContents) waitingPages.add(event.sender);
      return true;
    }
    clearMorphTimer();
    clearFadeTimer();
    clearReadyFallbackTimer();
    exitingFloating = false;
    floatingMode = true;
    floatingRevealed = false;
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

    const maxBoxWidth = Math.max(
      FLOATING_WIDTH,
      Math.floor(area.width / currentZoom) - GUTTER * 2,
    );
    const exactBoxWidth = cb && Number.isFinite(cb.width) && cb.width >= 320
      ? Math.min(maxBoxWidth, Math.round(cb.width))
      : Math.min(maxBoxWidth, FLOATING_WIDTH);
    // Ensure the BrowserWindow's CSS viewport stays >= MIN_DESKTOP_VIEWPORT_WIDTH
    // so @media (max-width: 760px) phone styles NEVER trigger on desktop.
    const stageContentWidth = Math.max(exactBoxWidth, MIN_DESKTOP_VIEWPORT_WIDTH - GUTTER * 2);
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
    if (platform === "darwin" && typeof win.setVisibleOnAllWorkspaces === "function") {
      win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
    }
    if (typeof win.setMenuBarVisibility === "function") win.setMenuBarVisibility(false);
    bar = win;
    changed();
    closeWhenCrashed(win);

    const revealFloatingWindow = () => {
      if (floatingRevealed || bar !== win || win.isDestroyed?.() || exitingFloating) {
        return;
      }
      floatingRevealed = true;
      pendingReveal = null;
      clearReadyFallbackTimer();
      win.webContents?.setZoomFactor?.(currentZoom);
      win.setOpacity?.(1);
      if (typeof win.show === "function") win.show();
      else win.showInactive?.();
      const glide = () => {
        // Smoothly fade out the main window underneath while the floating
        // Composer stays 100% continuous & opaque in place, then hide it and
        // restore opacity=1 for future re-entry.
        const mainToFade = homeMainWin;
        if (mainToFade && !mainToFade.isDestroyed?.()) {
          clearFadeTimer();
          activeFadeTimer = animateWindowOpacity(mainToFade, 1, 0, fadeMs, () => {
            activeFadeTimer = null;
            if (homeMainWin === mainToFade && !mainToFade.isDestroyed?.() && !exitingFloating) {
              mainToFade.hide?.();
              mainToFade.setOpacity?.(1);
            }
          });
        }

        activeMorphTimer = animateWindowBounds(win, startBounds, targetBounds, morphMs, () => {
          activeMorphTimer = null;
          // LiveControlStrip expands into the pre-allocated headroom, with no window resize: the page draws one thing
          // while the window stands still.
          if (!win.isDestroyed?.()) win.webContents?.send?.("live-control:floating-revealed");
          if (pendingResizeHeight !== null) {
            const deferred = pendingResizeHeight;
            pendingResizeHeight = null;
            resize(deferred);
          }
        });
      };
      // Until then it lies on the main window's Composer and looks the same.
      if (morphMs > 0) activeMorphTimer = setTimeout(glide, REVEAL_SETTLE_MS);
      else glide();
    };
    pendingReveal = revealFloatingWindow;

    // Do NOT reveal or hide homeMainWin on `ready-to-show` — Next.js App Router
    // fires `ready-to-show` on the empty Suspense shell before React hydration
    // and session settings finish. Arm only a safety fallback timer here;
    // normal reveal happens on `live-control:floating-ready`.
    win.once("ready-to-show", () => {
      if (win.isDestroyed?.() || floatingRevealed || exitingFloating) return;
      clearReadyFallbackTimer();
      readyFallbackTimer = setTimeout(() => {
        readyFallbackTimer = null;
        revealFloatingWindow();
      }, readyFallbackMs);
    });

    win.on("closed", () => {
      clearMorphTimer();
      clearFadeTimer();
      clearReadyFallbackTimer();
      if (pendingReveal === revealFloatingWindow) pendingReveal = null;
      if (bar === win) bar = null;
      if (closingBar === win) closingBar = null;
      changed();
      floatingMode = false;
      floatingRevealed = false;
      exitingFloating = false;
      pendingResizeHeight = null;
      restoreHomeWindowImmediate();
      floatingHandoff = null;
      if (typeof onCloseSession === "function") {
        try { void onCloseSession(); } catch { /* best-effort cleanup */ }
      }
    });

    win.loadURL(`${uiOrigin()}/menu-overlay/live-composer${suffix}`).catch(() => {});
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
    clearFadeTimer();
    clearReadyFallbackTimer();
    pendingReveal = null;
    const win = bar;

    // If exit was triggered before the floating window ever revealed, the main
    // window is still visible at full opacity — notify and close immediately.
    if (!floatingRevealed) {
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

    // Collapse LiveControlStrip cleanly during the glide back so the floating
    // Composer arrives at `homeComposerBounds` pixel-identical to the main window.
    win.webContents?.send?.("live-control:floating-exiting");
    // Deliver final draft & exit state to main window BEFORE revealing it so
    // its Composer already matches pixel-for-pixel when it fades back in.
    notifyHomeExited(homeMainWin);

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
    let waits = winToRestore ? 2 : 1;
    const oneIsOver = () => {
      waits -= 1;
      if (waits > 0) return;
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

    if (winToRestore) {
      restoringMainWin = winToRestore;
      // The main window comes back underneath the floating one (`alwaysOnTop: "floating"`) at opacity 0, so that it is
      // drawn by the time it fades in, in the second half of the glide. The floating Composer stays on top and never
      // blinks. A window already shown for a page, or not yet faded out, goes on from what it shows.
      const shown = homeShown ? 1 : winToRestore.isVisible?.() ? winToRestore.getOpacity?.() ?? 0 : 0;
      winToRestore.setOpacity?.(shown);
      if (winToRestore.isMinimized?.()) winToRestore.restore();
      if (typeof winToRestore.showInactive === "function") winToRestore.showInactive();
      else winToRestore.show?.();
      const fadeIn = () => {
        activeFadeTimer = animateWindowOpacity(winToRestore, shown, 1, fadeMs, () => {
          activeFadeTimer = null;
          oneIsOver();
        });
      };
      if (morphMs > 0) activeFadeTimer = setTimeout(fadeIn, morphMs / 2);
      else fadeIn();
    }
    activeMorphTimer = animateWindowBounds(win, from, to, morphMs, () => {
      activeMorphTimer = null;
      oneIsOver();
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
      try { void onCloseSession?.(); } catch { /* the closing window ends it too */ }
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
    if (activeMorphTimer || exitingFloating) {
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
      clearFadeTimer();
      win.setOpacity?.(1);
      homeShown = true;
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
  ipcMain.on("live-control:floating-ready", (event) => {
    if (!fromBar(event)) return;
    pendingReveal?.();
  });
  ipcMain.on("live-control:sync-draft", (event, payload) => {
    if (!fromBar(event) || !payload || typeof payload !== "object") return;
    floatingHandoff = {
      ...(floatingHandoff || {}),
      ...(typeof payload.draftKey === "string" && payload.draftKey ? { draftKey: payload.draftKey } : {}),
      ...(typeof payload.draftText === "string" ? { draftText: payload.draftText } : {}),
    };
  });
  ipcMain.on("live-control:close-bar", (event) => {
    if (!ownsPage(event) && !fromBar(event)) return;
    close();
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
  FADE_MS,
  createLiveControlBar,
};
