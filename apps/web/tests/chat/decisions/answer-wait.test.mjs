/** An answer names its conversation, so a Worker that does not know the
 *  execution can still pass it to the computer the conversation is on. */
import assert from "node:assert/strict";
import test from "node:test";

import { installLoader } from "../../_support/load.mjs";

installLoader({ stubs: { "@/lib/format-utils/toast": "export const showToast = () => {};" } });
const { sendWaitAnswer } = await import("../../../lib/chat/decisions/answer-wait.ts");

test("an answer and a decline carry the conversation they belong to", async () => {
  const requests = [];
  const previous = globalThis.fetch;
  globalThis.fetch = async (path, init) => {
    const body = JSON.parse(init.body);
    requests.push([path, init.headers["X-OpenProgram-Session-Id"], body.payload.wait_id]);
    return { ok: true, status: 200, json: async () => ({ command: { command_id: body.command_id, status: "applied" } }) };
  };
  try {
    const decision = { sessionId: "s-remote", executionId: "exec-remote", expectedVersion: 3, waitGeneration: 0, kind: "approval" };
    const resolved = [];
    for (const [id, action] of [["w1", "execution.wait.answer"], ["w2", "execution.wait.decline"]]) {
      assert.equal(await sendWaitAnswer({ ...decision, id }, action, "Yes", en => en, done => resolved.push(done)), true);
    }
    assert.deepEqual(resolved, ["w1", "w2"]);
  } finally {
    globalThis.fetch = previous;
  }
  assert.deepEqual(requests, [
    ["/api/execution/wait/answer", "s-remote", "w1"],
    ["/api/execution/wait/decline", "s-remote", "w2"],
  ]);
});
