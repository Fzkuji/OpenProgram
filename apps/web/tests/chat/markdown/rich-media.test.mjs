/**
 * Rich media & harness-sync content rendering in chat bubbles:
 *  - Local & remote video/audio embedded via Markdown `![alt](path.mp4)`
 *  - `sandbox:/...` URL scheme rewriting (links + media, skipping code)
 *  - Antigravity ````carousel` multi-slide blocks + XSS sanitization + nav
 *  - Codex standalone `::directive{...}` status chips + HTML escaping
 *  - Percent-encoded `file://` images inside `<details>` / `<summary>`
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/files/files-shared": "export const useCurrentProject = () => ({ id: 'p1', path: '/work/repo' }); export const absRawFileUrl = (p, s) => '/api/file-raw?path=' + encodeURIComponent(p) + (s ? '&session_id=' + encodeURIComponent(s) : '');",
    "@/lib/files/open-local-file": "export const openLocalFile = (...args) => { (globalThis.__opened ??= []).push(args); return true; };",
    "@/lib/format-utils/toast": "export const showToast = (message) => { (globalThis.__toasts ??= []).push(message); };",
    "@/components/files/file-path-menu": "export const FilePathMenuContent = () => null;",
  },
});
installDom({ pathname: "/chat" });
globalThis.MutationObserver ??= window.MutationObserver ?? class { observe() {} disconnect() {} };

const { createElement } = await import("react");
const { resetFilePathLookup } = await import("../../../lib/files/file-path-lookup.ts");
const { renderMarkdown } = await import("../../../components/chat/messages/bubbles/markdown.ts");
const { ProseFileLinks } = await import("../../../components/chat/messages/bubbles/prose-file-links.tsx");
const { splitCarouselSlides } = await import("../../../lib/chat/markdown/carousel.ts");
const { extractDirectives } = await import("../../../lib/chat/markdown/directives.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 25));

function dom(html) {
  const host = document.createElement("div");
  host.innerHTML = html;
  return host;
}

test("local video and audio markdown render as native players with caption preview trigger and missing fallback", async () => {
  const videoPath = "/Users/fzkuji/Documents/Codex/2026-12-28/b-astra6-3-prompt/outputs/Downhill-EP01.mp4";
  const audioPath = "/Users/fzkuji/Documents/Codex/outputs/narration.mp3";
  const missingVideo = "/Users/fzkuji/Documents/Codex/outputs/missing.mov";
  let lookupCalls = 0;
  const asked = [];
  globalThis.__opened = [];

  resetFilePathLookup(async (url) => {
    lookupCalls += 1;
    const paths = new URL(url, "http://worker").searchParams.getAll("path");
    asked.push(...paths);
    const known = { [videoPath]: videoPath, [audioPath]: audioPath };
    return new Response(JSON.stringify({ files: Object.fromEntries(paths.map((p) => [p, known[p] ?? null])) }));
  });

  const md = [
    `![第一期对比视频](${videoPath})`,
    "",
    `![旁白音频](${audioPath})`,
    "",
    `![找不到视频](${missingVideo})`,
  ].join("\n");
  const html = renderMarkdown(md, { cache: false, deferLocalImages: true });
  const pre = dom(html);
  assert.equal(pre.querySelectorAll("img[data-local-src]").length, 3);
  assert.equal(pre.querySelectorAll("img[src]").length, 0);

  const view = await render(
    createElement(
      ProseFileLinks,
      { sessionId: "s-media", settled: true },
      createElement("div", { className: "chat-stream-body", dangerouslySetInnerHTML: { __html: html } }),
    ),
  );
  await view.act(settle);

  const videoFig = view.container.querySelector("figure.md-file-media.md-file-video");
  assert.ok(videoFig);
  assert.equal(videoFig.dataset.filePath, videoPath);
  const video = videoFig.querySelector("video.md-file-video-player");
  assert.ok(video);
  assert.ok(video.hasAttribute("controls"));
  assert.equal(video.getAttribute("preload"), "metadata");
  assert.ok(video.hasAttribute("playsinline"));
  assert.equal(video.getAttribute("src"), `/api/file-raw?path=${encodeURIComponent(videoPath)}&session_id=s-media`);
  assert.equal(videoFig.querySelector(".md-file-media-title")?.textContent, "第一期对比视频");

  const audioFig = view.container.querySelector("figure.md-file-media.md-file-audio");
  assert.ok(audioFig);
  const audio = audioFig.querySelector("audio.md-file-audio-player");
  assert.ok(audio);
  assert.ok(audio.hasAttribute("controls"));
  assert.equal(audio.getAttribute("preload"), "metadata");
  assert.equal(audio.getAttribute("src"), `/api/file-raw?path=${encodeURIComponent(audioPath)}&session_id=s-media`);
  assert.equal(audioFig.querySelector(".md-file-media-title")?.textContent, "旁白音频");

  const missing = view.container.querySelector(".md-local-img-missing");
  assert.equal(missing?.textContent, "找不到视频");
  assert.equal(missing?.dataset.mediaKind, "video");

  // Clicking video controls does NOT open the preview pane.
  video.click();
  assert.equal(globalThis.__opened.length, 0);

  // Clicking caption button DOES open the preview pane.
  videoFig.querySelector("button.md-file-media-open").click();
  assert.deepEqual(globalThis.__opened.at(-1)?.slice(0, 2), [videoPath, "s-media"]);

  // Replacing <img> with <figure><video> must NOT trigger extra lookups.
  const callsAfterSettle = lookupCalls;
  await view.act(settle);
  assert.equal(lookupCalls, callsAfterSettle);
  assert.deepEqual(asked.sort(), [audioPath, missingVideo, videoPath].sort());

  await view.unmount();
});

test("remote https video and audio markdown render as native players while unsafe schemes stay blocked", () => {
  const md = [
    "![Demo clip](https://cdn.example.com/videos/demo.mp4?token=abc#t=2)",
    "",
    "![Track](https://cdn.example.com/audio/song.m4a)",
    "",
    "![Bad](javascript:alert(1).mp4)",
    "",
    "![Data](data:video/mp4;base64,AAAA)",
    "",
    "![Regular](https://cdn.example.com/img/pic.png)",
  ].join("\n");
  const host = dom(renderMarkdown(md, { cache: false }));

  const video = host.querySelector("figure.md-file-video video");
  assert.ok(video);
  assert.equal(video.getAttribute("src"), "https://cdn.example.com/videos/demo.mp4?token=abc#t=2");
  assert.ok(video.hasAttribute("playsinline"));
  const vLink = host.querySelector("figure.md-file-video a.md-file-media-open");
  assert.equal(vLink?.getAttribute("href"), "https://cdn.example.com/videos/demo.mp4?token=abc#t=2");
  assert.equal(vLink?.textContent, "Demo clip");

  const audio = host.querySelector("figure.md-file-audio audio");
  assert.ok(audio);
  assert.equal(audio.getAttribute("src"), "https://cdn.example.com/audio/song.m4a");

  assert.equal(host.innerHTML.includes("javascript:"), false);
  assert.equal(host.innerHTML.includes("data:video/mp4"), false);
  assert.equal(host.querySelectorAll("img[src]").length, 1);
  assert.equal(host.querySelector("img[src]")?.getAttribute("src"), "https://cdn.example.com/img/pic.png");
});

test("sandbox:/ links and media rewrite safely, skip code spans/fences, and reject unsafe forms", async () => {
  const pptx = "/Users/fzkuji/Documents/Codex/2026-12-28/new-chat/outputs/ASA-CityU.pptx";
  const win = "C:/Users/me/report.pdf";
  const vid = "/Users/fzkuji/Documents/Codex/outputs/clip.mp4";
  const md = [
    `下载 [ASA-CityU.pptx](sandbox:${pptx})、`,
    `[triple](sandbox:///Users/fzkuji/a.pdf)、`,
    `[local](sandbox://localhost/Users/fzkuji/b.pdf)、`,
    `[win](sandbox:/${win})、`,
    `[spaced](<sandbox:/Users/fzkuji/My Dir/deck.pptx>)`,
    `和 \`[code](sandbox:${pptx})\`。`,
    "",
    `![预览](sandbox:${vid})`,
    "",
    "[evil1](sandbox:javascript:alert(1)) [evil2](sandbox://evil.com/x) [evil3](sandbox:////evil.com/x)",
    "",
    "```markdown",
    `[fenced](sandbox:${pptx})`,
    "```",
  ].join("\n");

  const html = renderMarkdown(md, { cache: false, deferLocalImages: true });
  const host = dom(html);
  const hrefs = [...host.querySelectorAll("a")].map((a) => a.getAttribute("href"));
  assert.deepEqual(hrefs, [
    pptx,
    "/Users/fzkuji/a.pdf",
    "/Users/fzkuji/b.pdf",
    win,
    "/Users/fzkuji/My%20Dir/deck.pptx",
    null,
    null,
    null,
  ]);
  assert.equal(host.querySelector("img")?.getAttribute("data-local-src"), vid);
  assert.match(host.querySelector("code")?.textContent ?? "", /sandbox:\/Users\/fzkuji/);
  assert.match(host.querySelector("pre code")?.textContent ?? "", /sandbox:\/Users\/fzkuji/);
  assert.equal(host.innerHTML.includes("javascript:"), false);

  resetFilePathLookup(async (url) => {
    const paths = new URL(url, "http://worker").searchParams.getAll("path");
    const known = { [pptx]: pptx, [vid]: vid };
    return new Response(JSON.stringify({ files: Object.fromEntries(paths.map((p) => [p, known[p] ?? null])) }));
  });
  const view = await render(
    createElement(
      ProseFileLinks,
      { sessionId: "s-sandbox", settled: true },
      createElement("div", { className: "chat-stream-body", dangerouslySetInnerHTML: { __html: html } }),
    ),
  );
  await view.act(settle);
  assert.equal(view.container.querySelector("a.md-file-link")?.dataset.filePath, pptx);
  assert.equal(view.container.querySelector("figure.md-file-video video")?.getAttribute("src"), `/api/file-raw?path=${encodeURIComponent(vid)}&session_id=s-sandbox`);
  await view.unmount();
});

test("carousel blocks split outside inner fences, navigate slides, sanitize XSS, and resolve deferred media", async () => {
  const img1 = "/Users/fzkuji/.gemini/antigravity/brain/abc/slide1.png";
  const img2 = "/Users/fzkuji/.gemini/antigravity/brain/abc/slide2.mp4";
  const body = [
    `![Slide 1](${img1})`,
    "<!-- slide -->",
    "```html",
    "<!-- slide -->",
    "<div>code sample</div>",
    "```",
    "<!-- slide -->",
    `![Slide 3](${img2})`,
    "",
    '<script>window.__carousel_xss = 1</script>',
    "",
    '<img src="x" onerror="window.__carousel_xss=1">',
    "",
    "[bad](javascript:alert(1))",
  ].join("\n");
  assert.equal(splitCarouselSlides(body).length, 3, "marker inside fenced code block does not split");

  const md = ["````carousel", body, "````"].join("\n");
  const html = renderMarkdown(md, { cache: false, deferLocalImages: true });
  const host = dom(html);
  const carousel = host.querySelector(".md-carousel");
  assert.ok(carousel);
  assert.equal(carousel.dataset.carouselCount, "3");
  assert.equal(carousel.querySelectorAll("script, [onerror]").length, 0);
  assert.equal(html.includes("javascript:"), false);
  assert.equal(carousel.querySelectorAll(".md-code .md-code").length, 0, "code cards are not double-wrapped inside carousel");
  assert.equal(carousel.querySelectorAll(".md-carousel-slide").length, 3);
  assert.equal(carousel.querySelectorAll("img[data-local-src]").length, 2); // img1 + img2 (src="x" is not path-shaped)

  document.body.append(host);
  try {
    const nextBtn = carousel.querySelector('[data-carousel-nav="next"]');
    const prevBtn = carousel.querySelector('[data-carousel-nav="prev"]');
    const counter = carousel.querySelector(".md-carousel-counter");
    assert.equal(counter?.textContent, "1 / 3");
    assert.equal(prevBtn.disabled, true);
    nextBtn.click();
    assert.equal(carousel.dataset.carouselIndex, "1");
    assert.equal(counter?.textContent, "2 / 3");
    assert.equal(prevBtn.disabled, false);
    assert.equal(carousel.querySelectorAll(".md-carousel-slide")[0].hidden, true);
    assert.equal(carousel.querySelectorAll(".md-carousel-slide")[1].hidden, false);
    carousel.querySelector('[data-carousel-goto="2"]').click();
    assert.equal(counter?.textContent, "3 / 3");
    assert.equal(nextBtn.disabled, true);
    prevBtn.click();
    assert.equal(counter?.textContent, "2 / 3");
  } finally {
    host.remove();
  }

  // Deferred media inside both visible AND hidden carousel slides resolves.
  resetFilePathLookup(async (url) => {
    const paths = new URL(url, "http://worker").searchParams.getAll("path");
    const known = { [img1]: img1, [img2]: img2 };
    return new Response(JSON.stringify({ files: Object.fromEntries(paths.map((p) => [p, known[p] ?? null])) }));
  });
  const view = await render(
    createElement(
      ProseFileLinks,
      { sessionId: "s-car", settled: true },
      createElement("div", { className: "chat-stream-body", dangerouslySetInnerHTML: { __html: html } }),
    ),
  );
  await view.act(settle);
  assert.ok(view.container.querySelector('.md-carousel-slide[data-carousel-slide="0"] img.md-file-image'));
  assert.ok(view.container.querySelector('.md-carousel-slide[data-carousel-slide="2"] figure.md-file-video video'));
  await view.unmount();

  // Streaming/incomplete carousel shows skeleton, and single-slide omits nav.
  assert.ok(dom(renderMarkdown("````carousel\n![a](/a.png)", { cache: false })).querySelector(".md-carousel-pending"));
  const single = dom(renderMarkdown("````carousel\nOnly slide\n````", { cache: false }));
  assert.ok(single.querySelector(".md-carousel"));
  assert.equal(single.querySelector(".md-carousel-nav"), null);
});

test("Codex standalone directive lines render as escaped status chips and skip code blocks", () => {
  const md = [
    '::browser-complete{title="已核对原片画面与构图"}',
    '::git-stage{cwd="/Users/fzkuji/Documents/AML-CityU.github.io"}',
    '::git-commit{cwd="/Users/fzkuji/Documents/AML-CityU.github.io"}',
    '::git-push{cwd="/Users/fzkuji/Documents/AML-CityU.github.io" branch="221030-ver1.0"}',
    '::browser-complete{title="<img src=x onerror=alert(1)>"}',
    '::browser-complete{title="Checked $& $$ $` $\' $1"}',
    '::empty-unknown{}',
    '::before',
    '',
    '`::git-push{cwd="/x" branch="main"}`',
    '',
    "```text",
    '::git-push{cwd="/Users/fzkuji/repo" branch="secret"}',
    "```",
    "",
    '::code-comment{title="Check" body="Off by one" file="/w/a.ts" start=3}',
  ].join("\n");

  const { directives } = extractDirectives(md);
  assert.equal(directives.length, 7, "code-comment, ::before, inline code, and fenced code are skipped");

  const html = renderMarkdown(md, { cache: false });
  const host = dom(html);
  const chips = [...host.querySelectorAll(".md-directive")];
  assert.equal(chips.length, 6, "empty unknown directive renders nothing");

  assert.equal(chips[0].dataset.directive, "browser-complete");
  assert.equal(chips[0].dataset.tone, "success");
  assert.equal(chips[0].querySelector(".md-directive-label")?.textContent, "已核对原片画面与构图");

  assert.equal(chips[1].dataset.directive, "git-stage");
  assert.equal(chips[1].querySelector(".md-directive-detail")?.textContent, "AML-CityU.github.io");

  assert.equal(chips[2].dataset.directive, "git-commit");
  assert.equal(chips[2].querySelector(".md-directive-detail")?.textContent, "AML-CityU.github.io");

  assert.equal(chips[3].dataset.directive, "git-push");
  assert.equal(chips[3].querySelector(".md-directive-detail")?.textContent, "221030-ver1.0 · AML-CityU.github.io");

  assert.equal(chips[4].querySelector(".md-directive-label")?.textContent, "<img src=x onerror=alert(1)>");
  assert.equal(chips[5].querySelector(".md-directive-label")?.textContent, "Checked $& $$ $` $' $1");
  assert.equal(host.innerHTML.includes("OPCODEXDIR"), false, "no placeholder leaked via $-substitution");
  assert.equal(host.querySelector("img, [onerror]"), null);
  assert.ok(host.textContent.includes("::before"));
  assert.match(host.querySelector("code")?.textContent ?? "", /::git-push/);
  assert.match(host.querySelector("pre code")?.textContent ?? "", /secret/);
  assert.equal(host.querySelector("strong")?.textContent, "Check");
});

test("percent-encoded UTF-8 file:// images inside <details> resolve cleanly", async () => {
  const decodedPath = "/Users/fzkuji/应用/demo pic.png";
  const md = [
    "<details>",
    "<summary>查看截图</summary>",
    "",
    "![截图](file:///Users/fzkuji/%E5%BA%94%E7%94%A8/demo%20pic.png)",
    "",
    "</details>",
  ].join("\n");

  const html = renderMarkdown(md, { cache: false, deferLocalImages: true });
  const pre = dom(html);
  assert.ok(pre.querySelector("details summary"));
  assert.equal(pre.querySelector("details img")?.getAttribute("data-local-src"), "/Users/fzkuji/%E5%BA%94%E7%94%A8/demo%20pic.png");

  resetFilePathLookup(async (url) => {
    const paths = new URL(url, "http://worker").searchParams.getAll("path");
    return new Response(JSON.stringify({ files: Object.fromEntries(paths.map((p) => [p, p === decodedPath ? decodedPath : null])) }));
  });
  const view = await render(
    createElement(
      ProseFileLinks,
      { sessionId: "s-details", settled: true },
      createElement("div", { className: "chat-stream-body", dangerouslySetInnerHTML: { __html: html } }),
    ),
  );
  await view.act(settle);
  const resolved = view.container.querySelector("details img.md-file-image");
  assert.ok(resolved);
  assert.equal(resolved.getAttribute("src"), `/api/file-raw?path=${encodeURIComponent(decodedPath)}&session_id=s-details`);
  await view.unmount();
});
