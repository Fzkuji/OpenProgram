// The placeholder rows at the end of the conversation list stand there for as
// long as there are older chats, mostly out of view. They pulse only while the
// older chats are being read (components/sidebar/sessions/list-skeleton.tsx).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import postcss from "postcss";
import { installDom, render } from "../../_support/dom.mjs";
import { installLoader, STUBS } from "../../_support/load.mjs";

installDom({ pathname: "/chat", localStorage: { recents_view: JSON.stringify({ groupBy: "none" }) } });
installLoader({ stubs: {
  "@/lib/nav/use-app-router": STUBS.appRouter,
  "@/lib/net/ws/ws-request": "export const wsRequest = async () => ({ projects: [] }); export const wsFire = () => {}; export const wsListen = () => () => {};",
} });
const { act, createElement } = await import("react");
const { SessionsList } = await import("../../../components/sidebar/sessions/sessions-list.tsx");
const { ListSkeleton } = await import("../../../components/sidebar/sessions/list-skeleton.tsx");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");

/** [placeholder bars, those that pulse] */
const bars = (root) => [root.querySelectorAll(".skeletonBar").length, root.querySelectorAll(".skeletonBar[data-pulse]").length];

test("the rows standing for older chats pulse only while those are read", async () => {
  useSessionStore.getState().setConversations([{ id: "c0", title: "Chat", created_at: 1_795_000_000, updated_at: 1_795_000_000 }]);
  useSessionStore.setState({ hasMoreSessions: true, loadingMoreSessions: false });
  const view = await render(createElement(SessionsList, { onNewChat: () => "draft" }));
  try {
    const end = () => view.container.querySelector("[data-load-more]");
    assert.deepEqual(bars(end()), [3, 0]);
    await act(async () => useSessionStore.setState({ loadingMoreSessions: true }));
    assert.deepEqual(bars(end()), [3, 3]);
    await act(async () => useSessionStore.setState({ loadingMoreSessions: false }));
    assert.deepEqual(bars(end()), [3, 0]);
  } finally {
    await view.unmount();
  }
});

test("the rows standing for a list that has not come pulse", async () => {
  const view = await render(createElement(ListSkeleton));
  assert.deepEqual(bars(view.container), [6, 6]);
  await view.unmount();
});

test("the pulse is on the bars marked for it alone", () => {
  const animated = [];
  postcss.parse(readFileSync(new URL("../../../components/sidebar/sidebar.module.css", import.meta.url), "utf8"))
    .walkDecls("animation", (decl) => { if (decl.value.includes("skeletonPulse")) animated.push(decl.parent.selector); });
  assert.deepEqual(animated, [".skeletonBar[data-pulse]"]);
});
