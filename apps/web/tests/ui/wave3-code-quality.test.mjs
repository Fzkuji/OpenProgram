/**
 * Regression guards for Wave 3-B:
 * - Single-write draft flush on session switch and dropChatDraft
 * - Storage write routing through lib/storage/local-storage.ts
 * - CommandPage previous-render call retention without ref-during-render
 * - useActivityRuns stable refresh memoization & retry ref handling
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/net/execution/activity-runs-client": [
      "export const getActivityRunEvents = async () => ({ events: [] });",
      "export const getActivityRuns = async () => ({ runs: [], total: 0, topics_sorting: false });",
    ].join("\n"),
  },
});

installDom({ pathname: "/chat" });

const KEY = "openprogram.sessionDraftState:main";
let draftWrites = 0;
const origSetItem = localStorage.setItem;
localStorage.setItem = (key, value) => {
  if (key === KEY) draftWrites += 1;
  origSetItem(key, value);
};
const storedDraftState = () => JSON.parse(localStorage.getItem(KEY) ?? "null");

const { createElement: h } = await import("react");
const persistence = await import("../../lib/chat/send/session-draft-persistence.ts");
const { removeLocal } = await import("../../lib/storage/local-storage.ts");
const { finalizeOrphanTransferJournal } = await import("../../lib/desktop/bridge/bridge-transfer.ts");
const { useSessionStore } = await import("../../lib/session-store/index.ts");
const { CommandPage } = await import("../../components/right-sidebar/running/pages/command-page.tsx");
const { useActivityRuns } = await import("../../components/right-sidebar/running/runs/use-activity-runs.ts");

const readSrc = (rel) => readFileSync(new URL(`../../${rel}`, import.meta.url), "utf8");

test("switching sessions flushes queued typing draft synchronously in one storage write, and dropChatDraft batches into one write", () => {
  const store = useSessionStore.getState();
  persistence.flushSessionDraftState();
  store.setCurrentConv("s-alpha");
  persistence.flushSessionDraftState();

  draftWrites = 0;
  store.setComposerInput("unsent alpha message");
  assert.equal(draftWrites, 0, "typing stays coalesced while active");

  // Switching to another session flushes the outgoing queued draft synchronously in 1 write.
  store.setCurrentConv("s-beta");
  assert.equal(draftWrites, 1, "session switch flushes queued draft in one write");
  assert.equal(storedDraftState().composerDrafts["s-alpha"], "unsent alpha message");

  // dropChatDraft clears draft, settings, and pending project in one combined storage write.
  store.setPendingProject("s-alpha", "proj-1");
  persistence.flushSessionDraftState();
  draftWrites = 0;
  store.dropChatDraft("s-alpha");
  assert.equal(draftWrites, 1, "dropChatDraft persists all removed maps in one write");
  assert.equal(storedDraftState().composerDrafts["s-alpha"], undefined);
  assert.equal(storedDraftState().pendingProjectsByChat["s-alpha"], undefined);
});

test("removeLocal and finalizeOrphanTransferJournal report false when localStorage throws instead of faking cleanup", () => {
  localStorage.setItem("centerTabs:orphan-win", "[]");
  const origRemove = localStorage.removeItem;
  const origGet = localStorage.getItem;
  try {
    localStorage.removeItem = () => { throw new Error("storage blocked"); };
    assert.equal(removeLocal("centerTabs:orphan-win"), false, "removeLocal returns false on removeItem throw");
    assert.equal(
      finalizeOrphanTransferJournal("tok-1", "rolled-back", "orphan-win", true),
      false,
      "finalizeOrphanTransferJournal reports false when discarding window state fails",
    );

    localStorage.removeItem = origRemove;
    localStorage.getItem = () => { throw new Error("read blocked"); };
    assert.equal(removeLocal("centerTabs:orphan-win"), false, "removeLocal returns false on getItem throw");
  } finally {
    localStorage.removeItem = origRemove;
    localStorage.getItem = origGet;
  }

  assert.equal(
    finalizeOrphanTransferJournal("tok-1", "rolled-back", "orphan-win", true),
    true,
    "succeeds once storage is writable again",
  );
  assert.equal(localStorage.getItem("centerTabs:orphan-win"), null);
});

test("storage-write modules route writes through lib/storage/local-storage.ts with zero direct localStorage.setItem/removeItem", () => {
  for (const rel of [
    "lib/chat/send/session-draft-persistence.ts",
    "lib/desktop/bridge/bridge-transfer.ts",
    "lib/session-store/index.ts",
    "components/layout/use-resizable-rail.ts",
  ]) {
    const src = readSrc(rel);
    assert.doesNotMatch(src, /\blocalStorage\.(setItem|removeItem)\(/, `${rel} must use writeLocal/removeLocal`);
  }
});

test("CommandPage retains the last seen tool call after it leaves the live process list", async () => {
  const liveCall = {
    id: "call-1",
    execution_id: "exec-1",
    tool_call_id: "tc-1",
    name: "BashTool",
    description: "Run tests",
    command: "pytest -q",
    status: "running",
    started_at: Date.now() - 1000,
  };
  const makeContext = (calls) => ({
    sessionId: "s-cmd",
    text: (en) => en,
    now: Date.now(),
    processes: { calls, stale: false },
  });

  const view = await render(
    h(CommandPage, { target: { kind: "command", callId: "call-1" }, context: makeContext([liveCall]) }),
  );
  try {
    assert.match(view.container.textContent, /Run tests/);
    assert.match(view.container.textContent, /Running/);

    // Call finishes and disappears from live processes -> CommandPage retains details and switches to Returned.
    await view.rerender(
      h(CommandPage, { target: { kind: "command", callId: "call-1" }, context: makeContext([]) }),
    );
    assert.match(view.container.textContent, /Run tests/);
    assert.match(view.container.textContent, /Returned/);
  } finally {
    await view.unmount();
  }
});

test("useActivityRuns keeps showMore identity stable across re-renders", async () => {
  const showMoreRefs = [];
  const source = { kind: "branch", head: "h1" };
  const isOpen = () => false;

  function Host({ openVersion }) {
    const api = useActivityRuns({
      sessionId: "s-runs",
      source,
      active: false,
      isOpen,
      openVersion,
    });
    showMoreRefs.push(api.showMore);
    return null;
  }

  const view = await render(h(Host, { openVersion: 0 }));
  try {
    await view.rerender(h(Host, { openVersion: 1 }));
    assert.equal(showMoreRefs.length, 2);
    assert.equal(showMoreRefs[0], showMoreRefs[1], "showMore keeps stable memoized identity");
  } finally {
    await view.unmount();
  }
});
