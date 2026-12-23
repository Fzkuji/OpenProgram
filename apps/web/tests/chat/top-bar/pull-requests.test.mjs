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
};
registerHooks({
  resolve(specifier, context, next) {
    const base = specifier.startsWith("@/") ? new URL(specifier.slice(2), webRoot).href
      : specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier) ? new URL(specifier, context.parentURL).href : null;
    if (base) for (const suffix of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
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
const { answerReviewPrompt, mergeState, sortChecks, summarizeChecks } = await import("../../../lib/git/pull-requests.ts");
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
  can_merge: true, merge_methods: ["squash"], merge_method: "squash", auto_merge_allowed: true, auto_merge: false,
};
const REPAIR = { on: false, status: "off", attempts: 0, max_attempts: 3, session_id: null };

test("the merge offer follows GitHub's merge state", () => {
  const state = (change) => mergeState({ ...PULL, ...change }, en);
  assert.deepEqual(state({}), { now: true, whenReady: false, reason: null });
  assert.equal(state({ merge_state: "UNSTABLE" }).now, true);
  assert.deepEqual([state({ merge_state: "BLOCKED" }).now, state({ merge_state: "BLOCKED" }).whenReady], [false, true]);
  assert.equal(state({ merge_state: "BLOCKED", auto_merge_allowed: false }).whenReady, false);
  for (const change of [{ is_draft: true }, { mergeable: "CONFLICTING" }, { can_merge: false }, { state: "MERGED" }, { state: "CLOSED" }]) {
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
    if (action === "git_pull_requests") return { ok: true, pulls: [{ ...PULL, updated_at: null, checks: summarizeChecks(PULL.checks) }] };
    if (action === "git_pull_request") return { ok: true, pull, repair: REPAIR };
    if (action === "git_pull_request_thread") return { ok: true, resolved: true };
    if (action === "git_pull_request_repair") return { ok: true, repair: { ...REPAIR, on: payload.on, status: "active", session_id: "s1" } };
    if (action === "git_pull_request_merge") { pull = { ...PULL, state: "MERGED" }; return { ok: true, state: "MERGED" }; }
    return { ok: false, error: "refused by gh" };
  };
  const host = document.createElement("div"); document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(h(PullRequestsDialog, {
    path: "/repo", branch: "feature", sessionId: "s1", onDraft: (p) => drafts.push(p), onChanged: () => { merged += 1; }, onClose() {},
  })));
  const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));
  const click = (el) => act(async () => { el.dispatchEvent(new Event("click", { bubbles: true })); });
  assert.match(host.textContent, /this branch/);
  await click(button("Title"));
  assert.deepEqual(calls.at(-1), ["git_pull_request", { path: "/repo", number: 7 }]);
  assert.match(host.textContent, /why\?/);

  await click(host.querySelector('[role="switch"]'));
  assert.deepEqual(calls.at(-1), ["git_pull_request_repair", { path: "/repo", number: 7, on: true, session_id: "s1" }]);
  assert.match(host.textContent, /On in this conversation/);

  await click(button("Resolve"));
  assert.deepEqual(calls.find(([action]) => action === "git_pull_request_thread")[1], { path: "/repo", number: 7, thread: "T1", resolved: true });
  await click(button("Fix with the agent"));
  assert.match(drafts[0], /failing CI checks: a/);

  await click(button("Merge into main"));
  assert.deepEqual(calls.find(([action]) => action === "git_pull_request_merge")[1], { path: "/repo", number: 7, method: "squash", head: HEAD });
  assert.equal(merged, 1);
  assert.match(host.textContent, /Merged\./);
  assert.equal(button("Merge into main"), undefined);
  await act(async () => root.unmount()); host.remove();
});
