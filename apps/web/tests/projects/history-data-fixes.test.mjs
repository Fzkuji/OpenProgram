// Focused unit tests for Domain 05 fixes:
// - HIST-08: Timeline relative `topics/<relpath>.md` link parsing & in-app navigation
// - HIST-10: History `?project=&tab=` URL param parsing, building & tab search capability
// - HIST-12: Empty document line count (= 0) & single-GET deduplication in MemoryDraft/MemoryDocument
// - HIST-06: Archived/Pinned indicators & clean stripped/decoded previews in ChatsPage
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "next/link": "import { createElement } from 'react'; export default ({ href, children, prefetch, ...props }) => createElement('a', { href, ...props }, children);",
  },
  replace: {
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => true; export const ConfirmDialog = () => null;",
    "/lib/format-utils/toast.ts": "export const showToast = () => {};",
    "/components/ui/toggle-group.tsx": [
      "import { createElement as h, createContext, useContext } from 'react';",
      "const Group = createContext(null);",
      "export const ToggleGroup = ({ value, onValueChange, children, type, variant, size, spacing, className, ...rest }) => h(Group.Provider, { value: { value, onValueChange } }, h('div', { role: 'group', ...rest }, children));",
      "export const ToggleGroupItem = ({ value, children }) => { const group = useContext(Group); return h('button', { type: 'button', 'aria-pressed': String(group.value === value), onClick: () => group.onValueChange(value) }, children); };",
    ].join("\n"),
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
    "/components/ui/select.tsx": "export const SimpleSelect = () => null;",
    "/lib/session-store/index.ts": [
      "export const useSessionStore = (selector) => selector(globalThis.histTestStore ?? { conversations: {} });",
      "useSessionStore.getState = () => globalThis.histTestStore ?? { conversations: {} };",
      "export const selectRow = () => undefined;",
    ].join("\n"),
    "/lib/tabs/center-tabs-store.ts": "export const useCenterTabs = { getState: () => ({ openSessionTab: () => {} }) };",
    "/lib/nav/shallow-nav.ts": "export const pushPath = () => {};",
    "/lib/chat/history/reveal-message.ts": "export const openSessionAtMessage = () => {};",
    "/lib/runtime-bridge/session/chat-handlers.ts": "export const requestMoreSessions = () => {};",
    "/lib/runtime-bridge/session/session-load.ts": "export const sendRuntimeCommand = () => true; export const exclusiveSessionRead = () => false; export const requestSessionLoad = async () => null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { parseTopicLinkHref, resolveTopicLink } = await import("../../components/memory/markdown/topic-links.ts");
const { countTextLines } = await import("../../components/memory/markdown/format.ts");
const { MemoryDraft } = await import("../../components/memory/data/autosave.ts");
const { MemoryDocument } = await import("../../components/memory/document.tsx");
const { MemoryPage } = await import("../../components/memory/index.tsx");
const {
  buildHistoryUrl,
  parseProjectTab,
  projectFromLocation,
  tabFromLocation,
  tabSupportsSearch,
} = await import("../../components/history/history-url.ts");
const { ChatsPage } = await import("../../components/chats/chats-page.tsx");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const jsonReply = (body, headers = {}) => ({
  ok: true,
  status: 200,
  json: async () => body,
  headers: { get: (name) => headers[name] ?? null },
});

afterEach(() => {
  document.body.innerHTML = "";
});

// ── HIST-08: Timeline Topic link parsing & interception ──────────────

test("HIST-08: parseTopicLinkHref parses relative & root-relative topics/*.md links with anchors and rejects non-topic URLs", () => {
  assert.deepEqual(
    parseTopicLinkHref("../../topics/career/job-seeking.md#%5Ea75d427a"),
    { topicPath: "career/job-seeking.md", blockId: "^a75d427a" },
  );
  assert.deepEqual(
    parseTopicLinkHref("../topics/academic-service/aaai-27.md"),
    { topicPath: "academic-service/aaai-27.md", blockId: null },
  );
  assert.deepEqual(
    parseTopicLinkHref("/topics/people/ana.md#^b1"),
    { topicPath: "people/ana.md", blockId: "^b1" },
  );
  assert.equal(parseTopicLinkHref("/s/sess-1#msg-2"), null);
  assert.equal(parseTopicLinkHref("https://example.com/topics/foo.md"), null);
  assert.equal(parseTopicLinkHref("../../topics/../secret.md"), null);
  assert.equal(parseTopicLinkHref("#fn-1"), null);

  const loaded = [{ path: "career/job-seeking.md", title: "Job Seeking", type: "concept", size: 120, mtime: 10 }];
  assert.equal(resolveTopicLink("career/job-seeking.md", loaded).title, "Job Seeking");
  assert.equal(resolveTopicLink("other/missing.md", loaded).title, "missing");
});

test("HIST-08: clicking a Timeline Topic link switches to Topics and opens that topic in-app", async () => {
  const fetched = [];
  globalThis.fetch = async (url) => {
    fetched.push(url);
    const path = url.split("?")[0];
    if (path === "/api/memory/status") return jsonReply({ writer: { last_outcome: "success", last_success_at: null, last_failure: null } });
    if (path === "/api/memory/topics") {
      return jsonReply([
        { path: "career/job-seeking.md", title: "Job Seeking", type: "concept", size: 42, mtime: 100 },
      ]);
    }
    if (path === "/api/memory/topics/career/job-seeking.md") {
      return jsonReply({
        content: "# Job Seeking\n\nTarget ML research roles. ^a75d427a",
        origin: "runtime",
        paragraphs: [],
      });
    }
    if (path === "/api/memory/timeline") return jsonReply([{ date: "2026-09-01", size: 30, mtime: 100 }]);
    if (path === "/api/memory/timeline/2026-09-01") {
      return jsonReply({
        content: "- Applied to labs ([Topic](../../topics/career/job-seeking.md#%5Ea75d427a))",
      });
    }
    if (path === "/api/memory/recent") return jsonReply([]);
    if (path === "/api/memory/core") return jsonReply({ injected_content: "", injected_tokens: 0, budget_tokens: 2000, injection_enabled: true });
    throw new Error(`unexpected fetch ${url}`);
  };

  const view = await render(h(MemoryPage, { embedded: true }));
  await view.act(settle);

  const findBtn = (label) => [...view.container.querySelectorAll("button")].find(
    (el) => el.textContent.trim() === label || el.querySelector(".labelText")?.textContent.trim() === label,
  );
  await view.act(async () => { findBtn("Timeline").click(); await settle(); });
  const dayBtn = [...view.container.querySelectorAll("button")].find(
    (el) => el.querySelector(".labelText")?.textContent.startsWith("01 "),
  );
  assert.ok(dayBtn, "timeline day row exists");
  await view.act(async () => { dayBtn.click(); await settle(); });

  const topicAnchor = view.container.querySelector('a[href*="topics/career/job-seeking.md"]');
  assert.ok(topicAnchor, "timeline renders the relative Topic link");

  let prevented = false;
  await view.act(async () => {
    const click = new Event("click", { bubbles: true, cancelable: true });
    topicAnchor.dispatchEvent(click);
    prevented = click.defaultPrevented;
    await settle();
    await settle();
  });

  assert.equal(prevented, true, "clicking Timeline Topic link prevents 404 browser navigation");
  assert.equal(findBtn("Topics")?.getAttribute("aria-selected"), "true", "switches active Memory section to Topics");
  assert.match(view.container.textContent, /Target ML research roles\./, "opens the linked topic document");
  await view.unmount();
});

// ── HIST-12: Empty line count & single GET deduplication ─────────────

test("HIST-12: countTextLines returns 0 for empty text and MemoryDraft.load captures origins in a single GET", async () => {
  assert.equal(countTextLines(""), 0);
  assert.equal(countTextLines("one line"), 1);
  assert.equal(countTextLines("line 1\nline 2"), 2);

  let gets = 0;
  const draft = new MemoryDraft("/api/memory/topics/dedup.md", async () => {
    gets += 1;
    return jsonReply({
      content: "# Topic\n\nBody.",
      origin: "runtime",
      paragraphs: [{ memory_id: "p1", line: 3, origin: "person" }],
    });
  });
  await draft.load();
  assert.equal(gets, 1, "MemoryDraft.load fetches once");
  assert.equal(draft.state.origins?.origin, "runtime");
  assert.equal(draft.state.origins?.paragraphs?.length, 1);
  assert.equal(draft.state.saveCount, 0);
});

test("HIST-12: MemoryDocument triggers exactly 1 GET on open and hides footer while loading", async () => {
  let resolveFetch;
  const calls = [];
  globalThis.fetch = (url) => {
    calls.push(url);
    return new Promise((resolve) => { resolveFetch = resolve; });
  };

  const url = "/api/memory/topics/single-fetch-check.md";
  const view = await render(h(MemoryDocument, {
    path: "single-fetch-check.md",
    url,
    title: "Single Fetch Check",
    meta: ["single-fetch-check.md"],
  }));

  // While loading: footer must not flash "1 line · 0 words · 0 chars".
  assert.doesNotMatch(view.container.textContent, /\b1 line\b/, "loading state hides misleading 1 line footer");
  assert.equal(calls.filter((u) => u === url).length, 1, "only 1 GET is in flight during initial load");

  await view.act(async () => {
    resolveFetch(jsonReply({
      content: "# Hello\n\nSecond line.",
      origin: "outside",
      paragraphs: [],
    }));
    await settle();
    await settle();
  });

  assert.equal(calls.filter((u) => u === url).length, 1, "opening a topic completes with exactly 1 GET (not 3)");
  assert.match(view.container.textContent, /3 lines/, "footer appears with accurate line count after load");
  assert.match(view.container.textContent, /Written outside OpenProgram/, "file origin badge renders from the single GET");
  await view.unmount();
});

// ── HIST-10: URL query param sync & search support ───────────────────

test("HIST-10: History URL helpers parse & build ?project=&tab= and gate header search per tab", () => {
  assert.equal(tabFromLocation("/history", ""), "chats");
  assert.equal(tabFromLocation("/memory", ""), "memory");
  assert.equal(tabFromLocation("/projects", "?tab=info"), "info");
  assert.equal(tabFromLocation("/history", "?tab=workbenches&project=proj_1"), "workbenches");
  assert.equal(tabFromLocation("/memory", "?tab=settings"), "settings");
  assert.equal(tabFromLocation("/memory", "?tab=invalid"), "memory");
  assert.equal(parseProjectTab("memory"), "memory");
  assert.equal(parseProjectTab("unknown"), null);
  assert.equal(projectFromLocation("?project=proj_abc&tab=chats"), "proj_abc");
  assert.equal(projectFromLocation("?tab=chats"), null);

  assert.equal(
    buildHistoryUrl("/history", "?foo=bar", { projectId: "proj_1", tab: "memory" }),
    "/history?foo=bar&project=proj_1&tab=memory",
  );
  assert.equal(
    buildHistoryUrl("/history", "?project=old&tab=chats", { projectId: "new", tab: "info" }),
    "/history?project=new&tab=info",
  );

  assert.equal(tabSupportsSearch("chats"), true);
  assert.equal(tabSupportsSearch("workbenches"), true);
  assert.equal(tabSupportsSearch("memory"), true);
  assert.equal(tabSupportsSearch("settings"), false);
  assert.equal(tabSupportsSearch("info"), false);
});

// ── HIST-06: Archived/Pinned badges + clean stripped/decoded previews ─

test("HIST-06: ChatsPage renders Pinned and Archived badges and strips Markdown/HTML entities from previews", async () => {
  const now = Math.floor(Date.now() / 1000);
  globalThis.histTestStore = {
    conversations: {
      pinnedChat: {
        id: "pinnedChat",
        title: "Pinned&#x20;Topic",
        preview: "Check [dubias](https://github.com/lkaleio/dubias) and **bold**&#x20;text",
        pinned: true,
        updated_at: now - 10,
      },
      archivedChat: {
        id: "archivedChat",
        title: "Old Archived Run",
        preview: "Summary of `MotionDrawer` refactor",
        archived: true,
        updated_at: now,
      },
    },
  };

  const view = await render(h(ChatsPage, { embedded: true, rail: false }));
  const text = view.container.textContent;
  assert.match(text, /Pinned Topic/, "decodes &#x20; entities in chat title");
  assert.doesNotMatch(text, /&#x20;/, "no raw &#x20; HTML entity leaks");
  assert.match(text, /Check dubias and bold text/, "strips markdown link/emphasis markers in preview");
  assert.doesNotMatch(text, /\[dubias\]\(https:/, "raw markdown link URL is stripped from preview");
  assert.match(text, /Pinned/, "renders Pinned badge");
  assert.match(text, /Archived/, "renders Archived badge");
  const actionButtons = [...view.container.querySelectorAll('button[aria-label="Chat actions"]')];
  assert.equal(actionButtons.length, 2, "renders quick-action menu trigger on each row");
  for (const btn of actionButtons) {
    assert.equal(btn.getAttribute("aria-haspopup"), "menu");
    assert.equal(btn.getAttribute("aria-expanded"), "false");
  }
  await view.unmount();
});
