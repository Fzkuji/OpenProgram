// A long code block or list of a streaming reply is gone on with in place:
// at every piece it looks as the whole text drawn anew, and a piece costs the
// same at any length of the block.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader();
installDom();
const { createElement: h } = await import("react");
const { default: hljs } = await import("highlight.js/lib/core");
const { marked } = await import("marked");
const { MarkdownText } = await import("../../../components/chat/messages/bubbles/markdown-text.tsx");
const { renderMarkdown } = await import("../../../components/chat/messages/bubbles/markdown.ts");
const { typesetMath } = await import("../../../lib/runtime-bridge/dom/markdown-render.ts");

/** Characters read by the highlighter and by the markdown parser. */
let read = 0;
for (const [owner, name] of [[hljs, "highlight"], [marked, "parse"]]) {
  const whole = owner[name];
  owner[name] = (src, ...rest) => { read += src.length; return whole.call(owner, src, ...rest); };
}

/** What a column shows: its elements, and each run of text with the
 *  highlighter's classes around it, however its spans are cut. */
function look(nodes) {
  const out = [];
  const walk = (node, path) => {
    const last = out.at(-1);
    if (node.nodeType === 3) {
      if (last?.path === path) last.text += node.textContent;
      else out.push({ path, text: node.textContent });
      return;
    }
    const highlighted = node.tagName === "SPAN" && /^(?:hljs|language)-/.test(node.className);
    if (!highlighted) out.push(node.cloneNode(false).outerHTML);
    for (const child of node.childNodes) walk(child, highlighted ? `${path} ${node.className}` : path);
    if (!highlighted) out.push(node.tagName);
  };
  for (const node of nodes) walk(node, "");
  return out.filter((part) => part.path !== "" || part.text.trim());
}

const lines = (count, line) => Array.from({ length: count }, (_, n) => line(n)).join("\n");
const python = (n) => ["", `def step_${n}(a, b="x<${n}>"):`, `    """Doc of ${n}`, `    more & more"""`, `    return a + ${n}  # done`][n % 5];
const BLOCKS = {
  "code": `Here:\n\n\`\`\`python\n${lines(250, python)}\n\`\`\`\n\nAfter it.`,
  "code in one long comment": `\`\`\`ts\n/*\n${lines(150, (n) => ` * const line_${n} = "text";`)}\n */\nconst a = 1;\n\`\`\``,
  "code of a language without colours": `~~~whatever\n${lines(150, (n) => `line ${n} <b> & "c"`)}\n~~~`,
  "a script in a page": `\`\`\`html\n<!doctype html>\n<script>\n${lines(150, (n) => `const v${n} = f("${n}", 'b'); // it's ${n}`)}\n</script>\n${lines(90, (n) => `<p class="x">End ${n}</p>`)}\n\`\`\``,
  "a tight list": `Points:\n${lines(150, (n) => `- item **${n}** and \`code\`${n % 4 ? "" : `\n  - under ${n}`}`)}\n\nAfter it.`,
  "a loose list": `${lines(80, (n) => `${n + 1}. item ${n} $x_${n}$\n\n   more of ${n}\n`)}\nAfter it.`,
  "a list that becomes loose": `${lines(60, (n) => `* item ${n} with some words in it`)}\n\n${lines(60, (n) => `* item ${n} with some words in it`)}`,
  "long code in a list item": `1. First\n\n2. Do this:\n\n   \`\`\`python\n${lines(150, (n) => (python(n) ? `   ${python(n)}` : ""))}\n   \`\`\`\n\n3. Last\n\nAfter it.`,
};

/** Read in steps as long as the highlighter's limit allows. */
const PAST_LIMIT = `\`\`\`python\n${lines(3300, python)}`;

for (const [name, src, most = 90] of [...Object.entries(BLOCKS), ["code too long for colours", PAST_LIMIT, 6000]]) {
  test(`${name} is drawn as the whole text would be, whatever the pieces`, async () => {
    let seed = 11, text = "";
    const view = await render(h(MarkdownText, { text, streaming: true }));
    while (text.length < src.length) {
      seed = (seed * 1103515245 + 12345) % 2147483648;
      text = src.slice(0, text.length + 1 + (seed % most));
      await view.rerender(h(MarkdownText, { text, streaming: true }));
      const whole = document.createElement("div");
      whole.innerHTML = renderMarkdown(text, { cache: false, deferLocalImages: true });
      typesetMath(whole);
      const drawn = [...view.container.querySelectorAll(".md-rendered")].flatMap((part) => [...part.childNodes]);
      assert.deepEqual(look(drawn), look(whole.firstElementChild.childNodes), JSON.stringify(text.slice(-60)));
    }
    await view.unmount();
  });
}

test("a finished block has the nodes the normal path draws", async () => {
  for (const name of ["code", "a tight list"]) {
    const src = BLOCKS[name];
    const view = await render(h(MarkdownText, { text: "", streaming: true }));
    for (let end = 40; end < src.length + 40; end += 40) await view.rerender(h(MarkdownText, { text: src.slice(0, end), streaming: true }));
    const whole = document.createElement("div");
    whole.innerHTML = renderMarkdown(src, { cache: false, deferLocalImages: true });
    assert.equal(view.container.querySelector(".md-rendered").innerHTML, whole.firstElementChild.innerHTML);
    await view.unmount();
  }
});

test("a piece of an open block costs the same at any length", async () => {
  for (const [name, src] of [
    ["code", `\`\`\`python\n${lines(1200, python)}`],
    ["a list", lines(900, (n) => `- item **${n}** with some words in it`)],
  ]) {
    const view = await render(h(MarkdownText, { text: "", streaming: true }));
    const half = async (from) => {
      read = 0;
      for (let end = from; end < from + src.length / 2; end += 50) await view.rerender(h(MarkdownText, { text: src.slice(0, end), streaming: true }));
      return read;
    };
    const first = await half(0), second = await half(src.length / 2);
    assert.ok(second <= 1.3 * first, `${name}: ${first} characters read for the first half, ${second} for the second`);
    console.log(`${name}: ${src.length} characters in pieces of 50, ${first} read for the first half, ${second} for the second`);
    await view.unmount();
  }
});

test("what is behind the end keeps its nodes, so a selection there stays", async () => {
  const src = `\`\`\`python\n${lines(400, python)}`;
  const view = await render(h(MarkdownText, { text: src.slice(0, 3000), streaming: true }));
  await view.rerender(h(MarkdownText, { text: src.slice(0, 3040), streaming: true }));
  const line = view.container.querySelector("code").firstChild;
  await view.rerender(h(MarkdownText, { text: src.slice(0, 4000), streaming: true }));
  assert.equal(view.container.querySelector("code").firstChild, line);
  // A button pressed in the card is put back by the next piece, as in a short block.
  view.container.querySelector(".md-code-wrap").setAttribute("aria-pressed", "true");
  await view.rerender(h(MarkdownText, { text: src.slice(0, 4040), streaming: true }));
  assert.equal(view.container.querySelector(".md-code-wrap").getAttribute("aria-pressed"), "false");
  await view.unmount();
});
