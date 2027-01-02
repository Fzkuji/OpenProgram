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

test("chat CSS contracts: scrollable code cards, neutral inline code, callout spacing, thinking markdown, typography, flat user card, and light-theme contrast", () => {
  const bubbles = readWeb("app/styles/chat/messages/bubbles.css");
  const execution = readWeb("app/styles/chat/execution/execution-strip.css");
  const taskBlock = readWeb("app/styles/chat/execution/task-block.css");
  const fileLinks = readWeb("app/styles/chat/messages/file-links.css");
  const syntax = readWeb("app/styles/base/syntax.css");
  const documentCss = readWeb("app/styles/base/document.css");
  const typeCss = readWeb("app/styles/design/type.css");
  const tailwindCss = readWeb("app/styles/design/tailwind.css");
  const fontStacks = readWeb("lib/prefs/appearance/font-stacks.ts");
  const thinkingTranslate = readWeb("components/chat/messages/execution/thinking-translate.tsx");

  const colorCss = readWeb("app/styles/design/color.css");

  assert.match(colorCss, /--md-code-ink:\s*light-dark\(#2457b8,\s*#8ab4f8\);/);
  assert.match(colorCss, /--md-code-bg:\s*light-dark\(rgba\(37,\s*99,\s*235,\s*0\.025\),\s*rgba\(138,\s*180,\s*248,\s*0\.055\)\);/);
  assert.match(colorCss, /--md-link:\s*light-dark\(#2457b8,\s*#8ab4f8\);/);
  assert.match(colorCss, /--md-quote-border:\s*light-dark\(rgba\(37,\s*99,\s*235,\s*0\.42\),\s*rgba\(138,\s*180,\s*248,\s*0\.45\)\);/);
  assert.match(colorCss, /--hl-comment:\s*light-dark\(#4a7c59,\s*#6a9955\);/);

  assert.match(fontStacks, /export const DEFAULT_FONT:\s*FontKey\s*=\s*"system";/);
  assert.match(typeCss, /--font-sans:\s*-apple-system,[^;]*'PingFang SC'/);
  assert.match(typeCss, /--font-mono:[^;]*'Google Sans Code/);
  assert.match(tailwindCss, /--font-sans:\s*-apple-system,[^;]*"PingFang SC"/);
  assert.match(tailwindCss, /--font-mono:[^;]*"Google Sans Code/);
  assert.match(bubbles, /font-feature-settings:\s*"zero" 0;/);
  assert.match(documentCss, /html\[data-tabular-nums="on"\]/);
  assert.doesNotMatch(documentCss, /html:not\(\[data-tabular-nums="off"\]\)/);
  assert.match(documentCss, /font-optical-sizing:\s*auto;/);
  assert.doesNotMatch(documentCss, /"wdth"\s*92/);
  assert.match(typeCss, /--fw-chat:\s*430;/);
  assert.match(bubbles, /:is\(html\[data-font="system"\],\s*html:not\(\[data-font\]\)\)\s*\.message\.assistant \.message-content\s*\{\s*font-weight:\s*var\(--fw-chat\);\s*\}/);
  assert.match(bubbles, /html\[data-font="google-sans"\]\s*\.message\.assistant \.message-content\s*\{[^}]*font-variation-settings:\s*"ROND" 0,\s*"slnt" 0,\s*"wdth" 92;/s);

  const headingRule = bubbles.match(/\.message-content :is\(h1, h2, h3, h4, h5, h6\)\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(headingRule, /font-weight:\s*600;/);
  assert.match(bubbles, /\.message-content h1\s*\{[^}]*font-size:\s*var\(--fs-title\);/s);
  assert.match(bubbles, /\.message-content h2\s*\{[^}]*font-size:\s*var\(--fs-md\);/s);
  assert.match(bubbles, /\.message-content :is\(h3, h4\)\s*\{[^}]*font-size:\s*var\(--fs-chat\);/s);

  const quoteRule = bubbles.match(/\.message-content blockquote\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(quoteRule, /border-left:\s*3px solid var\(--md-quote-border\);/);

  const userRowRule = bubbles.match(/\.message\.user\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(userRowRule, /align-items:\s*flex-end;/);
  const userCardRule = bubbles.match(/\.message\.user \.message-content\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(userCardRule, /box-shadow:\s*var\(--composer-shadow\);/);
  assert.match(userCardRule, /width:\s*fit-content;/);
  assert.match(userCardRule, /max-width:\s*clamp\(75%,\s*calc\(47% \+ 175px\),\s*88%\);/);

  const assistantRule = bubbles.match(/\.message\.assistant\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(assistantRule, /--reply-gap:\s*14px;/);
  assert.match(
    bubbles,
    /\.message\.assistant \.message-content\s*\{[^}]*color:\s*color-mix\(in srgb,\s*var\(--text-bright\)\s*78%,\s*var\(--text-primary\)\);[^}]*line-height:\s*1\.5;/s,
  );
  const listRule = bubbles.match(/\.message-content ul,\s*\.message-content ol\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(listRule, /padding-left:\s*20px;/);
  assert.match(bubbles, /\.message-content ul ul\s*\{\s*list-style-type:\s*disc;\s*\}/);
  assert.match(bubbles, /\.message-content a\[href\][^{]*\{\s*[^}]*color:\s*var\(--md-link\);[^}]*text-decoration-color:\s*transparent;/s);
  assert.match(bubbles, /\.message-content \.md-rendered\s*\{\s*display:\s*grid;/);

  const codeCardRule = bubbles.match(/\.md-rendered \.md-code\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(codeCardRule, /border-radius:\s*var\(--radius-lg\);/);
  const codePreRule = bubbles.match(/\.md-rendered \.md-code pre\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(codePreRule, /font-size:\s*var\(--fs-chat\);/);
  assert.match(codePreRule, /white-space:\s*pre;/);
  assert.match(codePreRule, /word-break:\s*normal;/);
  assert.match(bubbles, /\.md-rendered \.md-code\[data-wrap="true"\] pre\s*\{[^}]*white-space:\s*pre-wrap;/s);

  const tableRule = bubbles.match(/\.message-content \.md-table\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(tableRule, /overflow-x:\s*auto;/);
  const tableElRule = bubbles.match(/\.message-content table\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(tableElRule, /font-size:\s*var\(--fs-chat\);/);
  const tableCodeRule = bubbles.match(/\.message-content :is\(th, td\) code\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(tableCodeRule, /overflow-wrap:\s*normal;/);
  assert.doesNotMatch(tableCodeRule, /(?:background|box-shadow|color):/);

  const inlineCodeRule = bubbles.match(/\.message-content code\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.doesNotMatch(inlineCodeRule, /--accent-red/);
  assert.match(inlineCodeRule, /font-family:\s*inherit;/);
  assert.match(inlineCodeRule, /color:\s*var\(--md-code-ink\);/);
  assert.match(inlineCodeRule, /background:\s*var\(--md-code-bg\);/);
  assert.match(inlineCodeRule, /border:\s*0;/);
  assert.match(inlineCodeRule, /border-radius:\s*var\(--radius-xs\);/);
  assert.match(inlineCodeRule, /font-size:\s*1em;/);

  const toggleRule = execution.match(/\.tl-toggle\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(toggleRule, /font-size:\s*var\(--fs-chat\);/);
  const tbHeadRule = taskBlock.match(/\.tb-head\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(tbHeadRule, /font-size:\s*var\(--fs-chat\);/);

  const iconInnerRule = execution.match(/\.tl-step-icon > div\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(iconInnerRule, /filter:\s*saturate\(0\.18\);/);
  assert.match(execution, /\.tl-step-icon\.is-running > div,\s*\.tl-step-icon\.is-error > div\s*\{[^}]*filter:\s*none;/s);

  const stepTargetRule = execution.match(/\.tl-step-target\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(stepTargetRule, /padding:\s*0;/);
  assert.match(stepTargetRule, /background:\s*transparent;/);

  assert.match(bubbles, /\.message-content \.callout-content > \* \+ \*\s*\{[^}]*margin-top:\s*10px;/s);
  assert.match(execution, /\.tl-step-body \.chat-text\b/);
  const stepBodyRule = execution.match(/\.tl-step-body\s*\{([^}]*)\}/)?.[1] ?? "";
  assert.match(stepBodyRule, /background:\s*transparent;/);
  assert.match(stepBodyRule, /border-left:\s*1\.5px solid\b/);
  assert.match(execution, /\.tl-step-body\.is-mcp-app\s*\{[^}]*border:\s*0\.5px solid\b/s);
  assert.doesNotMatch(thinkingTranslate, /\btitle=/);

  assert.doesNotMatch(fileLinks, /var\(--accent\)/);
  assert.match(fileLinks, /text-decoration-color:\s*transparent;/);
  assert.match(fileLinks, /a\.md-file-link code\s*\{\s*color:\s*var\(--md-link\);\s*background:\s*transparent;/);
  assert.match(syntax, /\.hljs-name,\s*\.hljs-tag\b/);
  assert.match(syntax, /\.hljs-comment,\s*\.hljs-quote,\s*\.hljs-meta\s*\{\s*color:\s*var\(--hl-comment\);\s*font-style:\s*normal;/);

  for (const theme of ["light", "beige-light", "custom-light", "vivid-light"]) {
    const css = readWeb(`app/styles/themes/${theme}.css`);
    assert.match(css, /--accent-cyan:\s*#087f8c;/, `${theme} --accent-cyan`);
    assert.match(css, /--accent-purple:\s*#7c3aed;/, `${theme} --accent-purple`);
  }
});
