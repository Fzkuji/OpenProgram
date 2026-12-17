// Chat markdown is sanitized before it reaches a bubble. marked does not
// sanitize, and content the model relays from tools (fetched pages, repo
// files, MCP results, channel messages) lands here. Rail previews and the
// skill page are covered by untrusted-markdown-surfaces.test.mjs.
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom } from "../../../_support/dom.mjs";

installLoader();
installDom();
const { renderMd, sanitizeHtml } = await import("../../../../lib/runtime-bridge/dom/markdown-render.ts");
const { renderMarkdown, renderUserMarkdown } = await import("../../../../components/chat/messages/bubbles/markdown.ts");

function dom(html) {
  const host = document.createElement("div");
  host.innerHTML = html;
  return host;
}
const handlers = (host) => [...host.querySelectorAll("*")]
  .flatMap((el) => [...el.attributes].map((attr) => attr.name))
  .filter((name) => name.toLowerCase().startsWith("on"));

describe("renderMd (assistant bubbles)", () => {
  test("renders markdown and reuses the sanitized HTML for the same source", () => {
    const html = renderMd("hello **world**");
    assert.ok(dom(html).querySelector("strong"));
    assert.equal(renderMd("hello **world**"), html);
  });

  test("strips every on* handler", () => {
    const host = dom(renderMd('<img src="/a.png" onerror="x()"> <a href="/b" onclick="x()" onMouseOver="x()">b</a>'));
    assert.ok(host.querySelector("img"));
    assert.deepEqual(handlers(host), []);
  });

  test("drops javascript: and data:text/html URLs but keeps safe ones", () => {
    const host = dom(renderMd([
      "[js](javascript:alert(1))",
      '<a href=" JavaScript:alert(1)">spaced</a>',
      '<a href="data:text/html,<script>alert(1)</script>">html</a>',
      '<a href="file:///etc/passwd">file</a>',
      '<a href="//evil.example/x">proto</a>',
      '<img src="data:image/png;base64,AAAA">',
      '<img src=".figure-preview/fig.png" alt="fig">',
      "[web](https://example.com) [mail](mailto:a@b.c) [rel](/docs) [frag](#x) [bare](.figure-preview/fig.png)",
    ].join("\n\n")));
    const hrefs = [...host.querySelectorAll("a")].map((a) => a.getAttribute("href"));
    assert.deepEqual(hrefs, [null, null, null, null, null, "https://example.com", "mailto:a@b.c", "/docs", "#x", ".figure-preview/fig.png"]);
    assert.deepEqual([...host.querySelectorAll("img")].map((i) => i.getAttribute("src")), ["data:image/png;base64,AAAA", ".figure-preview/fig.png"]);
  });

  test("drops embedding, script and form tags with their contents", () => {
    const host = dom(renderMd([
      '<iframe src="https://evil.example"></iframe>',
      '<object data="x.swf"></object><embed src="x.swf">',
      "<script>window.__x = 1</script><style>body{}</style>",
      '<form action="/steal"><input name="q"></form>',
    ].join("\n")));
    assert.equal(host.querySelector("iframe, object, embed, script, style, form, input"), null);
  });

  test("drops SVG and MathML subtrees, including SMIL href mutation", () => {
    for (const input of [
      '<svg><a href="#safe"><text>run</text><animate attributeName="href" values="javascript:window.__smil_xss=1"/></a></svg>',
      '<math><mtext href="javascript:window.__mathml_xss=1">run</mtext></math>',
    ]) {
      const html = renderMd(input);
      assert.equal(dom(html).querySelector("svg, math, animate"), null);
      assert.equal(html.includes("javascript:"), false);
    }
  });

  test("restores math as escaped text, so HTML in a formula never becomes an element", () => {
    // Control: the same markup outside the renderer does become an element.
    assert.ok(dom('<img src="x" onerror="window.__xss=1">').querySelector("img"));
    for (const input of [
      '$$<img src="x" onerror="window.__xss=1">$$',
      '$<img src="x" onerror="window.__xss=1">$',
      '\\[<img src="x" onerror="window.__xss=1">\\]',
      '\\(<img src="x" onerror="window.__xss=1">\\)',
    ]) {
      const host = dom(renderMd(input));
      assert.equal(host.querySelector("img, [onerror]"), null, input);
      assert.equal(host.textContent.trim(), input);
    }
  });

  test("a dollar sign inside a formula is not read as replacement syntax", () => {
    for (const formula of ["$$a $& b $' c $1$$", "$p $` q$"]) {
      assert.equal(dom(renderMd(formula)).textContent.trim(), formula);
    }
  });

  test("sanitizeHtml on its own keeps text and safe markup", () => {
    assert.equal(sanitizeHtml("<p>ok <em>fine</em></p>"), "<p>ok <em>fine</em></p>");
  });

  test("strips layout-hijacking class, style, and id attributes from raw HTML while keeping markdown classes", () => {
    const html = renderMd([
      '<header class="sticky top-0 z-40 bg-background" id="chatArea" style="position:fixed;inset:0"><div class="flex max-w-7xl">text</div></header>',
      "",
      "```html",
      '<div class="sticky">code</div>',
      "```",
      "",
      "> [!NOTE]",
      "> keep callout",
      "",
      "| a | b |",
      "|:---|---:|",
      "| L | R |",
      "",
      "ref[^1]",
      "",
      "[^1]: note",
    ].join("\n"));
    const host = dom(html);
    const header = host.querySelector("header");
    assert.ok(header);
    assert.ok(!header.getAttribute("class"));
    assert.ok(!header.getAttribute("style"));
    assert.equal(header.getAttribute("id"), null);
    assert.ok(!header.querySelector("div")?.getAttribute("class"));
    assert.equal(html.includes("top-0"), false);
    assert.equal(html.includes("position:fixed"), false);

    const code = host.querySelector("pre > code");
    assert.ok(code?.classList.contains("language-html"));
    assert.ok(host.querySelector(".callout"));
    const tds = [...host.querySelectorAll("td")];
    assert.equal(tds[0]?.getAttribute("align"), "left");
    assert.equal(tds[1]?.getAttribute("align"), "right");
    assert.match(sanitizeHtml('<table><tr><td style="text-align:center">c</td></tr></table>'), /text-align:\s*center/i);
    assert.ok(host.querySelector('#footnote-1'));
    assert.ok(host.querySelector('#footnote-ref-1'));
  });
});

describe("renderMarkdown (chat bubble wrapper)", () => {
  test("wraps each table in its .md-table scroll container", () => {
    const host = dom(renderMarkdown("| a | b |\n|---|---|\n| 1 | 2 |"));
    const table = host.querySelector("table");
    assert.ok(table);
    assert.ok(table.parentElement.classList.contains("md-table"));
  });

  test("keeps the sanitizer between marked and the bubble", () => {
    const host = dom(renderMarkdown('hi <img src="x" onerror="x()"> [go](javascript:x())'));
    assert.deepEqual(handlers(host), []);
    assert.equal(host.innerHTML.includes("javascript:"), false);
  });

  test("adds Preview toggle to ```svg code blocks and renders safely inside <img>", () => {
    const host = dom(renderMarkdown('```svg\n<svg width="10" height="10"><rect width="10" height="10"/></svg>\n```'));
    const btn = host.querySelector(".md-code-svg-toggle");
    assert.ok(btn);
    document.body.append(host);
    try {
      btn.click();
      const img = host.querySelector(".md-code-svg-preview img");
      assert.ok(img);
      assert.match(img.getAttribute("src") ?? "", /^data:image\/svg\+xml;charset=utf-8,/);
      assert.equal(host.querySelector(".md-code-svg-preview svg"), null);
      btn.click();
      assert.equal(host.querySelector(".md-code-svg-preview")?.hidden, true);
    } finally {
      host.remove();
    }
  });

  test("adds Preview toggle to ```html code blocks and mounts sandboxed .op-visual preview", () => {
    const host = dom(renderMarkdown('```html\n<div class="card"><b>Hi</b></div>\n```'));
    const card = host.querySelector(".md-code");
    const btn = host.querySelector(".md-code-html-toggle");
    assert.ok(btn);
    document.body.append(host);
    try {
      btn.click();
      const box = host.querySelector(".md-code-html-preview");
      assert.ok(box);
      assert.equal(card?.dataset.html, "preview");
      assert.equal(btn.getAttribute("aria-pressed"), "true");
      assert.ok(box.querySelector(".op-visual > .op-visual-source")?.textContent.includes('<div class="card">'));
      btn.click();
      assert.equal(box.hidden, true);
      assert.equal(card?.dataset.html, undefined);
      assert.equal(btn.getAttribute("aria-pressed"), "false");
    } finally {
      host.remove();
    }
  });
});

describe("renderUserMarkdown (user and channel-peer bubbles)", () => {
  test("raw HTML stays visible text, URL schemes are filtered, and emphasis still renders", () => {
    const host = dom(renderUserMarkdown('**bold** <img src="x" onerror="window.__user_xss=1"> [go](javascript:window.__user_xss=1)'));
    assert.ok(host.querySelector("strong"));
    assert.equal(host.querySelector("img, [onerror]"), null);
    assert.ok(host.textContent.includes("<img"));
    assert.equal(host.innerHTML.includes("javascript:"), false);
  });
});
