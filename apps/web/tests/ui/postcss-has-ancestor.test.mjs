import test from "node:test";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import postcss from "postcss";
import tailwind from "@tailwindcss/postcss";
import hasAncestor from "../../scripts/postcss-has-ancestor.cjs";

const { rewriteSelector } = hasAncestor;

test("a group-has utility names the group first and its own class as the subject", () => {
  assert.equal(
    rewriteSelector(".group-has-\\[\\[data-state\\=open\\]\\]\\:opacity-100:is(:where(.group):has([data-state=open]) *)"),
    ":where(.group):has([data-state=open]) .group-has-\\[\\[data-state\\=open\\]\\]\\:opacity-100",
  );
  assert.equal(
    rewriteSelector(".group-has-disabled\\/field\\:opacity-50:is(:where(.group\\/field):has(:disabled) *)"),
    ":where(.group\\/field):has(:disabled) .group-has-disabled\\/field\\:opacity-50",
  );
});

test("the rest of the compound and of the selector stays where it was", () => {
  assert.equal(
    rewriteSelector('.x:is(:where(.group\\/field-label):has(:focus-visible) *):where([data-checked]:not([data-checked="false"]))'),
    ':where(.group\\/field-label):has(:focus-visible) .x:where([data-checked]:not([data-checked="false"]))',
  );
  assert.equal(
    rewriteSelector('.y:is(:where(.g)[data-size="default"] *):is(:where(.g):has([data-slot="m"]) *)'),
    ':where(.g):has([data-slot="m"]) .y:is(:where(.g)[data-size="default"] *)',
  );
  assert.equal(rewriteSelector(".z:is(:where(.g):has(> svg) *)::after"), ":where(.g):has(> svg) .z::after");
  assert.equal(rewriteSelector(".z:is(:where(.g):has(x) *) > svg"), ":where(.g):has(x) .z > svg");
  assert.equal(rewriteSelector("&:is(:where(.group):has(*:is([data-state=open])) *)"), ":where(.group):has(*:is([data-state=open])) &");
});

test("other selectors come back unchanged", () => {
  for (const selector of [
    ".group-hover\\:x:is(:where(.group):hover *)",
    ".has-x\\:y:has(> [data-slot=field])",
    ".peer-has-x\\:y:is(:where(.peer):has(x) ~ *)",
    ".a .b:is(:where(.g):has(x) *)",
    ".two:is(:where(.g):has(x) *):is(:where(.h):has(y) *)",
    '.dark\\:x:where(:root:not([data-theme-mode="light"]), :root:not([data-theme-mode="light"]) *):has(y)',
    '.esc\\:is\\(\\:has\\(x\\)_\\*\\)\\:z[data-a=":is(:has(x) *)"]',
  ]) assert.equal(rewriteSelector(selector), selector);
});

test("the plugin rewrites each selector of a list, inside at-rules too", async () => {
  const css = "@media (width >= 40rem){.a:is(:where(.g):has(x) *),.b:hover{color:red}}";
  const { css: out } = await postcss([hasAncestor()]).process(css, { from: undefined });
  assert.equal(out, "@media (width >= 40rem){:where(.g):has(x) .a,.b:hover{color:red}}");
});

test("what Tailwind writes for group-has utilities is caught, built or not", async () => {
  const from = fileURLToPath(new URL("../../app/has-ancestor-probe.css", import.meta.url));
  const input = '@import "tailwindcss/utilities" source(none);'
    + '@source inline("group-has-[[data-state=open]]:opacity-100 group-has-disabled/field:opacity-50 sm:group-has-data-[slot=m]/c:col-start-2");';
  for (const optimize of [true, false]) {
    const { css } = await postcss([tailwind({ optimize }), hasAncestor()]).process(input, { from });
    assert.match(css, /opacity: ?(100|1)%?/);
    assert.doesNotMatch(css, /:is\([^{}]*:has\([^{}]*\) \*\)/, `optimize=${optimize}:\n${css}`);
    assert.match(css, /:where\(\.group\):has\(/);
  }
});
