// A skill that is not there goes back to the list; a refused invocation
// trace leaves its field out instead of staying blank.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "import { createElement } from 'react'; export default ({ href, children, prefetch, ...props }) => createElement('a', { href, ...props }, children);",
    "@/lib/session-store": "export const useSessionStore = (pick) => pick({ setComposerInput() {}, currentSessionId: null });",
    "@/lib/format-utils/markdown": "export const Markdown = () => null;",
    "@/lib/format-utils/toast": "export const showToast = () => {};",
    "@/lib/nav/shallow-nav": "export const pushPath = () => {};",
  },
  replace: { "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => true;" },
});
installDom({ pathname: "/skills/gone" });

const { createElement } = await import("react");
const { SkillDetailPage } = await import("../../components/skills/skill-detail-page.tsx");
const { forgetKept } = await import("../../lib/abilities/kept-read.ts");

const answer = (status, body = {}) => new Response(JSON.stringify(body), { status });
const flush = (view) => view.act(() => new Promise((resolve) => setTimeout(resolve, 20)));

test("a skill that is not there goes back to the skills list", async () => {
  forgetKept();
  (globalThis.__routerCalls ??= []).length = 0;
  globalThis.fetch = async () => answer(404);
  const warn = console.warn;
  console.warn = () => {};
  try {
    const view = await render(createElement(SkillDetailPage, { name: "gone" }));
    await flush(view);
    assert.deepEqual(globalThis.__routerCalls, [["replace", "/skills"]]);
    await view.unmount();
  } finally { console.warn = warn; }
});

test("a refused invocation trace leaves the Invocations field out", async () => {
  forgetKept();
  (globalThis.__routerCalls ??= []).length = 0;
  const detail = { name: "here", description: "", source: "user", enabled: true, body: "", resources: [], category: "", optional: false };
  globalThis.fetch = async (url) => url.endsWith("/invoke-trace") ? answer(403) : answer(200, detail);
  const warn = console.warn;
  console.warn = () => {};
  try {
    const view = await render(createElement(SkillDetailPage, { name: "here" }));
    await flush(view);
    assert.deepEqual(globalThis.__routerCalls, []);
    assert.ok(view.container.textContent.includes("Enabled"));
    assert.ok(!view.container.textContent.includes("Invocations"));
    await view.unmount();
  } finally { console.warn = warn; }
});

test("ABIL-01 & ABIL-06: SkillDetailPage uses ManagePageHeader, responsive breakpoints, capsule tabs, and single primary CTA", async () => {
  forgetKept();
  const detail = {
    name: "audit-demo",
    description: "Demo skill",
    source: "user",
    version: "1.0.0",
    path: "/tmp/audit-demo/SKILL.md",
    enabled: true,
    body: "# Audit Demo\n\nBody text",
    resources: ["helper.py"],
    category: "devops",
    optional: false,
  };
  globalThis.fetch = async (url) => url.endsWith("/invoke-trace") ? answer(200, []) : answer(200, detail);
  const view = await render(createElement(SkillDetailPage, { name: "audit-demo" }));
  await flush(view);

  // Uses shared ManagePageHeader (`data-manage-topbar`), never hand-rolled topbar.
  assert.ok(view.container.querySelector("[data-manage-topbar]"), "renders shared ManagePageHeader");
  // Header action buttons are unified at size="default" with a single primary CTA (Use in chat).
  const buttons = [...view.container.querySelectorAll("button[data-slot='button']")];
  const primary = buttons.filter((b) => b.getAttribute("data-variant") === "default");
  assert.equal(primary.length, 1, "exactly one primary button in the header");
  assert.match(primary[0].textContent, /Use in chat/);
  const editBtn = buttons.find((b) => b.textContent.trim() === "Edit");
  assert.equal(editBtn?.getAttribute("data-variant"), "elevated");
  assert.equal(editBtn?.getAttribute("data-size"), "default");
  // Sub-tabs use role="tablist" + role="tab" (CAPSULE_GROOVE).
  assert.equal(view.container.querySelectorAll('[role="tablist"] [role="tab"]').length, 3);
  // No broken `prose-invert` class anywhere in rendered markup.
  assert.equal(view.container.querySelector(".prose-invert"), null);
  await view.unmount();

  // Responsive breakpoints in skills-page.module.css: <=1024px (260px aside) and <=760px (single-column stack).
  const css = readFileSync(new URL("../../components/skills/skills-page.module.css", import.meta.url), "utf8");
  assert.match(css, /@media\s*\(max-width:\s*1024px\)\s*\{[\s\S]*?\.bodyDetail\s*\{[\s\S]*?260px/);
  assert.match(css, /@media\s*\(max-width:\s*760px\)\s*\{[\s\S]*?\.bodyDetail\s*\{[\s\S]*?grid-template-columns:\s*minmax\(0,\s*1fr\)/);
});
