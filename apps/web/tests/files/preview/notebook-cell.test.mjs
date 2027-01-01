/** A link to a cell of a notebook brings the preview to that cell. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({ stubs: {
  "@/lib/i18n": STUBS.i18n,
  "@/components/markdown": "import { createElement } from 'react'; export const Markdown = ({ source }) => createElement('p', null, source); export default Markdown;",
  "@/lib/documents/code-highlighter": "export const highlightCodeLines = () => null;",
  "@/lib/documents/code-highlighter-core": "export const highlightCodeLinesAsync = async () => null;",
} });
installDom({ pathname: "/chat" });
const { createElement } = await import("react");
const { NotebookPreview } = await import("../../../components/files/preview/notebook-preview.tsx");

test("the preview goes to the cell a link names", async () => {
  const seen = [];
  window.HTMLElement.prototype.scrollIntoView = function () { seen.push(this.textContent); };
  const source = JSON.stringify({ cells: ["one", "two", "three"].map((text) => ({ cell_type: "raw", source: text })) });
  const view = await render(createElement(NotebookPreview, { source, fallback: null, cell: { at: 2 } }));
  assert.deepEqual(seen, ["two"]);
  await view.rerender?.(createElement(NotebookPreview, { source, fallback: null, cell: { at: 9 } }));
  assert.deepEqual(seen, ["two"], "a cell that is gone moves nothing");
  await view.unmount();
});
