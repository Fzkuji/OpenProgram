// An animation without an end runs for as long as its element exists, so it
// may change only what the compositor draws by itself: transform and opacity
// (and the single transforms translate, rotate and scale). Anything else puts
// a style pass and a repaint of the page in every frame
// (docs/reference/design/ui/performance-architecture.html).
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import postcss from "postcss";

const web = new URL("../../", import.meta.url);
const files = (pattern) => ["app", "components", "lib"].flatMap((dir) =>
  readdirSync(new URL(`${dir}/`, web), { recursive: true }).filter((name) => pattern.test(name)).map((name) => `${dir}/${name.replaceAll("\\", "/")}`));
const read = (name) => readFileSync(new URL(name, web), "utf8");

const COMPOSITED = new Set(["transform", "opacity", "translate", "rotate", "scale"]);
/** Set in keyframes to time them, not animated. */
const TIMING = new Set(["animation-timing-function", "animation-composition"]);
/** Tailwind's own (tailwindcss/theme.css). */
const TAILWIND = { spin: ["transform"], ping: ["transform", "opacity"], pulse: ["opacity"], bounce: ["transform", "animation-timing-function"] };

/** The endless animations of some sheets, with what each one changes. */
function endless(sheets) {
  const own = new Map(sheets.map(([name, css]) => [name, postcss.parse(css, { from: name })]));
  const framesOf = (root) => {
    const found = new Map();
    root.walkAtRules(/keyframes$/, (at) => {
      const changed = new Set(found.get(at.params));
      at.walkDecls((decl) => { changed.add(decl.prop); });
      found.set(at.params, [...changed]);
    });
    return found;
  };
  const shared = new Map(Object.entries(TAILWIND));
  for (const [name, root] of own) if (!name.endsWith(".module.css")) for (const [key, value] of framesOf(root)) shared.set(key, value);
  const list = [];
  for (const [name, root] of own) {
    const frames = new Map([...shared, ...framesOf(root)]);
    root.walkDecls(/^(animation|--animate-.*)$/, (decl) => {
      // One animation of a list at a time; commas inside brackets are its own.
      for (const one of decl.value.split(/,(?![^()]*\))/)) {
        if (!/\binfinite\b/.test(one)) continue;
        const key = one.replace(/\([^()]*\)/g, " ").split(/\s+/).find((word) => frames.has(word));
        list.push({ at: `${name}:${decl.source.start.line}`, value: one.trim(), changes: key ? frames.get(key) : null });
      }
    });
    root.walkDecls("animation-iteration-count", (decl) => {
      if (!/infinite/.test(decl.value)) return;
      const named = decl.parent.nodes.find((node) => node.prop === "animation-name" || node.prop === "animation");
      const key = named?.value.split(/\s+/).find((word) => frames.has(word));
      list.push({ at: `${name}:${decl.source.start.line}`, value: decl.parent.selector, changes: key ? frames.get(key) : null });
    });
  }
  return list;
}
const wrong = (list) => list.flatMap(({ at, value, changes }) => {
  if (!changes) return [`${at}: ${value}: no such @keyframes`];
  const bad = changes.filter((property) => !COMPOSITED.has(property) && !TIMING.has(property));
  return bad.length ? [`${at}: ${value}: changes ${bad.join(", ")}`] : [];
});

test("every endless animation changes transform or opacity only", () => {
  const tree = "components/files/explorer/pierre-tree-theme.ts"; // the file tree's shadow sheet
  const list = endless([...files(/\.css$/).map((name) => [name, read(name)]),
    [tree, read(tree).match(/pierreTreeCSS = `([^`]*)`/)[1].replace(/\$\{[^}]*\}/g, "0px")]]);
  assert.ok(list.some(({ at }) => at.startsWith(tree)));
  assert.ok(list.length > 15, `${list.length} found`);
  assert.deepEqual(wrong(list), []);
});

// The compositor moves boxes. A path or a group inside an svg is none: each
// step of it is a style pass, an svg layout and a repaint of the page.
const SVG_PART = "g|path|rect|circle|ellipse|line|polygon|polyline|use|text";
/** The class each endless animation is on, where a component gives it to a part of an svg. */
function onSvgParts(sheets, sources) {
  const classes = new Set();
  for (const [name, css] of sheets) {
    postcss.parse(css, { from: name }).walkDecls(/^animation(-iteration-count)?$/, (decl) => {
      if (!/\binfinite\b/.test(decl.value) || !decl.parent.selectors) return;
      for (const selector of decl.parent.selectors) classes.add(/\.([\w-]+)[^.\s]*$/.exec(selector)?.[1]);
    });
  }
  classes.delete(undefined);
  return sources.flatMap(([name, source]) => [...source.matchAll(new RegExp(`<(?:${SVG_PART})\\b[^>]*`, "g"))]
    .flatMap(([tag]) => [/\bclassName=("[^"]*"|\{[^}]*\})/.exec(tag)?.[1] ?? ""])
    .flatMap((named) => [...classes].filter((own) => new RegExp(`(?<![\\w-])${own}(?![\\w-])`).test(named)).map((own) => `${name}: .${own}`)));
}

test("no part of an svg in the app has an endless animation", () => {
  const sheets = files(/\.css$/).map((name) => [name, read(name)]);
  // The overlay drawn over a window an Agent controls is a page of its own, open only meanwhile.
  const overlay = "app/menu-overlay/agent-control/page.tsx";
  assert.deepEqual(onSvgParts(sheets, files(/\.tsx$/).map((name) => [name, read(name)])),
    [".breathe", ".lightPulse", ".annotationPulse"].map((own) => `${overlay}: ${own}`));
  const css = ".mark .leaf { animation: sway 1s infinite; } .mark { animation: spin 1s infinite; }";
  assert.deepEqual(onSvgParts([["x.css", css]], [["x.tsx", '<span className="mark"><svg><path className="leaf" d="" /><path className="leaf-still" /></svg></span>']]), ["x.tsx: .leaf"]);
});

test("the check sees what a forbidden or a dead animation looks like", () => {
  const css = `
    @keyframes glow { 50% { filter: blur(2px); } } @keyframes ok { to { transform: none; } }
    .a { animation: glow 2s cubic-bezier(0, 0, 1, 1) infinite, ok 1s infinite; }
    .b { animation: gone 1s infinite; } .c { animation: glow 1s; }
    .d { animation-name: glow; animation-iteration-count: infinite; }`;
  assert.deepEqual(wrong(endless([["x.css", css]])), [
    "x.css:3: glow 2s cubic-bezier(0, 0, 1, 1) infinite: changes filter",
    "x.css:4: gone 1s infinite: no such @keyframes",
    "x.css:5: .d: changes filter",
  ]);
});

test("an endless animation started in code is one of the known transforms", () => {
  const known = {
    // A point moved along a curve no keyframes rule can hold.
    "components/settings/providers/routing-overview.tsx": /return \{ transform: `translate\(/,
    // What work in progress moves by, stopped whenever it cannot be seen; its type lets
    // through nothing else.
    "lib/motion/while-seen.ts": /export type Frame = \{ transform: string \} \| \{ opacity: number;[^}]*\};/,
  };
  const found = files(/\.tsx?$/).filter((name) => /iterations:\s*Infinity|repeat:\s*Infinity|animation\w*["']?:\s*["'`][^"'`]*\binfinite\b|animate-\[[^\]]*infinite/.test(read(name)));
  assert.deepEqual(found.sort(), Object.keys(known).sort());
  for (const name of found) assert.match(read(name), known[name]);
});
