// The open conversation's running glow, a running step's orbit and the light
// over its label move for as long as a reply runs (lib/motion/while-seen.ts).
// The stylesheet only says how they look: an animation of its own would run
// out of view too and wake the page at every round, and a mask, a blend or a
// filter around what moves is a drawing pass more in every frame.
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";

const css = ["base/motion.css", "chat/execution/execution-strip.css"]
  .map((path) => readFileSync(new URL(`../../../app/styles/${path}`, import.meta.url), "utf8"))
  .join("\n").replace(/\/\*[\s\S]*?\*\//g, "");
const rule = (selector) => {
  const bodies = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .filter(([, names]) => names.split(",").some((name) => name.trim() === selector)).map(([, , body]) => body);
  assert.ok(bodies.length, `${selector} has a rule`);
  return bodies.join("\n");
};

test("the glow, the orbit and the light are cut by boxes, not masked, blended or filtered", () => {
  for (const selector of [".convRunningGlow", ".convRunningFlow", ".convRunningEdge", ".tl-step-orbit", ".tl-step-orbit > i", ".tl-step-orbit::after", ".tl-shimmer-light", ".tl-shimmer-light > i", ".tl-shimmer-light > i::before"]) {
    assert.doesNotMatch(rule(selector), /mask|blend|filter|isolation|animation/, selector);
  }
  for (const clip of [".convRunningGlow", ".tl-step-orbit", ".tl-shimmer-light > i"]) assert.match(rule(clip), /overflow: hidden/, clip);
});
