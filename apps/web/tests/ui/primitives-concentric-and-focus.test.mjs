import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({ stubs: { "@/lib/i18n": STUBS.i18n } });
installDom();

const root = join(dirname(fileURLToPath(import.meta.url)), "../..");
const read = (path) => readFileSync(join(root, path), "utf8");

const { createElement: h } = await import("react");
const { simpleSelectTriggerClass, SELECT_TRIGGER } = await import("../../components/ui/select.tsx");
const { MENU_PANEL, itemCls } = await import("../../components/ui/menu/menu-styles.ts");
const { Badge } = await import("../../components/ui/badge.tsx");
const {
  DelayedLoading,
  DEFAULT_LOADING_DELAY_MS,
  SkeletonBlock,
  SkeletonLine,
  SkeletonRowList,
} = await import("../../components/ui/delayed-skeleton.tsx");

describe("concentric radii and shared control contracts (SET-04 / CC-03)", () => {
  test("Input, Textarea, and SelectTrigger all align to rounded-md (8px)", () => {
    assert.match(read("components/ui/input.tsx"), /\brounded-md\b/);
    assert.doesNotMatch(read("components/ui/input.tsx"), /\brounded-lg\b/);

    assert.match(read("components/ui/textarea.tsx"), /\brounded-md\b/);
    assert.doesNotMatch(read("components/ui/textarea.tsx"), /\brounded-lg\b/);

    assert.match(SELECT_TRIGGER, /\brounded-md\b/);
    assert.doesNotMatch(SELECT_TRIGGER, /\brounded-lg\b/);
  });

  test("MENU_PANEL and SelectContent use rounded-xl (12px) concentric with p-1 (4px) + rounded-md (8px) rows", () => {
    assert.match(MENU_PANEL, /\brounded-xl\b/);
    assert.match(MENU_PANEL, /\bp-1\b/);
    assert.match(itemCls(false), /\brounded-md\b/);

    const selectSrc = read("components/ui/select.tsx");
    assert.match(selectSrc, /data-slot="select-content"[\s\S]*?\brounded-xl\b/);
    assert.match(selectSrc, /data-slot="select-group"[\s\S]*?\bp-1\b/);
    assert.match(selectSrc, /data-slot="select-item"[\s\S]*?\brounded-md\b/);
  });

  test("SecretInput, Dialog close button, and CommandInput follow concentric corner geometry", () => {
    const secretSrc = read("components/ui/secret-input.tsx");
    assert.match(secretSrc, /right-\[3px\][\s\S]*?\brounded-xs\b/);

    const dialogSrc = read("components/ui/dialog.tsx");
    assert.match(dialogSrc, /data-slot="dialog-close"[\s\S]*?\btop-1 right-1\b/);

    const cmdSrc = read("components/ui/command.tsx");
    assert.match(cmdSrc, /data-command-dialog=""/);
    assert.doesNotMatch(cmdSrc, /data-slot="command-input-wrapper"\s+className="p-1/);
    assert.match(cmdSrc, /data-slot="input-group"[\s\S]*?\brounded-md!/);
    assert.doesNotMatch(cmdSrc, /in-data-\[slot=dialog-content\]:rounded-lg!/);
  });

  test("opened popups, menus, selects, command palette, and dialogs share emphasised --popover-shadow with no hover jump", () => {
    const shadcnCss = read("app/styles/design/shadcn.css");
    assert.match(shadcnCss, /--popover-shadow:\s*var\(--composer-shadow-focus\);/);

    for (const file of [
      "components/ui/popover.tsx",
      "components/ui/menu/menu-styles.ts",
      "components/ui/select.tsx",
      "components/ui/command.tsx",
    ]) {
      const src = read(file);
      assert.match(src, /shadow-\(--popover-shadow\)/, `${file} should use --popover-shadow`);
      assert.doesNotMatch(src, /hover:shadow-\(--popover-shadow-hover\)/, `${file} should not jump shadow on hover`);
    }

    for (const file of ["components/ui/dialog.tsx", "components/ui/alert-dialog.tsx"]) {
      assert.match(read(file), /shadow-\(--popover-shadow\)/, `${file} should carry --popover-shadow`);
    }
  });
});

describe("SimpleSelect width contract (CC-01 / TASK-10 / ABIL-04)", () => {
  test("default size caps to max-w-48 only when caller omits an explicit width utility", () => {
    const plain = simpleSelectTriggerClass("default");
    assert.match(plain, /\bw-full\b/);
    assert.match(plain, /\bmax-w-48\b/);

    const shrinkOnly = simpleSelectTriggerClass("default", "shrink-0");
    assert.match(shrinkOnly, /\bw-full\b/);
    assert.match(shrinkOnly, /\bmax-w-48\b/);
    assert.match(shrinkOnly, /\bshrink-0\b/);

    const explicitMaxNone = simpleSelectTriggerClass("default", "max-w-none");
    assert.match(explicitMaxNone, /\bw-full\b/);
    assert.match(explicitMaxNone, /\bmax-w-none\b/);
    assert.doesNotMatch(explicitMaxNone, /\bmax-w-48\b/);

    const explicitMaxCustom = simpleSelectTriggerClass("default", "max-w-[190px]");
    assert.match(explicitMaxCustom, /\bw-full\b/);
    assert.match(explicitMaxCustom, /\bmax-w-\[190px\]/);
    assert.doesNotMatch(explicitMaxCustom, /\bmax-w-48\b/);
  });

  test("explicit w-* overrides lift the max-w-48 cap cleanly", () => {
    const full = simpleSelectTriggerClass("default", "w-full");
    assert.match(full, /\bw-full\b/);
    assert.doesNotMatch(full, /\bmax-w-48\b/);

    const fullMono = simpleSelectTriggerClass("default", "w-full font-mono");
    assert.match(fullMono, /\bw-full\b/);
    assert.match(fullMono, /\bfont-mono\b/);
    assert.doesNotMatch(fullMono, /\bmax-w-48\b/);

    const autoCapped = simpleSelectTriggerClass("default", "w-auto min-w-40 max-w-64");
    assert.match(autoCapped, /\bw-auto\b/);
    assert.match(autoCapped, /\bmax-w-64\b/);
    assert.doesNotMatch(autoCapped, /\bmax-w-48\b/);
    assert.doesNotMatch(autoCapped, /\bw-full\b/);

    const fixed = simpleSelectTriggerClass("default", "w-64");
    assert.match(fixed, /\bw-64\b/);
    assert.doesNotMatch(fixed, /\bmax-w-48\b/);

    const small = simpleSelectTriggerClass("sm");
    assert.doesNotMatch(small, /\bw-full\b/);
    assert.doesNotMatch(small, /\bmax-w-48\b/);
  });
});

describe("mobile dialog padding and keyboard focus rings (CC-04 / SET-16)", () => {
  test("phone.css excludes CommandDialog from 22px padding and aligns dialog-footer margins", () => {
    const css = read("app/styles/base/phone.css");
    assert.match(css, /\[data-slot="dialog-content"\]:not\(\[data-command-dialog\]\)[^{]*\{\s*padding:\s*22px;/);
    assert.match(
      css,
      /\[data-slot="dialog-footer"\][^{]*\{[^}]*margin-inline:\s*-22px;[^}]*margin-bottom:\s*-22px;[^}]*border-bottom-left-radius:\s*var\(--phone-dialog-radius\);[^}]*border-bottom-right-radius:\s*var\(--phone-dialog-radius\);/s,
    );
  });

  test("focus.css limits outline suppression to :focus:not(:focus-visible) and restores 1.5px --focus-ring on :focus-visible", () => {
    const css = read("app/styles/base/focus.css");
    for (const selector of [
      'button:focus:not([role="tab"]):not(:focus-visible)',
      '[role="combobox"]:focus:not(:focus-visible)',
      '[role="switch"]:focus:not(:focus-visible)',
      '[role="checkbox"]:focus:not(:focus-visible)',
      '[role="radio"]:focus:not(:focus-visible)',
      '[data-slot="tabs-trigger"]:focus:not(:focus-visible)',
    ]) {
      assert.ok(css.includes(selector), `expected ${selector} in focus.css`);
    }
    assert.match(
      css,
      /\[role="switch"\]:focus-visible[\s\S]*?outline:\s*1\.5px solid var\(--focus-ring\);/,
    );
    assert.doesNotMatch(css, /filter:\s*brightness\(1\.08\)/);
  });
});

describe("Badge status variants and DelayedLoading primitive (SET-14 / CC-10)", () => {
  test("Badge supports semantic status variants including muted and destructive with optional dot", async () => {
    const view = await render(
      h(
        "div",
        null,
        h(Badge, { variant: "success", dot: true }, "Ready"),
        h(Badge, { variant: "warning", dot: true }, "Restart required"),
        h(Badge, { variant: "destructive", dot: true }, "Failed"),
        h(Badge, { variant: "muted", dot: true }, "Idle"),
        h(Badge, { variant: "outline" }, "v1.0"),
      ),
    );
    const badges = [...view.container.querySelectorAll('[data-slot="badge"]')];
    assert.equal(badges.length, 5);
    assert.deepEqual(
      badges.map((el) => el.dataset.variant),
      ["success", "warning", "destructive", "muted", "outline"],
    );
    assert.equal(badges.filter((el) => el.querySelector('[data-slot="badge-dot"]')).length, 4);
    assert.equal(badges[4].querySelector('[data-slot="badge-dot"]'), null);
    await view.unmount();
  });

  test("DelayedLoading stays invisible before delayMs, reveals after delayMs, and clears immediately when loading ends", async () => {
    assert.equal(DEFAULT_LOADING_DELAY_MS, 200);

    const view = await render(h(DelayedLoading, { loading: true, delayMs: 30, rows: 3, label: "Loading items" }));
    assert.equal(view.container.querySelector('[data-slot="delayed-loading"]'), null, "no flash before delay");

    await view.act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 60));
    });
    const host = view.container.querySelector('[data-slot="delayed-loading"]');
    assert.ok(host, "skeleton appears after delayMs");
    assert.equal(host.getAttribute("role"), "status");
    assert.equal(host.getAttribute("aria-busy"), "true");
    assert.equal(host.getAttribute("aria-label"), "Loading items");
    assert.equal(host.querySelectorAll('[data-slot="skeleton-line"]').length, 6, "3 rows x 2 lines");
    assert.match(host.querySelector('[data-slot="skeleton-line"]').className, /motion-reduce:animate-none/);

    await view.rerender(h(DelayedLoading, { loading: false, delayMs: 30, rows: 3 }));
    assert.equal(view.container.querySelector('[data-slot="delayed-loading"]'), null, "clears immediately once loaded");
    await view.unmount();
  });

  test("DelayedLoading stays silent (no role=status) when label is omitted and accepts custom skeleton children", async () => {
    const view = await render(
      h(
        DelayedLoading,
        { loading: true, delayMs: 0 },
        h(SkeletonBlock, { className: "h-12" }),
        h(SkeletonLine, { className: "w-1/2" }),
        h(SkeletonRowList, { count: 2, compact: true }),
      ),
    );
    const host = view.container.querySelector('[data-slot="delayed-loading"]');
    assert.ok(host);
    assert.equal(host.getAttribute("role"), null);
    assert.equal(host.getAttribute("aria-hidden"), "true");
    assert.ok(host.querySelector('[data-slot="skeleton-block"]'));
    assert.equal(host.querySelectorAll('[data-slot="skeleton-row-list"] [data-slot="skeleton-line"]').length, 2);
    await view.unmount();
  });
});
