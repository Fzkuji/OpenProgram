"use strict";
// The language of the App's native parts: menus, dialogs, notices, wait pages. The user
// chooses it in the page (Settings → General → Language), which tells it here;
// it is kept in a file, so the next start has it before any page is loaded.
// Every text of these parts is written where it is used, in both languages:
// text("Close Tab", "关闭标签页"). tests/check-texts.js reports one that is not.
// The shell reads the same file for its own pages (shell/store.js).

const fs = require("fs");
const path = require("path");

const FILE_NAME = "app-language.json";
const LANGUAGES = new Set(["en", "zh"]);

let language = "en";

/** One text in the App's language. */
const text = (en, zh) => (language === "zh" ? zh : en);

function createAppLanguage({ filePath, systemLocale = "" }) {
  language = /^zh/i.test(systemLocale) ? "zh" : "en";
  try {
    const stored = JSON.parse(fs.readFileSync(filePath, "utf8")).language;
    if (LANGUAGES.has(stored)) language = stored;
  } catch {
    /* no choice yet: the system's language */
  }
  const listeners = new Set();
  return {
    get: () => language,
    set(next) {
      if (!LANGUAGES.has(next) || next === language) return false;
      language = next;
      try {
        fs.mkdirSync(path.dirname(filePath), { recursive: true });
        fs.writeFileSync(filePath, `${JSON.stringify({ language })}\n`, "utf8");
      } catch {
        /* the next start asks the page again */
      }
      for (const listener of listeners) listener(language);
      return true;
    },
    onChange(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

module.exports = { FILE_NAME, createAppLanguage, text };
