// What a running MCP call says of itself stands in its row and leaves with
// the result; it never becomes part of the conversation.
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({ stubs: {
  "@/components/solar-icons": `import { createElement } from "react"; export const SolarIcon = ({ name }) => createElement("i", { "data-glyph": name });`,
} });
installDom({ pathname: "/chat" });
const { createElement: h } = await import("react");
const { FunctionStep } = await import("../../../../components/chat/messages/execution/execution-strip.tsx");
const { applyChatWsMessage } = await import("../../../../lib/net/ws/chat-stream.ts");

const frame = (event) => applyChatWsMessage({ type: "chat_response", data: { type: "stream_event", session_id: "s1", msg_id: "u1", row_id: "r1", event } });
const says = (id, text) => frame({ type: "tool_progress", tool: "tracker__sync", tool_call_id: id, text });
const row = (id, running, result) => h(FunctionStep, { key: id, sessionId: "s1", running, turnStatus: running ? "streaming" : "done",
  block: { type: "tool", tool: "tracker__sync", tool_call_id: id, input: "{}", ...(result === undefined ? {} : { result }) } });

test("a call's row shows its latest words, and only its own", async () => {
  const rows = (first) => h("div", null, first, row("b", true), row("c", false, "done long ago"));
  const view = await render(rows(row("a", true)));
  const notes = () => [...view.container.querySelectorAll(".tl-step-note")].map(node => node.textContent);
  assert.deepEqual(notes().slice(0, 2), ["", ""]);
  await view.act(() => { says("a", "1/3 · Reading issues"); says("c", "late"); });
  await view.act(() => says("a", "2/3 · Reading comments"));
  assert.deepEqual(notes().slice(0, 2), ["2/3 · Reading comments", ""]);
  assert.doesNotMatch(notes()[2], /late/, "a finished row keeps its result");
  // The result reaches the row with its block; an empty one ends the words too.
  await view.rerender(rows(row("a", true, "")));
  assert.deepEqual(notes().slice(0, 2), ["", ""]);
  await view.unmount();
});
