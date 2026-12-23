// The memory editor: what waits while the server may hold a text the editor
// no longer shows (a save that was not answered, then undone).
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  replace: {
    "/components/memory/parts.tsx": [
      "import { createElement as h } from 'react';",
      "export const EditorPanel = ({ state, onChange, onDelete, tools, notices, detail }) => h('div', null, tools, notices, detail,",
      "  h('output', null, state.content), h('button', { type: 'button', onClick: () => onChange('changed') }, 'type'),",
      "  onDelete && h('button', { type: 'button', onClick: onDelete }, 'Delete'));",
    ].join("\n"),
  },
});
installDom();

const { createElement: h } = await import("react");
const { MemoryDocument } = await import("../../../components/memory/document.tsx");
const { memoryDraft } = await import("../../../components/memory/data/autosave.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const reply = (body) => ({ ok: true, status: 200, json: async () => body });

test("deleting and restoring wait for a save that was not answered, also after it was undone", async (t) => {
  t.mock.method(console, "warn", () => {});
  let offline = true;
  globalThis.fetch = async (url, init) => {
    if (String(url).includes("/history")) return reply({ entries: [{ revision: "a".repeat(40), timestamp: "2026-01-01T00:00:00Z", message: "edit" }], diff: "" });
    if (init?.method !== "PUT") return reply({ content: "before" });
    if (offline) throw new TypeError("Failed to fetch");
    return reply({ content: JSON.parse(init.body).content });
  };
  const url = "/api/memory/topics/note.md";
  const view = await render(h(MemoryDocument, { path: "note.md", url, title: "Note", meta: [], onDelete: () => {} }));
  const button = (label) => [...view.container.querySelectorAll("button")].find((el) => el.textContent.trim() === label);
  const draft = memoryDraft(url);
  // A failed assertion must not leave the save being tried again for ever.
  t.after(async () => { offline = false; await draft.flush(); await view.unmount(); });
  await view.act(settle);
  await view.act(async () => { button("History").click(); await settle(); });
  await view.act(settle);
  assert.ok(button("Delete"));
  assert.equal(button("Restore this version").disabled, false);

  await view.act(async () => { button("type").click(); await draft.flush(); });
  await view.act(() => draft.undo());
  assert.equal(draft.state.content, draft.state.base);
  assert.ok(!button("Delete"));
  assert.equal(button("Restore this version").disabled, true);

  offline = false;
  await view.act(async () => { await draft.flush(); await draft.flush(); });
  assert.equal(draft.state.base, "before");
  assert.ok(button("Delete"));
  assert.equal(button("Restore this version").disabled, false);
});
