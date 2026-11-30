import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";

import { browserPageShortcut } from "../../lib/browser/browser-layout.ts";
import { defaultBindings } from "../../lib/keybindings/core.ts";

const mac = defaultBindings({ surfaces: ["web", "desktop"], platform: "mac" });
const key = (k) => ({ key: k, metaKey: true, ctrlKey: false, altKey: false, shiftKey: false });
const shortcut = (event) => browserPageShortcut(event, mac);

test("page shortcuts map Cmd+L, Cmd+[ and Cmd+] like a browser", () => {
  assert.equal(shortcut(key("l")), "focus-address");
  assert.equal(shortcut(key("L")), "focus-address");
  assert.equal(shortcut(key("[")), "back");
  assert.equal(shortcut(key("]")), "forward");
  assert.equal(shortcut({ key: "l", metaKey: false, ctrlKey: false, altKey: false, shiftKey: false }), null);
});

test("Cmd+R is left to the App menu, which reloads the active page", () => {
  assert.equal(shortcut(key("r")), null);
  const main = readFileSync(new URL("../../../desktop/main.js", import.meta.url), "utf8");
  assert.doesNotMatch(main, /role: "viewMenu"/, "the View menu role reloads the App window");
});
