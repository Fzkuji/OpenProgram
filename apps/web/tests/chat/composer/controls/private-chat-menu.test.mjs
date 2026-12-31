/**
 * Private chat in the desktop composer: the idle switch lives in the options
 * (`sliders`) menu right after Unattended, and PrivateChip above the composer
 * only renders once Private chat is active (draft or written).
 */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader, STUBS } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/voice/recorder": "export class VoiceRecorder { constructor() { throw new Error('No microphone'); } }",
    "../../top-bar": "export const AgentBadge = () => null; export const AgentConfigBadge = () => null; export const HarnessBadge = () => null; export const PermissionBadge = () => null;",
    "../../badges/context-badge": "export const ContextBadge = () => null;",
    "./menu-pieces": `
      import { createElement } from "react";
      export const ToolChip = ({ label, onToggle }) =>
        createElement("button", { "data-tool-chip": label, onClick: onToggle }, label);
      export const PlusMenuRow = ({ active, icon, label, keepOpen = false, trailing, title, "aria-label": ariaLabel, onSelect }) =>
        createElement(
          "button",
          {
            "data-row": label,
            "data-active": String(active),
            "data-keep-open": String(keepOpen),
            title,
            "aria-label": ariaLabel,
            onClick: onSelect,
          },
          icon,
          label,
          trailing,
        );`,
    "./knowledge-menu": "export const KnowledgeMenu = () => null;",
    "@/components/ui/dropdown-menu": `
      import { createElement } from "react";
      const Pass = ({ children }) => createElement("div", null, children);
      export const DropdownMenu = Pass, DropdownMenuContent = Pass, DropdownMenuItem = Pass, DropdownMenuTrigger = Pass;
      export const DropdownMenuSeparator = () => null;`,
  },
  replace: {
    "/components/chat/top-bar/bound-chat.tsx":
      "export const useBoundChat = () => globalThis.__privateMenuBound ?? { sessionId: null, chatKey: null };",
    "/components/chat/top-bar/menus/harness-menu.tsx":
      "export const useHarness = () => ({ harness: null, harnesses: [], entry: undefined });",
    "/components/ui/tooltip.tsx": `
      import { createElement } from "react";
      export const HoverTip = ({ children }) => children;
      export const TipBody = () => null;`,
    "/components/solar-icons/index.ts": `
      import { forwardRef, createElement } from "react";
      export const SolarIcon = forwardRef(({ name, size, fit, ...rest }, ref) =>
        createElement("span", { ref, "data-solar-icon": name, "data-fit": fit, "data-size": String(size ?? ""), ...rest }));`,
    "/lib/tabs/navigation/open-session.ts": `
      export const deleteSessionAndRefocus = async (id, after) => {
        globalThis.__privateMenuDeleted.push([id, Boolean(after)]);
      };`,
  },
});
installDom();
globalThis.fetch = async () => new Promise(() => {});

const { createElement: h, createRef } = await import("react");
const { privateChats, setPrivateChat } = await import("../../../../lib/chat/private-chats.ts");
const { ControlsCluster } = await import("../../../../components/chat/composer/controls/controls-cluster.tsx");
const { PrivateChip } = await import("../../../../components/chat/composer/environment-row/chips/private-chip.tsx");

function ComposerFixture({ plusMenuOpen = true }) {
  return h(
    "div",
    null,
    h(PrivateChip),
    h(ControlsCluster, {
      bound: null,
      chat: globalThis.__privateMenuBound?.chatKey ?? null,
      plusMenuOpen,
      setPlusMenuOpen() {},
      onPickImages() {},
      onResearch() {},
      pendingImagesCount: 0,
      pendingDocsCount: 0,
      webSearchEnabled: false,
      toggleWebSearch() {},
      fastEnabled: false,
      fastSupported: false,
      fastHint: "",
      toggleFast() {},
      unattended: false,
      toggleUnattended() {},
      sandboxEnabled: false,
      sandboxAvailable: false,
      sandboxReason: null,
      toggleSandbox() {},
      chatAgent: {},
      chatModel: undefined,
      noEnabledModels: false,
      thinking: "",
      thinkingOptions: [],
      setThinking() {},
      thinkingMenuOpen: false,
      setThinkingMenuOpen() {},
      thinkingTriggerRef: createRef(),
    }),
  );
}

afterEach(() => {
  for (const id of [...privateChats()]) setPrivateChat(id, false);
  globalThis.__privateMenuBound = { sessionId: null, chatKey: null };
  globalThis.__privateMenuDeleted = [];
  globalThis.__privateMenuRenamed = [];
});

test("idle draft hides PrivateChip and toggles Private chat from the options menu right under Unattended", async () => {
  globalThis.__privateMenuBound = { sessionId: null, chatKey: "local_draft" };
  globalThis.__privateMenuDeleted = [];
  globalThis.__privateMenuRenamed = [];

  const view = await render(h(ComposerFixture));
  try {
    // Off by default: no idle ghost button in the environment row.
    assert.equal(view.container.querySelector("[data-private-chip]"), null);

    // Row sits right after Unattended in the options menu.
    const rows = [...view.container.querySelectorAll("[data-row]")].map((el) => el.getAttribute("data-row"));
    assert.equal(rows.indexOf("Private chat"), rows.indexOf("Unattended") + 1);

    const menuRow = view.container.querySelector('[data-row="Private chat"]');
    assert.equal(menuRow.getAttribute("data-active"), "false");
    assert.equal(menuRow.getAttribute("data-keep-open"), "true");
    assert.match(menuRow.getAttribute("title") ?? "", /Not in the list/);
    assert.ok(menuRow.querySelector('[data-solar-icon="ghost"][data-fit="fill"]'));

    // Turning it on shows PrivateChip above the composer, without a duplicate ToolChip below.
    const trigger = view.container.querySelector('button[aria-label="More options"]');
    assert.ok(trigger && !trigger.className.includes("hasActive"));
    await view.act(() => menuRow.click());
    assert.equal(privateChats().has("local_draft"), true);
    assert.ok(trigger.className.includes("hasActive"));
    assert.equal(view.container.querySelector('[data-row="Private chat"]').getAttribute("data-active"), "true");
    const chip = view.container.querySelector('[data-private-chip="on"]');
    assert.ok(chip, "active draft shows PrivateChip above the composer");
    assert.equal(chip.getAttribute("aria-pressed"), "true");
    assert.match(chip.textContent, /Private chat/);
    assert.equal(view.container.querySelector('[data-tool-chip="Private chat"]'), null, "no duplicate active ToolChip");

    // Clicking the active draft chip turns Private chat back off.
    await view.act(() => chip.click());
    assert.equal(privateChats().has("local_draft"), false);
    assert.ok(!trigger.className.includes("hasActive"));
    assert.equal(view.container.querySelector("[data-private-chip]"), null);
    assert.equal(view.container.querySelector('[data-row="Private chat"]').getAttribute("data-active"), "false");
  } finally {
    await view.unmount();
  }
});

test("a written non-private conversation omits both PrivateChip and the options menu row", async () => {
  globalThis.__privateMenuBound = { sessionId: "s_plain", chatKey: "s_plain" };
  globalThis.__privateMenuDeleted = [];
  globalThis.__privateMenuRenamed = [];

  const view = await render(h(ComposerFixture));
  try {
    assert.equal(view.container.querySelector("[data-private-chip]"), null);
    assert.equal(view.container.querySelector('[data-row="Private chat"]'), null);
  } finally {
    await view.unmount();
  }
});

test("a written private conversation shows both the active PrivateChip and an End action in the options menu", async () => {
  globalThis.__privateMenuBound = { sessionId: "s_priv", chatKey: "s_priv" };
  globalThis.__privateMenuDeleted = [];
  globalThis.__privateMenuRenamed = [];
  setPrivateChat("s_priv", true);

  const view = await render(h(ComposerFixture));
  try {
    const chip = view.container.querySelector('[data-private-chip="on"]');
    assert.ok(chip);
    assert.equal(chip.getAttribute("aria-label"), "Private chat. End and delete it");

    const rows = [...view.container.querySelectorAll("[data-row]")].map((el) => el.getAttribute("data-row"));
    assert.equal(rows.indexOf("Private chat"), rows.indexOf("Unattended") + 1);

    const menuRow = view.container.querySelector('[data-row="Private chat"]');
    assert.equal(menuRow.getAttribute("data-active"), "true");
    assert.equal(menuRow.getAttribute("data-keep-open"), "false");
    assert.match(menuRow.textContent, /Private chat.*End/);
    assert.equal(menuRow.getAttribute("aria-label"), "Private chat. End and delete it");
    assert.match(menuRow.getAttribute("title") ?? "", /End this private chat and delete it/);

    await view.act(() => menuRow.click());
    assert.deepEqual(globalThis.__privateMenuDeleted, [["s_priv", false]]);

    await view.act(() => chip.click());
    assert.deepEqual(globalThis.__privateMenuDeleted, [["s_priv", false], ["s_priv", false]]);
  } finally {
    await view.unmount();
  }
});

test("no chatKey hides both PrivateChip and the options menu row", async () => {
  globalThis.__privateMenuBound = { sessionId: null, chatKey: null };
  globalThis.__privateMenuDeleted = [];
  globalThis.__privateMenuRenamed = [];

  const view = await render(h(ComposerFixture));
  try {
    assert.equal(view.container.querySelector("[data-private-chip]"), null);
    assert.equal(view.container.querySelector('[data-row="Private chat"]'), null);
  } finally {
    await view.unmount();
  }
});
