// Unit & DOM tests for:
// 1. Multi-approval queue switcher (`< 1 / N >`) across PendingDecisionPanels + QuestionMode:
//    inspecting and deciding approvals in any order, bounds handling, smooth handoff when
//    resolving a middle approval, and preserving per-approval drafts across switches.
// 2. Saved-rule pattern preview in approval cards (`extractApprovalRulePreview` + UI):
//    explicit `keptRules`, backend `card_text.py` EN/ZH rule blocks (with boilerplate stripped),
//    deterministic path/URL tools, zero misleading guesses for bash without backend rules,
//    and hidden when only `once` scope is allowed.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": "const t = (key) => key; const text = (en) => en; const value = { t, text, locale: 'en' }; export const useTranslation = () => value; export const translateText = text;",
    "@/lib/net/ws/socket": "export const getSocket = () => ({ readyState: 1, send() {} });",
    "@/lib/clipboard": "export const copyText = async () => true;",
  },
  replace: {
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
  },
});
installDom({ pathname: "/chat" });
globalThis.WebSocket ??= { OPEN: 1 };

const { createElement: h } = await import("react");
const { useSessionStore } = await import("../../lib/session-store/index.ts");
const { useDecisionSubmissions } = await import("../../lib/chat/decisions/decision-submissions.ts");
const { useDecisionDrafts } = await import("../../lib/chat/decisions/decision-drafts.ts");
const { extractApprovalRulePreview, formatRulePatternLiteral } = await import(
  "../../components/chat/composer/modes/question/approvals/saved-rule-preview.ts"
);
const { QuestionMode } = await import("../../components/chat/composer/modes/question/question-mode.tsx");
const { PendingDecisionPanels } = await import(
  "../../components/chat/messages/runtime/decision-output.tsx"
);
const { reconcileApprovalQueue } = await import(
  "../../components/chat/messages/runtime/decision-cards-body.tsx"
);

let view;
let origFetch;

afterEach(async () => {
  await view?.unmount();
  view = undefined;
  useSessionStore.setState({ pendingDecisions: [] });
  useDecisionSubmissions.setState({ submissions: {} });
  useDecisionDrafts.setState({ drafts: {} });
  if (origFetch) {
    globalThis.fetch = origFetch;
    origFetch = undefined;
  }
});

async function flushShellParts(v, ticks = 8) {
  for (let i = 0; i < ticks; i += 1) {
    await v.act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  }
}

describe("extractApprovalRulePreview", () => {
  test("extracts backend EN/ZH kept_rules blocks cleanly and strips boilerplate from displayReason", () => {
    const en = extractApprovalRulePreview({
      tool: "bash",
      args: { command: "npm test" },
      allowedScopes: ["once", "session", "always"],
      reason: "Needs test run.\n\nAllowed for this conversation or always, this is what is no longer asked about:\nbash(npm test:*)",
    });
    assert.deepEqual(en.rules, ["bash(npm test:*)"]);
    assert.equal(en.displayReason, "Needs test run.");

    const zh = extractApprovalRulePreview({
      tool: "bash",
      args: { command: "git status" },
      allowedScopes: ["once", "always"],
      reason: "选择“允许此对话”或“始终允许”后，不再询问的是：\nbash(git status:*)",
    });
    assert.deepEqual(zh.rules, ["bash(git status:*)"]);
    assert.equal(zh.displayReason, undefined);
  });

  test("prefers explicit keptRules, supports deterministic file/URL rules, and never fabricates shell wildcards", () => {
    const explicit = extractApprovalRulePreview({
      tool: "bash",
      args: { command: "pytest -q" },
      allowedScopes: ["once", "always"],
      keptRules: ["bash(pytest:*)"],
    });
    assert.deepEqual(explicit.rules, ["bash(pytest:*)"]);

    const editRule = extractApprovalRulePreview({
      tool: "edit",
      args: { file_path: "/repo/src/[id]/page.tsx", old_string: "a", new_string: "b" },
      allowedScopes: ["once", "always"],
    });
    assert.deepEqual(editRule.rules, ["edit(/repo/src/[[]id]/page.tsx)"]);

    const webRule = extractApprovalRulePreview({
      tool: "web_fetch",
      args: { url: "https://docs.example.com/api" },
      allowedScopes: ["once", "session"],
    });
    assert.deepEqual(webRule.rules, ["web_fetch(https://docs.example.com/api)"]);

    // Shell command without backend keptRules or reason block produces NO guess.
    const noGuess = extractApprovalRulePreview({
      tool: "bash",
      args: { command: "rm -rf /tmp/demo && echo ok" },
      allowedScopes: ["once", "always"],
    });
    assert.deepEqual(noGuess.rules, []);

    // Once-only approval never displays saved-rule preview.
    const onceOnly = extractApprovalRulePreview({
      tool: "edit",
      args: { file_path: "/repo/a.ts" },
      allowedScopes: ["once"],
      keptRules: ["edit(/repo/a.ts)"],
    });
    assert.deepEqual(onceOnly.rules, []);
  });

  test("matches backend rule.py escaping, explicit empty keptRules, SITE_ASK suppression, URL tools, and path precedence", () => {
    assert.equal(
      formatRulePatternLiteral("C:\\Users\\me\\app (1)\\[id].ts"),
      "C:\\\\Users\\\\me\\\\app \\(1\\)\\\\[[]id].ts",
    );

    const winEdit = extractApprovalRulePreview({
      tool: "edit",
      args: { path: "C:\\work\\file (2).ts", file_path: "/ignored/fallback.ts" },
      allowedScopes: ["once", "always"],
    });
    assert.deepEqual(winEdit.rules, ["edit(C:\\\\work\\\\file \\(2\\).ts)"]);

    // Explicit empty keptRules: [] (e.g. SITE_ASK) suppresses deterministic fallback.
    assert.deepEqual(
      extractApprovalRulePreview({
        tool: "web_fetch",
        args: { url: "https://bank.example/login" },
        allowedScopes: ["once", "session"],
        keptRules: [],
      }).rules,
      [],
    );

    // SITE_ASK reason text suppresses web_fetch fallback even when keptRules is omitted.
    assert.deepEqual(
      extractApprovalRulePreview({
        tool: "web_fetch",
        args: { url: "https://bank.example/login" },
        allowedScopes: ["once", "session"],
        reason: "Your website rules ask first: bank.example (a sign-in page).",
      }).rules,
      [],
    );
    assert.deepEqual(
      extractApprovalRulePreview({
        tool: "web_fetch",
        args: { url: "https://bank.example/login" },
        allowedScopes: ["once", "session"],
        reason: "网站规则要求先询问：bank.example（登录页面）。",
      }).rules,
      [],
    );

    // "fetch" is not in backend _URL_TOOLS = {"web_fetch"}.
    assert.deepEqual(
      extractApprovalRulePreview({
        tool: "fetch",
        args: { url: "https://example.org" },
        allowedScopes: ["once", "always"],
      }).rules,
      [],
    );
  });
});

describe("Multi-approval queue switcher (1 of N) & saved-rule preview UI", () => {
  const makeApproval = (id, prompt, extra = {}) => ({
    id,
    sessionId: "s-queue",
    executionId: `exec-${id}`,
    waitGeneration: 0,
    expectedVersion: 1,
    kind: "approval",
    prompt,
    options: [],
    multi: false,
    allow_custom: false,
    allowedScopes: ["once", "always"],
    ...extra,
  });

  test("PendingDecisionPanels collapses queued approvals into < 1 / N > switcher and supports out-of-order decisions", async () => {
    const sentCommands = [];
    origFetch = globalThis.fetch;
    globalThis.fetch = async (_url, init) => {
      const command = JSON.parse(init.body);
      sentCommands.push(command);
      return Response.json({ command: { ...command, status: "applied" } });
    };

    const a1 = makeApproval("w-1", "Run first command?", {
      tool: "bash",
      args: { command: "echo first" },
      keptRules: ["bash(echo first:*)"],
    });
    const a2 = makeApproval("w-2", "Run second command?", {
      tool: "bash",
      args: { command: "echo second" },
      reason: "Second step.\n\nAllowed for this conversation or always, this is what is no longer asked about:\nbash(echo second:*)",
    });
    const a3 = makeApproval("w-3", "Run third command?", {
      tool: "web_fetch",
      args: { url: "https://example.org" },
      allowedScopes: ["once", "session", "always"],
    });
    useSessionStore.setState({ pendingDecisions: [a1, a2, a3] });

    view = await render(h(PendingDecisionPanels, { sessionId: "s-queue" }));
    await flushShellParts(view);

    // Only one approval card is mounted at a time with `< 1 / 3 >` switcher.
    assert.equal(view.container.querySelectorAll("[data-decision-output]").length, 1);
    const count = () => view.container.querySelector("[data-approval-queue-count]")?.textContent;
    const prevBtn = () => view.container.querySelector('[aria-label="Previous approval"]');
    const nextBtn = () => view.container.querySelector('[aria-label="Next approval"]');

    assert.equal(count(), "1 / 3");
    assert.equal(prevBtn().disabled, true);
    assert.equal(nextBtn().disabled, false);
    assert.match(view.container.textContent, /Run first command\?/);
    assert.equal(view.container.querySelector("[data-saved-rule-pattern]")?.textContent, "bash(echo first:*)");

    // Step forward to #2 and inspect its stripped reason + monospace rule preview.
    await view.act(() => nextBtn().click());
    assert.equal(count(), "2 / 3");
    assert.equal(prevBtn().disabled, false);
    assert.equal(nextBtn().disabled, false);
    assert.match(view.container.textContent, /Run second command\?/);
    assert.match(view.container.textContent, /Second step\./);
    assert.doesNotMatch(view.container.textContent, /this is what is no longer asked about:/);
    assert.equal(view.container.querySelector("[data-saved-rule-pattern]")?.textContent, "bash(echo second:*)");

    // Step forward to #3 (bound reached).
    await view.act(() => nextBtn().click());
    assert.equal(count(), "3 / 3");
    assert.equal(nextBtn().disabled, true);
    assert.equal(view.container.querySelector("[data-saved-rule-pattern]")?.textContent, "web_fetch(https://example.org)");

    // Step back to #2 and approve #2 out of order.
    await view.act(() => prevBtn().click());
    assert.equal(count(), "2 / 3");
    const allowBtn = [...view.container.querySelectorAll("button")]
      .find((b) => b.getAttribute("aria-label") === "Allow once");
    await view.act(async () => { allowBtn.click(); });
    await flushShellParts(view);

    assert.equal(sentCommands.length, 1);
    assert.equal(sentCommands[0].execution_id, "exec-w-2");

    // Queue smoothly narrows to 2 remaining approvals (`a1`, `a3`) landing on `a3` (2 / 2).
    assert.equal(count(), "2 / 2");
    assert.match(view.container.textContent, /Run third command\?/);

    // Approve `a3` -> only 1 approval remains, queue switcher disappears cleanly.
    const allowBtn2 = [...view.container.querySelectorAll("button")]
      .find((b) => b.getAttribute("aria-label") === "Allow once");
    await view.act(async () => { allowBtn2.click(); });
    await flushShellParts(view);

    assert.equal(view.container.querySelector("[data-approval-queue]"), null);
    assert.match(view.container.textContent, /Run first command\?/);
  });

  test("standalone QuestionMode hides saved-rule preview when only once scope is allowed", async () => {
    view = await render(h(QuestionMode, {
      decision: makeApproval("w-once", "Allow once?", {
        tool: "edit",
        args: { file_path: "/repo/a.ts" },
        allowedScopes: ["once"],
      }),
      onResolve: () => {},
    }));
    assert.equal(view.container.querySelector("[data-saved-rule-preview]"), null);
  });

  test("newly arriving approvals never silently hijack the active card after resolving the last approval", async () => {
    // Pure reconciliation unit check.
    let cursor = { sessionId: "s-q", activeId: "a3", knownIds: ["a1", "a2", "a3"] };
    cursor = reconcileApprovalQueue(cursor, "s-q", ["a1", "a2"]);
    assert.equal(cursor.activeId, "a2");
    cursor = reconcileApprovalQueue(cursor, "s-q", ["a1", "a2", "a4"]);
    assert.equal(cursor.activeId, "a2", "appending a4 stays anchored on a2");
    cursor = reconcileApprovalQueue(cursor, "s-q", ["a1"]);
    assert.equal(cursor.activeId, "a1", "resets cleanly when queue drops to 1");
    cursor = reconcileApprovalQueue(cursor, "s-q", ["b1", "b2"]);
    assert.equal(cursor.activeId, "b1", "new burst starts at index 0");

    // Full DOM repro via PendingDecisionPanels: [a1, a2, a3] -> step to a3 -> resolve a3 -> a4 arrives.
    origFetch = globalThis.fetch;
    globalThis.fetch = async (_url, init) => {
      const command = JSON.parse(init.body);
      return Response.json({ command: { ...command, status: "applied" } });
    };
    const a1 = makeApproval("q-1", "First?", { tool: "bash", args: { command: "echo 1" } });
    const a2 = makeApproval("q-2", "Second?", { tool: "bash", args: { command: "echo 2" } });
    const a3 = makeApproval("q-3", "Third?", { tool: "bash", args: { command: "echo 3" } });
    const a4 = makeApproval("q-4", "Fourth?", { tool: "bash", args: { command: "echo 4" } });
    useSessionStore.setState({ pendingDecisions: [a1, a2, a3] });

    view = await render(h(PendingDecisionPanels, { sessionId: "s-queue" }));
    await flushShellParts(view);
    const nextBtn = () => view.container.querySelector('[aria-label="Next approval"]');
    await view.act(() => nextBtn().click());
    await view.act(() => nextBtn().click());
    assert.match(view.container.textContent, /Third\?/);

    // Approve a3 -> re-anchors on a2 (2 / 2).
    const allowBtn = [...view.container.querySelectorAll("button")]
      .find((b) => b.getAttribute("aria-label") === "Allow once");
    await view.act(async () => { allowBtn.click(); });
    await flushShellParts(view);
    assert.equal(view.container.querySelector("[data-approval-queue-count]")?.textContent, "2 / 2");
    assert.match(view.container.textContent, /Second\?/);

    // Now a4 arrives -> UI MUST remain anchored on a2 (2 / 3), NEVER hijack to a4!
    await view.act(() => {
      useSessionStore.setState({ pendingDecisions: [a1, a2, a4] });
    });
    assert.equal(view.container.querySelector("[data-approval-queue-count]")?.textContent, "2 / 3");
    assert.match(view.container.textContent, /Second\?/);
    assert.doesNotMatch(view.container.textContent, /Fourth\?/);
  });
});
