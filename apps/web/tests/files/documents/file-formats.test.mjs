import test from "node:test";
import assert from "node:assert/strict";
import { fileCapabilities, fileExtension } from "../../../lib/documents/file-formats.ts";

test("classification uses the final filename, including worker-side Windows paths", () => {
  assert.equal(fileExtension("C:\\workspace.pdf\\file.PSD"), "psd");
  assert.equal(fileCapabilities("C:\\workspace.pdf\\file.PSD").preview, "layered-image");
  assert.equal(fileCapabilities("reports.pdf/file").preview, "download");
  assert.equal(fileCapabilities("report.docx.exe").textEditable, false);
});

test("text editing and passive format previews remain distinct capabilities", () => {
  assert.equal(fileCapabilities(".gitignore").textEditable, true);
  assert.equal(fileCapabilities("README").textEditable, true);
  assert.equal(fileCapabilities("paper.tex").textEditable, true);
  assert.equal(fileCapabilities("index.htm").textEditable, true);
  assert.equal(fileCapabilities("analysis.ipynb").textEditable, true);
  assert.equal(fileCapabilities("diagram.svg").textEditable, false);
  assert.equal(fileCapabilities("slides.pptx").textEditable, false);
});

test("the name says the format, and whether the file may hold text", async () => {
  const { isMarkdownPath, isMermaidPath, isLatexPath, isDiffPath, describeFileFormat } = await import("../../../lib/documents/file-formats.ts");
  assert.equal(isMarkdownPath("notes.md"), true);
  assert.equal(isMarkdownPath("guide.mdx"), true);
  assert.equal(isMarkdownPath("readme.markdown"), true);
  assert.equal(isMarkdownPath("notes.txt"), false);
  assert.equal(isMermaidPath("flow.mmd"), true);
  assert.equal(isMermaidPath("seq.mermaid"), true);
  assert.equal(isMermaidPath("flow.md"), false);
  assert.equal(isLatexPath("paper.tex"), true);
  assert.equal(isLatexPath("paper.bib"), false);
  assert.equal(isDiffPath("fix.diff"), true);
  assert.equal(isDiffPath("0001.patch"), true);
  assert.equal(isDiffPath("fix.txt"), false);
  for (const [path, mayBeText] of [["paper.tex", true], ["icon.svg", true], ["settings.unknownext", true], ["noextension", true],
    ["module.wasm", false], ["bundle.tar.gz", false], ["photo.png", false], ["deck.pptx", false]])
    assert.equal(describeFileFormat(path).mayBeText, mayBeText, path);
});

test("decoder rejects advertised oversized input before consuming its stream", async () => {
  const { readPreviewBytes, MAX_PREVIEW_BYTES } = await import("../../../lib/documents/read-preview-bytes.ts");
  const originalFetch = globalThis.fetch;
  let cancelled = false;
  globalThis.fetch = async () => new Response(new ReadableStream({ cancel() { cancelled = true; } }), {
    headers: { "content-length": String(MAX_PREVIEW_BYTES + 1) },
  });
  try {
    await assert.rejects(readPreviewBytes("https://preview.test/file", new AbortController().signal), /PREVIEW_RESOURCE_LIMIT/);
    assert.equal(cancelled, true);
  } finally { globalThis.fetch = originalFetch; }
});

test("describeFileFormat provides unified rich-format, split, archive and visual-editor metadata", async () => {
  const { describeFileFormat } = await import("../../../lib/documents/file-formats.ts");

  const md = describeFileFormat("docs/guide.md");
  assert.deepEqual(
    { richFormat: md.richFormat, supportsSplit: md.supportsSplit, inlineEditablePreview: md.inlineEditablePreview, visualEditor: md.visualEditor, archive: md.archive },
    { richFormat: "markdown", supportsSplit: true, inlineEditablePreview: false, visualEditor: null, archive: false },
  );

  const csv = describeFileFormat("data/metrics.csv");
  assert.deepEqual(
    { richFormat: csv.richFormat, supportsSplit: csv.supportsSplit, inlineEditablePreview: csv.inlineEditablePreview },
    { richFormat: "tabular", supportsSplit: true, inlineEditablePreview: true },
  );

  const json = describeFileFormat("package.json");
  assert.deepEqual(
    { richFormat: json.richFormat, supportsSplit: json.supportsSplit, inlineEditablePreview: json.inlineEditablePreview },
    { richFormat: "json", supportsSplit: true, inlineEditablePreview: true },
  );

  const jsonl = describeFileFormat("events.jsonl");
  assert.deepEqual(
    { richFormat: jsonl.richFormat, supportsSplit: jsonl.supportsSplit, inlineEditablePreview: jsonl.inlineEditablePreview },
    { richFormat: "json", supportsSplit: true, inlineEditablePreview: false },
  );

  const yaml = describeFileFormat("config.yaml");
  assert.deepEqual(
    { richFormat: yaml.richFormat, supportsSplit: yaml.supportsSplit, textEditable: yaml.textEditable },
    { richFormat: null, supportsSplit: false, textEditable: true },
  );

  for (const [path, richFormat] of [
    ["paper.tex", "latex"],
    ["diagram.mmd", "mermaid"],
    ["fix.patch", "diff"],
    ["notebook.ipynb", "notebook"],
    ["index.html", "html"],
  ]) {
    const desc = describeFileFormat(path);
    assert.equal(desc.richFormat, richFormat, path);
    assert.equal(desc.supportsSplit, true, path);
  }

  assert.equal(describeFileFormat("icon.svg").visualEditor, "svg");
  assert.equal(describeFileFormat("photo.png").visualEditor, "raster");
  assert.equal(describeFileFormat("paper.pdf").visualEditor, "pdf");
  assert.equal(describeFileFormat("deck.pptx").visualEditor, "office");
  assert.equal(describeFileFormat("bundle.tar.gz").archive, true);
  assert.equal(describeFileFormat("archive.zip").archive, true);
});

test("decoder cancels oversized chunked input with no advertised length", async () => {
  const { readPreviewBytes, MAX_PREVIEW_BYTES } = await import("../../../lib/documents/read-preview-bytes.ts");
  const originalFetch = globalThis.fetch;
  let cancelled = false;
  globalThis.fetch = async () => new Response(new ReadableStream({
    start(controller) { controller.enqueue(new Uint8Array(MAX_PREVIEW_BYTES + 1)); },
    cancel() { cancelled = true; },
  }));
  try {
    await assert.rejects(readPreviewBytes("https://preview.test/file", new AbortController().signal), /PREVIEW_RESOURCE_LIMIT/);
    assert.equal(cancelled, true);
  } finally { globalThis.fetch = originalFetch; }
});

test("describeFileFormat provides unified rich-format, split, archive and visual-editor metadata", async () => {
  const { describeFileFormat } = await import("../../../lib/documents/file-formats.ts");

  const md = describeFileFormat("docs/guide.md");
  assert.deepEqual(
    { richFormat: md.richFormat, supportsSplit: md.supportsSplit, inlineEditablePreview: md.inlineEditablePreview, visualEditor: md.visualEditor, archive: md.archive },
    { richFormat: "markdown", supportsSplit: true, inlineEditablePreview: false, visualEditor: null, archive: false },
  );

  const csv = describeFileFormat("data/metrics.csv");
  assert.deepEqual(
    { richFormat: csv.richFormat, supportsSplit: csv.supportsSplit, inlineEditablePreview: csv.inlineEditablePreview },
    { richFormat: "tabular", supportsSplit: true, inlineEditablePreview: true },
  );

  const json = describeFileFormat("package.json");
  assert.deepEqual(
    { richFormat: json.richFormat, supportsSplit: json.supportsSplit, inlineEditablePreview: json.inlineEditablePreview },
    { richFormat: "json", supportsSplit: true, inlineEditablePreview: true },
  );

  const jsonl = describeFileFormat("events.jsonl");
  assert.deepEqual(
    { richFormat: jsonl.richFormat, supportsSplit: jsonl.supportsSplit, inlineEditablePreview: jsonl.inlineEditablePreview },
    { richFormat: "json", supportsSplit: true, inlineEditablePreview: false },
  );

  const yaml = describeFileFormat("config.yaml");
  assert.deepEqual(
    { richFormat: yaml.richFormat, supportsSplit: yaml.supportsSplit, textEditable: yaml.textEditable },
    { richFormat: null, supportsSplit: false, textEditable: true },
  );

  for (const [path, richFormat] of [
    ["paper.tex", "latex"],
    ["diagram.mmd", "mermaid"],
    ["fix.patch", "diff"],
    ["notebook.ipynb", "notebook"],
    ["index.html", "html"],
  ]) {
    const desc = describeFileFormat(path);
    assert.equal(desc.richFormat, richFormat, path);
    assert.equal(desc.supportsSplit, true, path);
  }

  assert.equal(describeFileFormat("icon.svg").visualEditor, "svg");
  assert.equal(describeFileFormat("photo.png").visualEditor, "raster");
  assert.equal(describeFileFormat("paper.pdf").visualEditor, "pdf");
  assert.equal(describeFileFormat("deck.pptx").visualEditor, "office");
  assert.equal(describeFileFormat("bundle.tar.gz").archive, true);
  assert.equal(describeFileFormat("archive.zip").archive, true);
});
