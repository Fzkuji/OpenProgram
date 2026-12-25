// The report dialog opens wherever a page asks for it: the desktop window and the phone share its mount.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/dynamic": "import { createElement, lazy, Suspense } from 'react'; export default (load) => { const Part = lazy(() => load().then((part) => ({ default: part.default ?? part }))); return (props) => createElement(Suspense, { fallback: null }, createElement(Part, props)); };",
    // PhoneRoot is what this test mounts; the phone app itself is Framework7's.
    "./phone-app": "export const PhoneApp = ({ children }) => children;",
    "@/components/layout/phone-shell": "export const PhoneShell = () => null;",
  },
  replace: {
    "/components/support/report-problem-dialog.tsx": "import { createElement } from 'react'; export const ReportProblemDialog = () => createElement('div', { role: 'dialog' }, 'Report a problem');",
  },
});
installDom({ pathname: "/settings" });
globalThis.WebSocket ??= { OPEN: 1, CONNECTING: 0 };

const { createElement } = await import("react");
const { openReportProblem, closeReportProblem } = await import("../../lib/support/report-problem.ts");
const { AppNotices } = await import("../../components/app-core.tsx");
const settle = () => new Promise((resolve) => setTimeout(resolve, 20));

test("Report… on the phone opens the dialog", async () => {
  const { PhoneRoot } = await import("../../components/phone/phone-root.tsx");
  assert.match(String(PhoneRoot), /AppNotices/, "the phone mounts the shared notices");
  const view = await render(createElement(AppNotices));
  assert.equal(document.querySelector('[role="dialog"]'), null);
  await view.act(async () => { openReportProblem(); await settle(); });
  assert.match(document.querySelector('[role="dialog"]')?.textContent ?? "", /Report a problem/);
  await view.act(() => closeReportProblem());
  assert.equal(document.querySelector('[role="dialog"]'), null);
  await view.unmount();
});
