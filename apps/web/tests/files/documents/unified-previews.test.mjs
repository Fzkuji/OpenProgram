import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { parseHTML } from "linkedom";

const base = new URL("../../../", import.meta.url);
const mocks = {
  "@/lib/i18n": "export const useTranslation = () => ({ text: (en) => en }); export const translateText = (en) => en;",
  "@/components/animated-icons": "export const SearchIcon = () => null; export const XIcon = () => null;",
  "@/lib/runtime-bridge/dom/markdown-render": "export const typesetMath = () => {};",
};

registerHooks({
  resolve(specifier, context, next) {
    if (Object.hasOwn(mocks, specifier)) {
      return { url: "data:text/javascript," + encodeURIComponent(mocks[specifier]), shortCircuit: true };
    }
    if (specifier.endsWith(".css")) {
      return {
        url: "data:text/javascript," + encodeURIComponent("export default new Proxy({}, { get: (_t, k) => String(k) });"),
        shortCircuit: true,
      };
    }
    if (specifier.startsWith("@/")) {
      const target = new URL(specifier.slice(2), base);
      for (const ext of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
        if (existsSync(fileURLToPath(target) + ext)) return { url: target.href + ext, shortCircuit: true };
      }
    }
    if (specifier.startsWith(".") && !/\.[a-z]+$/.test(specifier)) {
      const target = new URL(specifier, context.parentURL);
      for (const ext of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
        if (existsSync(fileURLToPath(target) + ext)) return { url: target.href + ext, shortCircuit: true };
      }
    }
    return next(specifier, context);
  },
  load(url, context, next) {
    if (url.endsWith(".tsx")) {
      return {
        format: "module",
        source: ts.transpileModule(readFileSync(new URL(url), "utf8"), {
          compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
        }).outputText,
        shortCircuit: true,
      };
    }
    return next(url, context);
  },
});

const { extractMarkdownHeadings } = await import("../../../components/files/preview/document-outline.tsx");
const { LatexPreview } = await import("../../../components/files/preview/latex-preview.tsx");
const { NotebookPreview } = await import("../../../components/files/preview/notebook-preview.tsx");

test("extractMarkdownHeadings strips Obsidian comments and markdown links cleanly", () => {
  const headings = extractMarkdownHeadings([
    "# Intro %%draft note%%",
    "## [API Guide](https://example.com) Overview",
    "```md",
    "# Not a heading inside code",
    "```",
    "## Intro",
  ].join("\n"));

  assert.deepEqual(headings, [
    { level: 1, title: "Intro", key: "intro" },
    { level: 2, title: "API Guide Overview", key: "api-guide-overview" },
    { level: 2, title: "Intro", key: "intro-1" },
  ]);
});

test("LatexPreview shares reading-view document typography, clickable outline headings, and omits redundant source toggle in DocumentWindow", () => {
  const tex = [
    "\\title{Unified Preview}",
    "\\section{Background}",
    "Some text.",
    "\\section{Results}",
    "> [!NOTE]\n> Callout inside LaTeX",
  ].join("\n\n");

  const standalone = parseHTML(renderToStaticMarkup(
    createElement(LatexPreview, { source: tex, fallback: createElement("pre", null, "fallback") }),
  )).document.documentElement;
  assert.ok(standalone.querySelector("article.document"));
  assert.match(standalone.textContent, /Outline \(3\)/);
  assert.match(standalone.textContent, /Rendered/);
  assert.deepEqual(
    [...standalone.querySelectorAll("[data-section-key]")].map((el) => el.getAttribute("data-section-key")),
    ["unified-preview", "background", "results"],
  );

  const hosted = parseHTML(renderToStaticMarkup(
    createElement(LatexPreview, { source: tex, inDocumentWindow: true, readOnly: false, fallback: createElement("pre", null, "fallback") }),
  )).document.documentElement;
  assert.ok(hosted.querySelector("article.document"));
  assert.match(hosted.textContent, /Outline \(3\)/);
  assert.equal(hosted.textContent.includes("Rendered"), false);
});

test("NotebookPreview applies shared compact document prose typography to Markdown cells and renders code cells", () => {
  const ipynb = JSON.stringify({
    metadata: { kernelspec: { display_name: "Python 3", language: "python" } },
    cells: [
      { cell_type: "markdown", source: ["## Analysis\n", "\n", "> [!tip] Key point\n", "> Use shared typography."] },
      { cell_type: "code", execution_count: 1, source: ["print('hi')"], outputs: [{ output_type: "stream", text: ["hi\n"] }] },
    ],
  });

  const doc = parseHTML(renderToStaticMarkup(
    createElement(NotebookPreview, { source: ipynb, fallback: createElement("pre", null, "fallback") }),
  )).document.documentElement;

  const mdCell = doc.querySelector(".document.compact");
  assert.ok(mdCell);
  assert.equal(mdCell.querySelector(".callout")?.getAttribute("data-callout"), "tip");
  assert.match(doc.textContent, /\[1\]/);
  assert.match(doc.textContent, /print\('hi'\)/);
  assert.match(doc.textContent, /Copy/);
});
