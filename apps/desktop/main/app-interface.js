"use strict";
// What the App's native menus know of the view (simple or full) and of the
// hiding of personal information. Both are settings of OpenProgram; the page
// reads and stores them and tells the state here (`interface:state`), so the
// View menu and the tray menu show their check marks. A click in a menu asks
// one open window to switch the setting, and every other window follows it.
// With no window open, or while its page is still loading, the wish is kept
// and carried out by the next page.
//
// The state is kept in a file, so the tray menu is right before a page loads.

const fs = require("fs");
const path = require("path");

const FILE_NAME = "app-interface.json";
const NAMES = Object.freeze(["simple", "hidePersonal"]);

const TEXTS = {
  en: { simple: "Simple View", hidePersonal: "Hide Personal Information" },
  zh: { simple: "简洁视图", hidePersonal: "隐藏个人信息" },
};

/**
 * `pages()` gives the web contents of the App's windows, the one in front
 * first; `chinese()` tells the language of the menus.
 */
function createAppInterface({ filePath, pages, chinese = () => false }) {
  let state = { simple: false, hidePersonal: false };
  try {
    const stored = JSON.parse(fs.readFileSync(filePath, "utf8"));
    for (const name of NAMES) state[name] = stored?.[name] === true;
  } catch {
    /* never told: the full view, nothing hidden */
  }
  /** Switches asked for while no page could carry them out. */
  const wanted = {};
  const listeners = new Set();
  /** The pages that told their state: the others do not listen yet. */
  const listening = new WeakSet();

  function put(next) {
    if (NAMES.every((name) => next[name] === state[name])) return;
    state = next;
    try {
      fs.mkdirSync(path.dirname(filePath), { recursive: true });
      fs.writeFileSync(filePath, `${JSON.stringify(state)}\n`, "utf8");
    } catch {
      /* the next page tells it again */
    }
    for (const listener of listeners) listener(state);
  }

  return {
    get: () => ({ ...state }),
    /** The page's state. A wish it does not fulfil yet goes to that page. */
    told(next, page) {
      if (page) listening.add(page);
      const clean = Object.fromEntries(NAMES.map((name) => [name, next?.[name] === true]));
      for (const name of NAMES) {
        if (!(name in wanted)) continue;
        const wish = wanted[name];
        delete wanted[name];
        if (wish === clean[name]) continue;
        page?.send("interface:toggle", name);
        clean[name] = wish;
      }
      put(clean);
    },
    toggle(name) {
      if (!NAMES.includes(name)) return;
      const page = pages().find((contents) => contents && !contents.isDestroyed?.()
        && listening.has(contents) && !contents.isLoadingMainFrame?.());
      if (page) {
        page.send("interface:toggle", name);
        // A check box flips with the click; the page's answer decides what stays.
        for (const listener of listeners) listener(state);
        return;
      }
      const next = { ...state, [name]: !state[name] };
      wanted[name] = next[name];
      put(next);
    },
    /** The two check boxes; `localized` has them in the App's language. */
    menuItems({ accelerator = () => undefined, localized = false } = {}) {
      const texts = localized && chinese() ? TEXTS.zh : TEXTS.en;
      return [["simple", "app.simpleView"], ["hidePersonal", "app.hidePersonal"]].map(([name, action]) => ({
        label: texts[name],
        type: "checkbox",
        checked: state[name],
        accelerator: accelerator(action),
        click: () => this.toggle(name),
      }));
    },
    onChange(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

module.exports = { FILE_NAME, createAppInterface };
