import assert from "node:assert/strict";
import test from "node:test";

const {
  FALLBACK_HEIGHT, MAX_CONCURRENT_CALLS, MAX_HEIGHT, PROTOCOL_VERSION,
  MAX_MESSAGE_CHARS, clampHeight, createBridge, frameSrc, messageText, openableLink, parseMessage, toolArguments,
} = await import("../../../lib/chat/mcp-apps/bridge.ts");

const app = {
  server: "counter",
  tool: "show_counter",
  resource_uri: "ui://counter/app.html",
  html: "<p>view</p>",
  tool_result: { content: [{ type: "text", text: "{\"count\":3}" }], structuredContent: { count: 3 }, isError: false },
};

function harness(overrides = {}) {
  const posted = [];
  const calls = [];
  const opened = [];
  const heights = [];
  const reads = [];
  const messages = [];
  const contexts = [];
  let waiting = false;
  const bridge = createBridge(overrides.app ?? app, { start: 3 }, {
    post: (m) => posted.push(m),
    callTool: overrides.callTool ?? (async (name, args) => {
      calls.push([name, args]);
      return { content: [], structuredContent: { count: 4 } };
    }),
    readResource: async (uri) => {
      reads.push(uri);
      return { contents: [{ uri, text: "data" }] };
    },
    sendMessage: (text) => {
      messages.push(text);
      waiting = true;
      return true;
    },
    messageWaiting: () => waiting,
    updateContext: async (content, structured) => { contexts.push([content, structured]); },
    openLink: (url) => opened.push(url),
    setHeight: (h) => heights.push(h),
    hostContext: () => ({ theme: "light" }),
  });
  const send = (m) => bridge.receive({ jsonrpc: "2.0", ...m });
  const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
  const sent = () => { waiting = false; };
  return { bridge, posted, calls, opened, heights, reads, messages, contexts, sent, send, settle };
}

function initialized(overrides = {}) {
  const h = harness(overrides);
  h.send({ method: "ui/notifications/sandbox-proxy-ready", params: {} });
  h.send({ id: 1, method: "ui/initialize", params: { protocolVersion: PROTOCOL_VERSION, appInfo: { name: "t", version: "1" } } });
  h.send({ method: "ui/notifications/initialized", params: {} });
  h.posted.length = 0;
  return h;
}

test("the proxy gets the view's HTML once, then the handshake gives input and result", () => {
  const h = harness();
  h.send({ method: "ui/notifications/sandbox-proxy-ready", params: {} });
  h.send({ method: "ui/notifications/sandbox-proxy-ready", params: {} });
  assert.deepEqual(h.posted, [{ jsonrpc: "2.0", method: "ui/notifications/sandbox-resource-ready", params: { html: "<p>view</p>" } }]);

  h.send({ id: 7, method: "ui/initialize", params: { protocolVersion: PROTOCOL_VERSION } });
  const init = h.posted.at(-1);
  assert.equal(init.id, 7);
  assert.equal(init.result.protocolVersion, PROTOCOL_VERSION);
  assert.equal(init.result.hostInfo.name, "OpenProgram");
  assert.deepEqual(Object.keys(init.result.hostCapabilities).sort(),
    ["logging", "message", "openLinks", "serverResources", "serverTools", "updateModelContext"]);
  assert.equal(init.result.hostContext.theme, "light");
  assert.deepEqual(init.result.hostContext.toolInfo, { tool: { name: "show_counter" } });

  h.send({ method: "ui/notifications/initialized" });
  h.send({ method: "ui/notifications/initialized" });
  const after = h.posted.slice(2);
  assert.deepEqual(after.map((m) => m.method), ["ui/notifications/tool-input", "ui/notifications/tool-result"]);
  assert.deepEqual(after[0].params, { arguments: { start: 3 } });
  assert.deepEqual(after[1].params.structuredContent, { count: 3 });
  assert.equal(h.bridge.initialized, true);
});

test("an unknown protocol version is answered with the host's", () => {
  const h = harness();
  h.send({ id: 1, method: "ui/initialize", params: { protocolVersion: "1999-01-01" } });
  assert.equal(h.posted[0].result.protocolVersion, PROTOCOL_VERSION);
});

test("a view calls tools only after initialize, and by name on its own server", async () => {
  const early = harness();
  early.send({ id: 1, method: "tools/call", params: { name: "increment", arguments: {} } });
  assert.equal(early.posted[0].error.code, -32002);
  assert.deepEqual(early.calls, []);

  const h = initialized();
  h.send({ id: 2, method: "tools/call", params: { name: "increment", arguments: { count: 3 } } });
  await h.settle();
  assert.deepEqual(h.calls, [["increment", { count: 3 }]]);
  assert.deepEqual(h.posted.at(-1), { jsonrpc: "2.0", id: 2, result: { content: [], structuredContent: { count: 4 } } });
});

test("malformed tool calls are refused without reaching the server", async () => {
  const h = initialized();
  const bad = [
    { name: "" }, { name: 42 }, { name: "a b" }, { name: "x".repeat(129) },
    { name: "ok", arguments: [] }, { name: "ok", arguments: "x" }, { name: "ok", arguments: null },
  ];
  bad.forEach((params, i) => h.send({ id: 10 + i, method: "tools/call", params }));
  await h.settle();
  assert.deepEqual(h.calls, []);
  assert.equal(h.posted.length, bad.length);
  for (const m of h.posted) assert.equal(m.error.code, -32602);
});

test("a server failure comes back as a JSON-RPC error", async () => {
  const h = harness({ callTool: async () => { throw new Error("HTTP 500"); } });
  h.send({ id: 1, method: "ui/initialize", params: {} });
  h.send({ id: 2, method: "tools/call", params: { name: "increment" } });
  await h.settle();
  assert.deepEqual(h.posted.at(-1).error, { code: -32603, message: "HTTP 500" });
});

test("a view has at most a few calls running at once", async () => {
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const h = harness({ callTool: () => gate.then(() => ({ content: [] })) });
  h.send({ id: 0, method: "ui/initialize", params: {} });
  for (let i = 1; i <= MAX_CONCURRENT_CALLS + 1; i++) h.send({ id: i, method: "tools/call", params: { name: "slow" } });
  const refused = h.posted.filter((m) => m.error);
  assert.equal(refused.length, 1);
  assert.equal(refused[0].id, MAX_CONCURRENT_CALLS + 1);
  release();
  await h.settle();
  assert.equal(h.posted.filter((m) => m.result && m.id > 0).length, MAX_CONCURRENT_CALLS);
});

test("only http(s) links open, the view stays inline, and unknown requests are refused", () => {
  const h = initialized();
  h.send({ id: 1, method: "ui/open-link", params: { url: "https://example.com/a?b=1" } });
  h.send({ id: 2, method: "ui/open-link", params: { url: "javascript:alert(1)" } });
  h.send({ id: 3, method: "ui/open-link", params: { url: "file:///etc/passwd" } });
  h.send({ id: 4, method: "sampling/createMessage", params: {} });
  h.send({ id: 5, method: "ui/request-display-mode", params: { mode: "fullscreen" } });
  assert.deepEqual(h.opened, ["https://example.com/a?b=1"]);
  assert.deepEqual(h.posted.map((m) => m.error?.code ?? "ok"), ["ok", -32602, -32602, -32601, "ok"]);
  assert.deepEqual(h.posted.at(-1).result, { mode: "inline" });
});

test("ui/message sends the text as the person's next message, one waiting at a time", () => {
  const h = initialized();
  h.send({ id: 1, method: "ui/message", params: { role: "user", content: [] } });
  h.send({ id: 2, method: "ui/message", params: { role: "assistant", content: [{ type: "text", text: "hi" }] } });
  h.send({ id: 3, method: "ui/message", params: { role: "user", content: [{ type: "text", text: "Count to 5" }, { type: "image", data: "x" }] } });
  h.send({ id: 4, method: "ui/message", params: { role: "user", content: [{ type: "text", text: "again" }] } });
  h.sent();
  h.send({ id: 5, method: "ui/message", params: { role: "user", content: [{ type: "text", text: "now" }] } });
  assert.deepEqual(h.messages, ["Count to 5", "now"]);
  assert.deepEqual(h.posted.map((m) => m.error?.code ?? m.result), [-32602, -32602, {}, { isError: true }, {}]);
  assert.equal(messageText({ role: "user", content: [{ type: "text", text: "x".repeat(MAX_MESSAGE_CHARS + 5) }] }).length, MAX_MESSAGE_CHARS);
});

test("resources/read and model context go to the host for the view's own server", async () => {
  const h = initialized();
  h.send({ id: 1, method: "resources/read", params: { uri: "ui://counter/data.json" } });
  h.send({ id: 2, method: "resources/read", params: {} });
  h.send({ id: 3, method: "ui/update-model-context", params: { content: [{ type: "text", text: "count is 5" }], structuredContent: { count: 5 } } });
  h.send({ id: 4, method: "ui/update-model-context", params: { content: "text" } });
  h.send({ id: 5, method: "ui/update-model-context", params: { structuredContent: [1] } });
  await h.settle();
  assert.deepEqual(h.reads, ["ui://counter/data.json"]);
  assert.deepEqual(h.contexts, [[[{ type: "text", text: "count is 5" }], { count: 5 }]]);
  const byId = Object.fromEntries(h.posted.map((m) => [m.id, m.error?.code ?? m.result]));
  assert.deepEqual(byId[1], { contents: [{ uri: "ui://counter/data.json", text: "data" }] });
  assert.deepEqual([byId[2], byId[3], byId[4], byId[5]], [-32602, {}, -32602, -32602]);
});

test("a view shown while its call runs gets the result when it lands, once", () => {
  const running = { ...app, tool_result: undefined };
  const h = initialized({ app: running });
  assert.deepEqual(h.posted, []);
  h.bridge.toolResult({ content: [], structuredContent: { count: 9 } });
  h.bridge.toolResult({ content: [], structuredContent: { count: 10 } });
  h.bridge.toolCancelled("stopped");
  assert.deepEqual(h.posted.map((m) => m.method), ["ui/notifications/tool-result"]);
  assert.deepEqual(h.posted[0].params.structuredContent, { count: 9 });

  const early = harness({ app: running });
  early.bridge.toolCancelled("the call ended without a result");
  early.send({ id: 1, method: "ui/initialize", params: {} });
  early.send({ method: "ui/notifications/initialized" });
  assert.deepEqual(early.posted.slice(1).map((m) => m.method), ["ui/notifications/tool-input", "ui/notifications/tool-cancelled"]);
});

test("anything that is not JSON-RPC 2.0 is ignored", () => {
  const h = harness();
  for (const data of [null, "ui/initialize", [], { method: "ui/initialize", id: 1 },
    { jsonrpc: "1.0", id: 1, method: "ui/initialize" }, { jsonrpc: "2.0", id: {}, method: "ui/initialize" },
    { jsonrpc: "2.0", id: 1, method: "ui/initialize", params: [] }, { jsonrpc: "2.0", id: 1, method: "" },
    { jsonrpc: "2.0", id: 1, result: {} }]) {
    h.bridge.receive(data);
  }
  assert.deepEqual(h.posted, []);
  assert.equal(parseMessage({ jsonrpc: "2.0", method: "ping", id: 3 }).id, 3);
  assert.equal(parseMessage({ jsonrpc: "2.0" }), null);
});

test("the card's height follows the view within bounds", () => {
  const h = initialized();
  for (const height of [240.2, -5, 99999, "300", Number.NaN, undefined]) {
    h.send({ method: "ui/notifications/size-changed", params: { width: 400, height } });
  }
  assert.deepEqual(h.heights, [241, 0, MAX_HEIGHT]);
  assert.equal(clampHeight(Infinity), null);
  assert.ok(FALLBACK_HEIGHT > 0 && FALLBACK_HEIGHT < MAX_HEIGHT);
});

test("context changes reach only an initialized view", () => {
  const h = harness();
  h.bridge.contextChanged({ theme: "dark" });
  assert.deepEqual(h.posted, []);
  const ready = initialized();
  ready.bridge.contextChanged({ theme: "dark" });
  assert.deepEqual(ready.posted, [{ jsonrpc: "2.0", method: "ui/notifications/host-context-changed", params: { theme: "dark" } }]);
});

test("the frame URL carries only the declared domain lists", () => {
  assert.equal(frameSrc(), "/mcp-app-frame");
  assert.equal(frameSrc({}), "/mcp-app-frame");
  const src = frameSrc({ connect_domains: ["https://api.example.com"], other: ["x"], frame_domains: [] });
  assert.equal(src, `/mcp-app-frame?csp=${encodeURIComponent(JSON.stringify({ connect_domains: ["https://api.example.com"] }))}`);
});

test("call arguments and links are parsed defensively", () => {
  assert.deepEqual(toolArguments('{"start":3}'), { start: 3 });
  assert.deepEqual(toolArguments("[1]"), {});
  assert.deepEqual(toolArguments("not json"), {});
  assert.deepEqual(toolArguments(undefined), {});
  assert.equal(openableLink("http://x.test/"), "http://x.test/");
  assert.equal(openableLink("data:text/html,hi"), null);
  assert.equal(openableLink(5), null);
});
