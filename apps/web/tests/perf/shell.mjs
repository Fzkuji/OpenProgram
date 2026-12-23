/**
 * The app shell, mounted without a browser, for counting what React renders.
 *
 * `scripts/testing/perf/page_work.py` starts it and sends one JSON line per
 * step; the page's requests go back the same way and are answered from the
 * replayed Worker of the scenario gate (replay.py, world.py). Counting is that
 * gate's probe (probe.js). The code is the app's own source: React's
 * development build, the React Compiler applied as in next.config.mjs.
 *
 * The clock is virtual. A timer runs when everything before it is done, one
 * answer or timer is handled at a time, and nothing reads the machine's time:
 * the counts are the same however slow the machine is. No layout exists, so
 * what is drawn by measuring (the windowed list's rows in view) is drawn as in
 * a window of no height; the scenario gate holds those parts in a browser.
 */
import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, readSync, renameSync, writeFileSync, writeSync } from "node:fs";
import { createRequire } from "node:module";
import { relative } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { installDom } from "../_support/dom.mjs";
import { installLoader, transpile, webRoot } from "../_support/load.mjs";

// The marks around the shell's parts that probe.js counts by (lib/perf/profiled.tsx).
process.env.NEXT_PUBLIC_OPENPROGRAM_PROFILING = "1";
const waitForNode = globalThis.setImmediate;

// -- the driver ----------------------------------------------------------
/** Node may have made the pipes non-blocking: then a call that has to wait throws. */
function waited(call) {
  for (;;) {
    try { return call(); } catch (error) { if (error.code !== "EAGAIN") throw error; }
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 1);
  }
}
let buffered = "";
const chunk = Buffer.alloc(1 << 20);
/** The next line of the driver, waited for: nothing else happens meanwhile. */
function line() {
  while (!buffered.includes("\n")) {
    const got = waited(() => readSync(0, chunk));
    if (!got) process.exit(0); // the driver is gone
    buffered += chunk.toString("utf8", 0, got);
  }
  const end = buffered.indexOf("\n");
  const text = buffered.slice(0, end);
  buffered = buffered.slice(end + 1);
  return JSON.parse(text);
}
function tell(message) {
  let bytes = Buffer.from(`${JSON.stringify(message)}\n`);
  while (bytes.length) bytes = bytes.subarray(waited(() => writeSync(1, bytes)));
}
const ask = (request) => { tell(request); return line(); };

// -- virtual time ----------------------------------------------------------
const START = Date.UTC(2026, 0, 5, 12);
const clock = { now: 0, next: 1, timers: new Map() };
const RealDate = Date;
globalThis.Date = class extends RealDate {
  constructor(...given) { if (given.length) super(...given); else super(START + clock.now); }
  static now() { return START + clock.now; }
};
function timer(callback, delay, given, every) {
  const id = clock.next++;
  clock.timers.set(id, { at: clock.now + Math.max(1, Number(delay) || 0), callback, given, every });
  return id;
}
// No measure(): with one, React's development build describes every render to the profiler.
Object.defineProperty(globalThis, "performance", { configurable: true, writable: true, value: {
  now: () => clock.now, timeOrigin: START, mark() {}, clearMarks() {}, getEntriesByType: () => [], getEntriesByName: () => [] } });
globalThis.setTimeout = (callback, delay, ...given) => timer(callback, delay, given);
globalThis.setInterval = (callback, delay, ...given) => timer(callback, delay, given, Math.max(1, Number(delay) || 0));
globalThis.clearTimeout = globalThis.clearInterval = (id) => { clock.timers.delete(id); };
const outside = { imports: 0 }; // reads of code under way

// -- the app's code ----------------------------------------------------------
const require = createRequire(new URL("package.json", webRoot));
const cache = new URL("../../node_modules/.cache/openprogram-react-compiler/", webRoot);
// Before the app's loader is in place, which reads JSON as a module.
const babel = require("@babel/core");
const reactCompiler = require("babel-plugin-react-compiler");
const { version } = require("babel-plugin-react-compiler/package.json");
const hash = (...parts) => createHash("sha256").update(parts.join("\0")).digest("hex");
/** The React Compiler, as the build applies it, and imports that can be waited for. */
function compile(source, path) {
  const name = relative(fileURLToPath(webRoot), path);
  const of = `// ${hash(version, compile, transpile, source)}\n`;
  const kept = new URL(`${hash(name)}.js`, cache); // one file for each source, however often it changes
  try {
    const known = readFileSync(kept, "utf8");
    if (known.startsWith(of)) return known;
  } catch { /* not compiled yet */ }
  const counted = ({ template }) => ({ visitor: { CallExpression(at) {
    if (at.node.callee.type !== "Import" || at.node.counted) return;
    at.node.counted = true;
    at.replaceWith(template.expression("globalThis.__reading(CALL)", { placeholderPattern: /^CALL$/ })({ CALL: at.node }));
    at.skip();
  } } });
  const compiled = babel.transformSync(source, {
    filename: path, babelrc: false, configFile: false,
    parserOpts: { plugins: path.endsWith("x") ? ["typescript", "jsx"] : ["typescript"] },
    plugins: [...(path.endsWith("x") ? [reactCompiler] : []), counted],
  }).code;
  const code = of + transpile(compiled, path);
  mkdirSync(cache, { recursive: true });
  const partial = new URL(`${hash(name)}.${process.pid}`, cache);
  writeFileSync(partial, code);
  renameSync(partial, kept);
  return code;
}
globalThis.__reading = async (code) => {
  outside.imports += 1;
  try { return await code; } finally { outside.imports -= 1; }
};
installLoader({
  compile,
  replace: {
    // The tree draws its rows in a shadow root by measuring; the scenario gate counts it.
    "/components/files/explorer/pierre-file-tree.tsx": `
      import { forwardRef } from "react";
      export const PierreFileTree = forwardRef(() => null), PierreSearchTree = PierreFileTree;`,
  },
  stubs: {
    "next/dynamic": `
      import { createElement, lazy, Suspense } from "react";
      export default function dynamic(load, { loading: Loading } = {}) {
        const Part = lazy(async () => { const read = await load(); return "default" in read ? read : { default: read }; });
        return (props) => createElement(Suspense, { fallback: Loading ? createElement(Loading) : null }, createElement(Part, props));
      }`,
    "next/link": `
      import { createElement } from "react";
      export default ({ href, prefetch, replace, scroll, ...rest }) => createElement("a", { href: String(href), ...rest });`,
    "next/navigation": `
      import { useSyncExternalStore } from "react";
      const watch = (draw) => { globalThis.__route.add(draw); return () => globalThis.__route.delete(draw); };
      const path = () => window.location.pathname;
      export const usePathname = () => useSyncExternalStore(watch, path, path);
      export const useRouter = () => globalThis.__router;
      export const useSearchParams = () => new URLSearchParams(window.location.search);
      export const useParams = () => ({});`,
    "@/lib/nav/use-app-router": "export const useAppRouter = () => globalThis.__router;",
  },
});

// -- the page ----------------------------------------------------------------
const window = installDom({ pathname: "/chat", locale: "en" });
for (const name of ["setTimeout", "setInterval", "clearTimeout", "clearInterval", "Date", "performance"]) window[name] = globalThis[name];
const frame = (callback) => timer(() => callback(clock.now), 16, []);
window.requestAnimationFrame = globalThis.requestAnimationFrame = frame;
window.cancelAnimationFrame = globalThis.cancelAnimationFrame = globalThis.clearTimeout;
// Work a page leaves for when it is idle is no part of a step.
window.requestIdleCallback = globalThis.requestIdleCallback = () => 0;
window.cancelIdleCallback = globalThis.cancelIdleCallback = () => {};
Object.assign(window.location, { protocol: "http:", host: "localhost", hostname: "localhost", port: "" });
globalThis.location = window.location;
// A page in which nothing is selected.
const selection = { anchorNode: null, focusNode: null, anchorOffset: 0, focusOffset: 0, rangeCount: 0, isCollapsed: true, type: "None",
  toString: () => "", removeAllRanges() {}, addRange() {}, collapse() {}, extend() {} };
window.getSelection = globalThis.getSelection = document.getSelection = () => selection;
document.hasFocus = () => true;
const styles = new Proxy({ getPropertyValue: () => "" }, { get: (own, name) => own[name] ?? "" });
window.getComputedStyle = globalThis.getComputedStyle = () => styles;
globalThis.Window = class Window {};
Object.assign(globalThis.Range?.prototype ?? {}, { getClientRects: () => [] });
globalThis.__route = new Set();
const go = (href) => {
  const url = new URL(href, "http://localhost");
  Object.assign(window.location, { pathname: url.pathname, search: url.search, hash: url.hash, href: url.href });
  for (const draw of [...globalThis.__route]) draw();
};
globalThis.__router = { push: go, replace: go, prefetch() {}, back() {}, forward() {}, refresh() {}, bfcacheId: "" };
window.history.pushState = window.history.replaceState = (_state, _title, href) => { if (href) go(href); };

// probe.js counts what it is given: Web Storage with a prototype, and React's commits.
class Storage { setItem(key, value) { this.kept.setItem(key, value); } }
for (const name of ["localStorage", "sessionStorage"]) {
  const kept = globalThis[name];
  const storage = Object.create(Storage.prototype, { kept: { value: kept }, length: { get: () => kept.length } });
  for (const method of ["getItem", "removeItem", "clear", "key"]) storage[method] = kept[method];
  for (const target of [window, globalThis]) Object.defineProperty(target, name, { value: storage, configurable: true });
}
globalThis.Storage = window.Storage = Storage;
const probe = fileURLToPath(new URL("../../scripts/testing/perf/probe.js", webRoot));
window.__opPerf = { names: {} };
vm.runInThisContext(readFileSync(probe, "utf8"), { filename: probe });
globalThis.__REACT_DEVTOOLS_GLOBAL_HOOK__ = window.__REACT_DEVTOOLS_GLOBAL_HOOK__;

const requests = { api: {}, ws: {} };
const count = (kind, name) => { requests[kind][name] = (requests[kind][name] ?? 0) + 1; };
globalThis.fetch = window.fetch = async (input, init = {}) => {
  const url = new URL(typeof input === "string" ? input : input.url ?? String(input), "http://localhost");
  count("api", url.pathname);
  const { status, reply } = ask({ api: init.method ?? "GET", path: url.pathname, query: url.search.slice(1), body: typeof init.body === "string" ? init.body : null });
  await new Promise((done) => setTimeout(done, 5));
  return status === 204 ? new Response(null, { status }) : Response.json(reply, { status });
};
const sockets = [];
globalThis.WebSocket = window.WebSocket = class {
  static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
  readyState = 0;
  listeners = {};
  constructor() {
    sockets.push(this);
    setTimeout(() => { this.readyState = 1; this.emit("open", {}); for (const one of ask({ connect: true })) this.receive(one); }, 5);
  }
  addEventListener(type, listener) { (this.listeners[type] ??= new Set()).add(listener); }
  removeEventListener(type, listener) { this.listeners[type]?.delete(listener); }
  emit(type, event) { this[`on${type}`]?.(event); for (const listener of [...this.listeners[type] ?? []]) listener(event); }
  receive(one) { const data = JSON.stringify(one); setTimeout(() => this.emit("message", { data }), 5); }
  send(text) {
    if (text === "ping") { this.receive({ type: "pong" }); return; }
    const message = JSON.parse(text);
    count("ws", String(message.action));
    for (const one of ask({ ws: message })) this.receive(one);
  }
  close() { this.readyState = 3; this.emit("close", { code: 1000 }); }
};

const { act, createElement, Profiler } = await import("react");
const { createRoot } = await import("react-dom/client");
const { EditorView } = await import("@codemirror/view");
EditorView.prototype.measure = function measure() {}; // reads a layout, and there is none
// Standard output belongs to the driver. PAGE_WORK_DEBUG=1 shows what the app logs.
const said = (...given) => { if (process.env.PAGE_WORK_DEBUG) process.stderr.write(`${given.map(String).join(" ").slice(0, 600)}\n`); };
for (const kind of ["log", "info", "debug", "warn", "error"]) console[kind] = said;

/** Let what is under way finish, then ``ahead`` virtual milliseconds pass, one timer at a time. */
async function settle(ahead) {
  const until = clock.now + ahead;
  for (;;) {
    do { await act(async () => { await new Promise((done) => waitForNode(done)); }); } while (outside.imports);
    let next = null;
    for (const [id, one] of clock.timers) if (one.at <= until && (!next || one.at < next[1].at)) next = [id, one];
    if (!next) break;
    const [id, one] = next;
    if (one.every) one.at += one.every; else clock.timers.delete(id);
    clock.now = Math.max(clock.now, one.every ? one.at - one.every : one.at);
    await act(async () => { one.callback(...one.given); });
  }
  clock.now = until;
}

function counts() {
  const { parts, commits, storage, names, walkError } = window.__opPerf;
  if (walkError) throw new Error(`probe.js could not read a commit: ${walkError}`);
  const found = structuredClone({ parts, commits, storage, names, requests, nodes: document.querySelectorAll("*").length });
  for (const kept of [parts, names, requests.api, requests.ws]) for (const name of Object.keys(kept)) delete kept[name];
  window.__opPerf.commits = 0;
  Object.assign(storage, { writes: 0, bytes: 0 });
  return found;
}

const steps = {
  async open({ ahead, storage }) {
    for (const [key, value] of Object.entries(storage)) window.localStorage.kept.setItem(key, value);
    const { Providers } = await import("../../app/providers.tsx");
    const { default: ShellLayout } = await import("../../app/(shell)/layout.tsx");
    const root = createRoot(document.getElementById("root"));
    // What no part of the shell holds (dialogs, bridges, the shell itself) counts for the page.
    const page = createElement(Profiler, { id: "Page", onRender() {} }, createElement(Providers, null, createElement(ShellLayout)));
    await act(async () => { root.render(page); });
    await settle(ahead);
  },
  async push({ frames, ahead }) {
    for (const one of frames) {
      await act(async () => { sockets.at(-1).emit("message", { data: JSON.stringify(one) }); });
      await settle(ahead);
    }
  },
  async click({ selector, text, ahead }) {
    const found = [...document.querySelectorAll(selector)].filter((one) => !text || one.textContent.includes(text))[0];
    if (!found) throw new Error(`nothing on the page is ${selector}${text ? ` with "${text}"` : ""}`);
    await act(async () => { found.click(); });
    await settle(ahead);
  },
  async type({ selector, text, ahead }) {
    const editor = EditorView.findFromDOM(document.querySelector(selector));
    for (const letter of text) {
      await act(async () => {
        const at = editor.state.selection.main.head;
        editor.dispatch({ changes: { from: at, insert: letter }, selection: { anchor: at + 1 }, userEvent: "input.type" });
      });
      await settle(ahead);
    }
  },
  async wait({ ahead }) { await settle(ahead); },
};

process.on("unhandledRejection", (error) => said("rejected:", error?.stack ?? error));
for (;;) {
  const step = line();
  try {
    await steps[step.step](step);
    tell({ done: counts() });
  } catch (error) {
    tell({ failed: String(error?.stack ?? error) });
  }
}
