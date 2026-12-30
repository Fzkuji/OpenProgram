import assert from "node:assert/strict";
import test from "node:test";

import {
  canPreview, findingFixText, hunkRange, lineCommentText, reviewCommentsMessage, reviewHunks, reviewRows,
} from "../../components/center-tabs/review/review-diff-rows.ts";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

// The pane's socket requests are captured, then answered by each test.
installLoader({
  stubs: {
    // Stable functions: the pane's effects list `text` as a dependency, as the real hook keeps it stable.
    "@/lib/i18n": "const t = (key) => key; const text = (en) => en; const value = { t, text, locale: 'en' }; export const useTranslation = () => value; export const translateText = text;",
    "@/components/animated-icons": "export const FeatherIcon = () => null; export const SearchIcon = () => null; export const XIcon = () => null;",
    "@/lib/chat/send/send-queue": "export const sendFromTranscript = (sessionId, text) => { (globalThis.__sentMessages ??= []).push({ sessionId, text }); return 'q1'; };",
    "@/lib/format-utils/toast": "export const showToast = (message, options) => { (globalThis.__toasts ??= []).push({ message, ...options }); };",
    // The chat's project: none, unless a test puts one here.
    "@/lib/projects/list-projects": [
      "const changed = new Set();",
      "globalThis.__projectsChanged = () => changed.forEach((notify) => notify());",
      "const none = { projects: [] };",
      "const listed = () => globalThis.__projects === undefined ? none : globalThis.__projects;",
      "export const listSessionProjects = async () => listed();",
      "export const peekSessionProjects = listed;",
      "export const subscribeSessionProjects = (_session, notify) => { changed.add(notify); return () => changed.delete(notify); };",
    ].join("\n"),
    "@/lib/net/ws/changes": "export const onReconnected = () => () => {};",
    // The socket is open unless a test closes it; reopening calls the reconnect handlers.
    "@/lib/net/ws/socket": "export const getSocket = () => ({ readyState: globalThis.__socketOpen === false ? 3 : 1 });",
    "@/lib/net/ws/change-bus": "export const onReconnected = (handler) => { (globalThis.__onReconnected ??= new Set()).add(handler); return () => globalThis.__onReconnected.delete(handler); };",
  },
  replace: {
    "/lib/net/ws/ws-request.ts": [
      "export const REPLY_WAIT_MS = 120_000;",
      "export const wsRequest = (action, payload, responseType, match, timeout = REPLY_WAIT_MS, options) =>",
      "  new Promise((resolve) => (globalThis.__wsRequests ??= []).push({ action, payload, responseType, match, timeout, options, resolve }));",
      "export const wsFire = (action, payload) => { (globalThis.__wsFired ??= []).push({ action, payload }); return true; };",
    ].join("\n"),
    "/components/files/file-viewer.tsx": "import { createElement } from 'react'; export const FileViewer = ({ projectId, path, line }) => createElement('div', { 'data-viewer': `${projectId ? `${projectId}/` : ''}${path}:${line ?? ''}` });",
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
    "/components/ui/dropdown-menu.tsx": [
      // Menus render open, their items as buttons, so a test picks an item by name.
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
      "export const MenuRow = ({ label, checked }) => createElement('span', { 'data-checked': checked ? 'true' : undefined }, label);",
      "export const MenuIcon = () => null;",
    ].join("\n"),
  },
});
installDom();

const newFile = [
  "--- a/A4_Promo/note.md",
  "+++ b/A4_Promo/note.md",
  "@@ -0,0 +1,3 @@",
  "+# Title",
  "+",
  "+A long line that the pane wraps instead of cutting off",
].join("\n");

test("Review drops the file headers the pane header already shows", () => {
  const rows = reviewRows(newFile);
  assert.deepEqual(rows.map((row) => row.kind), ["hunk", "add", "add", "add"]);
  assert.deepEqual(rows.slice(1).map((row) => row.newNo), ["1", "2", "3"]);
});

test("A hunk reads as the line range it covers", () => {
  assert.deepEqual(hunkRange("@@ -0,0 +1,232 @@"), { from: 1, to: 232, context: "" });
  assert.deepEqual(hunkRange("@@ -10,4 +12,6 @@ def handler():"), { from: 12, to: 17, context: "def handler():" });
  // A deleted file has no new lines; count the old side.
  assert.deepEqual(hunkRange("@@ -1,5 +0,0 @@"), { from: 1, to: 5, context: "" });
  assert.deepEqual(hunkRange("@@ -3 +3 @@"), { from: 3, to: 3, context: "" });
  assert.equal(hunkRange("not a hunk"), null);
});

test("A missing newline note stays; renames and modes are dropped", () => {
  const rows = reviewRows([
    "diff --git a/x.py b/x.py",
    "index 1..2 100644",
    "@@ -1 +1 @@",
    "-a",
    "+b",
    "\\ No newline at end of file",
  ].join("\n"));
  assert.deepEqual(rows.map((row) => row.kind), ["hunk", "del", "add", "meta"]);
});

test("Removed -- lines and added ++ lines are changes; the next file's headers are not", () => {
  const diff = [
    "--- a/query.sql",
    "+++ b/query.sql",
    "@@ -1,4 +1,4 @@",
    " select 1;",
    "--- old note",
    "-select 2;",
    "+++ new note",
    "+select 3;",
    " select 4;",
    "@@ -20,2 +20 @@",
    " end",
    "--- gone",
    "--- a/next.sql",
    "+++ b/next.sql",
    "@@ -1 +1 @@",
    "-x",
    "+y",
  ].join("\n");
  assert.deepEqual(reviewRows(diff).map((row) => [row.kind, row.text, row.oldNo, row.newNo]), [
    ["hunk", "@@ -1,4 +1,4 @@", "", ""],
    ["ctx", " select 1;", "1", "1"],
    ["del", "--- old note", "2", ""],
    ["del", "-select 2;", "3", ""],
    ["add", "+++ new note", "", "2"],
    ["add", "+select 3;", "", "3"],
    ["ctx", " select 4;", "4", "4"],
    ["hunk", "@@ -20,2 +20 @@", "", ""],
    ["ctx", " end", "20", "20"],
    ["del", "--- gone", "21", ""],
    ["hunk", "@@ -1 +1 @@", "", ""],
    ["del", "-x", "1", ""],
    ["add", "+y", "", "1"],
  ]);
  const hunks = reviewHunks(diff, "modify");
  assert.deepEqual(hunks.map((hunk) => [hunk.stageable, hunk.revertible]), [[true, true], [true, true], [true, true]]);
  assert.deepEqual(hunks[0].lines, [
    " select 1;", "--- old note", "-select 2;", "+++ new note", "+select 3;", " select 4;",
  ]);
  assert.deepEqual([hunks[1].old_lines, hunks[1].new_lines], [["end", "-- gone"], ["end"]]);
});

test("Documents and images offer a rendered preview; deleted files do not", () => {
  assert.equal(canPreview({ path: "/w/A4_Promo/宣传稿.md", op: "add" }), true);
  assert.equal(canPreview({ path: "/w/figure.png", op: "modify" }), true);
  assert.equal(canPreview({ path: "/w/paper.pdf", op: "modify" }), true);
  assert.equal(canPreview({ path: "/w/app.py", op: "modify" }), false);
  assert.equal(canPreview({ path: "/w/old.md", op: "delete" }), false);
});

test("Each hunk carries its old and new sides for a revert", () => {
  const hunks = reviewHunks([
    "--- a/x.py",
    "+++ b/x.py",
    "@@ -1,3 +1,3 @@ def f():",
    " keep",
    "-old",
    "+new",
    " tail",
    "@@ -10,2 +10,1 @@",
    " ctx",
    "-gone",
  ].join("\n"), "modify");
  assert.deepEqual(hunks, [
    {
      old_start: 1, new_start: 1, old_lines: ["keep", "old", "tail"], new_lines: ["keep", "new", "tail"],
      lines: [" keep", "-old", "+new", " tail"], revertible: true, stageable: true,
    },
    {
      old_start: 10, new_start: 10, old_lines: ["ctx", "gone"], new_lines: ["ctx"],
      lines: [" ctx", "-gone"], revertible: true, stageable: true,
    },
  ]);
});

test("Cut, staged and whole-file hunks cannot be reverted", () => {
  // The page ends before the hunk's counted lines do.
  assert.equal(reviewHunks("@@ -1,3 +1,3 @@\n a\n-b", "modify")[0].revertible, false);
  // A page that goes on with a hunk of the page before holds only its end.
  const page = "@@ -5,2 +5,2 @@\n a\n-b\n+c\n@@ -20 +20 @@\n-d\n+e";
  assert.deepEqual(reviewHunks(page, "modify", true).map((hunk) => [hunk.stageable, hunk.revertible]), [[false, false], [true, true]]);
  assert.deepEqual(reviewHunks(page, "modify", false).map((hunk) => [hunk.stageable, hunk.revertible]), [[true, true], [true, true]]);
  const staged = reviewHunks([
    "--- a/x.py [base-to-index]", "+++ b/x.py [base-to-index]", "@@ -1 +1 @@", "-a", "+b",
    "--- a/x.py [index-to-worktree]", "+++ b/x.py [index-to-worktree]", "@@ -1 +1 @@", "-b", "+c",
  ].join("\n"), "modify");
  assert.deepEqual(staged.map((hunk) => hunk.revertible), [false, true]);
  // A staged hunk can still be unstaged; cut and whole-file hunks cannot.
  assert.deepEqual(staged.map((hunk) => hunk.stageable), [true, true]);
  assert.equal(reviewHunks("@@ -1,3 +1,3 @@\n a\n-b", "modify")[0].stageable, false);
  assert.equal(reviewHunks("@@ -0,0 +1 @@\n+new", "add")[0].stageable, false);
  assert.equal(reviewHunks("@@ -0,0 +1 @@\n+new", "add")[0].revertible, false);
});

test("A block at a last line without a newline can be staged and reverted, and says what became of the newline", () => {
  const none = "\\ No newline at end of file";
  const block = (...lines) => {
    const [hunk] = reviewHunks(["@@ -1 +1 @@", ...lines].join("\n"), "modify");
    assert.deepEqual([hunk.stageable, hunk.revertible], [true, true]);
    // The note is about the line above it; it is no line of the block.
    assert.ok(!hunk.lines.includes(none));
    return hunk;
  };
  assert.deepEqual(block("-a", none, "+b", none), {
    old_start: 1, new_start: 1, old_lines: ["a"], new_lines: ["b"], lines: ["-a", "+b"], revertible: true, stageable: true,
  });
  assert.equal(block("-a", none, "+b").final_newline, "added");
  assert.equal(block("-a", "+b", none).final_newline, "removed");
  // An unchanged last line is on both sides.
  assert.equal("final_newline" in reviewHunks(`@@ -1,2 +1,2 @@\n-a\n+b\n c\n${none}`, "modify")[0], false);
});

test("A line comment names the file and line and quotes the code", () => {
  assert.equal(
    lineCommentText("src/x.py", { kind: "add", text: "+return 1", oldNo: "", newNo: "12" }, "  why 1? "),
    "`src/x.py` line 12:\n> return 1\nwhy 1?",
  );
  assert.equal(
    lineCommentText("src/x.py", { kind: "del", text: "-x = 2", oldNo: "7", newNo: "" }, "keep this"),
    "`src/x.py` line 7 (removed):\n> x = 2\nkeep this",
  );
});

test("Pending comments go out as one message; a finding's Fix names its line", () => {
  assert.equal(
    reviewCommentsMessage([
      { rel: "a.ts", side: "new", line: 3, quote: "const x = 1;", body: "why 1?" },
      { rel: "b.ts", side: "old", line: 9, quote: "keep()", body: "keep this" },
    ]),
    "Please address my review comments on these changes:\n\n"
      + "`a.ts` line 3:\n> const x = 1;\nwhy 1?\n\n"
      + "`b.ts` line 9 (removed):\n> keep()\nkeep this",
  );
  assert.equal(
    findingFixText({ rel: "a.ts", line: 3, severity: "high", body: " Off by one. " }),
    "Please fix this review finding (high) in `a.ts` line 3:\n\nOff by one.",
  );
});

// ---- Review pane protocol -------------------------------------------------

const { createElement } = await import("react");
const { ReviewTabPane } = await import("../../components/center-tabs/review/review-tab-pane.tsx");

const sent = () => (globalThis.__wsRequests ??= []);
const sentOf = (action) => sent().filter((request) => request.action === action);
const settle = (view) => view.act(async () => { for (let i = 0; i < 6; i += 1) await Promise.resolve(); });
async function answer(view, request, data) {
  await view.act(async () => { request.resolve(data); });
  await settle(view);
}
const scopeAnswer = (request, extra) => ({
  session_id: request.payload.session_id, assistant_msg_id: request.payload.assistant_msg_id,
  scope: request.payload.scope, folder: request.payload.folder ?? "",
  category: request.payload.category, query: request.payload.query, sort: request.payload.sort,
  ...extra,
});
const FILES = [
  { path: "/repo/a.ts", rel: "a.ts", op: "modify", added: 1, removed: 0 },
  { path: "/repo/b.ts", rel: "b.ts", op: "modify", added: 2, removed: 1 },
];
let session = 0;
async function mountPane(props = {}) {
  sent().length = 0;
  session += 1;
  const sessionId = `review-session-${session}`;
  const view = await render(createElement(ReviewTabPane, { sessionId, assistantMsgId: "assistant-1", ...props }));
  await settle(view);
  return { view, sessionId };
}

test("Review asks for the turn's first page of up to 100 files, without a snapshot", async () => {
  const { view, sessionId } = await mountPane();
  const [request] = sentOf("review_scope");
  assert.equal(request.responseType, "review_scope_result");
  assert.deepEqual(request.payload, {
    session_id: sessionId, assistant_msg_id: "assistant-1", scope: "turn", folder: undefined,
    category: "All", query: "", sort: "path", cursor: null, limit: 100,
  });
  // The matcher accepts only this scope's answer.
  assert.equal(request.match(scopeAnswer(request)), true);
  assert.equal(request.match(scopeAnswer(request, { assistant_msg_id: "other" })), false);
  assert.equal(request.match(scopeAnswer(request, { session_id: "other" })), false);
  await view.unmount();
});

test("A ready scope selects the first file and loads its diff against the snapshot; one diff is mounted", async () => {
  const { view, sessionId } = await mountPane();
  const [scope] = sentOf("review_scope");
  await answer(view, scope, scopeAnswer(scope, { status: "ready", snapshot_id: "snap-1", files: FILES, file_count: 2 }));
  const [diff] = sentOf("review_file_diff");
  assert.equal(diff.payload.path, "/repo/a.ts");
  assert.equal(diff.payload.snapshot_id, "snap-1");
  assert.equal(diff.payload.session_id, sessionId);
  assert.equal(diff.match({ ...diff.payload, snapshot_id: "snap-0" }), false, "an answer for another snapshot is ignored");
  assert.equal(view.container.querySelector("[data-mounted-diff-count]").dataset.mountedDiffCount, "1");
  await answer(view, diff, { ...diff.payload, diff: "@@ -1 +1 @@\n-a\n+b", diff_state: "text", line_count: 2 });
  assert.equal(view.container.querySelector("[data-mounted-diff-lines]").dataset.mountedDiffLines, "2");
  await view.unmount();
});

test("Review says why a turn had no snapshots and who else worked in the folder", async () => {
  const { view } = await mountPane();
  const [scope] = sentOf("review_scope");
  await answer(view, scope, scopeAnswer(scope, {
    status: "ready", snapshot_id: "snap-1", files: FILES, file_count: 2, no_snapshots: ["no_git"],
    snapshot_limits: { files: 50_000, bytes: 2 ** 31, scanned_bytes: 512 * 1024 }, beside: [{ session_id: "s2", title: "Tidy up" }],
  }));
  assert.match(view.container.textContent, /Snapshots need Git, and none was found.*up to 512 KB/);
  assert.match(view.container.textContent, /Another conversation worked in this folder at the same time: “Tidy up”/);
  await view.unmount();
});

test("A stale snapshot clears the pane and retries once; a second stale answer says nothing and is asked again later", async () => {
  const { view } = await mountPane();
  const [first] = sentOf("review_scope");
  await answer(view, first, scopeAnswer(first, { status: "stale", error: "STALE_SNAPSHOT" }));
  const retries = sentOf("review_scope");
  assert.equal(retries.length, 2, "the stale answer triggers one fresh request");
  assert.equal(retries[1].payload.cursor, null);
  assert.equal(retries[1].payload.snapshot_id, undefined);
  await answer(view, retries[1], scopeAnswer(retries[1], { status: "stale", error: "STALE_SNAPSHOT" }));
  assert.equal(sentOf("review_scope").length, 2, "no immediate retry loop");
  assert.doesNotMatch(view.container.textContent, /STALE_SNAPSHOT|No changes in this scope/);
  assert.equal(view.container.querySelector("[data-mounted-diff-count]").dataset.mountedDiffCount, "0");
  await view.act(async () => { await new Promise((resolve) => setTimeout(resolve, 1100)); });
  assert.equal(sentOf("review_scope").length, 3, "asked again after a backoff");
  await view.unmount();
});

test("A stale snapshot on the diff clears the selection and reloads the scope", async () => {
  const { view } = await mountPane();
  const [scope] = sentOf("review_scope");
  await answer(view, scope, scopeAnswer(scope, { status: "ready", snapshot_id: "snap-1", files: FILES, file_count: 2 }));
  const [diff] = sentOf("review_file_diff");
  await answer(view, diff, { ...diff.payload, error: "STALE_SNAPSHOT" });
  assert.equal(sentOf("review_scope").length, 2);
  assert.equal(view.container.querySelector("[data-mounted-diff-count]").dataset.mountedDiffCount, "0");
  await view.unmount();
});

test("A history change in the same session reloads the scope; another session's does not", async () => {
  const { view, sessionId } = await mountPane();
  const [scope] = sentOf("review_scope");
  await answer(view, scope, scopeAnswer(scope, { status: "ready", snapshot_id: "snap-1", files: FILES, file_count: 2 }));
  await view.act(() => { window.dispatchEvent(new window.CustomEvent("turn-files-history-changed", { detail: { sessionId: "elsewhere" } })); });
  await settle(view);
  assert.equal(sentOf("review_scope").length, 1);
  await view.act(() => { window.dispatchEvent(new window.CustomEvent("turn-files-history-changed", { detail: { sessionId } })); });
  await settle(view);
  const scopes = sentOf("review_scope");
  assert.equal(scopes.length, 2);
  assert.equal(scopes[1].payload.cursor, null);
  await view.unmount();
});

test("A scope request with no reply, or whose listing ran out of time, says nothing and is asked again", async () => {
  for (const late of [null, { status: "unavailable", error: "git command timed out", files: [], file_count: 0 }]) {
    const { view } = await mountPane();
    assert.doesNotMatch(view.container.textContent, /Loading/, "no notice while the files are read");
    const [scope] = sentOf("review_scope");
    await answer(view, scope, late && scopeAnswer(scope, late));
    assert.doesNotMatch(view.container.textContent, /disconnected|Loading|timed out|No changes in this scope/i);
    await view.act(() => new Promise((resolve) => setTimeout(resolve, 1100)));
    await settle(view);
    assert.equal(sentOf("review_scope").length, 2, "the read is retried after a short wait");
    await view.unmount();
  }
});

test("A scope that cannot be listed says why instead of No changes", async () => {
  for (const [reason, said, initialFolder] of [
    ["no_folder", "This chat's project folder was not found"],
    ["no_repository", "This project is not a Git repository"],
    ["no_folder", "This folder was not found", "/work/library"],
    ["no_repository", "This folder is not a Git repository", "/work/library"],
    ["too_many_changes", "Too many changes to show"],
    ["git_refused", "Git cannot read this repository"],
  ]) {
    const { view } = await mountPane({ initialScope: "unstaged", initialFolder });
    const [scope] = sentOf("review_scope");
    await answer(view, scope, scopeAnswer(scope, { status: "unavailable", reason, error: "fatal: ...", files: [], file_count: 0 }));
    assert.equal(view.container.querySelector("aside").textContent, said);
    assert.equal(view.container.querySelector("main").textContent, said, "the list is folded away in a narrow pane");
    await view.unmount();
  }
  // Listed, but too large to keep for reading diffs from.
  const { view } = await mountPane({ initialScope: "unstaged" });
  const [scope] = sentOf("review_scope");
  await answer(view, scope, scopeAnswer(scope, {
    status: "unavailable", reason: "too_many_changes", error: "REVIEW_SNAPSHOT_LIMIT", files: FILES, file_count: 2,
  }));
  assert.match(view.container.querySelector("aside").textContent, /a\.ts.*b\.ts/s);
  assert.match(view.container.querySelector("main").textContent, /Too many changes to show/);
  await view.unmount();
});

const button = (view, label) => [...view.container.querySelectorAll("button")]
  .find((element) => element.getAttribute("aria-label") === label || element.textContent.trim() === label);
const DIFF = "--- a/a.ts [index-to-worktree]\n+++ b/a.ts [index-to-worktree]\n@@ -1,2 +1,2 @@\n keep\n-old\n+new";

async function readyPane(scopeName, extra = {}, diffAnswer = { diff: DIFF, diff_state: "available", line_count: 4 }, props = {}) {
  const mounted = await mountPane({ initialScope: scopeName, ...props });
  const [scope] = sentOf("review_scope");
  assert.equal(scope.payload.scope, scopeName);
  await answer(mounted.view, scope, scopeAnswer(scope, {
    status: "ready", snapshot_id: "snap-1", files: FILES, file_count: 2, source: "git", ...extra,
  }));
  const [diff] = sentOf("review_file_diff");
  await answer(mounted.view, diff, { ...diff.payload, ...diffAnswer });
  return mounted;
}

test("A file opened from the chat, or the same scope or file type chosen again, is listed once more and shown", async () => {
  let opened = 1;
  const { view, sessionId } = await mountPane({ initialPath: "/repo/a.ts", opened });
  const open = (initialPath) => view.rerender(createElement(ReviewTabPane, {
    sessionId, assistantMsgId: "assistant-1", initialPath, opened: opened += 1,
  }));
  const choose = (label) => view.act(async () => [...view.container.querySelectorAll("[role=menuitem]")].find((item) => item.textContent === label).click());
  const read = (name) => view.act(async () => [...view.container.querySelectorAll("aside button")].find((item) => item.textContent.includes(name)).click());
  let listings = 0;
  for (const [what, act, path] of [
    ["the pane opens", () => {}, "/repo/a.ts"],
    ["another file of the card", () => open("/repo/b.ts"), "/repo/b.ts"],
    ["that file again, after reading another one in the pane", async () => { await read("a.ts"); await open("/repo/b.ts"); }, "/repo/b.ts"],
    ["the card's Review", () => open(undefined), "/repo/a.ts"],
    ["the same scope", () => choose("This turn"), "/repo/a.ts"],
    ["the same file type", () => choose("All types"), "/repo/a.ts"],
  ]) {
    await act();
    await settle(view);
    assert.equal(sentOf("review_scope").length, listings += 1, `${what}: one listing`);
    assert.doesNotMatch(view.container.textContent, /No textual changes/, `${what}: not said before the diff is here`);
    const scope = sentOf("review_scope").at(-1);
    await answer(view, scope, scopeAnswer(scope, { status: "ready", snapshot_id: `snap-${listings}`, files: FILES, file_count: 2 }));
    const diff = sentOf("review_file_diff").at(-1);
    assert.deepEqual([diff.payload.path, diff.payload.snapshot_id], [path, `snap-${listings}`], what);
    await answer(view, diff, { ...diff.payload, diff: DIFF, diff_state: "available", line_count: 4 });
    assert.match(view.container.querySelector("main").textContent, /keep/, what);
  }
  await view.unmount();
});

test("A Review tab comes back where it was left, however often another one was opened; opened again, it starts over", async () => {
  const pane = (sessionId, opened) => createElement(ReviewTabPane, { sessionId, assistantMsgId: "assistant-1", opened });
  const answerDiff = (view) => {
    const diff = sentOf("review_file_diff").at(-1);
    return answer(view, diff, { ...diff.payload, diff: DIFF, diff_state: "available", line_count: 4 });
  };
  const load = async (view) => {
    const scope = sentOf("review_scope").at(-1);
    await answer(view, scope, scopeAnswer(scope, { status: "ready", snapshot_id: "snap-1", files: FILES, file_count: 2 }));
    await answerDiff(view);
  };
  const current = (view) => view.container.querySelector("aside [aria-current=true]")?.textContent.trim();

  const left = await mountPane({ opened: 1 });
  await load(left.view);
  await left.view.act(async () => [...left.view.container.querySelectorAll("aside button")].find((item) => item.textContent.includes("b.ts")).click());
  await answerDiff(left.view);
  await left.view.unmount();

  const other = await mountPane({ opened: 1 });
  await load(other.view);
  for (let opened = 2; opened <= 20; opened += 1) {
    await other.view.rerender(pane(other.sessionId, opened));
    await settle(other.view);
    await load(other.view);
  }
  await other.view.unmount();

  const back = await render(pane(left.sessionId, 1));
  assert.match(current(back) ?? "nothing", /b\.ts/, "before any answer");
  await back.unmount();
  const again = await render(pane(left.sessionId, 2));
  assert.equal(current(again), undefined, "what was left is not where the chat points now");
  await again.unmount();
});

test("The header is one row: the scope menu with its totals, and a … menu with Review with agent and File type", async () => {
  const { view } = await mountPane();
  const [scopeMenu, moreMenu] = view.container.querySelectorAll("header [role=menu]");
  const items = (menu) => [...menu.querySelectorAll(":scope > * > [role=menuitem], :scope > [role=menuitem]")].map((item) => item.textContent);
  assert.deepEqual(items(scopeMenu), ["This turn", "Unstaged", "Staged", "Branch"]);
  assert.ok(button(view, "Review scope").textContent.startsWith("This turn"));
  assert.ok(button(view, "Review options"));
  assert.ok(moreMenu.textContent.includes("Review with agent"));
  assert.ok(moreMenu.textContent.includes("File type"));
  assert.equal(view.container.querySelector("[role=tab]"), null, "no segmented scope control");
  await view.act(async () => button(view, "Branch").click());
  assert.equal(sentOf("review_scope").at(-1).payload.scope, "branch");
  await view.unmount();
});

test("Unstaged offers Stage on a hunk and the file; Staged offers Unstage; no staging without a local repo", async () => {
  let { view } = await readyPane("unstaged", { staging: true });
  assert.ok(button(view, "Stage"), "hunk Stage");
  assert.ok(button(view, "Revert"), "hunk Revert stays");
  await view.act(async () => button(view, "Stage").click());
  const [stage] = sentOf("review_stage");
  assert.equal(stage.responseType, "review_stage_result");
  assert.equal(stage.payload.scope, "unstaged");
  assert.equal(stage.payload.path, "/repo/a.ts");
  assert.deepEqual(stage.payload.hunk, { old_start: 1, new_start: 1, lines: [" keep", "-old", "+new"] });
  await answer(view, stage, { status: "ready" });
  const reload = sentOf("review_scope");
  assert.equal(reload.length, 2, "the scope reloads after staging");
  await answer(view, reload[1], scopeAnswer(reload[1], {
    status: "ready", snapshot_id: "snap-2", files: FILES, file_count: 2, source: "git", staging: true,
  }));
  await view.act(async () => button(view, "Stage file").click());
  const stageFile = sentOf("review_stage");
  assert.equal(stageFile.length, 2);
  assert.equal(stageFile[1].payload.hunk, undefined);
  assert.equal(stageFile[1].payload.snapshot_id, "snap-2");
  await view.unmount();

  ({ view } = await readyPane("staged", { staging: true }));
  assert.ok(button(view, "Unstage file"));
  await view.unmount();

  ({ view } = await readyPane("unstaged", { staging: false }));
  assert.equal(button(view, "Stage"), undefined);
  assert.equal(button(view, "Stage file"), undefined);
  await view.unmount();
});

test("A listing, a diff and Stage wait for git on another machine, which answers over several connections", async () => {
  const { view } = await readyPane("unstaged", { staging: true });
  await view.act(() => button(view, "Stage").click());
  for (const action of ["review_scope", "review_file_diff", "review_stage"]) {
    assert.ok(sentOf(action)[0].timeout >= 60_000, `${action}: ${sentOf(action)[0].timeout} ms`);
  }
  await view.unmount();
});

test("Revert says what the block did to the newline at the end of the file", async () => {
  const { view } = await readyPane("unstaged", {}, {
    diff: "@@ -1,2 +1,2 @@\n keep\n-old\n+new\n\\ No newline at end of file", diff_state: "available", line_count: 5,
  });
  assert.match(view.container.textContent, /No newline at end of file/);
  assert.ok(button(view, "Revert"));
  await view.act(async () => button(view, "Revert").click());
  const [revert] = sentOf("review_revert_hunk");
  assert.deepEqual(revert.payload.hunk, {
    new_start: 1, old_lines: ["keep", "old"], new_lines: ["keep", "new"], final_newline: "removed",
  });

  // The notice takes it back with the hunk of the answer, whatever is selected by then.
  const undo = { new_start: 1, old_lines: ["keep", "new"], new_lines: ["keep", "old"], final_newline: "added", text_digest: "d1" };
  await view.act(async () => { revert.resolve({ status: "ready", undo }); await new Promise((resolve) => setTimeout(resolve, 5)); });
  const notice = globalThis.__toasts.at(-1);
  assert.match(notice.message, /Reverted/);
  assert.equal(notice.action.label, "Undo");
  await view.act(async () => notice.action.run());
  const taken = sentOf("review_revert_hunk").at(-1);
  assert.deepEqual([taken.payload.undo, taken.payload.hunk, taken.payload.path], [true, undo, revert.payload.path]);
  await view.act(async () => { taken.resolve({ status: "conflict" }); await new Promise((resolve) => setTimeout(resolve, 5)); });
  assert.match(globalThis.__toasts.at(-1).message, /changed since, so the revert stays/);
  await view.unmount();
});

test("A page that goes on with a block offers no Stage or Revert for the part it shows", async () => {
  const page = { diff: "@@ -201,2 +201,2 @@\n keep\n-old\n+new", diff_state: "available", line_count: 4 };
  let { view } = await readyPane("unstaged", { staging: true }, { ...page, continued: true });
  assert.match(view.container.textContent, /Lines 201–202/);
  assert.ok(!button(view, "Stage") && !button(view, "Revert"));
  assert.ok(button(view, "Stage file"));
  await view.unmount();
  ({ view } = await readyPane("unstaged", { staging: true }, { ...page, continued: false }));
  assert.ok(button(view, "Stage") && button(view, "Revert"));
  await view.unmount();
});

test("A submodule is shown as one, not as a file without textual changes", async () => {
  const files = [{ path: "/repo/vendor", rel: "vendor", op: "modify", added: 1, removed: 1, diff_state: "submodule" }];
  const { view } = await readyPane("unstaged", { staging: true, files, file_count: 1 }, { diff: "", diff_state: "submodule" });
  assert.match(view.container.querySelector("main").textContent, /Submodule/);
  assert.doesNotMatch(view.container.textContent, /No textual changes/);
  assert.ok(button(view, "Stage file"));
  await view.unmount();
});

test("A file whose permissions alone changed says from what to what", async () => {
  const files = [{ path: "/repo/.env", rel: ".env", op: "modify", added: 0, removed: 0 }];
  const { view } = await readyPane("branch", { files, file_count: 1 }, { diff: "", diff_state: "available", modes: ["0600", "0644"] });
  assert.match(view.container.querySelector("main").textContent, /Permissions changed from 0600 to 0644/);
  assert.doesNotMatch(view.container.textContent, /No textual changes/);
  await view.unmount();
});

test("A block of a file on a paired computer has no Revert, which writes files on this one only", async () => {
  const files = [{ path: "mesh://laptop/work/a.ts", rel: "a.ts", op: "modify", added: 1, removed: 1 }];
  let { view } = await readyPane("turn", { source: "mutation_journal", files, file_count: 1 });
  assert.match(view.container.textContent, /Lines 1–2/);
  assert.ok(!button(view, "Revert"));
  await view.unmount();
  ({ view } = await readyPane("turn", { source: "mutation_journal" }));
  assert.ok(button(view, "Revert"));
  await view.unmount();
});

test("Line comments stay pinned under their line and go out together", async () => {
  const { useReviewNotes } = await import("../../components/center-tabs/review/review-notes-store.ts");
  const { view, sessionId } = await readyPane("unstaged", { staging: true });
  await view.act(async () => {
    useReviewNotes.getState().addComment(sessionId, {
      id: "c1", scope: "unstaged", path: "/repo/a.ts", rel: "a.ts", side: "new", line: 2, quote: "new", body: "Why new?",
    });
  });
  const card = view.container.querySelector("[data-note=comment]");
  assert.match(card.textContent, /Why new\?/);
  assert.ok(button(view, "Edit") && button(view, "Delete"));
  assert.match(view.container.textContent, /1 comment/);
  globalThis.__sentMessages = [];
  await view.act(async () => button(view, "Send to agent").click());
  assert.deepEqual(globalThis.__sentMessages, [{
    sessionId,
    text: "Please address my review comments on these changes:\n\n`a.ts` line 2:\n> new\nWhy new?",
  }]);
  assert.deepEqual(useReviewNotes.getState().comments[sessionId], []);
  assert.equal(view.container.querySelector("[data-note=comment]"), null);
  await view.unmount();
});

test("A line of the diff shows the file at that line and comes back to the diff", async () => {
  const { view } = await readyPane("unstaged", { staging: true });
  const line = (text) => [...view.container.querySelectorAll("main .line")].find((element) => element.textContent.endsWith(text) && !element.closest(".hidden"));
  const viewer = () => view.container.querySelector("[data-viewer]")?.dataset.viewer;
  assert.equal(
    view.container.querySelectorAll("main .line").length,
    view.container.querySelectorAll('main .line [aria-label="Show this line in the file"]').length,
    "every diff line mounts its actions for zero-rerender CSS hover/focus reveal",
  );
  await view.act(async () => line("new").querySelector('[aria-label="Show this line in the file"]').click());
  assert.equal(viewer(), "/repo/a.ts:2");
  assert.match(view.container.textContent, /Line 2 of the file as it is now/);
  assert.equal(line("new"), undefined);
  await view.act(async () => button(view, "Back to the changes").click());
  assert.equal(viewer(), undefined);
  assert.ok(line("new"));

  const key = (element, name) => view.act(() => element.dispatchEvent(Object.assign(new Event("keydown", { bubbles: true, cancelable: true }), { key: name })));
  await key(line("old"), "f");
  assert.equal(viewer(), "/repo/a.ts:2", "a removed line counts as the one after it");
  await key(view.container.querySelector("[data-viewer]"), "Escape");
  assert.ok(line("old"));
  await key(line("old"), "f");
  await view.act(async () => [...view.container.querySelectorAll("aside button")].find((element) => element.textContent.includes("b.ts")).click());
  assert.equal(viewer(), undefined, "another file starts at its changes");
  await view.unmount();
});

test("A comment being written is there again after a look at the file", async () => {
  const { view } = await readyPane("unstaged", { staging: true });
  const line = (text) => [...view.container.querySelectorAll("main .line")].find((element) => element.textContent.endsWith(text));
  const press = (element, name) => view.act(() => element.dispatchEvent(Object.assign(new Event("keydown", { bubbles: true, cancelable: true }), { key: name })));
  await press(line("new"), "c");
  const field = () => view.container.querySelector("[data-line-comment] textarea");
  await view.act(() => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field()), "value").set.call(field(), "Two sentences. Not saved yet.");
    field().dispatchEvent(new Event("input", { bubbles: true }));
  });
  await press(line("old"), "f");
  assert.ok(view.container.querySelector("[data-viewer]") && field().closest(".hidden"), "the file stands in place of the diff");
  await view.act(async () => button(view, "Back to the changes").click());
  assert.equal(field().value, "Two sentences. Not saved yet.");
  assert.equal(field().closest(".hidden"), null);
  await view.unmount();
});

test("A file of a project on another machine is read through the project, and no editor of this computer opens it", async () => {
  const { useMachines } = await import("../../lib/machines/store.ts");
  const { refreshCodeEditors } = await import("../../lib/files/code-editors.ts");
  useMachines.setState({ loaded: true, items: [{ id: "box", name: "Box", shell: { remote_files: true } }] });
  // The desktop App on this computer, with an editor.
  window.location.hostname = "localhost";
  window.openprogramDesktop = { editors: { list: async () => ({ editors: [{ id: "vscode", name: "VS Code", folders: true }], current: "vscode" }) } };
  await refreshCodeEditors();
  globalThis.__projects = { projects: [{ id: "p1", name: "app", path: "/repo", is_default: false, machine_id: "box" }], current_project_id: "p1" };
  const files = [{ path: "/repo/docs/a.md", rel: "docs/a.md", op: "modify", added: 1, removed: 1 }];
  try {
    const { view } = await readyPane("unstaged", { source: "git", files, file_count: 1 });
    const line = [...view.container.querySelectorAll("main .line")].at(-1);
    const press = (name) => view.act(() => line.dispatchEvent(Object.assign(new Event("keydown", { bubbles: true, cancelable: true }), { key: name })));
    const viewer = () => view.container.querySelector("[data-viewer]")?.dataset.viewer;
    assert.doesNotMatch(view.container.innerHTML, /Open in VS Code/);
    await press("f");
    assert.equal(viewer(), "p1/docs/a.md:2");
    const read = globalThis.__projects;
    globalThis.__projects = null;
    await view.act(() => globalThis.__projectsChanged());
    assert.equal(viewer(), "p1/docs/a.md:2", "the file stays while the project list is read again");
    globalThis.__projects = read;
    await view.act(() => globalThis.__projectsChanged());
    await view.act(async () => button(view, "Back to the changes").click());
    await view.act(async () => button(view, "Preview").click());
    assert.equal(viewer(), "p1/docs/a.md:");
    await view.act(async () => button(view, "Show changes").click());
    await view.unmount();

    globalThis.__projects = { projects: [{ id: "p1", name: "app", path: "/repo", is_default: false }], current_project_id: "p1" };
    const { view: local } = await readyPane("unstaged", { source: "git", files, file_count: 1 });
    assert.ok(button(local, "Open in VS Code"), "a file on this computer has one");
    await local.unmount();
  } finally {
    globalThis.__projects = undefined;
    delete window.openprogramDesktop;
    useMachines.setState({ loaded: false, items: [] });
  }
});

test("Where a changed file is read: here, through the project on its machine, or nowhere", async () => {
  const { reviewFilePlace } = await import("../../components/center-tabs/review/review-file-place.ts");
  const box = { id: "p1", path: "/home/me/app/", machine_id: "box" };
  const there = { project: box, folderHere: false, chatHere: true };
  const inProject = (path) => ({ view: { projectId: "p1", path, abs: false }, editor: null });
  const here = (path) => ({ view: { projectId: "", path, abs: true }, editor: path });
  assert.deepEqual(reviewFilePlace("/home/me/app/src/a.py", true, there), inProject("src/a.py"));
  assert.deepEqual(reviewFilePlace("machine://box/home/me/app/src/a.py", false, there), inProject("src/a.py"));
  assert.equal(reviewFilePlace("machine://other/home/me/app/src/a.py", false, there), null, "the same path on a third machine");
  assert.equal(reviewFilePlace("/home/me/application/a.py", true, there), null, "a working folder beside the project");
  assert.deepEqual(reviewFilePlace("/home/me/app/a.py", false, there), here("/home/me/app/a.py"), "an edit recorded without a machine was made here");
  const local = { project: { id: "p2", path: "C:\\work\\app" }, folderHere: true, chatHere: true };
  assert.deepEqual(reviewFilePlace("C:\\work\\app\\a.py", true, local), here("C:\\work\\app\\a.py"));
  assert.equal(reviewFilePlace("/repo/a.py", true, { ...local, project: undefined }), null, "not before the project is known");
  assert.equal(reviewFilePlace("mesh://peer/repo/a.py", false, local), null);
  const paired = { project: { id: "p3", path: "C:\\work\\app", machine_id: "laptop" }, folderHere: false, chatHere: false };
  assert.deepEqual(reviewFilePlace("C:\\work\\app\\src\\a.py", true, paired).view, { projectId: "p3", path: "src/a.py", abs: false });
  assert.equal(reviewFilePlace("/x/a.py", false, { ...local, chatHere: false }), null, "a chat kept on another computer");
});

test("A deleted file and one on a paired computer have no line to show", async () => {
  for (const file of [{ path: "/repo/a.ts", rel: "a.ts", op: "delete" }, { path: "mesh://peer/repo/a.ts", rel: "a.ts", op: "modify" }]) {
    const { view } = await readyPane("unstaged", { files: [{ ...file, added: 1, removed: 1 }], file_count: 1 });
    const line = [...view.container.querySelectorAll("main .line")].at(-1);
    await view.act(() => line.dispatchEvent(new Event("mouseover", { bubbles: true })));
    assert.ok(button(view, "Comment on this line"));
    assert.equal(button(view, "Show this line in the file"), undefined);
    await view.unmount();
  }
});

// The same file name in the project and in a working folder of the chat.
const LIBRARY = "/work/library";
const IN_LIBRARY = { files: [{ path: `${LIBRARY}/a.ts`, rel: "a.ts", op: "modify", added: 1, removed: 1 }], file_count: 1 };

test("Opened for a working folder, Unstaged and Staged are that folder's and say so; This turn and Branch stay the chat's", async () => {
  const { view } = await readyPane("unstaged", { staging: true, ...IN_LIBRARY }, undefined, { initialFolder: LIBRARY });
  const title = () => button(view, "Review scope").textContent;
  const [scope] = sentOf("review_scope");
  const [diff] = sentOf("review_file_diff");
  for (const request of [scope, diff]) {
    const reply = { ...request.payload };
    assert.deepEqual([request.payload.folder, request.match(reply), request.match({ ...reply, folder: "" })], [LIBRARY, true, false]);
  }
  assert.match(title(), /^Unstaged.*library/);
  assert.equal(button(view, "Review scope").querySelector("[data-tip]").dataset.tip, LIBRARY);
  for (const [label, action] of [
    ["Stage", "review_stage"], ["Stage file", "review_stage"], ["Revert", "review_revert_hunk"], ["Review with agent", "review_agent"],
  ]) {
    await view.act(async () => button(view, label).click());
    const request = sentOf(action).at(-1);
    assert.deepEqual([request.payload.folder, request.payload.path], [LIBRARY, action === "review_agent" ? undefined : `${LIBRARY}/a.ts`], label);
    await answer(view, request, { status: "blocked" });
  }
  for (const [label, folder] of [["This turn", undefined], ["Staged", LIBRARY], ["Branch", undefined], ["Unstaged", LIBRARY]]) {
    await view.act(async () => button(view, label).click());
    assert.equal(sentOf("review_scope").at(-1).payload.folder, folder, label);
    assert.equal(title().includes("library"), Boolean(folder), label);
  }
  await view.unmount();
});

test("Notes on a working folder's file name it by its full path and are not shown on the project's file of that name", async () => {
  const { view, sessionId } = await readyPane("unstaged", IN_LIBRARY, undefined, { initialFolder: LIBRARY });
  const notes = () => [...view.container.querySelectorAll("[data-note]")].map((card) => card.textContent);
  const review = async (body) => {
    await view.act(async () => button(view, "Review with agent").click());
    await answer(view, sentOf("review_agent").at(-1), { status: "ready", findings: [{ path: "a.ts", line: 2, severity: "low", body }] });
  };
  let opened = 1;
  const open = async (initialFolder, listed) => {
    const before = sentOf("review_scope").length;
    await view.rerender(createElement(ReviewTabPane, {
      sessionId, assistantMsgId: "assistant-1", initialScope: "unstaged", initialFolder, opened: opened += 1,
    }));
    await settle(view);
    assert.equal(sentOf("review_scope").length, before + 1, "one listing");
    const scope = sentOf("review_scope").at(-1);
    assert.equal(scope.payload.folder, initialFolder);
    await answer(view, scope, scopeAnswer(scope, { status: "ready", snapshot_id: `snap-${opened}`, source: "git", ...listed }));
    const diff = sentOf("review_file_diff").at(-1);
    await answer(view, diff, { ...diff.payload, diff: DIFF, diff_state: "available", line_count: 4 });
  };
  await review("In the library.");
  const line = [...view.container.querySelectorAll("main .line")].find((element) => element.textContent.endsWith("new"));
  await view.act(async () => line.querySelector('[aria-label="Comment on this line"]').click());
  const input = view.container.querySelector("textarea");
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value").set.call(input, "Why new?");
  await view.act(() => input.dispatchEvent(new Event("input", { bubbles: true })));
  await view.act(() => input.closest("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  assert.equal(notes().length, 2);

  await open(undefined, { files: FILES, file_count: 2 });
  assert.deepEqual(notes(), [], "the project's a.ts has none");
  await review("In the project.");
  await open(LIBRARY, IN_LIBRARY);
  assert.deepEqual(notes().map((note) => note.match(/In the \w+\.|Why new\?/)[0]).sort(), ["In the library.", "Why new?"]);

  globalThis.__sentMessages = [];
  await view.act(async () => button(view, "Fix").click());
  await view.act(async () => button(view, "Send to agent").click());
  assert.deepEqual(globalThis.__sentMessages.map(({ text }) => text.match(/`[^`]+` line \d+/)[0]), Array(2).fill("`/work/library/a.ts` line 2"));
  await view.unmount();
});

test("Review with agent shows its findings under their lines; Fix sends them", async () => {
  const { view, sessionId } = await readyPane("unstaged", { staging: true });
  await view.act(async () => button(view, "Review with agent").click());
  const [review] = sentOf("review_agent");
  assert.equal(review.responseType, "review_agent_result");
  assert.equal(review.payload.scope, "unstaged");
  assert.equal(review.payload.snapshot_id, "snap-1");
  assert.equal(button(view, "Stop review").disabled, false, "the busy button stops the review");
  await answer(view, review, { status: "ready", findings: [
    { path: "a.ts", line: 2, severity: "high", body: "This breaks callers." },
  ] });
  const card = view.container.querySelector("[data-note=finding]");
  assert.match(card.textContent, /Agent review · high/);
  assert.match(card.textContent, /This breaks callers\./);
  globalThis.__sentMessages = [];
  await view.act(async () => button(view, "Fix").click());
  assert.equal(globalThis.__sentMessages[0].sessionId, sessionId);
  assert.match(globalThis.__sentMessages[0].text, /review finding \(high\) in `a\.ts` line 2/);
  assert.equal(view.container.querySelector("[data-note=finding]"), null);
  assert.ok(button(view, "Review with agent"));
  await view.unmount();
});

test("Stop review cancels the running review on the server and ignores its answer", async () => {
  const { view } = await readyPane("unstaged");
  await view.act(async () => button(view, "Review with agent").click());
  const [review] = sentOf("review_agent");
  assert.ok(review.payload.review_id, "the review is named so it can be stopped");
  assert.ok(review.match.signal, "the wait is abortable");
  globalThis.__wsFired = [];
  await view.act(async () => button(view, "Stop review").click());
  assert.deepEqual(globalThis.__wsFired, [{ action: "review_agent_cancel", payload: { review_id: review.payload.review_id } }]);
  assert.equal(review.match.signal.aborted, true);
  assert.equal(button(view, "Review with agent").disabled, false);
  await answer(view, review, { status: "ready", findings: [
    { path: "a.ts", line: 2, severity: "high", body: "Too late." },
  ] });
  assert.equal(view.container.querySelector("[data-note=finding]"), null);
  await view.unmount();
});

test("A review whose socket dropped is asked for again and its findings still arrive", async () => {
  const { view } = await readyPane("unstaged");
  await view.act(async () => button(view, "Review with agent").click());
  const [review] = sentOf("review_agent");
  globalThis.__socketOpen = false;
  await answer(view, review, null);
  assert.equal(sentOf("review_agent_wait").length, 0, "waits for the socket to come back");
  assert.ok(button(view, "Stop review"), "still running meanwhile");
  globalThis.__socketOpen = true;
  await view.act(async () => { for (const handler of [...globalThis.__onReconnected]) handler(); });
  const [wait] = sentOf("review_agent_wait");
  assert.equal(wait.payload.review_id, review.payload.review_id);
  await answer(view, wait, { status: "ready", findings: [
    { path: "a.ts", line: 2, severity: "medium", body: "Late but kept." },
  ] });
  assert.match(view.container.querySelector("[data-note=finding]").textContent, /Late but kept\./);
  await view.unmount();
});

test("A failed Review with agent only makes the button usable again", async () => {
  const { view } = await readyPane("unstaged");
  await view.act(async () => button(view, "Review with agent").click());
  const [review] = sentOf("review_agent");
  await answer(view, review, null);
  const [wait] = sentOf("review_agent_wait");
  await answer(view, wait, { status: "error", error_code: "UNKNOWN_REVIEW" });
  assert.equal(button(view, "Review with agent").disabled, false);
  assert.equal(view.container.querySelector("[data-note=finding]"), null);
  await view.unmount();
});

test("Review options expose Sort by controls and forward selected sort across protocol requests", async () => {
  const { view } = await readyPane("unstaged", { staging: true });
  const [, moreMenu] = view.container.querySelectorAll("header [role=menu]");
  assert.ok(moreMenu.textContent.includes("Sort by"), "Review options menu includes Sort by submenu");

  const pickMenu = (label) => view.act(async () => {
    const item = [...view.container.querySelectorAll("header [role=menuitem]")]
      .find((el) => el.textContent.trim() === label);
    assert.ok(item, `menu item "${label}" exists`);
    item.click();
  });

  await pickMenu("Recent");
  await settle(view);
  const recentScope = sentOf("review_scope").at(-1);
  assert.equal(recentScope.payload.sort, "recent");
  assert.equal(recentScope.payload.cursor, null);
  await answer(view, recentScope, scopeAnswer(recentScope, {
    status: "ready", snapshot_id: "snap-recent", files: FILES, file_count: 2, source: "git", staging: true,
  }));
  const recentDiff = sentOf("review_file_diff").at(-1);
  assert.equal(recentDiff.payload.sort, "recent");
  await answer(view, recentDiff, { ...recentDiff.payload, diff: DIFF, diff_state: "available", line_count: 4 });

  await view.act(async () => button(view, "Stage file").click());
  assert.equal(sentOf("review_stage").at(-1).payload.sort, "recent");
  await answer(view, sentOf("review_stage").at(-1), { status: "blocked" });

  await pickMenu("Category");
  await settle(view);
  assert.equal(sentOf("review_scope").at(-1).payload.sort, "category");
  await view.unmount();
});

test("Review file filter SearchInput sends trimmed query, stays mounted on zero matches, and clears cleanly", async () => {
  const { view } = await readyPane("unstaged");
  const filterInput = () => view.container.querySelector('aside input[aria-label="Filter files"]');
  assert.ok(filterInput(), "SearchInput renders in the file rail when files exist");

  const setInputValue = async (value) => {
    const el = filterInput();
    await view.act(() => {
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value").set.call(el, value);
      el.dispatchEvent(new Event("input", { bubbles: true }));
    });
  };

  // Typing debounces and trims query before sending review_scope.
  await setInputValue("  b.ts  ");
  assert.equal(sentOf("review_scope").length, 1, "debounced before firing immediately");
  await view.act(async () => { await new Promise((resolve) => setTimeout(resolve, 200)); });
  await settle(view);
  const filteredScope = sentOf("review_scope").at(-1);
  assert.equal(filteredScope.payload.query, "b.ts");
  assert.equal(filteredScope.payload.cursor, null);

  // Zero-match filter keeps SearchInput mounted and shows filter-specific empty notice.
  await answer(view, filteredScope, scopeAnswer(filteredScope, {
    status: "ready", snapshot_id: "snap-empty", files: [], file_count: 0,
  }));
  assert.ok(filterInput(), "SearchInput stays mounted when query matches 0 files");
  assert.match(view.container.querySelector("aside").textContent, /No files match this filter/);
  assert.doesNotMatch(view.container.textContent, /No changes in this scope/);

  // Escape immediately clears the query and reloads unfiltered files without unmounting SearchInput.
  await view.act(() => {
    filterInput().dispatchEvent(Object.assign(new window.Event("keydown", { bubbles: true, cancelable: true }), { key: "Escape" }));
  });
  await settle(view);
  const clearedScope = sentOf("review_scope").at(-1);
  assert.equal(clearedScope.payload.query, "");
  assert.equal(filterInput().value, "");
  await answer(view, clearedScope, scopeAnswer(clearedScope, {
    status: "ready", snapshot_id: "snap-restored", files: FILES, file_count: 2,
  }));

  // Enter flushes query immediately without waiting for debounce.
  await setInputValue("a.ts");
  await view.act(() => {
    filterInput().dispatchEvent(Object.assign(new window.Event("keydown", { bubbles: true, cancelable: true }), { key: "Enter" }));
  });
  await settle(view);
  assert.equal(sentOf("review_scope").at(-1).payload.query, "a.ts");
  await view.unmount();
});
