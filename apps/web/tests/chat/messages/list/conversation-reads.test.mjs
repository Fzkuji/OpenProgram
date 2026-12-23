import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

// The peer pane also mounts an independent composer with a native voice input.
installLoader({ replace: { "/components/chat/composer/index.tsx": "export const Composer = () => null;" } });
installDom({ pathname: "/s/current" });
const { createElement: h } = await import("react");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { AGENTS_KEY } = await import("@/lib/agents/agents-query");
const { useSessionStore } = await import("@/lib/session-store");
const { PeerSessionPane } = await import("@/components/chat/pane/peer-session-pane");
const { MessageList } = await import("@/components/chat/messages/list/message-list");
const { applyChatWsMessage } = await import("@/lib/net/ws/chat-stream");
const { flushTextFrames } = await import("@/lib/net/ws/text-frames");

const store = () => useSessionStore.getState();
async function conversation(t, rows, { pane = false, beforeMount = () => {} } = {}) {
  t.mock.method(globalThis, "fetch", async () => Response.json({ waits: [], marks: [] }));
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, staleTime: Infinity } } });
  client.setQueryData(AGENTS_KEY, []);
  store().setCurrentConv("current");
  store().applyRead("current", rows);
  beforeMount();
  const body = pane ? h(PeerSessionPane, { tabId: "peer", sessionId: "current", title: "Active" }) : h(MessageList);
  const view = await render(h(QueryClientProvider, { client }, body));
  t.after(async () => {
    await view.unmount();
    client.clear();
    flushTextFrames();
    store().removeConversation("current");
  });
  return { ...view, setBot: enabled => view.act(() => {
    client.setQueryData(AGENTS_KEY, [{ id: "main", default: true, always_on: { enabled } }]);
  }) };
}

test("other conversations' updates never scan dormant rows, and edits and status changes still land", async t => {
  let reads = 0;
  const rows = Array.from({ length: 200 }, (_, n) => {
    const role = n % 2 ? "assistant" : "user";
    const row = { id: "m" + n, role, rowKind: role, status: "done", content: "Text " + n, timestamp: 10 + n };
    return n > 80 ? row : new Proxy(row, { get(target, name) { reads++; return target[name]; } });
  });
  const view = await conversation(t, rows);
  const first = () => view.container.querySelector(".msg-rail-dash");
  const offscreen = () => view.container.querySelector('[data-msg-slot="m1"]');
  assert.ok(offscreen().hasAttribute("data-held"));
  assert.equal(first().getAttribute("aria-label"), "Text 0");
  reads = 0;
  await view.act(() => {
    for (let i = 1; i <= 100; i++) assert.ok(store().acceptExecutionUpdate("other-run", i, "running", "other", []));
    assert.equal(reads, 0);
  });
  await view.act(() => {
    store().applyLocalChange("current", { kind: "local_patch", rowId: "m0", fields: { content: "Edited" } });
    store().applyLocalChange("current", { kind: "local_patch", rowId: "m1", fields: { status: "running" } });
  });
  assert.equal(first().getAttribute("aria-label"), "Edited");
  assert.equal(offscreen().hasAttribute("data-held"), false);
  await view.act(() => store().applyLocalChange("current", {
    kind: "local_patch", rowId: "m1", fields: { status: "done" },
  }));
  assert.ok(offscreen().hasAttribute("data-held"));
});

test("a suspended animation frame cannot strand a partial reply in another window", async t => {
  const view = await conversation(t, [{
    id: "reply", role: "assistant", rowKind: "assistant", status: "running", timestamp: 1, content: "Hello",
    blocks: [{ type: "text", id: "text:0", text: "Hello" }],
  }]);
  const frames = [];
  t.mock.method(globalThis, "requestAnimationFrame", callback => frames.push(callback));
  t.mock.method(globalThis, "cancelAnimationFrame", () => {});
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const write = (offset, text) => applyChatWsMessage({ type: "chat_response", data: {
    session_id: "current", msg_id: "user", row_id: "reply", type: "stream_event", offset,
    item_index: 0, item_id: "text:0", event: { type: "text", text },
  } });
  const shown = () => view.container.querySelector(".md-rendered").textContent.trim();
  await view.act(() => {
    write(5, " 世");
    write(7, "界");
    t.mock.timers.tick(125);
  });
  assert.equal(shown(), "Hello 世界");
  await view.act(() => {
    write(8, "!");
    frames[0](); // A late callback from the prior batch cannot steal this one.
  });
  assert.equal(shown(), "Hello 世界");
  await view.act(() => { frames.at(-1)(); t.mock.timers.tick(250); });
  assert.equal(shown(), "Hello 世界!");

  // A timer may also be throttled by the OS. Work stays bounded even then.
  await view.act(() => {
    for (let i = 0; i < 257; i++) write(9 + i, "x");
  });
  assert.equal(shown(), "Hello 世界!" + "x".repeat(256));
  await view.act(() => flushTextFrames());
  assert.equal(shown(), "Hello 世界!" + "x".repeat(257));
});

test("a return through an empty conversation opens on the latest screen again", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const rows = Array.from({ length: 200 }, (_, n) => ({
    id: "m" + n, role: "user", rowKind: "user", status: "done", content: "Message " + n, timestamp: 10 + n,
  }));
  const view = await conversation(t, rows);
  const live = () => [...view.container.querySelectorAll("[data-msg-slot]")]
    .filter(el => !el.hasAttribute("data-held")).map(el => el.dataset.msgSlot);
  const first = live();
  assert.equal(first.at(-1), "m199");
  await view.act(() => t.mock.timers.tick(200));
  assert.ok(live().length > first.length, "overscan follows the initial commit");
  await view.act(() => store().setCurrentConv("empty"));
  assert.deepEqual(live(), []);
  await view.act(() => store().setCurrentConv("current"));
  assert.deepEqual(live(), first, "return must use the opening budget");
});

for (const pane of [false, true]) {
  test((pane ? "split" : "main") + " view reads archived bot times only when its chat mode needs them", async t => {
    let timestamps = 0;
    const rows = Array.from({ length: 200 }, (_, n) => {
      const row = { id: "m" + n, role: "user", rowKind: "user", status: "done", content: "Message " + n, timestamp: 1700000000 + n * 1000 };
      return n > 80 ? row : new Proxy(row, {
        get(target, name) { if (name === "timestamp") timestamps++; return target[name]; },
      });
    });
    const view = await conversation(t, rows, { pane, beforeMount() { timestamps = 0; } });
    assert.equal(timestamps, 0, "ordinary view");
    await view.setBot(true);
    assert.ok(timestamps > 0);
    assert.ok(view.container.querySelector(".bot-time"));
    timestamps = 0;
    await view.act(() => {
      for (let i = 1; i <= 100; i++) store().acceptExecutionUpdate("peer-" + pane, i, "running", "other", []);
    });
    assert.equal(timestamps, 0, "unrelated updates in bot mode");
    await view.setBot(false);
    assert.equal(view.container.querySelector(".bot-time"), null);
  });
}
