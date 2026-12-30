import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import {
  AuthError,
  CommandRejectedError,
  ConnectionError,
  NotFoundError,
  OpenProgramClient,
  OpenProgramError,
  RateLimitError,
  TimeoutError,
  TurnFailedError,
  TurnRefusedError,
  WorkerSocket,
} from "../dist/esm/index.js";
import { createMockWorker } from "./mock-worker.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);

describe("@openprogram/sdk package & packaging contracts", () => {
  it("declares zero runtime dependencies and supports both ESM and CJS entrypoints", () => {
    const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, "../package.json"), "utf8"));
    assert.equal(pkg.name, "@openprogram/sdk");
    assert.equal(pkg.dependencies, undefined);

    const cjs = require("../dist/cjs/index.js");
    assert.equal(typeof cjs.OpenProgramClient, "function");
    assert.equal(typeof cjs.AuthError, "function");
    assert.equal(typeof cjs.NotFoundError, "function");
    assert.equal(typeof cjs.RateLimitError, "function");
    assert.equal(typeof cjs.TimeoutError, "function");
    assert.equal(typeof cjs.ConnectionError, "function");
  });

  it("supports injectable fetch and WebSocket factory", async () => {
    const fetchCalls = [];
    const customFetch = async (url, init) => {
      fetchCalls.push({ url: String(url), headers: Object.fromEntries(new Headers(init?.headers).entries()) });
      return new Response(JSON.stringify({ status: "ok", version: "custom-1.0" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    };

    const wsFactoryCalls = [];
    const customWsFactory = (url, options) => {
      wsFactoryCalls.push({ url, options });
      const listeners = new Map();
      const sock = {
        readyState: 1,
        send() {},
        close() {
          sock.readyState = 3;
        },
        addEventListener(type, fn) {
          if (!listeners.has(type)) listeners.set(type, new Set());
          listeners.get(type).add(fn);
          if (type === "open") {
            queueMicrotask(() => fn());
          }
          if (type === "message") {
            queueMicrotask(() =>
              fn({
                data: JSON.stringify({
                  type: "worker_capabilities",
                  data: { cancel_by_request: true },
                  server: { name: "custom-worker", version: "9.9.9", protocol: 2, capabilities: ["cancel_by_request"] },
                }),
              }),
            );
          }
        },
        removeEventListener(type, fn) {
          listeners.get(type)?.delete(fn);
        },
      };
      return sock;
    };

    const client = new OpenProgramClient({
      baseUrl: "https://worker.example.test/",
      token: "injected-tok",
      headers: { "X-Custom-App": "unit-suite" },
      fetch: customFetch,
      WebSocket: customWsFactory,
    });

    const health = await client.health();
    assert.equal(health.status, "ok");
    assert.equal(health.version, "custom-1.0");
    assert.equal(fetchCalls[0].url, "https://worker.example.test/healthz");
    assert.equal(fetchCalls[0].headers.authorization, "Bearer injected-tok");
    assert.equal(fetchCalls[0].headers["x-custom-app"], "unit-suite");

    const server = await client.connect();
    assert.equal(server?.name, "custom-worker");
    assert.equal(wsFactoryCalls.length, 1);
    assert.equal(wsFactoryCalls[0].url, "wss://worker.example.test/ws");
    assert.equal(wsFactoryCalls[0].options.headers.Authorization, "Bearer injected-tok");
    assert.equal(wsFactoryCalls[0].options.headers["X-Custom-App"], "unit-suite");

    await client[Symbol.asyncDispose]();
  });
});

describe("@openprogram/sdk REST CRUD, sessions, fork & rewind", () => {
  it("performs health check, auth header forwarding, sessions CRUD, messages (with fragment reassembly), fork, and rewind", async () => {
    const worker = await createMockWorker();
    const client = new OpenProgramClient({
      baseUrl: worker.baseUrl,
      token: worker.token,
      headers: { "X-Trace-Client": "sdk-test" },
    });

    try {
      const health = await client.health();
      assert.equal(health.status, "ok");
      assert.equal(health.version, "1.18.0-test");

      // List existing sessions
      const initial = await client.sessions.list();
      assert.equal(initial.length, 1);
      assert.equal(initial[0].id, "sess_existing");

      // Verify Authorization + custom headers arrived
      const listReq = worker.state.requests.find((r) => r.path === "/api/sessions/cross/list");
      assert.equal(listReq.headers.authorization, `Bearer ${worker.token}`);
      assert.equal(listReq.headers["x-trace-client"], "sdk-test");

      // Create -> Get -> Archive -> Unarchive -> Delete
      const created = await client.sessions.create({
        title: "SDK Created",
        agent: "main",
        model: "openai/gpt-5",
      });
      assert.ok(created.id.startsWith("local_"));
      assert.equal(created.title, "SDK Created");

      const fetched = await client.sessions.get(created.id);
      assert.equal(fetched.id, created.id);

      const arch = await client.sessions.archive(created.id);
      assert.equal(arch.archived, true);
      const unarch = await client.sessions.unarchive(created.id);
      assert.equal(unarch.archived, false);

      // Messages via WS load_session with history_fragment reassembly
      worker.state.fragmentSessionLoad = true;
      const msgs = await client.sessions.messages("sess_existing");
      assert.equal(msgs.length, 2);
      assert.equal(msgs[0].role, "user");
      assert.equal(msgs[0].text, "Hello");
      assert.equal(msgs[1].role, "assistant");
      assert.equal(msgs[1].text, "Hi there!");

      // Read HTTP transcript
      const transcript = await client.sessions.readTranscript("sess_existing");
      assert.equal(transcript.ok, true);
      assert.match(transcript.transcript ?? "", /Hi there!/);

      // Missing session messages -> NotFoundError
      await assert.rejects(
        () => client.sessions.messages("nonexistent_sess"),
        (err) => err instanceof NotFoundError && err.code === "session_not_found",
      );

      // Fork in-place & fork into new session
      const inPlaceFork = await client.sessions.fork("sess_existing", { msgId: "m1" });
      assert.equal(inPlaceFork.headId, "m1");
      assert.equal(inPlaceFork.previousHeadId, "m2");

      const branched = await client.sessions.fork("sess_existing", {
        msgId: "m1",
        newSession: true,
        title: "Copy",
      });
      assert.equal(branched.ok, true);
      assert.ok(branched.newSessionId?.startsWith("local_branch_"));

      // Rewind (auto-fetching rewind_plan when planHash omitted) + undo/redo
      const points = await client.sessions.rewindPoints("sess_existing");
      assert.equal(points[0].msgId, "m1");

      const rewound = await client.sessions.rewind("sess_existing", {
        msgId: "m1",
        mode: "code_and_conversation",
      });
      assert.equal(rewound.status, "committed");
      assert.equal(rewound.newHeadId, "m1");
      assert.deepEqual(rewound.restoredPaths, ["README.md"]);

      const undone = await client.sessions.rewindUndo("sess_existing");
      assert.equal(undone.new_head_id, "m2");
      const redone = await client.sessions.rewindRedo("sess_existing");
      assert.equal(redone.new_head_id, "m1");

      // Delete created session, then confirm get() raises NotFoundError
      const del = await client.sessions.delete(created.id);
      assert.equal(del.deleted, true);
      await assert.rejects(
        () => client.sessions.get(created.id),
        (err) => err instanceof NotFoundError,
      );
    } finally {
      client.close();
      await worker.close();
    }
  });
});

describe("@openprogram/sdk streaming turns, approvals, cancellation & reconnect", () => {
  it("streams thinking_delta, tool_preparing, tool_use (deduped), tool_result, text_delta, usage, and done", async () => {
    const worker = await createMockWorker();
    const client = new OpenProgramClient({ baseUrl: worker.baseUrl, token: worker.token });

    worker.state.chatScenario = (conn, cmd, nextSeq) => {
      const sid = cmd.session_id;
      const execId = "exec_stream_1";
      const msgId = "msg_1";

      conn.sendJson({
        type: "chat_ack",
        seq: nextSeq(),
        data: {
          session_id: sid,
          client_request_id: cmd.client_request_id,
          execution_id: execId,
          msg_id: msgId,
          reply_id: "msg_1_reply",
          status_version: 1,
          permission_mode: "ask",
        },
      });
      conn.sendJson({
        type: "execution.updated",
        seq: nextSeq(),
        execution: { execution_id: execId, session_id: sid, status: "running", status_version: 2 },
      });
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "stream_event",
          session_id: sid,
          execution_id: execId,
          msg_id: msgId,
          event: { type: "thinking", text: "Planning tool call..." },
        },
      });
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "stream_event",
          session_id: sid,
          execution_id: execId,
          msg_id: msgId,
          event: {
            type: "tool_preparing",
            tool_call_id: "tc_1",
            tool: "read",
            phase: "preparing",
            target_hint: "README.md",
            bytes: 120,
            lines: 5,
          },
        },
      });
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "stream_event",
          session_id: sid,
          execution_id: execId,
          msg_id: msgId,
          event: {
            type: "tool_use",
            tool_call_id: "tc_1",
            tool: "read",
            input: JSON.stringify({ path: "README.md" }),
          },
        },
      });
      // Duplicate tool_use (as emitted after wait resume) should be deduplicated
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "stream_event",
          session_id: sid,
          execution_id: execId,
          msg_id: msgId,
          event: {
            type: "tool_use",
            tool_call_id: "tc_1",
            tool: "read",
            input: JSON.stringify({ path: "README.md" }),
          },
        },
      });
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "stream_event",
          session_id: sid,
          execution_id: execId,
          msg_id: msgId,
          event: {
            type: "tool_result",
            tool_call_id: "tc_1",
            tool: "read",
            result: "# OpenProgram",
            is_error: false,
          },
        },
      });
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "stream_event",
          session_id: sid,
          execution_id: execId,
          msg_id: msgId,
          event: { type: "text", text: "Hello " },
        },
      });
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "stream_event",
          session_id: sid,
          execution_id: execId,
          msg_id: msgId,
          event: { type: "text", text: "world!" },
        },
      });
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "result",
          session_id: sid,
          execution_id: execId,
          msg_id: msgId,
          content: "Hello world!",
          structured_output: { summary: "ok" },
          usage: {
            input_tokens: 100,
            output_tokens: 25,
            cache_read_tokens: 10,
            cache_write_tokens: 5,
            provider_request_count: 2,
          },
        },
      });
    };

    try {
      const events = [];
      const stream = client.turns.stream("Read README.md", {
        sessionId: "sess_existing",
        model: "openai/gpt-5",
      });
      for await (const ev of stream) {
        events.push(ev);
      }
      const result = await stream.result();

      assert.deepEqual(
        events.map((e) => e.type),
        [
          "turn_started",
          "status",
          "thinking_delta",
          "tool_preparing",
          "tool_use",
          "tool_result",
          "text_delta",
          "text_delta",
          "usage",
          "done",
        ],
      );
      assert.equal(events[2].text, "Planning tool call...");
      assert.equal(events[3].targetHint, "README.md");
      assert.deepEqual(events[4].arguments, { path: "README.md" });
      assert.equal(events[5].output, "# OpenProgram");
      assert.equal(result.text, "Hello world!");
      assert.deepEqual(result.structuredOutput, { summary: "ok" });
      assert.equal(result.toolCalls.length, 1);
      assert.deepEqual(result.usage, {
        inputTokens: 100,
        outputTokens: 25,
        cacheReadTokens: 10,
        cacheWriteTokens: 5,
        requests: 2,
      });
    } finally {
      client.close();
      await worker.close();
    }
  });

  it("handles interactive approval_request and question round-trips in stream() and chat.run()", async () => {
    const worker = await createMockWorker();
    const client = new OpenProgramClient({ baseUrl: worker.baseUrl, token: worker.token });

    const seenCommands = [];
    worker.state.onExecutionCommand = (conn, cmd, nextSeq) => {
      seenCommands.push(cmd);
      conn.sendJson({
        type: "execution.command.updated",
        seq: nextSeq(),
        command: {
          command_id: cmd.command_id,
          execution_id: cmd.execution_id,
          status: "applied",
          result_version: (cmd.expected_version ?? 0) + 1,
          rejection_code: null,
        },
      });

      if (cmd.action === "execution.wait.answer" && cmd.payload?.wait_id === "w_approve") {
        // After approval, ask a protected secure_input form (must auto-decline in run())
        conn.sendJson({
          type: "question.asked",
          seq: nextSeq(),
          data: {
            id: "w_secret",
            session_id: "sess_existing",
            kind: "secure_input",
            execution_id: cmd.execution_id,
            wait_generation: 2,
            expected_version: 3,
            prompt: "Enter password",
            options: [],
            multi: false,
            allow_custom: false,
            detail: "",
            schema: {},
            questions: [],
          },
        });
      } else if (cmd.action === "execution.wait.decline" && cmd.payload?.wait_id === "w_secret") {
        conn.sendJson({
          type: "chat_response",
          seq: nextSeq(),
          data: {
            type: "result",
            session_id: "sess_existing",
            execution_id: cmd.execution_id,
            msg_id: "msg_app",
            content: "Approved and completed",
          },
        });
      }
    };

    worker.state.chatScenario = (conn, cmd, nextSeq) => {
      conn.sendJson({
        type: "chat_ack",
        seq: nextSeq(),
        data: {
          session_id: cmd.session_id,
          client_request_id: cmd.client_request_id,
          execution_id: "exec_approval",
          msg_id: "msg_app",
          status_version: 1,
        },
      });
      conn.sendJson({
        type: "question.asked",
        seq: nextSeq(),
        data: {
          id: "w_approve",
          session_id: cmd.session_id,
          kind: "approval",
          execution_id: "exec_approval",
          wait_generation: 1,
          expected_version: 2,
          tool: "bash",
          args: { command: "ls" },
          prompt: "Allow bash?",
          reason: "Inspect directory",
          detail: "bash: ls",
          risk_level: "low",
          allowed_scopes: ["once", "session"],
        },
      });
    };

    try {
      let approvalSeen = null;
      let questionHandlerCalled = false;
      const result = await client.chat.run("Run ls", {
        sessionId: "sess_existing",
        onApproval: async (req) => {
          approvalSeen = req;
          return "session";
        },
        onQuestion: async () => {
          questionHandlerCalled = true;
          return "should-not-answer-secure-input";
        },
      });

      assert.equal(result.text, "Approved and completed");
      assert.equal(approvalSeen?.tool, "bash");
      assert.deepEqual(approvalSeen?.scopes, ["once", "session"]);
      assert.equal(questionHandlerCalled, false);
      assert.equal(seenCommands[0].action, "execution.wait.answer");
      assert.deepEqual(seenCommands[0].payload, {
        wait_id: "w_approve",
        generation: 1,
        answer: { answer: "approve", scope: "session" },
      });
      assert.equal(seenCommands[1].action, "execution.wait.decline");
      assert.equal(seenCommands[1].payload.wait_id, "w_secret");
    } finally {
      client.close();
      await worker.close();
    }
  });

  it("cancels an in-flight turn on AbortSignal and sends execution.cancel", async () => {
    const worker = await createMockWorker();
    const client = new OpenProgramClient({ baseUrl: worker.baseUrl, token: worker.token });

    const cancelCommands = [];
    worker.state.onExecutionCommand = (conn, cmd, nextSeq) => {
      if (cmd.action === "execution.cancel") {
        cancelCommands.push(cmd);
      }
      conn.sendJson({
        type: "execution.command.updated",
        seq: nextSeq(),
        command: {
          command_id: cmd.command_id,
          execution_id: cmd.execution_id,
          status: "applied",
          result_version: 2,
          rejection_code: null,
        },
      });
    };

    worker.state.chatScenario = (conn, cmd, nextSeq) => {
      conn.sendJson({
        type: "chat_ack",
        seq: nextSeq(),
        data: {
          session_id: cmd.session_id,
          client_request_id: cmd.client_request_id,
          execution_id: "exec_abort_1",
          msg_id: "msg_abort_1",
          status_version: 1,
        },
      });
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "stream_event",
          session_id: cmd.session_id,
          execution_id: "exec_abort_1",
          msg_id: "msg_abort_1",
          event: { type: "text", text: "partial..." },
        },
      });
    };

    try {
      const controller = new AbortController();
      const seen = [];
      await assert.rejects(async () => {
        for await (const ev of client.turns.stream("Long task", {
          sessionId: "sess_existing",
          signal: controller.signal,
        })) {
          seen.push(ev.type);
          if (ev.type === "text_delta") {
            controller.abort(new Error("user cancelled"));
          }
        }
      }, /user cancelled/);

      // Allow the best-effort cancel command to arrive on the server
      await new Promise((r) => setTimeout(r, 40));
      assert.deepEqual(seen, ["turn_started", "text_delta"]);
      assert.equal(cancelCommands.length, 1);
      assert.equal(cancelCommands[0].execution_id, "exec_abort_1");
    } finally {
      client.close();
      await worker.close();
    }
  });

  it("recovers seamlessly from a mid-turn WebSocket drop via bounded reconnect & replay", async () => {
    const worker = await createMockWorker();
    const sleepDelays = [];
    const client = new OpenProgramClient({
      baseUrl: worker.baseUrl,
      token: worker.token,
      reconnect: {
        enabled: true,
        maxAttempts: 3,
        baseDelayMs: 10,
        maxDelayMs: 50,
        sleep: async (ms) => {
          sleepDelays.push(ms);
        },
      },
    });

    worker.state.chatScenario = (conn, cmd, nextSeq) => {
      const sid = cmd.session_id;
      conn.sendJson({
        type: "chat_ack",
        seq: nextSeq(),
        data: {
          session_id: sid,
          client_request_id: cmd.client_request_id,
          execution_id: "exec_reconn",
          msg_id: "msg_reconn",
          status_version: 1,
        },
      });
      conn.sendJson({
        type: "chat_response",
        seq: nextSeq(),
        data: {
          type: "stream_event",
          session_id: sid,
          execution_id: "exec_reconn",
          msg_id: "msg_reconn",
          event: { type: "text", text: "Part 1 " },
        },
      });
      // Drop the socket right after first delta
      setTimeout(() => conn.drop(), 15);
    };

    worker.state.onReplayFrames = (conn) => {
      // Emit the real Worker `frames_replayed` envelope (JSON-stringified payloads),
      // including an already-seen duplicate seq (2) and out-of-order seqs (100 before 99).
      const duplicateFrame = {
        type: "chat_response",
        seq: 2,
        data: {
          type: "stream_event",
          session_id: "sess_existing",
          execution_id: "exec_reconn",
          msg_id: "msg_reconn",
          event: { type: "text", text: "Part 1 " },
        },
      };
      const part2Frame = {
        type: "chat_response",
        seq: 99,
        data: {
          type: "stream_event",
          session_id: "sess_existing",
          execution_id: "exec_reconn",
          msg_id: "msg_reconn",
          event: { type: "text", text: "Part 2" },
        },
      };
      const resultFrame = {
        type: "chat_response",
        seq: 100,
        data: {
          type: "result",
          session_id: "sess_existing",
          execution_id: "exec_reconn",
          msg_id: "msg_reconn",
          content: "Part 1 Part 2",
        },
      };
      conn.sendJson({
        type: "frames_replayed",
        data: {
          frames: [
            { seq: 2, session_id: "sess_existing", payload: JSON.stringify(duplicateFrame) },
            { seq: 100, session_id: "sess_existing", payload: JSON.stringify(resultFrame) },
            { seq: 99, session_id: "sess_existing", payload: JSON.stringify(part2Frame) },
          ],
          oldest_seq: 2,
          latest_seq: 100,
          truncated: false,
          sync_required: false,
        },
      });
    };

    try {
      const deltas = [];
      const res = await client.turns.run("Survive drop", {
        sessionId: "sess_existing",
        onText: (t) => deltas.push(t),
      });
      assert.equal(res.text, "Part 1 Part 2");
      assert.deepEqual(deltas, ["Part 1 ", "Part 2"]);
      assert.equal(sleepDelays.length, 1);
      assert.ok(worker.state.pendingReplayAfterSeq.length >= 1);
    } finally {
      client.close();
      await worker.close();
    }
  });

  it("stops retrying after bounded maxAttempts and surfaces ConnectionError with executionId", async () => {
    const worker = await createMockWorker();
    const sleepDelays = [];
    const client = new OpenProgramClient({
      baseUrl: worker.baseUrl,
      token: worker.token,
      reconnect: {
        enabled: true,
        maxAttempts: 2,
        baseDelayMs: 5,
        maxDelayMs: 20,
        sleep: async (ms) => {
          sleepDelays.push(ms);
        },
      },
    });

    worker.state.chatScenario = (conn, cmd, nextSeq) => {
      conn.sendJson({
        type: "chat_ack",
        seq: nextSeq(),
        data: {
          session_id: cmd.session_id,
          client_request_id: cmd.client_request_id,
          execution_id: "exec_fail_reconn",
          msg_id: "msg_fail",
          status_version: 1,
        },
      });
      worker.state.rejectWsUpgrades = true;
      setTimeout(() => conn.drop(), 10);
    };

    try {
      await assert.rejects(
        () => client.turns.run("Drop forever", { sessionId: "sess_existing" }),
        (err) => err instanceof ConnectionError && err.executionId === "exec_fail_reconn",
      );
      assert.deepEqual(sleepDelays, [5, 10]);
    } finally {
      client.close();
      await worker.close();
    }
  });
});

describe("@openprogram/sdk approvals, models, agents, memory & workflows", () => {
  it("covers all typed Worker REST & SSE resource namespaces", async () => {
    const worker = await createMockWorker();
    const client = new OpenProgramClient({ baseUrl: worker.baseUrl, token: worker.token });

    try {
      // Approvals
      const pending = await client.approvals.list();
      assert.equal(pending.length, 1);
      assert.equal(pending[0].waitId, "wait_1");
      const tokens = await client.approvals.issueTokens("wait_1", { scope: "once" });
      assert.equal(tokens.wait_id, "wait_1");
      const decided = await client.approvals.respond("wait_1", {
        decision: "approve",
        scope: "session",
        reason: "reviewed",
      });
      assert.equal(decided.resolved, true);
      assert.equal(decided.scope, "session");
      assert.equal((await client.approvals.list()).length, 0);

      // Models
      const models = await client.models.list();
      assert.equal(models.length, 2);
      assert.equal(models[0].id, "openai/gpt-5");
      const active = await client.models.listActive();
      assert.equal(active.current, "gpt-5");
      const switched = await client.models.set("anthropic/claude-sonnet-4", {
        sessionId: "sess_existing",
      });
      assert.equal(switched.provider, "anthropic");
      assert.equal(switched.model, "claude-sonnet-4");
      const routingHealth = await client.models.routingHealth();
      assert.equal(routingHealth.status, "healthy");

      // Agents
      const agents = await client.agents.list();
      assert.equal(agents[0].id, "main");
      assert.equal(agents[0].model, "openai/gpt-5");
      const createdAgent = await client.agents.create({
        id: "reviewer",
        name: "Code Reviewer",
        provider: "anthropic",
        modelId: "claude-sonnet-4",
      });
      assert.equal(createdAgent.id, "reviewer");
      const fetchedAgent = await client.agents.get("reviewer");
      assert.equal(fetchedAgent.name, "Code Reviewer");
      const updatedAgent = await client.agents.update("reviewer", { name: "Senior Reviewer" });
      assert.equal(updatedAgent.name, "Senior Reviewer");
      await client.agents.setDefault("reviewer");
      await client.agents.delete("reviewer");

      // Memory
      const addedMem = await client.memory.add("TypeScript SDK has zero dependencies.", {
        tags: ["sdk", "ts"],
      });
      assert.ok(addedMem.id.startsWith("mem_"));
      const memList = await client.memory.list();
      assert.equal(memList.length, 2);
      const gotMem = await client.memory.get(addedMem.id);
      assert.equal(gotMem.content, "TypeScript SDK has zero dependencies.");
      await client.memory.update(addedMem.id, { tags: ["sdk", "verified"] });
      const hits = await client.memory.search("zero dependencies");
      assert.equal(hits.length, 1);
      const graph = await client.memory.queryGraph({ entity: "OpenProgram" });
      assert.ok(Array.isArray(graph.entities));
      const consolidated = await client.memory.consolidate({ dryRun: true });
      assert.equal(consolidated.dry_run, true);
      await client.memory.delete(addedMem.id, { hard: true });

      // Workflows (REST + SSE stream)
      const wfDefs = await client.workflows.list();
      assert.equal(wfDefs[0].name, "release_check");
      const run = await client.workflows.run("release_check", { inputData: { tag: "v1.18.0" } });
      assert.ok(run.executionId.startsWith("wfexec_"));
      const runs = await client.workflows.listRuns();
      assert.equal(runs.length, 1);
      const diagram = await client.workflows.diagram("release_check", { runId: run.executionId });
      assert.deepEqual(diagram.steps, ["build", "test"]);
      const sigRes = await client.workflows.signalRun(run.executionId, "approved", { by: "qa" });
      assert.equal(sigRes.action, "signal");
      const qRes = await client.workflows.queryRun(run.executionId, "progress");
      assert.equal(qRes.action, "query");
      const forkRes = await client.workflows.forkRun(run.executionId, { fromStep: "test" });
      assert.equal(forkRes.action, "fork");
      const cancelRes = await client.workflows.cancelRun(run.executionId, { reason: "done" });
      assert.equal(cancelRes.action, "cancel");

      const sseEvents = [];
      for await (const ev of client.workflows.streamRun(run.executionId)) {
        sseEvents.push(ev);
      }
      assert.equal(sseEvents.length, 2);
      assert.equal(sseEvents[0].event, "step_started");
      assert.deepEqual(sseEvents[0].data, { step: "build" });
      assert.equal(sseEvents[1].event, "workflow_completed");

      const dlq = await client.workflows.listDeadLetters();
      assert.equal(dlq[0].id, "dlq_1");
      const replayed = await client.workflows.replayDeadLetter("dlq_1");
      assert.equal(replayed.replayed, true);
    } finally {
      client.close();
      await worker.close();
    }
  });
});

describe("@openprogram/sdk typed HTTP & WebSocket error handling", () => {
  it("maps HTTP 401, 403, 404, 429, timeout, and network failures to typed error subclasses", async () => {
    const worker = await createMockWorker();
    const badAuthClient = new OpenProgramClient({ baseUrl: worker.baseUrl, token: "wrong-token" });
    const client = new OpenProgramClient({
      baseUrl: worker.baseUrl,
      token: worker.token,
      timeoutMs: 5_000,
    });

    try {
      // 401 -> AuthError
      await assert.rejects(
        () => badAuthClient.sessions.list(),
        (err) => err instanceof AuthError && err instanceof OpenProgramError && err.status === 401,
      );

      // 403 -> AuthError
      await assert.rejects(
        () => client.models.list({ headers: {} }).then(() =>
          client["http"].request({ method: "GET", path: "/api/test/forbidden" }),
        ),
        (err) => err instanceof AuthError && err.status === 403 && err.code === "forbidden",
      );

      // 404 -> NotFoundError
      await assert.rejects(
        () => client.agents.get("does_not_exist"),
        (err) => err instanceof NotFoundError && err.status === 404,
      );

      // 429 -> RateLimitError with Retry-After parsed into ms
      await assert.rejects(
        () => client["http"].request({ method: "GET", path: "/api/test/rate-limit" }),
        (err) => err instanceof RateLimitError && err.status === 429 && err.retryAfterMs === 3000,
      );

      // Timeout -> TimeoutError
      await assert.rejects(
        () => client["http"].request({ method: "GET", path: "/api/test/slow", timeoutMs: 30 }),
        (err) => err instanceof TimeoutError && err.code === "timeout",
      );

      // Unreachable -> ConnectionError
      const offline = new OpenProgramClient({ baseUrl: "http://127.0.0.1:1" });
      await assert.rejects(
        () => offline.health({ timeoutMs: 1_000 }),
        (err) => err instanceof ConnectionError,
      );
      offline.close();
    } finally {
      badAuthClient.close();
      client.close();
      await worker.close();
    }
  });

  it("maps WS auth failure, turn refusal, turn failure, and rejected execution commands", async () => {
    const worker = await createMockWorker();
    const badWsClient = new OpenProgramClient({
      baseUrl: worker.baseUrl,
      token: "invalid-ws-token",
      reconnect: { enabled: true, maxAttempts: 3, baseDelayMs: 5 },
    });

    try {
      await assert.rejects(
        () => badWsClient.connect(),
        (err) => err instanceof AuthError && err.status === 401,
      );
      // Auth rejection must not loop reconnect attempts
      assert.equal(worker.state.wsUpgrades.length, 1);

      const client = new OpenProgramClient({ baseUrl: worker.baseUrl, token: worker.token });

      // 1. Turn refusal before admission -> error event + TurnRefusedError
      worker.state.chatScenario = (conn, cmd, nextSeq) => {
        conn.sendJson({
          type: "chat_response",
          seq: nextSeq(),
          data: {
            type: "error",
            session_id: cmd.session_id,
            client_request_id: cmd.client_request_id,
            code: "session_busy",
            content: "Conversation is busy",
          },
        });
      };

      const refusedEvents = [];
      const refusedStream = client.turns.stream("Busy prompt", { sessionId: "sess_existing" });
      for await (const ev of refusedStream) {
        refusedEvents.push(ev);
      }
      assert.equal(refusedEvents.length, 1);
      assert.equal(refusedEvents[0].type, "error");
      assert.equal(refusedEvents[0].code, "session_busy");
      await assert.rejects(
        () => refusedStream.result(),
        (err) => err instanceof TurnRefusedError && err.code === "session_busy",
      );

      // 2. Turn failure after admission -> error event + TurnFailedError with metadata
      worker.state.chatScenario = (conn, cmd, nextSeq) => {
        conn.sendJson({
          type: "chat_ack",
          seq: nextSeq(),
          data: {
            session_id: cmd.session_id,
            client_request_id: cmd.client_request_id,
            execution_id: "exec_err_1",
            msg_id: "msg_err_1",
            status_version: 1,
          },
        });
        conn.sendJson({
          type: "chat_response",
          seq: nextSeq(),
          data: {
            type: "error",
            session_id: cmd.session_id,
            execution_id: "exec_err_1",
            msg_id: "msg_err_1",
            code: "provider_error",
            content: "Upstream model overloaded",
            reason: "rate_limit",
            retryable: true,
            kind: "transient",
            issues: [{ field: "model", message: "overloaded" }],
          },
        });
      };

      await assert.rejects(
        () => client.turns.run("Fail mid-turn", { sessionId: "sess_existing" }),
        (err) =>
          err instanceof TurnFailedError &&
          err.code === "provider_error" &&
          err.reason === "rate_limit" &&
          err.retryable === true &&
          err.kind === "transient" &&
          err.issues.length === 1,
      );

      // 3. Rejected execution command -> CommandRejectedError
      worker.state.onExecutionCommand = (conn, cmd, nextSeq) => {
        conn.sendJson({
          type: "execution.command.updated",
          seq: nextSeq(),
          command: {
            command_id: cmd.command_id,
            execution_id: cmd.execution_id,
            status: "rejected",
            result_version: 1,
            rejection_code: "stale_version",
          },
        });
      };
      worker.state.chatScenario = (conn, cmd, nextSeq) => {
        conn.sendJson({
          type: "chat_ack",
          seq: nextSeq(),
          data: {
            session_id: cmd.session_id,
            client_request_id: cmd.client_request_id,
            execution_id: "exec_cmd_rej",
            msg_id: "msg_cmd_rej",
            status_version: 1,
          },
        });
      };

      const cmdStream = client.turns.stream("Steer me", { sessionId: "sess_existing" });
      for await (const ev of cmdStream) {
        if (ev.type === "turn_started") {
          await assert.rejects(
            () => cmdStream.steer("new instruction"),
            (err) => err instanceof CommandRejectedError && err.code === "stale_version",
          );
          break;
        }
      }

      client.close();
    } finally {
      badWsClient.close();
      await worker.close();
    }
  });

  it("handles pre-aborted signals, browser WebSocket constructor fallback, early frames, direct tool_preparing, WS forbidden, and explicit rewind planHash", async () => {
    const worker = await createMockWorker();

    // 1. Browser-style strict WebSocket constructor that throws SyntaxError on object 2nd arg
    let browserFallbackArgs = null;
    class StrictBrowserWebSocket {
      readyState = 1;
      constructor(url, protocols) {
        if (protocols && typeof protocols === "object" && !Array.isArray(protocols)) {
          const err = new Error("Failed to construct 'WebSocket': The subprotocol '[object Object]' is invalid.");
          err.name = "SyntaxError";
          throw err;
        }
        browserFallbackArgs = { url, protocols };
      }
      send() {}
      close() {
        this.readyState = 3;
      }
      addEventListener(type, fn) {
        if (type === "open") queueMicrotask(() => fn());
        if (type === "message") {
          queueMicrotask(() =>
            fn({
              data: JSON.stringify({
                type: "worker_capabilities",
                data: {},
                server: { name: "browser-compat", version: "1.0", protocol: 2, capabilities: [] },
              }),
            }),
          );
        }
      }
      removeEventListener() {}
    }

    const browserClient = new OpenProgramClient({
      baseUrl: worker.baseUrl,
      token: worker.token,
      WebSocket: StrictBrowserWebSocket,
    });
    const browserServer = await browserClient.connect();
    assert.equal(browserServer?.name, "browser-compat");
    assert.equal(browserFallbackArgs.protocols, undefined);
    browserClient.close();

    const client = new OpenProgramClient({ baseUrl: worker.baseUrl, token: worker.token });
    try {
      // 2. Pre-aborted AbortSignal makes zero HTTP or WS calls
      const preAborted = new AbortController();
      preAborted.abort(new Error("already aborted"));
      const reqCountBefore = worker.state.requests.length;
      await assert.rejects(
        () => client.sessions.list({ signal: preAborted.signal }),
        /already aborted/,
      );
      assert.equal(worker.state.requests.length, reqCountBefore);

      await assert.rejects(async () => {
        for await (const _ev of client.turns.stream("Never sent", { signal: preAborted.signal })) {
          // should not yield
        }
      }, /already aborted/);

      // 3. Explicit planHash skips /api/chat/rewind_plan
      const beforeRewind = worker.state.requests.length;
      const rw = await client.sessions.rewind("sess_existing", {
        msgId: "m1",
        planHash: "explicit_hash_123",
        mode: "conversation",
      });
      assert.equal(rw.status, "committed");
      const rewindPaths = worker.state.requests.slice(beforeRewind).map((r) => r.path);
      assert.deepEqual(rewindPaths, ["/api/chat/rewind"]);

      // 4. Early frames arriving before chat_ack + direct tool_preparing + top-level tool_preparing + pause/continue
      const controlActions = [];
      worker.state.onExecutionCommand = (conn, cmd, nextSeq) => {
        controlActions.push(cmd.action);
        conn.sendJson({
          type: "execution.command.updated",
          seq: nextSeq(),
          command: {
            command_id: cmd.command_id,
            execution_id: cmd.execution_id,
            status: "applied",
            result_version: (cmd.expected_version ?? 0) + 1,
            rejection_code: null,
          },
        });
      };
      worker.state.chatScenario = (conn, cmd, nextSeq) => {
        const sid = cmd.session_id;
        // Emit execution.updated BEFORE chat_ack to verify early-frame buffering
        conn.sendJson({
          type: "execution.updated",
          seq: nextSeq(),
          execution: { execution_id: "exec_early", session_id: sid, status: "running", status_version: 2 },
        });
        conn.sendJson({
          type: "chat_ack",
          seq: nextSeq(),
          data: {
            session_id: sid,
            client_request_id: cmd.client_request_id,
            execution_id: "exec_early",
            msg_id: "msg_early",
            status_version: 1,
          },
        });
        // Direct chat_response tool_preparing (no msg_id)
        conn.sendJson({
          type: "chat_response",
          seq: nextSeq(),
          data: {
            type: "tool_preparing",
            session_id: sid,
            tool_call_id: "tp_direct",
            tool: "write",
            phase: "preparing",
            target_hint: "src/app.ts",
          },
        });
        // Top-level tool_preparing frame
        conn.sendJson({
          type: "tool_preparing",
          seq: nextSeq(),
          data: {
            session_id: sid,
            tool_call_id: "tp_top",
            tool: "read",
            phase: "speculative_running",
          },
        });
        setTimeout(() => {
          conn.sendJson({
            type: "chat_response",
            seq: nextSeq(),
            data: {
              type: "result",
              session_id: sid,
              execution_id: "exec_early",
              msg_id: "msg_early",
              content: "Done",
            },
          });
        }, 30);
      };

      const stream = client.turns.stream("Early frame test", { sessionId: "sess_existing" });
      const types = [];
      let pausedOnce = false;
      for await (const ev of stream) {
        types.push(ev.type);
        if (ev.type === "turn_started" && !pausedOnce) {
          pausedOnce = true;
          await stream.pause();
          await stream.continueTurn();
        }
      }
      assert.deepEqual(types, [
        "turn_started",
        "status",
        "tool_preparing",
        "tool_preparing",
        "done",
      ]);
      assert.deepEqual(controlActions, ["execution.pause", "execution.continue"]);

      // 5. WS forbidden frame -> error event + AuthError
      worker.state.chatScenario = (conn, cmd) => {
        conn.sendJson({
          type: "error",
          error: "forbidden",
          action: "chat",
          detail: "chat:write scope missing",
          session_id: cmd.session_id,
          client_request_id: cmd.client_request_id,
        });
      };
      const forbiddenStream = client.turns.stream("Forbidden prompt", { sessionId: "sess_existing" });
      const forbiddenEvents = [];
      for await (const ev of forbiddenStream) {
        forbiddenEvents.push(ev);
      }
      assert.equal(forbiddenEvents.length, 1);
      assert.equal(forbiddenEvents[0].type, "error");
      assert.equal(forbiddenEvents[0].code, "forbidden");
      await assert.rejects(
        () => forbiddenStream.result(),
        (err) => err instanceof AuthError && err.status === 403 && err.code === "forbidden",
      );
    } finally {
      client.close();
      await worker.close();
    }
  });
});

describe("@openprogram/sdk adversarial regression checks (items 1-7)", () => {
  it("handles HTTP public_event() replay + completed snapshot content and result_unavailable without turning completed into TurnFailedError", async () => {
    const worker = await createMockWorker();
    const client = new OpenProgramClient({
      baseUrl: worker.baseUrl,
      token: worker.token,
      reconnect: {
        enabled: true,
        maxAttempts: 2,
        baseDelayMs: 5,
        sleep: async () => {},
      },
    });

    try {
      // Case 1: reconnect HTTP replay returns public_event() + completed snapshot with content
      worker.state.onReplayFrames = (conn) => {
        conn.sendJson({
          type: "frames_replayed",
          data: { frames: [], oldest_seq: 0, latest_seq: 0, truncated: true, sync_required: true },
        });
      };
      worker.state.executionReplayEvents.set("exec_snap_done", {
        execution_id: "exec_snap_done",
        event_cursor: { execution_id: "exec_snap_done", next_sequence: 4, snapshot_status_version: 3 },
        snapshot: {
          execution_id: "exec_snap_done",
          session_id: "sess_existing",
          status: "completed",
          status_version: 3,
          content: "Recovered from snapshot",
        },
        events: [
          {
            sequence: 3,
            execution_id: "exec_snap_done",
            kind: "execution.status_changed",
            execution_version: 3,
            command_id: null,
            payload: { to_status: "completed" },
          },
        ],
      });
      worker.state.chatScenario = (conn, cmd, nextSeq) => {
        conn.sendJson({
          type: "chat_ack",
          seq: nextSeq(),
          data: {
            session_id: cmd.session_id,
            client_request_id: cmd.client_request_id,
            execution_id: "exec_snap_done",
            msg_id: "msg_snap_done",
            status_version: 1,
          },
        });
        setTimeout(() => conn.drop(), 10);
      };

      const res = await client.turns.run("Recover snapshot", { sessionId: "sess_existing" });
      assert.equal(res.status, "completed");
      assert.equal(res.text, "Recovered from snapshot");

      // Case 2: completed status without result frame or snapshot content -> result_unavailable (NOT TurnFailedError)
      worker.state.chatScenario = (conn, cmd, nextSeq) => {
        conn.sendJson({
          type: "chat_ack",
          seq: nextSeq(),
          data: {
            session_id: cmd.session_id,
            client_request_id: cmd.client_request_id,
            execution_id: "exec_no_res",
            msg_id: "msg_no_res",
            status_version: 1,
          },
        });
        conn.sendJson({
          type: "execution.updated",
          seq: nextSeq(),
          execution: {
            execution_id: "exec_no_res",
            session_id: cmd.session_id,
            status: "completed",
            status_version: 2,
          },
        });
      };

      await assert.rejects(
        () => client.turns.run("No result frame", { sessionId: "sess_existing" }),
        (err) =>
          err instanceof OpenProgramError &&
          !(err instanceof TurnFailedError) &&
          err.code === "result_unavailable",
      );
    } finally {
      client.close();
      await worker.close();
    }
  });

  it("never reopens a closed socket waiting on reconnectPromise and isolates concurrent connect() AbortSignals", async () => {
    let createdSockets = 0;
    let releaseSleep = null;
    const sockets = [];

    const controllableWsFactory = () => {
      createdSockets += 1;
      const listeners = new Map();
      const sock = {
        readyState: 0,
        send() {},
        close() {
          sock.readyState = 3;
        },
        emit(type, payload) {
          for (const fn of [...(listeners.get(type) ?? [])]) fn(payload);
        },
        addEventListener(type, fn) {
          if (!listeners.has(type)) listeners.set(type, new Set());
          listeners.get(type).add(fn);
        },
        removeEventListener(type, fn) {
          listeners.get(type)?.delete(fn);
        },
      };
      sockets.push(sock);
      return sock;
    };

    // Part A: close() while connect() awaits reconnectPromise must NOT reopen
    const socketA = new WorkerSocket({
      baseUrl: "http://127.0.0.1:18100",
      WebSocket: controllableWsFactory,
      reconnect: {
        enabled: true,
        maxAttempts: 3,
        baseDelayMs: 50,
        sleep: (_ms, sig) =>
          new Promise((resolve, reject) => {
            releaseSleep = resolve;
            sig?.addEventListener("abort", () => reject(new Error("sleep aborted")), { once: true });
          }),
      },
    });

    const pOpen = socketA.connect();
    sockets[0].readyState = 1;
    sockets[0].emit("open");
    sockets[0].emit("message", {
      data: JSON.stringify({
        type: "worker_capabilities",
        data: {},
        server: { name: "test", version: "1", protocol: 2, capabilities: [] },
      }),
    });
    await pOpen;
    assert.equal(createdSockets, 1);

    // Drop active socket to enter reconnectPromise
    sockets[0].readyState = 3;
    sockets[0].emit("close", { code: 1006, reason: "drop" });
    const pendingConnect = socketA.connect();
    socketA.close();
    releaseSleep?.();
    await assert.rejects(() => pendingConnect, (err) => err instanceof ConnectionError);
    assert.equal(createdSockets, 1);

    // Part B: concurrent connect(signalA) + connect(signalB) isolation
    const socketB = new WorkerSocket({
      baseUrl: "http://127.0.0.1:18100",
      WebSocket: controllableWsFactory,
    });
    const ctrl1 = new AbortController();
    const ctrl2 = new AbortController();
    const c1 = socketB.connect(ctrl1.signal);
    const c2 = socketB.connect(ctrl2.signal);
    ctrl1.abort(new Error("caller-1-abort"));
    await assert.rejects(() => c1, /caller-1-abort/);

    // Complete handshake: caller 2 must still succeed!
    const liveSock = sockets[sockets.length - 1];
    liveSock.readyState = 1;
    liveSock.emit("open");
    liveSock.emit("message", {
      data: JSON.stringify({
        type: "worker_capabilities",
        data: {},
        server: { name: "test", version: "1", protocol: 2, capabilities: [] },
      }),
    });
    await c2;
    assert.equal(socketB.isOpen, true);
    socketB.close();

    // Also verify aborting the second caller while first caller stays pending works
    const socketC = new WorkerSocket({
      baseUrl: "http://127.0.0.1:18100",
      WebSocket: controllableWsFactory,
    });
    const ctrl3 = new AbortController();
    const ctrl4 = new AbortController();
    const c3 = socketC.connect(ctrl3.signal);
    const c4 = socketC.connect(ctrl4.signal);
    ctrl4.abort(new Error("caller-2-abort"));
    await assert.rejects(() => c4, /caller-2-abort/);
    const sock3 = sockets[sockets.length - 1];
    sock3.readyState = 1;
    sock3.emit("open");
    sock3.emit("message", {
      data: JSON.stringify({
        type: "worker_capabilities",
        data: {},
        server: { name: "test", version: "1", protocol: 2, capabilities: [] },
      }),
    });
    await c3;
    socketC.close();
  });

  it("synchronously binds socket on worker_capabilities so immediate message + close are never dropped", async () => {
    const listeners = new Map();
    const sock = {
      readyState: 1,
      send() {},
      close() {
        sock.readyState = 3;
      },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, new Set());
        listeners.get(type).add(fn);
      },
      removeEventListener(type, fn) {
        listeners.get(type)?.delete(fn);
      },
    };
    const emit = (type, payload) => {
      for (const fn of [...(listeners.get(type) ?? [])]) fn(payload);
    };

    const ws = new WorkerSocket({
      baseUrl: "http://127.0.0.1:18100",
      WebSocket: () => sock,
      reconnect: { enabled: false },
    });
    const received = [];
    ws.listen((f) => {
      received.push(f);
      return true;
    });

    const p = ws.connect();
    emit("open");
    // Emit ready frame, a numbered frame, AND close back-to-back synchronously!
    emit("message", {
      data: JSON.stringify({
        type: "worker_capabilities",
        data: { cancel_by_request: true },
        server: { name: "sync-test", version: "1", protocol: 2, capabilities: ["cancel_by_request"] },
      }),
    });
    emit("message", {
      data: JSON.stringify({ type: "ping_event", seq: 7 }),
    });
    sock.readyState = 3;
    emit("close", { code: 1006, reason: "immediate drop" });

    await p;
    assert.equal(ws.lastSeq, 7);
    assert.equal(ws.isOpen, false);
    assert.ok(received.some((f) => f.type === "ping_event" && f.seq === 7));
    ws.close();
  });

  it("dispatches cancel when stream.cancel() is called before chat_ack without caching a no-op", async () => {
    const worker = await createMockWorker();
    // Worker without cancel_by_request so pre-ack cancel must defer until chat_ack
    worker.state.capabilitiesOverride = { error_kind: true };
    const client = new OpenProgramClient({ baseUrl: worker.baseUrl, token: worker.token });

    const cancelCommands = [];
    worker.state.onExecutionCommand = (conn, cmd, nextSeq) => {
      if (cmd.action === "execution.cancel") {
        cancelCommands.push(cmd);
        conn.sendJson({
          type: "execution.command.updated",
          seq: nextSeq(),
          command: {
            command_id: cmd.command_id,
            execution_id: cmd.execution_id,
            status: "applied",
            result_version: 2,
            rejection_code: null,
          },
        });
        conn.sendJson({
          type: "chat_response",
          seq: nextSeq(),
          data: {
            type: "cancelled",
            session_id: "sess_existing",
            execution_id: cmd.execution_id,
            msg_id: "msg_early_cancel",
          },
        });
      }
    };
    worker.state.chatScenario = (conn, cmd, nextSeq) => {
      // Delay chat_ack slightly so cancel() happens while awaiting admission
      setTimeout(() => {
        conn.sendJson({
          type: "chat_ack",
          seq: nextSeq(),
          data: {
            session_id: cmd.session_id,
            client_request_id: cmd.client_request_id,
            execution_id: "exec_early_cancel",
            msg_id: "msg_early_cancel",
            status_version: 1,
          },
        });
      }, 25);
    };

    try {
      // Cancel BEFORE connect() / chat send: cancels immediately with 0 chat commands sent
      const earlyStream = client.turns.stream("Never sent before connect", { sessionId: "sess_existing" });
      await earlyStream.cancel();
      const earlyRes = await earlyStream.result();
      assert.equal(earlyRes.status, "cancelled");
      assert.equal(worker.state.wsCommands.filter((c) => c.action === "chat").length, 0);

      await client.connect();
      const stream = client.turns.stream("Cancel before ack", { sessionId: "sess_existing" });
      // Wait 5ms so `chat` is sent, then cancel BEFORE `chat_ack` arrives
      await new Promise((r) => setTimeout(r, 5));
      await stream.cancel();
      const result = await stream.result();
      assert.equal(result.status, "cancelled");
      assert.equal(cancelCommands.length, 1);
      assert.equal(cancelCommands[0].execution_id, "exec_early_cancel");
    } finally {
      client.close();
      await worker.close();
    }
  });

  it("normalizes Origin without path prefix, dedups WS headers case-insensitively, rejects query/hash baseUrl, and matches real REST contracts", async () => {
    // baseUrl query/hash validation
    assert.throws(
      () => new OpenProgramClient({ baseUrl: "http://127.0.0.1:18100?x=1" }),
      (err) => err instanceof OpenProgramError && err.code === "invalid_base_url",
    );
    assert.throws(
      () => new OpenProgramClient({ baseUrl: "http://127.0.0.1:18100#frag" }),
      (err) => err instanceof OpenProgramError && err.code === "invalid_base_url",
    );

    // WS Origin strips path prefix & dedups lowercase authorization/origin headers
    let capturedWsHeaders = null;
    const pathClient = new OpenProgramClient({
      baseUrl: "https://host.example:8443/prefix/api/",
      token: "real-tok",
      headers: { authorization: "Bearer stale", origin: "https://evil.example", "X-Extra": "1" },
      WebSocket: (_url, opts) => {
        capturedWsHeaders = opts.headers;
        return {
          readyState: 1,
          send() {},
          close() {},
          addEventListener(type, fn) {
            if (type === "open") queueMicrotask(() => fn());
            if (type === "message") {
              queueMicrotask(() =>
                fn({
                  data: JSON.stringify({
                    type: "worker_capabilities",
                    data: {},
                    server: { name: "path-test", version: "1", protocol: 2, capabilities: [] },
                  }),
                }),
              );
            }
          },
          removeEventListener() {},
        };
      },
    });
    await pathClient.connect();
    assert.deepEqual(capturedWsHeaders, {
      Authorization: "Bearer real-tok",
      Origin: "https://host.example:8443",
      "X-Extra": "1",
    });
    pathClient.close();

    // Real REST contracts: export markdown/pdf, work_dir, memory omitting workspace_id, agent revision/updatedAt, request_pending, unconfirmed command
    const worker = await createMockWorker();
    const client = new OpenProgramClient({ baseUrl: worker.baseUrl, token: worker.token });
    try {
      // sessions.create reads work_dir into workdir
      const created = await client.sessions.create({ title: "Workdir check", cwd: "/tmp/demo" });
      assert.equal(created.workdir, "/tmp/demo");

      // sessions.export preserves raw text for text/markdown even when content is "42"
      const md = await client.sessions.export("sess_existing", { format: "md" });
      assert.equal(typeof md, "string");
      assert.equal(md, "42");

      // sessions.exportPdf preserves binary bytes without UTF-8 corruption
      const pdf = await client.sessions.exportPdf("sess_existing");
      assert.ok(pdf instanceof Uint8Array);
      assert.deepEqual([...pdf], [0x25, 0x50, 0x44, 0x46, 0x2d, 0x31, 0x2e, 0x34, 0x0a, 0x00, 0xff, 0xfe]);

      // memory endpoints omit workspace_id when caller does not specify one
      const beforeMemReqs = worker.state.requests.length;
      await client.memory.add("Scoped memory");
      await client.memory.list();
      await client.memory.search("Scoped");
      await client.memory.queryGraph();
      await client.memory.consolidate();
      const memReqs = worker.state.requests.slice(beforeMemReqs);
      assert.equal(memReqs.length, 5);
      for (const req of memReqs) {
        assert.equal("workspace_id" in (req.query ?? {}), false);
        assert.equal("workspace_id" in (req.body ?? {}), false);
      }

      // agents expose revision & updatedAt for PATCH precondition
      const mainAgent = await client.agents.get("main");
      assert.equal(mainAgent.revision, 3);
      assert.equal(mainAgent.updatedAt, 1700000200);

      // Transient pre-admission request_pending error frame is ignored
      worker.state.chatScenario = (conn, cmd, nextSeq) => {
        conn.sendJson({
          type: "chat_response",
          seq: nextSeq(),
          data: {
            type: "error",
            session_id: cmd.session_id,
            client_request_id: cmd.client_request_id,
            code: "request_pending",
            content: "Still admitting",
          },
        });
        conn.sendJson({
          type: "chat_ack",
          seq: nextSeq(),
          data: {
            session_id: cmd.session_id,
            client_request_id: cmd.client_request_id,
            execution_id: "exec_after_pending",
            msg_id: "msg_after_pending",
            status_version: 1,
          },
        });
        conn.sendJson({
          type: "chat_response",
          seq: nextSeq(),
          data: {
            type: "result",
            session_id: cmd.session_id,
            execution_id: "exec_after_pending",
            msg_id: "msg_after_pending",
            content: "Admitted cleanly",
          },
        });
      };
      const pendingRes = await client.turns.run("Pending test", { sessionId: "sess_existing" });
      assert.equal(pendingRes.text, "Admitted cleanly");

      // Unconfirmed execution.command status rejects with command_unconfirmed
      worker.state.onExecutionCommand = (conn, cmd, nextSeq) => {
        conn.sendJson({
          type: "execution.command.updated",
          seq: nextSeq(),
          command: {
            command_id: cmd.command_id,
            execution_id: cmd.execution_id,
            status: "unexpected_state",
            result_version: 1,
            rejection_code: null,
          },
        });
      };
      worker.state.chatScenario = (conn, cmd, nextSeq) => {
        conn.sendJson({
          type: "chat_ack",
          seq: nextSeq(),
          data: {
            session_id: cmd.session_id,
            client_request_id: cmd.client_request_id,
            execution_id: "exec_unconf",
            msg_id: "msg_unconf",
            status_version: 1,
          },
        });
      };
      const unconfStream = client.turns.stream("Unconfirmed cmd", { sessionId: "sess_existing" });
      for await (const ev of unconfStream) {
        if (ev.type === "turn_started") {
          await assert.rejects(
            () => unconfStream.pause(),
            (err) => err instanceof OpenProgramError && err.code === "command_unconfirmed",
          );
          break;
        }
      }
    } finally {
      client.close();
      await worker.close();
    }
  });
});
