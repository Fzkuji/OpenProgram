// Tests for PermissionBadge DropdownMenu + MenuRow + live 1–5 keyboard selection,
// plus Web/Desktop Shift+Tab (app.permissionCycle) and Ctrl+O (app.toolsExpand).
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const DROPDOWN = `
import { createElement as h } from "react";
export const DropdownMenu = ({ children }) => h("div", { "data-dropdown": "1" }, children);
export const DropdownMenuTrigger = ({ children }) => children;
export const DropdownMenuContent = ({ children, onKeyDown }) =>
  h("div", { role: "menu", tabIndex: -1, onKeyDown }, children);
export const DropdownMenuItem = ({ children, onSelect, disabled }) =>
  h("div", {
    role: "menuitem",
    "aria-disabled": disabled ? "true" : undefined,
    onClick: () => { if (!disabled) onSelect?.(); },
  }, children);
`;

installLoader({
  replace: {
    "/components/ui/dropdown-menu.tsx": DROPDOWN,
    "/components/chat/composer/controls/toggles/use-permission-mode.ts": `
      export const usePermissionMode = () => globalThis.__permHook;
    `,
  },
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/solar-icons": "export const SolarIcon = () => null;",
    "@/components/ui/tooltip": "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
  },
});
installDom({ pathname: "/chat" });
window.Element.prototype.getClientRects = function getClientRects() {
  return this.isConnected ? [this.getBoundingClientRect()] : [];
};

const { createElement: h, Fragment } = await import("react");
const { PermissionBadge } = await import("../../components/chat/top-bar/menus/permission-menu.tsx");
const {
  ChatShortcuts,
  nextPermissionMode,
  permissionCycleKeyFree,
  toolsExpandKeyFree,
} = await import("../../components/chat/composer/chat-shortcuts.tsx");
const { ExecutionStrip } = await import("../../components/chat/messages/execution/execution-strip.tsx");
const { StepExpansionScope, toggleActiveTurnTools } = await import(
  "../../components/chat/messages/execution/step-expansion.tsx"
);
const { configureKeybindings, dispatchKeydown } = await import("../../lib/keybindings/registry.ts");
const { useSessionStore } = await import("../../lib/session-store/index.ts");

configureKeybindings({ surfaces: ["web"], platform: "mac" });

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
  useSessionStore.setState({ currentSessionId: null, activeChatKey: null, messageOrder: {}, stepExpansion: {} });
});

function press(target, key, opts = {}) {
  const event = new Event("keydown", { bubbles: true, cancelable: true });
  Object.assign(event, { key, code: opts.code ?? "", metaKey: false, ctrlKey: false, altKey: false, shiftKey: false, repeat: false, ...opts });
  target.dispatchEvent(event);
  return event;
}

describe("PermissionBadge DropdownMenu + MenuRow + 1–5 shortcuts", () => {
  test("renders accessible menu items with MenuKey badges and selects options on 1–5 keypress", async () => {
    const picked = [];
    globalThis.__permHook = {
      mode: "auto",
      pending: false,
      error: null,
      refresh() {},
      set: (value) => picked.push(value),
      options: [
        { value: "bypass", label: "Bypass permissions", key: "1", description: "Skips routine approvals", isDefault: true, danger: true },
        { value: "auto", label: "Auto", key: "2", description: "Fixed rules decide" },
        { value: "ask", label: "Manual", key: "3", description: "Always ask" },
        { value: "plan", label: "Plan", key: "4", description: "Create a plan first" },
      ],
    };

    view = await render(h(PermissionBadge));
    const items = [...view.container.querySelectorAll('[role="menuitem"]')];
    assert.equal(items.length, 4);
    const kbds = [...view.container.querySelectorAll("kbd")].map((el) => el.textContent);
    assert.deepEqual(kbds, ["1", "2", "3", "4"]);

    const menu = view.container.querySelector('[role="menu"]');
    await view.act(() => press(menu, "3"));
    assert.deepEqual(picked, ["ask"]);

    await view.act(() => press(menu, "4"));
    assert.deepEqual(picked, ["ask", "plan"]);

    // Modifier keys or out-of-range keys are ignored.
    await view.act(() => {
      press(menu, "1", { metaKey: true });
      press(menu, "2", { ctrlKey: true });
      press(menu, "9");
    });
    assert.deepEqual(picked, ["ask", "plan"]);

    // Clicking a menuitem selects it as well.
    await view.act(() => items[0].click());
    assert.deepEqual(picked, ["ask", "plan", "bypass"]);
  });
});

describe("Shift+Tab (app.permissionCycle) and Ctrl+O (app.toolsExpand)", () => {
  test("nextPermissionMode wraps around options", () => {
    const opts = [{ value: "bypass" }, { value: "auto" }, { value: "ask" }, { value: "plan" }];
    assert.equal(nextPermissionMode("bypass", opts), "auto");
    assert.equal(nextPermissionMode("plan", opts), "bypass");
    assert.equal(nextPermissionMode("bypass", [{ value: "bypass" }]), null);
  });

  test("permissionCycleKeyFree allows composer/body and yields inside forms, dialogs, menus, and inputs", () => {
    const host = document.createElement("div");
    document.body.append(host);
    const setActive = (el) => Object.defineProperty(document, "activeElement", {
      value: el,
      configurable: true,
    });
    try {
      const tab = { key: "Tab", code: "Tab" };
      setActive(document.body);
      assert.equal(permissionCycleKeyFree(tab, document), true);

      host.innerHTML = `<textarea data-composer-input="true"></textarea>`;
      setActive(host.querySelector("textarea"));
      assert.equal(permissionCycleKeyFree(tab, document), true);

      host.innerHTML = `<input id="other" />`;
      setActive(host.querySelector("#other"));
      assert.equal(permissionCycleKeyFree(tab, document), false);

      host.innerHTML = `<form><button id="btn">Submit</button></form>`;
      setActive(host.querySelector("#btn"));
      assert.equal(permissionCycleKeyFree(tab, document), false);

      host.innerHTML = `<div data-question-card="1"><div data-decision="1">Approval required</div><button id="allow">Allow once</button></div>`;
      setActive(host.querySelector("#allow"));
      assert.equal(permissionCycleKeyFree(tab, document), false);

      host.innerHTML = `<div data-decision="1"><button id="deny">Deny</button></div>`;
      setActive(host.querySelector("#deny"));
      assert.equal(permissionCycleKeyFree(tab, document), false);

      host.innerHTML = `<div role="dialog"><button id="ok">OK</button></div>`;
      setActive(host.querySelector("#ok"));
      assert.equal(permissionCycleKeyFree(tab, document), false);
      assert.equal(toolsExpandKeyFree(document), false);
    } finally {
      setActive(document.body);
      host.remove();
    }
  });

  test("Shift+Tab invokes onCyclePermission and Ctrl+O toggles only the active turn's ExecutionStrips", async () => {
    let cycled = 0;
    useSessionStore.setState({
      currentSessionId: "s-keys",
      activeChatKey: "s-keys",
      messageOrder: { "s-keys": ["r-old", "r-active"] },
    });

    view = await render(h(Fragment, null,
      h(ChatShortcuts, {
        sessionId: "s-keys",
        chat: "s-keys",
        bound: true,
        talks: true,
        onCyclePermission: () => { cycled += 1; },
      }),
      h(StepExpansionScope, { view: "s-keys", row: "r-old" },
        h(ExecutionStrip, { expansionId: "old-1", label: "Earlier step" }, h("div", null, "old body"))),
      h(StepExpansionScope, { view: "s-keys", row: "r-active" },
        h(ExecutionStrip, { expansionId: "act-1", label: "Active step 1" }, h("div", null, "body 1")),
        h(ExecutionStrip, { expansionId: "act-2", label: "Active step 2" }, h("div", null, "body 2"))),
    ));

    // Shift+Tab fires app.permissionCycle.
    let prevented = false;
    await view.act(() => dispatchKeydown({
      key: "Tab", code: "Tab", shiftKey: true, ctrlKey: false, altKey: false, metaKey: false, repeat: false,
      preventDefault() { prevented = true; },
    }));
    assert.equal(cycled, 1);
    assert.equal(prevented, true);

    const toggles = () => [...view.container.querySelectorAll(".tl-toggle")].map((b) => b.getAttribute("aria-expanded"));
    assert.deepEqual(toggles(), ["false", "false", "false"]);

    // Ctrl+O expands both strips of the active turn, leaving earlier turn collapsed.
    await view.act(() => dispatchKeydown({
      key: "o", code: "KeyO", shiftKey: false, ctrlKey: true, altKey: false, metaKey: false, repeat: false,
      preventDefault() {},
    }));
    assert.deepEqual(toggles(), ["false", "true", "true"]);

    // Second Ctrl+O collapses both strips of the active turn.
    await view.act(() => dispatchKeydown({
      key: "o", code: "KeyO", shiftKey: false, ctrlKey: true, altKey: false, metaKey: false, repeat: false,
      preventDefault() {},
    }));
    assert.deepEqual(toggles(), ["false", "false", "false"]);

    // Direct helper returns false for unknown view.
    assert.equal(toggleActiveTurnTools("missing-view"), false);
  });
});
