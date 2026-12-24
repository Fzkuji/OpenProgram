import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader({ stubs: {
  "@/lib/net/ws/ws-request": "export const wsRequest = async (_action, payload) => globalThis.__reply(payload);",
} });
const { listOfficeDocuments } = await import("../../lib/office/office-documents.ts");

test("a project whose documents could not be searched is not one without documents", async () => {
  globalThis.__reply = () => ({ results: [{ name: "a.docx", path: "x/a.docx", type: "file", mtime: 1 }] });
  assert.deepEqual(await listOfficeDocuments("p"), { paths: ["x/a.docx"], problem: null });
  globalThis.__reply = () => ({ results: [], error_code: "UNREACHABLE", error: "box is off" });
  assert.deepEqual(await listOfficeDocuments("p"), { paths: [], problem: { code: "UNREACHABLE", detail: "box is off" } });
  globalThis.__reply = () => { throw new Error("closed"); };
  assert.equal((await listOfficeDocuments("p")).problem.code, "NO_REPLY");
});
