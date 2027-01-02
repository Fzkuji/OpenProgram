// Wave 3 UI Polish (WP-UI-4) regression tests:
// 1. Phone (390x844) Settings index profile avatar clears the 54px navbar + 20px edge scrim.
// 2. SkillsList omits orphan Expand/Collapse controls & empty toolbar row for flat leaf skills,
//    and wraps Search SKILL.md toggle in <HoverTip> without native HTML title=.
// 3. Capsule SECTION_OPTION / SECTION_BAR tighten padding at <=1080px so 6-tab grooves fit 900px.
// 4. SettingsRow stacks select/input rows vertically at <=520px while keeping Switch rows horizontal.
// 5. SettingsDropdown forwards className; ProjectSnapshotsSection widens its trigger beyond w-48.
// 6. StorageSettings Manage row action uses variant="elevated" alongside Clear siblings.
// 7. JumpLatestButton adds floating popover border + elevation shadow for Light/Dark separation.
// 8. Remaining native HTML title= attributes replaced with <HoverTip> or zero-fiber data-tip.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { fileURLToPath } from "node:url";
import { compile as compileTailwind } from "tailwindcss";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const web = dirname(fileURLToPath(new URL("../../package.json", import.meta.url)));
const read = (relPath) => readFileSync(join(web, relPath), "utf8");

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/animated-icons": [
      "SearchIcon",
      "XIcon",
      "FileTextIcon",
      "FolderCodeIcon",
      "FolderOpenIcon",
      "GraduationCapIcon",
    ].map((name) => `export const ${name} = () => null;`).join("\n"),
    "@/lib/abilities/skills-store": [
      "export const useSkills = () => ({",
      "  skills: globalThis.__wpUi4Skills ?? [],",
      "  ready: true,",
      "  fetchSkills: () => {},",
      "  projectId: '',",
      "  setProject: () => {},",
      "  toggleSkill: () => {},",
      "});",
      "export const skillQuery = () => '';",
      "export const skillHref = (name) => `/skills/${name}`;",
    ].join("\n"),
    "@/lib/nav/shallow-nav": "export const pushPath = () => {};",
    "next/link": "import { createElement as h } from 'react'; export default ({ href, children, ...props }) => h('a', { href, ...props }, children);",
    "next/navigation": "export const usePathname = () => '/settings/general';",
  },
  replace: {
    "/components/ui/tooltip.tsx": [
      "import { cloneElement, isValidElement } from 'react';",
      "export const HoverTip = ({ label, children }) => isValidElement(children)",
      "  ? cloneElement(children, { 'data-hover-tip-label': typeof label === 'string' ? label : 'tip' })",
      "  : children;",
    ].join("\n"),
  },
});
installDom();
globalThis.HTMLFormElement = window.HTMLFormElement;
globalThis.getComputedStyle ??= () => ({ animationName: "none", overflowX: "visible" });
globalThis.DocumentFragment = function DocumentFragment() {
  return document.createDocumentFragment();
};

const { createElement: h } = await import("react");
const { SkillsList } = await import("../../components/skills/skills-list.tsx");
const { SECTION_BAR, SECTION_OPTION } = await import("../../components/ui/capsule.ts");
const { SettingsRow } = await import("../../components/settings/settings-ui.tsx");
const { SimpleSelect } = await import("../../components/ui/select.tsx");
const { Input } = await import("../../components/ui/input.tsx");
const { Switch } = await import("../../components/ui/switch.tsx");

afterEach(() => {
  document.body.innerHTML = "";
  globalThis.__wpUi4Skills = [];
});

test("1. Phone Settings index clears the 54px navbar plus its 20px edge-fade scrim without :has() override", () => {
  const phoneCss = read("app/styles/base/phone-app.css");
  assert.doesNotMatch(
    phoneCss,
    /\.phone-route-body:has\(\.phone-settings-profile\):not\(:has\(\[data-phone-route-content\]\)\)\s*\{[^}]*17px/,
    "the 17px override that placed the avatar underneath the 54px navbar scrim must be removed",
  );
  assert.match(
    phoneCss,
    /\.phone-route-body\[data-phone-settings-index\]\s*\{[^}]*padding-top:\s*calc\(var\(--f7-safe-area-top\)\s*\+\s*var\(--f7-navbar-height\)\s*\+\s*20px\);[^}]*overflow-y:\s*auto;/s,
  );
});

test("2. SkillsList omits empty toolbar & orphan Expand/Collapse buttons on flat embedded skills and replaces title= with HoverTip", async () => {
  // Embedded + flat leaf skills -> no empty toolbar row and no Expand/Collapse buttons.
  globalThis.__wpUi4Skills = [
    { name: "write", enabled: true, description: "Write docs" },
    { name: "review", enabled: false, description: "Review PRs" },
  ];
  const flat = await render(h(SkillsList, { externalFilter: "", searchBody: false, onSearchBodyChange: () => {} }));
  assert.equal(flat.container.querySelector('[aria-label="Expand all"]'), null);
  assert.equal(flat.container.querySelector('[aria-label="Collapse all"]'), null);
  assert.equal(flat.container.querySelector("div.mb-3"), null, "toolbar row must not render when search, body toggle, and folder branches are all absent");
  await flat.unmount();

  // Embedded + nested folder skills -> Expand/Collapse buttons render cleanly.
  globalThis.__wpUi4Skills = [
    { name: "research/arxiv", path_segments: ["research", "arxiv"], leaf: "arxiv", enabled: true, description: "" },
    { name: "research/scholar", path_segments: ["research", "scholar"], leaf: "scholar", enabled: false, description: "" },
  ];
  const nested = await render(h(SkillsList, { externalFilter: "", searchBody: false, onSearchBodyChange: () => {} }));
  assert.ok(nested.container.querySelector('[aria-label="Expand all"]'));
  assert.ok(nested.container.querySelector('[aria-label="Collapse all"]'));
  await nested.unmount();

  // Standalone with body toggle -> Search SKILL.md uses HoverTip, zero native title= attribute.
  const standalone = await render(h(SkillsList));
  const bodyBtn = [...standalone.container.querySelectorAll("button")].find((b) =>
    b.textContent?.includes("Search SKILL.md"),
  );
  assert.ok(bodyBtn, "Search SKILL.md button renders");
  assert.equal(bodyBtn.hasAttribute("title"), false, "Search SKILL.md button must not carry native HTML title=");
  assert.match(bodyBtn.getAttribute("data-hover-tip-label") ?? "", /SKILL\.md/);
  await standalone.unmount();
});

test("3. Capsule SECTION_OPTION and SECTION_BAR compile narrow-desktop (<=1080px) tightening while preserving <=760px mobile rules", async () => {
  assert.match(SECTION_OPTION, /\bmax-\[1080px\]:px-2\.5\b/);
  assert.match(SECTION_OPTION, /\bmax-\[760px\]:px-3\b/);
  assert.match(SECTION_BAR, /\bmax-\[1080px\]:px-4\b/);
  assert.match(SECTION_BAR, /\bmax-\[760px\]:px-4\b/);

  const tw = await compileTailwind(`@theme { --spacing: 4px; } @tailwind utilities;`);
  const compiledOption = tw.build(SECTION_OPTION.split(/\s+/));
  assert.match(compiledOption, /@media\s*\(width\s*<\s*1080px\)|@media\s*\(max-width:\s*1080px\)/);
  assert.match(compiledOption, /padding-inline:\s*calc\(var\(--spacing\)\s*\*\s*2\.5\)/);
});

test("4. SettingsRow compiles <=520px vertical stacking for select/input rows while keeping Switch rows horizontal", async () => {
  const view = await render(
    h(
      "div",
      null,
      h(
        SettingsRow,
        { label: "Terminal language", description: "Long multi-line description that must not be crushed on phone." },
        h(SimpleSelect, {
          label: "Terminal language",
          value: "en",
          onValueChange: () => {},
          options: [{ value: "en", label: "English" }],
        }),
      ),
      h(
        SettingsRow,
        { label: "Server URL", description: "Address." },
        h(Input, { "aria-label": "Server URL" }),
      ),
      h(
        SettingsRow,
        { label: "Enable tips", description: "Short toggle." },
        h(Switch, { "aria-label": "Enable tips", checked: true, onCheckedChange: () => {} }),
      ),
    ),
  );

  const fields = [...view.container.querySelectorAll("[data-slot=field]")];
  const controls = [...view.container.querySelectorAll("[data-settings-control]")];
  assert.equal(fields.length, 3);
  assert.equal(controls.length, 3);

  const tw = await compileTailwind(`@theme { --spacing: 4px; } @tailwind utilities;`);
  const compiledField = tw.build(fields[0].className.split(/\s+/));
  const compiledControl = tw.build(controls[0].className.split(/\s+/));

  assert.match(compiledField, /@media\s*\(width\s*<\s*520px\)/);
  assert.match(compiledField, /:has\((?::is\()?\[data-slot=select-trigger\]\)?\)/);
  assert.match(compiledField, /:has\((?::is\()?\[data-slot=input\]\)?\)/);
  assert.match(compiledField, /flex-direction:\s*column/);
  assert.match(compiledField, /align-items:\s*stretch/);
  assert.doesNotMatch(compiledField, /\[data-slot=switch\]/, "Switch rows must stay horizontal on phone");

  assert.match(compiledControl, /max-width:\s*100%/);
  assert.match(compiledControl, /width:\s*100%/);
  assert.match(compiledControl, /justify-content:\s*flex-start/);
  await view.unmount();
});

test("5. SettingsDropdown forwards className and ProjectSnapshotsSection widens its trigger beyond w-48", () => {
  const general = read("components/settings/sections/general-section.tsx");
  const snapshots = read("components/settings/sections/project-snapshots-section.tsx");

  assert.match(general, /export function SettingsDropdown[\s\S]*?className,\s*\}:/);
  assert.match(general, /<SimpleSelect[\s\S]*?className=\{className\}/);
  assert.match(snapshots, /<SettingsDropdown[\s\S]*?className="w-auto min-w-48 max-w-64"/);
});

test("6. StorageSettings Manage row action uses variant='elevated' with gap-2 spacing", () => {
  const storage = read("components/settings/sections/storage-settings.tsx");
  assert.match(storage, /<div className="flex flex-wrap items-center gap-2">\s*\{category\.page \?\s*\(\s*<Button asChild variant="elevated"><Link href=\{category\.page\}>\{text\("Manage"/s);
  assert.doesNotMatch(storage, /<Button asChild variant="ghost"><Link href=\{category\.page\}>/);
});

test("7. JumpLatestButton adds floating popover border and elevation shadow in jump-latest.css", () => {
  const css = read("app/styles/chat/pane/jump-latest.css");
  const rule = css.match(/\.jump-latest\s*\{([^}]*)\}/);
  assert.ok(rule, ".jump-latest rule must exist");
  assert.match(rule[1], /border-color:\s*var\(--border-popover,\s*var\(--border-light\)\);/);
  assert.match(rule[1], /box-shadow:\s*var\(--shadow-popover,\s*var\(--composer-shadow-focus\)\);/);
});

test("8. ProgramsPage and AssistantFileCards eliminate remaining native HTML title= tooltips on interactive controls", () => {
  const programs = read("components/programs/programs-page.tsx");
  const cards = read("components/chat/messages/attachments/assistant-file-cards.tsx");

  assert.doesNotMatch(programs, /<button[^>]*title=\{text\("Refresh"/);
  assert.match(programs, /<HoverTip label=\{text\("Refresh",\s*"刷新"\)\}>\s*<Button[\s\S]*?variant="ghost"[\s\S]*?size="icon-sm"[\s\S]*?aria-label=\{text\("Refresh",\s*"刷新"\)\}/s);
  assert.doesNotMatch(programs, /title=\{node\.path\}/);
  assert.match(programs, /data-tip=\{node\.path\}/);

  assert.doesNotMatch(cards, /title=\{revealLabel\(text\)\}/);
  assert.match(cards, /data-tip=\{revealLabel\(text\)\}/);
});
