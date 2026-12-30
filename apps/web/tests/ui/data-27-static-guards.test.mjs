// Focused unit tests for DATA-27 static guard expansions:
// 1. Repo-wide menu-row auto-discovery (check-menu-rows.mjs)
// 2. Retired/undefined CSS variable & resting bg-accent guards (check-design-tokens.mjs)
// 3. Disallowed :hover elevation motion guard (check-design-tokens.mjs)
// 4. WCAG 2.1 AA semantic theme contrast guard across all 10 themes + vivid presets (check-theme-contract.mjs)
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import {
  auditMenuRowSource,
  discoverMenuFiles,
  runMenuRowsCheck,
} from "../../scripts/ui/check-menu-rows.mjs";
import {
  checkDesignTokensInFile,
  checkHoverMotion,
  runDesignTokensCheck,
} from "../../scripts/ui/check-design-tokens.mjs";
import {
  checkAllThemeContrasts,
  evaluateThemeContrast,
  parseThemeTokens,
  resolveThemeColor,
} from "../../scripts/settings/check-theme-contract.mjs";

const webRoot = join(dirname(fileURLToPath(import.meta.url)), "../..");

describe("DATA-27: check-menu-rows repo-wide auto-discovery", () => {
  test("discovers menu surfaces across components/** and app/** including newly audited files", () => {
    const discovered = discoverMenuFiles(webRoot);
    assert.ok(discovered.length >= 35, `expected >= 35 discovered menu files, got ${discovered.length}`);
    assert.ok(discovered.includes("components/settings/providers/status/provider-card.tsx"));
    assert.ok(discovered.includes("components/user-menu-footer.tsx"));
    assert.ok(discovered.includes("components/center-tabs/browser/bookmark-bar.tsx"));
    assert.ok(discovered.includes("components/files/preview/toolbar/preview-toolbar.tsx"));
    assert.ok(discovered.includes("app/menu-overlay/main-menu/page.tsx"));
    assert.ok(discovered.every((file) => !file.startsWith("components/ui/")));
    assert.ok(discovered.every((file) => !file.includes(".test.")));
  });

  test("flags raw DropdownMenuItem without MenuRow, SHORTCUT class usage, and hardcoded Mac ⌘", () => {
    const missingRow = auditMenuRowSource(
      "components/example/bad-menu.tsx",
      `<DropdownMenuItem className={MENU_ITEM_STATES}>Plain label</DropdownMenuItem>`,
    );
    assert.equal(missingRow.length, 1);
    assert.match(missingRow[0], /without MenuRow/);

    const shortcutClass = auditMenuRowSource(
      "components/example/shortcut-menu.tsx",
      `<DropdownMenuItem><MenuRow label="Copy" /><span className={SHORTCUT}>C</span></DropdownMenuItem>`,
    );
    assert.equal(shortcutClass.length, 1);
    assert.match(shortcutClass[0], /className=\{SHORTCUT\}/);

    const hardcodedMac = auditMenuRowSource(
      "components/example/mac-key.tsx",
      `<DropdownMenuItem><MenuRow label="Copy" /><span>⌘C</span></DropdownMenuItem>`,
    );
    assert.equal(hardcodedMac.length, 1);
    assert.match(hardcodedMac[0], /writes ⌘ by hand/);

    const validRow = auditMenuRowSource(
      "components/example/good-menu.tsx",
      `<DropdownMenuItem className={MENU_ITEM_STATES}><MenuRow glyph="copy" label="Copy" keys={{ key: "C", mod: true }} /></DropdownMenuItem>`,
    );
    assert.deepEqual(validRow, []);

    const validTwoLine = auditMenuRowSource(
      "components/example/two-line.tsx",
      `<ContextMenuItem><MenuOptionContent label="Fork" description="Start a branch" /></ContextMenuItem>`,
    );
    assert.deepEqual(validTwoLine, []);
  });

  test("passes cleanly on the real repository", () => {
    const audited = runMenuRowsCheck(webRoot);
    assert.ok(audited.length >= 35);
  });
});

describe("DATA-27: retired/undefined CSS variables & resting bg-accent guard", () => {
  test("catches retired/undefined tokens, exact --text, shadcn --muted-foreground, and resting bg-accent", () => {
    const badCss = [
      ".err { color: var(--status-error); }",
      ".box { border-color: var(--border-active); background: var(--bg-subtle); }",
      ".sub { border-color: var(--border-subtle); color: var(--text); }",
      ".dlg { z-index: var(--z-modal); background: var(--overlay-backdrop); height: var(--ui-input-h); }",
      ".meta { color: var(--muted-foreground); }",
    ].join("\n");
    const cssFindings = checkDesignTokensInFile("components/example/bad.module.css", badCss);
    assert.ok(cssFindings.some((m) => m.includes("--status-error")));
    assert.ok(cssFindings.some((m) => m.includes("--border-active")));
    assert.ok(cssFindings.some((m) => m.includes("--border-subtle")));
    assert.ok(cssFindings.some((m) => m.includes("--bg-subtle")));
    assert.ok(cssFindings.some((m) => m.includes("undefined --text")));
    assert.ok(cssFindings.some((m) => m.includes("--z-modal")));
    assert.ok(cssFindings.some((m) => m.includes("--overlay-backdrop")));
    assert.ok(cssFindings.some((m) => m.includes("--ui-input-h")));
    assert.ok(cssFindings.some((m) => m.includes("--muted-foreground")));

    // Valid --text-* tokens must NOT trigger exact --text false positives.
    const validCss = ".ok { color: var(--text-primary); border-color: var(--border-light); background: var(--bg-secondary); }";
    assert.deepEqual(checkDesignTokensInFile("components/example/good.module.css", validCss), []);

    // Resting bg-accent outside components/ui is flagged, while hover:bg-accent and bg-accent-blue/10 are allowed.
    const badProgress = `<div className="h-1.5 rounded-full bg-accent" />`;
    const progressFindings = checkDesignTokensInFile("components/example/progress.tsx", badProgress);
    assert.ok(progressFindings.some((m) => m.includes("resting bg-accent")));

    const goodStates = `<button className="hover:bg-accent focus-visible:bg-accent data-[highlighted]:bg-accent bg-accent-blue/10" />`;
    assert.deepEqual(checkDesignTokensInFile("components/example/good-states.tsx", goodStates), []);
  });
});

describe("DATA-27: disallowed :hover elevation motion guard (surface-system.html:245)", () => {
  test("flags CSS :hover translateY/scale and Tailwind hover:translate-y / hover:scale while allowing translateY(0)", () => {
    const badCss = [
      ".card:hover { transform: translateY(-1px); }",
      ".chip:hover { transform: scale(1.05); }",
    ].join("\n");
    const findings = checkHoverMotion("components/example/card.module.css", badCss);
    assert.equal(findings.length, 2);
    assert.match(findings[0], /:hover translateY\(-1px\)/);
    assert.match(findings[1], /:hover scale\(1\.05\)/);

    // Reveal-to-rest translateY(0) and identity scale(1) are permitted.
    const restRevealCss = [
      ".row:hover .actions { opacity: 1; transform: translateY(0); }",
      ".item:hover { transform: scale(1); }",
    ].join("\n");
    assert.deepEqual(checkHoverMotion("components/example/reveal.module.css", restRevealCss), []);

    // Tailwind utility hover motion is caught on TSX lines (and skipped in comments).
    const badTsx = [
      "// hover:-translate-y-1 in a comment is ignored",
      `<div className="hover:-translate-y-0.5 transition-transform" />`,
      `<div className="hover:scale-105 transition-transform" />`,
    ].join("\n");
    const tsxFindings = checkHoverMotion("components/example/card.tsx", badTsx);
    assert.equal(tsxFindings.length, 2);
    assert.match(tsxFindings[0], /hover translate-y/);
    assert.match(tsxFindings[1], /hover scale/);

    const goodTsx = `<div className="hover:translate-y-0 hover:scale-100 hover:bg-bg-hover" />`;
    assert.deepEqual(checkHoverMotion("components/example/good.tsx", goodTsx), []);
  });

  test("full check-design-tokens passes cleanly on the real repository", () => {
    runDesignTokensCheck(webRoot);
  });
});

describe("DATA-27: WCAG 2.1 AA semantic theme contrast guard", () => {
  test("passes across all 10 theme files and all 15 vivid/vivid-light presets", () => {
    const result = checkAllThemeContrasts(webRoot);
    assert.equal(result.count, 10);
    assert.ok(result.presets >= 15);
    assert.deepEqual(result.failures, []);
  });

  test("preserves visible soft theme tint in vivid-light default slate-blue while keeping neutral gray un-tinted", () => {
    const colorRoot = parseThemeTokens(readFileSync(join(webRoot, "app/styles/design/color.css"), "utf8"));
    const vividLight = {
      ...colorRoot,
      ...parseThemeTokens(readFileSync(join(webRoot, "app/styles/themes/vivid-light.css"), "utf8")),
    };
    const light = {
      ...colorRoot,
      ...parseThemeTokens(readFileSync(join(webRoot, "app/styles/themes/light.css"), "utf8")),
    };
    const [vr, vg, vb] = resolveThemeColor(vividLight["--user-msg-bg"], vividLight, "#3d475c");
    assert.ok(vb - vr >= 24 && vb > vg, `vivid-light default #3d475c must resolve to soft blue, got rgb(${vr},${vg},${vb})`);
    const [lr, lg, lb] = resolveThemeColor(light["--user-msg-bg"], light);
    assert.ok(lb - lr >= 24 && lb > lg, `light theme must resolve to soft blue, got rgb(${lr},${lg},${lb})`);
    const [gr, gg, gb] = resolveThemeColor(vividLight["--user-msg-bg"], vividLight, "#474747");
    assert.ok(Math.max(gr, gg, gb) - Math.min(gr, gg, gb) <= 2, `vivid-light neutral #474747 must stay neutral, got rgb(${gr},${gg},${gb})`);
  });

  test("catches synthetic WCAG contrast regressions in light, dark, and vivid oklch themes", () => {
    const colorRoot = parseThemeTokens(readFileSync(join(webRoot, "app/styles/design/color.css"), "utf8"));
    const lightBase = {
      ...colorRoot,
      ...parseThemeTokens(readFileSync(join(webRoot, "app/styles/themes/beige-light.css"), "utf8")),
    };
    const darkBase = {
      ...colorRoot,
      ...parseThemeTokens(readFileSync(join(webRoot, "app/styles/themes/dark.css"), "utf8")),
    };

    // Regress light warning-soft back to pre-Wave-1 low-contrast amber (#b98f3d -> 2.53:1).
    const regressedLight = evaluateThemeContrast({
      id: "beige-light",
      mode: "light",
      tokens: { ...lightBase, "--warning-soft": "#b98f3d", "--success-soft": "#5f8a67" },
    });
    assert.ok(regressedLight.some((m) => m.includes("--warning-soft@16%")), "must flag low-contrast light warning badge");
    assert.ok(regressedLight.some((m) => m.includes("--success-soft@16%")), "must flag low-contrast light success badge");

    // Regress dark destructive/accent-red back to pre-Wave-1 dark red (#c24e42 -> 3.8:1) and dim muted ink.
    const regressedDark = evaluateThemeContrast({
      id: "dark",
      mode: "dark",
      tokens: { ...darkBase, "--accent-red": "#c24e42", "--danger-soft": "#d06a5f", "--text-muted": "#444444" },
    });
    assert.ok(regressedDark.some((m) => m.includes("destructive@15%")), "must flag low-contrast dark destructive badge/button");
    assert.ok(regressedDark.some((m) => m.includes("--danger-soft")), "must flag low-contrast dark danger-soft");
    assert.ok(regressedDark.some((m) => m.includes("--text-muted")), "must flag washed-out muted ink");
  });
});
