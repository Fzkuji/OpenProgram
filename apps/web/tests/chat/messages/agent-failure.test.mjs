/** The headline of a turn an outside agent could not run: its reason in both languages. */
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";

installLoader();
const { agentFailure } = await import("../../../lib/chat/transcript/agent-failure.ts");
const en = (said) => agentFailure(said, "", (e) => e);
const zh = (said) => agentFailure(said, "", (_e, z) => z);

test("names what is missing, in both languages", () => {
  for (const [said, english, chinese] of [
    ["Claude Code is not installed on this computer.", /^Claude Code is not installed on this computer\. Install it/, /没有安装 Claude Code/],
    ["[error] LLMError: Cursor's cursor-agent is not installed on this computer.", /^Cursor's cursor-agent is not/, /没有安装 Cursor's cursor-agent/],
    ["Codex: Codex did not start: Codex is not installed on this computer.", /^Codex is not installed on this computer/, /没有安装 Codex/],
    ["Codex is not installed on build-host. Run `npm i -g @openai/codex` there, then send the message again.", /on build-host/, /build-host 上没有安装 Codex/],
    ["This conversation is on machine 'lab', which no longer exists. Add it back in Settings > Devices.", /machine lab, which was removed/, /机器 lab 上，但该机器已被移除/],
    ["This conversation is on machine 'lab', but it is switched off. Change it in Settings > Devices.", /cannot be used now/, /现在不能使用/],
    ["claude-code cannot enforce the host sandbox. Select OpenProgram to run this task with these requirements.", /Sandbox is on/, /关闭沙箱/],
    ["The agent this conversation runs in was removed from OpenProgram. Choose another one in the Harness menu.", /was removed from OpenProgram/, /已从 OpenProgram 移除/],
    ["Pi: `pi-acp` was not found on this computer.", /command pi-acp was not found/, /找不到这个 Agent 的命令 pi-acp/],
    ["Codex did not start: exit code 1", /^Codex did not start/, /^Codex 没有启动/],
    ["Codex stopped", /^Codex ended before/, /^Codex 在回复完成前退出/],
  ]) {
    assert.match(en(said) ?? "", english, said);
    assert.match(zh(said) ?? "", chinese, said);
  }
});

test("leaves every other failure alone", () => {
  for (const said of ["", "HTTP 500: the server had an error", "The stream stopped early because the model hit max tokens"]) {
    assert.equal(en(said), null, said);
  }
  const stored = "Codex is not installed on this computer.";
  assert.equal(agentFailure(undefined, stored, (e) => e), null, "a reply that says so is no failure");
  assert.match(agentFailure(undefined, `[error] LLMError: ${stored}`, (e) => e), /^Codex is not installed/);
});
