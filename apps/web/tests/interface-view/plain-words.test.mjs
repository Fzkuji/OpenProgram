// What the simple view says, and what hiding personal information finds: both without a DOM.
import assert from "node:assert/strict";
import { test } from "node:test";

const { summarizeToolGroup, livePhrase } = await import("../../components/chat/messages/execution/tool-group-summary.ts");
const { plainParameters, plainRequest } = await import("../../lib/interface-view/plain-request.ts");
const { personalMatcher } = await import("../../lib/interface-view/personal-text.ts");

const en = (text) => text;
const zh = (_en, text) => text;
const tool = (name, input = {}, more = {}) =>
  ({ type: "tool", tool: name, input: JSON.stringify(input), tool_call_id: `${name}-${JSON.stringify(input)}`, result: "ok", ...more });

test("a group of steps reads as one sentence in ordinary words", () => {
  const group = [
    tool("bash", { command: "npm test -- --watch=false" }),
    tool("grep", { pattern: "^export.*use[A-Z]" }),
    tool("edit", { file_path: "/work/report.md", old_string: "a\nb", new_string: "a\nc\nd" }),
    tool("web_fetch", { url: "https://example.com/hours?x=1" }),
    tool("mcp__plan__set_state", {}),
  ];
  const plain = summarizeToolGroup(group, { text: en, plain: true });
  assert.equal(plain.label, "Ran a command on the computer, searched the files, changed report.md, read example.com, used a tool");
  assert.deepEqual([plain.added, plain.removed], [null, null], "no line counts");
  assert.equal(summarizeToolGroup(group, { text: zh, plain: true }).label,
    "在电脑上执行了 1 条命令，在文件中查找了内容，修改了 report.md，阅读了 example.com 的网页，使用了 1 个工具");
  const full = summarizeToolGroup(group, { text: en });
  assert.match(full.label, /searched for "\^export/);
  assert.equal(full.added, 2);
});

test("the Agent's own description names a command, and a step at work is told in the present", () => {
  const command = tool("bash", { command: "python run.py", description: "Evaluate 100 samples" });
  assert.equal(summarizeToolGroup([command], { text: en, plain: true }).label, "Ran a command: Evaluate 100 samples");
  assert.equal(summarizeToolGroup([command], { text: en }).label, "Ran a command", "the full view shows the command itself");
  const running = { text: en, plain: true, active: true, runningIds: new Set([command.tool_call_id]) };
  assert.equal(livePhrase([command], running), "running a command: Evaluate 100 samples");
  assert.equal(summarizeToolGroup([], { text: en, plain: true }).label, "Steps");
});

test("a request says what allowing it means and lists every argument whole", () => {
  assert.match(plainRequest("bash", en), /can read, change or delete files/);
  assert.match(plainRequest("Bash:sandbox-escalation", en), /command/);
  assert.match(plainRequest("mcp__mail__send", en), /tool named below/);
  assert.match(plainRequest("read", zh), /不会更改任何东西/);
  // A plan and Codex's request for more access say themselves what they ask.
  for (const own of ["permissions", "exit_plan_mode", "ExitPlanMode", "", undefined]) assert.equal(plainRequest(own, en), "");
  const long = "x".repeat(5000);
  assert.deepEqual(plainParameters({ file_path: "/a", content: long, retries: 3, constructor: "c", empty: "" }, en), [
    { key: "file_path", label: "File", value: "/a" },
    { key: "content", label: "Text", value: long },
    { key: "retries", label: "retries", value: "3" },
    { key: "constructor", label: "constructor", value: "c" },
  ]);
});

test("addresses, home folders and the given names are found, ordinary words are not", () => {
  const find = personalMatcher(["Will", "DESKTOP-9A1", "张三", "O'Neil (x)"]);
  const found = (text) => find(text).map(([start, end]) => text.slice(start, end));
  assert.deepEqual(found("mail bob.x@mail.example.com now"), ["bob.x@mail.example.com"]);
  assert.deepEqual(found("shortened f***@gmail.com"), ["f***@gmail.com"]);
  assert.deepEqual(found("C:\\Users\\John Smith\\x and /home/amy"), ["John Smith", "amy"]);
  assert.deepEqual(found("/Users/Shared/x"), []);
  assert.deepEqual(found("c:\\users\\amy\\x and https://api.example.com/users/list/x"), ["amy"]);
  assert.deepEqual(found("will Will Willow"), ["Will"]);
  assert.deepEqual(found("desktop-9a1 is on"), ["desktop-9a1"]);
  assert.deepEqual(found("我叫张三，你好"), ["张三"]);
  assert.deepEqual(found("O'Neil (x)"), ["O'Neil (x)"]);
  assert.deepEqual(found("react@1.2.3 a@b @types/node"), []);
  assert.deepEqual(personalMatcher([])("nothing"), []);
});

test("a long line takes no time that grows with its square", () => {
  const find = personalMatcher(["Will"]);
  const started = performance.now();
  find(`${"a".repeat(50_000)}@`);
  find(`${"x ".repeat(100_000)}@`);
  assert.ok(performance.now() - started < 1500);
});
