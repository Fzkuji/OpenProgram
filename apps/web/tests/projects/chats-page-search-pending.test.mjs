// A search says how many chats the server's message index does not have yet, so that a
// missing match is not taken for "nobody wrote this".
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "next/link": "import { createElement } from 'react'; export default ({ href, children, prefetch, ...props }) => createElement('a', { href, ...props }, children);",
  },
  replace: {
    "/lib/session-store/index.ts": [
      "export const useSessionStore = (selector) => selector(globalThis.searchStore);",
      "useSessionStore.getState = () => globalThis.searchStore;",
      "export const selectRow = () => undefined;",
    ].join("\n"),
    "/lib/net/ws/ws-request.ts": [
      "export const wsRequest = async (action, payload) => { globalThis.searchSent.push([action, payload]); return globalThis.searchAnswer; };",
      "export const wsFire = () => true; export const wsListen = () => () => {}; export const wsMutationRequest = async () => null;",
    ].join("\n"),
    "/lib/tabs/center-tabs-store.ts": "export const useCenterTabs = { getState: () => ({ openSessionTab: () => {} }) };",
    "/lib/nav/shallow-nav.ts": "export const pushPath = () => {};",
    "/lib/chat/history/reveal-message.ts": "export const openSessionAtMessage = () => {};",
    "/lib/runtime-bridge/session/chat-handlers.ts": "export const requestMoreSessions = () => {};",
    "/lib/runtime-bridge/session/session-load.ts": "export const sendRuntimeCommand = () => true; export const exclusiveSessionRead = () => false; export const requestSessionLoad = async () => null;",
    "/components/ui/select.tsx": "export const SimpleSelect = () => null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { ChatsPage } = await import("../../components/chats/chats-page.tsx");
const { indexPendingText } = await import("../../lib/chat/search-index-pending.ts");

const en = (english) => english;
const zh = (_english, chinese) => chinese;
const LINE = /still being indexed/;

async function searched(answer) {
  globalThis.searchStore = { conversations: {} };
  globalThis.searchSent = [];
  globalThis.searchAnswer = { results: [], has_more: false, next_offset: null, ...answer };
  const view = await render(h(ChatsPage, { embedded: true, rail: false, query: "zircon" }));
  await view.act(() => new Promise((resolve) => setTimeout(resolve, 260)));
  assert.equal(globalThis.searchSent[0]?.[0], "search_messages");
  return view;
}

test("the line counts the chats that are not indexed yet, in both languages", () => {
  assert.match(indexPendingText(en, 1), /^1 chat is still/);
  assert.match(indexPendingText(en, 12), /^12 chats are still/);
  assert.match(indexPendingText(zh, 12), /12 个会话正在编入索引/);
  for (const none of [undefined, 0, -1]) assert.equal(indexPendingText(en, none), null);
});

test("a search without matches says that some chats were not searched", async () => {
  const view = await searched({ index_pending: 12 });
  assert.match(view.container.textContent, /12 chats are still being indexed/);
  await view.unmount();
});

test("a search over a complete index says nothing about it", async () => {
  const view = await searched({});
  assert.doesNotMatch(view.container.textContent, LINE);
  await view.unmount();
});
