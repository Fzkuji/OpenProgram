import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parseHTML } from "linkedom";
import ts from "typescript";

const webRoot = new URL("../../../", import.meta.url);
const STUBS = {
  "/lib/i18n/index.ts": 'const text=(en)=>en;export const useTranslation=()=>({text,locale:"en"});',
  "/components/solar-icons/index.ts": "export const SolarIcon=()=>null;",
  "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge=()=>({openExternal:(u)=>globalThis.opened.push(u)});",
  "/lib/net/ws/ws-request.ts": "export const wsRequest=(...args)=>globalThis.answer(...args);",
  "/components/ui/dialog.tsx": "const P=({children})=>children;export const Dialog=P,DialogContent=P,DialogDescription=P,DialogHeader=P,DialogTitle=P;",
  "/components/ui/spinner.tsx": "export const Turning=({children})=>children;",
  "/components/ui/disclosure-motion.tsx": "export const MotionDrawer=({open,children})=>open?children:null;",
  "/components/ui/select.tsx": "export const SimpleSelect=()=>null;",
  "/components/ui/badge.tsx": 'import {createElement} from "react";export const Badge=({children})=>createElement("em",null,children);',
  "/components/ui/button.tsx": 'import {createElement} from "react";export const Button=({variant,size,...p})=>createElement("button",p);',
  "/components/ui/textarea.tsx": 'import {createElement} from "react";export const Textarea=(p)=>createElement("textarea",p);',
  "/components/ui/switch.tsx": 'import {createElement} from "react";export const Switch=({checked,onCheckedChange,...p})=>createElement("button",{...p,role:"switch","aria-checked":String(checked),onClick:()=>onCheckedChange(!checked)});',
  "/components/ui/menu/menu-styles.ts": 'export const itemCls=()=>"row";',
  "/components/ui/input.tsx": 'import {createElement} from "react";export const Input=(p)=>createElement("input",{type:"text",...p});',
  "/components/ui/label.tsx": 'import {createElement} from "react";export const Label=({className,...p})=>createElement("label",p);',
  "/components/ui/copy-button.tsx": 'import {createElement} from "react";export const CopyButton=({value})=>createElement("button",{"data-copy":value});',
  "/components/ui/search-input.tsx": 'import {createElement} from "react";export const SearchInput=({value,onChange,onKeyDown})=>createElement("input",{type:"text","data-search":"",value,onKeyDown,onChange:(e)=>onChange(e.target.value)});',
  "/components/ui/tabs.tsx": 'import {createElement,createContext,useContext} from "react";const C=createContext();export const Tabs=({onValueChange,children})=>createElement(C.Provider,{value:onValueChange},children);export const TabsList=({children})=>children;export const TabsTrigger=({value,children})=>{const set=useContext(C);return createElement("button",{"data-tab":value,onClick:()=>set(value)},children)};',
  "/components/files/open-in-editor.tsx": 'import {createElement} from "react";export const OpenInEditorButton=({path,line})=>createElement("button",{"data-editor":`${path}:${line??""}`});',
  "/lib/format-utils/toast.ts": "export const showToast=(...a)=>(globalThis.toasts??=[]).push(a);",
  "/components/ui/confirm-dialog.tsx": "export const confirmAction=async(question)=>{(globalThis.questions??=[]).push(question);return globalThis.confirms??true;};",
  "/lib/format-utils/markdown.tsx": 'import {createElement} from "react";export const Markdown=({source,remoteImages})=>createElement("article",{"data-remote":String(remoteImages)},source);',
  "/components/files/preview/markdown-preview.module.css": "export default {};",
  "/components/center-tabs/review/review-diff.tsx": 'import {createElement as h} from "react";export const ReviewDiff=({diff,comments,onComment})=>h("pre",{"data-comments":comments.length},diff,onComment?h("button",{onClick:()=>onComment({kind:"del",text:"-x",oldNo:"3",newNo:""}," why? ")},"comment on a line"):null);',
  "/lib/tabs/navigation/open-session.ts": "export const openSession=(id)=>(globalThis.sessions??=[]).push(id);",
};
registerHooks({
  resolve(specifier, context, next) {
    const base = specifier.startsWith("@/") ? new URL(specifier.slice(2), webRoot).href
      : specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier) ? new URL(specifier, context.parentURL).href : null;
    if (base) for (const suffix of ["", ".ts", ".tsx", "/index.ts", "/index.tsx"]) {
      if (!suffix && !base.endsWith(".css")) continue;
      if (existsSync(fileURLToPath(base + suffix))) return { url: base + suffix, shortCircuit: true };
    }
    return next(specifier, context);
  },
  load(url, context, next) {
    const stub = Object.keys(STUBS).find((end) => url.endsWith(end));
    if (stub) return { format: "module", source: STUBS[stub], shortCircuit: true };
    if (url.endsWith(".tsx")) {
      return { format: "module", shortCircuit: true, source: ts.transpileModule(readFileSync(fileURLToPath(url), "utf8"), { compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText };
    }
    return next(url, context);
  },
});

const { window } = parseHTML("<html><body></body></html>");
globalThis.window = window; globalThis.document = window.document;
document.oninput = null; // React then hears input events
globalThis.Event = window.Event; globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { createElement: h, act } = await import("react");
const { createRoot } = await import("react-dom/client");
const { answerReviewPrompt, mergeState, repairNote, sortChecks, summarizeChecks } = await import("../../../lib/git/pull-requests.ts");
const { describeProblem } = await import("../../../lib/git/github-problems.ts");
const { reviewsToSend } = await import("../../../lib/git/pull-requests.ts");
const { PullRequestsDialog } = await import("../../../components/chat/top-bar/pull-requests/pull-requests-dialog.tsx");

const en = (value) => value;
const HEAD = "a".repeat(40);
const PULL = {
  number: 7, url: "https://github.com/o/r/pull/7", title: "Title", body: "Body", state: "OPEN", is_draft: false,
  author: "ann", branch: "feature", base: "main", head: HEAD, fork: false, mergeable: "MERGEABLE", merge_state: "CLEAN",
  review_decision: null, additions: 1, deletions: 2, files: 1,
  checks: [
    { name: "b", url: null, conclusion: "SUCCESS", outcome: "passed" },
    { name: "a", url: "u", conclusion: "FAILURE", outcome: "failed" },
  ],
  comments: [], threads_left_out: 0,
  threads: [{ id: "T1", path: "a.py", line: 4, resolved: false, outdated: false, can_reply: true, can_resolve: true, diff: "", comments: [{ author: "bob", body: "why?", at: null, url: "c" }] }],
  threads_limit: 1000, own: true, can_edit: true, can_update_branch: false, archived: false,
  can_merge: true, merge_methods: ["squash"], merge_method: "squash", auto_merge_allowed: true, auto_merge: false,
  merge_queue: false, queue: null, can_close: true, can_reopen: true, body_source: "Body<!-- bot -->",
};
const REPAIR = {
  on: false, status: "off", attempts: 0, max_attempts: 3, session_id: null, session_title: null, ended: null,
  checked_at: null, waiting: null, problem: null,
};
const DRAFT = {
  branch: "feature", has_remote: true, base: "main", bases: ["main", "next"], title: "Add b", body: "- Add b",
  commits: 2, commits_more: false, uncommitted: 1, existing: null, problem: null,
};

/** The window with a worker that answers through `answer`. */
async function open(answer, props = {}) {
  const calls = []; const drafts = []; const seen = { changed: 0, closed: 0 };
  globalThis.opened = []; globalThis.toasts = []; globalThis.sessions = [];
  globalThis.answer = async (action, payload) => { calls.push([action, payload]); return answer(action, payload); };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(h(PullRequestsDialog, {
    path: "/repo", root: "/repo", branch: "feature", sessionId: "s1", onDraft: (p) => drafts.push(p),
    onChanged: () => { seen.changed += 1; }, onClose: () => { seen.closed += 1; }, ...props,
  })));
  await act(async () => {});
  const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));
  const click = (el) => act(async () => { el.dispatchEvent(new Event("click", { bubbles: true })); });
  const type = (el, value) => act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value").set.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
  return { host, calls, drafts, seen, button, click, type, close: async () => { await act(async () => root.unmount()); host.remove(); } };
}
const one = (pull, repair = REPAIR) => (action) => (action === "git_pull_request" ? { ok: true, pull, repair } : { ok: false, error: "refused by gh" });

test("the merge offer follows GitHub's merge state", () => {
  const state = (change) => mergeState({ ...PULL, ...change }, en);
  assert.deepEqual(state({}), { now: true, whenReady: false, reason: null });
  assert.equal(state({ merge_state: "UNSTABLE" }).now, true);
  assert.deepEqual([state({ merge_state: "BLOCKED" }).now, state({ merge_state: "BLOCKED" }).whenReady], [false, true]);
  assert.equal(state({ merge_state: "BLOCKED", auto_merge_allowed: false }).whenReady, false);
  assert.deepEqual([state({ merge_state: "BEHIND" }).now, state({ merge_state: "BEHIND" }).whenReady], [false, true]);
  assert.equal(state({ merge_state: "BEHIND", merge_queue: true }).now, true, "the queue updates the branch itself");
  assert.match(state({ merge_state: "BLOCKED", review_decision: "REVIEW_REQUIRED", checks: [
    { ...PULL.checks[1], required: true }, { ...PULL.checks[0], required: true }] }).reason, /approving review is missing; required checks failed: a\./);
  assert.match(state({ queue: { position: 2, state: "QUEUED" } }).reason, /position 2/);
  for (const change of [{ is_draft: true }, { mergeable: "CONFLICTING" }, { can_merge: false }, { archived: true }, { queue: { position: null, state: "UNMERGEABLE" } }, { state: "MERGED" }, { state: "CLOSED" }]) {
    const { now, whenReady, reason } = state(change);
    assert.ok(!now && !whenReady && reason, JSON.stringify(change));
  }
});

test("checks are counted and sorted with the failed ones first", () => {
  assert.equal(summarizeChecks([]), null);
  assert.deepEqual(summarizeChecks(PULL.checks), { total: 2, passed: 1, pending: 0, failed_count: 1, failed: [{ name: "a", url: "u" }] });
  assert.deepEqual(sortChecks(PULL.checks).map((row) => row.name), ["a", "b"]);
});

test("the review instruction names places, not what others wrote", () => {
  const prompt = answerReviewPrompt(PULL, en);
  assert.match(prompt, /a\.py:4/);
  assert.doesNotMatch(prompt, /why\?/);
});

test("the window lists, opens, answers, resolves, repairs and merges", async () => {
  const calls = []; const drafts = []; let merged = 0; let pull = PULL;
  globalThis.opened = [];
  globalThis.answer = async (action, payload) => {
    calls.push([action, payload]);
    if (action === "git_pull_requests") return { ok: true, repository: "o/r", total: 1, after: null, pulls: [{ ...PULL, updated_at: null, checks: summarizeChecks(PULL.checks) }] };
    if (action === "git_pull_request") return { ok: true, pull, repair: REPAIR };
    if (action === "git_pull_request_thread") return { ok: true, resolved: true };
    if (action === "git_pull_request_repair") return { ok: true, repair: { ...REPAIR, on: payload.on, status: "active", session_id: "s1" } };
    if (action === "git_pull_request_merge") { pull = { ...PULL, state: "MERGED" }; return { ok: true, state: "MERGED" }; }
    return { ok: false, error: "refused by gh" };
  };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(h(PullRequestsDialog, {
    path: "/repo", root: "/repo", branch: "feature", sessionId: "s1", onDraft: (p) => drafts.push(p), onChanged: () => { merged += 1; }, onClose() {},
  })));
  const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));
  const click = (el) => act(async () => { el.dispatchEvent(new Event("click", { bubbles: true })); });
  assert.match(host.textContent, /this branch/);
  await click(button("Title"));
  assert.deepEqual(calls.at(-1), ["git_pull_request", { path: "/repo", number: 7, threads: 100 }]);
  assert.match(host.textContent, /why\?/);

  await click(host.querySelector('[role="switch"]'));
  assert.deepEqual(calls.at(-1), ["git_pull_request_repair", { path: "/repo", number: 7, on: true, session_id: "s1" }]);
  assert.match(host.textContent, /On in this conversation/);

  await click(button("Resolve"));
  assert.deepEqual(calls.find(([action]) => action === "git_pull_request_thread")[1], { path: "/repo", number: 7, thread: "T1", resolved: true });
  await click(button("Fix with the agent"));
  assert.match(drafts[0], /failing CI checks: a/);

  assert.equal(merged, 1, "the git menu shows the repair");
  assert.equal(host.querySelector("[data-editor]").dataset.editor, "/repo/a.py:4", "the branch is checked out here");
  await click(button("Merge into main"));
  assert.deepEqual(calls.find(([action]) => action === "git_pull_request_merge")[1], { path: "/repo", number: 7, method: "squash", head: HEAD });
  assert.equal(merged, 2);
  assert.match(host.textContent, /Merged\./);
  assert.equal(button("Merge into main"), undefined);
  await act(async () => root.unmount()); host.remove();
});

test("a pull request of another fork is not the folder's, though its branch has the same name", async () => {
  const pulls = [true, false].map((in_origin, at) => ({ ...PULL, number: at + 1, title: `T${at + 1}`, in_origin, updated_at: null, checks: null }));
  const w = await open(() => ({ ok: true, repository: "o/r", total: 2, after: null, pulls }));
  assert.match(w.button("T1").textContent, /this branch/);
  assert.doesNotMatch(w.button("T2").textContent, /this branch/);
});

test("the list filters, searches, goes on and opens a number", async () => {
  const row = (number) => ({ ...PULL, number, title: `T${number}`, branch: `b${number}`, updated_at: null, checks: null });
  const page = (which, after) => (which !== "all" ? { pulls: [], total: 0, after: null }
    : after ? { pulls: [row(2), row(3)], total: 3, after: null } : { pulls: [row(1), { ...row(2), repair: { ...REPAIR, on: true } }], total: 3, after: "p2" });
  const w = await open((action, payload) => (action === "git_pull_requests"
    ? { ok: true, repository: "o/r", ...page(payload.which, payload.after) } : { ok: true, pull: { ...PULL, number: payload.number }, repair: REPAIR }));
  const lists = () => w.calls.filter(([action]) => action === "git_pull_requests").map(([, payload]) => payload);
  assert.match(w.host.textContent, /2 of 3/);
  assert.match(w.host.textContent, /automatic repair/);
  await w.click(w.button("Show more"));
  assert.equal(lists().at(-1).after, "p2");
  assert.deepEqual([...w.host.textContent.matchAll(/T(\d)/g)].map((m) => m[1]), ["1", "2", "3"], "a row that moved is there once");
  assert.equal(w.button("Show more"), undefined);
  await w.click(w.host.querySelector('[data-tab="review"]'));
  assert.equal(lists().at(-1).which, "review");
  assert.match(w.host.textContent, /No pull request waits for your review/);
  await w.type(w.host.querySelector("[data-search]"), "#42");
  await w.click(w.button("Open #42"));
  assert.equal(w.calls.at(-1)[1].number, 42);
  await act(async () => new Promise((resolve) => setTimeout(resolve, 450)));
  await w.close();
});

test("every state of gh says what to do, and reading again goes on", async () => {
  for (const code of ["gh_missing", "gh_signed_out", "git_signed_out", "gh_sso", "gh_offline", "gh_rate_limited", "gh_no_default",
    "gh_no_repository", "gh_forbidden", "pull_not_found", "head_moved", "conflicts", "behind", "rules_unmet", "auto_merge_off", "push_rejected", "push_protected",
    "git_timeout", "dubious_ownership", "folder_missing", "not_a_repository", "no_branch", "no_remote", "no_commits", "conversation_missing", "pull_not_open", "text_moved"]) {
    const both = describeProblem({ error: "raw", code }, (en, zh) => `${en}|${zh}`);
    assert.match(both.title, /^[^|]+\|[^|]+$/, code);
    assert.equal(both.said, "raw");
  }
  assert.deepEqual(describeProblem({ error: "raw" }, en), { title: "raw", said: undefined });
  assert.equal(describeProblem({ error: "raw", code: "dubious_ownership", command: "git config x" }, en).command, "git config x");
  let signedIn = false;
  const w = await open(() => (signedIn ? { ok: true, repository: "o/r", total: 0, after: null, pulls: [] }
    : { ok: false, code: "gh_signed_out", error: "run: gh auth login" }));
  assert.match(w.host.querySelector('[role="alert"]').textContent, /not signed in/);
  assert.equal(w.host.querySelector("[data-copy]").dataset.copy, "gh auth login");
  signedIn = true;
  await w.click(w.button("Try again"));
  assert.equal(w.host.querySelector('[role="alert"]'), null);
  assert.match(w.host.textContent, /No open pull requests/);
  await w.close();
});

test("a new pull request starts from the branch, keeps what was typed and is created with it", async () => {
  let refuse = true;
  const answer = (action, payload) => {
    if (action === "git_pull_request_prepare") return { ok: true, draft: { ...DRAFT, base: payload.base ?? "main", body: `- for ${payload.base ?? "main"}` } };
    if (action === "git_create_pr") return refuse ? { path: "/repo", ok: false, code: "push_rejected", error: "rejected" } : { path: "/repo", ok: true, url: "https://github.com/o/r/pull/9", number: 9 };
    return { ok: true, pull: { ...PULL, number: 9 }, repair: REPAIR };
  };
  let w = await open(answer, { start: "new" });
  const fields = () => [w.host.querySelector("input"), w.host.querySelector("textarea")];
  assert.equal(fields()[0].value, "Add b");
  assert.match(w.host.textContent, /1 uncommitted file is not part of it/);
  await w.click(w.button("Commit with the agent"));
  assert.match(w.drafts[0], /branch feature/);
  await w.type(fields()[0], "Better title");
  await w.close();

  w = await open(answer, { start: "new" });
  assert.equal(fields()[0].value, "Better title", "closing the window keeps the form");
  await w.click(w.host.querySelector('[role="switch"]'));
  const submit = () => act(async () => { w.host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
  await submit();
  assert.match(w.host.querySelector('[role="alert"]').textContent, /has commits that are not here/);
  assert.equal(fields()[0].value, "Better title", "a refusal keeps the form");
  refuse = false;
  await submit();
  assert.deepEqual(w.calls.find(([action]) => action === "git_create_pr")[1], { path: "/repo", title: "Better title", body: "- for main", base: "main", draft: true });
  assert.equal(w.calls.at(-1)[1].number, 9, "the new pull request opens");
  assert.equal(w.seen.changed, 1);
  await w.close();
  w = await open(answer, { start: "new" });
  assert.equal(fields()[0].value, "Add b", "a created one is not kept");
  await w.close();
});

test("the unsent form of one machine is not that of the same folder on another", async () => {
  const answer = () => ({ ok: true, draft: DRAFT });
  const titleOn = async (machineId, typed) => {
    const w = await open(answer, { start: "new", machineId });
    const shown = w.host.querySelector("input").value;
    if (typed) await w.type(w.host.querySelector("input"), typed);
    await w.close();
    return shown;
  };
  await titleOn("m1", "For the first machine");
  assert.equal(await titleOn("m2"), "Add b");
  assert.equal(await titleOn(undefined), "Add b");
  assert.equal(await titleOn("m1"), "For the first machine");
});

test("a new pull request says why there can be none", async () => {
  for (const [change, says] of [
    [{ branch: null, base: null, bases: [] }, /Check out a branch/], [{ has_remote: false, base: null, bases: [] }, /no origin remote/],
    [{ base: null, bases: [] }, /no other branch/], [{ commits: 0 }, /no commits that main/],
    [{ existing: { number: 4, url: "u" } }, /already has an open pull request, #4/],
    [{ problem: { error: "x", code: "gh_missing" } }, /is not installed/],
  ]) {
    const w = await open(() => ({ ok: true, draft: { ...DRAFT, ...change } }), { start: "new" });
    assert.match(w.host.textContent, says);
    assert.equal(w.host.querySelector("textarea"), null, String(says));
    await w.close();
  }
});

test("a draft is marked ready, an old branch updated, and a moved commit read again", async () => {
  let pull = { ...PULL, is_draft: true, can_update_branch: true };
  const w = await open((action) => {
    if (action === "git_pull_request") return { ok: true, pull, repair: REPAIR };
    if (action === "git_pull_request_ready") { pull = { ...pull, is_draft: false }; return { ok: true, is_draft: false }; }
    if (action === "git_pull_request_merge") return { ok: false, code: "head_moved", error: "Head branch was modified" };
    return { ok: true };
  }, { start: 7 });
  assert.equal(w.button("Merge into main"), undefined);
  await w.click(w.button("Mark ready for review"));
  assert.deepEqual(w.calls.find(([action]) => action === "git_pull_request_ready")[1], { path: "/repo", number: 7, draft: false });
  assert.ok(w.button("Convert to draft"));
  await w.click(w.button("Update branch"));
  assert.deepEqual(w.calls.find(([action]) => action === "git_pull_request_update")[1], { path: "/repo", number: 7, head: HEAD });
  const before = w.calls.length;
  await w.click(w.button("Merge into main"));
  assert.match(w.host.querySelector('[role="alert"]').textContent, /There is a new commit/);
  assert.equal(w.calls.slice(before).filter(([action]) => action === "git_pull_request").length, 1);
  await w.close();
});

test("a merge queue is entered without a method and left again", async () => {
  let pull = { ...PULL, merge_queue: true, merge_methods: ["squash", "merge"] };
  const w = await open((action, payload) => {
    if (action === "git_pull_request_merge") { pull = { ...pull, queue: payload.cancel ? null : { position: 1, state: "QUEUED" } }; return { ok: true, state: "OPEN" }; }
    return { ok: true, pull, repair: REPAIR };
  }, { start: 7 });
  const merges = () => w.calls.filter(([action]) => action === "git_pull_request_merge").map(([, payload]) => payload);
  await w.click(w.button("Add to the merge queue"));
  assert.deepEqual([merges()[0].queue, merges()[0].when_ready], [true, undefined]);
  assert.match(w.host.textContent, /at position 1/);
  await w.click(w.button("Leave the merge queue"));
  assert.deepEqual([merges()[1].queue, merges()[1].cancel], [true, true]);
  assert.ok(w.button("Add to the merge queue"));
  await w.close();
});

test("someone else's pull request can be approved or asked to change, at the commit shown", async () => {
  const w = await open((action) => (action === "git_pull_request_review" ? { ok: true, review: "X" } : { ok: true, pull: { ...PULL, own: false }, repair: REPAIR }), { start: 7 });
  const reviews = () => w.calls.filter(([action]) => action === "git_pull_request_review").map(([, payload]) => payload);
  assert.equal(w.button("Request changes").disabled, true, "it needs a text");
  await w.type(w.host.querySelector('textarea[aria-label="Your review"]'), "rename it");
  await w.click(w.button("Request changes"));
  assert.deepEqual(reviews()[0], { path: "/repo", number: 7, verdict: "request_changes", head: HEAD, body: "rename it" });
  await w.click(w.button("Approve"));
  assert.deepEqual([reviews()[1].verdict, reviews()[1].body], ["approve", ""]);
  await w.click(w.button("Review with the agent"));
  assert.match(w.drafts[0], /Do not write anything on GitHub/);
  await w.close();
  const own = await open(one(PULL), { start: 7 });
  assert.equal(own.button("Approve"), undefined);
  await own.close();
});

test("earlier review comments are read on request", async () => {
  const w = await open(one({ ...PULL, threads_left_out: 60 }), { start: 7 });
  await w.click(w.button("Show earlier (60)"));
  assert.equal(w.calls.at(-1)[1].threads, 200);
  await w.close();
});

test("the repair says where it runs, what it waits for and why it ended", async () => {
  const note = (change) => repairNote({ ...REPAIR, on: true, status: "active", session_id: "s2", session_title: "Other", ...change }, "s1", en);
  assert.equal(note({ attempts: 1, checked_at: Date.now() / 1000 - 90 }), "On in “Other” · 1 of 3 attempts · checks read 1 min ago");
  assert.match(note({ session_id: "s1", waiting: "conversation" }), /this conversation.*waiting for the conversation/);
  assert.match(note({ on: false, ended: "conversation_deleted" }), /was deleted/);
  assert.match(note({ on: false, ended: "attempts", attempts: 3 }), /after 3 attempts/);
  assert.match(note({ on: false, ended: "folder_missing" }), /folder .* is gone/);
  const w = await open(one(PULL, { ...REPAIR, on: true, status: "active", session_id: "s2", session_title: "Other", problem: { error: "x", code: "gh_offline" } }), { start: 7, sessionId: null });
  assert.match(w.host.textContent, /could not be read: GitHub did not answer/);
  assert.notEqual(w.host.querySelector('[role="switch"]').disabled, true, "it can be switched off from anywhere");
  await w.click(w.button("Open conversation"));
  assert.deepEqual([globalThis.sessions, w.seen.closed], [["s2"], 1]);
  await w.close();
});

test("a merge asks first, and nothing happens when the answer is no", async () => {
  const w = await open(one(PULL), { start: 7 });
  globalThis.questions = []; globalThis.confirms = false;
  await w.click(w.button("Merge into main"));
  assert.match(globalThis.questions[0].title, /Merge #7 into main/);
  assert.equal(w.calls.some(([action]) => action === "git_pull_request_merge"), false);
  globalThis.confirms = true;
  await w.close();
});

test("a pull request is closed, and reopened from the same place", async () => {
  let pull = PULL;
  const w = await open((action, payload) => {
    if (action === "git_pull_request_state") { pull = { ...PULL, state: payload.open ? "OPEN" : "CLOSED" }; return { ok: true, state: pull.state }; }
    return { ok: true, pull, repair: REPAIR };
  }, { start: 7 });
  await w.click(w.button("Close pull request"));
  assert.match(w.host.textContent, /Closed\./);
  assert.equal(w.button("Merge into main"), undefined);
  await w.click(w.button("Reopen pull request"));
  assert.ok(w.button("Close pull request"));
  assert.deepEqual(w.calls.filter(([action]) => action === "git_pull_request_state").map(([, payload]) => payload.open), [false, true]);
  assert.equal(w.seen.changed, 2);
  await w.close();
});

test("title and text are changed from what is on GitHub, and a change there is said first", async () => {
  let pull = PULL; let refuse = true;
  const answer = (action, payload) => {
    if (action !== "git_pull_request_edit") return { ok: true, pull, repair: REPAIR };
    if (refuse) { refuse = false; pull = { ...PULL, title: "Theirs" }; return { ok: false, code: "text_moved", error: "x" }; }
    pull = { ...pull, title: payload.title, body: payload.body, body_source: payload.body };
    return { ok: true, changed: ["title"] };
  };
  let w = await open(answer, { start: 7 });
  await w.click(w.button("Edit"));
  const title = () => w.host.querySelector("form input");
  await w.type(title(), "Mine");
  await w.close();
  w = await open(answer, { start: 7 });
  assert.equal(title().value, "Mine", "an unsaved change is there again");
  const submit = () => act(async () => { w.host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
  await submit();
  assert.match(w.host.textContent, /changed on GitHub meanwhile/);
  assert.match(w.host.textContent, /Saving replaces them with yours/);
  assert.equal(title().value, "Mine");
  await submit();
  const edits = w.calls.filter(([action]) => action === "git_pull_request_edit").map(([, payload]) => payload);
  assert.deepEqual([edits[0].before.title, edits[1].before.title, edits[1].title], ["Title", "Theirs", "Mine"]);
  assert.equal(edits[0].body, PULL.body_source, "with what a bot looks for");
  assert.equal(title(), null, "the form is gone");
  await w.close();
});

test("the changes are read a page at a time, and a comment on a line goes with the review", async () => {
  const file = (path) => ({ path, old_path: null, op: "modify", added: 1, removed: 1, diff: "@@ -3 +3 @@\n-x\n+y" });
  const w = await open((action, payload) => {
    if (action === "git_pull_request_changes") return payload.page === 1 ? { ok: true, files: [file("a.py")], total: 2, next: 2, head: HEAD } : { ok: true, files: [{ ...file("logo.png"), diff: null }], total: 2, next: null, head: HEAD };
    if (action === "git_pull_request_review") return { ok: true, review: "X" };
    return { ok: true, pull: { ...PULL, own: false }, repair: REPAIR };
  }, { start: 7 });
  await act(async () => new Promise((resolve) => setTimeout(resolve, 20)));
  assert.equal(w.button("Send 1 comment"), undefined);
  await w.click(w.button("Show the changes"));
  await w.click(w.button("Show more"));
  assert.match(w.host.textContent, /GitHub gives no text diff for it/);
  await w.click(w.button("comment on a line"));
  assert.match(w.host.textContent, /a\.py:3/);
  await w.click(w.button("Send 1 comment"));
  assert.deepEqual(w.calls.find(([action]) => action === "git_pull_request_review")[1],
    { path: "/repo", number: 7, verdict: "comment", head: HEAD, body: "", lines: [{ path: "a.py", line: 3, side: "old", body: "why?" }] });
  assert.equal(w.button("Send 1 comment"), undefined, "sent ones are gone");
  await w.close();
});

test("on GitLab a review that was taken in part keeps what is left and says why, and an approval is taken back", async () => {
  const HOST = { kind: "gitlab", name: "GitLab", host: "git.example.com", address: "https://git.example.com", url: "" };
  const url = "https://git.example.com/g/p/-/merge_requests/7";
  const file = { path: "a.py", old_path: null, op: "modify", added: 1, removed: 1, diff: "@@ -3 +3 @@\n-x\n+y" };
  let pull = { ...PULL, own: false, url, host: HOST, blocker: "mergeable", merge_style: "ff", merge_methods: ["merge"], merge_method: "merge", additions: null, deletions: null };
  const w = await open((action, payload) => {
    if (action === "git_pull_request_changes") return { ok: true, files: [file], total: 1, next: null, head: HEAD };
    if (action === "git_pull_request_review" && payload.verdict === "unapprove") { pull = { ...pull, approved_by_you: false }; return { ok: true, review: "UNAPPROVED" }; }
    if (action === "git_pull_request_review") return { ok: true, review: "", sent: 1, problem: { error: "403", code: "gl_forbidden", host: HOST } };
    return { ok: true, pull, repair: REPAIR };
  }, { start: 7, host: HOST });
  await act(async () => new Promise((resolve) => setTimeout(resolve, 20)));
  assert.match(w.host.textContent, /Title !7/);
  assert.doesNotMatch(w.host.textContent, /null|GitHub/);
  await w.click(w.button("Show the changes"));
  await w.click(w.button("comment on a line"));
  await w.click(w.button("comment on a line"));
  await w.click(w.button("Send 2 comments"));
  assert.match(w.host.textContent, /Your GitLab account may not do this/);
  assert.ok(w.button("Send 1 comment"), "the one that was not taken is still here");
  await w.click(w.button("Remove"));
  pull = { ...pull, approved_by_you: true };
  await w.click(w.host.querySelector('[aria-label="Refresh"]'));
  await w.click(w.button("Revoke approval"));
  assert.equal(w.calls.filter(([action]) => action === "git_pull_request_review").at(-1)[1].verdict, "unapprove");
  assert.ok(w.button("Approve"));
  await w.close();
});

test("comments on an earlier commit go first, as a review of that commit", () => {
  const line = (id, head) => ({ id, path: "a", side: "new", line: 1, quote: "", body: "b", head });
  assert.deepEqual(reviewsToSend([line("1", "new"), line("2", "old")], "new").map((part) => [part.head, part.lines.map((row) => row.id)]), [["old", ["2"]], ["new", ["1"]]]);
  assert.deepEqual(reviewsToSend([], "new"), [{ head: "new", lines: [] }]);
});

test("closed pull requests are a filter, and a link in a text opens in the browser", async () => {
  const w = await open((action) => (action === "git_pull_requests"
    ? { ok: true, repository: "o/r", total: 1, after: null, pulls: [{ ...PULL, state: "MERGED", updated_at: null, checks: null }] } : { ok: true, pull: PULL, repair: REPAIR }));
  await w.click(w.host.querySelector('[data-tab="closed"]'));
  assert.equal(w.calls.at(-1)[1].which, "closed");
  assert.match(w.host.textContent, /merged/);
  await w.click(w.button("Title"));
  const article = w.host.querySelector("article");
  assert.equal(article.dataset.remote, "false", "no picture of another site is loaded");
  const link = document.createElement("a"); link.setAttribute("href", "https://example.com/x"); article.append(link);
  await w.click(link);
  assert.deepEqual(globalThis.opened, ["https://example.com/x"]);
  await w.close();
});

test("a form without gh is read again when the window comes back to the front", async () => {
  let problem = { error: "x", code: "gh_signed_out" };
  const w = await open(() => ({ ok: true, draft: { ...DRAFT, branch: "other", problem } }), { start: "new" });
  assert.match(w.host.textContent, /not signed in/);
  problem = null;
  await act(async () => window.dispatchEvent(new Event("focus")));
  assert.equal(w.host.querySelector("input").value, "Add b");
  const asked = w.calls.length;
  await act(async () => window.dispatchEvent(new Event("focus")));
  assert.equal(w.calls.length, asked, "a form being written is left alone");
  await w.close();
});

test("what was typed is there after the page is loaded again", async () => {
  const settle = () => new Promise((resolve) => setTimeout(resolve, 350));
  await settle(); // what the tests before this one still had to write
  const saved = new Map();
  globalThis.localStorage = { getItem: (key) => saved.get(key) ?? null, setItem: (key, value) => saved.set(key, value), removeItem: (key) => saved.delete(key) };
  const page = (name) => import(`../../../components/chat/top-bar/pull-requests/kept-text.ts?${name}`);
  const [first, other] = [await page("first"), await page("other")];
  first.keptDrafts.set("/repo", { title: "T", body: "B", base: "main", draft: false });
  other.keptEdits.set("u", { title: "E", body: "", before: { title: "", body: "" } });
  await settle();
  const again = await page("again");
  assert.deepEqual([again.keptDrafts.get("/repo").title, again.keptEdits.get("u").title], ["T", "E"], "two windows keep each other's");
  again.keptDrafts.forget("/repo"); again.keptEdits.forget("u");
  await settle();
  assert.equal(saved.size, 0);
  delete globalThis.localStorage;
});

test("what an action gave after the window was closed is said in a toast", async () => {
  let settle;
  const w = await open((action) => (action === "git_pull_request_merge" ? new Promise((resolve) => { settle = resolve; }) : { ok: true, pull: PULL, repair: REPAIR }), { start: 7 });
  await w.click(w.button("Merge into main"));
  await w.close();
  await act(async () => settle({ ok: false, code: "gh_offline", error: "x" }));
  assert.equal(globalThis.toasts[0][0], "GitHub did not answer");
});
