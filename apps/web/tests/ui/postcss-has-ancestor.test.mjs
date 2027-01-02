import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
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

test("group-hover, group-focus, group-active, and group-data utilities also hoist the group ancestor to keep Blink invalidation narrow", () => {
  assert.equal(
    rewriteSelector(".group-hover\\:opacity-100:is(:where(.group):hover *)"),
    ":where(.group):hover .group-hover\\:opacity-100",
  );
  assert.equal(
    rewriteSelector(".group-hover\\/navrow\\:opacity-60:is(:where(.group\\/navrow):hover *)"),
    ":where(.group\\/navrow):hover .group-hover\\/navrow\\:opacity-60",
  );
  assert.equal(
    rewriteSelector(".group-focus-visible\\:opacity-100:is(:where(.group):focus-visible *)"),
    ":where(.group):focus-visible .group-focus-visible\\:opacity-100",
  );
  assert.equal(
    rewriteSelector(".group-active\\:bg-text-primary:is(:where(.group):active *)"),
    ":where(.group):active .group-active\\:bg-text-primary",
  );
  assert.equal(
    rewriteSelector('.group-data-\\[menu-open\\]\\:opacity-100:is(:where(.group)[data-menu-open] *)'),
    ':where(.group)[data-menu-open] .group-data-\\[menu-open\\]\\:opacity-100',
  );
  assert.equal(
    rewriteSelector('.group-data-\\[size\\=default\\]\\/switch\\:data-checked\\:translate-x-\\[14px\\]:is(:where(.group\\/switch)[data-size="default"] *):where([data-state="checked"])'),
    ':where(.group\\/switch)[data-size="default"] .group-data-\\[size\\=default\\]\\/switch\\:data-checked\\:translate-x-\\[14px\\]:where([data-state="checked"])',
  );
});

test("other selectors come back unchanged", () => {
  for (const selector of [
    ".has-x\\:y:has(> [data-slot=field])",
    ".peer-has-x\\:y:is(:where(.peer):has(x) ~ *)",
    ".peer-disabled\\:opacity-50:is(:where(.peer):disabled ~ *)",
    ".a .b:is(:where(.g):has(x) *)",
    ".a .b:is(:where(.group):hover *)",
    ".two:is(:where(.g):has(x) *):is(:where(.h):has(y) *)",
    ".two:is(:where(.group):hover *):is(:where(.group\\/row):focus-within *)",
    '.dark\\:x:where(:root:not([data-theme-mode="light"]), :root:not([data-theme-mode="light"]) *):has(y)',
    '.esc\\:is\\(\\:has\\(x\\)_\\*\\)\\:z[data-a=":is(:has(x) *)"]',
  ]) assert.equal(rewriteSelector(selector), selector);
});

test("the plugin rewrites each selector of a list, inside at-rules too", async () => {
  const css = "@media (width >= 40rem){.a:is(:where(.g):has(x) *),.b:hover{color:red}}";
  const { css: out } = await postcss([hasAncestor()]).process(css, { from: undefined });
  assert.equal(out, "@media (width >= 40rem){:where(.g):has(x) .a,.b:hover{color:red}}");
});

test("what Tailwind writes for group-has and group-hover utilities is caught, built or not", async () => {
  const from = fileURLToPath(new URL("../../app/has-ancestor-probe.css", import.meta.url));
  const input = '@import "tailwindcss/utilities" source(none);'
    + '@source inline("group-has-[[data-state=open]]:opacity-100 group-has-disabled/field:opacity-50 sm:group-has-data-[slot=m]/c:col-start-2 group-hover:opacity-100 group-hover/navrow:opacity-60 group-focus-visible:opacity-100 group-data-[menu-open]:opacity-100");';
  for (const optimize of [true, false]) {
    const { css } = await postcss([tailwind({ optimize }), hasAncestor()]).process(input, { from });
    assert.match(css, /opacity: ?(100|1)%?/);
    assert.doesNotMatch(css, /:is\([^{}]*:has\([^{}]*\) \*\)/, `optimize=${optimize}:\n${css}`);
    assert.doesNotMatch(css, /:is\(:where\(\.group[^)]*\)[^{}]* \*\)/, `optimize=${optimize}:\n${css}`);
    assert.match(css, /:where\(\.group\):has\(/);
    assert.match(css, /:where\(\.group\):hover /);
  }
});

const refused = async (css, from = "/app/some.css") => {
  try {
    await postcss([hasAncestor()]).process(css, { from });
    return null;
  } catch (error) { return error.message; }
};

test("a :has() rule that restyles the conversation fails the build with its reason", async () => {
  // Each once shipped; together they cost 17 ms a streamed word at 300 turns.
  for (const [selector, reason] of [
    [".has-content:has(>[data-slot=field-content])>[role=radio]", /named by no class or id/],
    [":where(.group\\/field):has(x) [data-part]", /named by no class or id/],
    [".inputArea:has([data-open]) > *", /named by no class or id/],
    ['[data-phone-layout] :has(> [data-composer-text])', /every element of the page/],
    [".badge > :has(svg)", /every element of the page/],
    [".panel:has(#mount > *)", /looks for `\*`/],
    [".x:is(.group:has(y) .a .b *) .z", /goes on to another element/],
    [".phone-conversation:has(.message[data-phone-pressed]) .message:not([data-phone-pressed])", /around the transcript/],
    ["html:has(dialog) .scrim", /around the transcript/],
    [".app .center-col:has([data-canvas-overview], [data-canvas-landing])", /around the transcript/],
    [".center-pane-chat:has(> .a > .b:nth-of-type(3)) .dag-zoom-column", /around the transcript/],
    [":where(#chatView):has(x) .anchor", /around the transcript/],
    [":global(.chat-area):has(.welcome)", /around the transcript/],
  ]) assert.match(await refused(`.ok{color:red}${selector}{color:red}`) ?? "accepted", reason, selector);
  assert.match(await refused(".a{.b:has(x) &{[role=radio]&{color:red}}&:has(>p)>[role=radio]{color:red}}"), /named by no class or id/, "nested rules are read whole");
});

test("a :has() rule of one component is accepted, and a library's sheet is left alone", async () => {
  for (const selector of [
    ".field:has(> textarea)",
    ".tab:has(.target:focus-visible)",
    ".card:has(.dark) .card-track",
    ".card:has(.dark) > :where(.a, :global(.b))",
    ".app:has(> .center-col[data-split]) .sidebar",
    ".dark\\:x:where(:root:not([data-theme]), :root:not([data-theme]) *):has([data-checked])",
    ".application:has(.x) .y",
    "[data-sheet]:has([data-open])",
    ".row:not(:has(+ .row))",
  ]) assert.equal(await refused(`${selector}{color:red}`), null, selector);
  assert.equal(await refused("html:has(x) *{color:red}", "/app/node_modules/lib/lib.css"), null);
});

test("the app's own sheets and its Tailwind utilities pass", async () => {
  const from = fileURLToPath(new URL("../../app/globals.css", import.meta.url));
  const plugins = [tailwind({ optimize: false }), hasAncestor()];
  const { css } = await postcss(plugins).process(readFileSync(from, "utf8"), { from });
  assert.match(css, /:has\(/);
  for (const dir of ["app", "components"]) {
    const root = new URL(`../../${dir}/`, import.meta.url);
    for (const name of readdirSync(root, { recursive: true }).filter((file) => file.endsWith(".module.css"))) {
      const file = fileURLToPath(new URL(name, root));
      assert.equal(await refused(readFileSync(file, "utf8"), file), null, name);
    }
  }
});
