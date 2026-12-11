import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/clipboard": "export const copyText = async () => true;",
    mermaid: `export default {
      initialize() {},
      async parse(source) { return source.trim().startsWith("graph"); },
      async render(id) { return { svg: "<svg data-id='" + id + "'></svg>" }; },
    };`,
  },
});
installDom();
globalThis.getComputedStyle = () => ({ color: "", colorScheme: "light", fontFamily: "Inter" });

const { codeCard } = await import("../../../lib/chat/markdown/code-card.ts");
const { renderMermaidIn } = await import("../../../lib/chat/markdown/mermaid.ts");

const webRoot = new URL("../../../", import.meta.url);
const readWeb = (rel) => readFileSync(new URL(rel, webRoot), "utf8");

test("codeCard renders .md-code-wrap before .md-code-copy and toggles data-wrap", () => {
  const host = document.createElement("div");
  host.innerHTML = codeCard("ts", "const x = 1;");
  document.body.appendChild(host);

  const card = host.querySelector(".md-code");
  const wrap = card.querySelector(".md-code-wrap");
  const copy = card.querySelector(".md-code-copy");
  assert.ok(wrap, "codeCard must render .md-code-wrap");
  assert.ok(copy, "codeCard must render .md-code-copy");
  assert.equal(wrap.nextElementSibling, copy, ".md-code-wrap sits directly before .md-code-copy");
  assert.equal(wrap.getAttribute("aria-pressed"), "false");
  assert.equal(card.dataset.wrap, undefined);

  wrap.dispatchEvent(new window.Event("click", { bubbles: true }));
  assert.equal(card.dataset.wrap, "true");
  assert.equal(wrap.getAttribute("aria-pressed"), "true");

  wrap.dispatchEvent(new window.Event("click", { bubbles: true }));
  assert.equal(card.dataset.wrap, undefined);
  assert.equal(wrap.getAttribute("aria-pressed"), "false");

  host.remove();
});

test("mermaid toggle still sits directly before .md-code-copy when .md-code-wrap is present", async () => {
  const host = document.createElement("div");
  host.innerHTML = codeCard("mermaid", "graph TD; A--&gt;B");
  document.body.appendChild(host);

  const card = host.querySelector(".md-code");
  const copy = card.querySelector(".md-code-copy");
  renderMermaidIn(host);
  await new Promise((resolve) => setTimeout(resolve, 10));
  const toggle = card.querySelector(".md-mermaid-toggle");
  assert.ok(toggle, "mermaid toggle must be inserted");
  assert.equal(toggle.nextElementSibling, copy);
  host.remove();
});

test("chat CSS contracts: scrollable code cards, neutral inline code, callout spacing, thinking markdown, and light-theme contrast", () => {
  const bubbles = readWeb("app/styles/chat/messages/bubbles.css");
  const execution = readWeb("app/styles/chat/execution/execution-strip.css");
  const taskBlock = readWeb("app/styles/chat/execution/task-block.css");
  const fileLinks = readWeb("app/styles/chat/messages/file-links.css");
  const syntax = readWeb("app/styles/base/syntax.css");
  const thinkingTranslate = readWeb("components/chat/messages/execution/thinking-translate.tsx");

  assert.match(
    bubbles,
    /\.message\.assistant \.message-content\s*\{[^}]*color:\s*color-mix\(in srgb,\s*var\(--text-bright\)\s*88%,\s*var\(--text-primary\)\);/s,
  );
  assert.match(bubbles, /\.message-content \.md-rendered\s*\{\s*display:\s*block;\s*\}/);
  assert.match(
    bubbles,
    /\.message\.assistant \.message-content \.md-rendered > p \+ :is\(ul, ol\)\s*\{\s*margin-top:\s*8px;\s*\}/,
  );

  const codeCardRule = bubbles.match(/\.md-rendered \.md-code\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(codeCardRule, /border-radius:\s*var\(--radius-xl\);/);
  const codePreRule = bubbles.match(/\.md-rendered \.md-code pre\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(codePreRule, /font-size:\s*var\(--fs-xs\);/);
  assert.match(codePreRule, /white-space:\s*pre;/);
  assert.match(codePreRule, /word-break:\s*normal;/);
  assert.match(bubbles, /\.md-rendered \.md-code\[data-wrap="true"\] pre\s*\{[^}]*white-space:\s*pre-wrap;/s);

  const tableRule = bubbles.match(/\.message-content \.md-table\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(tableRule, /border-radius:\s*var\(--radius-xl\);/);
  const tableElRule = bubbles.match(/\.message-content table\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(tableElRule, /font-size:\s*var\(--fs-xs\);/);

  const inlineCodeRule = bubbles.match(/\.message-content code\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.doesNotMatch(inlineCodeRule, /--accent-red/);
  assert.match(inlineCodeRule, /font-size:\s*0\.875em;/);
  assert.match(inlineCodeRule, /font-weight:\s*400;/);

  const toggleRule = execution.match(/\.tl-toggle\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(toggleRule, /font-size:\s*var\(--fs-chat\);/);
  const tbHeadRule = taskBlock.match(/\.tb-head\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(tbHeadRule, /font-size:\s*var\(--fs-chat\);/);

  assert.match(bubbles, /\.message-content \.callout-content > \* \+ \*\s*\{[^}]*margin-top:\s*10px;/s);
  assert.match(execution, /\.tl-step-body \.chat-text\b/);
  const stepBodyRule = execution.match(/\.tl-step-body\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(stepBodyRule, /background:\s*transparent;/);
  assert.match(stepBodyRule, /border-left:\s*2px solid\b/);
  assert.match(execution, /\.tl-step-body:has\(> \.tl-mcp-app\)\s*\{[^}]*border:\s*0\.5px solid\b/s);
  assert.doesNotMatch(thinkingTranslate, /\btitle=/);

  assert.doesNotMatch(fileLinks, /var\(--accent\)/);
  assert.match(syntax, /\.hljs-name,\s*\.hljs-tag\b/);

  for (const theme of ["light", "beige-light", "custom-light", "vivid-light"]) {
    const css = readWeb(`app/styles/themes/${theme}.css`);
    assert.match(css, /--accent-cyan:\s*#087f8c;/, `${theme} --accent-cyan`);
    assert.match(css, /--accent-purple:\s*#7c3aed;/, `${theme} --accent-purple`);
  }
});
