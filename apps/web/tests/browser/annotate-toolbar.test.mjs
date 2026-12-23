// Regression coverage for BROW-14 & OVLY-15 (AnnotateToolbar localized swatch names,
// platformKeys without Ctrl+⇧Z, radiogroup arrow-key roving, 20px swatches / 28px radius-md
// width selectors, var(--z-fullscreen), contrast-aware text input tone, and frame clamping).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  replace: {
    "/components/ui/tooltip.tsx": `
      import { createElement as h } from "react";
      export const HoverTip = ({ label, children }) => h("span", { "data-tip-wrapper": "true" }, children, h("span", { "data-tip-content": "true" }, label));
      export const TipBody = ({ title, detail }) => h("span", { "data-tip-title": title, "data-tip-detail": detail ?? "" }, title, detail ? " " + detail : "");
    `,
    "/components/solar-icons/index.tsx": "export const SolarIcon = () => null;",
  },
  stubs: {
    "@/lib/shortcut-keys": `
      export const isMacPlatform = () => Boolean(globalThis.__testMac);
      export const useIsMacPlatform = () => Boolean(globalThis.__testMac);
      export const platformKeys = (keys, mac = Boolean(globalThis.__testMac)) =>
        mac ? keys : keys.replace(/[⌘⌥⌃]/g, (g) => ({ "⌘": "Ctrl+", "⌥": "Alt+", "⌃": "Ctrl+" })[g]);
    `,
  },
});

const win = installDom();
const { createElement: h } = await import("react");
const { AnnotateToolbar } = await import("../../components/annotate/annotate-toolbar.tsx");
const { clampTextOrigin, isDarkInk } = await import("../../components/chat/composer/attach/image/image-annotator.tsx");
const { COLORS, WIDTHS } = await import("../../lib/annotate/marks.ts");

test("BROW-14 & OVLY-15: AnnotateToolbar uses localized swatch labels, platformKeys without Ctrl+⇧Z, and radiogroup arrow-key roving", async () => {
  globalThis.__testMac = false;
  let color = COLORS[0];
  let width = WIDTHS[1];

  const mountProps = () => ({
    layout: "inline",
    tool: "rect",
    onToolChange: () => {},
    color,
    onColorChange: (next) => { color = next; },
    width,
    onWidthChange: (next) => { width = next; },
    canUndo: true,
    canRedo: true,
    onUndo: () => {},
    onRedo: () => {},
  });

  const view = await render(h(AnnotateToolbar, mountProps()));
  const { container } = view;

  // No raw hex codes in swatch aria-labels.
  const colorGroup = container.querySelector('[role="radiogroup"][aria-label="Colour"]');
  assert.ok(colorGroup, "colour radiogroup is rendered");
  const swatches = [...colorGroup.querySelectorAll('[role="radio"]')];
  assert.equal(swatches.length, COLORS.length);
  for (const swatch of swatches) {
    const label = swatch.getAttribute("aria-label") ?? "";
    assert.ok(label.length > 0, "swatch has non-empty aria-label");
    assert.doesNotMatch(label, /^#[0-9a-f]{3,6}$/i, `swatch aria-label must not be a raw hex value: ${label}`);
  }
  assert.equal(swatches[0].getAttribute("aria-label"), "Red");
  assert.equal(swatches[0].getAttribute("tabindex"), "0", "selected swatch has roving tabIndex=0");
  assert.equal(swatches[1].getAttribute("tabindex"), "-1", "unselected swatch has roving tabIndex=-1");

  // ArrowRight roves to the next swatch and selects it.
  await view.act(() => {
    const ev = new win.Event("keydown", { bubbles: true, cancelable: true });
    ev.key = "ArrowRight";
    swatches[0].dispatchEvent(ev);
  });
  assert.equal(color, COLORS[1], "ArrowRight selects next colour swatch");

  // Width radiogroup ArrowLeft roves to the previous width.
  const widthGroup = container.querySelector('[role="radiogroup"][aria-label="Stroke width"]');
  const widths = [...widthGroup.querySelectorAll('[role="radio"]')];
  assert.equal(widths[1].getAttribute("tabindex"), "0");
  await view.act(() => {
    const ev = new win.Event("keydown", { bubbles: true, cancelable: true });
    ev.key = "ArrowLeft";
    widths[1].dispatchEvent(ev);
  });
  assert.equal(width, WIDTHS[0], "ArrowLeft selects previous stroke width");

  // Windows/Linux Redo shortcut renders Ctrl+Shift+Z (never Ctrl+⇧Z).
  const tipDetails = [...container.querySelectorAll("[data-tip-detail]")].map((el) => el.getAttribute("data-tip-detail"));
  assert.ok(tipDetails.includes("Ctrl+Z"), `expected Ctrl+Z in ${JSON.stringify(tipDetails)}`);
  assert.ok(tipDetails.includes("Ctrl+Shift+Z"), `expected Ctrl+Shift+Z in ${JSON.stringify(tipDetails)}`);
  assert.ok(!tipDetails.some((d) => d?.includes("Ctrl+⇧")), "must never mix Ctrl+ with macOS ⇧ symbol");

  await view.unmount();
  delete globalThis.__testMac;
});

test("BROW-14: ImageAnnotator contrast-tone detection, frame coordinate clamping, and fullscreen z-index token", () => {
  assert.equal(isDarkInk("#111111"), true, "black ink needs light text input backdrop");
  assert.equal(isDarkInk("#ffffff"), false, "white ink needs dark text input backdrop");
  assert.equal(isDarkInk("#facc15"), false, "yellow ink needs dark text input backdrop");

  assert.deepEqual(clampTextOrigin(390, 290, 400, 300), { x: 268, y: 264 }, "clamps near right/bottom edge inside frame");
  assert.deepEqual(clampTextOrigin(-10, -5, 400, 300), { x: 4, y: 4 }, "clamps negative coordinates to frame padding");

  const annotatorSrc = readFileSync(new URL("../../components/chat/composer/attach/image/image-annotator.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(annotatorSrc, /\buseModalA11y\s*\(/, "ImageAnnotator must use shared radix-nova Dialog, not hand-rolled useModalA11y");
  assert.doesNotMatch(annotatorSrc, /\bcreatePortal\s*\(/, "ImageAnnotator portals via shared radix-nova DialogContent");
  assert.match(annotatorSrc, /from "@\/components\/ui\/dialog"/, "ImageAnnotator imports shared radix-nova Dialog");
  assert.match(annotatorSrc, /<DialogTitle\b/, "ImageAnnotator provides accessible DialogTitle");
  assert.match(annotatorSrc, /<DialogDescription\b/, "ImageAnnotator provides accessible DialogDescription");

  const annotatorCss = readFileSync(new URL("../../components/chat/composer/attach/image/image-annotator.module.css", import.meta.url), "utf8");
  assert.match(annotatorCss, /z-index:\s*var\(--z-fullscreen\)/, "ImageAnnotator uses var(--z-fullscreen)");
  assert.doesNotMatch(annotatorCss, /z-index:\s*10002/, "hardcoded z-index 10002 must be removed");
  assert.doesNotMatch(annotatorCss, /--z-modal/, "nonexistent --z-modal token must not be used");

  const toolbarCss = readFileSync(new URL("../../components/annotate/annotate-toolbar.module.css", import.meta.url), "utf8");
  assert.match(toolbarCss, /width:\s*var\(--ui-control-inline\)/, "swatch hit target is 20px (--ui-control-inline)");
  assert.match(toolbarCss, /width:\s*var\(--ui-button-h-sm\)/, "width buttons match 28px (--ui-button-h-sm)");
  assert.match(toolbarCss, /border-radius:\s*var\(--radius-md\)/, "width buttons use --radius-md");
  assert.doesNotMatch(toolbarCss, /\.swatch\[aria-checked="true"\]\s*\{[^}]*outline:/, "active swatch ring uses box-shadow, not outline");
});
