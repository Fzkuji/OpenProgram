import assert from "node:assert/strict";
import test, { mock } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const plain = (names) => names.map((name) => `export const ${name} = ({ children }) => h("div", null, children);`).join("\n");
installLoader({ stubs: {
  "@/lib/net/ws/ws-request": "export const wsRequest = (action, payload, _reply, _match, wait) => new Promise(resolve => globalThis.__asked.push({ action, payload, wait, resolve }));",
  "@/components/ui/command": `import { createElement as h } from "react";
    ${plain(["Command", "CommandDialog", "CommandEmpty", "CommandGroup", "CommandItem", "CommandList", "CommandShortcut"])}
    export const CommandInput = ({ onValueChange }) => { globalThis.__type = onValueChange; return null; };`,
  "@/components/solar-icons": "export const SolarIcon = () => null;",
} });
installDom();

const { createElement } = await import("react");
const { MoveToDialog } = await import("../../../components/files/explorer/move-to-dialog.tsx");

test("the dialog says that it still searches the project, and why folders are missing", async () => {
  mock.timers.enable({ apis: ["setTimeout"] });
  globalThis.__asked = [];
  const noop = () => {};
  const view = await render(createElement(MoveToDialog, {
    open: true, projectId: "p", rootName: "P", paths: ["a.txt"], onOpenChange: noop, onMove: noop, onCreateAndMove: noop,
  }));
  const status = () => [...view.container.querySelectorAll('[role="status"]')].map((node) => node.textContent).join();
  try {
    await view.act(async () => globalThis.__asked[0].resolve({ entries: [] }));
    await view.act(() => globalThis.__type("docs"));
    await view.act(() => mock.timers.tick(150));
    assert.match(status(), /Searching/);
    const asked = globalThis.__asked.at(-1);
    assert.equal(asked.action, "project_file_search");
    assert.equal(asked.wait, 60_000, "a machine far away has the time the server takes");
    await view.act(async () => asked.resolve({ results: [], error_code: "UNREACHABLE", error: "box is off" }));
    assert.match(status(), /cannot be reached.*box is off/);
    await view.act(() => globalThis.__type("docs2"));
    await view.act(() => mock.timers.tick(150));
    await view.act(async () => globalThis.__asked.at(-1).resolve({ results: [{ name: "docs2", path: "deep/docs2", type: "dir" }] }));
    assert.equal(status(), "");
    assert.match(view.container.textContent, /docs2deep/);
  } finally {
    mock.timers.reset();
    await view.unmount();
  }
});
