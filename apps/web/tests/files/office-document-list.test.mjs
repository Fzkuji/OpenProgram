import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({ stubs: {
  "@/lib/i18n": STUBS.i18n,
  "@/lib/net/ws/ws-request": "export const wsRequest = async (_action, payload) => globalThis.__reply(payload);",
  "@/lib/files/files-shared": "export const useCurrentProject = () => globalThis.__project;",
  "@/lib/net/application-list": "const list = { builtin: [] }; export const useApplicationList = () => list;",
  "@/lib/tabs/center-tabs-store": "export const useCenterTabs = {};",
} });
installDom();
const { createElement } = await import("react");
const { listOfficeDocuments } = await import("../../lib/office/office-documents.ts");
const { OfficeWindow } = await import("../../components/applications/windows/office-window.tsx");
const row = (path) => ({ name: path.split("/").pop(), path, type: "file", mtime: 1 });

test("the documents of a project are one search, and one that failed is not a project without documents", async () => {
  const asked = [];
  globalThis.__reply = (payload) => { asked.push(payload); return { results: [row("x/a.docx")], total: 1 }; };
  assert.deepEqual(await listOfficeDocuments("p"), { paths: ["x/a.docx"], total: 1, problem: null });
  assert.equal(asked.length, 1, "each search reads the whole project");
  assert.deepEqual([asked[0].mode, asked[0].sort, asked[0].query.split(" ").length], ["suffix", "recent", 9]);
  globalThis.__reply = () => ({ results: [], error_code: "UNREACHABLE", error: "box is off" });
  assert.deepEqual(await listOfficeDocuments("p"), { paths: [], total: 0, problem: { code: "UNREACHABLE", detail: "box is off" } });
  globalThis.__reply = () => { throw new Error("closed"); };
  assert.equal((await listOfficeDocuments("p")).problem.code, "NO_REPLY");
});

test("the window says when its list is not all documents", async () => {
  const shown = async () => {
    const view = await render(createElement(OfficeWindow));
    await view.act(async () => {});
    const said = view.container.textContent;
    await view.unmount();
    return said;
  };
  globalThis.__project = { id: "big", name: "big", path: "/big" };
  globalThis.__reply = () => ({ results: [row("a.docx"), row("b.xlsx")], total: 240 });
  assert.match(await shown(), /The 2 last changed of 240 documents/);
  globalThis.__reply = () => ({ results: [], error_code: "UNREACHABLE", error: "box is off" });
  assert.match(await shown(), /Other documents may be missing.*cannot be reached.*a\.docx/, "the list read before stays, with the reason");
  globalThis.__project = { id: "small", name: "small", path: "/small" };
  globalThis.__reply = () => ({ results: [row("a.docx")], total: 1 });
  assert.doesNotMatch(await shown(), /last changed|may be missing/);
});
