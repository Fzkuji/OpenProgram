"use strict";

// What Live Control draws on the screen under Windows: a border around the
// display it works on for as long as a session is on, the hints the model
// draws, and the agent cursor. Each lies in a transparent click-through
// window that covers one display; a display gets its window when there is
// something to draw on it. The page is the one main/worker/agent-control.js
// feeds on macOS (menu-overlay/agent-control).
//
// The session reports physical pixels of the whole desktop, as Windows counts
// them. Every display has its own scaling factor, so a point is converted
// with the display it lies on.
//
// The windows are left out of screenshots and recordings: the model reads the
// screen, not the hints it drew there.

const { COMPANION_STATES, FADE_MS, finite, rect, sanitizeAnnotations } = require("./agent-control");
const { systemDarkArgument } = require("../windows/system-appearance");

const SESSION_PREFIX = "lc_";
const MAX_SEEN = 64;

const contains = (frame, x, y) => x >= frame.x && x < frame.x + frame.width && y >= frame.y && y < frame.y + frame.height;

function createDisplayOverlays({ BrowserWindow, nativeTheme, screen, overlayUiOrigin, path, setTimeout, clearTimeout }) {
  const overlays = new Map(); // display id -> { win, ready, display, place, cursor }
  const ended = new Set();
  const seen = [];
  let session = null;         // { id, control, cue }
  let fading = null;

  /** Each display with its place and size in physical pixels. */
  function displays() {
    return screen.getAllDisplays().map((display) => {
      const { bounds, scaleFactor } = display;
      const origin = screen.dipToScreenPoint?.({ x: bounds.x, y: bounds.y })
        || { x: bounds.x * scaleFactor, y: bounds.y * scaleFactor };
      return {
        id: display.id,
        bounds,
        scale: scaleFactor || 1,
        physical: {
          x: Math.round(origin.x),
          y: Math.round(origin.y),
          width: Math.round(bounds.width * scaleFactor),
          height: Math.round(bounds.height * scaleFactor),
        },
      };
    });
  }

  /** The display a point is on, or the nearest one. */
  function displayAt(all, x, y) {
    const away = ({ physical: p }) => Math.hypot(
      Math.max(p.x - x, 0, x - (p.x + p.width)), Math.max(p.y - y, 0, y - (p.y + p.height)));
    return all.find((display) => contains(display.physical, x, y))
      || all.reduce((best, display) => (!best || away(display) < away(best) ? display : best), null);
  }

  function overlayFor(display) {
    const existing = overlays.get(display.id);
    if (existing && !existing.win.isDestroyed?.()) return existing;
    const win = new BrowserWindow({
      ...display.bounds,
      title: "OpenProgram Live Control", // one language: a window without a frame or a taskbar button shows no title
      frame: false,
      transparent: true,
      show: false,
      focusable: false,
      skipTaskbar: true,
      hasShadow: false,
      resizable: false,
      movable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      enableLargerThanScreen: true,
      roundedCorners: false,
      webPreferences: {
        preload: path.join(__dirname, "..", "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
        // It is never in front, and its cursor moves while other programs are.
        backgroundThrottling: false,
        additionalArguments: [
          `--openprogram-window-id=live-control-display-${display.id}`,
          "--openprogram-surface=agent-control",
          systemDarkArgument(),
        ],
      },
    });
    win.setIgnoreMouseEvents(true);
    win.setMenuBarVisibility?.(false);
    // Above full-screen programs and the taskbar.
    win.setAlwaysOnTop(true, "screen-saver");
    win.setContentProtection?.(true);
    const entry = { win, ready: false, display, place: null, cursor: null };
    win.on("closed", () => {
      if (overlays.get(display.id) === entry) overlays.delete(display.id);
    });
    overlays.set(display.id, entry);
    // On a display with another scaling factor the size given at creation is that of the main display.
    win.setBounds(display.bounds);
    win.loadURL(`${overlayUiOrigin()}/menu-overlay/agent-control`).catch(() => {});
    return entry;
  }

  function send(entry) {
    if (!entry.ready || entry.win.isDestroyed?.() || !entry.place) return;
    try {
      entry.win.webContents.send("agent-control:update", {
        ...entry.place, cursor: entry.cursor, reducedMotion: Boolean(nativeTheme?.prefersReducedMotion),
      });
    } catch { /* closing */ }
  }

  /** One hint in DIPs of its display. */
  function inDips(hint, { physical, scale }) {
    const out = { ...hint, x: (hint.x - physical.x) / scale, y: (hint.y - physical.y) / scale };
    for (const [key, origin] of [["x2", physical.x], ["y2", physical.y]]) {
      if (finite(hint[key])) out[key] = (hint[key] - origin) / scale;
    }
    for (const key of ["width", "height", "fontSize"]) if (finite(hint[key])) out[key] = hint[key] / scale;
    return out;
  }

  function render() {
    if (!session?.control) return;
    const all = displays();
    const { control, cue } = session;
    const frame = rect(control.frame);
    const inUse = frame ? displayAt(all, frame[0] + frame[2] / 2, frame[1] + frame[3] / 2) : null;
    const state = COMPANION_STATES.has(control.companionState) ? control.companionState : "idle";
    const hints = (Array.isArray(control.annotations) ? control.annotations : [])
      .filter((hint) => hint && finite(hint.x) && finite(hint.y))
      .map((hint) => ({ hint, display: displayAt(all, hint.x, hint.y) }));
    const cueDisplay = cue ? displayAt(all, cue.x, cue.y) : null;
    for (const display of all) {
      const here = hints.filter((item) => item.display === display).map((item) => inDips(item.hint, display));
      const border = display === inUse && control.border === true;
      const wanted = border || here.length > 0 || display === cueDisplay;
      if (!wanted && !overlays.has(display.id)) continue;
      const entry = overlayFor(display);
      const { width, height } = display.bounds;
      entry.display = display;
      entry.cursor = display === cueDisplay
        ? { x: (cue.x - display.physical.x) / display.scale, y: (cue.y - display.physical.y) / display.scale,
          action: cue.action, seq: cue.sequence }
        : null;
      entry.place = {
        margin: 0,
        radius: 0,
        width,
        height,
        appName: "",
        buttons: null,
        occluders: [],
        border,
        glow: border && control.glow === true && (state === "thinking" || state === "working"),
        annotations: sanitizeAnnotations(here, { x: 0, y: 0 }),
        companionState: state,
      };
      send(entry);
      if (wanted && !entry.win.isVisible?.()) entry.win.showInactive?.();
      else if (!wanted && entry.win.isVisible?.()) entry.win.hide();
    }
  }

  function destroyAll() {
    if (fading) clearTimeout(fading);
    fading = null;
    for (const { win } of [...overlays.values()]) {
      try { win.destroy(); } catch { /* gone */ }
    }
    overlays.clear();
  }

  function end(id) {
    ended.add(id);
    while (ended.size > MAX_SEEN) ended.delete(ended.values().next().value);
    if (session?.id !== id) return;
    session = null;
    for (const entry of overlays.values()) {
      entry.place = { ...(entry.place || {}), ending: true };
      send(entry);
    }
    if (overlays.size && !fading) fading = setTimeout(destroyAll, FADE_MS);
  }

  const handles = (data) => typeof data?.session_id === "string" && data.session_id.startsWith(SESSION_PREFIX);

  /** What a session shows now, or that it is over. A session that ended does not come back. */
  function showControl(data) {
    if (!handles(data)) return false;
    if (data.active !== true) {
      end(data.session_id);
      return true;
    }
    if (ended.has(data.session_id)) return true;
    if (fading) {
      // Another session follows at once, as when the microphone is switched on: its border takes the windows over.
      clearTimeout(fading);
      fading = null;
    }
    if (session?.id !== data.session_id) session = { id: data.session_id, control: null, cue: null };
    session.control = data;
    render();
    return true;
  }

  /** One step's point: the cursor glides there and plays the action. */
  function showAction(cue) {
    if (!handles(cue)) return false;
    const { x, y, sequence, at } = cue;
    if (![x, y, sequence, at].every(finite) || session?.id !== cue.session_id) return true;
    // It arrives through every page that follows the session.
    const key = `${cue.session_id}:${sequence}:${at}`;
    if (seen.includes(key)) return true;
    seen.push(key);
    if (seen.length > MAX_SEEN) seen.shift();
    session.cue = { x, y, sequence, action: typeof cue.action === "string" ? cue.action.slice(0, 40) : "" };
    render();
    return true;
  }

  function markReady(event) {
    const entry = [...overlays.values()].find(({ win }) => !win.isDestroyed?.() && win.webContents === event?.sender);
    if (!entry) return false;
    entry.ready = true;
    send(entry);
    return true;
  }

  // Another resolution, scaling factor or arrangement: every display is laid out anew.
  function relayout() {
    if (fading) return;
    const current = displays();
    for (const [id, entry] of [...overlays]) {
      const display = current.find((item) => item.id === id);
      if (display) {
        entry.win.setBounds(display.bounds);
      } else {
        overlays.delete(id);
        try { entry.win.destroy(); } catch { /* gone */ }
      }
    }
    render();
  }
  for (const name of ["display-added", "display-removed", "display-metrics-changed"]) screen.on(name, relayout);

  /** The session is over for this App: its bar was closed. */
  function closeAll() {
    if (session) end(session.id);
  }

  return { closeAll, markReady, showAction, showControl };
}

module.exports = { createDisplayOverlays };
