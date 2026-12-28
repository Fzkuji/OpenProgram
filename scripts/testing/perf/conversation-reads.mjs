// Offline client benchmark. Start it in the tree to measure, using the same
// script, Node and dependencies on both sides. Each worker owns one window.
import assert from "node:assert/strict";
import { once } from "node:events";
import { setTimeout as delay } from "node:timers/promises";
import { parseArgs } from "node:util";
import { isMainThread, parentPort, Worker, workerData } from "node:worker_threads";

const sizes = [10, 100];
// openprogram/interfaces/server/transcript/reader.py INITIAL_PAGE_TURNS
const initialTurns = 6;
const updates = 12;

function percentiles(rows) {
  return Object.fromEntries(Object.keys(rows[0]).map(key => {
    const samples = rows.map(row => row[key]).sort((a, b) => a - b);
    const at = p => samples[Math.ceil(p * samples.length) - 1];
    return [key, { p50: at(0.5), p95: at(0.95) }];
  }));
}

async function run() {
  const { values } = parseArgs({ options: {
    samples: { type: "string", default: "30" }, warmup: { type: "string", default: "5" },
  } });
  const samples = Number(values.samples), warmup = Number(values.warmup);
  assert.ok(Number.isInteger(samples) && samples > 0 && Number.isInteger(warmup) && warmup >= 0);
  const result = { node: process.version, samples, warmup, updates, sizes, initialTurns, scenarios: [] };
  for (const clients of [[0], [8], [0, 8]]) {
    const workers = clients.map((gap, index) => new Worker(new URL(import.meta.url), {
      env: { ...process.env, NODE_ENV: "production" },
      workerData: { samples, warmup, gap, index },
    }));
    try {
      // Start each pair on the same conversation. Coordination happens
      // outside the measured work, so the fast client never waits in a sample.
      for (let i = 0; i < (samples + warmup) * sizes.length; i++) {
        await Promise.all(workers.map(worker => once(worker, "message")));
        workers.forEach(worker => worker.postMessage("start"));
      }
      const results = await Promise.all(workers.map(async worker => (await once(worker, "message"))[0]));
      result.scenarios.push({ clients, results });
    } finally {
      await Promise.all(workers.map(worker => worker.terminate()));
    }
  }
  process.stdout.write(JSON.stringify(result) + "\n");
}

// Each workload ends in the same six turns, with the same open reply.
// Earlier pages follow the protocol's whole-turn limit.
function fixture(turns, pageSize) {
  const rows = Array.from({ length: turns }, (_, i) => {
    const n = turns - 1 - i;
    const text = "Reply " + n + " with **fixed** text. 一二三";
    return { id: "turn-" + n, rows: [
      { id: "u-" + n, rowKind: "user", role: "user", timestamp: 1700000000 - n, content: "Question " + n, status: "done" },
      { id: "a-" + n, rowKind: "assistant", role: "assistant", timestamp: 1700000000 - n,
        content: text, status: n ? "done" : "running", blocks: [{ type: "text", id: "text:0", text }] },
    ] };
  });
  const pages = [];
  for (let end = turns; end > 0;) {
    const start = Math.max(0, end - (end === turns ? initialTurns : pageSize));
    pages.push({ turns: rows.slice(start, end), window: {
      head_id: "a-0", revision: 1, total: turns, start, end,
      before: start ? rows[start].id : null, after: end < turns ? rows[end - 1].id : null,
    } });
    end = start;
  }
  return { pages, expected: rows.flatMap(turn => turn.rows.map(row => row.id)) };
}

async function client({ samples, warmup, gap, index }) {
  const { installLoader } = await import("../../../apps/web/tests/_support/load.mjs");
  const { installDom } = await import("../../../apps/web/tests/_support/dom.mjs");
  installLoader();
  installDom({ pathname: "/chat" });
  const unexpected = [];
  globalThis.fetch = async url => {
    if (url === "/api/chat/rewind_marks") return Response.json({ marks: [] });
    if (url.startsWith("/api/system/access/waits?session_id=")) return Response.json({ waits: [] });
    unexpected.push(String(url));
    throw new Error("Unexpected benchmark request");
  };
  const { createElement: h } = await import("react");
  const { createRoot } = await import("react-dom/client");
  const { flushSync } = await import("react-dom");
  const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
  const { AGENTS_KEY } = await import("@/lib/agents/agents-query");
  const { MessageList } = await import("@/components/chat/messages/list/message-list");
  const { loadSessionData } = await import("@/lib/runtime-bridge/session/conversations");
  const { loadOlderSessionHistory } = await import("@/lib/runtime-bridge/session/session-history-loader");
  const { requestSessionLoad, acceptSessionLoad, disposeSessionLoads } = await import("@/lib/runtime-bridge/session/session-load");
  const { createHistoryFragmentDecoder } = await import("@/lib/chat/transcript/model/history-fragments");
  const { HISTORY_PAGE_TURNS } = await import("@/lib/chat/transcript/model/history-window");
  const { applyChatWsMessage } = await import("@/lib/net/ws/chat-stream");
  const { flushTextFrames } = await import("@/lib/net/ws/text-frames");
  const { setSocket } = await import("@/lib/net/ws/socket");
  const { forgetConversationDetails } = await import("@/lib/chat/conversation-details");
  const { useSessionStore } = await import("@/lib/session-store");

  const host = document.querySelector("#root");
  const root = createRoot(host);
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: Infinity } } });
  queries.setQueryData(AGENTS_KEY, []);
  const socket = new window.EventTarget();
  const decoder = createHistoryFragmentDecoder();
  const pending = [];
  const visibility = [];
  let focused;
  socket.readyState = WebSocket.OPEN;
  socket.send = raw => {
    const request = JSON.parse(raw);
    if (request.action === "load_session") pending.push(request);
    else if (request.action === "set_window_hidden") {
      // The visible window has one pane and no parallel reads. The delayed
      // announcement can arrive during a sample or between visits to it.
      visibility.push({ request, focused, current: useSessionStore.getState().currentSessionId });
    } else if (request.action === "list_projects" || request.action === "session_worktrees") {
      const session_id = request.session_id;
      const reference = request.request_id ? { request_id: request.request_id, action: request.action } : {};
      const answer = request.action === "list_projects"
        ? { type: "projects_list", data: { session_id, projects: [], ...reference } }
        : { type: "session_worktrees", data: { session_id, source_repo: null, worktrees: [] } };
      const data = JSON.stringify(answer);
      queueMicrotask(() => socket.dispatchEvent(Object.assign(new Event("message"), { data })));
    } else unexpected.push(request.action);
  };
  setSocket(socket);
  flushSync(() => root.render(h(QueryClientProvider, { client: queries }, h(MessageList))));
  const store = () => useSessionStore.getState();
  const focus = id => {
    focused = id;
    store().setCurrentConv(id);
  };
  async function deliver(id, page, first) {
    const request = pending.shift();
    assert.equal(request?.session_id, id);
    const response = JSON.stringify({
      type: first ? "session_loaded" : "session_history_page",
      data: { id, action: "load_session", request_id: request.request_id, ...page, spawned_branch: null,
        agent_settings: {}, branches: { session_id: id, branches: [] }, context_stats: { breakdown: {} } },
    });
    const cut = Math.floor(response.length / 2);
    const receive = (index, text) => decoder.receive(JSON.stringify({
      type: "history_fragment", data: { id, index, text, final: index === 1 },
    }));
    assert.deepEqual(receive(0, response.slice(0, cut)), []);
    if (gap) await delay(gap);
    const received = receive(1, response.slice(cut));
    assert.equal(received.length, 1);
    const raw = received[0];
    if (first) {
      flushSync(() => assert.ok(acceptSessionLoad(socket, JSON.parse(raw).data, loadSessionData)));
    } else socket.dispatchEvent(Object.assign(new Event("message"), { data: raw }));
  }

  const slot = () => host.querySelector('[data-msg-slot="a-0"]');
  const observed = (node = slot()) => node?.querySelector(".md-rendered")?.textContent.trim();
  const initial = "Reply 0 with fixed text. 一二三";
  const now = () => performance.now();
  let sequence = 0;
  async function sample({ pages, expected }, id) {
    const start = now();
    flushSync(() => { focus(id); assert.ok(requestSessionLoad({ action: "load_session", session_id: id })); });
    await deliver(id, pages[0], true);
    const first = now();
    assert.equal(observed(), initial);
    for (const page of pages.slice(1)) {
      const loaded = loadOlderSessionHistory(id);
      await deliver(id, page, false);
      await loaded;
    }
    const full = now();
    assert.deepEqual(store().messageOrder[id], expected);
    // The unmeasured 800 px view fits 17 rows. Wait for the next one so
    // this is a return after the first visit has actually finished opening.
    const extra = '[data-msg-slot="' + expected.at(-18) + '"]:not([data-held])';
    while (!host.querySelector(extra)) {
      assert.ok(now() - full < 2000, "overscan never rendered");
      await delay(1);
    }
    const settled = now();
    flushSync(() => focus("other"));
    assert.equal(observed(), undefined);
    const back = now();
    flushSync(() => focus(id));
    const returned = now();
    assert.equal(observed(), initial);
    const live = slot();
    let text = initial;
    let offset = store().rowsByView[id]["a-0"].content.length;
    const stream = now();
    let firstUpdate;
    for (let i = 0; i < updates; i++) {
      const suffix = " part" + i;
      flushSync(() => {
        applyChatWsMessage({ type: "chat_response", data: {
          type: "stream_event", session_id: id, msg_id: "u-0", row_id: "a-0",
          item_id: "text:0", item_index: 0, offset, event: { type: "text", text: suffix },
        } });
        flushTextFrames();
      });
      if (i === 0) firstUpdate = now() - stream;
      offset += suffix.length;
      text += suffix;
      assert.equal(observed(live), text);
    }
    const end = now();
    for (let i = 0; i < 100; i++) assert.ok(store().acceptExecutionUpdate("peer-run", ++sequence, "running", "other", []));
    const notifications = now();
    assert.equal(observed(), text);
    flushSync(() => { focus("other"); store().removeConversation(id); });
    forgetConversationDetails(id);
    return { first: first - start, full: full - start, settled: settled - start, return: returned - back,
      firstUpdate, updates: end - stream, notifications: notifications - end };
  }
  const results = [];
  for (const turns of sizes) {
    const data = fixture(turns, HISTORY_PAGE_TURNS);
    const raw = [];
    for (let i = -warmup; i < samples; i++) {
      parentPort.postMessage("ready");
      await once(parentPort, "message");
      const reading = await sample(data, "bench-" + turns + "-" + i);
      if (i >= 0) raw.push(reading);
      await delay(0);
    }
    results.push({ turns, rows: data.expected.length, pages: data.pages.length, gap, index, ms: percentiles(raw), raw });
  }
  flushSync(() => root.unmount());
  queries.clear();
  disposeSessionLoads(socket);
  setSocket(null);
  assert.deepEqual(pending, []);
  assert.deepEqual(unexpected, []);
  for (const { request, focused, current } of visibility) {
    assert.ok(focused);
    assert.equal(current, focused);
    assert.deepEqual(request, { action: "set_window_hidden", hidden: false, shown: [focused] });
  }
  parentPort.postMessage(results);
}

if (isMainThread) await run();
else await client(workerData);
