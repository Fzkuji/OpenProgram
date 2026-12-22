// Workbench selection bar clamping & LinkButton shared Popover (CHAT-14).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader({
  stubs: {
    "@/components/ui/button": "export const Button = () => null;",
    "@/components/ui/input": "export const Input = () => null;",
    "@/components/ui/popover": "export const Popover = () => null, PopoverContent = () => null, PopoverTrigger = () => null;",
  },
});

const { clampSelectionBarLeft } = await import("../../components/workbench/workbench.tsx");
const tsx = readFileSync(new URL("../../components/workbench/workbench.tsx", import.meta.url), "utf8");

test("clampSelectionBarLeft keeps .dag-select-bar inside both left and right canvas edges", () => {
  assert.equal(clampSelectionBarLeft(-40, 800, 180), 8, "clamps left overflow to 8px pad");
  assert.equal(clampSelectionBarLeft(300, 800, 180), 300, "preserves centered placement inside bounds");
  assert.equal(clampSelectionBarLeft(760, 800, 180), 612, "clamps right overflow against containerWidth - barWidth - 8");
  assert.equal(clampSelectionBarLeft(950, 800, 220), 572, "adapts to measured bar width");
  assert.equal(clampSelectionBarLeft(50, 100, 160), 8, "never goes below pad when container is narrower than bar");
});

test("LinkButton uses shared Popover with responsive min(360px, calc(100vw - 24px)) width", () => {
  assert.match(tsx, /from "@\/components\/ui\/popover"/);
  assert.match(tsx, /w-\[min\(360px,calc\(100vw-24px\)\)\]/);
});
