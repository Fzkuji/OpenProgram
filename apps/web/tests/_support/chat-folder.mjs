/**
 * Renders the controls of what a chat's folder brings (lib/projects/chat-folder.ts)
 * under the window's query client, with a first screen that has its content.
 * The test's `fetch` answers /api/chat-folder with `folderFacts({ ... })`.
 * Import it after installLoader() and installDom().
 */
import { createElement } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { render } from "./dom.mjs";

const { getQueryClient } = await import("../../lib/query-client.ts");
const { markListArrived } = await import("../../lib/net/startup-ready.ts");
markListArrived(null);
// No timer that forgets an answer later keeps the test's process alive.
getQueryClient().setQueryDefaults(["chat-folder"], { gcTime: Infinity });

/** The settling of a chat that opens, its read, and the loading of a chip. React applies what one of them set as each act() ends. */
export async function settleFolder(view) {
  for (const ms of [130, 20, 20, 20]) await view.act(() => new Promise((done) => setTimeout(done, ms)));
}

export const folderFacts = (parts) => new Response(JSON.stringify({ commands: null, trust: null, previews: null, secrets: null, ...parts }));

/** The rendered element once its folder was read; `rerender` takes the element alone. */
export async function renderFolder(element) {
  getQueryClient().clear();
  const inWindow = (child) => createElement(QueryClientProvider, { client: getQueryClient() }, child);
  const view = await render(inWindow(element));
  await settleFolder(view);
  return { ...view, container: view.container, rerender: (child) => view.rerender(inWindow(child)) };
}
