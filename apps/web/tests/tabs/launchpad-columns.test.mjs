// Launchpad responsive grid column counts, label clamp, and search radius (CHAT-02).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";

installLoader({
  stubs: {
    "@dnd-kit/core": "export const DndContext = () => null, DragOverlay = () => null, PointerSensor = function(){}, useDraggable = () => ({ attributes: {}, listeners: {}, setNodeRef() {}, isDragging: false }), useSensor = () => ({}), useSensors = () => [];",
    "framer-motion": "export const AnimatePresence = () => null, animate = () => ({ stop() {} }), motion = { div: 'div' }, useMotionValue = () => ({ get: () => 0, set() {} }), useReducedMotion = () => false;",
    "wheel-gestures": "export class WheelGestures { observe() {} on() { return () => {}; } destroy() {} }",
    "@/lib/i18n": STUBS.i18n,
    "@/lib/tabs/launchpad/launchpad-store": "export const setLaunchpadLayout = () => {}, useLaunchpadLayout = () => ({ pages: [] });",
    "./launchpad-icons": "export const LaunchpadIcon = () => null;",
  },
});

const { launchpadColumns } = await import("../../components/center-tabs/pages/launchpad/launchpad.tsx");
const css = readFileSync(new URL("../../components/center-tabs/pages/launchpad/launchpad.module.css", import.meta.url), "utf8");
const tsx = readFileSync(new URL("../../components/center-tabs/pages/launchpad/launchpad.tsx", import.meta.url), "utf8");

test("launchpadColumns adapts column count across narrow, medium, and wide containers", () => {
  assert.equal(launchpadColumns(375), 4);
  assert.equal(launchpadColumns(459), 4);
  assert.equal(launchpadColumns(460), 5);
  assert.equal(launchpadColumns(640), 5);
  assert.equal(launchpadColumns(720), 5);
  assert.equal(launchpadColumns(721), 7);
  assert.equal(launchpadColumns(1280), 7);
  assert.equal(launchpadColumns(0), 7, "falls back to desktop default before first layout measurement");
});

test("Launchpad labels clamp to cellWidth - 8px with 2-line ellipsis and search uses radius-md", () => {
  assert.match(tsx, /Math\.max\(40,\s*Math\.floor\(cellW - 8\)\)/);
  assert.match(css, /\.search\s*\{[^}]*border-radius:\s*var\(--radius-md\);/);
  assert.match(css, /\.label\s*\{[^}]*-webkit-line-clamp:\s*2;/);
});
