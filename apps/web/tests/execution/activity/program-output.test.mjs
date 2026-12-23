// A program's output on the page: each answer adds settled text and replaces
// the unfinished line; the page holds a bounded text and draws only its end again.
import assert from "node:assert/strict";
import { createRequire, registerHooks } from "node:module";
import { readFileSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parseHTML } from "linkedom";
import ts from "typescript";

const webRoot = new URL("../../../", import.meta.url);
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.endsWith(".module.css")) return { url: "data:text/javascript,export default new Proxy({}, { get: (_, name) => name })", shortCircuit: true };
    if (specifier === "@/lib/execution/program-output") return { url: new URL("lib/execution/program-output.ts", webRoot).href, shortCircuit: true };
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (!url.endsWith(".tsx")) return nextLoad(url, context);
    return { format: "module", shortCircuit: true, source: ts.transpileModule(readFileSync(fileURLToPath(url), "utf8"), {
      compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText };
  },
});
const { window } = parseHTML("<!doctype html><html><body></body></html>");
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });

const { mergeOutput, terminalUpdate, terminalText, BLOCK_SIZE } = await import("../../../lib/execution/program-output.ts");
const { ProgramOutput } = await import("../../../components/right-sidebar/running/program-progress.tsx");
const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");

const MIB = 1024 * 1024;
const size = (text) => Buffer.byteLength(text);
/** The answer to a page that holds `held` when `settled` was printed after it. */
const answer = (held, settled, open = "") => {
  const from = held?.next ?? 0, next = from + size(settled);
  return { from, next, end: next + size(open), open, segments: settled ? [{ at: from, end: next, text: settled }] : [] };
};
const add = (held, settled, open) => mergeOutput(held, answer(held, settled, open));
const textOf = (output) => terminalText(output).replace("\x1b7", "");
const shownOf = ({ reading, length, open }) => ({ reading, length, open });
const lines = (count, word = "line") => Array.from({ length: count }, (_, index) => `${word} ${String(index).padStart(10, "0")}\n`).join("");

test("answers add up to the output and the unfinished line is held once", () => {
  let output = add(null, "start\n", " 10%");
  output = add(output, "", " 20%");
  assert.equal(textOf(output), "start\n 20%");
  output = add(output, "100% 漢字🙂\n", "");
  assert.equal(textOf(output), "start\n100% 漢字🙂\n");
  assert.equal(add(output, "", ""), output, "an answer without anything new changes nothing");
});

test("an answer from the beginning replaces what was held", () => {
  const held = add(null, "old\n", "x");
  const output = mergeOutput(held, { from: 0, next: 4, end: 4, open: "", segments: [{ at: 0, end: 4, text: "new\n" }] });
  assert.equal(textOf(output), "new\n");
  assert.notEqual(output.reading, held.reading);
});

test("the page holds a bounded text in a bounded number of blocks and says what is missing", () => {
  let output = null;
  const piece = lines(8 * 1024);
  for (let printed = 0; printed < 12 * MIB; printed += piece.length) output = add(output, piece, "");
  const held = output.blocks.reduce((sum, block) => sum + block.text.length, 0);
  assert.ok(held <= 2 * MIB + 2 * BLOCK_SIZE + piece.length, `${held} characters are held`);
  assert.ok(output.blocks.length <= 40, `${output.blocks.length} blocks`);
  const missing = Number(/\.\.\. (\d+) bytes omitted \.\.\./.exec(textOf(output))[1]);
  assert.equal(held + missing, output.next);

  let long = null;
  for (let part = 0; part < 100; part++) long = add(long, "x".repeat(BLOCK_SIZE), "");
  assert.ok(long.blocks.reduce((sum, block) => sum + block.text.length, 0) <= 3 * MIB, "one endless line is bounded, too");
});

test("small answers are joined, and a long one is parted at lines", () => {
  let output = null;
  for (let index = 0; index < 500; index++) output = add(output, "a line\n", "");
  assert.equal(output.blocks.length, 1);
  const whole = lines(64 * 1024, "漢");
  output = add(null, whole, "");
  assert.equal(textOf(output), whole);
  assert.ok(output.blocks.length > 8 && output.blocks.every(block => block.text.endsWith("\n")));
  assert.equal(output.blocks.at(-1).end, size(whole));
  assert.ok(output.blocks.every((block, index) => block.at === (output.blocks[index - 1]?.end ?? 0)));
});

test("a refresh draws the last block and the unfinished line only", async () => {
  const host = window.document.createElement("div");
  const root = createRoot(host);
  let output = add(null, `\x1b[31mred\n${lines(64 * 1024)}`, " 10%");
  const show = () => act(async () => { root.render(createElement(ProgramOutput, { output, live: false, empty: "none" })); });
  await show();
  const before = [...host.querySelector("pre").childNodes];
  assert.ok(before.length > 8);
  assert.ok(before.filter(node => node.textContent.length > 1).every(node => node.className === "c31"), "the colour carries across blocks");
  const matchAll = String.prototype.matchAll;
  let parsed = 0;
  String.prototype.matchAll = function (...args) { parsed += this.length; return matchAll.apply(this, args); };
  try {
    output = add(output, "one more\n", " 20%");
    await show();
  } finally { String.prototype.matchAll = matchAll; }
  assert.ok(parsed <= BLOCK_SIZE + 100, `${parsed} characters were read again`);
  const text = host.querySelector("pre").textContent;
  assert.ok(text.endsWith("\none more\n 20%") && !text.includes("10%"));
  assert.equal(host.querySelector("pre").childNodes[0], before[0]);
  output = add(null, "", "");
  await show();
  assert.equal(host.textContent, "none");
  output = add(output, "only\n", "");
  await show();
  assert.equal(host.textContent, "only", "the last line's end leaves no empty line");
  await act(async () => root.unmount());
});

test("a terminal view is given the increment and shows a redrawn line once", async () => {
  const { Terminal } = createRequire(import.meta.url)("@xterm/xterm");
  const terminal = new Terminal({ cols: 20, rows: 5, convertEol: true, scrollback: 100, allowProposedApi: true });
  const screen = () => {
    const buffer = terminal.buffer.active;
    return Array.from({ length: buffer.length }, (_, row) => buffer.getLine(row).translateToString(true)).join("\n").trimEnd();
  };
  let output = add(null, lines(10, "row"), "a line longer than the screen is wide 10%"), written = 0;
  const write = (text) => { written += text.length; return new Promise(resolve => terminal.write(text, resolve)); };
  await write(terminalText(output));
  written = 0;
  const steps = [["", "a line longer than the screen is wide 20%"], ["a line longer than the screen is wide 100%\n", ""],
    ["", "next"], ["", "next line"], ["next line is done\nand one\n", "tail"]];
  const all = lines(10, "row");
  let settled = all;
  for (const [text, open] of steps) {
    const next = add(output, text, open);
    const update = terminalUpdate(shownOf(output), next, 1000);
    assert.notEqual(update, null);
    await write(update);
    settled += text;
    output = next;
    const wrapped = (settled + open).split("\n").flatMap(line => line.match(/.{1,20}/g) ?? [""]).map(line => line.trimEnd()).join("\n").trimEnd();
    assert.equal(screen(), wrapped);
  }
  assert.ok(written < 250, `${written} characters for five small refreshes`);
  assert.equal(terminalUpdate(shownOf(output), add(null, "again\n", ""), 1000), null, "another reading needs a cleared terminal");
  terminal.dispose();
});
