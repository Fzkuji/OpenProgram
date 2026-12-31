// The composer's fill rule: inside the composer and the popups it opens,
// an icon's ink fills a 16 px box and the box grows to exactly 18 px on
// hover. It is opt-in (SolarIcon fit="fill", BrandMark fit="fill",
// AgentAvatar fit="mark", FillIcon), so every other icon keeps its whole
// view box and the 1.12 pop.
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, test } from "node:test";
import { createElement as h, createRef } from "react";
import { installLoader, webRoot } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader();
installDom();

const { generate, solarGlyphs, OUTPUT } = await import("../../scripts/icons/generate-solar-ink-bounds.mjs");
const { SOLAR_INK } = await import("../../components/solar-icons/ink-bounds.ts");
const { SOLAR_BODIES } = await import("../../components/solar-icons/bodies.ts");
const { SolarIcon, solarFillViewBox } = await import("../../components/solar-icons/solar-icon.tsx");
const { FillIcon, inkViewBox } = await import("../../components/ui/fill-icon.tsx");
const { MachineIcon } = await import("../../components/machines/machine-icon.tsx");

const root = fileURLToPath(webRoot);
const source = (path) => readFileSync(join(root, path), "utf8");

describe("Solar ink bounds", () => {
  test("every glyph has an entry, and nothing else does", () => {
    assert.deepEqual(Object.keys(SOLAR_INK), Object.keys(SOLAR_BODIES));
    assert.deepEqual(solarGlyphs().map((glyph) => glyph.name), Object.keys(SOLAR_BODIES));
  });

  test("the committed file is what the generator writes now", async () => {
    assert.equal(readFileSync(OUTPUT, "utf8"), await generate(), "run: npm run generate:solar-ink-bounds --workspace apps/web");
  });

  test("a filled glyph's view box is the square around its ink, centred on it", () => {
    for (const name of Object.keys(SOLAR_INK)) {
      const ink = SOLAR_INK[name];
      const [x, y, side] = solarFillViewBox(name).split(" ").map(Number);
      assert.ok(Math.abs(side - Math.max(ink.width, ink.height)) < 0.002, name);
      assert.ok(Math.abs(x + side / 2 - (ink.x + ink.width / 2)) < 0.002, `${name} centre x`);
      assert.ok(Math.abs(y + side / 2 - (ink.y + ink.height / 2)) < 0.002, `${name} centre y`);
    }
    // fire: 16.99 x 19.45 units of ink, so its height fills the box.
    assert.equal(solarFillViewBox("fire"), "1.77 2.55 19.45 19.45");
  });
});

describe("SolarIcon", () => {
  async function svgOf(props) {
    const view = await render(h(SolarIcon, props));
    const svg = view.container.querySelector("svg");
    const result = { viewBox: svg.getAttribute("viewBox"), style: svg.getAttribute("style"), fit: svg.getAttribute("data-icon-fit") };
    await view.unmount();
    return result;
  }

  test("by default it draws the whole view box at the size CSS gives it", async () => {
    const plain = await svgOf({ name: "fire", size: 16 });
    assert.equal(plain.viewBox, "0 0 24 24");
    assert.doesNotMatch(plain.style, /width/);
    assert.equal(plain.fit, null);
  });

  test("fit=fill crops to the ink and pins the box to its size", async () => {
    const filled = await svgOf({ name: "fire", size: 16, fit: "fill" });
    assert.equal(filled.viewBox, solarFillViewBox("fire"));
    assert.match(filled.style, /width:16px;height:16px/);
    assert.equal(filled.fit, "fill");
  });

  test("only a filled glyph pops to 18 px; the paper plane grows like the rest and does not glide", () => {
    const text = source("components/solar-icons/solar-icon.tsx");
    assert.match(text, /\bpop: HOVER_POP,/);
    assert.match(text, /\bpop: HOVER_POP_FILL,/);
    assert.doesNotMatch(text, /\bfly\b/);
    assert.match(text, /fit = "viewBox"/);
    assert.match(source("components/chat/composer/icons.tsx"), /name="plain-2" size=\{16\} \/>/, "the plane grows like the other glyphs and does not glide");
  });
});

describe("FillIcon", () => {
  const svg = (box, strokes = []) => ({
    getBBox: () => box,
    querySelectorAll: () => strokes.map((width) => ({ width })),
  });

  test("an svg is cropped to the square around its geometry plus half its stroke", () => {
    const original = globalThis.getComputedStyle;
    globalThis.getComputedStyle = (shape) => ({ stroke: "currentColor", strokeWidth: `${shape.width}px` });
    try {
      // lucide ArrowLeft: geometry 5..19 both ways, stroke 2.
      assert.equal(inkViewBox(svg({ x: 5, y: 5, width: 14, height: 14 }, [2])), "4 4 16 16");
      // A wide drawing keeps its centre.
      assert.equal(inkViewBox(svg({ x: 2, y: 8, width: 20, height: 8 })), "2 2 20 20");
      assert.equal(inkViewBox(svg({ x: 0, y: 0, width: 0, height: 0 })), null);
    } finally {
      globalThis.getComputedStyle = original;
    }
  });

  test("it grows to exactly 18 px on its control's hover and forwards AnimatedNavIconHandle", async () => {
    const text = source("components/ui/fill-icon.tsx");
    assert.match(text, /variants=\{HOVER_POP_FILL\}/);
    assert.match(text, /followHostHover\(/);
    assert.match(text, /useImperativeHandle\(/);

    // Controlled ref handle works cleanly (used by PlusMenuRow and PermissionBadge).
    const ref = createRef();
    const view = await render(h(FillIcon, { ref, crop: false }, h("img", { src: "/logo.png", alt: "", className: "object-cover" })));
    try {
      assert.equal(typeof ref.current?.startAnimation, "function");
      assert.equal(typeof ref.current?.stopAnimation, "function");
      // crop=false leaves existing image fitting (e.g. ProjectIcon's object-cover) untouched.
      const img = view.container.querySelector("img");
      assert.equal(img.style.objectFit, "");
    } finally {
      await view.unmount();
    }
  });
});

describe("MachineIcon fill rule", () => {
  test("fill=true pops SystemLogo and offline fallback to 18 px while preserving macOS optical alignment; fill=false stays static", async () => {
    const mac = { id: "local", name: "This computer", kind: "local", system: "macos" };
    const filled = await render(h(MachineIcon, { machine: mac, size: 16, fill: true }));
    try {
      const box = filled.container.querySelector('[data-icon-fit="fill"]');
      assert.ok(box, "fill=true wraps SystemLogo in FillIcon");
      assert.ok(box.querySelector('[data-machine-system="macos"]'));
      assert.ok(box.querySelector('svg > g[transform="translate(0 -1)"]'), "macOS optical lift stays intact");
    } finally {
      await filled.unmount();
    }

    const plain = await render(h(MachineIcon, { machine: mac, size: 16, fill: false }));
    try {
      assert.equal(plain.container.querySelector('[data-icon-fit="fill"]'), null, "fill=false stays static");
      assert.ok(plain.container.querySelector('[data-machine-system="macos"]'));
    } finally {
      await plain.unmount();
    }

    const offline = { id: "ssh-off", name: "Offline box", kind: "ssh", status: { state: "disconnected" } };
    const filledOffline = await render(h(MachineIcon, { machine: offline, size: 16, fill: true }));
    try {
      const box = filledOffline.container.querySelector('[data-icon-fit="fill"]');
      assert.ok(box, "fill=true wraps FallbackOfflineIcon in FillIcon");
      assert.ok(box.querySelector("svg > defs > mask"));
    } finally {
      await filledOffline.unmount();
    }
  });
});

describe("scope", () => {
  function sources(directory) {
    return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
      const path = join(directory, entry.name);
      if (entry.isDirectory()) return entry.name === "node_modules" ? [] : sources(path);
      return /\.tsx?$/.test(entry.name) ? [path] : [];
    });
  }

  const files = ["app", "components", "lib"]
    .flatMap((folder) => sources(join(root, folder)))
    .map((path) => relative(root, path).split("\\").join("/"));

  // The composer, its chips and menus, and the cards it opens.
  const COMPOSER = [
    "components/chat/composer/",
    "components/chat/top-bar/",
    "components/chat/badges/context-badge.tsx",
    "components/chat/badges/context-breakdown-panel.tsx",
    "components/chat/badges/goal-chip.tsx",
    // The list the Commands chip opens.
    "components/project-commands/command-list.tsx",
  ];
  const inComposer = (file) => COMPOSER.some((prefix) => file.startsWith(prefix));
  // The components that offer the rule (and name it in their comments).
  const OFFER = new Set([
    "components/solar-icons/solar-icon.tsx",
    "components/brand-mark/brand-mark.tsx",
    "components/channels/channel-logo.tsx",
    "components/machines/machine-icon.tsx",
    "components/ui/fill-icon.tsx",
  ]);

  test("the fill rule is used only in the composer and its popups", () => {
    const outside = files
      .filter((file) => !inComposer(file) && !OFFER.has(file))
      .filter((file) => /fit="fill"|<FillIcon\b|fit="mark"/.test(source(file)));
    assert.deepEqual(outside, []);
  });

  test("an Agent character fills its slot only in the Agent chip and the Agent menu", () => {
    const users = files.filter((file) => /fit="mark"/.test(source(file)));
    assert.deepEqual(users, ["components/chat/top-bar/menus/agent-config-menu.tsx"]);
    const bot = source("components/avatar/bot/bot-avatar.ts");
    assert.match(bot, /fit: fitRule = "avatar"/);
    assert.match(bot, /variants: fitRule === "mark" \? HOVER_POP_FILL : HOVER_POP,/);
  });

  test("the stop square is untouched: no fill, 8 px of a 16 px box", () => {
    const icons = source("components/chat/composer/icons.tsx");
    assert.match(icons, /<svg viewBox="0 0 24 24">\s*<rect x="6" y="6" width="12" height="12" rx="2" \/>/);
  });

  test("an Agent picture, letter tile or DiceBear avatar pops to 18 px in the chip and menu too", () => {
    const avatar = source("components/avatar/avatar.tsx");
    assert.match(avatar, /const placed = \(avatar: ReactNode\) => fit === "mark"\s*\? <MarkPop size=\{size\}>/);
    assert.equal((avatar.match(/return placed\(/g) ?? []).length, 3);
    assert.match(avatar, /variants=\{HOVER_POP_FILL\}/);
  });


  test("the collapsed effort capsule's fire is centred: 8 + 16 + 8 = 32 px", () => {
    const pill = source("components/chat/composer/controls/effort/thinking-effort-pill.tsx");
    assert.match(pill, /"effort-pill-collapsed h-full flex items-center px-\[8px\] cursor-pointer"/);
  });

  test("the Goal chip uses the Solar target, filled", () => {
    const goal = source("components/chat/badges/goal-chip.tsx");
    assert.match(goal, /<SolarIcon name="target" size=\{16\} fit="fill" className="workdir-icon" \/>/);
    assert.doesNotMatch(goal, /\bTarget\b/);
  });

  test("composer chips and controls wrap non-Solar glyphs in FillIcon and keep pqoqubbw out of the composer", () => {
    const permission = source("components/chat/top-bar/menus/permission-menu.tsx");
    assert.match(permission, /<FillIcon\b[^>]*className="badge-glyph shrink-0"[^>]*>\s*<ShieldAlert\b/);

    const voice = source("components/chat/composer/voice/voice-conversation-button.tsx");
    assert.match(voice, /<FillIcon><AudioLines\b/);

    const sideQuestion = source("components/chat/composer/side-question/side-question.tsx");
    assert.match(sideQuestion, /<FillIcon><MessageCircleQuestion\b/);

    const harness = source("components/chat/top-bar/menus/harness-menu.tsx");
    assert.doesNotMatch(harness, /\bBotIcon\b/);
    assert.match(harness, /<FillIcon><Bot\b/);
    assert.match(harness, /<SolarIcon name="settings-minimalistic" size=\{16\} fit="fill"/);

    const project = source("components/chat/top-bar/menus/project-menu.tsx");
    assert.equal((project.match(/<FillIcon crop=\{false\}>\s*<ProjectIcon\b/g) ?? []).length, 2, "custom ProjectIcon pops in both ProjectBadge and ProjectMenu");
    assert.doesNotMatch(project, /<div[^>]*\bonClick=/, "ProjectMenu rows are semantic buttons so HOVER_HOST covers the full row");

    const controls = source("components/chat/composer/controls/controls-cluster.tsx");
    assert.doesNotMatch(controls, /\bBookTextIcon\b/);
    assert.match(controls, /<FillIcon><Columns2\b/);
    assert.match(controls, /<FillIcon><Telescope\b/);
    assert.match(controls, /<KnowledgeIcon\b/);

    const knowledge = source("components/chat/composer/controls/knowledge-menu.tsx");
    assert.doesNotMatch(knowledge, /\bBookTextIcon\b|\bSettings2\b/);
    assert.match(knowledge, /<KnowledgeIcon\b/);
    assert.match(knowledge, /<SolarIcon name="settings-minimalistic" size=\{16\} fit="fill"/);

    for (const path of [
      "components/chat/composer/environment-row/chips/worktree-chip.tsx",
      "components/chat/top-bar/chips/working-dir-chips.tsx",
    ]) {
      assert.doesNotMatch(source(path), /<div[^>]*\bonClick=/, `${path} uses semantic buttons for menu rows so HOVER_HOST covers the full row`);
    }

    // Only the documented Fast gauge in thinking-effort-pill.tsx may import a runtime icon from animated-icons inside the composer.
    const animatedUsers = files
      .filter((file) => file.startsWith("components/chat/composer/") || file.startsWith("components/chat/top-bar/"))
      .filter((file) => /import\s+(?!type\b)(?:[^;\n]*\b(?!type\b)[A-Z]\w*Icon\b)[^;\n]*from\s+["']@\/components\/animated-icons/.test(source(file)));
    assert.deepEqual(animatedUsers, ["components/chat/composer/controls/effort/thinking-effort-pill.tsx"]);
  });
});
