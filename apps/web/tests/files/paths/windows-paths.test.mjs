/**
 * An absolute Windows path (`C:\…`, `C:/…`, `\\server\share\…`) stays a local
 * file on every way it is opened: a link or an image in a reply, the browser
 * tab's address bar, an HTML file shown as a page, and a copied path.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/net/ws/ws-request": "export const wsRequest = async () => null;",
    "@/lib/tabs/center-tabs-store": [
      "const state = {",
      "  openPagePreview: (session, page) => { globalThis.__opened.push(['page', session, page.url, page.title]); return true; },",
      "  openFilePreview: (session, target) => { globalThis.__opened.push(['file', session, target.path]); return true; },",
      "};",
      "export const useCenterTabs = { getState: () => state };",
    ].join("\n"),
  },
});
installDom({ pathname: "/chat" });
globalThis.__opened = [];

const { renderMarkdown } = await import("../../../components/chat/messages/bubbles/markdown.ts");
const paths = await import("../../../lib/files/prose-file-paths.ts");
const { fileUrlFromPath, localPathFromUrl } = await import("../../../lib/files/local-file-url.ts");
const { normalizeWebUrl } = await import("../../../lib/tabs/center-tab-ids.ts");
const { openLocalFile } = await import("../../../lib/files/open-local-file.ts");
const { presentTool } = await import("../../../components/chat/messages/execution/tool-presentation.ts");

function rendered(markdown, selector) {
  const host = document.createElement("div");
  host.innerHTML = renderMarkdown(markdown, { deferLocalImages: true });
  return host.querySelector(selector);
}
const linkPath = (markdown) => paths.localPathHref(rendered(markdown, "a")?.getAttribute("href") ?? "");
const imagePath = (markdown) => paths.imageSrcPath(rendered(markdown, "img")?.getAttribute("data-local-src") ?? "");

test("a link in a reply names the file it was written for", () => {
  for (const [target, path] of [
    ["C:\\Users\\me\\out\\plan.pptx", "C:\\Users\\me\\out\\plan.pptx"],
    ["C:/Users/me/out/plan.pptx", "C:/Users/me/out/plan.pptx"],
    ["C:\\Users\\me\\My Files\\plan (1).pptx", "C:\\Users\\me\\My Files\\plan (1).pptx"],
    ["C:/Users/me/My Files/plan.pptx", "C:/Users/me/My Files/plan.pptx"],
    // `\.` and `\_` are Markdown escapes everywhere but in a path.
    ["C:\\Users\\me\\.config\\_notes\\a.md", "C:\\Users\\me\\.config\\_notes\\a.md"],
    ["<C:\\Users\\me\\My Files\\.a\\b.md>", "C:\\Users\\me\\My Files\\.a\\b.md"],
    ["C:\\work\\a.py:12", "C:\\work\\a.py"],
    ["file:///C:/Users/me/a.pdf", "C:/Users/me/a.pdf"],
    ["file:///C:\\Users\\me\\a.pdf", "C:\\Users\\me\\a.pdf"],
    ["<file:///C:/Users/me/My Files/a.pdf>", "C:/Users/me/My Files/a.pdf"],
    ["file:///Users/me/a.pdf", "/Users/me/a.pdf"],
    ["/Users/me/a.pdf", "/Users/me/a.pdf"],
  ]) assert.equal(linkPath(`Saved [the file](${target}).`), path, target);
  assert.equal(rendered("[plan](C:\\out\\plan.pptx)", "a").textContent, "plan");
});

test("an image in a reply names its file", () => {
  for (const [target, path] of [
    ["C:\\Users\\me\\.openprogram\\chart.png", "C:\\Users\\me\\.openprogram\\chart.png"],
    ["C:/Users/me/chart.png", "C:/Users/me/chart.png"],
    ["C:/Users/me/My Files/chart.png", "C:/Users/me/My Files/chart.png"],
    ["/Users/me/chart.png", "/Users/me/chart.png"],
  ]) assert.equal(imagePath(`![the chart](${target})`), path, target);
  assert.equal(rendered("![the chart](C:\\out\\chart.png)", "img").getAttribute("alt"), "the chart");
});

test("brackets, an image or a definition around the path keep its separators", () => {
  const path = "C:\\Users\\me\\_out\\.a\\foo[1].md";
  assert.equal(linkPath(`[foo[1].md](${path})`), path);
  assert.equal(rendered(`[foo[1].md](${path})`, "a").textContent, "foo[1].md");
  assert.equal(linkPath("[C:\\out\\](C:\\_out\\a.md)"), "C:\\_out\\a.md", "a text that ends in a separator");
  assert.equal(linkPath("[a [b](https://example.com/b)"), null, "an open bracket takes no link after it");

  const thumbnail = "[![i](C:\\a\\.b\\c.png)](C:\\a\\.b\\_full.png)";
  assert.equal(linkPath(thumbnail), "C:\\a\\.b\\_full.png");
  assert.equal(imagePath(thumbnail), "C:\\a\\.b\\c.png");

  for (const [definition, target] of [
    ["C:\\a\\_b.md", "C:\\a\\_b.md"],
    ['C:\\a\\.b.md "The file"', "C:\\a\\.b.md"],
    ["<C:\\My Files\\_b.md>", "C:\\My Files\\_b.md"],
    ["C:/a/_b.md", "C:/a/_b.md"],
    ["/a/_b.md", "/a/_b.md"],
  ]) {
    assert.equal(linkPath(`See [a][1].\n\n[1]: ${definition}`), target, definition);
    assert.equal(imagePath(`![a][1]\n\n[1]: ${definition}`), target, definition);
  }
  assert.equal(rendered("[a][1]\n\n[1]: https://example.com/a\\_b", "a").getAttribute("href"), "https://example.com/a_b");
});

test("bracketed text with many backslashes renders in linear time", () => {
  // Two readings per backslash double the work with each one.
  const text = `[${"\\a".repeat(28)}] tail`;
  const start = performance.now();
  assert.match(renderMarkdown(text), /tail/);
  assert.ok(performance.now() - start < 2000, "28 backslashes");
  assert.match(renderMarkdown(`[${"\\a".repeat(5000)}] tail`), /tail/);
});

test("a scheme is still no drive, and scripts still lose their address", () => {
  for (const target of ["javascript:alert(1)", "vbscript:x", "ftp://host/a.pdf", "x:alert(1)"]) {
    assert.equal(rendered(`<a href="${target}">x</a>`, "a").hasAttribute("href"), false, target);
  }
});

test("a file:// code span names the drive path", () => {
  assert.equal(paths.codeSpanPath("file:///C:/out/plan.pptx"), "C:/out/plan.pptx");
});

test("the address bar opens a Windows path instead of searching for it", () => {
  assert.equal(normalizeWebUrl("C:\\Users\\me\\my page#1.html"), "file:///C:/Users/me/my%20page%231.html");
  assert.equal(normalizeWebUrl("c:/Users/me/a.html"), "file:///c:/Users/me/a.html");
  assert.equal(normalizeWebUrl('"C:\\Users\\me\\a.html"'), "file:///C:/Users/me/a.html", "File Explorer copies a path in quotes");
  assert.equal(normalizeWebUrl("\\\\server\\share\\a b.html"), "file://server/share/a%20b.html");
  assert.equal(normalizeWebUrl("/Users/me/a.html"), "file:///Users/me/a.html");
  assert.equal(normalizeWebUrl("https://example.com/a"), "https://example.com/a");
  assert.match(normalizeWebUrl("define: drive"), /google\.com\/search/);
});

test("a drive path and its file:// address turn into each other", () => {
  const url = fileUrlFromPath("C:\\Users\\me\\report #1.html");
  assert.equal(url, "file:///C:/Users/me/report%20%231.html");
  assert.equal(new URL(url).href, url);
  assert.equal(localPathFromUrl(url), "C:\\Users\\me\\report #1.html");
});

test("an HTML file of a chat opens as a page", () => {
  window.openprogramDesktop = {};
  window.location.hostname = "127.0.0.1";
  try {
    assert.equal(openLocalFile("C:\\out\\site\\index.html", "s1"), true);
    assert.equal(openLocalFile("notes/index.html", "s1"), true);
  } finally { delete window.openprogramDesktop; }
  assert.deepEqual(globalThis.__opened, [
    ["page", "s1", "file:///C:/out/site/index.html", "index.html"],
    ["file", "s1", "notes/index.html"],
  ]);
});

test("a label shows the last folder, and a copied path keeps one separator", () => {
  assert.equal(paths.folderName("C:\\Users\\me\\project\\"), "project");
  assert.equal(paths.folderName("/Users/me/project"), "project");
  assert.equal(paths.folderName("/"), "");
  assert.equal(paths.absolutePathIn("C:\\work\\app", "src/lib/a.ts"), "C:\\work\\app\\src\\lib\\a.ts");
  assert.equal(paths.absolutePathIn("/work/app", "src/lib/a.ts"), "/work/app/src/lib/a.ts");
  const target = (path) => presentTool("edit", JSON.stringify({ path }), (en) => en).target;
  assert.equal(target("C:\\Users\\me\\project\\src\\app\\page.tsx"), "…\\src\\app\\page.tsx");
  assert.equal(target("/Users/me/project/src/app/page.tsx"), "…/src/app/page.tsx");
});
