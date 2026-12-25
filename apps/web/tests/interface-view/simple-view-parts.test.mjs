// The parts that draw something else in the simple view: the steps of a reply
// and a request for permission.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader();
installDom({ pathname: "/chat", storage: { "openprogram.interface": '{"simple":true}' } });
globalThis.fetch = async () => new Response(JSON.stringify({ ok: true }), { status: 200 });

const { createElement: h } = await import("react");
const { ExecutionStrip, FunctionStep } = await import("../../components/chat/messages/execution/execution-strip.tsx");
const { PlainApproval, PlainParameters } = await import("../../components/chat/composer/modes/question/approvals/plain-approval.tsx");
const store = await import("../../lib/interface-view/store.ts");

let view;
afterEach(async () => { await view?.unmount(); view = undefined; });

const step = (tool, input, more = {}) => h(FunctionStep, {
  key: tool, block: { type: "tool", tool, input: JSON.stringify(input), tool_call_id: tool, state: "done", result: "ok", ...more },
});

test("steps are sentences, a failure says so, and one click brings the details back", async () => {
  view = await render(h(ExecutionStrip, { label: "3 steps", defaultOpen: true },
    step("bash", { command: "pandoc letter.md -o letter.pdf --toc" }),
    step("write", { file_path: "/work/notes.md", content: "secret draft" }),
    step("web_fetch", { url: "https://example.com/a" }, { state: "failed", result: "ECONNRESET" })));
  if (!view.container.querySelector(".tl-body, [data-open='1']")) await view.act(() => view.container.querySelector(".tl-toggle").click());
  const text = () => view.container.textContent;
  assert.match(text(), /Ran a command on the computer/);
  assert.match(text(), /Wrote notes\.md/);
  assert.match(text(), /This step did not work/);
  assert.doesNotMatch(text(), /pandoc|secret draft|ECONNRESET/);
  await view.act(async () => {
    [...view.container.querySelectorAll("button")].find((node) => node.textContent.includes("Show all details")).click();
  });
  assert.equal(store.interfaceView().simple, false);
  assert.match(text(), /pandoc letter\.md/);
  assert.doesNotMatch(text(), /Show all details/);
});

test("a request says what it means, what the Agent says of it, and how long each answer holds", async () => {
  view = await render(h(PlainApproval, {
    tool: "bash", args: { command: "rm -r build", description: "Remove the old build" },
    outsideSandbox: true, allowedScopes: ["once", "session", "always"],
  }));
  const text = view.container.textContent;
  for (const part of [/run the command below/, /lifts that limit/, /The Agent describes it as: Remove the old build/,
    /“Allow once” is for this one request/, /“Allow this conversation”/, /Settings > Permissions/]) assert.match(text, part);
  await view.rerender(h(PlainApproval, { tool: "bash", args: {}, outsideSandbox: false, allowedScopes: ["once"] }));
  assert.doesNotMatch(view.container.textContent, /this conversation|Always allow|describes it/);
  await view.rerender(h(PlainApproval, { tool: "read", args: {}, outsideSandbox: false, allowedScopes: ["once", "always_path"] }));
  assert.match(view.container.textContent, /changes nothing.*“Always allow this path”/s);
  await view.rerender(h(PlainApproval, { tool: "exit_plan_mode", args: {}, outsideSandbox: false }));
  assert.equal(view.container.textContent, "", "a plan says itself what it asks");
});

test("every argument of a request is shown whole", async () => {
  const body = "line\n".repeat(400);
  view = await render(h(PlainParameters, { args: { path: "/work/a.md", content: body, mode: { deep: [1, 2] } } }));
  const values = [...view.container.querySelectorAll("dd")].map((node) => node.textContent);
  assert.equal(values[0], "/work/a.md");
  assert.equal(values[1], body);
  assert.match(values[2].replace(/\s/g, ""), /\{"deep":\[1,2\]\}/);
});
