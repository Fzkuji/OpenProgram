/**
 * Typing in the composer writes the per-window draft state once the
 * composer goes quiet (session-draft-persistence.ts), not per keystroke;
 * page hide, any read of the state and any other write land it at once,
 * and a cleared composer (a send) is written immediately.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader();
const win = installDom({ pathname: "/chat" });

const KEY = "openprogram.sessionDraftState:main";
let writes = 0;
const setItem = localStorage.setItem;
localStorage.setItem = (key, value) => {
  if (key === KEY) writes += 1;
  setItem(key, value);
};
const stored = () => JSON.parse(localStorage.getItem(KEY) ?? "null");

const persistence = await import("../../../lib/chat/send/session-draft-persistence.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const store = () => useSessionStore.getState();
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test("a burst of keystrokes is one write after the composer goes quiet", async () => {
  persistence.flushSessionDraftState();
  writes = 0;
  const text = "Check why the sidebar renders";
  for (let index = 1; index <= text.length; index++) store().setComposerInput(text.slice(0, index));
  assert.equal(writes, 0, "no write while typing");
  assert.equal(store().composerDrafts.__new__, text, "the in-memory draft is current at once");
  await wait(persistence.DRAFT_WRITE_QUIET_MS + 50);
  assert.equal(writes, 1);
  assert.equal(stored().composerDrafts.__new__, text);
});

test("continuous typing is written at least every max-wait interval", async () => {
  persistence.flushSessionDraftState();
  writes = 0;
  const started = Date.now();
  let index = 0;
  while (Date.now() - started < persistence.DRAFT_WRITE_MAX_WAIT_MS + 200) {
    store().setComposerInput(`steady ${index++}`);
    await wait(persistence.DRAFT_WRITE_QUIET_MS / 3);
  }
  assert.ok(writes >= 1, "a write landed before the typing stopped");
  persistence.flushSessionDraftState();
});

test("page hide and a hidden window land the queued draft at once", () => {
  persistence.flushSessionDraftState();
  writes = 0;
  store().setComposerInput("closing the window now");
  win.dispatchEvent(new win.Event("pagehide"));
  assert.equal(writes, 1);
  assert.equal(stored().composerDrafts.__new__, "closing the window now");

  store().setComposerInput("switching away");
  Object.defineProperty(document, "visibilityState", { value: "hidden", configurable: true });
  document.dispatchEvent(new win.Event("visibilitychange"));
  assert.equal(stored().composerDrafts.__new__, "switching away");
  Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });

  store().setComposerInput("quitting");
  win.dispatchEvent(new win.Event("beforeunload"));
  assert.equal(stored().composerDrafts.__new__, "quitting");
});

test("a read or another write of the state sees the queued draft", () => {
  persistence.flushSessionDraftState();
  store().setComposerInput("queued text");
  assert.equal(persistence.readSessionDraftState().composerDrafts.__new__, "queued text");

  store().setComposerInput("queued again");
  store().setPendingProject("__new__", "project-a");
  assert.equal(stored().composerDrafts.__new__, "queued again", "the other write kept the typed draft");
  assert.equal(stored().pendingProjectsByChat.__new__, "project-a");
});

test("a cleared composer (a send) is written at once", () => {
  store().setComposerInput("about to send");
  persistence.flushSessionDraftState();
  writes = 0;
  store().setComposerInput("");
  assert.equal(writes, 1);
  assert.equal(stored().composerDrafts.__new__, "");
});

test("a window state being discarded drops its queued draft", async () => {
  persistence.flushSessionDraftState();
  store().setComposerInput("discard me");
  persistence.cancelSessionDraftWrite(KEY);
  localStorage.removeItem(KEY);
  await wait(persistence.DRAFT_WRITE_QUIET_MS + 50);
  assert.equal(localStorage.getItem(KEY), null);
});
