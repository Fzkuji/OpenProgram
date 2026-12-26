import assert from "node:assert/strict";
import test from "node:test";

import { installLoader, STUBS } from "../../_support/load.mjs";

installLoader({ stubs: { "@/lib/i18n": STUBS.i18n } });
const { inspectSvgFidelity } = await import("../../../lib/documents/svg-editor.ts");

test("inspectSvgFidelity reads viewBox, dimensions, and complex SVG tags", () => {
  const clean = '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="450" viewBox="0 0 800 450"><rect width="100" height="50"/></svg>';
  const cleanReport = inspectSvgFidelity(clean);
  assert.equal(cleanReport.width, 800);
  assert.equal(cleanReport.height, 450);
  assert.deepEqual(cleanReport.warnings, []);

  const complex = '<svg viewBox="-10 5 320 200"><style>.a{fill:red}</style><filter id="f"/><script>alert(1)</script><animate attributeName="x"/></svg>';
  const complexReport = inspectSvgFidelity(complex);
  assert.equal(complexReport.minX, -10);
  assert.equal(complexReport.minY, 5);
  assert.equal(complexReport.width, 320);
  assert.equal(complexReport.height, 200);
  assert.deepEqual(complexReport.warnings.sort(), ["animate", "filter", "script", "style"]);
});
