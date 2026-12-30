/**
 * Zero-dependency mock OpenProgram Worker (HTTP + RFC 6455 WebSocket + SSE)
 * for deterministic integration tests via `node --test`.
 */

import crypto from "node:crypto";
import http from "node:http";

const WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

function encodeWsFrame(opcode, payloadBuf) {
  const len = payloadBuf.length;
  let header;
  if (len < 126) {
    header = Buffer.alloc(2);
    header[0] = 0x80 | opcode;
    header[1] = len;
  } else if (len < 65536) {
    header = Buffer.alloc(4);
    header[0] = 0x80 | opcode;
    header[1] = 126;
    header.writeUInt16BE(len, 2);
  } else {
    header = Buffer.alloc(10);
    header[0] = 0x80 | opcode;
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(len), 2);
  }
  return Buffer.concat([header, payloadBuf]);
}

class MockWsConnection {
  constructor(socket, req, onMessage, onClose) {
    this.socket = socket;
    this.req = req;
    this.onMessage = onMessage;
    this.onClose = onClose;
    this.buffer = Buffer.alloc(0);
    this.closed = false;

    socket.on("data", (chunk) => this.handleData(chunk));
    socket.on("close", () => this.handleClose());
    socket.on("error", () => this.handleClose());
  }

  sendJson(obj) {
    this.sendText(JSON.stringify(obj));
  }

  sendText(text) {
    if (this.closed || this.socket.destroyed) return;
    this.socket.write(encodeWsFrame(0x1, Buffer.from(text, "utf8")));
  }

  close(code = 1000, reason = "") {
    if (this.closed || this.socket.destroyed) return;
    this.closed = true;
    const reasonBuf = Buffer.from(reason, "utf8");
    const payload = Buffer.alloc(2 + reasonBuf.length);
    payload.writeUInt16BE(code, 0);
    reasonBuf.copy(payload, 2);
    try {
      this.socket.write(encodeWsFrame(0x8, payload));
    } catch {
      // Ignore write error on closing socket.
    }
    this.socket.end();
  }

  drop() {
    if (this.closed) return;
    this.closed = true;
    this.socket.destroy();
  }

  handleClose() {
    if (!this.closed) {
      this.closed = true;
    }
    this.onClose(this);
  }

  handleData(chunk) {
    this.buffer = Buffer.concat([this.buffer, chunk]);
    while (this.buffer.length >= 2) {
      const first = this.buffer[0];
      const second = this.buffer[1];
      const opcode = first & 0x0f;
      const masked = (second & 0x80) !== 0;
      let payloadLen = second & 0x7f;
      let offset = 2;

      if (payloadLen === 126) {
        if (this.buffer.length < 4) return;
        payloadLen = this.buffer.readUInt16BE(2);
        offset = 4;
      } else if (payloadLen === 127) {
        if (this.buffer.length < 10) return;
        payloadLen = Number(this.buffer.readBigUInt64BE(2));
        offset = 10;
      }

      const maskLen = masked ? 4 : 0;
      if (this.buffer.length < offset + maskLen + payloadLen) return;

      const mask = masked ? this.buffer.subarray(offset, offset + 4) : null;
      offset += maskLen;
      const payload = Buffer.from(this.buffer.subarray(offset, offset + payloadLen));
      this.buffer = this.buffer.subarray(offset + payloadLen);

      if (mask) {
        for (let i = 0; i < payload.length; i++) {
          payload[i] ^= mask[i % 4];
        }
      }

      if (opcode === 0x8) {
        // Close frame
        this.close(1000);
        return;
      }
      if (opcode === 0x9) {
        // Ping -> Pong
        if (!this.closed && !this.socket.destroyed) {
          this.socket.write(encodeWsFrame(0xa, payload));
        }
        continue;
      }
      if (opcode === 0x1) {
        this.onMessage(this, payload.toString("utf8"));
      }
    }
  }
}

export async function createMockWorker(options = {}) {
  const expectedToken = options.token ?? "test-worker-token";
  const state = {
    requests: [],
    wsUpgrades: [],
    wsCommands: [],
    rejectWsUpgrades: false,
    wsAuthCloseCode: null,
    chatScenario: null,
    seq: 1,
    sessions: new Map([
      [
        "sess_existing",
        {
          id: "sess_existing",
          title: "Initial Session",
          agent_id: "main",
          status: "idle",
          busy: false,
          harness: "openprogram",
          model: "openai/gpt-5",
          archived: false,
          created_at: 1700000000,
          updated_at: 1700000100,
          head_id: "m2",
          active_branch_id: "br_main",
        },
      ],
    ]),
    sessionMessages: new Map([
      [
        "sess_existing",
        [
          { id: "m1", role: "user", content: "Hello" },
          {
            id: "m2",
            role: "assistant",
            content: [
              { type: "text", text: "Hi " },
              { type: "text", text: "there!" },
            ],
          },
          { id: "m3", role: "system", content: "Internal note" },
        ],
      ],
    ]),
    fragmentSessionLoad: false,
    approvals: new Map([
      [
        "wait_1",
        {
          wait_id: "wait_1",
          execution_id: "exec_1",
          kind: "approval",
          status: "open",
          claim_generation: 1,
          expires_at: 1900000000,
          created_at: 1700000000,
          request: { tool: "bash", command: "rm -rf /tmp/demo" },
          escalation: null,
        },
      ],
    ]),
    agents: new Map([
      [
        "main",
        {
          id: "main",
          name: "Main Agent",
          default: true,
          builtin: true,
          revision: 3,
          updated_at: 1700000200,
          model: { provider: "openai", id: "gpt-5" },
        },
      ],
    ]),
    memories: new Map([
      [
        "mem_1",
        {
          id: "mem_1",
          content: "OpenProgram uses a single Worker on port 18100.",
          workspace_id: "default",
          memory_type: "semantic",
          tags: ["architecture"],
          metadata: { source: "docs" },
        },
      ],
    ]),
    workflows: [
      {
        name: "release_check",
        description: "Run release verification checks",
        max_retries: 2,
        default_max_concurrency: 4,
        version: "1.0.0",
      },
    ],
    workflowRuns: new Map(),
    executionReplayEvents: new Map(),
    wsConnections: new Set(),
    pendingReplayAfterSeq: [],
    onReplayFrames: null,
  };

  function nextSeq() {
    return state.seq++;
  }

  function checkAuth(req) {
    if (!expectedToken) return true;
    const auth = req.headers.authorization;
    return auth === `Bearer ${expectedToken}`;
  }

  async function readJsonBody(req) {
    const chunks = [];
    for await (const chunk of req) {
      chunks.push(chunk);
    }
    const text = Buffer.concat(chunks).toString("utf8");
    if (!text) return undefined;
    try {
      return JSON.parse(text);
    } catch {
      return text;
    }
  }

  function sendJson(res, status, data, extraHeaders = {}) {
    res.writeHead(status, { "Content-Type": "application/json", ...extraHeaders });
    res.end(JSON.stringify(data));
  }

  const server = http.createServer(async (req, res) => {
    const urlObj = new URL(req.url, "http://127.0.0.1");
    const pathname = urlObj.pathname;
    const method = req.method;
    const body = method === "GET" || method === "HEAD" ? undefined : await readJsonBody(req);

    state.requests.push({
      method,
      path: pathname,
      query: Object.fromEntries(urlObj.searchParams.entries()),
      headers: { ...req.headers },
      body,
    });

    if (pathname === "/healthz" && method === "GET") {
      return sendJson(res, 200, { status: "ok", version: "1.18.0-test" });
    }

    // Special test error endpoints
    if (pathname === "/api/test/slow") {
      setTimeout(() => {
        if (!res.writableEnded) sendJson(res, 200, { ok: true });
      }, 300);
      return;
    }
    if (pathname === "/api/test/rate-limit") {
      return sendJson(
        res,
        429,
        { error: "Too many requests", code: "rate_limited" },
        { "Retry-After": "3" },
      );
    }
    if (pathname === "/api/test/forbidden") {
      return sendJson(res, 403, { error: "Scope required", code: "forbidden" });
    }

    if (!checkAuth(req)) {
      return sendJson(res, 401, { error: "unauthorized", code: "unauthorized" });
    }

    // Sessions routes
    if (pathname === "/api/sessions/cross/list" && method === "GET") {
      const scope = urlObj.searchParams.get("scope") ?? "active";
      const query = (urlObj.searchParams.get("query") ?? "").toLowerCase();
      let list = [...state.sessions.values()];
      if (scope === "active") list = list.filter((s) => !s.archived);
      if (scope === "archived") list = list.filter((s) => s.archived);
      if (query) {
        list = list.filter(
          (s) => s.id.toLowerCase().includes(query) || s.title.toLowerCase().includes(query),
        );
      }
      return sendJson(res, 200, { scope, sessions: list });
    }

    if (pathname === "/api/sessions/cross/new" && method === "POST") {
      const id = `local_${crypto.randomBytes(5).toString("hex")}`;
      const created = {
        id,
        title: body?.title ?? "",
        agent_id: body?.agent ?? "main",
        status: "idle",
        busy: false,
        harness: body?.harness ?? "openprogram",
        model: body?.model ?? "openai/gpt-5",
        project_id: body?.project_id ?? null,
        work_dir: body?.cwd ?? "/tmp/demo-project",
        archived: false,
        created_at: Date.now() / 1000,
        updated_at: Date.now() / 1000,
        head_id: null,
        active_branch_id: "br_main",
      };
      state.sessions.set(id, created);
      state.sessionMessages.set(id, []);
      return sendJson(res, 200, created);
    }

    if (pathname === "/api/sessions/cross/read" && method === "GET") {
      const target = urlObj.searchParams.get("target") ?? "";
      const sess = state.sessions.get(target);
      if (!sess) return sendJson(res, 404, { error: "session not found" });
      return sendJson(res, 200, {
        ok: true,
        kind: "transcript",
        session_id: sess.id,
        head_id: sess.head_id,
        status: sess.status,
        transcript: `User: Hello\nAssistant: Hi there!`,
      });
    }

    if (pathname === "/api/sessions/delete" && method === "POST") {
      const sid = body?.session_id;
      if (!state.sessions.has(sid)) {
        return sendJson(res, 404, { error: "unknown session" });
      }
      state.sessions.delete(sid);
      state.sessionMessages.delete(sid);
      return sendJson(res, 200, { deleted: true, session_id: sid });
    }

    if (pathname === "/api/sessions/archive" && method === "POST") {
      const sess = state.sessions.get(body?.session_id);
      if (!sess) return sendJson(res, 404, { error: "unknown session" });
      sess.archived = true;
      return sendJson(res, 200, { session_id: sess.id, archived: true });
    }

    if (pathname === "/api/sessions/unarchive" && method === "POST") {
      const sess = state.sessions.get(body?.session_id);
      if (!sess) return sendJson(res, 404, { error: "unknown session" });
      sess.archived = false;
      return sendJson(res, 200, { session_id: sess.id, archived: false });
    }

    const exportMatch = pathname.match(/^\/api\/sessions\/([^/]+)\/export$/);
    if (exportMatch && method === "GET") {
      const fmt = urlObj.searchParams.get("format") ?? "md";
      if (!["md", "html", "pdf"].includes(fmt)) {
        return sendJson(res, 400, { detail: "format must be one of md, html, pdf" });
      }
      if (fmt === "pdf") {
        const pdfBytes = Buffer.from([0x25, 0x50, 0x44, 0x46, 0x2d, 0x31, 0x2e, 0x34, 0x0a, 0x00, 0xff, 0xfe]);
        res.writeHead(200, { "Content-Type": "application/pdf" });
        res.end(pdfBytes);
        return;
      }
      if (fmt === "html") {
        res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
        res.end("<html><body>42</body></html>");
        return;
      }
      // Deliberately return numeric-looking markdown "42" to catch erroneous JSON.parse!
      res.writeHead(200, { "Content-Type": "text/markdown; charset=utf-8" });
      res.end("42");
      return;
    }

    // Fork & Rewind routes
    if (pathname === "/api/chat/branch" && method === "POST") {
      return sendJson(res, 200, {
        session_id: body.session_id,
        head_id: body.msg_id,
        previous_head_id: "m2",
        active_branch_id: body.branch_id ?? "br_fork_1",
      });
    }

    if (pathname === "/api/chat/branch_session" && method === "POST") {
      const newId = `local_branch_${crypto.randomBytes(3).toString("hex")}`;
      return sendJson(res, 200, {
        ok: true,
        session_id: body.session_id,
        msg_id: body.msg_id ?? "m2",
        new_session_id: newId,
      });
    }

    if (pathname === "/api/chat/rewind_points" && method === "POST") {
      return sendJson(res, 200, {
        session_id: body.session_id,
        points: [{ msg_id: "m1", text: "Hello" }],
      });
    }

    if (pathname === "/api/chat/rewind_plan" && method === "POST") {
      return sendJson(res, 200, {
        session_id: body.session_id,
        msg_id: body.msg_id,
        mode: body.mode ?? "code_and_conversation",
        plan_hash: `plan_${body.session_id}_${body.msg_id}`,
      });
    }

    if (pathname === "/api/chat/rewind" && method === "POST") {
      if (!body.plan_hash || !body.idempotency_key) {
        return sendJson(res, 400, { error: "plan_hash and idempotency_key required" });
      }
      return sendJson(res, 200, {
        status: "committed",
        mode: body.mode ?? "code_and_conversation",
        new_head_id: body.msg_id,
        head_changed: true,
        turns_reverted: 1,
        user_text: "Hello",
        restored_paths: ["README.md"],
        skipped: [],
        observed: [],
        marks: [],
        errors: [],
      });
    }

    if (pathname === "/api/chat/rewind_undo" && method === "POST") {
      return sendJson(res, 200, { status: "committed", new_head_id: "m2" });
    }

    if (pathname === "/api/chat/rewind_redo" && method === "POST") {
      return sendJson(res, 200, { status: "committed", new_head_id: "m1" });
    }

    // Approvals routes
    if (pathname === "/api/approvals/pending" && method === "GET") {
      const execFilter = urlObj.searchParams.get("execution_id");
      let items = [...state.approvals.values()].filter((a) => a.status === "open");
      if (execFilter) items = items.filter((a) => a.execution_id === execFilter);
      return sendJson(res, 200, { approvals: items });
    }

    const decideMatch = pathname.match(/^\/api\/approvals\/([^/]+)\/decide$/);
    if (decideMatch && method === "POST") {
      const waitId = decodeURIComponent(decideMatch[1]);
      const wait = state.approvals.get(waitId);
      if (!wait) return sendJson(res, 404, { error: `wait not found: ${waitId}` });
      wait.status = body.decision === "approve" ? "approved" : "denied";
      return sendJson(res, 200, {
        wait_id: waitId,
        decision: body.decision,
        scope: body.scope ?? "once",
        reason: body.reason ?? "",
        resolved: true,
      });
    }

    const tokensMatch = pathname.match(/^\/api\/approvals\/([^/]+)\/tokens$/);
    if (tokensMatch && method === "POST") {
      return sendJson(res, 200, {
        wait_id: decodeURIComponent(tokensMatch[1]),
        approve_url: "/api/approvals/callback/tok_ok",
        deny_url: "/api/approvals/callback/tok_no",
      });
    }

    // Models routes
    if (pathname === "/api/models/enabled" && method === "GET") {
      return sendJson(res, 200, {
        models: [
          { provider: "openai", id: "gpt-5", name: "GPT-5" },
          { provider: "anthropic", id: "claude-sonnet-4", name: "Claude Sonnet 4" },
        ],
        providers: { openai: { configured: true }, anthropic: { configured: true } },
      });
    }

    if (pathname === "/api/models" && method === "GET") {
      return sendJson(res, 200, { provider: "openai", current: "gpt-5", models: ["gpt-5", "gpt-5-mini"] });
    }

    if (pathname === "/api/model" && method === "POST") {
      return sendJson(res, 200, {
        switched: true,
        provider: body.provider,
        model: body.model,
        session_id: body.session_id ?? null,
      });
    }

    if (pathname === "/api/routing/health" && method === "GET") {
      return sendJson(res, 200, { status: "healthy", workers: 1 });
    }

    // Agents routes
    if (pathname === "/api/agents" && method === "GET") {
      return sendJson(res, 200, { agents: [...state.agents.values()] });
    }
    if (pathname === "/api/agents" && method === "POST") {
      const id = body.id ?? `agent_${crypto.randomBytes(3).toString("hex")}`;
      const agent = {
        id,
        name: body.name,
        default: false,
        builtin: false,
        revision: 1,
        updated_at: 1700000300,
        model: body.provider && body.model_id ? { provider: body.provider, id: body.model_id } : null,
      };
      state.agents.set(id, agent);
      return sendJson(res, 201, { agent });
    }
    const agentDefaultMatch = pathname.match(/^\/api\/agents\/([^/]+)\/default$/);
    if (agentDefaultMatch && method === "POST") {
      const id = decodeURIComponent(agentDefaultMatch[1]);
      const agent = state.agents.get(id);
      if (!agent) return sendJson(res, 404, { error: "agent not found" });
      for (const a of state.agents.values()) a.default = a.id === id;
      return sendJson(res, 200, { agent });
    }
    const agentMatch = pathname.match(/^\/api\/agents\/([^/]+)$/);
    if (agentMatch) {
      const id = decodeURIComponent(agentMatch[1]);
      const agent = state.agents.get(id);
      if (!agent) return sendJson(res, 404, { error: "agent not found" });
      if (method === "GET") return sendJson(res, 200, { agent });
      if (method === "PATCH") {
        if (body?.name) agent.name = body.name;
        return sendJson(res, 200, { agent });
      }
      if (method === "DELETE") {
        state.agents.delete(id);
        return sendJson(res, 200, { deleted: true, id });
      }
    }

    // Memory routes (`/v1/memories`)
    if (pathname === "/v1/memories" && method === "POST") {
      const id = `mem_${crypto.randomBytes(4).toString("hex")}`;
      const rec = {
        id,
        content: body.content,
        workspace_id: body.workspace_id ?? "default",
        memory_type: body.memory_type ?? "semantic",
        tags: body.tags ?? [],
        metadata: body.metadata ?? {},
      };
      state.memories.set(id, rec);
      return sendJson(res, 201, { memory: rec });
    }
    if (pathname === "/v1/memories" && method === "GET") {
      return sendJson(res, 200, {
        workspace_id: urlObj.searchParams.get("workspace_id") || "default",
        memories: [...state.memories.values()],
      });
    }
    if (pathname === "/v1/memories/search" && method === "POST") {
      const q = String(body?.query ?? "").toLowerCase();
      const hits = [...state.memories.values()]
        .filter((m) => m.content.toLowerCase().includes(q))
        .map((m) => ({ memory: m, score: 0.95 }));
      return sendJson(res, 200, { workspace_id: body?.workspace_id ?? "default", hits });
    }
    if (pathname === "/v1/memories/graph" && method === "GET") {
      return sendJson(res, 200, {
        workspace_id: urlObj.searchParams.get("workspace_id") || "default",
        entities: [{ name: urlObj.searchParams.get("entity") ?? "OpenProgram" }],
        edges: [],
      });
    }
    if (pathname === "/v1/memories/consolidate" && method === "POST") {
      return sendJson(res, 200, { merged: 0, dry_run: Boolean(body?.dry_run) });
    }
    const memMatch = pathname.match(/^\/v1\/memories\/([^/]+)$/);
    if (memMatch) {
      const id = decodeURIComponent(memMatch[1]);
      const rec = state.memories.get(id);
      if (!rec) return sendJson(res, 404, { error: "memory not found" });
      if (method === "GET") return sendJson(res, 200, { memory: rec });
      if (method === "PATCH") {
        if (body?.content !== undefined) rec.content = body.content;
        if (body?.tags !== undefined) rec.tags = body.tags;
        return sendJson(res, 200, { memory: rec });
      }
      if (method === "DELETE") {
        state.memories.delete(id);
        return sendJson(res, 200, { deleted: true, id });
      }
    }

    // Workflows routes
    if (pathname === "/api/workflows" && method === "GET") {
      return sendJson(res, 200, { workflows: state.workflows });
    }
    if (pathname === "/api/workflows/runs" && method === "GET") {
      return sendJson(res, 200, { runs: [...state.workflowRuns.values()] });
    }
    if (pathname === "/api/workflows/dlq" && method === "GET") {
      return sendJson(res, 200, { dlq: [{ id: "dlq_1", workflow_name: "release_check", status: "dead" }] });
    }
    const dlqReplay = pathname.match(/^\/api\/workflows\/dlq\/([^/]+)\/replay$/);
    if (dlqReplay && method === "POST") {
      return sendJson(res, 200, { replayed: true, dlq_id: decodeURIComponent(dlqReplay[1]) });
    }
    const wfRun = pathname.match(/^\/api\/workflows\/([^/]+)\/run$/);
    if (wfRun && method === "POST") {
      const name = decodeURIComponent(wfRun[1]);
      const executionId = body?.execution_id ?? `wfexec_${crypto.randomBytes(4).toString("hex")}`;
      const run = {
        execution_id: executionId,
        workflow_name: name,
        status: "running",
        session_id: body?.session_id ?? "workflow",
        workspace_id: body?.workspace_id ?? "default",
      };
      state.workflowRuns.set(executionId, run);
      return sendJson(res, 200, run);
    }
    const wfDiagram = pathname.match(/^\/api\/workflows\/([^/]+)\/diagram$/);
    if (wfDiagram && method === "GET") {
      return sendJson(res, 200, { workflow: decodeURIComponent(wfDiagram[1]), steps: ["build", "test"] });
    }
    const wfStream = pathname.match(/^\/api\/workflows\/runs\/([^/]+)\/stream$/);
    if (wfStream && method === "GET") {
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
      });
      res.write(`id: 1\nevent: step_started\ndata: {"step":"build"}\n\n`);
      res.write(`id: 2\nevent: workflow_completed\ndata: {"status":"completed"}\n\n`);
      res.end();
      return;
    }
    const wfRunAction = pathname.match(/^\/api\/workflows\/runs\/([^/]+)\/(signal|query|fork|cancel)$/);
    if (wfRunAction && method === "POST") {
      return sendJson(res, 200, {
        ok: true,
        execution_id: decodeURIComponent(wfRunAction[1]),
        action: wfRunAction[2],
        received: body,
      });
    }

    // Execution replay events endpoint
    const execEvents = pathname.match(/^\/api\/execution\/([^/]+)\/events$/);
    if (execEvents && method === "GET") {
      const execId = decodeURIComponent(execEvents[1]);
      const replay = state.executionReplayEvents.get(execId) ?? {
        execution_id: execId,
        snapshot: {},
        events: [],
      };
      return sendJson(res, 200, replay);
    }

    return sendJson(res, 404, { error: `Route not found: ${method} ${pathname}` });
  });

  server.on("upgrade", (req, socket) => {
    state.wsUpgrades.push({ url: req.url, headers: { ...req.headers } });

    if (state.rejectWsUpgrades) {
      socket.write("HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n\r\n");
      socket.destroy();
      return;
    }

    const key = req.headers["sec-websocket-key"];
    if (!key) {
      socket.destroy();
      return;
    }
    const accept = crypto.createHash("sha1").update(key + WS_GUID).digest("base64");
    socket.write(
      `HTTP/1.1 101 Switching Protocols\r\n` +
        `Upgrade: websocket\r\n` +
        `Connection: Upgrade\r\n` +
        `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
    );

    const conn = new MockWsConnection(
      socket,
      req,
      (c, rawText) => handleWsMessage(c, rawText),
      (c) => state.wsConnections.delete(c),
    );
    state.wsConnections.add(conn);

    if (state.wsAuthCloseCode) {
      conn.close(state.wsAuthCloseCode, "unauthorized");
      return;
    }
    if (!checkAuth(req)) {
      conn.close(4401, "invalid bearer token");
      return;
    }

    conn.sendJson({
      type: "worker_capabilities",
      data: state.capabilitiesOverride ?? {
        cancel_by_request: true,
        error_kind: true,
      },
      server: {
        name: "openprogram-worker",
        version: "1.18.0-test",
        protocol: 2,
        capabilities: Object.keys(
          state.capabilitiesOverride ?? { cancel_by_request: true, error_kind: true },
        ),
        host: { id: "host_1", machine: "test-box", name: "Test", system: "darwin" },
      },
    });
  });

  function handleWsMessage(conn, rawText) {
    let cmd;
    try {
      cmd = JSON.parse(rawText);
    } catch {
      return;
    }
    state.wsCommands.push(cmd);

    if (cmd.action === "replay_frames") {
      state.pendingReplayAfterSeq.push(cmd.after_seq);
      if (state.onReplayFrames) {
        state.onReplayFrames(conn, cmd);
      }
      return;
    }

    if (cmd.action === "load_session") {
      const sid = cmd.session_id;
      if (!state.sessions.has(sid)) {
        conn.sendJson({
          type: "operation_error",
          data: {
            action: "load_session",
            session_id: sid,
            code: "session_not_found",
            message: `Session ${sid} does not exist`,
          },
        });
        return;
      }
      const fullFrame = {
        type: "session_loaded",
        data: {
          id: sid,
          messages: state.sessionMessages.get(sid) ?? [],
        },
      };
      if (state.fragmentSessionLoad) {
        const encoded = JSON.stringify(fullFrame);
        const mid = Math.floor(encoded.length / 2);
        conn.sendJson({
          type: "history_fragment",
          data: { id: "frag_1", index: 0, text: encoded.slice(0, mid), final: false },
        });
        conn.sendJson({
          type: "history_fragment",
          data: { id: "frag_1", index: 1, text: encoded.slice(mid), final: true },
        });
      } else {
        conn.sendJson(fullFrame);
      }
      return;
    }

    if (cmd.action === "chat") {
      if (state.chatScenario) {
        state.chatScenario(conn, cmd, nextSeq);
        return;
      }
      // Default simple echo chat turn
      const sid = cmd.session_id;
      const execId = `exec_${crypto.randomBytes(4).toString("hex")}`;
      const msgId = `msg_${crypto.randomBytes(3).toString("hex")}`;
      conn.sendJson({
        type: "chat_ack",
        seq: nextSeq(),
        data: {
          session_id: sid,
          client_request_id: cmd.client_request_id,
          execution_id: execId,
          msg_id: msgId,
          reply_id: `${msgId}_reply`,
          status_version: 1,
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
          event: { type: "text", text: `Echo: ${cmd.text}` },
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
          content: `Echo: ${cmd.text}`,
          usage: {
            input_tokens: 12,
            output_tokens: 8,
            cache_read_tokens: 0,
            cache_write_tokens: 0,
            provider_request_count: 1,
          },
        },
      });
      return;
    }

    if (cmd.type === "execution.command") {
      if (state.onExecutionCommand) {
        state.onExecutionCommand(conn, cmd, nextSeq);
        return;
      }
      conn.sendJson({
        type: "execution.command.updated",
        seq: nextSeq(),
        command: {
          command_id: cmd.command_id,
          execution_id: cmd.execution_id ?? "",
          status: "applied",
          result_version: (cmd.expected_version ?? 0) + 1,
          rejection_code: null,
        },
      });
    }
  }

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const addr = server.address();
  const baseUrl = `http://127.0.0.1:${addr.port}`;

  return {
    baseUrl,
    token: expectedToken,
    state,
    close: async () => {
      for (const conn of [...state.wsConnections]) {
        conn.drop();
      }
      server.closeAllConnections?.();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}
