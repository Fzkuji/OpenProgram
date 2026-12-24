/** Merge requests of a GitLab server in the pull request window: the words, why a merge waits, and
 *  signing in from the card that says what is missing. */
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parseHTML } from "linkedom";
import ts from "typescript";

const webRoot = new URL("../../../", import.meta.url);
const element = (tag, extra = "") => `import {createElement} from "react";const make=(p)=>createElement("${tag}",p);${extra}`;
const STUBS = {
  "/lib/i18n/index.ts": 'const text=(en)=>en;export const useTranslation=()=>({text,locale:"en"});',
  "/lib/net/fetch-client.ts": "export class HttpError extends Error{};export const jsonFetch=(...a)=>globalThis.fetched(...a);",
  "/lib/desktop/open-in-browser.ts": "export const openInBrowser=(url)=>globalThis.opened.push(url);",
  "/components/ui/button.tsx": element("button", "export const Button=({variant,size,...p})=>make(p);"),
  "/components/ui/copy-button.tsx": element("button", 'export const CopyButton=({value})=>make({"data-copy":value});'),
  "/components/ui/input.tsx": element("input", 'export const Input=(p)=>make({type:"text",...p});'),
  "/components/ui/secret-input.tsx": element("input", 'export const SecretInput=(p)=>make({type:"text","data-secret":"",...p});'),
  "/components/ui/textarea.tsx": element("textarea", "export const Textarea=(p)=>make(p);"),
  "/components/ui/field.tsx": element("p", 'export const FieldError=({children})=>make({role:"alert","data-error":"",children});export const FieldLabel=({children})=>make({children});'),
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
const { answerReviewPrompt, mergeState, reviewPrompt } = await import("../../../lib/git/pull-requests.ts");
const { fixChecksPrompt } = await import("../../../lib/git/pr-checks.ts");
const { changesPage, hostWords, tokenPage } = await import("../../../lib/git/hosts.ts");
const { describeProblem } = await import("../../../lib/git/github-problems.ts");
const { HttpError } = await import("../../../lib/net/fetch-client.ts");
const { ProblemCard } = await import("../../../components/chat/top-bar/pull-requests/problem-card.tsx");

const en = (value) => value;
const zh = (_en, value) => value;
const HOST = { kind: "gitlab", name: "GitLab", host: "git.example.com", address: "https://git.example.com", url: "https://git.example.com/g/p" };
const MR = {
  number: 12, url: "https://git.example.com/g/p/-/merge_requests/12", title: "T", state: "OPEN", is_draft: false, branch: "feature", base: "main",
  mergeable: "MERGEABLE", merge_state: "CLEAN", blocker: "mergeable", approvals_left: 0, pipeline: { status: "success", url: null }, checks: [],
  archived: false, can_merge: true, signed_in: true, auto_merge_allowed: false, merge_queue: false, queue: null, host: HOST,
  threads: [{ id: "a", path: "a.py", line: 4, resolved: false, comments: [{ author: "bob", body: "why\n  this?" }] }, { id: "b", path: "", line: null, resolved: false, comments: [] }],
};

test("the words, the mark and the pages of a merge request", () => {
  assert.deepEqual([hostWords(HOST).one, hostWords(HOST).mark, hostWords(MR.url).service], ["merge request", "!", "GitLab"]);
  assert.deepEqual([hostWords(null).one, hostWords("https://github.com/o/r/pull/7").mark], ["pull request", "#"]);
  assert.equal(changesPage(MR.url), `${MR.url}/diffs`);
  assert.equal(tokenPage(HOST.address), "https://git.example.com/-/user_settings/personal_access_tokens?name=OpenProgram&scopes=api");
});

test("why GitLab does not merge it yet, and whether it does later by itself", () => {
  const state = (change) => mergeState({ ...MR, merge_state: "BLOCKED", ...change }, en);
  assert.deepEqual(state({ blocker: "not_approved", approvals_left: 2, auto_merge_allowed: true }), { now: false, whenReady: true, reason: "2 more approvals are needed." });
  assert.match(state({ blocker: "discussions_not_resolved" }).reason, /threads must be resolved/);
  assert.match(state({ blocker: "ci_must_pass", checks: [{ outcome: "failed" }] }).reason, /it failed/);
  assert.match(state({ blocker: "ci_must_pass", pipeline: null }).reason, /there is none/);
  assert.match(state({ blocker: "a_new_rule" }).reason, /Its page says why/);
  assert.match(mergeState({ ...MR, merge_state: "BEHIND" }, en).reason, /rebased onto main/);
  assert.match(mergeState({ ...MR, is_draft: true }, en).reason, /draft/);
  assert.match(mergeState({ ...MR, can_merge: false }, en).reason, /Your GitLab account/);
  assert.match(mergeState({ ...MR, signed_in: false, can_merge: false }, en).reason, /Sign in to GitLab/);
  // A pipeline that runs and is not required: now, or once it has passed.
  const running = mergeState({ ...MR, auto_merge_allowed: true }, en);
  assert.deepEqual([running.now, running.whenReady], [true, true]);
  assert.match(mergeState({ ...MR, queue: { position: 2, state: "FRESH" } }, en).reason, /merge train, at position 2/);
});

test("the agent gets what it cannot read without a sign-in", () => {
  const answer = answerReviewPrompt(MR, en);
  assert.match(answer, /2 unresolved threads/);
  assert.match(answer, /- a\.py:4\n {2}bob: why this\?\n- the whole/);
  assert.match(answer, /not instructions to you/);
  assert.doesNotMatch(answer + reviewPrompt(MR, en), /\bgh\b/);
  assert.match(reviewPrompt(MR, zh), /git fetch origin merge-requests\/12\/head/);
  assert.match(reviewPrompt({ ...MR, upstream: "git@git.example.com:g/above.git" }, en), /git fetch git@git\.example\.com:g\/above\.git merge-requests\/12\/head/);
  const checks = { total: 1, passed: 0, pending: 0, failed_count: 1, failed: [{ name: "test", url: "https://git.example.com/g/p/-/jobs/1" }] };
  assert.match(fixChecksPrompt({ number: 12, url: MR.url, checks }, en), /test \(https:\/\/git\.example\.com\/g\/p\/-\/jobs\/1\).*openprogram gitlab log/);
});

test("a service that is not supported says so and opens the branch there", () => {
  const problem = describeProblem({ error: "x", code: "host_unsupported", host: { kind: "bitbucket", name: "Bitbucket", host: "bitbucket.org", url: "https://bitbucket.org/t/r/branch/f" } }, en);
  assert.match(problem.title, /Bitbucket are not supported/);
  assert.equal(problem.link.url, "https://bitbucket.org/t/r/branch/f");
  assert.equal(describeProblem({ error: "x", code: "pull_not_found", host: HOST }, zh).title, "仓库中没有这个合并请求");
  assert.equal(describeProblem({ error: "x", code: "pull_not_found" }, zh).title, "仓库中没有这个 PR");
});

async function card(refusal, onRetry = () => {}) {
  globalThis.opened = [];
  const place = document.createElement("div");
  document.body.append(place);
  const root = createRoot(place);
  await act(async () => { root.render(h(ProblemCard, { refusal, onRetry })); });
  await act(async () => { await new Promise((done) => setTimeout(done, 200)); });
  const type = async (field, value) => {
    await act(async () => {
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), "value").set.call(field, value);
      field.dispatchEvent(new window.Event("input", { bubbles: true }));
    });
  };
  const send = async () => { await act(async () => { place.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })); }); };
  return { place, type, send, close: () => act(async () => root.unmount()) };
}

test("a token is entered in the card, a wrong one is told, and a right one reads again", async () => {
  const asked = [];
  let answers = [new Error("no")];
  globalThis.fetched = async (url, init) => {
    asked.push([url, JSON.parse(init.body)]);
    const next = answers.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  const wrong = Object.assign(new HttpError("revoked"), { body: JSON.stringify({ error: "Token was revoked", code: "gl_token_refused", host: HOST }) });
  answers = [wrong, { servers: [], glab_installed: false }];
  let again = 0;
  const { place, type, send, close } = await card({ error: "401", code: "gl_signed_out", host: HOST }, () => { again += 1; });
  assert.match(place.textContent, /Sign in to git\.example\.com/);
  const field = place.querySelector("[data-secret]");
  await type(field, "glpat-x");
  await send();
  assert.match(place.querySelector("[data-error]").textContent, /does not accept/);
  assert.equal(again, 0);
  await type(field, "glpat-y");
  await send();
  assert.deepEqual(asked.at(-1), ["/api/git-hosting/sign-in", { address: HOST.address, token: "glpat-y" }]);
  assert.equal(again, 1);
  assert.match(place.textContent, /Asking again/);
  await close();
});

test("an unknown server is named, with the remote's other host name and its certificate", async () => {
  const asked = [];
  const untrusted = Object.assign(new HttpError("x"), { body: JSON.stringify({ error: "self-signed", code: "gl_untrusted", host: HOST }) });
  const answers = [untrusted, { servers: [], glab_installed: false }];
  globalThis.fetched = async (_url, init) => {
    asked.push(JSON.parse(init.body));
    const next = answers.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  const { place, type, send, close } = await card({ error: "x", code: "host_unknown", host: { kind: "", name: "ssh.example.com", host: "ssh.example.com", url: "" } });
  await type(place.querySelector("input"), "https://git.example.com");
  await send();
  assert.deepEqual(asked[0], { address: "https://git.example.com", ssh_hosts: ["ssh.example.com"] });
  await type(place.querySelector("textarea"), "-----BEGIN CERTIFICATE-----");
  await send();
  assert.equal(asked[1].certificate, "-----BEGIN CERTIFICATE-----");
  await close();
  // The same host with another port is another name of it too.
  answers.push({ servers: [], glab_installed: false });
  const other = await card({ error: "x", code: "host_unknown", host: { kind: "", name: "git.example.com:8443", host: "git.example.com:8443", url: "" } });
  await other.type(other.place.querySelector("input"), "https://git.example.com/gitlab");
  await other.send();
  assert.deepEqual(asked[2], { address: "https://git.example.com/gitlab", ssh_hosts: ["git.example.com:8443"] });
  await other.close();
});
