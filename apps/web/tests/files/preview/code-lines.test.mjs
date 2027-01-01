// A long file draws the lines on screen; the text of the others stays in the
// page, where search, selection and copy find it.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render, setRect } from "../../_support/dom.mjs";

installLoader({ stubs: {
  "@/components/animated-icons": "export const SearchIcon = () => null; export const XIcon = () => null;",
  "@/lib/documents/code-highlighter": "export const extToHljsLang = () => null; export const highlightCodeLines = () => null;",
  "@/lib/documents/code-highlighter-core": "export const extToHljsLang = () => null; export const ensureHljsLanguage = async () => false; export const highlightLoadedLines = () => null; export const highlightCodeLinesAsync = async () => null;",
} });
installDom();
const observers = new Map();
let observerInstances = 0;
globalThis.IntersectionObserver = window.IntersectionObserver = class {
  constructor(callback) { this.callback = callback; observerInstances += 1; }
  observe(target) { observers.set(target, this.callback); }
  unobserve(target) { observers.delete(target); }
  disconnect() { for (const [target, callback] of observers) if (callback === this.callback) observers.delete(target); }
};
window.getSelection = () => null;
const { createElement: h } = await import("react");
const { NumberedCode } = await import("../../../components/files/preview/code-preview.tsx");

const text = Array.from({ length: 20_000 }, (_, n) => (n % 7 !== 3 ? `line ${n}` : "")).join("\n");
let view;
afterEach(async () => { await view?.unmount(); view = undefined; observerInstances = 0; });
const drawn = () => [...view.container.querySelectorAll(".codeLine")];
const blocks = () => [...view.container.querySelector("pre").children];
const scrolled = (block, isIntersecting, height = 900) => view.act(() => {
  setRect(block, { height });
  observers.get(block)([{ target: block, isIntersecting, boundingClientRect: block.getBoundingClientRect() }]);
});

test("twenty thousand lines draw the ones on screen and hold the text of all", async () => {
  view = await render(h(NumberedCode, { content: text, path: "big.txt" }));
  assert.equal(observerInstances, 1, "one shared IntersectionObserver observes all blocks");
  assert.ok(drawn().length <= 300, `${drawn().length} lines`);
  assert.ok(view.container.querySelectorAll("*").length < 3000);
  const held = () => blocks().map((block) => [...block.querySelectorAll(".lineText")].map((line) => line.textContent).join("\n")).join("\n");
  const whole = text.split("\n").map((line) => line || " ").join("\n");
  assert.equal(held(), whole);
  const block = blocks()[200];
  await scrolled(block, true);
  assert.equal(block.childElementCount, 50);
  assert.equal(block.firstElementChild.textContent, "10001line 10000");
  assert.equal(held(), whole);
  await scrolled(block, false, 0);
  assert.equal(block.childElementCount, 50, "a hidden pane keeps what it drew");
  await scrolled(block, false);
  assert.equal(block.childElementCount, 1);
  assert.equal(held(), whole);
});

test("the next match is drawn and scrolled to, wherever it is", async () => {
  view = await render(h(NumberedCode, { content: `${text}\nneedle one\nneedle two`, path: "big.txt" }));
  const root = view.container.firstElementChild;
  await view.act(() => root.dispatchEvent(Object.assign(new window.Event("keydown", { bubbles: true, cancelable: true }), { key: "f", ctrlKey: true })));
  const input = view.container.querySelector("input");
  const shown = [];
  window.HTMLElement.prototype.scrollIntoView = function scrollIntoView() { shown.push(this.textContent); };
  const props = () => input[Object.keys(input).find((key) => key.startsWith("__reactProps$"))];
  await view.act(() => props().onChange({ target: { value: "needle" }, currentTarget: { value: "needle" } }));
  await view.act(() => input.dispatchEvent(Object.assign(new window.Event("keydown", { bubbles: true, cancelable: true }), { key: "Enter" })));
  assert.deepEqual(shown, ["20002needle two"]);
  assert.equal(view.container.querySelectorAll(".codeLineMatch").length, 2);
});

test("a file of a few hundred lines is drawn whole", async () => {
  view = await render(h(NumberedCode, { content: text.split("\n").slice(0, 300).join("\n"), path: "small.txt" }));
  assert.equal(drawn().length, 300);
  assert.equal(observers.size, 0);
});

test("a file with Windows line ends holds the same text in both forms", async () => {
  view = await render(h(NumberedCode, { content: text.replaceAll("\n", "\r\n"), path: "big.txt" }));
  assert.ok(!view.container.textContent.includes("\r"));
  assert.equal(blocks().length, 400);
});

test("a file opened at a line draws, marks and scrolls to it", async () => {
  const shown = [];
  window.HTMLElement.prototype.scrollIntoView = function scrollIntoView() { shown.push(this.textContent); };
  view = await render(h(NumberedCode, { content: text, path: "big.txt", line: 12_346 }));
  assert.deepEqual(shown, ["12346line 12345"]);
  assert.deepEqual([...view.container.querySelectorAll(".codeLineMatch")].map((line) => line.textContent), ["12346line 12345"]);
  await view.unmount();
  view = await render(h(NumberedCode, { content: "a\nb", path: "short.txt", line: 9 }));
  assert.equal(shown.at(-1), "2b", "a line past the end is the last one");
});
