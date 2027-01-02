// Tests for Web Esc Esc double-Escape rewind shortcut guards & timing,
// plus RewindPicker rich checkpoint diff stats (+N −M, file count badge, timestamp).
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const DIALOG = `
import { createElement as h } from "react";
export const Dialog = ({ open, children }) => (open ? h("div", { "data-dialog-root": "1" }, children) : null);
export const DialogContent = ({ children, showCloseButton: _s, onOpenAutoFocus: _f, ...rest }) => h("div", { role: "dialog", ...rest }, children);
export const DialogHeader = ({ children }) => h("div", null, children);
export const DialogTitle = ({ children }) => h("h2", null, children);
export const DialogDescription = ({ children }) => h("p", null, children);
`;

const pickedCalls = [];
globalThis.__pickedCalls = pickedCalls;

installLoader({
  replace: {
    "/components/ui/dialog.tsx": DIALOG,
    "/lib/chat/rewind/rewind-actions.ts": `
      export const openRewindPicker = (sid) => { globalThis.__openedRewind?.push(sid); };
      export const closeRewindPicker = () => { globalThis.__closedRewind = (globalThis.__closedRewind ?? 0) + 1; };
      export const pickRewindPoint = (sid, point) => { globalThis.__pickedCalls.push({ sid, msgId: point.msg_id }); };
    `,
    "/components/chat/composer/controls/toggles/use-permission-mode.ts": `
      export const usePermissionMode = () => ({ mode: "auto", options: [], pending: false, set() {} });
    `,
  },
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/solar-icons": "export const SolarIcon = () => null;",
    "@/components/ui/tooltip": "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
    "@/lib/chat/transcript/message-attachments": `
      export const parseAttachments = (raw) => ({ text: String(raw ?? ""), attachments: [], recordings: [] });
    `,
  },
});
installDom({ pathname: "/chat" });
window.Element.prototype.getClientRects = function getClientRects() {
  return this.isConnected ? [this.getBoundingClientRect()] : [];
};

const { createElement: h } = await import("react");
const { ChatShortcuts } = await import("../../components/chat/composer/chat-shortcuts.tsx");
const {
  DOUBLE_ESCAPE_WINDOW_MS,
  canTriggerDoubleEscapeRewind,
  evaluateDoubleEscape,
  loadRewindActions,
  rewindEscapeKeyFree,
  triggerDoubleEscapeRewindOpen,
} = await import("../../components/chat/rewind/double-escape-rewind.ts");
const { RewindPicker } = await import("../../components/chat/rewind/rewind-picker.tsx");
const { useRewindStore } = await import("../../lib/chat/rewind/rewind-store.ts");
const { useSessionStore } = await import("../../lib/session-store/index.ts");

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
  pickedCalls.length = 0;
  globalThis.__openedRewind = [];
  document.body.classList.remove("slash-menu-open");
  useRewindStore.setState({ flow: null, picker: null, marks: {}, uploading: {}, refillFiles: {}, retractRefills: {} });
  useSessionStore.setState({
    currentSessionId: null,
    activeChatKey: null,
    composerDrafts: {},
    runningTasks: {},
    pendingDecisions: [],
    conversations: {},
    wsStatus: "open",
  });
});

function escEvent(overrides = {}) {
  const event = new Event("keydown", { bubbles: true, cancelable: true });
  Object.assign(event, {
    key: "Escape",
    code: "Escape",
    metaKey: false,
    ctrlKey: false,
    altKey: false,
    shiftKey: false,
    repeat: false,
    isComposing: false,
    ...overrides,
  });
  return event;
}

describe("Double-Escape (Esc Esc) rewind shortcut", () => {
  test("evaluateDoubleEscape enforces 400ms window and resets on non-Esc, repeat, modifier, or prevented Esc", () => {
    const state = { lastAt: 0 };
    const ready = () => true;
    const bare = {
      key: "Escape", code: "Escape", metaKey: false, ctrlKey: false,
      altKey: false, shiftKey: false, repeat: false, defaultPrevented: false,
    };

    // Single tap sets anchor, does not fire.
    assert.equal(evaluateDoubleEscape(state, bare, ready, 1000, DOUBLE_ESCAPE_WINDOW_MS), false);
    // Second tap within 400ms fires and resets anchor.
    assert.equal(evaluateDoubleEscape(state, bare, ready, 1300, DOUBLE_ESCAPE_WINDOW_MS), true);
    assert.equal(state.lastAt, 0);

    // Second tap AFTER 400ms does NOT fire, starts fresh anchor.
    assert.equal(evaluateDoubleEscape(state, bare, ready, 2000, DOUBLE_ESCAPE_WINDOW_MS), false);
    assert.equal(evaluateDoubleEscape(state, bare, ready, 2450, DOUBLE_ESCAPE_WINDOW_MS), false);
    assert.equal(state.lastAt, 2450);

    // Intervening character key resets anchor.
    assert.equal(evaluateDoubleEscape(state, { ...bare, key: "a", code: "KeyA" }, ready, 2500), false);
    assert.equal(state.lastAt, 0);
    assert.equal(evaluateDoubleEscape(state, bare, ready, 2600), false);

    // Key repeat, modifiers, or defaultPrevented reset anchor and never fire.
    assert.equal(evaluateDoubleEscape(state, { ...bare, repeat: true }, ready, 2700), false);
    assert.equal(state.lastAt, 0);
    assert.equal(evaluateDoubleEscape(state, bare, ready, 3000), false);
    assert.equal(evaluateDoubleEscape(state, { ...bare, shiftKey: true }, ready, 3100), false);
    assert.equal(state.lastAt, 0);

    // Prevented first Esc (e.g. closing dialog or stopping stream) never pairs with second Esc.
    assert.equal(evaluateDoubleEscape(state, { ...bare, defaultPrevented: true }, ready, 4000), false);
    assert.equal(evaluateDoubleEscape(state, bare, ready, 4150), false);

    // IME composition Escape resets anchor and never fires.
    assert.equal(evaluateDoubleEscape(state, { ...bare, isComposing: true }, ready, 4200), false);
    assert.equal(state.lastAt, 0);
    assert.equal(evaluateDoubleEscape(state, bare, ready, 4250), false);
  });

  test("rewindEscapeKeyFree yields for dialogs, native dialog[open], menus, popovers, slash menu, voice, approval cards, and non-composer inputs/contenteditable", () => {
    const host = document.createElement("div");
    document.body.append(host);
    const setActive = (el) => Object.defineProperty(document, "activeElement", { value: el, configurable: true });
    try {
      setActive(document.body);
      assert.equal(rewindEscapeKeyFree(document), true);

      host.innerHTML = `<textarea data-composer-input="true"></textarea>`;
      setActive(host.querySelector("textarea"));
      assert.equal(rewindEscapeKeyFree(document), true);

      host.innerHTML = `<div role="dialog">Modal</div>`;
      assert.equal(rewindEscapeKeyFree(document), false);

      // Native <dialog open> blocks Esc Esc, whereas closed <dialog> does not.
      host.innerHTML = `<dialog open>Native modal</dialog>`;
      assert.equal(rewindEscapeKeyFree(document), false);
      host.innerHTML = `<dialog>Closed native modal</dialog>`;
      assert.equal(rewindEscapeKeyFree(document), true);

      host.innerHTML = `<div data-slot="popover-content">Popover</div>`;
      assert.equal(rewindEscapeKeyFree(document), false);

      host.innerHTML = `<div role="menu">Menu</div>`;
      assert.equal(rewindEscapeKeyFree(document), false);

      host.innerHTML = `<div role="listbox">Mentions</div>`;
      assert.equal(rewindEscapeKeyFree(document), false);

      host.innerHTML = `<div data-decision="1">Approval card</div>`;
      assert.equal(rewindEscapeKeyFree(document), false);

      host.innerHTML = `<div data-composer-box="" data-voice="recording"></div>`;
      assert.equal(rewindEscapeKeyFree(document), false);

      host.innerHTML = "";
      document.body.classList.add("slash-menu-open");
      assert.equal(rewindEscapeKeyFree(document), false);
      document.body.classList.remove("slash-menu-open");

      host.innerHTML = `<input id="search" />`;
      setActive(host.querySelector("#search"));
      assert.equal(rewindEscapeKeyFree(document), false);

      // Bare contenteditable, empty contenteditable="", and descendants outside composer all block.
      host.innerHTML = `<div id="ce-bare" contenteditable><span id="ce-child">x</span></div>`;
      setActive(host.querySelector("#ce-bare"));
      assert.equal(rewindEscapeKeyFree(document), false);
      setActive(host.querySelector("#ce-child"));
      assert.equal(rewindEscapeKeyFree(document), false);

      host.innerHTML = `<div id="ce-empty" contenteditable=""></div>`;
      setActive(host.querySelector("#ce-empty"));
      assert.equal(rewindEscapeKeyFree(document), false);

      host.innerHTML = `<div id="ce-false" contenteditable="false"></div>`;
      setActive(host.querySelector("#ce-false"));
      assert.equal(rewindEscapeKeyFree(document), true);
    } finally {
      setActive(document.body);
      host.remove();
    }
  });

  test("ChatShortcuts evaluates first Esc synchronously (no dialog/stream race) and calls preventDefault synchronously on 2nd Esc", async () => {
    const opened = [];
    useSessionStore.setState({
      currentSessionId: "s-esc",
      activeChatKey: "s-esc",
      composerDrafts: { "s-esc": "" },
      runningTasks: {},
      pendingDecisions: [],
      wsStatus: "open",
    });

    view = await render(h(ChatShortcuts, {
      sessionId: "s-esc",
      chat: "s-esc",
      bound: true,
      talks: true,
      onOpenRewind: (sid) => opened.push(sid),
    }));

    // Cold-start dialog-dismiss race regression: Esc #1 fires while a modal dialog is open,
    // and the dialog is immediately removed right after Esc #1. Esc #1 MUST NOT arm st.lastAt.
    const host = document.createElement("div");
    host.innerHTML = `<div role="dialog">Open modal</div>`;
    document.body.append(host);
    try {
      await view.act(() => {
        window.dispatchEvent(escEvent());
        host.innerHTML = ""; // dialog dismissed right after Esc #1
      });
      // A single bare Esc immediately after dialog dismissal must NOT open RewindPicker.
      await view.act(() => { window.dispatchEvent(escEvent()); });
      assert.deepEqual(opened, []);
    } finally {
      host.remove();
    }

    // Clear state by typing a non-Esc key, then test cold-start streaming-cancel race.
    await view.act(() => { window.dispatchEvent(escEvent({ key: "a", code: "KeyA" })); });
    useSessionStore.setState({ runningTasks: { "s-esc": { execution_id: "e0" } } });
    await view.act(() => {
      window.dispatchEvent(escEvent());
      useSessionStore.setState({ runningTasks: {} }); // stream stopped right after Esc #1
    });
    await view.act(() => { window.dispatchEvent(escEvent()); });
    assert.deepEqual(opened, []);

    // Now test legitimate Esc Esc: Esc #1 does not preventDefault; Esc #2 synchronously calls
    // preventDefault() and opens RewindPicker.
    await view.act(() => { window.dispatchEvent(escEvent({ key: "a", code: "KeyA" })); });
    const ev1 = escEvent();
    const ev2 = escEvent();
    await view.act(() => {
      window.dispatchEvent(ev1);
      assert.equal(ev1.defaultPrevented, false);
      assert.deepEqual(opened, []);
      window.dispatchEvent(ev2);
      assert.equal(ev2.defaultPrevented, true);
    });
    assert.deepEqual(opened, ["s-esc"]);

    // Non-empty composer blocks Esc Esc.
    useSessionStore.setState({ composerDrafts: { "s-esc": "unsent draft" } });
    await view.act(() => {
      window.dispatchEvent(escEvent());
      window.dispatchEvent(escEvent());
    });
    assert.deepEqual(opened, ["s-esc"]);

    // Active streaming turn blocks Esc Esc, and stopping does NOT leave Esc #1 armed.
    useSessionStore.setState({ composerDrafts: { "s-esc": "" }, runningTasks: { "s-esc": { execution_id: "e1" } } });
    await view.act(() => { window.dispatchEvent(escEvent()); });
    useSessionStore.setState({ runningTasks: {} });
    await view.act(() => { window.dispatchEvent(escEvent()); });
    assert.deepEqual(opened, ["s-esc"]);

    // Pending approval/question decision blocks Esc Esc.
    useSessionStore.setState({ pendingDecisions: [{ id: "d1", sessionId: "s-esc" }] });
    assert.equal(canTriggerDoubleEscapeRewind({ sessionId: "s-esc", chat: "s-esc", active: true, talks: true }), false);
    await view.act(() => {
      window.dispatchEvent(escEvent());
      window.dispatchEvent(escEvent());
    });
    assert.deepEqual(opened, ["s-esc"]);

    // Already open RewindPicker blocks re-triggering.
    useSessionStore.setState({ pendingDecisions: [] });
    useRewindStore.setState({ picker: { sessionId: "s-esc", points: [] } });
    assert.equal(canTriggerDoubleEscapeRewind({ sessionId: "s-esc", chat: "s-esc", active: true, talks: true }), false);
  });

  test("loadRewindActions clears cached promise on transient chunk error so subsequent Esc Esc recovers", async () => {
    let attempts = 0;
    const opened = [];
    const flakyImport = async () => {
      attempts += 1;
      if (attempts === 1) throw new Error("transient chunk load failure");
      return { openRewindPicker: (sid) => opened.push(sid) };
    };

    const firstOk = await triggerDoubleEscapeRewindOpen("s-retry", undefined, () => loadRewindActions(flakyImport));
    assert.equal(firstOk, false);
    assert.deepEqual(opened, []);

    const secondOk = await triggerDoubleEscapeRewindOpen("s-retry", undefined, () => loadRewindActions(flakyImport));
    assert.equal(secondOk, true);
    assert.deepEqual(opened, ["s-retry"]);
    assert.equal(attempts, 2);
  });
});

describe("RewindPicker rich checkpoint diff stats", () => {
  test("renders file count badge, +N −M line stats, timestamp, conversation-only badge, and supports keyboard pick", async () => {
    const now = 1_700_000_600_000;
    useRewindStore.setState({
      picker: {
        sessionId: "s-pick",
        points: [
          {
            msg_id: "u1",
            user_text: "Refactor authentication",
            file_count: 2,
            additions: 14,
            deletions: 3,
            created_at: 1_700_000_300,
            code_available: true,
          },
          {
            msg_id: "u2",
            user_text: "Ask a quick question",
            file_count: 0,
            additions: 0,
            deletions: 0,
            created_at: 1_700_000_540,
            code_available: false,
          },
        ],
      },
    });

    view = await render(h(RewindPicker, { now }));
    const options = [...view.container.querySelectorAll('[role="option"]')];
    assert.equal(options.length, 2);

    // Row 0: file count badge + +14 −3 diff stats + 5 min ago timestamp.
    assert.equal(options[0].querySelector("[data-rewind-files]")?.textContent, "2 files");
    assert.equal(options[0].querySelector("[data-rewind-diff]")?.textContent, "+14−3");
    assert.equal(options[0].querySelector("[data-rewind-time]")?.textContent, "5 min ago");
    assert.ok(options[0].querySelector("[data-rewind-time]")?.getAttribute("data-tip"));
    assert.equal(options[0].querySelector("[data-rewind-code-unavailable]"), null);

    // Row 1: no file badge or diff stats, shows Conversation only badge + 1 min ago.
    assert.equal(options[1].querySelector("[data-rewind-files]"), null);
    assert.equal(options[1].querySelector("[data-rewind-diff]"), null);
    assert.equal(options[1].querySelector("[data-rewind-code-unavailable]")?.textContent, "Conversation only");
    assert.equal(options[1].querySelector("[data-rewind-time]")?.textContent, "1 min ago");

    // Newest row (index 1) starts selected; ArrowUp moves to index 0; Enter picks u1.
    const listbox = view.container.querySelector('[role="listbox"]');
    assert.equal(options[1].getAttribute("aria-selected"), "true");
    await view.act(() => {
      listbox.dispatchEvent(Object.assign(new Event("keydown", { bubbles: true, cancelable: true }), { key: "ArrowUp" }));
    });
    assert.equal(options[0].getAttribute("aria-selected"), "true");
    await view.act(() => {
      listbox.dispatchEvent(Object.assign(new Event("keydown", { bubbles: true, cancelable: true }), { key: "Enter" }));
    });
    assert.deepEqual(pickedCalls, [{ sid: "s-pick", msgId: "u1" }]);
  });
});
