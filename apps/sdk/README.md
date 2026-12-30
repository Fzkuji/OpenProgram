# `@openprogram/sdk` — OpenProgram TypeScript / JavaScript Client SDK

Zero-runtime-dependency TypeScript/JavaScript client SDK for the OpenProgram Worker HTTP and WebSocket protocol. Works on Node 20+, Bun, Edge runtimes, and Next.js using standard Web `fetch`, `WebSocket`, and `AbortSignal`.

Mirrors the Python client SDK ([`openprogram/interfaces/sdk/`](../../openprogram/interfaces/sdk/)) without depending on server internals: conversations created here appear in the App, Web UI, and TUI and use the Worker's configured models, approvals, memory, and workflows.

## Quick Start (English)

```ts
import { OpenProgramClient } from "@openprogram/sdk";

const client = new OpenProgramClient({
  baseUrl: "http://127.0.0.1:18100",
  token: process.env.OPENPROGRAM_TOKEN,
  timeoutMs: 30_000,
});

// 1. Check Worker health
const health = await client.health();
console.log(health.status, health.version);

// 2. Manage sessions
const session = await client.sessions.create({ title: "Release triage" });
const allSessions = await client.sessions.list();

// 3. Stream a turn over WebSocket with typed events & approval handling
const controller = new AbortController();
for await (const event of client.turns.stream("Summarize README.md", {
  sessionId: session.id,
  signal: controller.signal,
})) {
  switch (event.type) {
    case "thinking_delta":
      process.stdout.write(event.text);
      break;
    case "text_delta":
      process.stdout.write(event.text);
      break;
    case "tool_preparing":
      console.log("Preparing tool:", event.tool, event.targetHint);
      break;
    case "tool_use":
      console.log("Tool call:", event.name, event.arguments);
      break;
    case "tool_result":
      console.log("Tool output:", event.output);
      break;
    case "approval_request":
      await event.approve("once");
      break;
    case "done":
      console.log("Final text:", event.result.text);
      break;
    case "error":
      console.error("Turn error:", event.code, event.message);
      break;
  }
}

// 4. Or await the final result directly
const reply = await client.chat.run("List changed files", {
  sessionId: session.id,
  onApproval: async () => "once",
});
console.log(reply.text);

// 5. Inspect approvals, models, agents, memory, and workflows
const pending = await client.approvals.list({ sessionId: session.id });
const models = await client.models.list();
const agents = await client.agents.list();
const hits = await client.memory.search("architecture notes");
const workflows = await client.workflows.list();

client.close();
```

### Error Hierarchy

All errors extend `OpenProgramError` (`code`, `status`, `payload`):

- `AuthError` — HTTP 401/403 or WebSocket auth/scope rejection
- `NotFoundError` — HTTP 404 or missing session/resource
- `RateLimitError` — HTTP 429 (exposes `retryAfterMs`)
- `TimeoutError` — request, handshake, or turn deadline exceeded
- `ConnectionError` — network failure or dropped WebSocket after bounded reconnect attempts
- `TurnRefusedError` / `TurnFailedError` / `CommandRejectedError` — turn admission, execution, or control failures

---

## 快速开始（中文）

`@openprogram/sdk` 是面向 OpenProgram Worker HTTP 与 WebSocket 协议的零运行时依赖 TypeScript/JavaScript 客户端 SDK，基于标准 Web `fetch`、`WebSocket` 与 `AbortSignal`，兼容 Node 20+、Bun、Edge 运行时及 Next.js。

- **客户端配置**：`new OpenProgramClient({ baseUrl, token, timeoutMs, headers, fetch, WebSocket, reconnect })`，支持自定义注入 `fetch` 与 `WebSocket` 工厂以便测试或跨运行时适配。
- **对话管理（`client.sessions`）**：`list()`、`get(id)`、`create(...)`、`delete(id)`、`archive(id)`、`unarchive(id)`、`messages(id)`、`fork(id, ...)`、`rewind(id, ...)`。
- **流式与非流式运行（`client.turns` / `client.chat`）**：
  - `run(prompt, options)` 直接等待最终 `TurnResult`，支持 `onText`、`onApproval`、`onQuestion` 回调；
  - `stream(prompt, options)` 返回 `AsyncIterable<TurnEvent>`，完整覆盖 `turn_started`、`status`、`thinking_delta`、`text_delta`、`tool_preparing`、`tool_use`、`tool_result`、`approval_request`、`question`、`usage`、`done`、`error`，支持 `AbortSignal` 取消及有界退避重连。
- **审批、模型、Agent、记忆与工作流**：
  - `client.approvals`: `list()`、`respond(waitId, decision)`、`approve()`、`deny()`
  - `client.models`: `list()`、`listEnabled()`、`listActive()`、`set()`、`routingHealth()`
  - `client.agents`: `list()`、`get()`、`create()`、`update()`、`setDefault()`、`delete()`
  - `client.memory`: `add()`、`list()`、`get()`、`update()`、`delete()`、`search()`、`queryGraph()`、`consolidate()`
  - `client.workflows`: `list()`、`run()`、`listRuns()`、`signalRun()`、`queryRun()`、`forkRun()`、`cancelRun()`、`streamRun()`、`listDeadLetters()`、`replayDeadLetter()`

## Build & Verification

```bash
npm run typecheck --workspace apps/sdk
npm run build --workspace apps/sdk
npm test --workspace apps/sdk
```
