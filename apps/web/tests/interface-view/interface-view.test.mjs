// The window's copy of the two settings, the covering of personal information,
// and the controls that change them, against a Worker made of one object.
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader();
const window = installDom();

/** The settings the Worker holds, whether it can be reached, and what was sent to it. */
const worker = { rows: {}, offer: false, up: true, names: ["Anna Lee", "ANNA-PC"], sent: [] };
globalThis.fetch = async (url, init) => {
  if (!worker.up) throw new TypeError("fetch failed");
  const path = String(url);
  let body = { ok: true };
  if (init?.method === "POST") {
    const { key, value } = JSON.parse(init.body);
    worker.sent.push([key, value]);
    worker.rows[key] = value;
  } else if (path.includes("personal-info")) body = { names: worker.names };
  else {
    body = {
      offer: worker.offer,
      settings: ["interface.view", "interface.hide_personal"].map((key) => ({ key, value: worker.rows[key] })),
    };
  }
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
};

// The CSS Custom Highlight API as the cover uses it.
const highlights = new Map();
globalThis.Highlight = window.Highlight = class extends Set {};
globalThis.StaticRange = window.StaticRange = class { constructor(init) { Object.assign(this, init); } };
globalThis.CSS = window.CSS = { highlights };
globalThis.NodeFilter ??= { SHOW_TEXT: 4 };
globalThis.HTMLFormElement = window.HTMLFormElement;
globalThis.getComputedStyle = window.getComputedStyle = () => ({ getPropertyValue: () => "", display: "block" });
// linkedom's walker only goes forward from its root.
const ownWalker = document.createTreeWalker.bind(document);
document.createTreeWalker = (root, show, ...rest) => {
  if (show !== 4) return ownWalker(root, show, ...rest);
  const texts = [];
  const read = (node) => { for (const child of node.childNodes) child.nodeType === 3 ? texts.push(child) : read(child); };
  read(root);
  let at = -1;
  return {
    set currentNode(node) { at = texts.indexOf(node); },
    nextNode: () => texts[at + 1] ? texts[++at] : null,
    previousNode: () => texts[at - 1] ? texts[--at] : null,
  };
};
const covered = () => [...(highlights.get("personal") ?? [])]
  .map((range) => range.startContainer.data.slice(range.startOffset, range.endOffset)).sort();

const { createElement: h } = await import("react");
const store = await import("../../lib/interface-view/store.ts");
const save = await import("../../lib/interface-view/save.ts");
const { INTERFACE_URL } = await import("../../lib/interface-view/keys.ts");
const cover = await import("../../lib/interface-view/personal-cover.ts");
const { useInterfaceSync } = await import("../../lib/interface-view/use-interface-sync.ts");
const { ViewQuestion } = await import("../../components/interface-view/view-question.tsx");
const { InterfaceSettings } = await import("../../components/interface-view/interface-settings.tsx");
const cache = await import("../../lib/prefs/settings-cache.ts");

const root = document.documentElement;
const later = () => new Promise((resolve) => setTimeout(resolve, 30));

beforeEach(() => {
  Object.assign(worker, { rows: {}, offer: false, up: true, sent: [] });
  localStorage.clear();
  localStorage.setItem("agentic_locale", "en");
  store.forgetInterfaceView();
  highlights.clear();
});
afterEach(() => { document.body.replaceChildren(); });

test("a change holds at once, is saved for every client, and marks the page", async () => {
  const saving = save.saveInterfaceView({ simple: true });
  assert.equal(store.interfaceView().simple, true, "before the Worker answers");
  assert.ok(root.hasAttribute("data-simple-view"));
  assert.equal(await saving, "");
  assert.deepEqual(worker.sent, [["interface.view", "simple"]]);
  store.acceptSaved({ simple: false, hidePersonal: false });
  assert.equal(store.interfaceView().simple, false, "a later value from another client counts again");
  assert.ok(!root.hasAttribute("data-simple-view"));
});

test("what could not be saved keeps holding here, whatever an older answer says", async () => {
  worker.up = false;
  assert.notEqual(await save.saveInterfaceView({ hidePersonal: true }), "");
  store.acceptSaved({ simple: true, hidePersonal: false });
  assert.deepEqual(store.interfaceView(), { simple: true, hidePersonal: true });
  store.forgetInterfaceView();
  assert.equal(store.interfaceView().hidePersonal, true, "and in the first frame after a restart");
});

test("a damaged copy in the browser reads as the full view", () => {
  localStorage.setItem("openprogram.interface", "{");
  assert.deepEqual(store.interfaceView(), { simple: false, hidePersonal: false });
});

test("the cover follows the text of the page, and leaves nothing behind", async () => {
  const text = document.body.appendChild(document.createElement("p"));
  text.textContent = "From anna@example.com on ANNA-PC";
  const field = document.body.appendChild(document.createElement("input"));
  field.value = "anna@example.com";
  const stop = cover.startPersonalCover();
  assert.deepEqual(covered(), [], "off: nothing is covered");
  store.changeHere({ hidePersonal: true });
  assert.deepEqual(covered(), ["anna@example.com"]);
  cover.setPersonalNames(["ANNA-PC"]);
  assert.deepEqual(covered(), ["ANNA-PC", "anna@example.com"]);
  assert.ok(field.hasAttribute("data-personal-value"));

  document.body.appendChild(document.createElement("p")).textContent = "bob@example.com";
  await later();
  assert.deepEqual(covered(), ["ANNA-PC", "anna@example.com", "bob@example.com"]);
  text.remove();
  await later();
  assert.deepEqual(covered(), ["bob@example.com"], "a removed text is let go");
  assert.equal(cover.withoutPersonal("Ask anna@example.com on ANNA-PC"), "Ask ••• on •••");

  store.changeHere({ hidePersonal: false });
  assert.equal(highlights.has("personal"), false);
  assert.ok(!field.hasAttribute("data-personal-value"));
  assert.equal(localStorage.getItem("openprogram.personal-names"), null, "the names are not kept once it is off");
  assert.equal(cover.withoutPersonal("anna@example.com"), "anna@example.com");
  stop();
});

test("a name is found across the pieces of a coloured line, and inside the file tree", async () => {
  localStorage.setItem("openprogram.personal-names", JSON.stringify(["christopherson"]));
  const code = document.body.appendChild(document.createElement("pre"));
  for (const piece of ["/** by <anna", "@example", ".com>\n * christo", "\n", "pherson"]) {
    code.appendChild(document.createElement("span")).textContent = piece;
  }
  const plain = document.body.appendChild(document.createElement("p"));
  plain.innerHTML = "<span>christo</span><span>pherson</span>";
  document.body.appendChild(document.createElement("div")).innerHTML = "<svg><text>by christopherson</text><text>other</text></svg>";
  const label = document.querySelector("text");
  const tree = document.createElement("file-tree-container");
  const rows = tree.attachShadow({ mode: "open" });
  const half = (text) => `<div data-truncate-content="visible">${text}</div><div data-truncate-content="overflow">${text}</div>`;
  rows.innerHTML = `<div data-truncate-group-container="middle">${half("christo")}${half("pherson")}</div>`;
  document.body.append(tree);
  store.changeHere({ hidePersonal: true });
  const stop = cover.startPersonalCover();
  const ranges = () => [...(highlights.get("personal") ?? [])];
  const inCode = ranges().filter((range) => code.contains(range.startContainer));
  assert.ok(inCode.length > 0);
  for (const range of inCode) {
    assert.deepEqual([range.startContainer.data, range.startOffset, range.endContainer.data, range.endOffset],
      ["/** by <anna", 8, ".com>\n * christo", 4]);
  }
  assert.ok(!ranges().some((range) => plain.contains(range.startContainer)), "ordinary text is read piece by piece");
  const inTree = () => ranges().filter((range) => rows.contains(range.startContainer))
    .map((range) => range.startContainer.data).sort();
  assert.deepEqual(inTree(), ["christo", "christo", "pherson", "pherson"], "both halves of a shortened file name");

  assert.ok(label.hasAttribute("data-personal-label"), "a label of a drawing is not drawn");
  assert.equal(document.querySelectorAll("[data-personal-label]").length, 1);

  const added = document.createElement("div");
  added.textContent = "bob@example.com.pdf";
  rows.append(added);
  await later();
  assert.ok(inTree().includes("bob@example.com.pdf"), "a row the tree draws later");
  tree.remove();
  await later();
  assert.deepEqual(inTree(), [], "a closed tree is let go");
  store.changeHere({ hidePersonal: false });
  assert.ok(!label.hasAttribute("data-personal-label"));
  stop();
});

test("quick changes reach the Worker in their order, and cleared storage uncovers nothing", async () => {
  await Promise.all([save.saveInterfaceView({ hidePersonal: true }), save.saveInterfaceView({ hidePersonal: false }),
    save.saveInterfaceView({ hidePersonal: true })]);
  assert.deepEqual(worker.sent.map(([, value]) => value), [true, false, true]);
  const stop = store.followOtherWindows();
  localStorage.clear();
  const event = new window.Event("storage");
  Object.assign(event, { key: null, newValue: null });
  window.dispatchEvent(event);
  assert.equal(store.interfaceView().hidePersonal, true);
  stop();
});

const Sync = () => { useInterfaceSync(); return null; };

test("the shell reads the settings and the names, and the App menus switch them", async () => {
  worker.rows = { "interface.view": "simple", "interface.hide_personal": true };
  cache.invalidate(INTERFACE_URL);
  const seen = [];
  let toggle = null;
  window.openprogramDesktop = { interfaceView: { set: (state) => seen.push(state), onToggle: (listener) => { toggle = listener; return () => { toggle = null; }; } } };
  const view = await render(h(Sync));
  await view.act(later);
  assert.deepEqual(store.interfaceView(), { simple: true, hidePersonal: true });
  assert.deepEqual(JSON.parse(localStorage.getItem("openprogram.personal-names")), worker.names);
  assert.deepEqual(seen.at(-1), { simple: true, hidePersonal: true }, "the App's menus show the same state");
  await view.act(async () => { toggle("simple"); await later(); });
  assert.equal(worker.rows["interface.view"], "full");
  assert.deepEqual(seen.at(-1), { simple: false, hidePersonal: true });
  await view.unmount();
  assert.equal(toggle, null);
  delete window.openprogramDesktop;
});

const button = (name) => [...document.querySelectorAll("button")].find((node) => node.textContent.includes(name));

test("the first start asks once; an answer that is not saved stays open with the reason", async () => {
  worker.offer = true;
  cache.invalidate(INTERFACE_URL);
  const view = await render(h(ViewQuestion));
  await view.act(later);
  assert.ok(document.querySelector("[data-view-question]"), "the question is open");
  worker.up = false;
  await view.act(async () => { document.querySelector('[data-answer="everyday"]').click(); await later(); });
  assert.match(document.querySelector('[role="alert"]').textContent, /Not saved: .+ Choose again/);
  worker.up = true;
  worker.offer = false;
  await view.act(async () => { document.querySelector('[data-answer="everyday"]').click(); await later(); });
  assert.equal(document.querySelector("[data-view-question]"), null);
  assert.equal(worker.rows["interface.view"], "simple");
  await view.unmount();
});

test("closing the question stores the full view, and nobody else is asked", async () => {
  worker.offer = true;
  cache.invalidate(INTERFACE_URL);
  const view = await render(h(ViewQuestion));
  await view.act(later);
  await view.act(async () => { button("Not now").click(); await later(); });
  assert.equal(document.querySelector("[data-view-question]"), null);
  assert.equal(worker.rows["interface.view"], "full");
  await view.unmount();

  worker.offer = false;
  cache.invalidate(INTERFACE_URL);
  const again = await render(h(ViewQuestion));
  await again.act(later);
  assert.equal(document.querySelector("[data-view-question]"), null);
  await again.unmount();
});

test("Settings switches both and says when a browser cannot cover text", async () => {
  const view = await render(h(InterfaceSettings));
  assert.match(view.container.textContent, /Full: everything is shown/);
  assert.doesNotMatch(view.container.textContent, /This browser can cover only/);
  await view.act(async () => { button("Simple").click(); await later(); });
  assert.match(view.container.textContent, /Simple: steps are told in ordinary words/);
  await view.act(async () => { view.container.querySelector("#hide-personal").click(); await later(); });
  assert.deepEqual(worker.sent, [["interface.view", "simple"], ["interface.hide_personal", true]]);
  await view.unmount();

  const kept = globalThis.Highlight;
  delete globalThis.Highlight;
  const old = await render(h(InterfaceSettings));
  assert.match(old.container.textContent, /This browser can cover only your name and picture/);
  await old.unmount();
  globalThis.Highlight = kept;
});
