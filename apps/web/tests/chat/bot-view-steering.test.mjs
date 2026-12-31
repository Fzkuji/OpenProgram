import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";

installLoader({
  replace: {
    "/components/chat/messages/turn-files/turn-files-chips.tsx": "export const TurnFilesChips = () => null;",
  },
});

const {
  botReplyParts,
  botReplyText,
  botShows,
  botWorksAfterText,
  botWritten,
  timeBreaks,
  timeBreakSignature,
} = await import("../../lib/chat/transcript/bot-view.ts");
const { joinedReply } = await import("../../lib/chat/transcript/restart-continuation.ts");
const { queuedMessagePayload } = await import("../../lib/chat/send/queued-attachments.ts");
const { buildRailRows, packRailRow, unpackRailRow } = await import("../../components/chat/messages/navigation/message-rail-row.ts");
const { codeSpanPath, localPathHref } = await import("../../lib/files/prose-file-paths.ts");

test("botReplyParts splits text at mid-turn steering boundaries in chronological order", () => {
  const reply = {
    id: "a1",
    role: "assistant",
    rowKind: "assistant",
    status: "done",
    content: "",
    blocks: [
      { type: "text", text: "First I will inspect Antigravity." },
      { type: "tool", tool: "bash", tool_call_id: "t1" },
      { type: "text", text: "Antigravity is running." },
      { type: "steering", message_id: "u_steer", text: "Go control this app", timestamp: 200 },
      { type: "text", text: "Got it, taking control now." },
    ],
  };

  assert.deepEqual(botReplyParts(reply), [
    { kind: "text", text: "First I will inspect Antigravity.\n\nAntigravity is running." },
    { kind: "steering", block: { type: "steering", message_id: "u_steer", text: "Go control this app", timestamp: 200 } },
    { kind: "text", text: "Got it, taking control now." },
  ]);
});

test("botReplyParts supports steer before first text, multiple steers, and unclosed code fences", () => {
  const reply = {
    id: "a1",
    role: "assistant",
    rowKind: "assistant",
    status: "streaming",
    content: "",
    blocks: [
      { type: "steering", message_id: "s0", text: "early steer", timestamp: 10 },
      { type: "text", text: "```py\nx = 1" },
      { type: "steering", message_id: "s1", text: "second steer", timestamp: 20 },
      { type: "text", text: "after steer" },
    ],
  };

  const parts = botReplyParts(reply);
  assert.equal(parts.length, 4);
  assert.equal(parts[0].kind, "steering");
  assert.equal(parts[1].kind, "text");
  assert.equal(parts[2].kind, "steering");
  assert.equal(parts[3].kind, "text");
  assert.equal(botShows(reply), true);
  assert.equal(botWorksAfterText({ blocks: [{ type: "text", text: "hi" }, { type: "steering", message_id: "s1", text: "now" }] }), true);

  // Fence closed within a single pre-steer text segment across tool boundaries.
  const fenced = {
    id: "a2",
    role: "assistant",
    rowKind: "assistant",
    status: "done",
    content: "",
    blocks: [
      { type: "text", text: "```py\nx = 1" },
      { type: "tool", tool: "bash", tool_call_id: "t1" },
      { type: "text", text: "done" },
    ],
  };
  assert.deepEqual(botReplyParts(fenced), [{ kind: "text", text: "```py\nx = 1\n```\n\ndone" }]);
});

test("joinedReply preserves steering blocks across worker restart continuations", () => {
  const cut = botWritten({
    id: "cut",
    role: "assistant",
    rowKind: "assistant",
    status: "interrupted",
    content: "",
    blocks: [
      { type: "text", text: "Part one" },
      { type: "steering", message_id: "u_steer", text: "Please check B", timestamp: 50 },
    ],
  });
  const next = botWritten({
    id: "next",
    role: "assistant",
    rowKind: "assistant",
    status: "done",
    content: "Checked B.",
    blocks: [{ type: "text", text: "Checked B." }],
  });
  const joined = joinedReply([cut], next, (c) => c);
  assert.deepEqual(botReplyParts(joined), [
    { kind: "text", text: "Part one" },
    { kind: "steering", block: { type: "steering", message_id: "u_steer", text: "Please check B", timestamp: 50 } },
    { kind: "text", text: "Checked B." },
  ]);
});

test("timeBreaks ignores inline steering user rows and timeBreakSignature stays stable per token", () => {
  const u1 = { id: "u1", role: "user", rowKind: "user", content: "hi", timestamp: 1000 };
  const s1 = { id: "s1", role: "user", rowKind: "user", content: "steer", steering: true, steeringReplyId: "a1", timestamp: 5000 };
  const a1Empty = { id: "a1", role: "assistant", rowKind: "assistant", status: "streaming", content: "", blocks: [], timestamp: 1005 };
  assert.deepEqual([...timeBreaks([u1, s1, a1Empty]).keys()], ["u1"]);

  const rowsA = { u1, s1, a1: { ...a1Empty, content: "Hel", blocks: [{ type: "text", text: "Hel" }] } };
  const rowsB = { u1, s1, a1: { ...a1Empty, content: "Hello world!", blocks: [{ type: "text", text: "Hello world!" }] } };
  const sigEmpty = timeBreakSignature(["u1", "s1", "a1"], { u1, s1, a1: a1Empty });
  const sigA = timeBreakSignature(["u1", "s1", "a1"], rowsA);
  const sigB = timeBreakSignature(["u1", "s1", "a1"], rowsB);
  assert.notEqual(sigEmpty, sigA);
  assert.equal(sigA, sigB);
});

test("queuedMessagePayload includes image and doc attachment markers even for image-only steers", () => {
  const payload = queuedMessagePayload({
    text: "",
    images: [{
      id: "img1",
      sizeBytes: 4096,
      previewUrl: "data:image/png;base64,AAAA",
      attachment: { type: "image", data: "AAAA", media_type: "image/png", filename: "screenshot.png" },
    }],
    docs: [],
  });
  assert.match(payload.text, /\[attachment: screenshot\.png \(png, 4 KB\)\]/);
  assert.equal(payload.attachments.length, 1);
});

test("buildRailRows keeps parent summary & tasks intact and places mid-turn steer in visual order", () => {
  const rows = {
    u1: { id: "u1", role: "user", rowKind: "user", content: "first prompt" },
    s1: { id: "s1", role: "user", rowKind: "user", content: "steer prompt", steering: true, steeringReplyId: "a1", chapterPinnedAt: 1700 },
    a1: {
      id: "a1",
      role: "assistant",
      rowKind: "assistant",
      status: "done",
      content: "opening answer\n\npost steer answer",
      blocks: [
        { type: "text", text: "opening answer" },
        { type: "steering", message_id: "s1", text: "steer prompt" },
        { type: "text", text: "post steer answer" },
      ],
    },
    u2: { id: "u2", role: "user", rowKind: "user", content: "second prompt" },
    a2: { id: "a2", role: "assistant", rowKind: "assistant", status: "done", content: "second answer" },
  };
  const order = ["u1", "s1", "a1", "u2", "a2"];
  const rail = buildRailRows(order, rows, [
    {
      anchorId: "a1",
      taskId: "T1",
      scope: "",
      title: "Inspect app",
      state: "done",
      earlier: [],
      steps: [{ id: "1", subject: "x", status: "completed" }],
    },
  ]);

  assert.deepEqual(rail.map((r) => r.id), ["u1", "s1", "u2"]);
  assert.equal(rail[0].assistantId, "a1");
  assert.equal(rail[0].assistantSummary, "opening answer");
  assert.equal(rail[0].tasks?.length, 1);
  assert.equal(rail[1].steeringParentId, "a1");
  assert.equal(rail[1].assistantSummary, "post steer answer");
  assert.equal(rail[1].chapter, true);
  assert.equal(rail[2].assistantSummary, "second answer");

  const roundTrip = unpackRailRow(packRailRow(rail[1]));
  assert.equal(roundTrip.steeringParentId, "a1");
});

test("Windows backslash drive paths classify files, folders, and reject bare roots cleanly", () => {
  assert.equal(codeSpanPath("C:\\out\\Makefile"), "C:\\out\\Makefile");
  assert.equal(codeSpanPath("C:\\out\\dir\\"), "C:\\out\\dir\\");
  assert.equal(codeSpanPath("C:\\"), null);
  assert.equal(localPathHref("D:\\Work\\Notes\\todo.md"), "D:\\Work\\Notes\\todo.md");
  assert.equal(localPathHref("D:\\Work\\Notes\\"), "D:\\Work\\Notes\\");
});
