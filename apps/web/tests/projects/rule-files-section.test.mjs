// Project settings → Rule files of other apps: shown when the folder has some, each with its own switch.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/ui/switch.tsx": "import { createElement as h } from 'react'; export const Switch = ({ checked, onCheckedChange, ...rest }) => h('button', { role: 'switch', 'aria-checked': String(checked), onClick: () => onCheckedChange(!checked), ...rest });",
  },
});
installDom();

const { createElement: h } = await import("react");
const { RuleFilesSection } = await import("../../components/projects/rule-files-section.tsx");
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const reply = (files) => new Response(JSON.stringify({ files }), { status: 200 });
const file = (path, over = {}) => ({ path, owner: "Cursor", globs: [], about: "", applies: "always", used: false, missing: false, ...over });

test("each file says when it applies, and its switch is saved", async () => {
  const sent = [];
  let files = [file(".cursorrules"), file(".claude/rules/api.md", { owner: "Claude Code", applies: "files", globs: ["src/**"] })];
  globalThis.fetch = async (url, init) => {
    if (init?.method === "POST") {
      const body = JSON.parse(init.body);
      sent.push([String(url), body]);
      files = files.map((row) => (row.path === body.path ? { ...row, used: body.used } : row));
    }
    return reply(files);
  };
  const view = await render(h(RuleFilesSection, { projectId: "p 1" }));
  await view.act(settle);
  assert.match(view.container.textContent, /Cursor · In every conversation of this project/);
  assert.match(view.container.textContent, /Claude Code · When the agent opens src\/\*\*/);
  await view.act(async () => { view.container.querySelector('[role="switch"]').click(); await settle(); });
  assert.deepEqual(sent, [["/api/projects/p%201/rule-files", { path: ".cursorrules", used: true }]]);
  assert.equal(view.container.querySelector('[role="switch"]').getAttribute("aria-checked"), "true");
  await view.unmount();
});

test("a project without such files shows nothing", async () => {
  globalThis.fetch = async () => reply([]);
  const view = await render(h(RuleFilesSection, { projectId: "p" }));
  await view.act(settle);
  assert.equal(view.container.textContent, "");
  await view.unmount();
});
