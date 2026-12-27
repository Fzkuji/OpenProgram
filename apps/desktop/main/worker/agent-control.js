// The control overlay over a desktop app window an Agent operates.
//
// One transparent, click-through, unfocusable window per conversation,
// laid over the controlled window with a margin for its glow. It sits in
// the window stack directly above the controlled window (moveAbove with
// the window's id), not above every app: a window the user brings in front
// of the controlled one covers the overlay and its cursor too. Each report
// orders it again, since the stack changes whenever the user switches
// apps. Only a desktop overlay floats. If the window server cannot order
// a window overlay, it stays hidden until a new report arrives. The worker
// reports the window's place while the Agent holds it (native.control:
// frame, title-bar buttons, the windows in front of it) and each step's
// screen point (native.action). The page (menu-overlay/agent-control)
// draws the glowing edge, the control badge over the title-bar buttons and
// the agent cursor, which stays in the window between steps and glides to
// the next one. Every App window forwards the same events, so steps are
// deduplicated by identity and window reports are simply idempotent.
const { systemDarkArgument } = require("../windows/system-appearance");

// The worker leaves windows with this title out of the windows that cover
// the controlled one (window_watch.OVERLAY_TITLE).
const OVERLAY_TITLE = "OpenProgram agent overlay";
// Room around the window for the glow (window_watch.GLOW_MARGIN).
const MARGIN = 32;
const FADE_MS = 360;
const MAX_ENDED_SESSIONS = 256;
const COMPANION_STATES = new Set(["idle", "listening", "thinking", "working", "confirming", "paused", "error", "stopped"]);

const finite = (value) => typeof value === "number" && Number.isFinite(value);
const rect = (value) => Array.isArray(value) && value.length === 4 && value.every(finite) ? value : null;
const OVERLAY_KINDS = new Set(["pin", "box", "circle", "arrow", "text", "card"]);
const SAFE_COLOR_RE = /^(#[0-9a-fA-F]{3,8}|rgba?\([0-9.,%\s]+\)|hsla?\([0-9.,%\s]+\)|[a-zA-Z]{3,24})$/;
const safeColor = (v) => (typeof v === "string" && SAFE_COLOR_RE.test(v.trim()) ? v.trim() : null);

/** What the page draws: known kinds with numbers and colours it can take, relative to `bounds`. */
const sanitizeAnnotations = (raw, bounds) => {
  if (!Array.isArray(raw)) return [];
  const out = [];
  for (const item of raw.slice(0, 24)) {
    if (!item || typeof item !== "object") continue;
    if (!finite(item.x) || !finite(item.y)) continue;
    const width = finite(item.width) && item.width >= 0 ? item.width : 0;
    const height = finite(item.height) && item.height >= 0 ? item.height : 0;
    const rawKind = typeof item.kind === "string" ? item.kind : "";
    let kind = OVERLAY_KINDS.has(rawKind) ? rawKind : (width > 0 && height > 0 ? "box" : "pin");
    if (kind === "box" && (width <= 0 || height <= 0)) kind = "pin";
    const entry = {
      id: typeof item.id === "string" && item.id ? item.id.slice(0, 40) : `ann_${out.length}`,
      x: item.x - bounds.x,
      y: item.y - bounds.y,
      width,
      height,
      label: typeof item.label === "string" ? item.label.slice(0, 160) : "",
      kind,
    };
    if (finite(item.x2) && finite(item.y2)) {
      entry.x2 = item.x2 - bounds.x;
      entry.y2 = item.y2 - bounds.y;
    }
    if (typeof item.text === "string" && item.text.length > 0) {
      entry.text = item.text.slice(0, 1200);
    }
    if (typeof item.title === "string" && item.title.length > 0) {
      entry.title = item.title.slice(0, 120);
    }
    if (finite(item.fontSize)) {
      entry.fontSize = Math.max(12, Math.min(600, Math.round(item.fontSize)));
    }
    const color = safeColor(item.color);
    if (color) entry.color = color;
    if (typeof item.bg === "string") {
      const rawBg = item.bg.trim().toLowerCase();
      if (rawBg === "none" || rawBg === "transparent" || rawBg === "glass") {
        entry.bg = rawBg;
      } else {
        const parsedBg = safeColor(item.bg);
        if (parsedBg) entry.bg = parsedBg;
      }
    }
    if (finite(item.weight)) {
      entry.weight = Math.max(300, Math.min(900, Math.round(item.weight)));
    }
    if (finite(item.opacity)) {
      entry.opacity = Math.max(0.05, Math.min(1, Number(item.opacity)));
    }
    if (typeof item.anchor === "string" && item.anchor === "center") {
      entry.anchor = "center";
    }
    out.push(entry);
  }
  return out;
};

function createAgentControl({ BrowserWindow, nativeTheme, overlayUiOrigin, path, setTimeout, clearTimeout }) {
  const overlays = new Map();
  const endedSessions = new Set();
  const seen = [];
  // Live Control reports the same change through the native and session
  // channels. Keep the most recent timestamp through the closing fade.
  const lastControl = new Map();

  function markSessionEnded(sessionId) {
    endedSessions.delete(sessionId);
    endedSessions.add(sessionId);
    while (endedSessions.size > MAX_ENDED_SESSIONS) {
      const oldest = endedSessions.values().next().value;
      if (oldest === undefined) break;
      endedSessions.delete(oldest);
    }
  }

  function overlaySender(event) {
    for (const entry of overlays.values()) {
      if (entry.win && !entry.win.isDestroyed?.() && event?.sender === entry.win.webContents) return entry;
    }
    return null;
  }

  function create(sessionId) {
    const win = new BrowserWindow({
      title: OVERLAY_TITLE,
      frame: false,
      transparent: true,
      show: false,
      focusable: false,
      skipTaskbar: true,
      hasShadow: false,
      resizable: false,
      movable: false,
      enableLargerThanScreen: true,
      webPreferences: {
        preload: path.join(__dirname, "..", "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
        additionalArguments: [
          `--openprogram-window-id=agent-control-${sessionId}`,
          "--openprogram-surface=agent-control",
          systemDarkArgument(),
        ],
      },
    });
    win.setIgnoreMouseEvents(true);
    if (typeof win.setMenuBarVisibility === "function") win.setMenuBarVisibility(false);
    // The page sets its own title; keep the one the worker looks for.
    win.on?.("page-title-updated", (event) => event.preventDefault());
    const entry = { sessionId, win, ready: false, frame: null, bounds: null, place: null, cursor: null, closing: null,
      windowId: null, floating: false, ended: false };
    win.on("closed", () => {
      if (overlays.get(sessionId) === entry) overlays.delete(sessionId);
    });
    win.loadURL(`${overlayUiOrigin()}/menu-overlay/agent-control`).catch(() => {});
    overlays.set(sessionId, entry);
    return entry;
  }

  function send(entry) {
    if (!entry.ready || !entry.win || entry.win.isDestroyed?.()) return;
    const reducedMotion = !!(nativeTheme && nativeTheme.prefersReducedMotion);
    try {
      entry.win.webContents.send("agent-control:update", { ...entry.place, cursor: entry.cursor, reducedMotion });
    } catch { /* overlay not ready */ }
  }

  function markReady(event) {
    const entry = overlaySender(event);
    if (!entry) return false;
    entry.ready = true;
    send(entry);
    return true;
  }

  function close(entry) {
    if (entry.closing) return;
    entry.place = { ...(entry.place || {}), ending: true };
    send(entry);
    entry.closing = setTimeout(() => {
      if (overlays.get(entry.sessionId) === entry) overlays.delete(entry.sessionId);
      try { entry.win.destroy(); } catch { /* gone */ }
    }, FADE_MS);
  }

  function reopen(entry) {
    if (!entry.closing) return entry;
    clearTimeout(entry.closing);
    entry.closing = null;
    if (entry.place) entry.place = { ...entry.place, ending: false };
    return entry;
  }

  /** Put the overlay right above the controlled window in the stack. */
  function orderAbove(entry, windowId) {
    if (windowId > 0) {
      // A hidden, closed or unorderable target must never promote its cursor
      // to a desktop overlay. The next report can put it back in the stack.
      try {
        if (entry.floating) {
          entry.win.setAlwaysOnTop(false);
          entry.win.setVisibleOnAllWorkspaces?.(false, { skipTransformProcessType: true });
          entry.floating = false;
        }
        entry.win.moveAbove(`window:${windowId}:0`);
        return true;
      } catch {
        entry.win.hide();
        return false;
      }
    }
    if (!entry.floating) {
      entry.floating = true;
      try { entry.win.setAlwaysOnTop(true, "floating"); } catch { /* gone */ }
      try {
        entry.win.setVisibleOnAllWorkspaces?.(true, { visibleOnFullScreen: true, skipTransformProcessType: true });
      } catch { /* gone */ }
    }
    return true;
  }

  /** A report of the controlled window's place, or of the end of control. */
  function showControl(data) {
    if (!data || typeof data !== "object" || typeof data.session_id !== "string" || !data.session_id) return false;
    if (finite(data.at)) {
      if ((lastControl.get(data.session_id) ?? -Infinity) >= data.at) return false;
      lastControl.delete(data.session_id);
      lastControl.set(data.session_id, data.at);
      if (lastControl.size > MAX_ENDED_SESSIONS) lastControl.delete(lastControl.keys().next().value);
    }
    let entry = overlays.get(data.session_id);
    if (data.active !== true) {
      markSessionEnded(data.session_id);
      if (entry) {
        entry.ended = true;
        close(entry);
      }
      return true;
    }
    endedSessions.delete(data.session_id);
    const windowId = Number.isSafeInteger(data.window_id) && data.window_id > 0 ? data.window_id : 0;
    if (entry && entry.windowId !== null && entry.windowId !== windowId) {
      entry.cursor = null;
      entry.win.hide();
    }
    if (entry) entry.windowId = windowId;
    const frame = rect(data.frame);
    if (!frame || frame[2] < 1 || frame[3] < 1) {
      // Minimized or on another Space: nothing to draw over until it is back.
      if (entry?.win && !entry.win.isDestroyed?.()) entry.win.hide();
      if (entry) {
        entry.ended = false;
        entry.frame = null;
      }
      return true;
    }
    entry = entry ? reopen(entry) : create(data.session_id);
    entry.windowId = windowId;
    entry.ended = false;
    const [x, y, w, h] = frame;
    const bounds = { x: Math.round(x - MARGIN), y: Math.round(y - MARGIN), width: Math.round(w + 2 * MARGIN), height: Math.round(h + 2 * MARGIN) };
    const moved = !entry.bounds || ["x", "y", "width", "height"].some((key) => entry.bounds[key] !== bounds[key]);
    if (moved) {
      entry.win.setBounds(bounds);
      entry.bounds = bounds;
    }
    entry.frame = frame;
    const buttons = rect(data.buttons);
    const occluders = Array.isArray(data.occluders) ? data.occluders.map(rect).filter(Boolean).slice(0, 32) : [];
    const annotations = Array.isArray(data.annotations) ? sanitizeAnnotations(data.annotations, bounds) : undefined;
    const companionState = typeof data.companionState === "string" && COMPANION_STATES.has(data.companionState)
      ? data.companionState
      : undefined;
    entry.place = {
      windowId,
      margin: MARGIN,
      width: bounds.width,
      height: bounds.height,
      appName: typeof data.app_name === "string" ? data.app_name.slice(0, 120) : "",
      buttons: buttons ? [buttons[0] + MARGIN, buttons[1] + MARGIN, buttons[2], buttons[3]] : null,
      occluders: occluders.map(([ox, oy, ow, oh]) => [ox - bounds.x, oy - bounds.y, ow, oh]),
      ...(typeof data.glow === "boolean" ? { glow: data.glow } : {}),
      ...(annotations !== undefined ? { annotations } : {}),
      ...(companionState !== undefined ? { companionState } : {}),
    };
    if (entry.cursor && entry.cursor.screen) {
      entry.cursor = { ...entry.cursor, x: entry.cursor.screen.x - x, y: entry.cursor.screen.y - y, screen: null };
    }
    send(entry);
    if (!entry.win.isVisible?.()) {
      if (typeof entry.win.showInactive === "function") entry.win.showInactive();
      else entry.win.show();
    }
    orderAbove(entry, windowId);
    return true;
  }

  /** One step's screen point: the cursor glides there and plays the action. */
  function showAction(cue) {
    if (!cue || typeof cue !== "object" || typeof cue.session_id !== "string" || !cue.session_id) return false;
    const { x, y, sequence, at } = cue;
    if (![x, y, sequence, at].every(finite)) return false;
    let entry = overlays.get(cue.session_id);
    if (endedSessions.has(cue.session_id) || (entry && (entry.closing || entry.ended))) return false;
    if (Number.isSafeInteger(cue.window_id) && cue.window_id !== (entry?.windowId ?? 0)) return false;
    if (cue.window_id > 0 && !entry?.frame) return false;
    const key = `${cue.session_id}:${sequence}:${at}`;
    if (seen.includes(key)) return false;
    seen.push(key);
    if (seen.length > 64) seen.shift();
    if (!entry) entry = create(cue.session_id);
    const action = typeof cue.action === "string" ? cue.action.slice(0, 40) : "";
    // Kept relative to the window, so the cursor moves with it.
    entry.cursor = entry.frame
      ? { x: x - entry.frame[0], y: y - entry.frame[1], screen: null, action, seq: sequence }
      : { x: 0, y: 0, screen: { x, y }, action, seq: sequence };
    if (entry.frame) send(entry);
    return true;
  }

  function closeAll() {
    endedSessions.clear();
    lastControl.clear();
    for (const entry of [...overlays.values()]) {
      if (entry.closing) clearTimeout(entry.closing);
      overlays.delete(entry.sessionId);
      try { entry.win.destroy(); } catch { /* gone */ }
    }
  }

  return { showControl, showAction, markReady, overlaySender, closeAll, OVERLAY_TITLE, MARGIN };
}

module.exports = { COMPANION_STATES, createAgentControl, finite, FADE_MS, MARGIN, OVERLAY_TITLE, rect, sanitizeAnnotations };
