import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

globalThis.previewApi = { found: [], previews: [], started: [], stopped: [], opened: [] };
installLoader({
  cssModules: "empty",
  replace: {
    "/lib/execution/web-preview.ts": `
      const api = globalThis.previewApi;
      export const readWebPreviews = async (_id, find) => ({ previews: api.previews, ...(find ? { found: api.found } : {}) });
      export const startWebPreview = async (_id, name) => { api.started.push(name); api.previews = [api.next]; return { preview: { ...api.next, url: "", status: "starting" } }; };
      export const openWebPreview = (_id, preview) => api.opened.push(preview.url);
      export const reachesPreviews = () => true;`,
    "/lib/net/execution/process-client.ts": `export const stopProcess = async (id) => { globalThis.previewApi.stopped.push(id); globalThis.previewApi.previews = []; };`,
    "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge = () => ({});",
    "/components/chat/top-bar/bound-chat.tsx": `export const useBoundChat = () => ({ sessionId: "chat", chatKey: "chat" });`,
    "/components/ui/popover.tsx": `export const Popover = ({ children }) => children;
      export const PopoverTrigger = ({ children }) => children;
      export const PopoverContent = ({ children }) => children;`,
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
  },
});
installDom({ pathname: "/chat" });
const { createElement: h } = await import("react");
const { PreviewChip } = await import("../../../../components/chat/composer/environment-row/chips/preview-chip.tsx");
const api = globalThis.previewApi;
const dev = { name: "dev", command: "npm run dev", folder: "/work", port: 5173, install: "npm install", source: "package.json" };
const running = { id: "p1", name: "dev", command: "npm run dev", folder: "/work", url: "http://localhost:5173/",
  status: "ready", exit_code: null, last_line: "" };
const button = (view, text) => [...view.container.querySelectorAll("button")].find(item => item.textContent.includes(text));

test("a project without a command that serves it has no chip", async () => {
  const view = await render(h(PreviewChip));
  try { assert.equal(view.container.querySelector("[data-preview-chip]"), null); }
  finally { await view.unmount(); }
});

test("a click starts the command, the page opens once it answers, and the server is stopped from the menu", async () => {
  Object.assign(api, { found: [dev], previews: [], next: running });
  const view = await render(h(PreviewChip));
  try {
    assert.equal(view.container.querySelector("[data-preview-chip]").dataset.previewChip, "idle");
    await view.act(async () => { button(view, "npm run dev").click(); await new Promise(done => setTimeout(done, 20)); });
    assert.deepEqual([api.started, api.opened], [["dev"], ["http://localhost:5173/"]]);
    assert.equal(view.container.querySelector("[data-preview-chip]").dataset.previewChip, "ready");
    await view.act(async () => { button(view, "Stop the server").click(); await new Promise(done => setTimeout(done, 20)); });
    assert.deepEqual(api.stopped, ["p1"]);
    assert.ok(button(view, "npm run dev"));
  } finally { await view.unmount(); }
});

test("a server that ended says why and how to install what is missing", async () => {
  Object.assign(api, { found: [dev], previews: [{ ...running, url: "", status: "failed", exit_code: 1, last_line: "vite not found" }] });
  const view = await render(h(PreviewChip));
  try { assert.match(view.container.querySelector('[role="alert"]').textContent, /exit code 1.*vite not found.*npm install/); }
  finally { await view.unmount(); }
});
