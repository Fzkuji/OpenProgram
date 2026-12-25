/** The protected form: its values are in the request that fills it in and nowhere else on this page. */
import assert from "node:assert/strict";
import test from "node:test";

import { parseHTML } from "linkedom";
import "../../_support/linkedom-react19.mjs";
import { installLoader, STUBS } from "../../_support/load.mjs";

const toasts = [];
globalThis.__toasts = toasts;
installLoader({ stubs: {
  "@/lib/i18n": STUBS.i18n,
  "@/lib/format-utils/toast": "export const showToast = (message) => globalThis.__toasts.push(message);",
} });
const { window } = parseHTML("<!doctype html><html><body></body></html>");
Object.assign(globalThis, {
  window, document: window.document, Event: window.Event, CustomEvent: window.CustomEvent,
  HTMLElement: window.HTMLElement, HTMLInputElement: window.HTMLInputElement, HTMLTextAreaElement: window.HTMLTextAreaElement,
  IS_REACT_ACT_ENVIRONMENT: true, cancelAnimationFrame: clearTimeout,
  requestAnimationFrame: (callback) => setTimeout(() => callback(0), 0),
});
window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });

const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { SecureForm } = await import("../../../components/chat/composer/modes/question/secure-form.tsx");
const { useDecisionSubmissions } = await import("../../../lib/chat/decisions/decision-submissions.ts");
const { useDecisionDrafts } = await import("../../../lib/chat/decisions/decision-drafts.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { refusalText } = await import("../../../lib/chat/decisions/secure-input.ts");

const SECRET = "hunter2-horse";
const page = {
  id: "w1", sessionId: "s1", kind: "secure_input", prompt: "To read your invoices", options: [], multi: false, allow_custom: false,
  executionId: "e1", expectedVersion: 3, waitGeneration: 0, expiresAt: 2_000_000_000,
  secureForm: { target: "page", site: "accounts.example.org", address: "https://accounts.example.org/login", title: "Sign in",
    insecure: false, reason: "To read your invoices", fields: [{ name: "f1", label: "User", kind: "text" }, { name: "f2", label: "", kind: "password", max_length: 40 }] },
};

async function mounted(decision, respond, check) {
  toasts.length = 0;
  useDecisionSubmissions.setState({ submissions: {} });
  useSessionStore.setState({ pendingDecisions: [decision] });
  const requests = [], resolved = [];
  globalThis.fetch = async (path, init) => {
    const body = JSON.parse(init.body);
    requests.push({ path, body, headers: init.headers });
    return respond(body);
  };
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(SecureForm, { decision, onResolve: (id) => resolved.push(id) })));
    const props = (node) => node[Object.keys(node).find((key) => key.startsWith("__reactProps"))];
    await check({
      host, requests, resolved, props,
      button: (label) => [...host.querySelectorAll("button")].find((node) => node.textContent === label),
      type: (at, value) => act(async () => props(host.querySelectorAll("input")[at]).onChange({ target: { value } })),
    });
  } finally { await act(async () => root.unmount()); host.remove(); }
}
/** Everything this page keeps, as text. */
const kept = () => JSON.stringify([useDecisionSubmissions.getState(), useDecisionDrafts.getState(), useSessionStore.getState(), toasts]);
const applied = (body) => Response.json({ command: { command_id: body.command_id, status: "applied" } });
const refused = (code) => (body) => Response.json({ command: { command_id: body.command_id, status: "rejected", rejection_code: code } }, { status: 409 });

test("the form names the site and its fields, and sends once all are filled in", async () => {
  await mounted(page, applied, async ({ host, button, type, requests }) => {
    assert.match(host.textContent, /Protected form for accounts\.example\.org/);
    assert.match(host.textContent, /https:\/\/accounts\.example\.org\/login/);
    assert.match(host.textContent, /The agent's reason: To read your invoices/);
    assert.match(host.textContent, /Page title: Sign in/);
    assert.doesNotMatch(host.textContent, /In a frame of|on this computer serves/);
    const [user, password] = host.querySelectorAll("input");
    assert.equal(user.getAttribute("type"), "text");
    assert.equal(password.getAttribute("type"), "password");
    assert.equal(password.getAttribute("autocomplete"), "one-time-code", "the browser offers no password to store");
    assert.ok(button("Fill in").disabled || button("Fill in").hasAttribute("disabled"));
    await type(0, "ann");
    await type(1, SECRET);
    assert.doesNotMatch(host.textContent, /orse/, "not even its last characters are shown");
    await act(async () => button("Fill in").click());
    assert.equal(requests.length, 1);
    assert.equal(requests[0].path, "/api/execution/wait/secure-input");
    assert.equal(requests[0].headers["X-OpenProgram-Session-Id"], "s1");
    assert.deepEqual(requests[0].body.values, { f1: "ann", f2: SECRET });
    assert.deepEqual(requests[0].body.payload, { wait_id: "w1", generation: 0 });
    const receipt = useDecisionSubmissions.getState().submissions.w1;
    assert.equal(receipt.status, "answered");
    assert.deepEqual(receipt.command.payload.answer, { status: "filled" });
    assert.deepEqual(useSessionStore.getState().pendingDecisions, []);
    assert.ok(!kept().includes(SECRET));
  });
});

test("a page opened over plain http from another device says that others can read what is entered", async () => {
  const { isPlainConnection } = await import("../../../lib/net/plain-connection.ts");
  assert.ok(isPlainConnection({ protocol: "http:", hostname: "192.168.1.20" }));
  for (const [protocol, hostname] of [["http:", "127.0.0.1"], ["http:", "localhost"], ["http:", "100.101.102.103"], ["https:", "a.ts.net"]]) {
    assert.ok(!isPlainConnection({ protocol, hostname }), hostname);
  }
  const note = /Your own connection to OpenProgram is not encrypted/;
  await mounted(page, applied, async ({ host }) => assert.doesNotMatch(host.textContent, note));
  globalThis.location = { protocol: "http:", hostname: "192.168.1.20" };
  try {
    await mounted(page, applied, async ({ host }) => assert.match(host.textContent, note));
  } finally { delete globalThis.location; }
});

test("a page without crypto.randomUUID, as over Same Wi-Fi, gets one before any bundle runs", async () => {
  const { RANDOM_UUID_SCRIPT } = await import("../../../lib/framework/random-uuid.ts");
  const { runInNewContext } = await import("node:vm");
  const bare = { getRandomValues: (bytes) => crypto.getRandomValues(bytes) };
  runInNewContext(RANDOM_UUID_SCRIPT, { crypto: bare });
  const [one, other] = [bare.randomUUID(), bare.randomUUID()];
  assert.match(one, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  assert.notEqual(one, other);
  const own = { randomUUID: () => "the browser's" };
  runInNewContext(RANDOM_UUID_SCRIPT, { crypto: own });
  assert.equal(own.randomUUID(), "the browser's");
});

test("Enter goes to the next empty field and sends from the last", async () => {
  await mounted(page, applied, async ({ host, type, requests, props }) => {
    const panel = props(host.querySelector("[data-secure-form]"));
    const enter = (target) => act(async () => panel.onKeyDown({
      key: "Enter", target, currentTarget: host.querySelector("[data-secure-form]"), nativeEvent: {}, preventDefault() {} }));
    await type(0, "ann");
    host.querySelectorAll("input")[0].value = "ann";
    await enter(host.querySelectorAll("input")[0]);
    assert.equal(requests.length, 0);
    await type(1, SECRET);
    await act(async () => props(host.querySelector("[data-secure-form]")).onKeyDown({
      key: "Enter", target: host.querySelectorAll("input")[1], currentTarget: host.querySelector("[data-secure-form]"), nativeEvent: {}, preventDefault() {} }));
    assert.equal(requests.length, 1);
  });
});

test("a refusal that can be mended keeps the form; one that cannot closes it", async () => {
  await mounted(page, refused("secure_input_too_long"), async ({ host, button, type, resolved }) => {
    await type(0, "ann"); await type(1, SECRET);
    await act(async () => button("Fill in").click());
    assert.match(host.querySelector("[role=alert]").textContent, /longer than its field takes/);
    assert.deepEqual(resolved, []);
  });
  await mounted(page, refused("secure_input_moved_on"), async ({ button, type, resolved }) => {
    await type(0, "ann"); await type(1, SECRET);
    await act(async () => button("Fill in").click());
    assert.deepEqual(resolved, ["w1"]);
    assert.match(toasts[0], /nothing was filled in/);
    assert.ok(!kept().includes(SECRET));
  });
});

test("a lost connection says that it is not confirmed and keeps no value outside the form", async () => {
  await mounted(page, () => { throw new Error(`no route ${SECRET}`); }, async ({ host, button, type, resolved }) => {
    await type(0, "ann"); await type(1, SECRET);
    await act(async () => button("Fill in").click());
    assert.match(host.querySelector("[role=alert]").textContent, /not confirmed/);
    assert.deepEqual(resolved, []);
    assert.ok(!host.textContent.includes(SECRET) && !kept().includes(SECRET));
  });
});

test("Cancel declines the request", async () => {
  await mounted(page, applied, async ({ button, type, requests, resolved }) => {
    await type(1, SECRET);
    await act(async () => button("Cancel").click());
    assert.equal(requests[0].path, "/api/execution/wait/decline");
    assert.ok(!JSON.stringify(requests).includes(SECRET));
    assert.deepEqual(resolved, ["w1"]);
  });
});

test("a command shows what runs and what it asks, and an unencrypted page says so", async () => {
  const command = { ...page, prompt: "", secureForm: { target: "command", command: "ssh ann@host", asks: "ann@host's password:",
    fields: [{ name: "f1", label: "", kind: "password" }] } };
  await mounted(command, applied, async ({ host, button }) => {
    assert.match(host.textContent, /ssh ann@host/);
    assert.match(host.textContent, /ann@host's password:/);
    assert.ok(button("Enter it"));
  });
  await mounted({ ...page, secureForm: { ...page.secureForm, insecure: true } }, applied, async ({ host }) => {
    assert.match(host.textContent, /not encrypted/);
  });
  const framed = { ...page.secureForm, local: true, embedded_in: "https://shop.example.org/pay" };
  await mounted({ ...page, secureForm: framed }, applied, async ({ host }) => {
    assert.match(host.textContent, /In a frame of: https:\/\/shop\.example\.org\/pay/);
    assert.match(host.textContent, /A program on this computer serves this page/);
  });
});

test("every refusal has words in both languages", () => {
  const codes = ["secure_input_incomplete", "secure_input_too_long", "secure_input_not_text", "secure_input_busy", "secure_input_moved_on",
    "secure_input_failed", "secure_input_unavailable", "wait_not_open", "request_too_large", "something_new"];
  for (const code of codes) {
    assert.match(refusalText(code, (en) => en).message, /[a-z]/);
    assert.match(refusalText(code, (_en, zh) => zh).message, /[\u4e00-\u9fff]/);
  }
  assert.equal(refusalText("something_new", (en) => en).over, false);
});
