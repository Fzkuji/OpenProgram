// What the first screen does not show is read after what it does: the
// conversation list and the open conversation. The Worker answers with one
// interpreter, so each of these reads delayed the ones being waited for.
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const session = { currentSessionId: "open", transcriptReadStatus: {} };
globalThis.__session = session;
installLoader({ stubs: {
  "@/lib/session-store": [
    "const listeners = new Set();",
    "const state = globalThis.__session;",
    "import { useSyncExternalStore } from 'react';",
    "export const useSessionStore = (select) => useSyncExternalStore((l) => { listeners.add(l); return () => listeners.delete(l); }, () => select(state));",
    "useSessionStore.getState = () => state;",
    "globalThis.__sessionChanged = () => { for (const l of [...listeners]) l(); };",
  ].join("\n"),
  "@/lib/tabs/navigation/open-session": "export const openNewPrivateChat = () => {};",
  "@/lib/chat/transcript/apply-read": "export const appendLocalNotice = () => {};",
  "@/lib/abilities/skills-store": [
    "const state = { skills: [], fetchSkills() { globalThis.__asked.push('/api/skills'); } };",
    "export const useSkills = (select) => select(state);",
    "export const skillHref = (name) => `/skills/${name}`;",
  ].join("\n"),
  "@/lib/tabs/center-tabs-store": "export const isDraftSession = () => false; export const useCenterTabs = { getState: () => ({}) };",
  "@/lib/runtime-bridge/session/conversations": "export const newSession = () => {};",
  "@/lib/format-utils/toast": "export const showToast = () => {};",
  "@/lib/i18n": "export const translateText = (en) => en; export const useTranslation = () => ({ text: (en) => en, locale: 'en' });",
  "@/lib/chat/rewind/rewind-actions": "export const openRewindPicker = () => {}; export const switchRewindMark = () => {}; export const refreshRewindMarks = (id) => { globalThis.__asked.push(`marks of ${id}`); };",
  "@/lib/chat/rewind/use-rewind-disabled": "export const useRewindDisabled = () => null;",
  "@/lib/desktop/use-desktop-bridge": "export const useDesktopBridge = () => null;",
  "@/lib/net/application-list": "export const useApplicationList = () => ({ builtin: [] });",
  "./live-control-application": "export const liveControlEnabled = () => true;",
  "./live-control-store": "export const useLiveControlStore = () => false;",
  "@/lib/net/fetch-client": "export const jsonFetch = async (url) => { globalThis.__asked.push(url); return { supported: true }; };",
} });
installDom();
const asked = [];
globalThis.__asked = asked;
globalThis.fetch = async (url) => { asked.push(String(url)); return { ok: true, json: async () => ({ commands: [] }) }; };
globalThis.window.requestAnimationFrame = (callback) => setTimeout(() => callback(0), 0);

const { createElement, useRef } = await import("react");
const { useRewindMarks } = await import("../../components/chat/rewind/rewind-marker.tsx");
const { useSlashMenu } = await import("../../components/chat/composer/slash/use-slash-menu.ts");
const { useLiveControlAvailable } = await import("../../lib/live-control/use-live-control-bar.ts");
const { markConversationArrived, markListArrived, onStartupReady, startupReady } = await import("../../lib/net/startup-ready.ts");
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function Page({ input, lastId }) {
  const textareaRef = useRef(null);
  useSlashMenu({ input, textareaRef, boundSessionId: null, send: () => true });
  useRewindMarks("open", lastId, false);
  useLiveControlAvailable();
  return null;
}

test("the reads behind the first screen go once, after the list and the open conversation", async () => {
  let ready = 0;
  onStartupReady(() => { ready += 1; });
  const view = await render(createElement(Page, { input: "", lastId: null }));
  const act = (work) => view.act(async () => { work(); await wait(160); });
  assert.deepEqual(asked, [], "nothing that is not shown is asked for as the page opens");

  await act(() => markListArrived("open"));
  assert.equal(startupReady(), false, "the open conversation is still being read");
  assert.deepEqual(asked, []);
  await act(() => markConversationArrived("another"));
  assert.equal(startupReady(), false);

  session.transcriptReadStatus = { open: "loading" };
  await act(() => { globalThis.__sessionChanged(); markConversationArrived("open"); });
  assert.equal(startupReady(), true);
  assert.equal(ready, 1);
  assert.deepEqual([...asked].sort(), ["/api/commands", "/api/live-control/supported"],
    "the marks wait for the rows they stand between");

  asked.length = 0;
  session.transcriptReadStatus = { open: "ready" };
  await act(() => globalThis.__sessionChanged());
  assert.deepEqual(asked, ["marks of open"]);
  await view.unmount?.();
});

test("a page that opens later reads at once", async () => {
  asked.length = 0;
  let ran = false;
  onStartupReady(() => { ran = true; });
  assert.equal(ran, true);
});
