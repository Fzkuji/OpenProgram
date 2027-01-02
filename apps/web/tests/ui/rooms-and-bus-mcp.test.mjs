// WP-2C component & hook unit tests:
// 1. Settings -> Third-Party Clients -> BusMcpSection (`GET/PUT /api/harnesses/.../bus-mcp`,
//    per-harness switches, uninstalled guard, and "Enable All Installed").
// 2. Right Sidebar Activity -> RoomsSection (`active=false` zero-IO gate, graceful 404/empty
//    degradation, live @role roster Split-View navigation, @mention board posting, MotionDrawer
//    work items, Create Room / Add Member dialogs, and live `op:ws-message` refresh).
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/format-utils/toast": "export const showToast = (msg, opts) => { (globalThis.__wp2cToasts ??= []).push({ msg, ...opts }); };",
    "@/components/chat/top-bar/chips/model-mark":
      "import { createElement as h } from 'react'; export const AgentMark = ({ harness }) => h('span', { 'data-agent-mark': harness || '' });",
  },
  replace: {
    "/components/ui/dialog.tsx": [
      "import { createElement as h } from 'react';",
      "export const Dialog = ({ open, children }) => open ? h('div', { 'data-test-dialog': '' }, children) : null;",
      "export const DialogContent = ({ children }) => h('div', { role: 'dialog' }, children);",
      "export const DialogHeader = ({ children }) => h('div', null, children);",
      "export const DialogTitle = ({ children }) => h('h3', null, children);",
      "export const DialogDescription = ({ children }) => h('p', null, children);",
      "export const DialogFooter = ({ children }) => h('div', null, children);",
    ].join("\n"),
  },
});

const window = installDom();
globalThis.HTMLFormElement = window.HTMLFormElement;
globalThis.getComputedStyle ??= () => ({ animationName: "none", overflowX: "visible" });
globalThis.DocumentFragment = function DocumentFragment() {
  return document.createDocumentFragment();
};
window.HTMLElement.prototype.animate ??= function animate() {
  return {
    cancel() {},
    finish() {},
    addEventListener() {},
    removeEventListener() {},
    finished: Promise.resolve(),
  };
};

const { act, createElement: h } = await import("react");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { BusMcpSection } = await import("../../components/settings/third-party-harnesses/bus-mcp-section.tsx");
const { RoomsSection } = await import("../../components/right-sidebar/running/rooms-section.tsx");
const { normalizeHarnessId } = await import("../../lib/rooms/rooms-client.ts");

const flush = async (ms = 25) => {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
  });
};

const origFetch = globalThis.fetch;
let activeView = null;

afterEach(async () => {
  if (activeView) {
    await activeView.unmount();
    activeView = null;
  }
  globalThis.fetch = origFetch;
  window.fetch = origFetch;
  globalThis.__wp2cToasts = [];
  document.body.innerHTML = "";
});

describe("WP-2C Settings: BusMcpSection", () => {
  test("normalizeHarnessId maps bus-wiring target IDs to canonical AgentMark IDs", () => {
    assert.equal(normalizeHarnessId("claude_code"), "claude-code");
    assert.equal(normalizeHarnessId("claude_desktop"), "claude-code");
    assert.equal(normalizeHarnessId("gemini_cli"), "gemini-cli");
    assert.equal(normalizeHarnessId("deepseek_harness"), "deepseek-harness");
    assert.equal(normalizeHarnessId("codex"), "codex");
    assert.equal(normalizeHarnessId("antigravity"), "antigravity");
    assert.equal(normalizeHarnessId("cursor"), "cursor");
  });

  test("renders targets, toggles individual switches, and enables all installed clients", async () => {
    let targets = [
      { agent_id: "claude_code", label: "Claude Code", config_path: "/u/.claude.json", installed: true, enabled: false, error: "" },
      { agent_id: "codex", label: "Codex", config_path: "/u/.codex/config.toml", installed: true, enabled: true, error: "" },
      { agent_id: "antigravity", label: "Antigravity", config_path: "/u/.gemini/antigravity/mcp_config.json", installed: true, enabled: false, error: "" },
      { agent_id: "cursor", label: "Cursor", config_path: "/u/.cursor/mcp.json", installed: false, enabled: false, error: "" },
      { agent_id: "gemini_cli", label: "Gemini CLI", config_path: "/u/.gemini/settings.json", installed: true, enabled: false, error: "Invalid JSON" },
    ];
    const calls = [];
    const mockFetch = async (url, init = {}) => {
      const method = init.method ?? "GET";
      calls.push([method, String(url), init.body ? JSON.parse(init.body) : null]);
      if (method === "GET" && String(url) === "/api/harnesses/bus-mcp") {
        return new Response(
          JSON.stringify({ base_url: "http://127.0.0.1:18100", server: "openprogram-sessions", targets }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      const match = String(url).match(/^\/api\/harnesses\/([^/]+)\/bus-mcp$/);
      if (method === "PUT" && match) {
        const id = decodeURIComponent(match[1]);
        const body = JSON.parse(init.body);
        targets = targets.map((t) => (t.agent_id === id ? { ...t, enabled: Boolean(body.enabled) } : t));
        const updated = targets.find((t) => t.agent_id === id);
        return new Response(JSON.stringify(updated), { status: 200, headers: { "content-type": "application/json" } });
      }
      return new Response("{}", { status: 404 });
    };
    globalThis.fetch = window.fetch = mockFetch;

    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    activeView = await render(h(QueryClientProvider, { client }, h(BusMcpSection)));
    await flush();

    assert.match(activeView.container.textContent, /Unified Agent Bus \(MCP\)/);
    assert.match(activeView.container.textContent, /Not Installed/);
    assert.match(activeView.container.textContent, /Invalid JSON/);

    const cursorSwitch = activeView.container.querySelector('[aria-label="Cursor Unified Agent Bus MCP"]');
    assert.ok(cursorSwitch);
    assert.equal(cursorSwitch.disabled, true, "uninstalled disabled client switch stays disabled");

    // Toggle Codex off individually.
    const codexSwitch = activeView.container.querySelector('[aria-label="Codex Unified Agent Bus MCP"]');
    assert.equal(codexSwitch.getAttribute("aria-checked"), "true");
    await act(async () => {
      codexSwitch.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    await flush();
    assert.deepEqual(calls.at(-1), ["PUT", "/api/harnesses/codex/bus-mcp", { enabled: false }]);
    assert.equal(codexSwitch.getAttribute("aria-checked"), "false");

    // Click "Enable All Installed": should enable claude_code, codex, and antigravity
    // while skipping uninstalled cursor and errored gemini_cli!
    calls.length = 0;
    const enableAllBtn = [...activeView.container.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Enable All Installed"),
    );
    assert.ok(enableAllBtn && !enableAllBtn.disabled);
    await act(async () => {
      enableAllBtn.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    await flush(40);

    const putTargets = calls.filter(([m]) => m === "PUT").map(([, u, body]) => [u, body.enabled]);
    assert.deepEqual(putTargets, [
      ["/api/harnesses/claude_code/bus-mcp", true],
      ["/api/harnesses/codex/bus-mcp", true],
      ["/api/harnesses/antigravity/bus-mcp", true],
    ]);
    assert.equal(enableAllBtn.disabled, true, "button disables once all eligible installed targets are enabled");
    client.clear();
  });
});

describe("WP-2C Right Sidebar Activity: RoomsSection", () => {
  test("performs 0 fetches when active=false, degrades invisibly on 404, and renders New Room CTA when /api/rooms is live", async () => {
    let fetchCount = 0;
    let live = false;
    globalThis.fetch = window.fetch = async () => {
      fetchCount += 1;
      if (!live) return new Response('{"error":"not found"}', { status: 404 });
      return new Response('{"rooms":[]}', { status: 200, headers: { "content-type": "application/json" } });
    };

    activeView = await render(
      h(RoomsSection, {
        active: false,
        sessionId: "s1",
        collapsed: false,
        onToggleCollapse() {},
        onOpenMember() {},
      }),
    );
    await flush();
    assert.equal(fetchCount, 0, "inactive RoomsSection must issue 0 network requests");

    await activeView.rerender(
      h(RoomsSection, {
        active: true,
        sessionId: "s1",
        collapsed: false,
        onToggleCollapse() {},
        onOpenMember() {},
      }),
    );
    await flush();
    assert.equal(fetchCount, 1, "activating RoomsSection probes /api/rooms once and stays invisible on 404");
    assert.equal(activeView.container.textContent, "");

    live = true;
    await act(async () => {
      window.dispatchEvent(
        new window.CustomEvent("op:ws-message", {
          detail: { type: "room_updated", data: {} },
        }),
      );
    });
    await flush(180);
    assert.match(activeView.container.textContent, /Rooms/);
    assert.match(activeView.container.textContent, /New Room/);
  });

  test("renders roster, opens Split View, posts @mention messages, manages work items, creates rooms, and refreshes on WS events", async () => {
    const state = {
      rooms: [
        {
          room_id: "r1",
          name: "Bus Launch",
          goal: "Unify cross-harness rooms",
          project_id: "p1",
          lead_session_id: "s1",
          status: "open",
        },
      ],
      details: {
        r1: {
          room_id: "r1",
          name: "Bus Launch",
          goal: "Unify cross-harness rooms",
          status: "open",
          members: [
            { role: "orchestrator", session_id: "s1", harness: "openprogram", busy: false, title: "Lead Chat", unread_count: 0 },
            { role: "coder", session_id: "local_coder", branch_id: "head_c1", harness: "codex", busy: true, title: "Codex Worker", unread_count: 2 },
          ],
          messages: [
            { seq: 1, sender_role: "orchestrator", text: "Kickoff @coder please wire endpoints", created_at: 1_700_000_000 },
          ],
          items: [
            { item_id: "w1", title: "Implement REST routes", owner_role: "coder", status: "in_progress" },
          ],
        },
      },
    };

    const requests = [];
    globalThis.fetch = window.fetch = async (url, init = {}) => {
      const method = init.method ?? "GET";
      const parsedBody = init.body ? JSON.parse(init.body) : null;
      requests.push([method, String(url), parsedBody]);
      const u = String(url);

      if (method === "GET" && u.startsWith("/api/rooms?")) {
        return new Response(JSON.stringify({ rooms: state.rooms }), { status: 200 });
      }
      if (method === "GET" && u.startsWith("/api/rooms/r1")) {
        return new Response(JSON.stringify({ room: state.details.r1 }), { status: 200 });
      }
      if (method === "POST" && u === "/api/rooms/r1/messages") {
        const nextSeq = state.details.r1.messages.length + 1;
        state.details.r1 = {
          ...state.details.r1,
          messages: [
            ...state.details.r1.messages,
            { seq: nextSeq, sender_role: "owner", text: parsedBody.text, created_at: 1_700_000_100 },
          ],
        };
        return new Response(JSON.stringify({ result: { seq: nextSeq } }), { status: 200 });
      }
      if (method === "PATCH" && u === "/api/rooms/r1/items/w1") {
        state.details.r1 = {
          ...state.details.r1,
          items: state.details.r1.items.map((it) =>
            it.item_id === "w1" ? { ...it, status: "completed" } : it,
          ),
        };
        return new Response(JSON.stringify({ result: { ok: true } }), { status: 200 });
      }
      if (method === "POST" && u === "/api/rooms/r1/items") {
        state.details.r1 = {
          ...state.details.r1,
          items: [
            ...state.details.r1.items,
            { item_id: "w2", title: parsedBody.title, owner_role: parsedBody.owner_role || "", status: "open" },
          ],
        };
        return new Response(JSON.stringify({ result: { item_id: "w2" } }), { status: 200 });
      }
      if (method === "POST" && u === "/api/rooms") {
        const created = { room_id: "r2", name: parsedBody.name, goal: parsedBody.goal, status: "open" };
        state.rooms = [...state.rooms, created];
        state.details.r2 = { ...created, members: [], messages: [], items: [] };
        return new Response(JSON.stringify({ room: created }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    };

    const openedSplits = [];
    activeView = await render(
      h(RoomsSection, {
        active: true,
        sessionId: "s1",
        projectId: "p1",
        collapsed: false,
        onToggleCollapse() {},
        onOpenMember: (sid, branch, split) => openedSplits.push([sid, branch, split]),
      }),
    );
    await flush(40);

    // 1. Roster renders @orchestrator and @coder + unread badge; clicking @coder opens Split View.
    assert.match(activeView.container.textContent, /Rooms · 1/);
    assert.match(activeView.container.textContent, /Bus Launch/);
    assert.match(activeView.container.textContent, /@coder/);
    assert.match(activeView.container.textContent, /Codex Worker/);

    const coderRowBtn = [...activeView.container.querySelectorAll('[role="listitem"] button')].find((b) =>
      b.textContent?.includes("@coder"),
    );
    assert.ok(coderRowBtn);
    await act(async () => {
      coderRowBtn.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    assert.deepEqual(openedSplits, [["local_coder", "head_c1", true]]);

    // 2. Quick @coder chip inserts @coder into board input; clicking Post sends message & renders it.
    const coderChip = [...activeView.container.querySelectorAll("button")].find((b) => b.textContent === "@coder");
    assert.ok(coderChip);
    await act(async () => {
      coderChip.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    const boardInput = activeView.container.querySelector('[aria-label="Message board input"]');
    assert.equal(boardInput.value, "@coder ");

    await act(async () => {
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(boardInput), "value").set.call(
        boardInput,
        "@coder run tests",
      );
      boardInput.dispatchEvent(new window.Event("input", { bubbles: true }));
    });
    const postBtn = activeView.container.querySelector('[aria-label="Post message"]');
    await act(async () => {
      postBtn.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    await flush(40);
    assert.ok(
      requests.some(([m, u, body]) => m === "POST" && u === "/api/rooms/r1/messages" && body?.text === "@coder run tests"),
    );
    assert.match(activeView.container.textContent, /#2 @owner/);
    assert.match(activeView.container.textContent, /run tests/);

    // 3. Work items MotionDrawer: expand, mark w1 complete, add w2.
    const workToggle = [...activeView.container.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Work items (1)"),
    );
    assert.ok(workToggle);
    await act(async () => {
      workToggle.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    const completeBtn = activeView.container.querySelector('[aria-label="Complete Implement REST routes"]');
    assert.ok(completeBtn);
    await act(async () => {
      completeBtn.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    await flush(40);
    assert.ok(
      requests.some(([m, u, body]) => m === "PATCH" && u === "/api/rooms/r1/items/w1" && body?.action === "complete"),
    );

    const itemInput = activeView.container.querySelector('[aria-label="New work item title"]');
    await act(async () => {
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(itemInput), "value").set.call(
        itemInput,
        "Verify docs parity",
      );
      itemInput.dispatchEvent(new window.Event("input", { bubbles: true }));
    });
    const addItemBtn = [...activeView.container.querySelectorAll("button")].find((b) => b.textContent === "Add");
    await act(async () => {
      addItemBtn.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    await flush(40);
    assert.ok(
      requests.some(([m, u, body]) => m === "POST" && u === "/api/rooms/r1/items" && body?.title === "Verify docs parity"),
    );

    // 4. Add Member dialog spawns a new @reviewer specialist via POST /api/rooms/r1/members.
    const openAddMemberBtn = activeView.container.querySelector('[aria-label="Add member to room"]');
    await act(async () => {
      openAddMemberBtn.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    const roleField = activeView.container.querySelector("#room-member-role");
    assert.ok(roleField);
    await act(async () => {
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(roleField), "value").set.call(roleField, "@reviewer");
      roleField.dispatchEvent(new window.Event("input", { bubbles: true }));
    });
    const spawnBtn = [...activeView.container.querySelectorAll("button")].find((b) =>
      b.textContent?.includes("Spawn & Wake"),
    );
    await act(async () => {
      spawnBtn.dispatchEvent(new window.Event("click", { bubbles: true }));
    });
    await flush(40);
    assert.ok(
      requests.some(
        ([m, u, body]) =>
          m === "POST" && u === "/api/rooms/r1/members" && body?.action === "spawn" && body?.role === "reviewer",
      ),
    );

    // 4. Live `op:ws-message` (`room_message_posted`) triggers coalesced refresh.
    state.details.r1 = {
      ...state.details.r1,
      messages: [
        ...state.details.r1.messages,
        { seq: 3, sender_role: "coder", text: "@orchestrator all green!", created_at: 1_700_000_200 },
      ],
    };
    await act(async () => {
      window.dispatchEvent(
        new window.CustomEvent("op:ws-message", {
          detail: { type: "room_message_posted", data: { room_id: "r1", seq: 3 } },
        }),
      );
    });
    await flush(180);
    assert.match(activeView.container.textContent, /#3 @coder/);
    assert.match(activeView.container.textContent, /all green!/);
  });
});
