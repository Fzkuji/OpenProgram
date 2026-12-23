/**
 * The window on screen stays when a phone is turned: until the other's code is
 * there, and also when it cannot be read (components/device-window.tsx).
 */
import assert from "node:assert/strict";
import { beforeEach, mock, test } from "node:test";
import { installDom, render } from "../_support/dom.mjs";
import { installLoader } from "../_support/load.mjs";

installDom({ pathname: "/chat" });
installLoader({ stubs: {
  "@/lib/layout/phone": `
    import { useSyncExternalStore } from "react";
    const told = new Set();
    let phone = true;
    globalThis.__turn = (next) => { phone = next; for (const tell of told) tell(); };
    export const useTouchPhone = () => useSyncExternalStore((tell) => { told.add(tell); return () => told.delete(tell); }, () => phone);
  `,
} });
const { act, Component, createElement: h } = await import("react");
const { DeviceWindow } = await import("../../components/device-window.tsx");

let up;
let asked;
globalThis.fetch = async (path) => { asked.push(path); if (!up) throw new TypeError("no connection"); return { status: 200 }; };
beforeEach(() => { up = true; asked = []; globalThis.__turn(true); });

class Boundary extends Component {
  state = {};
  static getDerivedStateFromError(error) { return { error }; }
  render() { return this.state.error ? h("em", null, this.state.error.message) : this.props.children; }
}
const named = (name) => ({ children }) => h("b", null, name, " ", children);
/** Like the bundler: a read that failed once fails again without asking. */
function code(name) {
  let read;
  const ask = () => read ??= up ? Promise.resolve(named(name)) : Promise.reject(new Error(`no ${name}`));
  return Object.assign(ask, { wasRead: () => Boolean(read) });
}
const settle = () => act(async () => { for (let i = 0; i < 20; i += 1) await Promise.resolve(); });
const open = async (phone, desktop, page = "page") => {
  const view = await render(h(Boundary, null, h(DeviceWindow, { phone, desktop, empty: h("i") }, page)));
  await settle();
  return view;
};

test("the first window is read without asking the server first, and only that one", async () => {
  const [phone, desktop] = [code("phone"), code("desktop")];
  const view = await open(phone, desktop);
  assert.equal(view.container.textContent, "phone page");
  assert.deepEqual([desktop.wasRead(), asked.length], [false, 0]);
  await act(async () => globalThis.__turn(false));
  await settle();
  assert.equal(view.container.textContent, "desktop page");
  await view.unmount();
});

test("turned with no connection, the window stays and the other comes once the server answers", async () => {
  mock.timers.enable({ apis: ["setTimeout"] });
  const [phone, desktop] = [code("phone"), code("desktop")];
  const view = await open(phone, desktop);
  up = false;
  await act(async () => globalThis.__turn(false));
  await settle();
  assert.equal(view.container.textContent, "phone page");
  assert.equal(desktop.wasRead(), false, "a read that fails would never be made again");
  up = true;
  await act(async () => mock.timers.tick(2_000));
  await settle();
  assert.equal(view.container.textContent, "desktop page");
  await view.unmount();
  mock.timers.reset();
});

test("turned back before the server answers, nothing more is asked", async () => {
  mock.timers.enable({ apis: ["setTimeout"] });
  const [phone, desktop] = [code("phone"), code("desktop")];
  const view = await open(phone, desktop);
  up = false;
  await act(async () => globalThis.__turn(false));
  await settle();
  await act(async () => globalThis.__turn(true));
  const before = asked.length;
  await act(async () => mock.timers.tick(10_000));
  await settle();
  assert.deepEqual([view.container.textContent, asked.length, desktop.wasRead()], ["phone page", before, false]);
  await view.unmount();
  mock.timers.reset();
});

test("code that is gone leaves the window; with no window yet the page says so", async () => {
  const gone = () => Promise.reject(new Error("gone"));
  const view = await open(code("phone"), gone);
  await act(async () => globalThis.__turn(false));
  await settle();
  assert.equal(view.container.textContent, "phone page");
  await view.unmount();
  const quiet = mock.method(console, "error", () => {});
  const first = await open(code("phone"), gone);
  assert.equal(first.container.textContent, "gone");
  quiet.mock.restore();
  await first.unmount();
});
