// An Office document's Install is the Features page's download of the Office
// row: the document shows its percentage, and a Cancel there brings the
// Install button back instead of an error.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/documents/office-editor": [
      "export const OFFICE_EDITOR_DISABLED = 'office_editor_disabled';",
      "export class IncompleteReadError extends Error {}",
      "export const officeHostAvailability = async () => globalThis.__officeHost();",
      "export const createBoundOfficeEditor = async () => { throw new Error('unexpected editor'); };",
    ].join("\n"),
  },
  replace: { "/components/ui/button.tsx": "export const buttonVariants = () => ''; export const Button = 'button';" },
});
installDom();

const { createElement: h } = await import("react");
const { OfficeSurface } = await import("../../../components/files/surfaces/office-surface.tsx");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const json = (body, status = 200) => new Response(JSON.stringify(body), { status });
const button = (view, label) => [...view.container.querySelectorAll("button")].find((b) => b.textContent === label);

function serve() {
  let finish;
  const install = new Promise((resolve) => { finish = resolve; });
  globalThis.__officeHost = () => ({ available: false, installable: true });
  globalThis.fetch = async (url, init = {}) => {
    if (url === "/api/documents/office-install" && init.method === "POST") return install;
    if (url === "/api/features") return json({ features: [{ id: "office", progress: 0.12 }] });
    throw new Error(`unexpected fetch ${url}`);
  };
  return finish;
}

afterEach(() => { document.body.innerHTML = ""; });

test("the document follows the Features page's download and offers Install again after a Cancel there", async () => {
  const finish = serve();
  const view = await render(h(OfficeSurface, {
    controller: {}, bytes: new Blob([]), path: "report.docx", readOnly: false, mode: "edit",
  }));
  await view.act(settle);
  await view.act(async () => { button(view, "Install").click(); await settle(); await settle(); });
  assert.match(view.container.textContent, /Downloading and installing Office support… 12%/);

  await view.act(async () => {
    finish(json({ error: "The Office download was cancelled.", code: "office_install_cancelled" }, 409));
    await settle(); await settle(); await settle();
  });
  assert.ok(button(view, "Install"), "the Install button is back");
  assert.doesNotMatch(view.container.textContent, /failed|Unable to open/);
  await view.unmount();
});
