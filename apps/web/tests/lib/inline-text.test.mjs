import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader();
installDom();

const { createElement: h } = await import("react");
const {
  decodeHtmlEntities,
  stripPreviewMarkdown,
  renderInlineCode,
  INLINE_CODE_CLASS,
} = await import("../../lib/format-utils/inline-text.tsx");

describe("decodeHtmlEntities", () => {
  test("decodes hex, decimal, and named HTML entities including &#x20;", () => {
    assert.equal(decodeHtmlEntities("You &#x20; 我不太懂"), "You   我不太懂");
    assert.equal(decodeHtmlEntities("A &amp; B &lt;C&gt; &quot;D&quot; &#39;E&#39;"), "A & B <C> \"D\" 'E'");
    assert.equal(decodeHtmlEntities("emoji &#x1F600; &#65;"), "emoji 😀 A");
  });

  test("preserves bare ampersands and URL query parameters without corruption", () => {
    assert.equal(decodeHtmlEntities("https://example.com?a=1&reg=2&copy=3"), "https://example.com?a=1&reg=2&copy=3");
    assert.equal(decodeHtmlEntities("R&D & Ops"), "R&D & Ops");
    assert.equal(decodeHtmlEntities(""), "");
  });
});

describe("stripPreviewMarkdown", () => {
  test("strips headings, emphasis, links, images, lists, blockquotes, and code syntax while decoding entities", () => {
    assert.equal(
      stripPreviewMarkdown("You &#x20; 我不太懂 **OpenProgram** 的 `MotionDrawer`"),
      "You 我不太懂 OpenProgram 的 MotionDrawer",
    );
    assert.equal(
      stripPreviewMarkdown("## Fix `foo_bar` in [select.tsx](file:///a/select.tsx)"),
      "Fix foo_bar in select.tsx",
    );
    assert.equal(
      stripPreviewMarkdown("> - [x] Done with ~~old~~ *italic* and ![diagram](https://x/y.png)"),
      "Done with old italic and diagram",
    );
    assert.equal(
      stripPreviewMarkdown("```ts\nconst x = 1;\n```"),
      "const x = 1;",
    );
    assert.equal(
      stripPreviewMarkdown("First line\n---\n1. Second item"),
      "First line Second item",
    );
  });

  test("reads a table as its cells", () => {
    assert.equal(stripPreviewMarkdown("Sales:\n\n| 门店 | 销量 |\n|---|---:|\n| **东店** | 12 |\n\nUp."), "Sales: 门店, 销量 东店, 12 Up.");
    assert.equal(stripPreviewMarkdown("a | b\n--- | ---\nrun `x | y`"), "a | b run x | y");
  });

  test("preserves snake_case identifiers, bare multiplication, URL query params, and code-span contents", () => {
    assert.equal(stripPreviewMarkdown("Calculate 2 * 3 * 4 + my_var_name"), "Calculate 2 * 3 * 4 + my_var_name");
    assert.equal(
      stripPreviewMarkdown("Check https://example.com?a=1&reg=2&amp;b=3"),
      "Check https://example.com?a=1&reg=2&b=3",
    );
    assert.equal(stripPreviewMarkdown("Literal `**stars**` stays intact"), "Literal **stars** stays intact");
    assert.equal(stripPreviewMarkdown("foo &nbsp; bar"), "foo bar");
  });
});

describe("renderInlineCode", () => {
  test("returns a plain decoded string when no backtick spans exist", () => {
    assert.equal(renderInlineCode("Plain text &amp; &#x20; note"), "Plain text &   note");
    assert.equal(renderInlineCode("Unclosed `backtick stays literal"), "Unclosed `backtick stays literal");
  });

  test("renders inline backtick spans as token-styled code elements", async () => {
    const view = await render(
      h("p", null, renderInlineCode("Use `refuse` or `openprogram doctor` to verify.")),
    );
    const codes = [...view.container.querySelectorAll('code[data-slot="inline-code"]')];
    assert.equal(codes.length, 2);
    assert.deepEqual(
      codes.map((el) => el.textContent),
      ["refuse", "openprogram doctor"],
    );
    assert.equal(codes[0].className, INLINE_CODE_CLASS);
    assert.match(INLINE_CODE_CLASS, /\brounded-xs\b/);
    assert.match(INLINE_CODE_CLASS, /\btext-text-primary\b/);
    assert.equal(view.container.textContent, "Use refuse or openprogram doctor to verify.");
    await view.unmount();
  });

  test("merges optional codeClassName override cleanly", async () => {
    const view = await render(h("p", null, renderInlineCode("Flag `warn`", "text-fs-xs")));
    const code = view.container.querySelector('code[data-slot="inline-code"]');
    assert.ok(code);
    assert.match(code.className, /\btext-fs-xs\b/);
    assert.doesNotMatch(code.className, /\btext-fs-sm\b/);
    await view.unmount();
  });
});
