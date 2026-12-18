// A reply being written: a word redraws the block it is in, and nothing
// else of the reply, however many steps or chunks that has.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader();
installDom({ pathname: "/s/main" });
const { createElement: h } = await import("react");
const { useSessionStore } = await import("../../../../lib/session-store/index.ts");
const { flushTextFrames, queueTextFrame } = await import("../../../../lib/net/ws/text-frames.ts");
const { setDefaultTranscriptView } = await import("../../../../lib/prefs/transcript-view.ts");
const { MessageRow } = await import("../../../../components/chat/messages/list/rows/message-rows.tsx");

const VIEW = "main";
let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
  setDefaultTranscriptView("normal");
});
const $ = (selector) => view.container.querySelector(selector);
const store = () => useSessionStore.getState();

/** A finished step that counts how often it is read. */
function step(n, counter) {
  const block = { type: "tool", id: `call_${n}`, tool_call_id: `call_${n}`, input: JSON.stringify({ command: `ls ${n}` }), result: "ok" };
  return Object.defineProperty(block, "tool", { enumerable: true, get() { counter.reads += 1; return "bash"; } });
}

async function open(blocks) {
  useSessionStore.setState({
    currentSessionId: VIEW, rowsByView: { [VIEW]: { r: {
      id: "r", role: "assistant", rowKind: "assistant", status: "running", timestamp: 1,
      content: blocks.filter((block) => block.type === "text").map((block) => block.text).join(""), blocks,
    } } }, messageOrder: { [VIEW]: ["r"] }, overlaysByView: {}, heldFramesByView: {},
  });
  view = await render(h(MessageRow, { id: "r" }));
}
const say = (itemIndex, text, type = "text") => view.act(() => {
  const held = store().rowsByView[VIEW].r.blocks[itemIndex];
  queueTextFrame({ rowId: "r", itemId: `${type}:${itemIndex}`, itemIndex, offset: held?.text?.length ?? 0, type, text });
  flushTextFrames();
});

test("a word under hundreds of steps is drawn without reading one of them", async () => {
  const counter = { reads: 0 };
  await open([...Array.from({ length: 300 }, (_, n) => step(n, counter)), { type: "text", id: "text:0", text: "Now" }]);
  counter.reads = 0;
  await say(300, " the answer");
  await say(300, " is **42**");
  assert.equal($(".md-rendered").textContent.trim(), "Now the answer is 42");
  assert.ok($(".md-rendered strong"));
  assert.equal(counter.reads, 0);
});

test("finished chunks keep their nodes while the last one grows", async () => {
  await open([{ type: "text", id: "text:0", text: "# Title\n\nOne\n\nTw" }]);
  const [title, one, two] = $(".md-rendered").children;
  await say(0, "o and `code`\n\nThr");
  await say(0, "ee");
  const after = $(".md-rendered").children;
  assert.equal(after[0], title);
  assert.equal(after[1], one);
  assert.notEqual(after[2], two, "the open chunk is drawn again");
  assert.deepEqual([...after].map((node) => node.textContent), ["Title", "One", "Two and code", "Three"]);
});

test("a long text is a row of parts that hold the blocks in order", async () => {
  const parts = () => [...view.container.querySelectorAll(".md-rendered")];
  const lines = Array.from({length: 90}, (_, n) => `Line ${n}`);
  // The part is full after forty blocks, but a heading has margins of its own.
  lines.splice(40, 0, "## Forty");
  await open([{ type: "text", id: "text:0", text: lines.join("\n\n") }]);
  assert.deepEqual(parts().map((part) => part.childElementCount), [42, 40, 9]);
  assert.deepEqual(parts().flatMap((part) => [...part.children].map((node) => node.textContent.trim())),
    lines.map((line) => line.replace("## ", "")));
  const [first, second] = parts();
  await say(0, "\n\nNext\n\nAnd the last");
  assert.deepEqual(parts().slice(0, 2), [first, second]);
  assert.equal(parts().at(-1).lastElementChild.textContent, "And the last");
});

test("a first block that becomes a table goes back to the part before", async () => {
  const parts = () => [...view.container.querySelectorAll(".md-rendered")].map((part) => part.childElementCount);
  await open([{ type: "text", id: "text:0", text: Array.from({length: 40}, (_, n) => `Line ${n}`).join("\n\n") }]);
  await say(0, "\n\n| a | b |");
  assert.deepEqual(parts(), [40, 1]);
  await say(0, "\n|---|---|\n| 1 | 2 |");
  assert.deepEqual(parts(), [41]);
  assert.ok($(".md-rendered > .md-table:last-child table"));
});

test("a text that did not just grow is drawn from the start", async () => {
  await open([{ type: "text", id: "text:0", text: "One\n\nTwo" }]);
  await view.act(() => store().writeView(VIEW, {
    order: ["r"], rows: { r: { ...store().rowsByView[VIEW].r, blocks: [{ type: "text", id: "text:0", text: "Uno\n\nTwo" }] } },
  }));
  assert.deepEqual([...$(".md-rendered").children].map((node) => node.textContent), ["Uno", "Two"]);
});

test("an open thought follows its text, and the text after it is drawn when it starts", async () => {
  setDefaultTranscriptView("verbose");
  await open([{ type: "thinking", id: "thinking:0", text: "First idea" }]);
  await say(0, "\n\nSecond idea", "thinking");
  assert.match($(".tl-body").textContent, /Second idea/);
  await say(1, "Answer");
  await say(1, " done");
  assert.equal($(".message-content").textContent.trim(), "Answer done");
});

test("the settled reply draws the whole text it was given", async () => {
  await open([{ type: "text", id: "text:0", text: "Half" }]);
  await say(0, " way");
  const row = store().rowsByView[VIEW].r;
  await view.act(() => store().writeView(VIEW, {
    order: ["r"], rows: { r: { ...row, status: "done", content: "Half way there", blocks: [{ type: "text", id: "text:0", text: "Half way there" }] } },
  }));
  assert.equal($(".message-content").textContent.trim(), "Half way there");
});

const write = (change) => view.act(() => {
  const row = store().rowsByView[VIEW].r;
  store().writeView(VIEW, { order: ["r"], rows: { r: { ...row, ...change(row) } } });
});

test("a reply's end keeps every node of the text it wrote", async () => {
  await open([{ type: "text", id: "text:0", text: "# Title\n\nOne\n\n- a\n- b\n\nTw" }]);
  await say(0, "o");
  const nodes = [...$(".md-rendered").children];
  const text = "# Title\n\nOne\n\n- a\n- b\n\nTwo";
  await write(() => ({ status: "done", content: text, blocks: [{ type: "text", id: "text:0", text, index: 0 }] }));
  assert.deepEqual([...$(".md-rendered").children], nodes);
  assert.equal(nodes.length, 4);
});

test("a passage keeps its nodes when a step follows it", async () => {
  await open([{ type: "text", id: "text:0", text: "One\n\nTwo" }]);
  const nodes = [...$(".md-rendered").children];
  await write((row) => ({ blocks: [...row.blocks, step(1, { reads: 0 })] }));
  assert.ok($(".tl"));
  assert.deepEqual([...$(".md-rendered").children], nodes);
});
