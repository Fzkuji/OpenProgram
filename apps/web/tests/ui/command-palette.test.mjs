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
    return nextResolve(specifier, context);
  },
});

const { paletteOpensFrom, paletteSessions, PALETTE_SESSION_LIMIT, PALETTE_IDLE_LIMIT } = await import("../../lib/command-palette.ts");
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
});
