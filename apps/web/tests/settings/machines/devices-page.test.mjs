// Settings -> Devices: one device is one line. A computer paired both ways, a
// device holding several credentials, browsers under their own heading, and
// what the page asks when an entry is removed or replaced.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";
import { UI_STUBS, fakeFetch, settle } from "../../_support/provider-fixtures.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": [
      "const byLocale = {",
      "  en: { t: (key) => key, text: (en) => en, locale: 'en' },",
      "  zh: { t: (key) => key, text: (_en, zh) => zh, locale: 'zh' },",
      "};",
      "export const useTranslation = () => byLocale[globalThis.__testLocale ?? 'en'] ?? byLocale.en;",
      "export const translateText = (en, zh) => (globalThis.__testLocale === 'zh' ? zh : en);",
      "export const getLocale = () => globalThis.__testLocale ?? 'en';",
    ].join("\n"),
    "next/link": "export default () => null;",
    "next/navigation": "export const useRouter = () => ({ push() {} }); export const useSearchParams = () => new URLSearchParams(); export const usePathname = () => '/settings/machines';",
    "@tanstack/react-query": "export * from '@tanstack/query-core'; export const queryOptions = (x) => x; export const useQueryClient = () => ({ invalidateQueries() {} }); export const useQuery = () => ({ data: null, isLoading: false, isFetching: false, isError: false, refetch: async () => {} });",
  },
  replace: {
    ...UI_STUBS,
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
    "/lib/tabs/navigation/open-session.ts": "export const openNewChat = () => 'draft';",
    "/lib/session-store/index.ts": "export const useSessionStore = () => null; useSessionStore.getState = () => ({});",
  },
});
installDom();

const { act, createElement: h } = await import("react");
const { MachinesSettings } = await import("../../../components/settings/machines-settings.tsx");
const { AddDeviceDialog } = await import("../../../components/settings/devices/add-device-dialog.tsx");
const { pairedLines } = await import("../../../components/settings/devices/paired-lines.ts");
const { useMachines } = await import("../../../lib/machines/store.ts");
const { dispatchOpened } = await import("../../../lib/net/ws/change-bus.ts");
const { getRecentsView, setRecentsView } = await import("../../../lib/prefs/recents-view.ts");

const OMEN = "a".repeat(32);
const PHONE = "b".repeat(32);
const local = { id: "local", name: "This computer", enabled: true, connection: { kind: "local", known: true, where: "" } };
const omen = {
  id: "omen", name: "Omen", enabled: true, host_id: OMEN, status: { state: "connected" },
  connection: { kind: "openprogram", label: "OpenProgram", known: true, where: "http://192.168.0.105:18100" },
};
const row = (id, label, last_used_at, more = {}) => ({ id, label, created_at: 1, last_used_at, ...more });

const texts = (nodes) => [...nodes].map((node) => node.textContent);
const items = (line) => [...line.querySelectorAll('[role="menuitem"]')];
const click = async (view, node) => { await act(async () => { node.click(); }); await settle(view); };

let view;
afterEach(async () => {
  await view?.unmount();
  view = null;
  for (const key of ["wsCalls", "wsAnswers", "confirmRequests", "confirmAnswer", "toasts", "__testLocale"]) delete globalThis[key];
});

/** The page over these devices; a removed one is gone from the next listing. */
async function open(machines, devices, current = null) {
  let left = devices;
  const routes = {
    "GET /api/auth/devices": () => ({ devices: left, current }),
    "GET /api/auth/remote-access": { lan: { on: false, address: "" } },
  };
  for (const { id } of devices) {
    routes[`DELETE /api/auth/devices/${id}`] = () => { left = left.filter((device) => device.id !== id); return {}; };
    routes[`PATCH /api/auth/devices/${id}`] = {};
  }
  const calls = fakeFetch(routes);
  globalThis.wsAnswers = { list_machines: { items: machines, kinds: [] }, my_devices_view: { status: "error" }, ...globalThis.wsAnswers };
  useMachines.getState().setSnapshot({ items: machines, kinds: [] });
  view = await render(h(MachinesSettings));
  await act(async () => dispatchOpened());
  await settle(view);
  return calls;
}
const changes = (calls) => calls.filter(([method]) => method !== "GET").map(([method, url]) => `${method} ${url.split("/").pop()}`);

test("only a permanent id joins two credentials, never an equal name", () => {
  const lines = pairedLines([
    row("1", "iPhone", 5, { kind: "phone", member: PHONE }),
    row("2", "iPhone", 9, { kind: "phone", member: PHONE }),
    row("3", "iPhone", 7),
    row("4", "iPhone", 8),
    row("5", "Mac", 3, { kind: "computer", member: "c".repeat(32) }),
    row("6", "Mac (Dev)", 2, { kind: "computer", member: "c".repeat(32), profile: "dev" }),
  ], [local, omen]);
  assert.deepEqual(lines.devices.map((line) => line.map((device) => device.id)), [["2", "1"], ["3"], ["4"], ["5"], ["6"]]);
  assert.equal(lines.machines.size, 0);
  // Two versions on one computer, also with one id: each machine stands for its own.
  const both = pairedLines([
    row("1", "Omen", 1, { kind: "computer", member: OMEN, profile: "" }),
    row("2", "Omen (Dev)", 2, { kind: "computer", member: OMEN, profile: "dev" }),
  ], [omen, { ...omen, id: "omen-dev", host_profile: "dev" }]);
  assert.deepEqual([...both.machines].map(([id, [device]]) => [id, device.id]), [["omen", "1"], ["omen-dev", "2"]]);
  assert.deepEqual(lines.browsers, []);
});

test("a computer paired both ways is one line, and removing it ends both ways", async () => {
  globalThis.wsAnswers = { delete_machine: { ok: true, id: "omen", note: "still_listed" } };
  const calls = await open([local, omen], [
    row("1", "OpenProgram on Omen", 5, { kind: "computer", member: OMEN }),
    row("2", "OpenProgram on Omen", 6, { kind: "computer", member: OMEN }),
  ]);
  assert.equal(view.container.querySelectorAll("[data-paired-device]").length, 0);
  const line = view.container.querySelector('[data-machine="omen"]');
  assert.match(line.textContent, /opens this computer too/);

  await click(view, items(line).at(-1));
  assert.match(globalThis.confirmRequests[0].description, /or its models, and it can no longer open this computer/);
  assert.deepEqual(globalThis.wsCalls.at(-1), ["delete_machine", { id: "omen" }]);
  assert.deepEqual(changes(calls), ["DELETE 2", "DELETE 1"]);
  assert.deepEqual(globalThis.toasts, ["Could not check whether Omen still lists this computer."]);
});

test("a computer that could not be removed keeps its way in", async () => {
  globalThis.wsAnswers = { delete_machine: { ok: false, error: "in use" } };
  const calls = await open([local, omen], [row("1", "OpenProgram on Omen", 5, { kind: "computer", member: OMEN })]);
  const line = view.container.querySelector('[data-machine="omen"]');
  await click(view, items(line).at(-1));
  assert.match(line.textContent, /in use/);
  assert.deepEqual(changes(calls), []);
});

test("a computer can be stopped from opening this one and stays usable here", async () => {
  const calls = await open([local, omen], [row("1", "OpenProgram on Omen", 5, { kind: "computer", member: OMEN })]);
  const line = view.container.querySelector('[data-machine="omen"]');
  await click(view, items(line).find((item) => /Stop it opening/.test(item.textContent)));
  assert.deepEqual(changes(calls), ["DELETE 1"]);
  assert.equal(globalThis.wsCalls.some(([action]) => action === "delete_machine"), false);
  assert.doesNotMatch(view.container.querySelector('[data-machine="omen"]').textContent, /opens this computer too/);
});

test("a computer whose data was copied is told to pair again", async () => {
  await open([local, { ...omen, copy_of: "Mac" }], []);
  assert.match(view.container.querySelector('[data-machine="omen"]').textContent, /This computer is a copy of Mac\. Pair it with Omen again\./);
});

test("browsers stand under their own heading, equal names as one line that is removed whole, this one last", async () => {
  const calls = await open([local], [
    row("1", "Safari on iPhone", 9, { kind: "browser" }),
    row("2", "Safari on iPhone", 5, { kind: "browser" }),
    row("3", "Chrome on Mac", 4, { kind: "browser" }),
    row("4", "iPhone", 3, { kind: "phone", member: PHONE }),
  ], "1");
  const section = [...view.container.querySelectorAll("section")].find((node) => node.querySelector("h3")?.textContent === "Browsers");
  const lines = [...section.querySelectorAll("[data-paired-device]")];
  assert.equal(lines.length, 2);
  assert.match(lines[0].textContent, /This device.*2 with this name/);
  assert.deepEqual(texts(items(lines[0])), ["Remove all but this one", "Remove all"]);
  assert.deepEqual(texts(items(lines[1])), ["Rename", "Revoke"]);
  assert.equal(view.container.querySelectorAll("[data-paired-device]").length, 3);

  await click(view, items(lines[0])[1]);
  assert.match(globalThis.confirmRequests[0].description, /browser you are using/);
  assert.deepEqual(changes(calls), ["DELETE 2", "DELETE 1"]);
});

test("the other browsers of a name are removed and the one in use stays", async () => {
  const calls = await open([local], [
    row("1", "Safari on iPhone", 9, { kind: "browser" }),
    row("2", "Safari on iPhone", 5, { kind: "browser" }),
    row("3", "Safari on iPhone", 4, { kind: "browser" }),
  ], "2");
  await click(view, items(view.container.querySelector("[data-paired-device]"))[0]);
  assert.match(globalThis.confirmRequests[0].title, /other 2/);
  assert.deepEqual(changes(calls), ["DELETE 1", "DELETE 3"]);
  assert.match(view.container.querySelector('[data-paired-device="2"]').textContent, /This device/);
});

test("what was kept under an earlier id of a merged computer goes on under its present one", async () => {
  setRecentsView({
    pinnedMachines: ["192-2", "192"], pinnedProjects: ["@192-2/x", "own"], projectOrder: ["@192-2/x", "@192-3/x"],
    projectSections: { "@192-2/x": "Work" }, project: "@192-2/x",
  });
  useMachines.getState().setSnapshot({ items: [local, { ...omen, id: "192", also: ["192-2"] }], kinds: [] });
  const { pinnedMachines, pinnedProjects, projectOrder, projectSections, project } = getRecentsView();
  assert.deepEqual({ pinnedMachines, pinnedProjects, projectOrder, projectSections, project }, {
    pinnedMachines: ["192"], pinnedProjects: ["@192/x", "own"], projectOrder: ["@192/x", "@192-3/x"],
    projectSections: { "@192/x": "Work" }, project: "@192/x",
  });
});

test("with no browser paired there is no Browsers heading", async () => {
  await open([local], [row("1", "iPhone", 3)]);
  assert.equal(texts(view.container.querySelectorAll("h3")).includes("Browsers"), false);
});

/** Pair with a link through the dialog; answers whether it closed. */
async function pair(result) {
  globalThis.wsAnswers = { connect_openprogram: result, merge_machines: { ok: true, id: "omen" } };
  let closed = false;
  view = await render(h(AddDeviceDialog, { ways: null, change: async () => "", onManual() {}, onClose() { closed = true; } }));
  const button = (name) => [...view.container.querySelectorAll("button")].find((node) => node.textContent.includes(name));
  await click(view, button("Another computer with OpenProgram"));
  const input = view.container.querySelector("input");
  await act(async () => {
    const props = Object.keys(input).find((key) => key.startsWith("__reactProps"));
    input[props].onChange({ target: { value: "http://192.168.1.20:18100/#pair=x" } });
  });
  const form = view.container.querySelector("form");
  await act(async () => {
    const props = Object.keys(form).find((key) => key.startsWith("__reactProps"));
    form[props].onSubmit({ preventDefault() {} });
  });
  await settle(view);
  return closed;
}

test("an entry from before the other computer lost its data is replaced only on a yes", async () => {
  const answer = { ok: true, id: "omen-2", replaces: { id: "omen", name: "Omen" } };
  assert.equal(await pair(answer), true);
  assert.match(globalThis.confirmRequests[0].title, /Omen was here before/);
  assert.deepEqual(globalThis.wsCalls.at(-1), ["merge_machines", { keep: "omen", gone: "omen-2" }]);
  await view.unmount();

  globalThis.wsCalls = [];
  globalThis.confirmAnswer = false;
  assert.equal(await pair(answer), true);
  assert.deepEqual(globalThis.wsCalls.map(([action]) => action), ["connect_openprogram"]);
});

test("pairing with a computer that says nothing of an older entry asks nothing", async () => {
  assert.equal(await pair({ ok: true, id: "omen" }), true);
  assert.equal(globalThis.confirmRequests, undefined);
});

test("AnotherComputer pairing error wraps long URL and proxy hints inside the dialog", async () => {
  const err = "Could not pair with the other computer. https://openprogram-legion.taila8b168.ts.net did not answer (ConnectError). Reaching *.ts.net may require a proxy or VPN on this network.";
  assert.equal(await pair({ ok: false, error: err }), false);
  const alert = view.container.querySelector('[role="alert"]');
  assert.ok(alert, "expected an error alert element");
  assert.equal(alert.textContent, err);
  assert.match(alert.className, /\[overflow-wrap:anywhere\]/);
});

test("unreachable remote OpenProgram renders a clamped localized diagnostic subtitle under Can't reach it", async () => {
  const unreachable = {
    id: "omen-ts",
    name: "Omen",
    enabled: true,
    host_id: OMEN,
    status: {
      state: "error",
      message: "ConnectError: [SSL: UNEXPECTED_EOF_WHILE_READING]",
      message_zh: "ConnectError：[SSL: UNEXPECTED_EOF_WHILE_READING]",
    },
    connection: { kind: "openprogram", label: "OpenProgram", known: true, where: "https://openprogram-omen.taila8b168.ts.net" },
  };
  await open([local, unreachable], []);
  const line = view.container.querySelector('[data-machine="omen-ts"]');
  assert.match(line.textContent, /Can't reach it/);
  const detail = line.querySelector("[data-machine-status-detail]");
  assert.ok(detail, "expected diagnostic subtitle under unreachable machine");
  assert.match(detail.className, /line-clamp-2/);
  assert.match(detail.className, /\[overflow-wrap:anywhere\]/);
  assert.match(detail.textContent, /UNEXPECTED_EOF_WHILE_READING/);
  assert.match(detail.textContent, /Anywhere/);
  assert.match(detail.textContent, /\*\.ts\.net/);

  // Manual Test output replaces the automatic subtitle instead of duplicating it.
  globalThis.wsAnswers.test_machine = { id: "omen-ts", ok: false, message: "manual test failure" };
  await click(view, items(line).find((item) => item.textContent.trim() === "Test"));
  assert.equal(line.querySelector("[data-machine-status-detail]"), null);
  assert.match(line.textContent, /manual test failure/);

  // Chinese locale uses message_zh and localized *.ts.net guidance.
  await view.unmount();
  view = null;
  globalThis.__testLocale = "zh";
  await open([local, unreachable], []);
  const zhLine = view.container.querySelector('[data-machine="omen-ts"]');
  const zhDetail = zhLine.querySelector("[data-machine-status-detail]");
  assert.ok(zhDetail);
  assert.match(zhDetail.textContent, /ConnectError：/);
  assert.match(zhDetail.textContent, /任何地方/);
  assert.match(zhDetail.textContent, /代理或 VPN/);
});
