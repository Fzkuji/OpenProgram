// The keys in force, as the main process needs them.
//
// The person's shortcuts live in <state dir>/keybindings.json and resolve in
// the renderer (apps/web/lib/keybindings/core.ts, the rules every surface
// shares). Each App window sends the result here (`keybindings:set`): an
// Electron accelerator for each menu action, so the App menu, the tray and
// the system-wide screenshot key are rebuilt with them, and the strokes of
// the web page actions, matched here while a native page has the keyboard.
// Until a window has sent them the defaults below stand; they are the
// table's defaults (openprogram/state/user/keybinding_actions.json).

const DEFAULT_ACCELERATORS = Object.freeze({
  "app.newChat": "CmdOrCtrl+N",
  "app.openSettings": "CmdOrCtrl+,",
  "app.toggleActivity": "CmdOrCtrl+Alt+U",
  "app.hidePersonal": "CmdOrCtrl+Shift+H",
  // No key until the person sets one in Settings.
  "app.simpleView": null,
  "app.reload": "CmdOrCtrl+R",
  "app.forceReload": "CmdOrCtrl+Shift+R",
  "app.screenshot": "CmdOrCtrl+Shift+2",
  "app.quickEntry": "Alt+Shift+Space",
  // No key until the person sets one in Settings.
  "app.dictate": null,
  "app.rewriteSelection": null,
  "app.liveControl": null,
  "app.selectionToolbar": null,
  "tabs.new": "CmdOrCtrl+T",
  "tabs.close": "CmdOrCtrl+W",
  "tabs.reopen": "CmdOrCtrl+Shift+T",
  "tabs.smallWindow": null,
  "tabs.next": "CmdOrCtrl+Shift+]",
  "tabs.previous": "CmdOrCtrl+Shift+[",
  ...Object.fromEntries(Array.from({ length: 8 }, (_, i) => [`tabs.select${i + 1}`, `CmdOrCtrl+${i + 1}`])),
  "tabs.selectLast": "CmdOrCtrl+9",
});

function stroke(key, mods = {}) {
  return { key, ctrl: false, alt: false, shift: false, cmd: false, ...mods };
}

function defaultPageKeys(platform) {
  const mod = platform === "darwin" ? { cmd: true } : { ctrl: true };
  return {
    "webpage.find": [stroke("f", mod)],
    "webpage.focusAddress": [stroke("l", mod)],
    "webpage.back": [stroke("[", mod)],
    "webpage.forward": [stroke("]", mod)],
    "webpage.reload": [stroke("r", mod)],
    "webpage.forceReload": [stroke("r", { ...mod, shift: true })],
    "webpage.zoomIn": [stroke("+", mod), stroke("=", mod)],
    "webpage.zoomOut": [stroke("-", mod)],
    "webpage.resetZoom": [stroke("0", mod)],
    "webpage.print": [stroke("p", mod)],
    "app.commandPalette": [stroke("k", mod)],
  };
}

const SHIFTED = new Set(["?", "+", "_", ":", "\"", "<", ">", "{", "}", "|", "~", "!", "@", "#", "$", "%", "^", "&", "*", "(", ")"]);

/** Whether an Electron `before-input-event` input is this stroke. */
function inputMatches(s, input) {
  const key = String(input.key || "").toLowerCase();
  const named = { arrowup: "up", arrowdown: "down", arrowleft: "left", arrowright: "right", " ": "space", esc: "escape" };
  const name = named[key] || key;
  if (name !== s.key) return false;
  if (Boolean(input.control) !== s.ctrl || Boolean(input.meta) !== s.cmd || Boolean(input.alt) !== s.alt) return false;
  // "+" and "?" are typed with shift; the key names the character.
  return SHIFTED.has(s.key) || Boolean(input.shift) === s.shift;
}

function createKeybindings({ platform = process.platform } = {}) {
  let accelerators = { ...DEFAULT_ACCELERATORS };
  let pageKeys = defaultPageKeys(platform);
  let signature = JSON.stringify({ accelerators, pageKeys });
  const listeners = new Set();

  return {
    /** The accelerator of a menu action; undefined when it has none. */
    accelerator(id) {
      const value = accelerators[id];
      return value === null ? undefined : value ?? DEFAULT_ACCELERATORS[id];
    },
    /** The web page action this input fires, or null. */
    pageAction(input) {
      for (const [id, strokes] of Object.entries(pageKeys)) {
        if ((strokes || []).some((s) => inputMatches(s, input))) return id;
      }
      return null;
    },
    /** A window's resolved keys; listeners run when they changed. */
    set(payload) {
      if (!payload || typeof payload !== "object") return false;
      const next = {
        accelerators: { ...DEFAULT_ACCELERATORS, ...(payload.accelerators || {}) },
        pageKeys: { ...defaultPageKeys(platform), ...(payload.pageKeys || {}) },
      };
      const nextSignature = JSON.stringify(next);
      if (nextSignature === signature) return false;
      signature = nextSignature;
      ({ accelerators, pageKeys } = next);
      for (const listener of listeners) listener();
      return true;
    },
    onChange(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

/**
 * Register the system-wide keys in force. The system gives a key to one
 * registration, so all are released before any is taken: one change can move
 * a key from one action to another.
 */
function registerSystemShortcuts(keybindings, { screenshots, quickEntry, dictation, selectionToolbar, liveControl }) {
  screenshots?.registerShortcut(null);
  quickEntry?.registerShortcut(null);
  dictation?.registerShortcuts(null);
  selectionToolbar?.registerShortcut(null);
  liveControl?.registerShortcut(null);
  // null, not undefined: an action without a key gets none, not its default.
  screenshots?.registerShortcut(keybindings.accelerator("app.screenshot") ?? null);
  quickEntry?.registerShortcut(keybindings.accelerator("app.quickEntry") ?? null);
  dictation?.registerShortcuts({
    dictate: keybindings.accelerator("app.dictate"),
    rewrite: keybindings.accelerator("app.rewriteSelection"),
  });
  selectionToolbar?.registerShortcut(keybindings.accelerator("app.selectionToolbar") ?? null);
  liveControl?.registerShortcut(keybindings.accelerator("app.liveControl") ?? null);
}

module.exports = { DEFAULT_ACCELERATORS, createKeybindings, defaultPageKeys, inputMatches, registerSystemShortcuts };
