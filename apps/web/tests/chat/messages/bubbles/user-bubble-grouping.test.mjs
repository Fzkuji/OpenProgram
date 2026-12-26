import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom } from "../../../_support/dom.mjs";

const storeState = {
  currentSessionId: "S",
  messageOrder: { S: [] },
  rowsByView: { S: {} },
};

installLoader({
  stubs: {
    "@/lib/session-store": `
      export const useSessionStore = (selector) => selector(globalThis.__burstStoreState);
    `,
    "@/lib/i18n":
      'export const useTranslation = () => ({ text: (en) => en });',
    "@/lib/prefs/user-profile":
      'export const useUserProfile = () => ({ name: "User", avatar: {} });',
    "./message-actions": `
      import { createElement } from "react";
      export const MessageActions = ({ msg, hideTimestamp, className, ariaHidden }) =>
        createElement("div", {
          className: ["message-actions", className].filter(Boolean).join(" "),
          "aria-hidden": ariaHidden || undefined,
          "data-hide-ts": hideTimestamp ? "1" : "0",
          "data-for": msg.id,
        });
    `,
    "../attachments/user-attachments": `
      import { createElement } from "react";
      export const AttachmentChips = ({ variant }) =>
        createElement("div", { className: "stub-attachments", "data-variant": variant ?? "compact" });
    `,
    "@/lib/chat/transcript/message-attachments":
      "export const parseAttachments = (text) => (globalThis.__mockParseAttachments ? globalThis.__mockParseAttachments(text) : { attachments: [], text, recordings: [] });",
    "../../recording/recording-card":
      "export const RecordingCard = () => null;",
    "../../rewind/rewind-context-menu":
      "export const RewindContextMenu = ({ children }) => children;",
    "../editing/message-editor":
      "export const MessageEditor = () => null;",
    "@/components/ui/button":
      'export const buttonVariants = () => "btn";',
    "@/components/ui/disclosure-motion":
      "export const MotionDrawer = ({ open, children }) => (open ? children : null);",
    "@/components/solar-icons":
      "export const SolarIcon = () => null;",
    "../list/transcript-view-scope":
      'export const useRowSessionId = (own) => own ?? "S";',
    "./markdown":
      'export const renderUserMarkdown = (s) => `<span class="md-rendered"><p>${s}</p></span>`;',
  },
});

installDom();
const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { UserBubble, canGroupUserMessages, goesOnFrom } = await import(
  "../../../../components/chat/messages/bubbles/user-bubble.tsx"
);

function seed(rows) {
  storeState.messageOrder = { S: rows.map((r) => r.id) };
  storeState.rowsByView = { S: Object.fromEntries(rows.map((r) => [r.id, r])) };
  globalThis.__burstStoreState = storeState;
}

async function mountRows(rows) {
  seed(rows);
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  await act(() =>
    root.render(
      createElement(
        "div",
        null,
        rows
          .filter((r) => r.rowKind !== "silent")
          .map((msg) => createElement(UserBubble, { key: msg.id, msg, sessionIdOverride: "S" })),
      ),
    ),
  );
  return {
    host,
    row(id) {
      return host.querySelector(`[data-msg-id="${id}"]`);
    },
    async close() {
      await act(() => root.unmount());
      host.remove();
    },
  };
}

test("standalone user bubble keeps floating actions with hover timestamp and empty footer marker", async () => {
  const msg = { id: "u1", role: "user", rowKind: "user", content: "hi", timestamp: 1_700_000_000 };
  const view = await mountRows([msg]);
  try {
    const el = view.row("u1");
    assert.equal(el.classList.contains("is-grouped-prev"), false);
    assert.equal(el.classList.contains("is-grouped-next"), false);
    assert.equal(el.querySelector(".user-bubble-wrap"), null);
    const actions = el.querySelector(".message-content > .message-actions.user-msg-actions");
    assert.ok(actions);
    assert.equal(actions.getAttribute("data-hide-ts"), "0");
    const footer = el.querySelector(".message-actions-footer");
    assert.ok(footer);
    assert.equal(footer.querySelector(".message-timestamp"), null);
  } finally {
    await view.close();
  }
});

test("3-message consecutive burst groups tightly, keeps per-message hover actions, and avoids resting timestamps", async () => {
  const base = 1_700_000_000;
  const rows = [
    { id: "u1", role: "user", rowKind: "user", content: "first", timestamp: base },
    { id: "s1", role: "system", rowKind: "silent", content: "hidden" },
    { id: "u2", role: "user", rowKind: "user", content: "second", timestamp: base + 20 },
    { id: "u3", role: "user", rowKind: "user", content: "third", timestamp: base + 45 },
  ];
  const view = await mountRows(rows);
  try {
    const u1 = view.row("u1");
    const u2 = view.row("u2");
    const u3 = view.row("u3");

    assert.equal(u1.classList.contains("is-grouped-prev"), false);
    assert.equal(u1.classList.contains("is-grouped-next"), true);
    assert.equal(u1.querySelector(".message-actions-footer"), null);
    assert.ok(u1.querySelector(".message-content > .message-actions.user-msg-actions"));

    assert.equal(u2.classList.contains("is-grouped-prev"), true);
    assert.equal(u2.classList.contains("is-grouped-next"), true);
    assert.equal(u2.querySelector(".message-actions-footer"), null);
    assert.ok(u2.querySelector(".message-content > .message-actions.user-msg-actions"));

    assert.equal(u3.classList.contains("is-grouped-prev"), true);
    assert.equal(u3.classList.contains("is-grouped-next"), false);
    assert.ok(u3.querySelector(".message-actions-footer"));
    assert.equal(u3.querySelector(".message-actions-footer .message-timestamp"), null);
    assert.ok(u3.querySelector(".message-content > .message-actions.user-msg-actions"));
  } finally {
    await view.close();
  }
});

test("messages > 5 min apart or from different speakers do not group, while same-speaker channel bursts suppress repeated speaker header", async () => {
  const base = 1_700_000_000;
  const rows = [
    { id: "c1", role: "user", rowKind: "user", content: "one", timestamp: base, source: "slack", speaker: "Alice" },
    { id: "c2", role: "user", rowKind: "user", content: "two", timestamp: base + 15, source: "slack", speaker: "Alice" },
    { id: "c3", role: "user", rowKind: "user", content: "three", timestamp: base + 30, source: "slack", speaker: "Bob" },
    { id: "c4", role: "user", rowKind: "user", content: "four", timestamp: base + 400, source: "slack", speaker: "Bob" },
  ];
  const view = await mountRows(rows);
  try {
    const c1 = view.row("c1");
    const c2 = view.row("c2");
    const c3 = view.row("c3");
    const c4 = view.row("c4");

    assert.ok(c1.querySelector(".user-channel-speaker"), "first bubble shows speaker");
    assert.equal(c1.querySelector(".message-actions-footer"), null);

    assert.equal(c2.classList.contains("is-grouped-prev"), true);
    assert.equal(c2.querySelector(".user-channel-speaker"), null, "grouped second bubble suppresses repeated speaker");
    assert.ok(c2.querySelector(".message-actions-footer"), "different speaker follows, so c2 closes the burst");

    assert.equal(c3.classList.contains("is-grouped-prev"), false);
    assert.equal(c3.classList.contains("is-grouped-next"), false);
    assert.ok(c3.querySelector(".user-channel-speaker"));
    assert.ok(c3.querySelector(".message-actions-footer"));

    assert.equal(c4.classList.contains("is-grouped-prev"), false);
    assert.ok(c4.querySelector(".message-actions-footer"));
  } finally {
    await view.close();
  }
});

test("exceptional flags break grouping and versioned message keeps bottom-right floating actions", async () => {
  const base = 1_700_000_000;
  assert.equal(
    canGroupUserMessages(
      { id: "a", role: "user", content: "x", timestamp: base },
      { id: "b", role: "user", content: "y", timestamp: base + 10, startsGoal: true },
    ),
    false,
  );
  assert.equal(
    canGroupUserMessages(
      { id: "a", role: "user", content: "x", timestamp: base },
      { id: "b", role: "user", content: "y", timestamp: base + 10, chapterPinnedAt: base + 12 },
    ),
    false,
  );
  const view = await mountRows([
    {
      id: "v1",
      role: "user",
      rowKind: "user",
      content: "edited branch",
      timestamp: base,
      siblingTotal: 2,
      siblingIndex: 2,
    },
  ]);
  try {
    assert.ok(view.row("v1").querySelector(".message-content > .message-actions.user-msg-actions"));
  } finally {
    await view.close();
  }
});

test("attachment-only and attachment+text user messages separate media from text bubbles", async () => {
  const base = 1_700_000_000;
  const fakeAttachment = { filename: "shot.png", meta: "png · 80 KB", kind: "binary", path: "/tmp/shot.png" };
  globalThis.__mockParseAttachments = (content) => {
    if (content === "__ONLY_IMG__") return { attachments: [fakeAttachment], text: "", recordings: [] };
    if (content === "__IMG_AND_TEXT__") return { attachments: [fakeAttachment], text: "Look at this", recordings: [] };
    return { attachments: [], text: content, recordings: [] };
  };
  const view = await mountRows([
    { id: "m1", role: "user", rowKind: "user", content: "__ONLY_IMG__", timestamp: base },
    { id: "m2", role: "user", rowKind: "user", content: "__IMG_AND_TEXT__", timestamp: base + 10 },
  ]);
  try {
    const m1 = view.row("m1");
    const m1Content = m1.querySelector(".message-content");
    assert.ok(m1Content.classList.contains("is-attachment-only"));
    assert.ok(m1Content.querySelector('.stub-attachments[data-variant="detached"]'));
    assert.ok(m1Content.querySelector(".message-actions.user-msg-actions"));

    const m2 = view.row("m2");
    const m2Content = m2.querySelector(".message-content");
    assert.equal(m2Content.classList.contains("is-attachment-only"), false);
    const detachedSibling = m2.querySelector(':scope > .stub-attachments[data-variant="detached"]');
    assert.ok(detachedSibling, "attachments render outside and above prose bubble");
    assert.equal(m2Content.querySelector(".stub-attachments"), null);
  } finally {
    delete globalThis.__mockParseAttachments;
    await view.close();
  }
});

test("a reply the end of a background command started goes on from the reply before it", () => {
  const rows = {
    u1: { id: "u1", role: "user", rowKind: "user" },
    a1: { id: "a1", role: "assistant", rowKind: "assistant", calledBy: "u1" },
    n: { id: "n", role: "user", rowKind: "silent", source: "process_exit" },
    a2: { id: "a2", role: "assistant", rowKind: "assistant", calledBy: "n" },
    u2: { id: "u2", role: "user", rowKind: "user" },
    a3: { id: "a3", role: "assistant", rowKind: "assistant", calledBy: "u2" },
  };
  const order = Object.keys(rows);
  const sides = (id) => [goesOnFrom(order, rows, id, -1), goesOnFrom(order, rows, id, 1)];
  assert.deepEqual(sides("a1"), [false, true]);
  assert.deepEqual(sides("a2"), [true, false]);
  assert.deepEqual(sides("a3"), [false, false]);
});
