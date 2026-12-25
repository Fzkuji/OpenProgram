// Settings -> Devices with a list of my devices: which heading each line
// stands under, one question at a time above it, one dialog to remove a
// device, what a code gives, and what a paired browser may not decide.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";
import { UI_STUBS, fakeFetch, settle } from "../../_support/provider-fixtures.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "export default () => null;",
    "next/navigation": "export const useRouter = () => ({ push() {} }); export const useSearchParams = () => new URLSearchParams(); export const usePathname = () => '/settings/machines';",
    "@tanstack/react-query": "export * from '@tanstack/query-core'; export const queryOptions = (x) => x; export const useQueryClient = () => ({ invalidateQueries() {} }); export const useQuery = () => ({ data: null, isLoading: false, isFetching: false, isError: false, refetch: async () => {} });",
  },
  replace: {
    ...UI_STUBS,
    "/components/ui/qr-code.tsx": "export const QrCode = () => null;",
    "/components/ui/copy-button.tsx": "export const CopyButton = () => null;",
    "/components/ui/disclosure-motion.tsx": "export const MotionDrawer = ({ open, children }) => open ? children : null; export const MorphLabel = ({ children }) => children;",
    "/lib/net/fetch-client.ts": `export class HttpError extends Error {}
    export const jsonFetch = async (url, init) => {
      const r = await globalThis.fetch(url, init);
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    };`,
    "/lib/net/ws/ws-request.ts": `export const wsRequest = async (action, payload) => {
      (globalThis.wsCalls ??= []).push([action, payload]);
      return globalThis.wsAnswers?.[action] ?? null;
    }; export const wsFire = () => true; export const wsListen = () => () => {};`,
    "/lib/net/auth/owner-auth-bootstrap.ts": "export const adoptRenewedToken = (answer) => { if (answer?.token) (globalThis.adopted ??= []).push(answer.token); };",
    "/lib/tabs/navigation/open-session.ts": "export const openNewChat = () => 'draft';",
    "/lib/session-store/index.ts": "export const useSessionStore = () => null; useSessionStore.getState = () => ({});",
  },
});
installDom();

const { act, createElement: h } = await import("react");
const { MachinesSettings } = await import("../../../components/settings/machines-settings.tsx");
const { daysLeft } = await import("../../../components/settings/devices/access-section.tsx");
const { useMachines } = await import("../../../lib/machines/store.ts");
const { dispatchOpened } = await import("../../../lib/net/ws/change-bus.ts");
const { onMyDevices, useMyDevices } = await import("../../../lib/my-devices/store.ts");

const computer = (id, name, more = {}) => ({
  id, name, enabled: true, status: { state: "connected" },
  connection: { kind: "openprogram", label: "OpenProgram", known: true, where: `http://${id}:18100` }, ...more,
});
const local = { id: "local", name: "This computer", enabled: true, connection: { kind: "local", known: true, where: "" } };
const box = { id: "box", name: "Box", enabled: true, connection: { kind: "ssh", label: "SSH", known: true, where: "me@box" } };
const row = (id, label, more = {}) => ({ id, label, created_at: 1, last_used_at: 5, ...more });
const MAC = { key: "mac", name: "Mac", kind: "computer", here: true, in: true };
const OMEN = { key: "omen", name: "Omen", kind: "computer", in: true, machine_id: "omen", row_ids: ["1"], added: { by: "mac", on: "mac", at: 1 } };
const PHONE = { key: "phone", name: "iPhone", kind: "phone", in: true, row_ids: ["2"], added: { by: "mac", on: "mac", at: 1 } };
const PAD = { key: "pad", name: "iPad", kind: "phone", in: true, row_ids: [], added: { by: "phone", on: "omen", at: 1 } };
const view = (more = {}) => ({ devices: [MAC, OMEN, PHONE, PAD], questions: [], news: [], removed_by: "", ...more });
const ROWS = [row("1", "OpenProgram on Omen", { kind: "computer", member: "a".repeat(32) }), row("2", "OpenProgram app on iPhone", { kind: "phone", member: "b".repeat(32) })];

let page;
let calls;
afterEach(async () => {
  await page?.unmount();
  page = null;
  useMyDevices.setState({ devices: [], questions: [], news: [], removed_by: "", loaded: false });
  for (const key of ["wsCalls", "wsAnswers", "confirmRequests", "confirmAnswer", "toasts", "adopted"]) delete globalThis[key];
});

async function open(shown, { machines = [local, computer("omen", "Omen", { host_id: "a".repeat(32) })], rows = ROWS, current = null, ways = {} } = {}) {
  calls = fakeFetch({
    "GET /api/auth/devices": { devices: rows, current },
    "GET /api/auth/remote-access": { lan: { on: true, address: "http://192.168.0.2:18100" }, ...ways },
    "PUT /api/auth/remote-access": (body) => ({ lan: { on: true, address: "" }, ...ways, ...body }),
    "POST /api/auth/pairings": { code: "x", expires_at: Date.now() / 1000 + 600, origins: ["http://a"], links: { "http://a": "http://a/#pair=x" } },
    ...Object.fromEntries(rows.map(({ id }) => [`DELETE /api/auth/devices/${id}`, {}])),
  });
  globalThis.wsAnswers = { list_machines: { items: machines, kinds: [] }, my_devices_view: shown, my_devices_edit: shown };
  useMachines.getState().setSnapshot({ items: machines, kinds: [] });
  page = await render(h(MachinesSettings));
  await act(async () => dispatchOpened());
  await settle(page);
}

const click = async (node) => { await act(async () => { node.click(); }); await settle(page); };
const button = (name, which = 0) => [...page.container.querySelectorAll("button")].filter((node) => node.textContent.includes(name))[which];
const heading = (title) => [...page.container.querySelectorAll("section")].find((node) => node.querySelector("h3")?.textContent === title);
const lines = (title) => [...(heading(title)?.querySelectorAll("[data-machine], [data-paired-device], [data-my-device]") ?? [])]
  .map((node) => node.dataset.machine ?? node.dataset.pairedDevice ?? node.dataset.myDevice);
const items = (node) => [...node.querySelectorAll('[role="menuitem"]')];
const edits = () => globalThis.wsCalls.filter(([action]) => action === "my_devices_edit").map(([, payload]) => payload);
const set = async (input, value) => act(async () => {
  input[Object.keys(input).find((key) => key.startsWith("__reactProps"))].onChange({ target: { value } });
});

test("each device stands once, under my devices, this computer only, the development version or the browsers", async () => {
  await open(view(), {
    machines: [local, computer("omen", "Omen"), computer("old", "Old"), computer("omen-dev", "Omen (Dev)", { host_profile: "dev" }), box],
    rows: [...ROWS, row("3", "Guest", { kind: "phone", mine: false }), row("4", "Chrome on Mac", { kind: "browser" })],
  });
  assert.deepEqual(lines("My devices"), ["local", "omen", "2", "iPad"]);
  assert.deepEqual(lines("Only this computer"), ["old", "box", "3"]);
  assert.deepEqual(lines("Development version"), ["omen-dev"]);
  assert.deepEqual(lines("Browsers"), ["4"]);
  assert.match(page.container.querySelector('[data-machine="old"]').textContent, /Update OpenProgram on Old/);
  for (const other of ['[data-machine="omen-dev"]', '[data-machine="box"]', '[data-paired-device="3"]']) {
    assert.doesNotMatch(page.container.querySelector(other).textContent, /Update OpenProgram/);
  }
});

test("without a list everything stands under one heading, as before", async () => {
  await open({ status: "error" }, { machines: [local, computer("omen", "Omen"), computer("omen-dev", "Omen (Dev)", { host_profile: "dev" }), box] });
  assert.deepEqual(lines("Connected devices"), ["local", "omen", "omen-dev", "box", "1", "2"]);
  assert.equal(heading("Only this computer"), undefined);
  assert.doesNotMatch(page.container.textContent, /Start again|Update OpenProgram/);
});

test("a device is removed everywhere with one question, and what it had added with it when it was lost", async () => {
  await open(view(), { rows: [...ROWS, row("5", "iPhone", { kind: "phone", member: "b".repeat(32) })] });
  await click(items(page.container.querySelector('[data-paired-device="2"]')).at(-1));
  const dialog = page.container.querySelector('[role="alertdialog"]');
  assert.match(dialog.textContent, /Remove iPhone from all your devices\?/);
  assert.doesNotMatch(dialog.textContent, /iPad/);
  await click(dialog.querySelector('[role="checkbox"]'));
  assert.match(dialog.textContent, /iPad, added on Omen/);
  const [, pad] = dialog.querySelectorAll('[role="checkbox"]');
  assert.equal(pad.getAttribute("aria-checked"), "false");
  await click(pad);
  await click(dialog.querySelector("[data-confirm]"));
  assert.deepEqual(edits(), [{ do: "remove", key: "phone", lost: true }, { do: "remove", key: "pad", lost: true }]);
  // Row 2 is the Worker's to end; row 5 only says it is that iPhone.
  assert.deepEqual(calls.filter(([method]) => method === "DELETE").map(([, url]) => url), ["/api/auth/devices/5"]);
  assert.equal(globalThis.confirmRequests, undefined);
  assert.equal(page.container.querySelector('[role="alertdialog"]'), null);
});

test("a computer in the list is removed the same way, never as a machine alone", async () => {
  await open(view());
  const omen = page.container.querySelector('[data-machine="omen"]');
  assert.equal(items(omen).some((item) => /Stop it opening/.test(item.textContent)), false);
  await click(items(omen).at(-1));
  await click(page.container.querySelector("[data-confirm]"));
  assert.deepEqual(edits(), [{ do: "remove", key: "omen" }]);
  assert.equal(globalThis.wsCalls.some(([action]) => action === "delete_machine"), false);
});

test("a refused change says why and ends nothing else", async () => {
  await open(view());
  globalThis.wsAnswers.my_devices_edit = { status: "error", error_code: "list_full", error: "list_full" };
  await click(items(page.container.querySelector('[data-paired-device="2"]')).at(-1));
  await click(page.container.querySelector("[data-confirm]"));
  assert.match(globalThis.toasts[0], /The list of your devices is full/);
  assert.deepEqual(calls.filter(([method]) => method === "DELETE"), []);
});

test("one question at a time; an answer names it", async () => {
  await open(view({ questions: [
    { t: "add", of: "q1", id: "pad", on: "omen", by: "gone" },
    { t: "connect", of: "q2", id: "omen", names: ["Mac", "iPhone", "Omen", "iPad"] },
  ], devices: [MAC, OMEN, PAD, { ...PHONE, key: "gone", in: false, row_ids: [] }] }));
  assert.equal(page.container.querySelectorAll('[role="status"]').length, 1);
  assert.match(page.container.textContent, /iPhone, which you removed, had added iPad on Omen\. Is iPad yours\?/);
  globalThis.wsAnswers.my_devices_edit = view({ questions: [{ t: "connect", of: "q2", id: "omen", names: ["Mac", "iPhone", "Omen", "iPad"] }] });
  await click(button("Not mine"));
  await click(button("Connect all: Mac, iPhone, Omen, iPad"));
  assert.deepEqual(edits(), [{ do: "no", of: "q1" }, { do: "connect_all", of: "q2" }]);
});

test("of the devices paired before, the ticked ones are added and the others not asked about again", async () => {
  const devices = [
    { key: "omen", name: "Omen", kind: "computer", ticked: true }, { key: "phone", name: "iPhone", kind: "phone", ticked: true },
    { key: "pad", name: "iPad", kind: "phone" },
  ];
  await open(view({ devices: [MAC], questions: [{ t: "mine", of: "mine", devices }] }));
  const boxes = [...page.container.querySelectorAll('[role="checkbox"]')];
  assert.deepEqual(boxes.map((node) => node.getAttribute("aria-checked")), ["true", "true", "false"]);
  await click(boxes[1]);
  await click(button("Done"));
  assert.deepEqual(edits(), [{ do: "yes", of: "mine", keys: ["omen"] }]);
});

test("news, a removal not heard of yet, and this computer removed", async () => {
  await open(view({
    news: [{ t: "added", of: "n1", id: "pad", on: "omen", by: "omen" }],
    devices: [MAC, OMEN, PAD, { ...PHONE, in: false, row_ids: [], unaware: ["Omen"] }],
  }), { rows: [] });
  assert.match(page.container.textContent, /iPad was added on Omen\./);
  assert.match(page.container.textContent, /iPhone is removed\. Omen has not confirmed it yet\./);
  await click(button("OK", 1));
  assert.deepEqual(edits(), [{ do: "yes", of: "phone" }]);
  await click(button("Not yours? Remove"));
  assert.deepEqual(edits().at(-1), { do: "no", of: "n1" });

  await act(async () => onMyDevices(view({ removed_by: "omen", questions: [{ t: "moved", of: "q", name: "Mac" }] })));
  assert.match(page.container.textContent, /Omen removed this computer from your devices/);
  assert.doesNotMatch(page.container.textContent, /Is this still Mac/);
  await click(button("That was not me"));
  assert.deepEqual(edits().at(-1), { do: "start_again" });
});

test("a paired browser reads the list and decides nothing in it", async () => {
  await open(view({ news: [{ t: "added", of: "n2", id: "pad", on: "omen", by: "omen" }] }), {
    rows: [...ROWS, row("4", "Chrome on Mac", { kind: "browser" })], current: "4",
  });
  assert.match(page.container.textContent, /iPad was added on Omen.*To answer, use OpenProgram at a computer/);
  assert.equal(button("Not yours? Remove"), undefined);
  assert.equal(heading("My devices").textContent.includes("Remove"), false);
  await click(button("Add device"));
  await click(button("Phone or tablet"));
  assert.match(page.container.textContent, /Afterwards you are asked at a computer/);
  assert.deepEqual(calls.find(([method]) => method === "POST")[2], {});
});

test("a code gives all my devices, or this computer only", async () => {
  await open(view());
  await click(button("Add device"));
  await click(button("Phone or tablet"));
  assert.match(page.container.textContent, /full access to all your devices: Mac, Omen, iPhone, iPad\./);
  await click(button("Connect only this computer"));
  assert.match(page.container.textContent, /Only for someone you trust completely/);
  assert.deepEqual(calls.filter(([method]) => method === "POST").map(([, , body]) => body), [{ mine: true }, { mine: false }]);
});

test("a link of another computer gives as much, and that is said before it is used", async () => {
  await open(view());
  globalThis.wsAnswers.connect_openprogram = { ok: true, id: "new", token: "t" };
  const paste = async (choose) => {
    await click(button("Add device"));
    await click(button("Another computer with OpenProgram"));
    assert.match(page.container.textContent, /full access to all your devices: Mac, Omen, iPhone, iPad\./);
    if (choose) await click(button("Connect only this computer"));
    await set(page.container.querySelector('input[placeholder*="#pair="]'), "http://b:1/#pair=x");
    const form = page.container.querySelector("form");
    await act(async () => form[Object.keys(form).find((key) => key.startsWith("__reactProps"))].onSubmit({ preventDefault() {} }));
    await settle(page);
  };
  await paste(false);
  await paste(true);
  assert.deepEqual(globalThis.wsCalls.filter(([action]) => action === "connect_openprogram").map(([, sent]) => sent),
    [{ link: "http://b:1/#pair=x" }, { link: "http://b:1/#pair=x", mine: false }]);
  assert.deepEqual(globalThis.adopted, ["t", "t"]);
});

test("a computer that was here before is replaced, or both stay", async () => {
  const questions = [{ t: "again", of: "omen", id: "new", name: "Omen" }];
  await open(view({ questions }));
  assert.match(page.container.textContent, /Omen was here before\. Replace the old entry\?.*two user accounts on one computer, keep both/);
  await click(button("Keep both"));
  await act(async () => onMyDevices(view({ questions })));
  await click(button("Replace"));
  assert.deepEqual(edits(), [{ do: "no", of: "omen" }, { do: "yes", of: "omen" }]);
});

test("what is still to be said on the other computer is told until it is said", async () => {
  const outside = { ...OMEN, in: false, added: null };
  await open(view({ devices: [MAC, { ...outside, waits: true }] }));
  assert.match(page.container.textContent, /Now say yes on Omen too, then they belong together\./);
  await act(async () => onMyDevices(view({ devices: [MAC, outside] })));
  assert.doesNotMatch(page.container.textContent, /Now say yes/);
});

test("why a computer cannot be opened, and who can be added", async () => {
  const [far, near, gone, dev] = [
    { ...OMEN, reach: "none", ways: [{ way: "anywhere", url: "https://omen.ts.net" }] },
    { ...OMEN, key: "mini", name: "Mini", machine_id: "mini", row_ids: [], reach: "none", ways: [{ way: "lan", url: "http://10.0.0.2:18100" }] },
    { ...OMEN, key: "book", name: "Book", machine_id: "book", row_ids: [], reach: "started_again" },
    { ...OMEN, key: "dev", name: "Omen (Dev)", in: false, machine_id: "omen-dev", row_ids: [] },
  ];
  await open(view({ devices: [MAC, far, near, gone, dev, { ...dev, key: "old", name: "Old", machine_id: "old" }] }), {
    machines: [local, ...["omen", "mini", "book", "old"].map((id) => computer(id, id === "omen" ? "Omen" : id === "mini" ? "Mini" : id === "book" ? "Book" : "Old")),
      computer("omen-dev", "Omen (Dev)", { host_profile: "dev" })],
  });
  const line = (id) => page.container.querySelector(`[data-machine="${id}"]`);
  assert.match(line("omen").textContent, /Omen is off or cannot be reached now\./);
  assert.match(line("mini").textContent, /Turn on Anywhere on Mini\./);
  assert.match(line("book").textContent, /Book has left your devices\. Pair it again or remove it\./);
  const adds = (id) => items(line(id)).some((item) => /Add to my devices/.test(item.textContent));
  assert.deepEqual([adds("old"), adds("omen-dev")], [true, false]);
});

test("a page signs in anew when this computer has left its list", async () => {
  await open(view());
  globalThis.wsAnswers.my_devices_edit = view({ token: "new" });
  await click(items(heading("My devices")).find((item) => /Start again/.test(item.textContent)));
  assert.deepEqual(globalThis.adopted, ["new"]);
});

test("starting again names who must be paired again", async () => {
  await open(view());
  await click(items(heading("My devices")).find((item) => /Start again/.test(item.textContent)));
  assert.match(globalThis.confirmRequests[0].description, /^Omen, iPhone, iPad can no longer open it/);
  assert.deepEqual(edits(), [{ do: "start_again" }]);
  await act(async () => onMyDevices(view({ devices: [MAC, { ...PAD, in: false, again: true }] })));
  assert.match(page.container.textContent, /To pair again: iPad\./);
});

test("an own address must be https and joins the others", async () => {
  await open(view(), { ways: { own: ["https://old.example"] } });
  await click(button("Add address"));
  const input = page.container.querySelector('input[aria-label="Own address"]');
  const submit = () => act(async () => {
    const form = page.container.querySelector("form");
    await form[Object.keys(form).find((key) => key.startsWith("__reactProps"))].onSubmit({ preventDefault() {} });
  });
  await set(input, "http://mac.example");
  await submit();
  assert.match(page.container.textContent, /must begin with https/);
  await set(input, "https://mac.example/some/page");
  await submit();
  assert.deepEqual(calls.filter(([method]) => method === "PUT").map(([, , body]) => body), [{ own: ["https://old.example", "https://mac.example"] }]);
});

test("the last two weeks of the Tailscale sign-in are said", async () => {
  const now = 1_000_000_000_000;
  const at = (days) => String(now / 1000 + days * 86_400);
  assert.deepEqual([at(15), at(11.5), at(0.2), at(-1), null].map((expires) => daysLeft(expires, now)), [null, 12, 1, 0, null]);
  const anywhere = { on: true, state: "running", address: "https://mac.ts.net", login_url: "https://login.tailscale.com/a/x", expires: Date.now() / 1000 + 11.5 * 86_400 };
  await open(view(), { ways: { anywhere } });
  assert.match(page.container.textContent, /Anywhere stops in 12 days\. Sign in again\./);
  assert.ok(button("Sign in"));
});

test("a window asks for the list on each connection and tells a piece of news once", async () => {
  const page = globalThis.location;
  Object.defineProperty(globalThis, "location", { value: { pathname: "/chat" }, configurable: true, writable: true });
  try {
    globalThis.wsAnswers = { my_devices_view: view({ news: [{ t: "added", of: "n3", id: "pad", on: "omen", by: "omen" }] }) };
    for (let opened = 0; opened < 2; opened += 1) await act(async () => dispatchOpened());
    assert.deepEqual(globalThis.wsCalls.map(([action]) => action), ["my_devices_view", "my_devices_view"]);
    assert.deepEqual(globalThis.toasts, ["iPad was added on Omen."]);
  } finally {
    Object.defineProperty(globalThis, "location", { value: page, configurable: true, writable: true });
  }
});
