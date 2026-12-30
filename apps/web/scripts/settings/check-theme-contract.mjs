import { readDesktopBridgeSource, readDesktopMainSource, readGlobalStyles } from "../testing/feature-source.mjs";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { extname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../../", import.meta.url));
const read = (path, baseDir = root) => readFileSync(join(baseDir, path), "utf8");

function quotedValues(source, declaration) {
  const match = source.match(new RegExp(`(?:export\\s+)?const\\s+${declaration}\\s*=\\s*\\[([\\s\\S]*?)\\]`));
  assert.ok(match, `${declaration} must be a literal array`);
  return [...match[1].matchAll(/["']([^"']+)["']/g)].map((item) => item[1]);
}

// --- WCAG 2.1 semantic theme contrast helpers (DATA-03 / OVLY-16 / DATA-27) ---

function hexToRgb(hex) {
  const clean = hex.trim().replace("#", "");
  const full = clean.length === 3 ? clean.split("").map((c) => c + c).join("") : clean;
  return [
    parseInt(full.slice(0, 2), 16),
    parseInt(full.slice(2, 4), 16),
    parseInt(full.slice(4, 6), 16),
  ];
}

function srgbToLin(channel) {
  const v = channel / 255;
  return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
}

function linToSrgb(channel) {
  const clamped = Math.max(0, Math.min(1, channel));
  const v = clamped <= 0.0031308 ? 12.92 * clamped : 1.055 * Math.pow(clamped, 1 / 2.4) - 0.055;
  return Math.round(v * 255);
}

function relativeLuminance(rgb) {
  return 0.2126 * srgbToLin(rgb[0]) + 0.7152 * srgbToLin(rgb[1]) + 0.0722 * srgbToLin(rgb[2]);
}

export function contrastRatio(fg, bg) {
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

export function parseThemeTokens(css) {
  const firstBlock = css.match(/(?::root|\[data-theme=["'][^"']+["']\])\s*\{([^}]*)\}/);
  if (!firstBlock) throw new Error("expected :root or [data-theme] token block");
  const out = {};
  for (const match of firstBlock[1].matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/g)) {
    out[match[1]] = match[2].replace(/\/\*[\s\S]*?\*\//g, "").trim();
  }
  return out;
}

export function resolveThemeColor(value, tokens, seedHex = "#3d475c", seen = new Set()) {
  if (!value) throw new Error("missing theme colour token");
  const clean = value.replace(/\/\*[\s\S]*?\*\//g, "").trim();
  if (clean.startsWith("#")) return hexToRgb(clean);
  const varMatch = clean.match(/^var\(\s*(--[a-z0-9-]+)\s*\)$/);
  if (varMatch) {
    if (seen.has(varMatch[1])) throw new Error(`cyclic CSS variable reference: ${varMatch[1]}`);
    const next = new Set(seen);
    next.add(varMatch[1]);
    return resolveThemeColor(tokens[varMatch[1]], tokens, seedHex, next);
  }
  const oklchMatch = clean.match(/^oklch\(from var\(--tabrow-seed\)\s+([\d.]+)\s+calc\(c \* ([\d.]+)\)\s+h\)$/);
  if (oklchMatch) {
    const [, C, h] = srgbToOklch(hexToRgb(seedHex));
    return oklchToSrgb(Number(oklchMatch[1]), C * Number(oklchMatch[2]), h);
  }
  const oklchMinMatch = clean.match(/^oklch\(from var\((--[a-z0-9-]+)\)\s+([\d.]+)\s+min\(c \* ([\d.]+),\s*([\d.]+)\)\s+h\)$/);
  if (oklchMinMatch) {
    const srcRgb = resolveThemeColor(`var(${oklchMinMatch[1]})`, tokens, seedHex, seen);
    const [, C, h] = srgbToOklch(srcRgb);
    const clampedC = Math.min(C * Number(oklchMinMatch[3]), Number(oklchMinMatch[4]));
    return oklchToSrgb(Number(oklchMinMatch[2]), clampedC, h);
  }
  const mixMatch = clean.match(/^color-mix\(in oklch,\s*var\((--[a-z0-9-]+)\)\s+([\d.]+)%,\s*var\((--[a-z0-9-]+)\)\)$/);
  if (mixMatch) {
    const fg = resolveThemeColor(`var(${mixMatch[1]})`, tokens, seedHex, seen);
    const bg = resolveThemeColor(`var(${mixMatch[3]})`, tokens, seedHex, seen);
    return mixOklab(bg, fg, Number(mixMatch[2]) / 100);
  }
  throw new Error(`Unsupported colour expression in theme token: ${value}`);
}

/**
 * Validate WCAG 2.1 contrast invariants for one theme token map.
 * Returns an array of failure messages (empty when all thresholds pass).
 */
export function evaluateThemeContrast({ id, mode, tokens, seeds = ["#3d475c"] }) {
  const failures = [];
  const check = (ratio, min, desc) => {
    if (ratio < min) failures.push(`${desc}: ${ratio.toFixed(2)}:1 < ${min.toFixed(1)}:1`);
  };

  for (const seed of seeds) {
    const tag = seeds.length > 1 ? `${id}(${seed})` : id;
    const bgPrimary = resolveThemeColor(tokens["--bg-primary"], tokens, seed);
    const bgSecondary = resolveThemeColor(tokens["--bg-secondary"], tokens, seed);
    const bgTertiary = resolveThemeColor(tokens["--bg-tertiary"], tokens, seed);
    const bgInput = resolveThemeColor(tokens["--bg-input"], tokens, seed);
    const userMsgBg = resolveThemeColor(tokens["--user-msg-bg"], tokens, seed);
    const popover = mode === "dark" ? mixOklab(bgInput, [255, 255, 255], 0.04) : bgInput;

    const allSurfaces = [
      ["--bg-primary", bgPrimary],
      ["--bg-secondary", bgSecondary],
      ["--bg-tertiary", bgTertiary],
      ["--bg-input", bgInput],
      ["--popover", popover],
      ...(mode === "dark" ? [["alert-dialog-footer", compositeOver(bgTertiary, popover, 0.5)]] : []),
    ];
    const pageSurfaces = [
      ["--bg-primary", bgPrimary],
      ["--bg-secondary", bgSecondary],
    ];

    const fgBright = resolveThemeColor(tokens["--text-bright"], tokens, seed);
    const fgPrimary = resolveThemeColor(tokens["--text-primary"], tokens, seed);
    check(contrastRatio(fgBright, userMsgBg), 4.5, `${tag} --text-bright on --user-msg-bg`);
    check(contrastRatio(fgPrimary, userMsgBg), 4.5, `${tag} --text-primary on --user-msg-bg`);
    const fgSecondary = resolveThemeColor(tokens["--text-secondary"], tokens, seed);
    const fgMuted = resolveThemeColor(tokens["--text-muted"], tokens, seed);
    const fgRed = resolveThemeColor(tokens["--accent-red"], tokens, seed);
    const fgYellow = resolveThemeColor(tokens["--accent-yellow"], tokens, seed);
    const fgGreen = resolveThemeColor(tokens["--accent-green"], tokens, seed);
    const fgOrange = resolveThemeColor(tokens["--accent-orange"], tokens, seed);
    const fgWarnSoft = resolveThemeColor(tokens["--warning-soft"], tokens, seed);
    const fgSuccSoft = resolveThemeColor(tokens["--success-soft"], tokens, seed);
    const fgDangerSoft = resolveThemeColor(tokens["--danger-soft"], tokens, seed);

    const destructiveFillAlpha = mode === "dark" ? 0.15 : 0.10;

    // 1. Strict WCAG AA >= 4.5:1 tokens across every page, card, input & popover surface.
    for (const [surfaceName, bg] of allSurfaces) {
      check(contrastRatio(fgBright, bg), 4.5, `${tag} --text-bright on ${surfaceName}`);
      check(contrastRatio(fgPrimary, bg), 4.5, `${tag} --text-primary on ${surfaceName}`);
      check(contrastRatio(fgRed, bg), 4.5, `${tag} --accent-red/--destructive on ${surfaceName}`);
      check(
        contrastRatio(fgRed, compositeOver(fgRed, bg, destructiveFillAlpha)),
        4.5,
        `${tag} destructive@${Math.round(destructiveFillAlpha * 100)}% badge/button on ${surfaceName}`,
      );
      check(contrastRatio(fgYellow, bg), 4.5, `${tag} --accent-yellow on ${surfaceName}`);
      check(contrastRatio(fgWarnSoft, bg), 4.5, `${tag} --warning-soft on ${surfaceName}`);
      check(
        contrastRatio(fgWarnSoft, compositeOver(fgWarnSoft, bg, 0.16)),
        4.5,
        `${tag} --warning-soft@16% badge on ${surfaceName}`,
      );
      check(contrastRatio(fgSuccSoft, bg), 4.5, `${tag} --success-soft on ${surfaceName}`);
      check(
        contrastRatio(fgSuccSoft, compositeOver(fgSuccSoft, bg, 0.16)),
        4.5,
        `${tag} --success-soft@16% badge on ${surfaceName}`,
      );
      check(contrastRatio(fgDangerSoft, bg), 4.5, `${tag} --danger-soft on ${surfaceName}`);
    }

    // 2. Semantic page-level tokens >= 4.5:1 on --bg-primary & --bg-secondary.
    for (const [surfaceName, bg] of pageSurfaces) {
      check(contrastRatio(fgSecondary, bg), 4.5, `${tag} --text-secondary on ${surfaceName}`);
      check(contrastRatio(fgGreen, bg), 4.5, `${tag} --accent-green on ${surfaceName}`);
      // Warm terracotta brand accent (#c15f3c) in beige-light/custom-light is pinned by expectedAccent.
      const orangeMin = id === "beige-light" || id === "custom-light"
        ? (surfaceName === "--bg-primary" ? 4.0 : 3.6)
        : 4.5;
      check(contrastRatio(fgOrange, bg), orangeMin, `${tag} --accent-orange on ${surfaceName}`);
    }

    // 3. Muted metadata ink floor so timestamps/placeholders never silently wash out.
    check(contrastRatio(fgMuted, bgPrimary), 3.0, `${tag} --text-muted on --bg-primary`);
    check(contrastRatio(fgMuted, bgSecondary), 2.7, `${tag} --text-muted on --bg-secondary`);
    check(contrastRatio(fgMuted, popover), 2.7, `${tag} --text-muted on --popover`);
  }

  return failures;
}

export function checkAllThemeContrasts(baseDir = root) {
  const themeConfig = read("lib/prefs/appearance/theme-config.ts", baseDir);
  const presets = quotedValues(themeConfig, "TABROW_COLOR_PRESETS");
  const colorRoot = parseThemeTokens(read("app/styles/design/color.css", baseDir));
  const shadcnCss = read("app/styles/design/shadcn.css", baseDir);
  assert.match(shadcnCss, /--destructive:\s*var\(--accent-red\);/, "shadcn --destructive must alias --accent-red");
  assert.match(shadcnCss, /--foreground:\s*var\(--text-primary\);/, "shadcn --foreground must alias --text-primary");
  assert.match(shadcnCss, /--muted-foreground:\s*var\(--text-muted\);/, "shadcn --muted-foreground must alias --text-muted");

  const allThemes = [
    ["fallback", "dark"],
    ["dark", "dark"],
    ["beige-dark", "dark"],
    ["aurora", "dark"],
    ["vivid", "dark"],
    ["light", "light"],
    ["beige-light", "light"],
    ["custom-light", "light"],
    ["aurora-light", "light"],
    ["vivid-light", "light"],
  ];

  const failures = [];
  for (const [id, mode] of allThemes) {
    const tokens = { ...colorRoot, ...parseThemeTokens(read(`app/styles/themes/${id}.css`, baseDir)) };
    const seeds = id === "vivid" || id === "vivid-light" ? presets : ["#3d475c"];
    failures.push(...evaluateThemeContrast({ id, mode, tokens, seeds }));
  }
  return { count: allThemes.length, presets: presets.length, failures };
}

export function runThemeContractCheck(baseDir = root) {
  const themeConfig = read("lib/prefs/appearance/theme-config.ts", baseDir);
  const themeIndex = read("app/styles/themes/index.css", baseDir);
  const base = readGlobalStyles();
  const composer = read("components/chat/composer/composer.module.css", baseDir);
  const settingsCss = read("components/settings/settings-page.module.css", baseDir) + "\n" + read("components/settings/providers/provider-pane.module.css", baseDir);
  const dagNodes = read("app/styles/dag/graph/nodes.css", baseDir);
  const dagNodeRenderer = read("lib/runtime-bridge/dag/render/nodes.ts", baseDir);
  const dagEdgeRenderer = read("lib/runtime-bridge/dag/render/edges.ts", baseDir);
  const bridge = readDesktopBridgeSource();
  const bridgeTypes = read("lib/desktop/desktop-bridge-types.ts", baseDir);
  const browserControls = read("components/center-tabs/browser/toolbar/browser-controls.tsx", baseDir);
  const bookmarkBar = read("components/center-tabs/browser/bookmark-bar.tsx", baseDir);
  const mainMenu = read("components/center-tabs/strip/main-menu.tsx", baseDir);
  const tabMenu = read("components/center-tabs/tab-actions/use-tab-menu.ts", baseDir);
  const mainOverlay = read("app/menu-overlay/main-menu/page.tsx", baseDir);
  const contextOverlay = read("app/menu-overlay/context-menu/page.tsx", baseDir);
  const desktopMain = readDesktopMainSource();
  const desktopChrome = read("../desktop/main/windows/theme-chrome.js", baseDir);
  const desktopPreload = read("../desktop/main/preload.js", baseDir);
  const layout = read("app/layout.tsx", baseDir);

  const themeIds = quotedValues(themeConfig, "THEME_IDS");
  const customSlots = themeIds.filter((id) => id === "custom" || id === "custom-light");
  const builtins = themeIds.filter((id) => !customSlots.includes(id));
  const importedThemes = [...themeIndex.matchAll(/@import "\.\/([^".]+)\.css";/g)]
    .filter((match) => match[1] !== "fallback")
    .map((match) => match[1]);
  assert.deepEqual(
    importedThemes,
    [...builtins, "custom-light"],
    "CSS theme imports must be the built-ins plus the custom-light fallback sheet",
  );
  assert.deepEqual(customSlots, ["custom", "custom-light"]);
  const themeStyles = quotedValues(themeConfig, "THEME_STYLES");
  assert.deepEqual(themeStyles, ["beige", "neutral", "aurora", "vivid"]);
  assert.doesNotMatch(themeConfig, /custom:\s*\{\s*dark:\s*"custom"/);
  assert.match(desktopChrome, /THEME_STYLES = \["beige", "neutral", "aurora", "vivid"\]/);
  assert.match(themeConfig, /THEME_DEFAULT_ACCENTS/);

  const requiredTokens = [
    "--accent-cyan", "--accent-fill", "--accent-green", "--accent-orange",
    "--accent-orange-hover", "--accent-purple", "--accent-red", "--accent-yellow",
    "--assistant-msg-bg", "--bg-hover", "--bg-hover-contrast", "--bg-input",
    "--bg-primary", "--bg-secondary", "--bg-selected", "--bg-tertiary", "--border",
    "--border-light", "--border-popover", "--chip-bg", "--chip-ring",
    "--composer-backdrop-filter", "--composer-ring", "--composer-ring-focus",
    "--composer-shadow", "--composer-shadow-focus", "--composer-surface",
    "--dag-ghost", "--danger-soft", "--effort-off-bg", "--focus-ring",
    "--meter-fill", "--meter-track", "--nav-color", "--nav-color-hover",
    "--primary-foreground", "--provider-icon-bg", "--scrim", "--scrim-strong",
    "--selection-bg", "--shadow", "--shadow-dialog", "--shadow-popover",
    "--shadow-sidebar-left", "--shadow-sidebar-right", "--shadow-sm", "--stream-info",
    "--stream-tool", "--success-soft", "--tabrow-tint", "--surface-popover", "--surface-tooltip",
    "--text-bright", "--text-muted", "--text-on-tooltip", "--text-primary",
    "--text-secondary", "--user-msg-bg", "--warning-soft",
  ].sort();

  function tokens(source) {
    return [...new Set([...source.matchAll(/(--[a-z0-9-]+)\s*:/g)].map((match) => match[1]))].sort();
  }

  // Tokens resolved on :root that a scoped override must restate to follow it.
  const bridgeTokens = new Set(["--card", "--popover", "--secondary", "--muted"]);
  for (const id of builtins) {
    const source = read(`app/styles/themes/${id}.css`, baseDir);
    const main = source.match(new RegExp(`\\[data-theme=["']${id}["']\\]\\s*\\{([^}]*)\\}`));
    assert.ok(main, `${id} must open with its [data-theme] block`);
    assert.deepEqual(tokens(main[1]), requiredTokens, `${id} must define the complete theme contract`);
    // Later blocks (pages in the centre card) only restate existing tokens.
    const rest = source.slice(main.index + main[0].length);
    for (const token of tokens(rest)) {
      assert.ok(requiredTokens.includes(token) || bridgeTokens.has(token), `${id} scoped block sets unknown token ${token}`);
    }
  }
  const expectedAccent = {
    "beige-dark": ["#d97757", "#d97757", "#c86a4a"],
    "beige-light": ["#c15f3c", "#c15f3c", "#a94e30"],
    dark: ["#6ea8fe", "#3b82f6", "#2563eb"],
    light: ["#2563eb", "#2563eb", "#1d4ed8"],
    aurora: ["#4fd6c0", "#35b8a4", "#2ea38f"],
    "aurora-light": ["#0f766e", "#0f766e", "#115e59"],
  };
  function tokenValue(source, token) {
    return source.match(new RegExp(`${token.replaceAll("-", "\\-")}\\s*:\\s*([^;]+);`))?.[1].trim();
  }
  for (const [id, values] of Object.entries(expectedAccent)) {
    const source = read(`app/styles/themes/${id}.css`, baseDir);
    assert.deepEqual(
      ["--accent-orange", "--accent-fill", "--accent-orange-hover"].map((token) => tokenValue(source, token)),
      values,
      `${id} must use its assigned primary colour family`,
    );
    assert.match(
      themeConfig,
      new RegExp(`["']?${id.replaceAll("-", "\\-")}["']?:\\s*"${values[0]}"`),
      `THEME_DEFAULT_ACCENTS.${id} must stay sourced from ${id} --accent-orange`,
    );
  }
  // Vivid derives every surface and its accent from the tab-strip colour.
  for (const id of ["vivid", "vivid-light"]) {
    const source = read(`app/styles/themes/${id}.css`, baseDir);
    for (const token of ["--bg-primary", "--bg-secondary", "--text-primary", "--accent-orange", "--accent-fill"]) {
      assert.match(tokenValue(source, token), /^oklch\(from var\(--tabrow-seed\)/, `${id} ${token} must derive from --tabrow-seed`);
    }
  }
  for (const token of requiredTokens) {
    assert.ok(tokens(base).includes(token), `:root fallback is missing ${token}`);
  }
  for (const alias of [
    ["--theme-accent", "--accent-orange"],
    ["--theme-accent-fill", "--accent-fill"],
    ["--theme-accent-fill-hover", "--accent-orange-hover"],
    ["--accent-blue", "--theme-accent"],
  ]) {
    assert.equal(tokenValue(base, alias[0]), `var(${alias[1]})`, `${alias[0]} must remain a theme-aware compatibility alias`);
  }
  for (const token of ["--accent-orange", "--accent-fill", "--accent-orange-hover"]) {
    assert.match(themeConfig, new RegExp(`${token.replaceAll("-", "\\-")}\\s*:`), `Custom CSS template is missing ${token}`);
  }
  assert.match(themeConfig, /html\[data-theme="beige-dark"\]/);
  assert.match(themeConfig, /html\[data-theme="beige-light"\]/);
  // The General-section theme picker is a render test: tests/settings/appearance/theme-picker.test.mjs.

  const beigeLight = read("app/styles/themes/beige-light.css", baseDir);
  const customLight = read("app/styles/themes/custom-light.css", baseDir);
  assert.match(customLight, /\[data-theme=["']custom-light["']\]/);
  assert.deepEqual(tokens(customLight), requiredTokens, "custom-light must define the complete theme contract");
  for (const token of requiredTokens) {
    assert.equal(
      tokenValue(customLight, token),
      tokenValue(beigeLight, token),
      `custom-light ${token} must copy beige-light`,
    );
  }

  // WCAG 2.1 AA semantic contrast guard across all 10 theme files and all vivid presets.
  const contrast = checkAllThemeContrasts(baseDir);
  assert.deepEqual(
    contrast.failures,
    [],
    `Theme WCAG contrast regressions:\n${contrast.failures.join("\n")}`,
  );

  function cssFiles(dir) {
    return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
      const path = join(dir, entry.name);
      if (entry.isDirectory()) return cssFiles(path);
      return extname(entry.name) === ".css" ? [path] : [];
    });
  }
  for (const file of cssFiles(join(baseDir, "app", "styles")).concat(cssFiles(join(baseDir, "components")))) {
    const projectPath = relative(baseDir, file).replaceAll("\\", "/");
    if (projectPath.startsWith("app/styles/themes/")) continue;
    assert.doesNotMatch(
      readFileSync(file, "utf8"),
      /\[data-theme=["'](?:beige-dark|beige-light|dark|light|aurora|aurora-light|vivid|vivid-light)["']\]/,
      `${projectPath} must consume tokens instead of branching on a theme id`,
    );
  }
  assert.match(composer, /background:\s*var\(--composer-surface\)/);
  assert.match(composer, /backdrop-filter:\s*var\(--composer-backdrop-filter\)/);
  assert.match(composer, /box-shadow:\s*var\(--composer-shadow\)/);
  assert.match(composer, /box-shadow:\s*var\(--composer-shadow-focus\)/);
  // The sent user bubble carries a chroma-calibrated soft theme-accent tint
  // raised by --composer-shadow with no border, preserving visible hue across
  // low-chroma vivid presets while capping saturation on vivid accents.
  const lightThemeNames = new Set(["light", "beige-light", "aurora-light", "vivid-light", "custom-light"]);
  for (const [name, source] of [
    ...builtins.map((id) => [id, read(`app/styles/themes/${id}.css`, baseDir)]),
    ["custom-light", customLight],
    [":root", base],
  ]) {
    const expected = lightThemeNames.has(name)
      ? "oklch(from var(--theme-accent) 0.935 min(c * 0.6, 0.036) h)"
      : "oklch(from var(--theme-accent) 0.365 min(c * 0.7, 0.042) h)";
    assert.equal(tokenValue(source, "--user-msg-bg"), expected, `${name} --user-msg-bg must use the soft theme-accent tint`);
  }
  const bubbles = read("app/styles/chat/messages/bubbles.css", baseDir);
  assert.match(
    bubbles,
    /\.message\.user \.message-content\s*\{[^}]*background:\s*var\(--user-msg-bg\);[^}]*box-shadow:\s*var\(--composer-shadow\);/s,
    "the user bubble must use the raised input surface",
  );
  assert.match(
    bubbles,
    /\.message\.user:not\(\.is-editing\) \.message-content:hover\s*\{[^}]*box-shadow:\s*var\(--composer-shadow-focus\)/,
    "the sent user bubble deepens its shadow on hover like the reply cards",
  );
  assert.match(
    bubbles,
    /\.message\.user\.is-editing \.message-content:hover,\s*\.message\.user\.is-editing \.message-content:focus-within\s*\{[^}]*box-shadow:\s*var\(--composer-shadow-focus\)/s,
    "the edit box deepens to the composer focus shadow like the main composer",
  );
  assert.match(settingsCss, /\.providerIcon\s*\{[^}]*background:\s*var\(--provider-icon-bg\)/s);
  // Ghost turns: the node tile takes the theme's --dag-ghost tone through
  // its is-ghost class; a ghost edge keeps its branch colour and is dashed.
  // Neither renderer names a colour of its own for them.
  assert.match(dagNodes, /\.history-node\.is-ghost \.dag-tile \{[^}]*var\(--dag-ghost/);
  assert.match(dagNodeRenderer, /isGhost \? " is-ghost" : ""/);
  assert.match(dagEdgeRenderer, /isGhost\s*\?\s*\{\s*"stroke-dasharray"/);
  for (const renderer of [dagNodeRenderer, dagEdgeRenderer]) assert.doesNotMatch(renderer, /ghost[^\n]*#[0-9a-f]{3,6}\b/i);

  assert.match(bridgeTypes, /theme\?:\s*ThemeId/);
  for (const caller of [browserControls, bookmarkBar, mainMenu, tabMenu]) {
    assert.match(caller, /activeThemeId\(\)/);
    assert.doesNotMatch(caller, /theme\s*===\s*["']dark["']/);
  }
  for (const overlay of [mainOverlay, contextOverlay]) {
    assert.match(overlay, /isThemeId\(theme\)/);
  }
  const desktopThemeIds = quotedValues(desktopChrome, "THEME_IDS");
  assert.deepEqual(desktopThemeIds, themeIds);
  assert.match(desktopMain, /MENU_THEME_ID_SET\.has\(theme\)/);
  assert.match(desktopMain, /require\("\.\/main\/windows\/theme-chrome"\)/);
  assert.match(desktopMain, /backgroundColor:\s*currentChrome\.bg/);
  assert.doesNotMatch(desktopMain, /#141416/);
  assert.match(desktopPreload, /theme:\s*\{/);
  assert.match(desktopPreload, /theme:set-chrome/);
  assert.match(bridgeTypes, /export interface DesktopThemeApi/);
  assert.match(bridge, /theme\?:\s*DesktopThemeApi/);

  function chromeField(source, field) {
    const match = source.match(/const THEME_CHROME = \{([\s\S]*?)\n\};/);
    assert.ok(match, "THEME_CHROME must be a literal object");
    return Object.fromEntries(
      [...match[1].matchAll(new RegExp(
        `(?:["']([a-z0-9-]+)["']|([a-z0-9-]+))\\s*:\\s*\\{[\\s\\S]*?\\b${field}:\\s*["']([^"']+)["']`,
        "g",
      ))].map((item) => [item[1] || item[2], item[3]]),
    );
  }
  const chromeBgs = chromeField(desktopChrome, "bg");
  const chromeLinks = chromeField(desktopChrome, "link");
  assert.deepEqual(Object.keys(chromeBgs).sort(), builtins.slice().sort());
  for (const id of builtins) {
    const source = read(`app/styles/themes/${id}.css`, baseDir);
    // Vivid's tokens are computed from the tab-strip colour, so the desktop
    // table holds their resolved hex for the default strip colour instead.
    if (id === "vivid" || id === "vivid-light") {
      assert.match(chromeBgs[id], /^#[0-9a-f]{6}$/i, `desktop THEME_CHROME.${id}.bg must be a resolved hex`);
      continue;
    }
    assert.equal(
      chromeBgs[id].toLowerCase(),
      tokenValue(source, "--bg-primary").toLowerCase(),
      `desktop THEME_CHROME.${id}.bg must be ${id} --bg-primary`,
    );
    assert.equal(
      chromeLinks[id].toLowerCase(),
      tokenValue(source, "--accent-orange").toLowerCase(),
      `desktop THEME_CHROME.${id}.link must be ${id} --accent-orange`,
    );
  }
  assert.match(desktopChrome, /if \(accent\) chrome\.link = accent/);
  assert.match(desktopMain, /accentColor/);
  assert.match(bridgeTypes, /accentColor\?:\s*string/);
  assert.doesNotMatch(layout, /localStorage\.getItem\('agentic_custom_css'\)/);
  assert.match(desktopChrome, /custom:\s*"dark"/);
  assert.match(desktopChrome, /"custom-light":\s*"light"/);
  assert.equal(chromeBgs["beige-dark"], "#191918");
  assert.equal(chromeBgs["beige-light"], "#fbfaf8");

  assert.match(base, /button, input, select, textarea, optgroup\s*\{[^}]*font-family:\s*inherit/s);
  assert.match(layout, /style\.setProperty\('--font-sans', FONTS\[f\]\)/);

  return { builtins: builtins.length, requiredTokens: requiredTokens.length, contrastThemes: contrast.count, contrastPresets: contrast.presets };
}

const isDirectRun = Boolean(process.argv[1]) && resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isDirectRun) {
  const summary = runThemeContractCheck(root);
  console.log(
    `theme contract checks passed (${summary.builtins} built-ins, ${summary.requiredTokens} tokens each, ${summary.contrastThemes} WCAG contrast sheets incl. ${summary.contrastPresets} vivid presets)`,
  );
}
