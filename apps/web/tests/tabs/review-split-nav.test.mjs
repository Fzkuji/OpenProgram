// Unit & DOM tests for Review Side-by-Side Split Diff and keyboard file/hunk navigation:
// 1. `reviewSplitRows` pairing (ctx, uneven del/add blocks, EOF no-newline preservation).
// 2. `ReviewDiff` Split rendering with Wave 2A word-diff marks, lazy syntax highlighting,
//    and zero-React-rerender pure-CSS :hover/:focus-within actions.
// 3. `ReviewTabPane` Unified / Split header toggle persisted in `ReviewMemory`.
// 4. `[` / `]` changed-file navigation and `j` / `k` hunk navigation + scrollIntoView,
//    strictly ignored inside input / textarea / contenteditable / dialog / IME / modifiers.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import {
  isReviewShortcutBlocked,
  resolveReviewShortcut,
  reviewRows,
  reviewSplitRows,
  stepFileIndex,
  stepHunkIndex,
} from "../../components/center-tabs/review/review-diff-rows.ts";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": "const t = (key) => key; const text = (en) => en; const value = { t, text, locale: 'en' }; export const useTranslation = () => value; export const translateText = text;",
    "@/components/animated-icons": "export const FeatherIcon = () => null; export const SearchIcon = () => null; export const XIcon = () => null;",
    "@/lib/chat/send/send-queue": "export const sendFromTranscript = () => 'q1';",
    "@/lib/format-utils/toast": "export const showToast = () => {};",
    "@/lib/projects/list-projects": "const none = { projects: [] }; export const listSessionProjects = async () => none; export const peekSessionProjects = () => none; export const subscribeSessionProjects = () => () => {};",
    "@/lib/net/ws/changes": "export const onReconnected = () => () => {};",
    "@/lib/net/ws/socket": "export const getSocket = () => ({ readyState: 1 });",
    "@/lib/net/ws/change-bus": "export const onReconnected = () => () => {};",
  },
  replace: {
    "/lib/net/ws/ws-request.ts": [
      "export const REPLY_WAIT_MS = 120_000;",
      "export const wsRequest = (action, payload, responseType, match, timeout = REPLY_WAIT_MS, options) =>",
      "  new Promise((resolve) => (globalThis.__splitWsRequests ??= []).push({ action, payload, responseType, match, timeout, options, resolve }));",
      "export const wsFire = () => true;",
    ].join("\n"),
    "/components/files/file-viewer.tsx": "import { createElement } from 'react'; export const FileViewer = ({ path }) => createElement('div', { 'data-viewer': path });",
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
    "/components/ui/dropdown-menu.tsx": [
      "import { createElement } from 'react';",
      "export const DropdownMenu = ({ children }) => children;",
      "export const DropdownMenuTrigger = ({ children }) => children;",
      "export const DropdownMenuContent = ({ children }) => createElement('div', { role: 'menu' }, children);",
      "export const DropdownMenuItem = ({ children, onSelect, disabled }) => createElement('button', { type: 'button', role: 'menuitem', disabled, onClick: () => onSelect?.() }, children);",
      "export const DropdownMenuSeparator = () => null;",
      "export const DropdownMenuSub = ({ children }) => children;",
      "export const DropdownMenuSubTrigger = ({ children }) => createElement('div', null, children);",
      "export const DropdownMenuSubContent = ({ children }) => createElement('div', { role: 'menu' }, children);",
    ].join("\n"),
    "/components/ui/menu/menu-parts.tsx": [
      "import { createElement } from 'react';",
      "export const MenuRow = ({ label }) => createElement('span', null, label);",
      "export const MenuIcon = () => null;",
    ].join("\n"),
  },
});
installDom();

const { createElement: h, Profiler } = await import("react");
const { ReviewDiff } = await import("../../components/center-tabs/review/review-diff.tsx");
const { ReviewTabPane } = await import("../../components/center-tabs/review/review-tab-pane.tsx");

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
});

const sent = () => (globalThis.__splitWsRequests ??= []);
const sentOf = (action) => sent().filter((req) => req.action === action);
const settle = async (v, ticks = 6) => {
  for (let i = 0; i < ticks; i += 1) {
    await v.act(async () => { await Promise.resolve(); });
  }
};
const answer = async (v, req, data) => {
  await v.act(async () => { req.resolve(data); });
  await settle(v);
};

const MULTI_HUNK_DIFF = [
  "--- a/src/alpha.ts",
  "+++ b/src/alpha.ts",
  "@@ -1,3 +1,4 @@ export function alpha()",
  " const base = 1;",
  "-const timeout = 1000;",
  "+const timeout = 5000;",
  "+const retries = 2;",
  " return base;",
  "@@ -20,2 +21,2 @@ export function beta()",
  "-export const mode = 'old';",
  "+export const mode = 'new';",
  " export const done = true;",
].join("\n");

const FILES = [
  { path: "/repo/src/alpha.ts", rel: "src/alpha.ts", op: "modify", added: 3, removed: 2 },
  { path: "/repo/src/beta.ts", rel: "src/beta.ts", op: "modify", added: 1, removed: 1 },
  { path: "/repo/src/gamma.ts", rel: "src/gamma.ts", op: "modify", added: 2, removed: 0 },
];

describe("reviewSplitRows pairing & shortcut helpers", () => {
  test("pairs uneven del/add blocks and keeps interleaved EOF no-newline notes aligned", () => {
    const diff = [
      "@@ -1,3 +1,4 @@",
      " keep",
      "-oldA",
      "\\ No newline at end of file",
      "+newA",
      "+newB",
      "\\ No newline at end of file",
    ].join("\n");
    const rows = reviewRows(diff);
    const split = reviewSplitRows(rows);
    assert.deepEqual(
      split.map((entry) => entry.kind === "pair"
        ? [entry.left?.row.kind ?? null, entry.right?.row.kind ?? null]
        : entry.kind),
      ["hunk", ["ctx", "ctx"], ["del", "add"], [null, "add"], "meta", "meta"],
    );
    // Original indices are preserved for word-diff & syntax highlighting lookup.
    const firstPair = split[2];
    assert.equal(firstPair.left.index, 2);
    assert.equal(firstPair.right.index, 4);
  });

  test("resolves [/]/j/k shortcuts and strictly blocks inputs, textareas, contenteditable, dialogs, modifiers, and IME", () => {
    const div = document.createElement("div");
    const input = document.createElement("input");
    const textarea = document.createElement("textarea");
    const editable = document.createElement("div");
    editable.setAttribute("contenteditable", "true");
    const editableChild = document.createElement("span");
    editable.appendChild(editableChild);
    const dialog = document.createElement("div");
    dialog.setAttribute("role", "dialog");
    const dialogBtn = document.createElement("button");
    dialog.appendChild(dialogBtn);

    assert.equal(resolveReviewShortcut({ key: "[", target: div }), "prev-file");
    assert.equal(resolveReviewShortcut({ key: "]", target: div }), "next-file");
    assert.equal(resolveReviewShortcut({ key: "j", target: div }), "next-hunk");
    assert.equal(resolveReviewShortcut({ key: "k", target: div }), "prev-hunk");
    assert.equal(resolveReviewShortcut({ key: "J", target: div }), null);
    assert.equal(resolveReviewShortcut({ key: "j", metaKey: true, target: div }), null);
    assert.equal(resolveReviewShortcut({ key: "]", ctrlKey: true, target: div }), null);
    assert.equal(resolveReviewShortcut({ key: "j", isComposing: true, target: div }), null);
    assert.equal(resolveReviewShortcut({ key: "j", defaultPrevented: true, target: div }), null);

    for (const blocked of [input, textarea, editable, editableChild, dialog, dialogBtn]) {
      assert.equal(isReviewShortcutBlocked(blocked), true);
      assert.equal(resolveReviewShortcut({ key: "]", target: blocked }), null);
      assert.equal(resolveReviewShortcut({ key: "j", target: div }, blocked), null);
    }

    assert.equal(stepFileIndex(0, 3, "next"), 1);
    assert.equal(stepFileIndex(2, 3, "next"), 2);
    assert.equal(stepFileIndex(0, 3, "prev"), 0);
    assert.equal(stepFileIndex(2, 3, "prev"), 1);
    assert.equal(stepHunkIndex(-1, 2, "next"), 0);
    assert.equal(stepHunkIndex(0, 2, "next"), 1);
    assert.equal(stepHunkIndex(1, 2, "prev"), 0);
    assert.equal(stepHunkIndex(-1, 2, "prev"), 1);
    assert.equal(stepHunkIndex(0, 0, "next"), -1);
  });
});

describe("ReviewDiff Split mode rendering & zero-rerender hover", () => {
  test("renders paired old/new columns with word-diff marks, lazy syntax tokens, and 0 hover re-renders", async () => {
    let commits = 0;
    view = await render(
      h(
        Profiler,
        { id: "split-diff", onRender: () => { commits += 1; } },
        h(ReviewDiff, {
          diff: MULTI_HUNK_DIFF,
          filePath: "src/alpha.ts",
          layout: "split",
          activeHunk: 1,
          onComment: () => {},
          onShowLine: () => {},
        }),
      ),
    );
    await settle(view, 8);

    const root = view.container.querySelector('[data-diff-layout="split"]');
    assert.ok(root, "renders split layout marker");
    const splitRows = [...root.querySelectorAll("[data-split-row]")];
    assert.equal(splitRows.length, 6);

    // Paired del/add line carries intra-line word diff marks on both old & new sides.
    const oldMark = root.querySelector('[data-split-side="old"] mark');
    const newMark = root.querySelector('[data-split-side="new"] mark');
    assert.equal(oldMark?.textContent, "1000");
    assert.equal(newMark?.textContent, "5000");
    assert.ok(root.querySelector(".hljs-keyword"), "lazy syntax highlighting applies in Split mode");

    // Unpaired extra added line leaves an empty placeholder cell on the old side.
    assert.equal(root.querySelectorAll('[data-split-side="old"][data-split-empty]').length, 1);

    // Active hunk data attribute tracks keyboard focus.
    const hunks = [...root.querySelectorAll("[data-review-hunk]")];
    assert.equal(hunks.length, 2);
    assert.equal(hunks[0].getAttribute("data-active-hunk"), null);
    assert.equal(hunks[1].getAttribute("data-active-hunk"), "true");

    // Hovering across split cells triggers 0 React commits.
    const cells = [...root.querySelectorAll(".splitCell")];
    assert.ok(cells.length >= 6);
    const commitsBefore = commits;
    await view.act(() => {
      for (const cell of cells) {
        cell.dispatchEvent(new window.Event("mouseover", { bubbles: true }));
        cell.dispatchEvent(new window.Event("mousemove", { bubbles: true }));
        cell.dispatchEvent(new window.Event("mouseleave", { bubbles: false }));
      }
    });
    assert.equal(commits, commitsBefore, "hovering split cells triggers 0 React re-renders");
  });
});

describe("ReviewTabPane Unified/Split persistence & keyboard file/hunk nav", () => {
  let seq = 0;
  async function mountReady(props = {}) {
    sent().length = 0;
    seq += 1;
    const sessionId = `split-nav-session-${seq}`;
    const v = await render(h(ReviewTabPane, { sessionId, assistantMsgId: "m1", opened: 1, ...props }));
    await settle(v);
    const [scopeReq] = sentOf("review_scope");
    await answer(v, scopeReq, {
      session_id: sessionId,
      assistant_msg_id: "m1",
      scope: "turn",
      folder: "",
      category: "All",
      query: "",
      sort: "path",
      status: "ready",
      snapshot_id: "snap-1",
      files: FILES,
      file_count: FILES.length,
    });
    const [diffReq] = sentOf("review_file_diff");
    await answer(v, diffReq, {
      ...diffReq.payload,
      diff: MULTI_HUNK_DIFF,
      diff_state: "available",
      line_count: 10,
    });
    return { v, sessionId };
  }

  test("toggles Unified/Split in Review header and persists layout in ReviewMemory across remount", async () => {
    const { v, sessionId } = await mountReady();
    view = v;
    assert.ok(view.container.querySelector('[data-diff-layout="unified"]'));

    const splitBtn = [...view.container.querySelectorAll("header button")]
      .find((b) => b.getAttribute("aria-label") === "Split diff");
    assert.ok(splitBtn, "Split toggle button exists in Review header");
    await view.act(() => splitBtn.click());
    assert.ok(view.container.querySelector('[data-diff-layout="split"]'));

    // Unmount and remount the same opening: ReviewMemory restores Split mode immediately.
    await view.unmount();
    view = await render(h(ReviewTabPane, { sessionId, assistantMsgId: "m1", opened: 1 }));
    assert.ok(view.container.querySelector('[data-diff-layout="split"]'), "Split layout restored from ReviewMemory");
  });

  test("navigates files with [ / ] and hunks with j / k with scrollIntoView, ignoring focused inputs and dialogs", async () => {
    const { v } = await mountReady();
    view = v;
    const pane = view.container.querySelector('[data-testid="review-tab-pane"]');
    const scrolled = [];
    const hunks = [...view.container.querySelectorAll("[data-review-hunk]")];
    for (const el of hunks) {
      el.scrollIntoView = (opts) => scrolled.push({ hunk: el.getAttribute("data-review-hunk"), opts });
    }

    const fireKey = (target, key) => view.act(() => {
      target.dispatchEvent(Object.assign(new window.Event("keydown", { bubbles: true, cancelable: true }), { key }));
    });

    // j / k navigate hunks and scroll them into view.
    await fireKey(pane, "j");
    assert.equal(hunks[0].getAttribute("data-active-hunk"), "true");
    assert.equal(scrolled.at(-1)?.hunk, "0");

    await fireKey(pane, "j");
    assert.equal(hunks[1].getAttribute("data-active-hunk"), "true");
    assert.equal(scrolled.at(-1)?.hunk, "1");

    await fireKey(pane, "k");
    assert.equal(hunks[0].getAttribute("data-active-hunk"), "true");
    assert.equal(scrolled.at(-1)?.hunk, "0");

    // Focus inside the filter input strictly ignores j/k and [/].
    const searchInput = view.container.querySelector('input[aria-label="Filter files"]');
    assert.ok(searchInput);
    const activeBefore = view.container.querySelector('aside [aria-current="true"]')?.getAttribute("data-review-file");
    await fireKey(searchInput, "]");
    await fireKey(searchInput, "j");
    assert.equal(view.container.querySelector('aside [aria-current="true"]')?.getAttribute("data-review-file"), activeBefore);
    assert.equal(hunks[0].getAttribute("data-active-hunk"), "true");

    // Focus inside a dialog strictly ignores shortcuts too.
    const dialog = document.createElement("div");
    dialog.setAttribute("role", "dialog");
    const inside = document.createElement("button");
    dialog.appendChild(inside);
    pane.appendChild(dialog);
    await fireKey(inside, "]");
    assert.equal(view.container.querySelector('aside [aria-current="true"]')?.getAttribute("data-review-file"), activeBefore);
    dialog.remove();

    // ] selects next file and requests its diff; [ goes back.
    await fireKey(pane, "]");
    await settle(view);
    assert.equal(
      view.container.querySelector('aside [aria-current="true"]')?.getAttribute("data-review-file"),
      "/repo/src/beta.ts",
    );
    assert.equal(sentOf("review_file_diff").at(-1)?.payload.path, "/repo/src/beta.ts");

    await fireKey(pane, "[");
    await settle(view);
    assert.equal(
      view.container.querySelector('aside [aria-current="true"]')?.getAttribute("data-review-file"),
      "/repo/src/alpha.ts",
    );
  });

  test("ignores document.body shortcuts when Review tab is hidden via display:none or when a modal dialog is open", async () => {
    const { v } = await mountReady();
    view = v;
    const fireBodyKey = (key) => view.act(() => {
      document.body.dispatchEvent(Object.assign(new window.Event("keydown", { bubbles: true, cancelable: true }), { key }));
    });
    const activeFile = () => view.container.querySelector('aside [aria-current="true"]')?.getAttribute("data-review-file");

    // 1. Visible modal dialog mounted outside pane blocks document.body shortcuts.
    const modal = document.createElement("div");
    modal.setAttribute("role", "dialog");
    document.body.appendChild(modal);
    try {
      await fireBodyKey("]");
      await settle(view);
      assert.equal(activeFile(), "/repo/src/alpha.ts", "visible modal dialog blocks shortcuts");
    } finally {
      modal.remove();
    }

    // 2. Inactive center tab hidden with inline `display: none` (app-shell.tsx) ignores document.body shortcuts.
    view.container.style.display = "none";
    try {
      await fireBodyKey("]");
      await settle(view);
      assert.equal(activeFile(), "/repo/src/alpha.ts", "hidden Review tab ignores document.body shortcuts");
    } finally {
      view.container.style.display = "";
    }

    // 3. Visible pane with no modal dialog responds normally to document.body shortcuts.
    await fireBodyKey("]");
    await settle(view);
    assert.equal(activeFile(), "/repo/src/beta.ts", "visible Review tab handles document.body shortcuts");
  });
});
