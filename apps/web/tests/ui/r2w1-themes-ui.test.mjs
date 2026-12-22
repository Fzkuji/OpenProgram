import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "../..");
const read = (rel) => readFileSync(join(root, rel), "utf8");

// --- WCAG 2.1 contrast helpers (exact sRGB + OKLCH/OKLAB resolution) ---

function hexToRgb(hex) {
  const clean = hex.trim().replace("#", "");
  const full = clean.length === 3 ? clean.split("").map((c) => c + c).join("") : clean;
  return [
    parseInt(full.slice(0, 2), 16),
    parseInt(full.slice(2, 4), 16),
    parseInt(full.slice(4, 6), 16),
  ];
}

function srgbToLin(c) {
  const v = c / 255;
  return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
}

function linToSrgb(c) {
  const clamped = Math.max(0, Math.min(1, c));
  const v = clamped <= 0.0031308 ? 12.92 * clamped : 1.055 * Math.pow(clamped, 1 / 2.4) - 0.055;
  return Math.round(v * 255);
}

function relativeLuminance(rgb) {
  return 0.2126 * srgbToLin(rgb[0]) + 0.7152 * srgbToLin(rgb[1]) + 0.0722 * srgbToLin(rgb[2]);
}

function contrastRatio(fg, bg) {
  const l1 = relativeLuminance(fg);
  const l2 = relativeLuminance(bg);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

function compositeOver(fg, bg, alpha) {
  return fg.map((channel, index) => channel * alpha + bg[index] * (1 - alpha));
}

function srgbToOklch(rgb) {
  const r = srgbToLin(rgb[0]);
  const g = srgbToLin(rgb[1]);
  const b = srgbToLin(rgb[2]);
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
  const m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
  const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  const L = 0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s;
  const A = 1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s;
  const B = 0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s;
  return [L, Math.hypot(A, B), Math.atan2(B, A)];
}

function oklchToSrgb(L, C, h) {
  const A = C * Math.cos(h);
  const B = C * Math.sin(h);
  const l_ = L + 0.3963377774 * A + 0.2158037573 * B;
  const m_ = L - 0.1055613458 * A - 0.0638541728 * B;
  const s_ = L - 0.0894841775 * A - 1.2914855480 * B;
  const l = l_ * l_ * l_;
  const m = m_ * m_ * m_;
  const s = s_ * s_ * s_;
  return [
    linToSrgb(+4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
    linToSrgb(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
    linToSrgb(-0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s),
  ];
}

function mixOklab(rgb1, rgb2, weight2) {
  const [L1, C1, h1] = srgbToOklch(rgb1);
  const [L2, C2, h2] = srgbToOklch(rgb2);
  const weight1 = 1 - weight2;
  const L = L1 * weight1 + L2 * weight2;
  const A = C1 * Math.cos(h1) * weight1 + C2 * Math.cos(h2) * weight2;
  const B = C1 * Math.sin(h1) * weight1 + C2 * Math.sin(h2) * weight2;
  return oklchToSrgb(L, Math.hypot(A, B), Math.atan2(B, A));
}

function parseTokens(css) {
  // Use the primary rule block (`:root` or `[data-theme="..."]`) so scoped overrides do not shadow base values.
  const firstBlock = css.match(/(?::root|\[data-theme=["'][^"']+["']\])\s*\{([^}]*)\}/);
  assert.ok(firstBlock, "expected root or data-theme block");
  const out = {};
  for (const match of firstBlock[1].matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/g)) {
    out[match[1]] = match[2].trim();
  }
  return out;
}

function resolveColor(value, seedHex) {
  if (value.startsWith("#")) return hexToRgb(value);
  const match = value.match(/^oklch\(from var\(--tabrow-seed\)\s+([\d.]+)\s+calc\(c \* ([\d.]+)\)\s+h\)$/);
  if (match) {
    const [, C, h] = srgbToOklch(hexToRgb(seedHex));
    return oklchToSrgb(Number(match[1]), C * Number(match[2]), h);
  }
  throw new Error(`Unsupported color expression in theme token: ${value}`);
}

const { TABROW_COLOR_PRESETS } = await import("../../lib/prefs/appearance/theme-config.ts");

describe("DATA-03 / OVLY-16 / OVLY-09 / BROW-05: WCAG AA theme tokens & PDF tokens", () => {
  test("all light themes meet >= 4.5:1 WCAG AA contrast for warning, success, and destructive badges/buttons", () => {
    const lightThemes = ["light", "beige-light", "custom-light", "aurora-light", "vivid-light"];
    for (const id of lightThemes) {
      const tokens = parseTokens(read(`app/styles/themes/${id}.css`));
      const seeds = id === "vivid-light" ? [...TABROW_COLOR_PRESETS] : ["#3d475c"];
      const warn = hexToRgb(tokens["--warning-soft"]);
      const succ = hexToRgb(tokens["--success-soft"]);
      const red = hexToRgb(tokens["--accent-red"]);

      for (const seed of seeds) {
        for (const surfaceKey of ["--bg-primary", "--bg-secondary", "--bg-tertiary", "--bg-input"]) {
          const bg = resolveColor(tokens[surfaceKey], seed);
          const warnRatio = contrastRatio(warn, compositeOver(warn, bg, 0.16));
          const succRatio = contrastRatio(succ, compositeOver(succ, bg, 0.16));
          const redRatio = contrastRatio(red, compositeOver(red, bg, 0.10));

          assert.ok(
            warnRatio >= 4.5,
            `${id}(${seed}) warning badge on ${surfaceKey}: ${warnRatio.toFixed(2)}:1 < 4.5:1`,
          );
          assert.ok(
            succRatio >= 4.5,
            `${id}(${seed}) success badge on ${surfaceKey}: ${succRatio.toFixed(2)}:1 < 4.5:1`,
          );
          assert.ok(
            redRatio >= 4.5,
            `${id}(${seed}) destructive badge/button on ${surfaceKey}: ${redRatio.toFixed(2)}:1 < 4.5:1`,
          );
        }
      }
    }
  });

  test("all dark themes meet >= 4.5:1 WCAG AA contrast for destructive buttons/badges, error toasts, and status badges", () => {
    const colorRoot = parseTokens(read("app/styles/design/color.css"));
    const darkThemes = ["fallback", "dark", "beige-dark", "aurora", "vivid"];
    for (const id of darkThemes) {
      const tokens = { ...colorRoot, ...parseTokens(read(`app/styles/themes/${id}.css`)) };
      const seeds = id === "vivid" ? [...TABROW_COLOR_PRESETS] : ["#3d475c"];
      const warn = hexToRgb(tokens["--warning-soft"]);
      const succ = hexToRgb(tokens["--success-soft"]);
      const red = hexToRgb(tokens["--accent-red"]);
      const dangerSoft = hexToRgb(tokens["--danger-soft"]);

      for (const seed of seeds) {
        const bgPrimary = resolveColor(tokens["--bg-primary"], seed);
        const bgSecondary = resolveColor(tokens["--bg-secondary"], seed);
        const bgTertiary = resolveColor(tokens["--bg-tertiary"], seed);
        const bgInput = resolveColor(tokens["--bg-input"], seed);
        const popover = mixOklab(bgInput, [255, 255, 255], 0.04);
        const alertFooter = compositeOver(bgTertiary, popover, 0.5);

        const surfaces = [
          ["--bg-primary", bgPrimary],
          ["--bg-secondary", bgSecondary],
          ["--bg-tertiary", bgTertiary],
          ["--bg-input", bgInput],
          ["alert-dialog-footer", alertFooter],
          ["--popover", popover],
        ];
        for (const [label, bg] of surfaces) {
          const destRatio = contrastRatio(red, compositeOver(red, bg, 0.15));
          const warnRatio = contrastRatio(warn, compositeOver(warn, bg, 0.16));
          const succRatio = contrastRatio(succ, compositeOver(succ, bg, 0.16));
          const toastRatio = contrastRatio(red, bg);
          const dangerSoftRatio = contrastRatio(dangerSoft, bg);

          assert.ok(
            destRatio >= 4.5,
            `${id}(${seed}) destructive@15% on ${label}: ${destRatio.toFixed(2)}:1 < 4.5:1`,
          );
          assert.ok(
            warnRatio >= 4.5,
            `${id}(${seed}) warning@16% on ${label}: ${warnRatio.toFixed(2)}:1 < 4.5:1`,
          );
          assert.ok(
            succRatio >= 4.5,
            `${id}(${seed}) success@16% on ${label}: ${succRatio.toFixed(2)}:1 < 4.5:1`,
          );
          assert.ok(
            toastRatio >= 4.5,
            `${id}(${seed}) error text on ${label}: ${toastRatio.toFixed(2)}:1 < 4.5:1`,
          );
          assert.ok(
            dangerSoftRatio >= 4.5,
            `${id}(${seed}) --danger-soft on ${label}: ${dangerSoftRatio.toFixed(2)}:1 < 4.5:1`,
          );
        }
      }
    }

    assert.match(read("components/ui/button.tsx"), /dark:bg-destructive\/15/);
    assert.match(read("components/ui/badge.tsx"), /dark:bg-destructive\/15/);
  });

  test("BROW-05: color.css defines light-dark PDF viewport well and theme-aware current thumbnail ring", () => {
    const colorCss = read("app/styles/design/color.css");
    assert.match(colorCss, /--pdf-viewport-bg:\s*light-dark\(#e9eaee,\s*#252527\);/);
    assert.match(colorCss, /--pdf-thumb-current:\s*var\(--accent-blue\);/);
  });
});

describe("OVLY-03 / OVLY-16: phone.css desktop overlay isolation and AlertDialog parity", () => {
  test("phone.css excludes [data-menu-overlay] from mobile menu, shortcut, input-zoom, and dialog overrides", () => {
    const css = read("app/styles/base/phone.css");
    assert.match(css, /html:not\(\[data-menu-overlay\]\)\s+:is\(\[role="menu"\],\s*\[role="listbox"\]\)\[data-state\]:not\(\[data-menu-overlay\] \*\)/);
    assert.match(css, /html:not\(\[data-menu-overlay\]\)\s+:is\(\[data-slot="menu-key"\],\s*\.menu-shortcut\):not\(\[data-menu-overlay\] \*\)\s*\{\s*display:\s*none;\s*\}/);
    assert.match(css, /html:not\(\[data-menu-overlay\]\)\s+body :is\(textarea,\s*input:not\([\s\S]*?:not\(\[data-menu-overlay\] \*\)\s*\{\s*font-size:\s*max\(16px,\s*1em\);/);
    // OVLY-16: mobile AlertDialog receives the same 22px padding and footer margins as Dialog.
    assert.match(css, /html:not\(\[data-menu-overlay\]\)\s+\[data-slot="alert-dialog-content"\]\s*\{\s*padding:\s*22px;/);
    assert.match(css, /html:not\(\[data-menu-overlay\]\)\s+\[data-slot="alert-dialog-content"\]\s+\[data-slot="alert-dialog-footer"\]\s*\{[^}]*margin-inline:\s*-22px;[^}]*margin-bottom:\s*-22px;/s);
  });
});

describe("SHL2-08 & PROD-01: MENU_PANEL clamping, DropdownMenu collisionPadding, and ManagePageHeader shrinking", () => {
  test("MENU_PANEL clamps to Radix available viewport height and DropdownMenu defaults collisionPadding=8", () => {
    const menuStyles = read("components/ui/menu/menu-styles.ts");
    assert.doesNotMatch(menuStyles, /\bmax-h-\[60vh\]/);
    assert.match(
      menuStyles,
      /max-h-\[min\(60vh,var\(--radix-dropdown-menu-content-available-height,var\(--radix-context-menu-content-available-height,var\(--radix-popover-content-available-height,var\(--radix-popper-available-height,60vh\)\)\)\)\)\]/,
    );

    const dropdown = read("components/ui/dropdown-menu.tsx");
    assert.equal(
      dropdown.match(/collisionPadding\s*=\s*8/g)?.length,
      2,
      "DropdownMenuContent and DropdownMenuSubContent must default collisionPadding=8",
    );
    assert.equal(
      dropdown.match(/collisionPadding=\{collisionPadding\}/g)?.length,
      2,
      "DropdownMenuContent and DropdownMenuSubContent must forward collisionPadding",
    );
  });

  test("ManagePageHeader .title shrinks cleanly with ellipsis on desktop and wraps with 8px row-gap on mobile", () => {
    const css = read("components/ui/manage-page.module.css");
    const titleRule = css.match(/^\.title\s*\{([^}]*)\}/m)?.[1] ?? "";
    assert.match(titleRule, /display:\s*block;/);
    assert.match(titleRule, /min-width:\s*0;/);
    assert.match(titleRule, /flex-shrink:\s*1;/);
    assert.match(titleRule, /overflow:\s*hidden;/);
    assert.match(titleRule, /text-overflow:\s*ellipsis;/);
    assert.match(titleRule, /white-space:\s*nowrap;/);
    assert.doesNotMatch(titleRule, /flex-shrink:\s*0;/);

    const mobileBlock = css.slice(css.indexOf("@media (max-width: 760px)"));
    assert.match(mobileBlock, /\.topbar\s*\{[^}]*row-gap:\s*8px;/s);
  });
});

// --- Rendered component behavior tests ---

const capturedSelectHandlers = {};
installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "@radix-ui/react-select": `
      import { createElement as h, forwardRef } from "react";
      const capture = globalThis.__r2w1SelectHandlers;
      export const Root = ({ children }) => h("div", { "data-mock-select": "" }, children);
      export const Group = forwardRef((p, ref) => h("div", { ref, ...p }));
      export const Value = forwardRef((p, ref) => h("span", { ref, ...p }));
      export const Icon = ({ children }) => children;
      export const Trigger = forwardRef((p, ref) => h("button", { ref, type: "button", ...p }));
      export const Portal = ({ children }) => children;
      export const Viewport = forwardRef((p, ref) => h("div", { ref, ...p }));
      export const ScrollUpButton = forwardRef((p, ref) => h("div", { ref, ...p }));
      export const ScrollDownButton = forwardRef((p, ref) => h("div", { ref, ...p }));
      export const Label = forwardRef((p, ref) => h("div", { ref, ...p }));
      export const Item = forwardRef((p, ref) => h("div", { ref, role: "option", ...p }));
      export const ItemText = ({ children }) => h("span", null, children);
      export const ItemIndicator = ({ children }) => h("span", null, children);
      export const Separator = forwardRef((p, ref) => h("hr", { ref, ...p }));
      export const Content = forwardRef(({ onCloseAutoFocus, onEscapeKeyDown, onKeyDownCapture, onPointerDownCapture, onPointerDownOutside, children, ...rest }, ref) => {
        Object.assign(capture, { onCloseAutoFocus, onEscapeKeyDown, onKeyDownCapture, onPointerDownCapture, onPointerDownOutside });
        return h("div", { ref, ...rest }, children);
      });
    `,
    "@radix-ui/react-alert-dialog": `
      import { createElement as h, forwardRef } from "react";
      export const Root = ({ open = true, children }) => (open ? h("div", { "data-mock-alert": "" }, children) : null);
      export const Trigger = forwardRef((p, ref) => h("button", { ref, ...p }));
      export const Portal = ({ children }) => children;
      export const Overlay = forwardRef((p, ref) => h("div", { ref, ...p }));
      export const Content = forwardRef(({ onOpenAutoFocus, ...p }, ref) => h("div", { ref, role: "alertdialog", ...p }));
      export const Title = forwardRef((p, ref) => h("h2", { ref, ...p }));
      export const Description = forwardRef((p, ref) => h("p", { ref, ...p }));
      export const Action = forwardRef((p, ref) => h("button", { ref, type: "button", ...p }));
      export const Cancel = forwardRef((p, ref) => h("button", { ref, type: "button", ...p }));
    `,
  },
});
installDom();
globalThis.__r2w1SelectHandlers = capturedSelectHandlers;

const { createElement: h } = await import("react");
const { Select, SelectTrigger, SelectContent, SelectItem } = await import("../../components/ui/select.tsx");
const { ConfirmDialog } = await import("../../components/ui/confirm-dialog.tsx");
const { ProviderIcon } = await import("../../components/settings/providers/icons/provider-icon.tsx");

function makeEvent(extra = {}) {
  return {
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
    ...extra,
  };
}

describe("DATA-02: SelectContent keyboard focus recovery", () => {
  test("restores trigger focus on Escape, Enter, and Space while preventing stray focus on pointer closes", async () => {
    const view = await render(
      h(
        Select,
        null,
        h(SelectTrigger, null, "Choose"),
        h(SelectContent, null, h(SelectItem, { value: "en" }, "English")),
      ),
    );

    // 1) Escape via onEscapeKeyDown -> do NOT preventDefault in onCloseAutoFocus (focus returns to trigger)
    capturedSelectHandlers.onEscapeKeyDown(makeEvent({ key: "Escape" }));
    const escClose = makeEvent();
    capturedSelectHandlers.onCloseAutoFocus(escClose);
    assert.equal(escClose.defaultPrevented, false, "Escape close must allow Radix to restore trigger focus");

    // 2) Enter via onKeyDownCapture -> do NOT preventDefault
    capturedSelectHandlers.onKeyDownCapture(makeEvent({ key: "Enter" }));
    const enterClose = makeEvent();
    capturedSelectHandlers.onCloseAutoFocus(enterClose);
    assert.equal(enterClose.defaultPrevented, false, "Enter close must allow Radix to restore trigger focus");

    // 3) Space via onKeyDownCapture -> do NOT preventDefault
    capturedSelectHandlers.onKeyDownCapture(makeEvent({ key: " " }));
    const spaceClose = makeEvent();
    capturedSelectHandlers.onCloseAutoFocus(spaceClose);
    assert.equal(spaceClose.defaultPrevented, false, "Space close must allow Radix to restore trigger focus");

    // 4) Pointer click inside after a key press -> resets flag and prevents stray focus
    capturedSelectHandlers.onKeyDownCapture(makeEvent({ key: " " }));
    capturedSelectHandlers.onPointerDownCapture(makeEvent());
    const pointerClose = makeEvent();
    capturedSelectHandlers.onCloseAutoFocus(pointerClose);
    assert.equal(pointerClose.defaultPrevented, true, "Pointer close must still suppress stray trigger focus");

    // 5) Pointer click outside -> prevents stray focus
    capturedSelectHandlers.onPointerDownOutside(makeEvent());
    const outsideClose = makeEvent();
    capturedSelectHandlers.onCloseAutoFocus(outsideClose);
    assert.equal(outsideClose.defaultPrevented, true, "Outside pointer close must suppress stray trigger focus");

    await view.unmount();
  });
});

describe("OVLY-16: AlertDialog / ConfirmDialog alignment and 3-button footer order", () => {
  test("ConfirmDialog left-aligns header, keeps 16px mobile gutter, and orders 3-button footer cleanly", async () => {
    const view = await render(
      h(ConfirmDialog, {
        title: "Save changes?",
        description: "Unsaved changes will be lost.",
        alternateLabel: "Don't Save",
        cancelLabel: "Cancel",
        confirmLabel: "Save",
        onAlternate: () => {},
        onConfirm: () => {},
        onCancel: () => {},
      }),
    );

    const content = view.container.querySelector('[data-slot="alert-dialog-content"]');
    assert.ok(content);
    assert.match(content.className, /max-w-\[calc\(100%-2rem\)\]/);
    assert.match(content.className, /data-\[size=default\]:sm:max-w-sm/);

    const header = view.container.querySelector('[data-slot="alert-dialog-header"]');
    assert.ok(header);
    assert.match(header.className, /\bplace-items-start\b/);
    assert.match(header.className, /\btext-left\b/);
    assert.doesNotMatch(header.className, /\btext-center\b/);

    const footer = view.container.querySelector('[data-slot="alert-dialog-footer"]');
    const buttons = [...footer.querySelectorAll("button")];
    assert.deepEqual(
      buttons.map((btn) => btn.textContent),
      ["Don't Save", "Cancel", "Save"],
      "Desktop left-to-right order matches macOS: Alternate | Cancel | Confirm",
    );
    assert.match(buttons[0].className, /\bsm:mr-auto\b/, "Alternate separates to the left on desktop");
    assert.equal(buttons[0].dataset.variant, "elevated");
    assert.match(buttons[1].className, /\border-first\b/, "Cancel anchors at bottom in mobile flex-col-reverse");
    assert.match(buttons[1].className, /\bsm:order-none\b/, "Cancel returns to natural slot before Confirm on desktop");
    assert.equal(buttons[1].dataset.variant, "elevated");
    assert.equal(buttons[2].dataset.variant, "default");

    await view.unmount();
  });
});

describe("DATA-10: ProviderIcon eager loading for local SVG icons", () => {
  test("ProviderIcon defaults to eager loading (no loading=lazy) while supporting explicit opt-in lazy", async () => {
    const eagerView = await render(h(ProviderIcon, { id: "anthropic", size: 20 }));
    const eagerImg = eagerView.container.querySelector("img");
    assert.ok(eagerImg, "expected non-mono provider SVG img");
    assert.equal(eagerImg.getAttribute("src"), "/images/providers/claude-color.svg");
    assert.equal(eagerImg.getAttribute("loading"), null, "ProviderIcon must load local SVGs eagerly by default");
    await eagerView.unmount();

    const dualView = await render(h(ProviderIcon, { id: "codex", size: 20 }));
    const dualImgs = [...dualView.container.querySelectorAll("img")];
    assert.equal(dualImgs.length, 2, "dual-theme provider renders light and dark SVG imgs");
    for (const img of dualImgs) {
      assert.equal(img.getAttribute("loading"), null, "dual-theme ProviderIcon imgs must load eagerly by default");
    }
    await dualView.unmount();

    const lazyView = await render(h(ProviderIcon, { id: "anthropic", size: 20, lazy: true }));
    const lazyImg = lazyView.container.querySelector("img");
    assert.ok(lazyImg);
    assert.equal(lazyImg.getAttribute("loading"), "lazy", "Explicit lazy opt-in remains available");
    await lazyView.unmount();
  });
});
