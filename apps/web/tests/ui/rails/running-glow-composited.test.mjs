// The open conversation's running glow, a running step's orbit and the light
// over its label move for as
// long as a reply runs, so they may animate only what the compositor runs
// alone. Anything else puts a style pass in every frame (motion.css).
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

test("the glow's and the orbit's keyframes change transform and opacity only", () => {
  for (const name of ["convRunningFlow", "convRunningBreathe", "tlOrbit", "tlShimmer"]) {
    const body = css.match(new RegExp(`@keyframes ${name}\\s*\\{((?:[^{}]*\\{[^{}]*\\})*)`))?.[1];
    assert.ok(body, `@keyframes ${name}`);
    const changed = [...body.matchAll(/([a-z-]+)\s*:/g)].map(([, property]) => property);
    assert.ok(changed.length);
    for (const property of changed) assert.ok(["transform", "opacity"].includes(property), `${name} animates ${property}`);
  }
});

test("the glow's two inner layers breathe, not the clip around them", () => {
  assert.doesNotMatch(rule(".convRunningGlow"), /animation/);
  assert.match(rule(".convRunningFlow"), /convRunningFlow[\s\S]*convRunningBreathe/);
  assert.match(rule(".convRunningGlow::after"), /convRunningBreathe/);
});

test("the copies of a shimmering label keep one cycle", () => {
  // Every cycle's end wakes the main thread (React listens for
  // animationiteration): a delay of its own for each copy is 13 of them.
  const light = rule(".tl-shimmer-light > i");
  assert.match(light, /animation: tlShimmer 0\.9s var\(--pass, linear\) -0\.585s infinite/);
  assert.doesNotMatch(light, /animation-delay/);
});
