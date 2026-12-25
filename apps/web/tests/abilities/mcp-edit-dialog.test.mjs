import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/ui/dialog.tsx": 'export const Dialog=({open,children})=>open?children:null; export const DialogContent=({children})=>children; export const DialogHeader=DialogContent; export const DialogTitle=DialogContent; export const DialogDescription=DialogContent; export const DialogFooter=DialogContent;',
    "/components/ui/select.tsx": 'export const SimpleSelect=()=>null;',
    "/components/ui/switch.tsx": 'export const Switch=()=>null;',
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
  },
});
installDom();

const { createElement } = await import("react");
const { EditDialog } = await import("../../components/mcp/mcp-edit-dialog.tsx");

const TARGET = {
  mode: "edit", name: "files", transport: "local", command: "uvx mcp-files", env: "", storedEnvNames: [],
  url: "", headers: "", storedHeaderNames: [], authKind: "none", bearerToken: "", hasStoredBearerToken: false,
  oauthClientName: "", oauthScope: "", oauthClientId: "", oauthClientSecret: "", hasStoredClientSecret: false,
  oauthRedirectPort: 0, enabled: true, timeout_seconds: 30, toolTimeout: "", alwaysLoad: false,
};

const realFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = realFetch; document.body.innerHTML = ""; });

const answer = (body, status) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const button = (container, label) => [...container.querySelectorAll("button")].find((node) => node.textContent.trim() === label);

async function saveAgainst(response) {
  globalThis.fetch = async () => response;
  let saved = 0;
  const view = await render(createElement(EditDialog, { target: TARGET, onClose() {}, onSaved() { saved += 1; } }));
  await view.act(async () => {
    button(view.container, "Save").dispatchEvent(new window.Event("click", { bubbles: true }));
    await new Promise((done) => setTimeout(done, 0));
  });
  return { view, saved: () => saved };
}

test("a save the server answers with a code, not a sentence, says what happened and keeps the dialog", async () => {
  const { view, saved } = await saveAgainst(answer({
    detail: { code: "mcp_runtime_restart_failed", persisted_config: "unchanged", runtime_state: "restored", action: "retry_or_restart" },
  }, 500));
  assert.match(view.container.textContent, /could not be restarted with these settings\. The saved settings are unchanged\./);
  assert.ok(button(view.container, "Save"), "the dialog is still there");
  assert.equal(saved(), 0);
  await view.unmount();
});

test("a save refused for what is wrong with the body lists it", async () => {
  const { view } = await saveAgainst(answer({
    detail: [{ type: "missing", loc: ["body", "command"], msg: "Field required" }],
  }, 422));
  assert.match(view.container.textContent, /command: Field required/);
  await view.unmount();
});

async function sent(target, press, reply = { ok: true, tools: [] }) {
  const requests = [];
  globalThis.fetch = async (url, init) => { requests.push({ url, body: JSON.parse(init.body) }); return answer(reply, 200); };
  const view = await render(createElement(EditDialog, { target: { ...TARGET, ...target }, onClose() {}, onSaved() {} }));
  await view.act(async () => {
    button(view.container, press).dispatchEvent(new window.Event("click", { bubbles: true }));
    await new Promise((done) => setTimeout(done, 0));
  });
  const text = view.container.textContent;
  const field = view.container.querySelector("#mcp-tool-timeout");
  const shown = { value: field.value, placeholder: field.getAttribute("placeholder") };
  await view.unmount();
  return { requests, text, shown };
}

test("the tool call timeout is sent as a number, and an empty field asks for the default", async () => {
  const set = await sent({ toolTimeout: "900" }, "Save");
  assert.equal(set.requests[0].body.tool_timeout_seconds, 900);
  assert.equal(set.shown.value, "900");
  const empty = await sent({ timeout_seconds: 600 }, "Save");
  assert.equal(empty.requests[0].body.tool_timeout_seconds, null);
  assert.equal(empty.shown.placeholder, "600", "the default is never shorter than the start");
  const wrong = await sent({ toolTimeout: "0" }, "Save");
  assert.equal(wrong.requests.length, 0);
  assert.match(wrong.text, /must be a number of seconds above 0/);
});

test("a command whose address hides a credential says what *** stands for", async () => {
  const run = await sent({ command: "npx mcp-remote https://mcp.example/mcp?key=***" }, "Save");
  assert.match(run.text, /\*\*\* stands for stored credentials/);
  assert.deepEqual(run.requests[0].body.command, ["npx", "mcp-remote", "https://mcp.example/mcp?key=***"]);
  assert.doesNotMatch((await sent({}, "Save")).text, /stands for stored credentials/);
});

test("an edit is tested as a change of the stored server, and the cause of a failure is shown", async () => {
  const remote = { transport: "http", url: "https://mcp.example/mcp?key=***" };
  const run = await sent(remote, "Test", { ok: false, error: "mcp_server_unavailable", error_detail: "HTTP 503 Service Unavailable (https://mcp.example)" });
  assert.equal(run.requests[0].url, "/api/mcp/test");
  assert.equal(run.requests[0].body.stored, "files");
  assert.equal(run.requests[0].body.url, remote.url);
  assert.match(run.text, /Test failed: HTTP 503 Service Unavailable/);
  assert.match(run.text, /stands for stored credentials/);
});

test("a test of a server that asks for a sign-in says that saving starts it", async () => {
  const remote = { transport: "http", url: "https://mcp.example/mcp", authKind: "oauth" };
  const run = await sent(remote, "Test", { ok: false, sign_in_needed: true, error_detail: "a sign-in in the browser is needed" });
  assert.match(run.text, /answers and asks for a sign-in\. Save it to sign in\./);
  assert.doesNotMatch(run.text, /Test failed/);
});

test("keep running is sent for a local server only", async () => {
  assert.equal((await sent({ keepRunning: true }, "Save")).requests[0].body.keep_running, true);
  assert.equal((await sent({ keepRunning: false }, "Save")).requests[0].body.keep_running, false);
  const remote = await sent({ keepRunning: true, transport: "http", url: "https://mcp.example/mcp" }, "Save");
  assert.equal(remote.requests[0].body.keep_running, false);
  assert.doesNotMatch(remote.text, /Keep running/);
});

test("the time without use is sent in minutes, and an empty field asks for the default", async () => {
  assert.equal((await sent({ idleMinutes: "5" }, "Save")).requests[0].body.idle_minutes, 5);
  assert.equal((await sent({}, "Save")).requests[0].body.idle_minutes, null);
  const wrong = await sent({ idleMinutes: "0" }, "Save");
  assert.equal(wrong.requests.length, 0);
  assert.match(wrong.text, /number of minutes above 0/);
  assert.match((await sent({}, "Save")).text, /Stop after/);
  assert.doesNotMatch((await sent({ keepRunning: true }, "Save")).text, /Stop after/);
});

const OAUTH = { transport: "http", url: "https://mcp.example/mcp", authKind: "oauth", oauthClientId: "cid", hasStoredClientSecret: true };

test("emptied OAuth fields are sent, so that the stored ones go", async () => {
  const kept = await sent({ ...OAUTH, oauthScope: "a" }, "Save");
  const oauth = { kind: "oauth", client_name: "OpenProgram", redirect_port: 0 };
  assert.deepEqual(kept.requests[0].body.auth, { ...oauth, scope: "a", client_id: "cid" });
  const emptied = await sent({ ...OAUTH, oauthClientId: "" }, "Save");
  assert.deepEqual(emptied.requests[0].body.auth, { ...oauth, scope: "", client_id: "", client_secret: "" });
});

test("an own client shows the redirect address to register", async () => {
  assert.match((await sent({ ...OAUTH, oauthRedirectPort: 8123 }, "Save")).text, /http:\/\/127\.0\.0\.1:8123\/callback/);
  assert.match((await sent(OAUTH, "Save")).text, /Set a redirect port/);
});

test("a save that waits for a sign-in shows its page, and Cancel stops the wait", async () => {
  const requests = [];
  globalThis.fetch = (url, init) => { requests.push([init.method, url]); return url.endsWith("/auth/cancel") ? Promise.resolve(answer({}, 200)) : new Promise(() => {}); };
  let closed = 0;
  const waiting = [{ name: "files", type: "http", enabled: true, ready: false, error: null, tools: [], tool_count: 0, sign_in_url: "https://auth.example/authorize" }];
  const view = await render(createElement(EditDialog, { target: { ...TARGET, ...OAUTH }, servers: waiting, onClose() { closed += 1; }, onSaved() {} }));
  assert.equal(view.container.querySelector('a[href="https://auth.example/authorize"]'), null, "nothing is saved yet");
  const press = (label) => view.act(async () => {
    button(view.container, label).dispatchEvent(new window.Event("click", { bubbles: true }));
    await new Promise((done) => setTimeout(done, 0));
  });
  await press("Save");
  assert.ok(view.container.querySelector('a[href="https://auth.example/authorize"]'));
  await press("sidebar.cancel");
  assert.deepEqual(requests, [["PATCH", "/api/mcp/servers/files"], ["POST", "/api/mcp/servers/files/auth/cancel"]]);
  assert.equal(closed, 1);
  await view.unmount();
});

test("the projects and the start folder are sent as they stand", async () => {
  const local = (await sent({ projects: [{ id: "p1", name: "api" }], cwd: " /work/api " }, "Save")).requests[0].body;
  assert.deepEqual([local.projects, local.cwd], [["p1"], "/work/api"]);
  const remote = (await sent({ transport: "http", url: "https://mcp.example/mcp" }, "Save")).requests[0].body;
  assert.deepEqual([remote.projects, "cwd" in remote], [[], false]);
});
