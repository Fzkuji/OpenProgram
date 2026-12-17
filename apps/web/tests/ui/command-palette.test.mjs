import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";

// The sidebar helpers module pulls in the runtime bridge; the palette only
// needs its activity timestamp.
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@/components/sidebar/sessions/helpers") {
      return {
        url: `data:text/javascript,${encodeURIComponent("export const activityTs = (c) => c.updated_at || c.created_at || 0;")}`,
        shortCircuit: true,
      };
    }
    if (specifier === "./session-link") {
      return nextResolve("./session-link.ts", context);
    }
    return nextResolve(specifier, context);
  },
});

const { parseSessionLink } = await import("../../lib/session-link.ts");
const {
  COMMAND_PALETTE_OPEN_EVENT,
  PALETTE_TABS,
  matchesPaletteTokens,
  openCommandPalette,
  paletteOpensFrom,
  paletteSessions,
  sessionStatusTone,
  shortenHomePath,
  splitHighlightTokens,
  stepPaletteTab,
  PALETTE_SESSION_LIMIT,
  PALETTE_IDLE_LIMIT,
} = await import("../../lib/command-palette.ts");
const { actionFires, defaultBindings } = await import("../../lib/keybindings/core.ts");
const { strokeMatches } = await import("../../lib/keybindings/keyboard-event.ts");

const key = (overrides = {}) => ({
  key: "k", metaKey: false, ctrlKey: false, altKey: false, shiftKey: false, isComposing: false, target: null,
  ...overrides,
});

test("Cmd+K on macOS and Ctrl+K elsewhere open the palette", () => {
  const mac = defaultBindings({ surfaces: ["web"], platform: "mac" });
  const linux = defaultBindings({ surfaces: ["web"], platform: "linux" });
  const fires = (keys, event) => actionFires(keys, "app.commandPalette", (stroke) => strokeMatches(stroke, key(event)), null);
  assert.equal(fires(mac, { metaKey: true }), true);
  assert.equal(fires(mac, { key: "K", metaKey: true }), true, "Caps Lock still matches");
  assert.equal(fires(mac, { ctrlKey: true }), false, "Ctrl+K stays an editing key on macOS");
  assert.equal(fires(linux, { ctrlKey: true }), true);
  assert.equal(fires(linux, { metaKey: true }), false);
  assert.equal(fires(mac, { metaKey: true, shiftKey: true }), false);
  assert.equal(fires(mac, { metaKey: true, altKey: true }), false);
  assert.equal(fires(mac, { key: "j", metaKey: true }), false);
});

test("a focused terminal keeps the palette key (it clears the terminal)", () => {
  const inTerminal = { closest: (selector) => (selector === ".xterm" ? {} : null) };
  assert.equal(paletteOpensFrom(inTerminal), false);
  assert.equal(paletteOpensFrom({ closest: () => null }), true);
  assert.equal(paletteOpensFrom(null), true);
});

test("sessions are unarchived and newest first, capped", () => {
  const listed = paletteSessions([
    { id: "old", title: "old", updated_at: 10 },
    { id: "archived", title: "gone", updated_at: 99, archived: true },
    { id: "new", title: "new", updated_at: 50 },
    { id: "created-only", title: "c", created_at: 30 },
  ]);
  assert.deepEqual(listed.map((c) => c.id), ["new", "created-only", "old"]);
  const many = Array.from({ length: PALETTE_SESSION_LIMIT + 20 }, (_, i) => ({ id: `s${i}`, title: i === 0 ? "needle-old" : `row-${i}`, updated_at: i }));
  const capped = paletteSessions(many);
  assert.equal(capped.length, PALETTE_SESSION_LIMIT);
  assert.equal(capped[0].id, `s${PALETTE_SESSION_LIMIT + 19}`);
  const idle = paletteSessions(many, "");
  assert.equal(idle.length, PALETTE_IDLE_LIMIT);
  const queryMatches = paletteSessions(many, "needle-old");
  assert.deepEqual(queryMatches.map((c) => c.id), ["s0"], "non-empty query searches beyond the 300 cap");
  const multiToken = paletteSessions([
    { id: "m1", title: "Weekly report", project: "OpenProgram", updated_at: 20 },
    { id: "m2", title: "Weekly report", project: "Other", updated_at: 30 },
  ], "weekly openprogram");
  assert.deepEqual(multiToken.map((c) => c.id), ["m1"], "multi-token query matches across title and project");
});

test("openCommandPalette dispatches the unified palette open event", () => {
  const prevWindow = globalThis.window;
  const target = new EventTarget();
  let fired = 0;
  target.addEventListener(COMMAND_PALETTE_OPEN_EVENT, () => { fired += 1; });
  globalThis.window = target;
  try {
    openCommandPalette();
    assert.equal(fired, 1);
  } finally {
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  }
});

test("stepPaletteTab cycles tabs cleanly and matchesPaletteTokens checks all tokens", () => {
  assert.equal(PALETTE_TABS[0], "all");
  assert.equal(stepPaletteTab("all", 1), "sessions");
  assert.equal(stepPaletteTab("all", -1), "pages");
  assert.equal(stepPaletteTab("pages", 1), "all");
  assert.equal(matchesPaletteTokens("OpenProgram SDK · Personal", "sdk personal"), true);
  assert.equal(matchesPaletteTokens("OpenProgram SDK · Personal", "sdk missing"), false);
});

test("splitHighlightTokens highlights multi-token matches case-insensitively", () => {
  assert.deepEqual(splitHighlightTokens("OpenProgram SDK 架构", ""), [
    { text: "OpenProgram SDK 架构", match: false },
  ]);
  assert.deepEqual(splitHighlightTokens("OpenProgram SDK 架构", "sdk openprogram"), [
    { text: "OpenProgram", match: true },
    { text: " ", match: false },
    { text: "SDK", match: true },
    { text: " 架构", match: false },
  ]);
  assert.deepEqual(splitHighlightTokens("file.ts (v2)", "file.ts (v2)"), [
    { text: "file.ts", match: true },
    { text: " ", match: false },
    { text: "(v2)", match: true },
  ]);
  assert.deepEqual(splitHighlightTokens("fileXts", "file.ts"), [
    { text: "fileXts", match: false },
  ]);
});

test("shortenHomePath compacts user home prefixes", () => {
  assert.equal(shortenHomePath("/Users/fzkuji/Projects/OpenProgram"), "~/Projects/OpenProgram");
  assert.equal(shortenHomePath("/home/alice/work"), "~/work");
  assert.equal(shortenHomePath("C:\\Users\\alice\\work"), "~\\work");
  assert.equal(shortenHomePath("/opt/shared"), "/opt/shared");
  assert.equal(shortenHomePath(null), "");
});

test("sessionStatusTone prioritizes running, needs_input, failed, unread", () => {
  assert.equal(sessionStatusTone({ status: "needs_input", unread: true }, true), "working");
  assert.equal(sessionStatusTone({ status: "needs_input", unread: true }, false), "needs_input");
  assert.equal(sessionStatusTone({ status: "failed", unread: true }, false), "failed");
  assert.equal(sessionStatusTone({ status: "done", unread: true }, false), "unread");
  assert.equal(sessionStatusTone({ status: "done", unread: false }, false), null);
});

test("parseSessionLink extracts sessionId and optional messageId from links and refs", () => {
  assert.deepEqual(parseSessionLink("http://127.0.0.1:18100/s/local_abc123"), {
    sessionId: "local_abc123",
    explicitLink: true,
  });
  assert.deepEqual(parseSessionLink("http://127.0.0.1:18200/s/local_abc123#msg_45"), {
    sessionId: "local_abc123",
    messageId: "msg_45",
    explicitLink: true,
  });
  assert.deepEqual(parseSessionLink("/s/sess_1"), {
    sessionId: "sess_1",
    explicitLink: true,
  });
  assert.deepEqual(parseSessionLink("[source](/s/sess_1#msg_2)"), {
    sessionId: "sess_1",
    messageId: "msg_2",
    explicitLink: true,
  });
  assert.deepEqual(parseSessionLink("http://127.0.0.1:18100/chat?open_session=sess_1#token=SECRET"), {
    sessionId: "sess_1",
    explicitLink: true,
  });
  assert.deepEqual(parseSessionLink("openprogram://session/sess_1"), {
    sessionId: "sess_1",
    explicitLink: true,
  });
  assert.deepEqual(parseSessionLink("openprogram-dev://s/sess_1#msg_9"), {
    sessionId: "sess_1",
    messageId: "msg_9",
    explicitLink: true,
  });
  assert.deepEqual(parseSessionLink("conversation://ext-uuid-1"), {
    sessionId: "ext-uuid-1",
    explicitLink: true,
  });
  assert.deepEqual(parseSessionLink("openprogram/sess_1/msg_7"), {
    sessionId: "sess_1",
    messageId: "msg_7",
    explicitLink: true,
  });
  assert.deepEqual(parseSessionLink("sess_bare_id"), {
    sessionId: "sess_bare_id",
    explicitLink: false,
  });
  assert.equal(parseSessionLink("hello world"), null);
  assert.equal(parseSessionLink("http://127.0.0.1:18200/#token=FjcFKPig4r0etDHFmvJGdHTL2yyTnKtAa3ijIgYfjk0"), null);
  assert.equal(parseSessionLink("ab"), null);
});

test("paletteSessions resolves copied links, archived exact matches, and ranks bare IDs first", () => {
  const convs = [
    { id: "s_recent", title: "Mentioned s_target here", updated_at: 200 },
    { id: "s_target", title: "Target conversation", updated_at: 100 },
    { id: "s_archived", title: "Archived chat", updated_at: 300, archived: true },
  ];
  assert.deepEqual(
    paletteSessions(convs, "http://127.0.0.1:18100/s/s_target").map((c) => c.id),
    ["s_target"],
  );
  assert.deepEqual(
    paletteSessions(convs, "/s/s_archived#msg_1").map((c) => c.id),
    ["s_archived"],
  );
  assert.deepEqual(
    paletteSessions(convs, "s_target").map((c) => c.id),
    ["s_target", "s_recent"],
  );
  assert.deepEqual(
    paletteSessions(convs, "").map((c) => c.id),
    ["s_recent", "s_target"],
  );
  assert.deepEqual(
    paletteSessions(convs).map((c) => c.id),
    ["s_recent", "s_target"],
  );
});
