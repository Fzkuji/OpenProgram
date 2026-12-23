import assert from "node:assert/strict";
import test from "node:test";
import { installDom, render } from "../../../_support/dom.mjs";
import { installLoader } from "../../../_support/load.mjs";

// Render hover content inline, without a portal.
installLoader({
  stubs: {
    "@radix-ui/react-tooltip": `
      export const Provider = ({ children }) => children;
      export const Root = ({ open, children }) => open ? children : null;
      export { Provider as Trigger, Provider as Portal, Provider as Content };
      export const Arrow = () => null;
    `,
  },
});
installDom({ pathname: "/s/source" });

const { createElement: h } = await import("react");
const { setNavigate } = await import("../../../../lib/nav/navigate.ts");
const { forgetConversationDetails, setConversationDetails } = await import("../../../../lib/chat/conversation-details.ts");
const { useCenterTabs } = await import("../../../../lib/tabs/center-tabs-store.ts");
const { TranscriptScopeContext } = await import("../../../../components/chat/messages/list/transcript-view-scope.tsx");
const { AgentBranchBanner } = await import("../../../../components/chat/messages/cards/agent-branch-banner.tsx");
const { ReceivedMessageRow } = await import("../../../../components/chat/messages/cards/agent-event-row.tsx");
const { SpawnedFromCard } = await import("../../../../components/chat/messages/cards/spawned-from-card.tsx");
const { AttachCard } = await import("../../../../components/chat/messages/cards/attach-card.tsx");

for (const [platform, key, primary] of [["MacIntel", "⌘", "metaKey"], ["Win32", "Ctrl", "ctrlKey"]]) {
  test(`${platform} opens related conversations side by side only with the displayed key`, async t => {
    const saved = Object.getOwnPropertyDescriptor(globalThis, "navigator");
    Object.defineProperty(globalThis, "navigator", { value: { platform, userAgent: "test" }, configurable: true });
    const initial = useCenterTabs.getState();
    const routes = [];
    setNavigate(path => routes.push(path));
    setConversationDetails("source", { spawned_branch: { caller_session_id: "peer", caller_id: "parent" } });
    t.after(() => {
      if (saved) Object.defineProperty(globalThis, "navigator", saved);
      else delete globalThis.navigator;
      forgetConversationDetails("source");
      setNavigate(null);
      useCenterTabs.setState(initial, true);
    });
    const view = await render(h(TranscriptScopeContext.Provider, { value: { sessionId: "source", viewKey: "source" } },
      h(AgentBranchBanner, { sessionId: "source" }),
      h(SpawnedFromCard, { msg: { id: "child", spawnedFrom: { sessionId: "peer", callerId: "parent" } } }),
      h(ReceivedMessageRow, { msg: { id: "reply" }, receipt: { address: "peer", body: "", kind: "reply" } }),
      h(AttachCard, { msg: { id: "attachment", attach: { session_id: "peer" } } }),
    ));
    t.after(view.unmount);
    await view.act(() => view.container.querySelector(".attach-card-row").click());
    const click = async (label, modifier, split) => {
      const button = view.container.querySelector(`button[aria-label="${label}"]`) ??
        [...view.container.querySelectorAll("button")].find(b => b.textContent === label);
      assert.ok(button, label);
      await view.act(() => {
        useCenterTabs.setState(initial, true);
        button.dispatchEvent(Object.assign(new window.Event("click", { bubbles: true }), {
          metaKey: modifier === "metaKey", ctrlKey: modifier === "ctrlKey",
        }));
      });
      assert.deepEqual(routes.splice(0), ["/s/peer"]);
      const { groups, tabs } = useCenterTabs.getState();
      assert.equal(groups.length, Number(split), `${label} with ${modifier}`);
      if (split) {
        assert.deepEqual(groups[0].memberIds.map(id => tabs.find(t => t.id === id).sessionId), ["source", "peer"]);
      }
    };
    for (const label of ["Open source conversation", "Open conversation", "Open peer session", "Back to source conversation"]) {
      for (const modifier of [null, "metaKey", "ctrlKey"]) await click(label, modifier, modifier === primary);
    }
    await click("Open in split view", null, true);
    const tips = [];
    for (const button of view.container.querySelectorAll("button")) {
      // A tip comes at once for a focused control the pointer is on, and goes with the focus.
      await view.act(() => ["pointerover", "focusin"].forEach(type => button.dispatchEvent(new window.Event(type, { bubbles: true }))));
      const detail = view.container.querySelector(".hover-tip-detail")?.textContent;
      if (detail?.includes("click to open in split view")) tips.push(detail);
      await view.act(() => button.dispatchEvent(new window.Event("focusout", { bubbles: true })));
    }
    assert.deepEqual(tips, Array(3).fill(`Hold ${key} and click to open in split view`));
  });
}
