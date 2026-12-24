// Regression coverage for BROW-03, BROW-05, BROW-06, BROW-07, BROW-10,
// BROW-12, BROW-17, BROW-18..22 CSS contracts and editor/code preview behavior.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const readRel = (rel) => readFileSync(new URL(`../../../${rel}`, import.meta.url), "utf8");

test("BROW-03 & BROW-06: preview.module.css removes unlayered blanket button/input rules and undefined --status-error", () => {
  const css = readRel("components/files/preview/preview.module.css");
  assert.doesNotMatch(css, /:is\(\.preview,\s*\.controls\)\s+button/, "blanket unlayered button selector must be removed");
  assert.doesNotMatch(css, /:is\(\.preview,\s*\.controls\)\s+input/, "blanket unlayered input selector must be removed");
  assert.doesNotMatch(css, /--status-error/, "undefined --status-error token must not appear");
  assert.match(css, /\.subtoolbarButton\b/, "explicit .subtoolbarButton class scopes subtoolbar buttons");
  assert.match(css, /\.subtoolbarInput\b/, "explicit .subtoolbarInput class scopes subtoolbar inputs");

  const notebook = readRel("components/files/preview/notebook-preview.tsx");
  assert.doesNotMatch(notebook, /--status-error/, "notebook-preview must not reference undefined --status-error");

  for (const rel of [
    "components/files/preview/pdf-preview.module.css",
    "components/files/preview/diff-preview.tsx",
    "components/files/preview/document-outline.tsx",
    "components/files/surfaces/office-surface.tsx",
    "components/files/preview/tabular-preview.tsx",
    "components/files/preview/structured-data-preview.tsx",
    "components/files/surfaces/svg-surface.tsx",
    "components/files/preview/preview.module.css",
    "components/files/preview/toolbar/preview-toolbar.module.css",
    "components/files/surfaces/document-window.module.css",
    "components/files/preview/notebook-preview.tsx",
    "components/files/preview/office-fallback-preview.tsx",
  ]) {
    assert.doesNotMatch(readRel(rel), /--border-subtle/, `${rel} must not use undefined --border-subtle`);
  }
});

test("BROW-05 & BROW-18: pdf-preview.module.css uses --text-on-tooltip and @container overlay sidebar", () => {
  const css = readRel("components/files/preview/pdf-preview.module.css");
  assert.doesNotMatch(css, /\.hint[\s\S]*?--text-bright/, "PDF hint on dark viewport must not use --text-bright");
  assert.match(css, /--text-on-tooltip/, "PDF hint must use --text-on-tooltip");
  assert.match(css, /container-type:\s*inline-size/, "PDF reader declares container-type for narrow sidebar drawer");
  assert.match(css, /@container\s*\(max-width:\s*600px\)/, "PDF sidebar switches to overlay drawer at <= 600px");
});

test("BROW-06 & BROW-21: browserFloat and media-player drop backdrop-filter blur and undefined --text", () => {
  const browserCss = readRel("components/center-tabs/browser/browser.module.css");
  assert.doesNotMatch(browserCss, /var\(--text\)/, "browser.module.css must not use undefined --text");
  assert.doesNotMatch(browserCss, /backdrop-filter:\s*blur/, "browserFloat must not use disallowed backdrop-filter blur");

  const mediaCss = readRel("components/files/preview/media-player.module.css");
  assert.doesNotMatch(mediaCss, /backdrop-filter:\s*blur/, "media-player bar must not use disallowed backdrop-filter blur");
  assert.match(mediaCss, /padding:\s*2px;/, "media-player bar uses symmetric padding");
});

test("BROW-07 & BROW-12: split-pane top handle clearance and review narrow container / floating bar tokens", () => {
  const canvasCss = readRel("components/center-tabs/canvas/canvas-controls.module.css");
  assert.match(canvasCss, /--split-handle-clearance:\s*22px/, "split panes reserve uniform 22px top clearance");

  const reviewTabCss = readRel("components/center-tabs/review/review-tab-pane.module.css");
  assert.match(reviewTabCss, /z-index:\s*var\(--z-floating\)/, "review commentBar uses var(--z-floating)");
  assert.match(reviewTabCss, /calc\(var\(--radius-md\)\s*\+\s*6px\)/, "review commentBar uses concentric radius");

  const reviewDiffCss = readRel("components/center-tabs/review/review-diff.module.css");
  assert.match(reviewDiffCss, /@container\s+review\s*\(max-width:\s*560px\)/, "review diff adapts inset at narrow width");
  assert.match(readRel("components/center-tabs/review/review-diff.tsx"), /lineActions\} flex [^`]*@media\(hover:none\)/, "review diff keeps the buttons of a line usable on touch devices");
});

installLoader({
  stubs: {
    "@/components/animated-icons": "export const SearchIcon = () => null; export const XIcon = () => null;",
    "@/lib/documents/code-highlighter": "export const extToHljsLang = () => 'ts'; export const highlightCodeLines = (c) => c.split('\\n');",
  },
});
installDom();

const { createElement: h } = await import("react");
const { EditorArea } = await import("../../../components/files/preview/text-editor.tsx");
const { NumberedCode } = await import("../../../components/files/preview/code-preview.tsx");

test("BROW-10: EditorArea hides desynced gutter when wordWrap is enabled and NumberedCode opens Find via Cmd/Ctrl+F", async () => {
  const view = await render(h(EditorArea, { value: "alpha\nbeta", onChange: () => {}, path: "notes.txt" }));
  assert.ok(view.container.querySelector('[aria-hidden="true"]'), "line gutter is shown when wordWrap is off");
  assert.match(view.container.textContent, /Ln 1, Col 1/);

  const wrapBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent === "Wrap");
  assert.ok(wrapBtn, "Wrap button is rendered");
  assert.equal(wrapBtn.getAttribute("aria-pressed"), "false");

  await view.act(() => { wrapBtn.click(); });
  assert.equal(wrapBtn.getAttribute("aria-pressed"), "true");
  const gutterAfterWrap = [...view.container.querySelectorAll("div")].find((d) => d.getAttribute("aria-hidden") === "true" && d.textContent.includes("1\n2"));
  assert.equal(gutterAfterWrap, undefined, "line gutter is hidden when wordWrap is active to prevent line-number desync");
  await view.unmount();

  const codeView = await render(h(NumberedCode, { content: "const x = 1;\nconst y = 2;", path: "a.ts" }));
  const root = codeView.container.firstElementChild;
  assert.equal(root.getAttribute("tabindex"), "0", "NumberedCode pane is keyboard-focusable for pane-level Cmd/Ctrl+F");
  await codeView.act(() => {
    const ev = new window.Event("keydown", { bubbles: true, cancelable: true });
    ev.key = "f";
    ev.ctrlKey = true;
    root.dispatchEvent(ev);
  });
  assert.ok(codeView.container.querySelector('[role="search"]'), "Ctrl+F opens the FindBar inside NumberedCode");
  await codeView.unmount();
});
