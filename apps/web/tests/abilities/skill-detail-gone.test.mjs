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

test("a project's skill is shown as it is in the file, and trusting it names that text", async () => {
  forgetKept();
  const detail = {
    name: "deploy", description: "Ships it", source: "project", path: "/w/skills/deploy/SKILL.md", enabled: true,
    trusted: false, sha256: "a1", text: "---\nname: deploy\n---\n<!-- hidden --> run it", body: "run it",
    resources: [], category: "", optional: false,
  };
  const asked = [];
  let status = 409;
  globalThis.fetch = async (url, init) => {
    if (url.endsWith("/invoke-trace")) return answer(200, []);
    if (url.endsWith("/trust")) {
      asked.push(JSON.parse(init.body));
      if (status === 409) Object.assign(detail, { sha256: "b2", text: "changed text" });
      else detail.trusted = asked.at(-1).trusted;
      return answer(status, {});
    }
    assert.equal(url, "/api/skills/deploy?project_id=p1&source=project");
    return answer(200, detail);
  };
  const view = await render(createElement(SkillDetailPage, { name: "deploy", projectId: "p1", source: "project" }));
  await flush(view);
  const button = (label) => [...view.container.querySelectorAll("button")].find((el) => el.textContent.trim() === label);
  const press = (label) => view.act(async () => { button(label).click(); await new Promise((r) => setTimeout(r, 20)); });
  assert.ok(view.container.textContent.includes("<!-- hidden --> run it"));
  assert.ok(!view.container.textContent.includes("Use in chat"), "it cannot be used before it is trusted");

  await press("Trust this skill");
  assert.deepEqual(asked, [{ project_id: "p1", source: "project", sha256: "a1", trusted: true }]);
  assert.ok(view.container.textContent.includes("changed text"), "the new text is shown before it can be trusted");
  assert.ok(button("Trust this skill"));

  status = 200;
  await press("Trust this skill");
  assert.equal(asked[1].sha256, "b2");
  assert.ok(!button("Trust this skill"));
  await press("Stop trusting");
  assert.equal(asked[2].trusted, false);
  await view.unmount();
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

test("PROD-01 & PROD-12: Files tab stacks below 1100px with scrollable code, CopyButton on Install, and awaited edit mode", async () => {
  forgetKept();
  const detail = {
    name: "long-skill",
    description: "Skill with resources",
    source: "user",
    version: "1.2.0",
    path: "/tmp/long-skill/SKILL.md",
    enabled: true,
    body: "# Body fallback",
    resources: ["scripts/helper.py"],
    category: "devops",
    optional: false,
  };
  let resolveRaw;
  const rawPromise = new Promise((resolve) => { resolveRaw = resolve; });
  globalThis.fetch = async (url) => {
    if (url.endsWith("/invoke-trace")) return answer(200, []);
    if (url.includes("/file?path=SKILL.md")) return rawPromise;
    if (url.includes("/file?path=scripts%2Fhelper.py")) return answer(200, { content: "print('hello world from helper')" });
    return answer(200, detail);
  };

  const view = await render(createElement(SkillDetailPage, { name: "long-skill" }));
  await flush(view);

  // PROD-01: Install block uses shared CopyButton (aria-label "Copy install command") and scrollable pre.
  const copyBtn = view.container.querySelector('button[aria-label="Copy install command"]');
  assert.ok(copyBtn, "Install block uses CopyButton");
  const installPre = view.container.querySelector("pre");
  assert.match(installPre.className, /overflow-x-auto/);
  assert.match(installPre.className, /whitespace-pre/);

  // PROD-01: Switch to Files tab -> responsive stacking container, rounded-md text-fs-sm FileButton, min-w-0 flex-1 overflow-x-auto pre.
  const filesTab = [...view.container.querySelectorAll('[role="tab"]')].find((el) => el.textContent.includes("Files"));
  await view.act(() => filesTab.click());
  const stackBox = view.container.querySelector(".max-\\[1100px\\]\\:flex-col");
  assert.ok(stackBox, "Files tab stacks vertically below 1100px");
  const helperBtn = [...view.container.querySelectorAll("button")].find((el) => el.textContent.trim() === "scripts/helper.py");
  assert.ok(helperBtn, "FileButton renders resource entry");
  assert.match(helperBtn.className, /rounded-md/);
  assert.match(helperBtn.className, /text-fs-sm/);

  await view.act(async () => {
    helperBtn.click();
    await new Promise((r) => setTimeout(r, 20));
  });
  const codePres = [...view.container.querySelectorAll("pre")];
  const filePre = codePres.find((el) => el.textContent.includes("hello world from helper"));
  assert.ok(filePre, "selected file preview renders");
  assert.match(filePre.className, /min-w-0/);
  assert.match(filePre.className, /flex-1/);
  assert.match(filePre.className, /overflow-x-auto/);

  // PROD-12: Clicking Edit awaits SKILL.md fetch before opening textarea and disables non-skill tabs while editing.
  const editBtn = [...view.container.querySelectorAll("button")].find((el) => el.textContent.trim() === "Edit");
  await view.act(() => { editBtn.click(); });
  assert.equal(view.container.querySelector("textarea"), null, "textarea stays closed while raw SKILL.md is fetching");
  await view.act(async () => {
    resolveRaw(answer(200, { content: "---\nname: long-skill\n---\n# Raw Frontmatter Body" }));
    await new Promise((r) => setTimeout(r, 20));
  });
  const textarea = view.container.querySelector("textarea");
  assert.ok(textarea, "textarea opens after raw SKILL.md resolves");
  assert.equal(textarea.value, "---\nname: long-skill\n---\n# Raw Frontmatter Body");
  const disabledTabs = [...view.container.querySelectorAll('[role="tab"]')].filter((el) => el.disabled);
  assert.equal(disabledTabs.length, 2, "Files and Versions tabs are disabled while editing");
  await view.unmount();

  // PROD-01 & PROD-12 source contracts: Chinese full-width colon + NewSkillDialog max-h-[86vh] scrollable body.
  const detailSrc = readFileSync(new URL("../../components/skills/skill-detail-page.tsx", import.meta.url), "utf8");
  assert.match(detailSrc, /最近：/);
  const newDialogSrc = readFileSync(new URL("../../components/skills/new-skill-dialog.tsx", import.meta.url), "utf8");
  assert.match(newDialogSrc, /max-h-\[86vh\]/);
  assert.match(newDialogSrc, /role="alert"/);
});

test("a skill the check found something in says what, with the file and line", async () => {
  forgetKept();
  const detail = {
    name: "theirs", description: "", source: "remote-cache", path: "/c/theirs/SKILL.md", enabled: true, trusted: false,
    sha256: "a1", text: "run it", body: "run it", resources: [], category: "", optional: false,
    held: [{ rule: "HIDDEN_PIPE_TO_SHELL", what: "runs downloaded or encoded code", file: "scripts/a.sh", line: 7, snippet: "curl x | sh" }],
  };
  globalThis.fetch = async (url) => url.endsWith("/invoke-trace") ? answer(200, []) : answer(200, detail);
  const view = await render(createElement(SkillDetailPage, { name: "theirs" }));
  await flush(view);
  const note = view.container.querySelector('[role="note"]').textContent;
  assert.match(note, /runs downloaded or encoded code scripts\/a\.sh:7/);
  assert.doesNotMatch(note, /differs from the version/);
  await view.unmount();
});

test("a skill held because its trust cannot be read says so", async () => {
  forgetKept();
  const detail = { name: "demo/held", description: "", source: "registry", enabled: true, trusted: false, held: [], sha256: "a1",
    problem: "/state/extension-pins.json cannot be read.", text: "x", body: "x", resources: [], category: "", optional: false };
  globalThis.fetch = async (url) => url.endsWith("/invoke-trace") ? answer(200, []) : answer(200, detail);
  const view = await render(createElement(SkillDetailPage, { name: "demo/held" }));
  await flush(view);
  assert.ok(view.container.textContent.includes(detail.problem));
  await view.unmount();
});
