// "Edit by description" names an image so that the chat finds it from any folder.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/format-utils/toast": "export const showToast = () => {};",
    "@/lib/session-store": "export const useSessionStore = (read) => read({ activeChatKey: 'chat', currentSessionId: null });",
    "../toolbar/preview-toolbar": "import { createElement } from 'react'; export const ToolbarButton = ({ label, onClick }) => createElement('button', { onClick }, label);",
    "./image-zoom-shell": "import { createElement } from 'react'; export const ImageZoomShell = ({ extraToolbar }) => createElement('div', null, extraToolbar);",
    "@/components/chat/messages/editing/quote-to-chat": "export const appendToComposer = (chat, block) => globalThis.__added.push([chat, block]);",
    "@/components/files/tree/file-tree-query": "export const projectAbsPath = async (id) => globalThis.__roots[id] ?? null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { ImagePreview } = await import("../../../components/files/preview/image/image-preview.tsx");

async function named(props) {
  globalThis.__added = [];
  const view = await render(h(ImagePreview, { sourceUrl: "/raw", editInChat: true, ...props }));
  await view.act(async () => {
    view.container.querySelector("button").click();
    await new Promise((resolve) => setTimeout(resolve, 5));
  });
  assert.equal(globalThis.__added[0][0], "chat");
  return /"(.*)"/.exec(globalThis.__added[0][1])[1];
}

afterEach(() => { document.body.innerHTML = ""; });

test("a project file is named by its whole path, an attachment by the one it has", async () => {
  globalThis.__roots = { win: "C:\\work\\site", mac: "/Users/me/site" };
  assert.equal(await named({ path: "img/a.png", projectId: "win" }), "C:\\work\\site\\img\\a.png");
  assert.equal(await named({ path: "img/a.png", projectId: "mac" }), "/Users/me/site/img/a.png");
  assert.equal(await named({ path: "/tmp/b.png", projectId: null }), "/tmp/b.png");
  assert.equal(await named({ path: "img/a.png", projectId: "gone" }), "img/a.png");
});
