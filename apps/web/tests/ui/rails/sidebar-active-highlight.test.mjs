// Sidebar active-row highlight and running-glow invariants:
// 1. Conversation and primary-nav rows use the shared Framer Motion
//    <ActivePill layoutId="..." /> primitive instead of cloning a z-index:5
//    `data-flip-carry` ghost over text and cards.
// 2. Inside the isolated list/nav container, `[data-active-pill]` sits at
//    `z-index: 1` (above `.card` at -1) and row labels/icons sit at
//    `z-index: 2` (so the pill always glides strictly behind text/icons).
// 3. Running active rows render <RunningGlow /> directly inside <ActivePill>
//    at `inset: 0` (covering the exact -inset-px border-box with zero 1px
//    outer gray rim) and suppress underlying gray hover fill.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));
const read = (relPath) => readFileSync(join(web, relPath), "utf8");

test("ActivePill primitive uses Framer Motion layoutId and full border-box inset", () => {
  const pill = read("components/ui/active-pill.tsx");
  assert.match(pill, /from "framer-motion"/);
  assert.match(pill, /layoutId=\{layoutId\}/);
  assert.match(pill, /data-active-pill=""/);
  assert.match(pill, /-inset-px/);
  assert.match(pill, /overflow-hidden/);
  assert.match(pill, /useReducedMotion/);
});

test("sidebar conversation and primary nav rows use ActivePill behind row content without top-level ghosts", () => {
  const convItem = read("components/sidebar/sessions/conv-item.tsx");
  assert.doesNotMatch(convItem, /data-flip="current"/, "conv-item must not spawn a floating Moves ghost");
  assert.match(convItem, /<ActivePill[\s\S]*?layoutId="sidebar-session-active"/);
  assert.match(convItem, /running \? <RunningGlow \/> : null/);

  const primaryNav = read("components/sidebar/sidebar-primary-nav.tsx");
  assert.doesNotMatch(primaryNav, /data-flip="place"/, "primary nav must not spawn a floating Moves ghost");
  assert.match(primaryNav, /<ActivePill layoutId="sidebar-nav-active"/);
  assert.match(primaryNav, /<LayoutGroup id="sidebar-primary-nav">/);

  const sessionsList = read("components/sidebar/sessions/sessions-list.tsx");
  assert.match(sessionsList, /<LayoutGroup id="sidebar-sessions">/);
  assert.match(sessionsList, /\{squares\s*\?\s*<MovesOn form=\{currentId \?\? ""\} only="\[data-flip='current'\]" \/>\s*:\s*null\}/);

  const sidebarTsx = read("components/sidebar/sidebar.tsx");
  assert.match(sidebarTsx, /id="convList"[^>]*isolate/);

  const sidebarCss = read("components/sidebar/sidebar.module.css");
  assert.match(sidebarCss, /\[data-active-pill\][\s\S]*?z-index:\s*1;/);
  assert.match(sidebarCss, /:not\(:global\(\[data-active-pill\]\)\)[\s\S]*?z-index:\s*2;/);
  assert.match(sidebarCss, /:global\(\[data-conv-row\]\):not\(\[data-selected="true"\]\):not\(\[data-menu-open\]\):hover\s*\{\s*background:\s*transparent;/);
  assert.match(sidebarCss, /\.hasPill\.hasPill,\s*\.hasPill\.hasPill:hover\s*\{\s*background:\s*transparent;/);
  assert.doesNotMatch(sidebarCss, /55ms/, "must not delay hover clear and cause double-gray overlap");
  assert.match(sidebarCss, /\.reflow\s*\{[\s\S]*?overflow:\s*visible;/);
});

test("running glow fills ActivePill edge-to-edge without an outer gray rim", () => {
  const motionCss = read("app/styles/base/motion.css").replace(/\/\*[\s\S]*?\*\//g, "");
  assert.match(
    motionCss,
    /\.ui-list-item\.convRunning\[aria-current="true"\],\s*\.ui-list-item\.convRunning\[aria-current="true"\]:hover\s*\{\s*background:\s*transparent;/,
  );
  assert.match(motionCss, /\.convRunningGlow\s*\{[\s\S]*?inset:\s*0;/);
  assert.match(motionCss, /\.convFinishing::before\s*\{[\s\S]*?inset:\s*-1px;[\s\S]*?z-index:\s*1;/);
});
