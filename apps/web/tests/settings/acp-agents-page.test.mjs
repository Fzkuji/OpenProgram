// Settings → Third-Party Clients → ACP agents: what each row says, and the form the chat's notice opens.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installDom, render } from "../_support/dom.mjs";
import { installLoader, STUBS } from "../_support/load.mjs";

const state = (globalThis.__acp = { harnesses: [], agents: [], found: undefined, sent: [], toasts: [], broken: false });
installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/models/harness-listing.ts": `
      export { harnessQueryKey } from "./harnesses.ts";
      export async function listHarnesses() { if (globalThis.__acp.broken) throw new Error("no"); return globalThis.__acp.harnesses; }
      export async function checkHarness() { return globalThis.__acp.found; }
    `,
    "/lib/net/fetch-client.ts": `
      export class HttpError extends Error { constructor(code) { super(code); this.code = code; } }
      export async function jsonFetch(url, init) {
        const state = globalThis.__acp;
        if (!init) return { agents: state.agents };
        state.sent.push([init.method, url, init.body && JSON.parse(init.body)]);
        return {};
      }
    `,
    "/lib/format-utils/toast.ts": "export const showToast = (said) => { globalThis.__acp.toasts.push(said); };",
    "/components/ui/copy-button.tsx": `import { createElement as h } from "react"; export const CopyButton = ({ value }) => h("button", { "data-copies": value });`,
    "/components/ui/dialog.tsx": `import { createElement as h } from "react";
      export const Dialog = ({ children }) => h("div", { role: "dialog" }, children);
      ${["DialogContent", "DialogFooter", "DialogHeader", "DialogTitle"].map((name) => `export const ${name} = ({ children }) => h("div", null, children);`).join("\n")}`,
  },
});
installDom();
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { act, createElement: h } = await import("react");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { AcpAgents } = await import("../../components/settings/third-party-harnesses/acp-agents.tsx");

const settle = (run = () => {}) => act(async () => { run(); await new Promise((resolve) => setTimeout(resolve, 20)); });
const base = { provider: "", version: "", models: [], agents: [], acp: true };
const qwen = { id: "acp-qwen", name: "Qwen", command: ["qwen", "--acp"], command_text: "qwen --acp", env: ["KEY"], missing_env: [], installed: true };
async function open(address = "/settings/harnesses") {
  const replaced = [];
  globalThis.window.location = new URL(address, "http://localhost");
  globalThis.window.history.replaceState = (_state, _title, url) => { replaced.push(String(url)); };
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0, retry: false } } });
  const view = await render(h(QueryClientProvider, { client }, h(AcpAgents)));
  await settle();
  return { ...view, replaced, text: () => view.container.textContent,
    button: (label) => [...view.container.querySelectorAll("button")].find((one) => one.getAttribute("aria-label") === label || one.textContent === label) };
}

beforeEach(() => Object.assign(state, { harnesses: [], agents: [], found: undefined, sent: [], toasts: [], broken: false }));

test("a known agent that is not installed says how to install it; another harness is not listed", async () => {
  state.harnesses = [
    { ...base, id: "copilot", label: "GitHub Copilot CLI", installed: false, signedIn: false, setup: { machine: "", connect: "", install: "npm install -g @github/copilot", url: "https://docs.github.com", signIn: "copilot login", then: "" } },
    { ...base, id: "pi", label: "Pi", installed: true, signedIn: false, signIn: { state: "unauthenticated", command: "pi", then: "/login" } },
    { ...base, acp: undefined, id: "codex", label: "Codex", installed: true, signedIn: true },
  ];
  const page = await open();
  assert.match(page.text(), /GitHub Copilot CLINot installed\.In a terminal, runnpm install -g @github\/copilot/);
  assert.match(page.text(), /PiNot signed in\.In a terminal, runpiand enter \/login/);
  assert.doesNotMatch(page.text(), /Codex/);
  state.found = { ...state.harnesses[0] };
  await settle(() => page.button("Check GitHub Copilot CLI").click());
  assert.equal(state.toasts.at(-1), "GitHub Copilot CLI was not found yet.");
  await page.unmount();
});

test("an added agent that does not start says why, and one without its command can still be checked", async () => {
  state.agents = [qwen, { ...qwen, id: "acp-lost", name: "Lost", installed: false }];
  state.harnesses = [{ ...base, id: "acp-qwen", label: "Qwen", installed: true, signedIn: true, checkError: "Qwen did not start: unknown option", signIn: { state: "unknown", command: "", then: "" } }];
  const page = await open();
  assert.match(page.text(), /Qwen did not start: unknown option/);
  assert.match(page.text(), /Command Not Found/);
  assert.ok(page.button("Check Lost") && page.button("Edit Lost"));
  await page.unmount();
});

test("?edit opens the agent's form once, and saving keeps a value that was left alone", async () => {
  state.agents = [qwen];
  const page = await open("/settings/harnesses?edit=acp-qwen");
  assert.match(page.text(), /Edit Qwen/);
  assert.deepEqual(page.replaced, ["http://localhost/settings/harnesses"]);
  const form = page.container.querySelector("form");
  await settle(() => form.dispatchEvent(new globalThis.window.Event("submit", { bubbles: true, cancelable: true })));
  assert.deepEqual(state.sent, [["PUT", "/api/harnesses/acp-agents/acp-qwen", { name: "Qwen", command: "qwen --acp", env: { KEY: null } }]]);
  await page.unmount();
});

test("a listing that fails is said, with a way to read it again", async () => {
  state.broken = true;
  const page = await open();
  assert.match(page.text(), /The agents on this computer could not be read\./);
  assert.ok(page.button("Try Again") && page.button("Add agent"));
  await page.unmount();
});
