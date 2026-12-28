/** The document window opens an HTML file as a page from any absolute path
 *  the worker reports, `C:\…` included, and names the file by its last part. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const nothing = (name) => `export const ${name} = () => null;`;
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/animated-icons": "export const FileTextIcon = () => null; export const RefreshCwIcon = () => null; export const SearchIcon = () => null; export const XIcon = () => null;",
    "@/components/chat/messages/bubbles/use-action-icon-animation": "export const useActionIconAnimation = () => ({});",
    "@/components/ui/confirm-dialog": "export const confirmAction = async () => false;",
    "@/lib/net/ws/changes": "export const useChanged = () => {};",
    "@/lib/net/ws/ws-request": "export const wsRequest = async (_name, args) => ({ ...args, absolute_path: globalThis.__absolute });",
    "@/lib/documents/office-editor": nothing("convertOfficeDocument"),
    "@/lib/documents/raster-format": nothing("convertRasterToPng"),
    "@/lib/documents/raster-editor": "export const DEFAULT_RASTER_COLOR = '#000';",
    "@/lib/files/files-shared": "export const rawFileUrl = () => ''; export const absRawFileUrl = () => '';",
    "@/lib/tabs/center-tabs-store": "export const useCenterTabs = { getState: () => ({ tabs: [], openWebTab: (url) => globalThis.__pages.push(url) }) };",
    "@/lib/files/document/document-controller": [
      "const state = { status: 'clean', identity: { kind: 'project' }, error: null, snapshot: { revision: 'r', encoding: 'utf-8', bytes: new Blob(['<p>x</p>'], { type: 'text/plain' }) } };",
      "export const canDownloadDisk = ({ snapshot }) => Boolean(snapshot);",
      "export const getOrCreateDocumentController = () => ({ identity: state.identity, getState: () => state, subscribe: () => () => {}, load: async () => {},",
      "  follow: async () => null, checkForUpdates: async () => {}, hasLocalChanges: () => false });",
    ].join("\n"),
    "../file-viewer": `${nothing("EditorArea")}${nothing("FileViewer")}${nothing("NumberedCode")}`,
    "./office-surface": nothing("OfficeSurface"),
    "./pdf-surface": nothing("PdfSurface"),
    "./raster-surface": nothing("RasterSurface"),
  },
});
installDom();
window.openprogramDesktop = {};
window.location.hostname = "127.0.0.1";
globalThis.__pages = [];

const { createElement } = await import("react");
const { DocumentWindow } = await import("../../../components/files/surfaces/document-window.tsx");

for (const [absolute, url] of [
  ["C:\\work\\site\\index.html", "file:///C:/work/site/index.html"],
  ["/work/site/index.html", "file:///work/site/index.html"],
]) {
  test(`View page opens ${absolute}`, async () => {
    globalThis.__absolute = absolute;
    // A project file is resolved by the worker, a read-only one is its own path.
    for (const props of [{ projectId: "p", path: "site/index.html" }, { projectId: "", path: absolute, readOnly: true }]) {
      globalThis.__pages.length = 0;
      const view = await render(createElement(DocumentWindow, props));
      assert.match(view.container.querySelector(".title").textContent, /^index\.html$/);
      const button = [...view.container.querySelectorAll("button")].find((item) => item.getAttribute("aria-label") === "View page");
      await view.act(async () => { button.click(); await new Promise((resolve) => setTimeout(resolve, 0)); });
      assert.deepEqual(globalThis.__pages, [url]);
      await view.unmount();
    }
  });
}
