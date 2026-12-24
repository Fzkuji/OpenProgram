// The page side of a demonstration recorded in the App's browser
// (apps/desktop/main/web-views/webtab-recorder-preload.js), in a DOM: how a
// control is named, what is one step, and what never leaves the page.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";

const { JSDOM, VirtualConsole } = createRequire(import.meta.url)("jsdom");
const source = readFileSync(new URL("../../../desktop/main/web-views/webtab-recorder-preload.js", import.meta.url), "utf8");

/** The page side in a DOM. A test cannot make a trusted event, so it calls the listeners with one. */
function page(html) {
  const heard = new Map();
  const { window } = new JSDOM(`<!doctype html><body>${html}</body>`, { pretendToBeVisual: true, virtualConsole: new VirtualConsole() });
  const listeners = new Map();
  window.addEventListener = (type, listener) => listeners.set(type, listener);
  window.removeEventListener = (type) => listeners.delete(type);
  const timers = [];
  window.setTimeout = (run) => timers.push(run);
  window.clearTimeout = (id) => { timers[id - 1] = null; };
  const sent = [];
  new Function("require", "window", source)(() => ({
    ipcRenderer: { on: (channel, listener) => heard.set(channel, listener), send: (_channel, event) => sent.push(event) },
  }), window);
  const tell = (state) => heard.get("webtab:record")(null, state);
  const el = (selector) => window.document.querySelector(selector);
  const fire = (type, target, more = {}) => {
    const at = typeof target === "string" ? el(target) : target;
    listeners.get(type)?.({ type, isTrusted: true, detail: 1, target: at, composedPath: () => [at], ...more });
  };
  const wait = () => { for (const run of timers.splice(0)) run?.(); };
  const type = (selector, value) => { el(selector).value = value; fire("input", selector); };
  const take = () => sent.splice(0);
  return { tell, el, fire, wait, type, take, listeners };
}

test("no picture and no value where a password or a code can be read", () => {
  const view = page(`
    <input id="pw" type="password" aria-label="Kennung"><button id="show">Show</button>
    <label for="de">Kennwort</label><input id="de">
    <div id="code">${[1, 2, 3, 4].map((digit) => `<input maxlength="1" id="d${digit}" aria-label="Digit ${digit}">`).join("")}</div>
    <details><summary id="more">More</summary></details><div contenteditable="true" id="rich" aria-label="Body">x</div>
    <button id="long">${"word ".repeat(60)}</button>
    <iframe id="pay" title="Card" src="https://pay.example/"></iframe><button id="buy">Buy</button>`);
  view.tell("on");
  view.el("#pw").value = "hunter2";
  view.fire("click", "#show");
  view.el("#pw").type = "text";
  view.wait();
  assert.equal(view.take()[0].hide, true, "the click that shows a password brings no picture of it");
  view.el("#pw").value = "";
  for (const field of ["#de", "#d2"]) {
    view.type(field, "7");
    view.fire("change", field);
    const [step] = view.take();
    assert.deepEqual([step.secure, "value" in step], [true, false], field);
    view.el(field).value = "";
  }
  view.fire("click", "#more");
  view.fire("input", "#rich");
  view.wait();
  view.tell("settle");
  assert.deepEqual(view.take().slice(0, 2).map(({ element }) => [element.role, element.name, element.named]),
    [["text", "More", undefined], ["text field", "Body", undefined]], "what get_by_role does not find is told in words only");
  view.fire("click", "#long");
  view.wait();
  const [long] = view.take();
  assert.deepEqual([long.hide, long.element.named], [undefined, undefined], "a name that was cut finds nothing");
  view.el("#pay").focus();
  view.fire("blur", "body");
  view.wait();
  view.fire("click", "#buy");
  view.wait();
  assert.equal(view.take().at(-1).hide, true, "what the page inside holds could be a card number");
  view.el("#pay").remove();
  view.fire("click", "#buy");
  view.wait();
  assert.equal(view.take()[0].hide, undefined);
});

test("a page reports the person's steps by role and name, and no secret", () => {
  const view = page(`
    <h1>Orders</h1>
    <form aria-label="New order">
      <label for="client">Client <b>name</b></label><input id="client">
      <label>Paid <input type="checkbox" id="paid"></label>
      <select id="country" aria-label="Country"><option>Austria</option><option>Chile</option></select>
      <label for="pw">Password</label><input id="pw" type="password">
      <input id="code" autocomplete="one-time-code" aria-label="Six digits">
      <input id="pin" name="user_pin" aria-label="Number">
      <textarea id="note" aria-label="Note"></textarea>
      <button id="save" type="button"><span aria-hidden="true">*</span> Save <em>order</em></button>
    </form>
    <ul><li>Ada <a id="one" href="/1">Open</a></li><li>Bo <a id="two" href="/2">Open</a></li></ul>
    <div id="plain">Total 5</div>
    <iframe id="pay" title="Payment" src="https://pay.example/form"></iframe>`);
  view.fire("click", "#save");
  assert.deepEqual(view.take(), [], "nothing is heard before a recording starts");
  view.tell("on");

  view.type("#client", "Ada");
  view.type("#client", "Ada Co");
  view.fire("click", "#save");
  view.wait();
  const place = 'form "New order"';
  assert.deepEqual(view.take(), [
    { type: "fill", element: { role: "textbox", name: "Client name", place, named: true }, value: "Ada Co" },
    { type: "click", element: { role: "button", name: "Save order", place, named: true } },
  ], "a field is one step with what it holds, before the click that follows");
  view.fire("change", "#client");
  assert.deepEqual(view.take(), [], "the change the page announces afterwards is no new step");

  view.fire("click", "label > input");
  view.el("#paid").checked = true;
  view.fire("change", "#paid");
  view.el("#country").value = "Chile";
  view.fire("change", "#country");
  assert.deepEqual(view.take().map((event) => [event.element.role, event.element.name, event.value]), [
    ["checkbox", "Paid", true], ["combobox", "Country", ["Chile"]],
  ], "boxes and lists report what they were set to, not the click");

  for (const [selector, value] of [["#pw", "hunter2"], ["#code", "123456"], ["#pin", "0815"]]) {
    view.type(selector, value);
    view.fire("blur", selector);
    const [step] = view.take();
    assert.deepEqual([step.secure, "value" in step], [true, false], `${selector} leaves no value`);
    assert.ok(!JSON.stringify(step).includes(value));
  }
  view.el("#pw").type = "text";
  view.type("#pw", "hunter3");
  view.fire("click", "#save");
  view.wait();
  const [shown, press] = view.take();
  assert.equal(shown.secure, true, "a password that is shown is one still");
  assert.equal(press.hide, true, "no picture while it can be read");
  view.el("#pw").value = "";
  view.el("#code").value = "";
  view.el("#pin").value = "";

  view.fire("click", "#two");
  view.fire("click", "#two", { detail: 2 });
  view.wait();
  assert.deepEqual(view.take(), [{
    type: "click", count: 2, element: { role: "link", name: "Open", place: 'list item "Bo Open"', named: true, alike: 2 },
  }], "two clicks are one double click, and what else has the name is counted");

  view.type("#note", "first line");
  view.fire("keydown", "#note", { key: "Enter" });
  view.wait();
  assert.deepEqual(view.take(), [], "Enter in a field of several lines is a new line");
  view.fire("keydown", "#note", { key: "Enter" });
  view.el("#note").value = "";
  view.wait();
  assert.deepEqual(view.take().map((event) => event.value ?? event.keys), ["first line", "Enter"], "or it sends");
  view.type("#client", "x");
  view.fire("keydown", "#client", { key: "Enter" });
  view.fire("keydown", "#client", { key: "v", ctrlKey: true });
  view.fire("keydown", "#client", { key: "a" });
  view.fire("keydown", "#client", { key: "s", ctrlKey: true });
  assert.deepEqual(view.take().map((event) => event.value ?? event.keys), ["x", "Enter", "ctrl+s"]);

  view.fire("click", "#plain");
  view.fire("click", "#one", { isTrusted: false });
  view.fire("contextmenu", "#one");
  view.wait();
  const [plain, menu, ...rest] = view.take();
  assert.deepEqual([plain.element, menu.button, rest], [{ role: "text", name: "Total 5", place: "" }, "right", []],
    "a script's click is not the person's");

  view.el("#pay").focus();
  view.fire("blur", "body");
  view.wait();
  assert.deepEqual(view.take(), [{ type: "embedded", url: "https://pay.example/form", element: { role: "frame", name: "Payment" } }]);

  view.type("#client", "last");
  view.tell("settle");
  assert.deepEqual(view.take().map((event) => event.value ?? event.type), ["last", "settled"]);
  view.tell("off");
  assert.equal(view.listeners.size, 0);
});
