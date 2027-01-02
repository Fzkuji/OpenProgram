/**
 * The card a fenced code block is drawn in, in chat and in document
 * previews: a header with the language and a copy button over the
 * highlighted body. ```svg cards add a Preview toggle, and ```mermaid cards
 * become diagrams (./mermaid-lazy.ts). The buttons work through one
 * document-level click handler, so a card works wherever it is inserted.
 */
import { copyText } from "@/lib/clipboard";
import { highlightEscapedCode } from "./code-highlight";

function labelText(en: string, zh: string): string {
  return typeof document !== "undefined" && /^zh/i.test(document.documentElement.lang) ? zh : en;
}

const WRAP_ICON =
  '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18"/><path d="M3 12h15a3 3 0 1 1 0 6h-4"/><polyline points="16 16 14 18 16 20"/><path d="M3 18h7"/></svg>';

const COPY_ICON =
  '<svg class="md-code-icon-copy" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>'
  + '<svg class="md-code-icon-done" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>';

function escapeAttribute(value: string): string {
  return value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

/** The card for one block. `escapedBody` is the code already HTML-escaped
 *  (as marked emits it); highlight.js only adds escaped text and `hljs-*`
 *  spans to it. */
export function codeCard(lang: string | undefined, escapedBody: string): string {
  const label = escapeAttribute((lang || "").trim());
  const previewTitle = escapeAttribute(labelText("Preview SVG", "预览 SVG"));
  const previewText = escapeAttribute(labelText("Preview", "预览"));
  const wrapLabel = escapeAttribute(labelText("Wrap lines", "自动换行"));
  const copyLabel = escapeAttribute(labelText("Copy code", "复制代码"));
  const lower = label.toLowerCase();
  const htmlPreviewTitle = escapeAttribute(labelText("Preview HTML", "预览 HTML"));
  const svgBtn = lower === "svg" && /&lt;svg\b/i.test(escapedBody)
    ? `<button type="button" class="md-code-svg-toggle" aria-pressed="false" title="${previewTitle}">${previewText}</button>`
    : "";
  const htmlBtn = (lower === "html" || lower === "htm") && /&lt;[a-z!]/i.test(escapedBody)
    ? `<button type="button" class="md-code-html-toggle" aria-pressed="false" title="${htmlPreviewTitle}">${previewText}</button>`
    : "";
  const wrapBtn = `<button type="button" class="md-code-wrap" aria-pressed="false" aria-label="${wrapLabel}" title="${wrapLabel}">${WRAP_ICON}</button>`;
  const highlighted = label ? highlightEscapedCode(escapedBody, label) : escapedBody;
  return '<div class="md-code"><div class="md-code-head">'
    + `<span class="md-code-lang">${label || "text"}</span>`
    + '<span class="md-code-actions">'
    + svgBtn
    + htmlBtn
    + wrapBtn
    + `<button type="button" class="md-code-copy" aria-label="${copyLabel}" title="${copyLabel}">${COPY_ICON}</button>`
    + "</span>"
    + "</div><pre><code" + (label ? ` class="language-${label}"` : "") + `>${highlighted}</code></pre></div>`;
}

/** Toggle a ```svg card between its source and an <img> preview. */
function toggleSvgCodePreview(btn: HTMLButtonElement): void {
  const card = btn.closest<HTMLElement>(".md-code");
  const pre = card?.querySelector<HTMLElement>("pre");
  if (!card || !pre) return;
  let box = card.querySelector<HTMLElement>(".md-code-svg-preview");
  const showing = btn.getAttribute("aria-pressed") === "true";
  if (showing) {
    if (box) box.hidden = true;
    pre.hidden = false;
    btn.setAttribute("aria-pressed", "false");
    btn.textContent = labelText("Preview", "预览");
    return;
  }
  if (!box) {
    const raw = (pre.textContent ?? "").trim();
    const withNs = /\bxmlns\s*=/i.test(raw)
      ? raw
      : raw.replace(/<svg\b/i, '<svg xmlns="http://www.w3.org/2000/svg"');
    box = card.ownerDocument.createElement("div");
    box.className = "md-code-svg-preview";
    const img = card.ownerDocument.createElement("img");
    img.alt = labelText("SVG preview", "SVG 预览");
    img.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(withNs)}`;
    box.append(img);
    pre.after(box);
  }
  box.hidden = false;
  pre.hidden = true;
  btn.setAttribute("aria-pressed", "true");
  btn.textContent = labelText("Code", "源码");
}

/** Toggle an ```html card between its source and a sandboxed /visual-frame view. */
function toggleHtmlCodePreview(btn: HTMLButtonElement): void {
  const card = btn.closest<HTMLElement>(".md-code");
  const pre = card?.querySelector<HTMLElement>("pre");
  if (!card || !pre) return;
  let box = card.querySelector<HTMLElement>(".md-code-html-preview");
  const showing = btn.getAttribute("aria-pressed") === "true";
  if (showing) {
    if (box) box.hidden = true;
    pre.hidden = false;
    delete card.dataset.html;
    btn.setAttribute("aria-pressed", "false");
    btn.textContent = labelText("Preview", "预览");
    return;
  }
  if (!box) {
    box = card.ownerDocument.createElement("div");
    box.className = "md-code-html-preview";
    const mount = card.ownerDocument.createElement("div");
    mount.className = "op-visual";
    mount.dataset.visual = "pending";
    const source = card.ownerDocument.createElement("pre");
    source.className = "op-visual-source";
    source.hidden = true;
    source.textContent = pre.textContent ?? "";
    mount.append(source);
    box.append(mount);
    pre.after(box);
    card.closest(".bot-bubble")?.classList.add("bot-bubble-wide");
    void import("./visual-frames").then(({ mountVisualsIn }) => mountVisualsIn(box));
  }
  box.hidden = false;
  pre.hidden = true;
  card.dataset.html = "preview";
  btn.setAttribute("aria-pressed", "true");
  btn.textContent = labelText("Code", "源码");
}

function toggleCodeWrap(btn: HTMLButtonElement): void {
  const card = btn.closest<HTMLElement>(".md-code");
  if (!card) return;
  const wrapped = card.dataset.wrap === "true";
  if (wrapped) delete card.dataset.wrap;
  else card.dataset.wrap = "true";
  btn.setAttribute("aria-pressed", String(!wrapped));
}

if (typeof document !== "undefined") {
  document.addEventListener("click", (event) => {
    const target = event.target as Element | null;
    if (typeof target?.closest !== "function") return;
    const svgToggle = target.closest<HTMLButtonElement>(".md-code-svg-toggle");
    if (svgToggle) {
      toggleSvgCodePreview(svgToggle);
      return;
    }
    const htmlToggle = target.closest<HTMLButtonElement>(".md-code-html-toggle");
    if (htmlToggle) {
      toggleHtmlCodePreview(htmlToggle);
      return;
    }
    const wrapToggle = target.closest<HTMLButtonElement>(".md-code-wrap");
    if (wrapToggle) {
      toggleCodeWrap(wrapToggle);
      return;
    }
    const btn = target.closest(".md-code-copy");
    if (!btn) return;
    const code = btn.closest(".md-code")?.querySelector("pre")?.textContent ?? "";
    void copyText(code).then((ok) => {
      if (!ok) return;
      btn.classList.add("copied");
      window.setTimeout(() => btn.classList.remove("copied"), 1500);
    });
  });
}
