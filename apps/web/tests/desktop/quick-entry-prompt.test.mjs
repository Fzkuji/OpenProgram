/** What a Quick Entry submission becomes: the front window and its selected text above the message. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom } from "../_support/dom.mjs";

installLoader({ transpileTs: true });
installDom({ pathname: "/chat" });
const { formatQuickEntryPrompt } = await import("../../lib/desktop/bridge/bridge-quick-entry.ts");

test("the selected text is a quote between the window and the message", () => {
  const appContext = { appName: "Notepad", windowTitle: "notes.txt" };
  assert.equal(formatQuickEntryPrompt({ text: " hi ", mode: "new-chat" }), "hi");
  assert.equal(formatQuickEntryPrompt({ text: "hi", mode: "new-chat", appContext }), "[Active App: Notepad · notes.txt]\n\nhi");
  assert.equal(
    formatQuickEntryPrompt({ text: "hi", mode: "new-chat", appContext: { ...appContext, selection: "one\n\ntwo\n" } }),
    "[Active App: Notepad · notes.txt]\n\n[Selected Text]\n> one\n> \n> two\n\nhi",
  );
});
