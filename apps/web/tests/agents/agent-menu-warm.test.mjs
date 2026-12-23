// The Agent menu shows every Agent's character. Their shapes are prepared when
// the pointer or the focus reaches the chip (components/avatar/bot/warm.ts):
// not at page load, and not for an Agent pictured by something else.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installDom, render } from "../_support/dom.mjs";
import { installLoader } from "../_support/load.mjs";

installDom({ pathname: "/chat" });
const agents = [
  { id: "main", name: "Main", default: true, avatar: { kind: "bot", shape: "cloud", color: "blue" } },
  { id: "a", name: "A", avatar: { kind: "bot", shape: "cat", color: "green" } },
  { id: "b", name: "B", avatar: { kind: "letter", letter: "B" } },
  { id: "c", name: "C", avatar: { kind: "bot", shape: "rocket", color: "pink" } },
];
globalThis.__agents = agents;
globalThis.__asked = [];
installLoader({ stubs: {
  "@/lib/agents/agents-query": "export const useAgents = () => ({ data: globalThis.__agents, refetch: async () => {} });",
  "./harness-menu": "export const HarnessAgentBadge = () => null; export const useHarness = () => ({ harness: null });",
}, replace: {
  "/components/avatar/bot/warm.ts": `const ask = (kind) => (shape) => globalThis.__asked.push([kind, shape]);
    export const wantShape = ask("want"), warmShapes = ask("warm"), startWarming = () => {}, shapeReady = () => false, watchShapes = () => () => {};`,
} });
const { createElement } = await import("react");
const { AgentConfigBadge } = await import("../../components/chat/top-bar/menus/agent-config-menu.tsx");
const { AvatarPicker } = await import("../../components/avatar/index.ts");
const { BOT_SHAPES } = await import("../../components/avatar/bot/catalog.ts");

for (const event of ["pointerover", "focusin"]) {
  test(`${event} on the chip prepares the menu's characters, and nothing before does`, async () => {
    globalThis.__asked.length = 0;
    const view = await render(createElement(AgentConfigBadge, { id: "chip" }));
    try {
      assert.deepEqual(globalThis.__asked, [["want", "cloud"]]);
      await view.act(() => {
        const reached = new window.Event(event, { bubbles: true });
        Object.assign(reached, { relatedTarget: null, pointerType: "mouse" });
        view.container.querySelector("#chip").dispatchEvent(reached);
      });
      assert.deepEqual(globalThis.__asked.slice(1), [["warm", ["cloud", "cat", "rocket"]]]);
    } finally {
      await view.unmount();
    }
  });
}

test("the picker's shapes are samples: prepared in idle time, not ahead of an Agent's own character", async () => {
  globalThis.__asked.length = 0;
  const view = await render(createElement(AvatarPicker, { value: agents[1].avatar, name: "A", sources: ["bot"], onChange() {} }));
  try {
    assert.deepEqual(globalThis.__asked, BOT_SHAPES.map((shape) => ["warm", [shape]]));
  } finally {
    await view.unmount();
  }
});
