/**
 * Paths in a settled reply become links once the worker confirms them; a
 * click opens the preview, and a link to a local path never reaches the
 * app's router.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/files/files-here": "export const chatFilesHere = () => globalThis.__filesHere !== false;",
    "@/lib/files/files-shared": "export const useCurrentProject = () => ({ id: 'p1', path: '/work/repo' }); export const absRawFileUrl = (p, s) => '/api/file-raw?path=' + encodeURIComponent(p) + (s ? '&session_id=' + encodeURIComponent(s) : '');",
    "@/lib/files/open-local-file": "export const openLocalFile = (...args) => { (globalThis.__opened ??= []).push(args); return true; };",
    "@/lib/files/reveal-file": "export const canRevealFiles = () => globalThis.__canReveal !== false; export const openFolderInFileManager = async (...args) => { (globalThis.__openedFolders ??= []).push(args); return globalThis.__openFolderOk !== false; };",
    "@/lib/format-utils/toast": "export const showToast = (message) => { (globalThis.__toasts ??= []).push(message); };",
    "@/components/files/file-path-menu": "export const FilePathMenuContent = () => null;",
  },
});
installDom({ pathname: "/chat" });
globalThis.MutationObserver ??= window.MutationObserver ?? class { observe() {} disconnect() {} };

const { createElement } = await import("react");
const { resetFilePathLookup } = await import("../../../../lib/files/file-path-lookup.ts");
const { ProseFileLinks } = await import("../../../../components/chat/messages/bubbles/prose-file-links.tsx");

const REPLY = '<span class="md-rendered"><p>Saved <code>exports/plan.pptx</code>, see '
  + '<a href="/work/repo/notes.md:4">notes</a>, <a href="/s/s-1#m-2">source</a>, '
  + '<code>npm run build</code> and <code>gone.pdf</code>.</p>'
  + '<pre><code>exports/plan.pptx</code></pre></span>';

const asked = [];
resetFilePathLookup(async (url) => {
  const paths = new URL(url, "http://worker").searchParams.getAll("path");
  asked.push(...paths);
  const known = { "exports/plan.pptx": "/work/repo/exports/plan.pptx", "/work/repo/notes.md": "/work/repo/notes.md" };
  return new Response(JSON.stringify({ files: Object.fromEntries(paths.map(p => [p, known[p] ?? null])) }));
});

const settle = () => new Promise(resolve => setTimeout(resolve, 20));

test("a settled reply links the files the worker confirmed, and only those", async () => {
  const view = await render(createElement(ProseFileLinks, { sessionId: "s1", settled: true },
    createElement("div", { className: "chat-stream-body", dangerouslySetInnerHTML: { __html: REPLY } })));
  await view.act(settle);
  assert.deepEqual(asked.sort(), ["/work/repo/notes.md", "exports/plan.pptx", "gone.pdf"], "one question per path-shaped string; app links, commands and code blocks are not asked about");
  const links = [...view.container.querySelectorAll(".md-file-link")];
  assert.deepEqual(links.map(link => link.dataset.filePath), ["/work/repo/exports/plan.pptx", "/work/repo/notes.md"]);
  assert.deepEqual(links.map(link => link.dataset.fileLine), [undefined, "4"], "the line the link names is kept for the editor");
  assert.ok(links.every(link => !link.hasAttribute("href") && link.getAttribute("role") === "link"));
  assert.equal(links[0].querySelector("code")?.textContent, "exports/plan.pptx", "the code span keeps its look inside the link");
  assert.equal(view.container.querySelector('a[href="/s/s-1#m-2"]')?.className ?? "", "", "a link to a page of the app stays a link");

  links[1].click();
  assert.deepEqual(globalThis.__opened.at(-1).slice(0, 2), ["/work/repo/notes.md", "s1"]);
  assert.equal(globalThis.__opened.at(-1)[4], "L4", "the viewer opens at the line");
  links[0].querySelector("code").click();
  assert.deepEqual(globalThis.__opened.at(-1).slice(0, 2), ["/work/repo/exports/plan.pptx", "s1"]);
  await view.unmount();
});

test("a streaming reply is not scanned", async () => {
  asked.length = 0;
  const view = await render(createElement(ProseFileLinks, { sessionId: "s1", settled: false },
    createElement("div", { dangerouslySetInnerHTML: { __html: '<span class="md-rendered"><code>other/deck.pptx</code></span>' } })));
  await view.act(settle);
  assert.deepEqual(asked, []);
  await view.unmount();
});

test("a markdown link to a local path is never routed, even before it is confirmed", async () => {
  await import("../../../../components/chat/messages/bubbles/markdown.ts");
  const view = await render(createElement(ProseFileLinks, { sessionId: "s2", settled: false },
    createElement("div", { dangerouslySetInnerHTML: { __html: '<span class="md-rendered"><a href="/tmp/missing.docx">doc</a> <a href="/settings">settings</a></span>' } })));
  const [file, page] = view.container.querySelectorAll("a");
  const click = (element) => {
    const event = new window.Event("click", { bubbles: true, cancelable: true });
    element.dispatchEvent(event);
    return event.defaultPrevented;
  };
  assert.equal(click(file), true, "the file link is stopped before the router");
  assert.equal(click(page), false, "a page of the app still navigates");
  await view.act(settle);
  assert.deepEqual(globalThis.__toasts, ["This file isn't available."]);
  await view.unmount();
});

test("a bare href not confirmed as a file keeps its own click and says nothing", async () => {
  globalThis.__toasts = [];
  asked.length = 0;
  const view = await render(createElement(ProseFileLinks, { sessionId: "s3", settled: true },
    createElement("div", { dangerouslySetInnerHTML: { __html: '<span class="md-rendered"><a href="docs.example.ai">docs</a> <a href="example.com/path">x</a></span>' } })));
  await view.act(settle);
  assert.deepEqual(asked.sort(), ["docs.example.ai", "example.com/path"], "asked about once, in the background");
  for (const anchor of view.container.querySelectorAll("a")) {
    assert.equal(anchor.classList.contains("md-file-link"), false, "the worker did not confirm it");
    const event = new window.Event("click", { bubbles: true, cancelable: true });
    anchor.dispatchEvent(event);
    assert.equal(event.defaultPrevented, false, anchor.getAttribute("href"));
  }
  await view.act(settle);
  assert.deepEqual(globalThis.__toasts, []);
  await view.unmount();
});

// File links inside chat messages share the chat transcript link contract in
// bubbles.css (underline hidden at rest via transparent text-decoration-color,
// solid underline on hover, accent-blue hue including inside code spans) and
// change nothing that moves the text.
test("a file link keeps underline hidden at rest like chat links, reveals on hover, and moves no layout", async () => {
  const { readFileSync } = await import("node:fs");
  const read = (path) => readFileSync(new URL(`../../../../${path}`, import.meta.url), "utf8");
  const declarations = (css, selector) => {
    const rule = new RegExp(`(?:^|\\})\\s*${selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\s*\\{([^}]*)\\}`, "m").exec(css.replace(/\/\*[\s\S]*?\*\//g, ""));
    assert.ok(rule, `rule ${selector}`);
    return Object.fromEntries(rule[1].split(";").map((d) => d.split(":").map((s) => s.trim())).filter(([k, v]) => k && v));
  };
  const fileLinks = read("app/styles/chat/messages/file-links.css");
  const chatLinks = declarations(
    read("app/styles/chat/messages/bubbles.css"),
    ".message-content a[href],\n.message-content a.md-file-link",
  );
  const link = declarations(fileLinks, ".message-content a.md-file-link");
  for (const key of ["text-decoration", "text-decoration-color", "text-underline-offset"]) {
    assert.equal(link[key], chatLinks[key], `${key} matches chat transcript links`);
  }
  assert.equal(link["text-decoration-color"], "transparent");
  assert.equal(declarations(fileLinks, ".message-content a.md-file-link:hover")["text-decoration-color"], "currentColor");
  assert.equal(declarations(fileLinks, ".message-content a.md-file-link code").color, "var(--md-link)");
  const layout = /(^|-)(padding|margin|border|font|line-height|width|height|display|position|letter-spacing)/;
  for (const selector of [".message-content a.md-file-link", ".message-content a.md-file-link:hover", ".message-content a.md-file-link code"]) {
    const moved = Object.keys(declarations(fileLinks, selector)).filter((key) => layout.test(key));
    assert.deepEqual(moved, [], `${selector} changes no layout`);
  }
});

test("deferred local images resolve via /api/file-paths and missing ones show alt text", async () => {
  const { renderMarkdown } = await import("../../../../components/chat/messages/bubbles/markdown.ts");
  asked.length = 0;
  resetFilePathLookup(async (url) => {
    const paths = new URL(url, "http://worker").searchParams.getAll("path");
    asked.push(...paths);
    const known = { ".figure-preview/fig.png": "/work/repo/.figure-preview/fig.png" };
    return new Response(JSON.stringify({ files: Object.fromEntries(paths.map(p => [p, known[p] ?? null])) }));
  });
  const html = renderMarkdown("![图一](.figure-preview/fig.png)\n\n![丢了](missing/a.png)\n\n[打开原图](.figure-preview/fig.png)", { cache: false, deferLocalImages: true });
  const pre = document.createElement("div");
  pre.innerHTML = html;
  const imgs = [...pre.querySelectorAll("img")];
  assert.equal(imgs.length, 2);
  assert.equal(imgs[0].hasAttribute("src"), false, "deferred image does not fire premature 404 src");
  assert.equal(imgs[0].getAttribute("data-local-src"), ".figure-preview/fig.png");

  const view = await render(createElement(ProseFileLinks, { sessionId: "s4", settled: true },
    createElement("div", { className: "chat-stream-body", dangerouslySetInnerHTML: { __html: html } })));
  await view.act(settle);
  const resolvedImg = view.container.querySelector("img.md-file-image");
  assert.ok(resolvedImg);
  assert.equal(resolvedImg.getAttribute("src"), "/api/file-raw?path=%2Fwork%2Frepo%2F.figure-preview%2Ffig.png&session_id=s4");
  assert.equal(view.container.querySelector(".md-local-img-missing")?.textContent, "丢了");
  const resolvedLink = view.container.querySelector("a.md-file-link");
  assert.equal(resolvedLink?.dataset.filePath, "/work/repo/.figure-preview/fig.png");
  resolvedImg.click();
  assert.deepEqual(globalThis.__opened.at(-1).slice(0, 2), ["/work/repo/.figure-preview/fig.png", "s4"]);
  await view.unmount();
});

test("markdown file:// links normalize to root-relative paths for ProseFileLinks while code spans and fences stay literal", async () => {
  const { renderMarkdown } = await import("../../../../components/chat/messages/bubbles/markdown.ts");
  asked.length = 0;
  resetFilePathLookup(async (url) => {
    const paths = new URL(url, "http://worker").searchParams.getAll("path");
    asked.push(...paths);
    const known = {
      "/work/repo/messages.py": "/work/repo/messages.py",
      "/work/repo/my dir/writer.py": "/work/repo/my dir/writer.py",
    };
    return new Response(JSON.stringify({ files: Object.fromEntries(paths.map(p => [p, known[p] ?? null])) }));
  });

  const md = [
    "See [messages.py](file:///work/repo/messages.py#L10-L20), [`writer`](<file://localhost/work/repo/my dir/writer.py>), and `[literal](file:///work/repo/messages.py)`.",
    "",
    "```markdown",
    "[ignored](file:///work/repo/messages.py)",
    "```",
  ].join("\n");
  const html = renderMarkdown(md, { cache: false });
  const pre = document.createElement("div");
  pre.innerHTML = html;
  const hrefs = [...pre.querySelectorAll("a")].map((a) => a.getAttribute("href"));
  assert.deepEqual(hrefs, ["/work/repo/messages.py#L10-L20", "/work/repo/my%20dir/writer.py"]);
  assert.match(pre.querySelectorAll("code")[1]?.textContent ?? "", /\[literal\]\(file:\/\/\/work\/repo\/messages\.py\)/);
  assert.match(pre.querySelector("pre code")?.textContent ?? "", /\[ignored\]\(file:\/\/\/work\/repo\/messages\.py\)/);

  const view = await render(createElement(ProseFileLinks, { sessionId: "s5", settled: true },
    createElement("div", { className: "chat-stream-body", dangerouslySetInnerHTML: { __html: html } })));
  await view.act(settle);
  const links = [...view.container.querySelectorAll("a.md-file-link")];
  assert.deepEqual(links.map((a) => a.dataset.filePath), ["/work/repo/messages.py", "/work/repo/my dir/writer.py"]);
  assert.ok(links.every((a) => !a.hasAttribute("href")));
  await view.unmount();
});

test("a passage's link opens its document at the page, the sheet or the slide", async () => {
  resetFilePathLookup(async (url) => {
    const paths = new URL(url, "http://worker").searchParams.getAll("path");
    return new Response(JSON.stringify({ files: Object.fromEntries(paths.map(p => [p, p])) }));
  });
  const view = await render(createElement(ProseFileLinks, { sessionId: "s9", settled: true },
    createElement("div", { dangerouslySetInnerHTML: { __html: '<span class="md-rendered">'
      + '<a href="/work/repo/manual.pdf#page=12">manual</a> <a href="/work/repo/costs.xlsx#sheet=Kosten%202026&amp;row=5">costs</a>'
      + ' <a href="/work/repo/deck.pptx#slide=3">deck</a></span>' } })));
  await view.act(settle);
  const opened = [...view.container.querySelectorAll(".md-file-link")].map(link => { link.click(); return globalThis.__opened.at(-1); });
  assert.deepEqual(opened.map(call => [call[0], call[4]]), [
    ["/work/repo/manual.pdf", "page=12"], ["/work/repo/costs.xlsx", "sheet=Kosten%202026&row=5"], ["/work/repo/deck.pptx", "slide=3"],
  ]);
  await view.unmount();
});

test("a confirmed folder link opens a Finder/file-manager window directly on click and Enter", async () => {
  const { renderMarkdown } = await import("../../../../components/chat/messages/bubbles/markdown.ts");
  globalThis.__openedFolders = [];
  globalThis.__toasts = [];
  globalThis.__canReveal = true;
  globalThis.__filesHere = true;
  globalThis.__openFolderOk = true;
  const folderPath = "/Users/me/pCloud Drive/01_原始材料/2026-12-30_RAP_Appointment";
  resetFilePathLookup(async (url) => {
    const paths = new URL(url, "http://worker").searchParams.getAll("path");
    const folders = Object.fromEntries(paths.map(p => [p, p === folderPath || p === "screenshots/" ? folderPath : null]));
    return new Response(JSON.stringify({ files: Object.fromEntries(paths.map(p => [p, null])), folders }));
  });
  const html = renderMarkdown(`文件在 [2026-12-30_RAP_Appointment](${folderPath})，截图在 \`screenshots/\`。`, { cache: false });
  const view = await render(createElement(ProseFileLinks, { sessionId: "s10", settled: true },
    createElement("div", { className: "chat-stream-body", dangerouslySetInnerHTML: { __html: html } })));
  await view.act(settle);
  const links = [...view.container.querySelectorAll(".md-file-link")];
  assert.equal(links.length, 2);
  assert.ok(links.every(link => link.dataset.fileKind === "folder" && link.dataset.filePath === folderPath));

  links[0].click();
  await view.act(settle);
  assert.deepEqual(globalThis.__openedFolders.at(-1), [folderPath, "s10"]);

  const enter = new window.Event("keydown", { bubbles: true, cancelable: true });
  Object.assign(enter, { key: "Enter" });
  links[1].dispatchEvent(enter);
  await view.act(settle);
  assert.equal(globalThis.__openedFolders.length, 2);
  assert.deepEqual(globalThis.__toasts, []);
  await view.unmount();
});

test("an unconfirmed local folder link opens on click while streaming, and remote clients explain desktop-only", async () => {
  globalThis.__openedFolders = [];
  globalThis.__toasts = [];
  globalThis.__canReveal = true;
  globalThis.__filesHere = true;
  resetFilePathLookup(async (url) => {
    const paths = new URL(url, "http://worker").searchParams.getAll("path");
    const folders = Object.fromEntries(paths.map(p => [p, p === "/work/repo/sub/" ? "/work/repo/sub" : null]));
    return new Response(JSON.stringify({ files: Object.fromEntries(paths.map(p => [p, null])), folders }));
  });
  const view = await render(createElement(ProseFileLinks, { sessionId: "s11", settled: false },
    createElement("div", { dangerouslySetInnerHTML: { __html: '<span class="md-rendered"><a href="/work/repo/sub/">sub</a></span>' } })));
  view.container.querySelector("a").click();
  await view.act(settle);
  assert.deepEqual(globalThis.__openedFolders, [["/work/repo/sub", "s11"]]);

  globalThis.__canReveal = false;
  view.container.querySelector("a").click();
  await view.act(settle);
  assert.deepEqual(globalThis.__toasts, ["Folders can only be opened in the desktop app on this computer."]);
  globalThis.__canReveal = true;
  await view.unmount();
});
