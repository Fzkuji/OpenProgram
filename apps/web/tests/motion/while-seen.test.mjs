// Endless motion on one grid (lib/motion/while-seen.ts); when a mark moves
// and when it rests is tested with the spinner (tests/ui/spinner.test.mjs).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader({});
const { fade, STEPS_A_SECOND } = await import("../../lib/motion/while-seen.ts");

test("a fade puts each step's opacity where that step begins", () => {
  const frames = fade(4, (moment) => moment);
  assert.deepEqual(frames, [0, 0.25, 0.5, 0.75, 1].map((offset, step) => ({ offset, opacity: [0.125, 0.375, 0.625, 0.875, 0.125][step] })));
});

// Steps in the keyframes under a linear timing keep the progress moving, and
// the page then restyles every mark at each frame it draws for anything else
// (24 slices of a label: 48 elements a frame against 12).
test("the steps are the effect's timing, never the keyframes'", () => {
  const source = readFileSync(new URL("../../lib/motion/while-seen.ts", import.meta.url), "utf8");
  assert.match(source, /easing: `steps\(\$\{steps\}\)`/);
  assert.doesNotMatch(source, /step-end|step-start|"linear"/);
});

test("every mark's round is whole steps of the grid, so marks are drawn in the same frames", () => {
  assert.equal(STEPS_A_SECOND, 30);
  const read = (name) => readFileSync(new URL(`../../${name}`, import.meta.url), "utf8");
  for (const name of ["components/ui/spinner.tsx", "components/chat/messages/execution/shimmer-text.tsx", "components/chat/messages/execution/step-orbit.tsx", "components/sidebar/sessions/running-glow.tsx", "components/machines/system-logo.tsx", "components/machines/machine-icon.tsx"]) {
    const source = read(name);
    assert.match(source, /moveWhileSeen\(/, name);
    assert.doesNotMatch(source, /duration|setInterval|requestAnimationFrame/, name);
  }
});
