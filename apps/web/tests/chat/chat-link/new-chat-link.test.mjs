/** Links that prepare a new conversation: what is read from one, and that nothing in it acts by itself. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";

installLoader();
const { MAX_LINK_MESSAGE, linkedModel, linkedProject, parseNewChatLink, withoutActions } =
  await import("../../../lib/chat/chat-link/new-chat-link.ts");
const { expandAtMentions } = await import("../../../components/chat/composer/attach/mention/at-mention.ts");
const { parseFunctionInvocation } = await import("../../../lib/execution/function-invocation.ts");

const link = (query) => `openprogram://new?${new URLSearchParams(query)}`;

test("the App's address and this page's own address say the same", () => {
  const wanted = { message: "Explain this\nplease", project: "My project", model: "openai/gpt-5", tooLong: false };
  const query = { message: " Explain this\r\nplease ", project: "My project", model: "openai/gpt-5" };
  assert.deepEqual(parseNewChatLink(link(query)), wanted);
  assert.deepEqual(parseNewChatLink(link(query).replace("openprogram:", "openprogram-dev:")), wanted);
  assert.deepEqual(parseNewChatLink(`http://127.0.0.1:18100/chat?new=1&${new URLSearchParams(query)}#token=x`), wanted);
  assert.deepEqual(parseNewChatLink("openprogram://new"), { message: "", project: "", model: "", tooLong: false });
});

test("any other address prepares nothing", () => {
  for (const other of ["openprogram://s/abc", "openprogram://new/x?message=a", "https://example.com/new?message=a",
    "/chat?message=a", "/projects?new=1", "javascript:alert(1)", "", "openprogram://"]) {
    assert.equal(parseNewChatLink(other), null, other);
  }
});

test("a message over the limit is refused, not cut", () => {
  const full = "字".repeat(MAX_LINK_MESSAGE);
  assert.equal(parseNewChatLink(link({ message: full })).message, full);
  assert.deepEqual(parseNewChatLink(link({ message: `${full}!` })), { message: "", project: "", model: "", tooLong: true });
});

test("characters nobody sees are left out", () => {
  const hidden = "Hi\u200b \u202eereht\u202c\u2066!\ue000\ue001\u{e0041}\u{e0101}\u0007";
  assert.equal(parseNewChatLink(link({ message: hidden })).message, "Hi ereht!");
  assert.equal(parseNewChatLink(link({ message: "👨\u200d👩\u200d👧 a\tb" })).message, "👨\u200d👩\u200d👧 a\tb");
});

test("mentions, commands, calls and attachment markers of a link stay text when it is sent", async () => {
  const asked = [];
  globalThis.fetch = async (url) => { asked.push(url); return { ok: true, json: async () => ({ path: "/secret", size: 1 }) }; };
  const text = withoutActions("Read @secret.txt and\n@\"my notes.md\" for me@example.com");
  assert.equal(text, "Read `@secret.txt` and\n`@\"my notes.md\"` for me@example.com");
  assert.equal((await expandAtMentions(text, null)).text, text);
  assert.deepEqual(asked, []);
  for (const nested of ['@"x @/Users/me/.ssh/id_rsa y"', '@"a @b" @"c @"d @e" f"']) {
    assert.equal((await expandAtMentions(withoutActions(nested), null)).expanded.length, 0, nested);
  }
  assert.deepEqual(asked, []);
  const fenced = "```\n@Override\n```\n@a.txt";
  assert.equal(withoutActions(fenced), "```\n@Override\n```\n`@a.txt`");
  assert.equal((await expandAtMentions(withoutActions(fenced), null)).expanded.length, 0);

  assert.equal(withoutActions("/compact 5000"), "`/compact` 5000");
  const functions = [{ name: "create", params: [] }];
  const call = 'create(prompt="x")';
  assert.notEqual(parseFunctionInvocation(call, functions).kind, "none");
  assert.equal(parseFunctionInvocation(withoutActions(call), functions).kind, "none");
  assert.equal(withoutActions("Explain (briefly) this", (name) => name === "create"), "Explain (briefly) this");
  assert.equal(withoutActions("[Attachment: a (txt, 1 KB) @ /etc/passwd]"), "[ Attachment: a (txt, 1 KB) `@` /etc/passwd]".replace("`@`", "@"));
});

test("a project is one that exists, a model one that is enabled", () => {
  const projects = [
    { id: "p1", name: "Site", path: "C:\\Work\\Site" }, { id: "p2", name: "Notes", path: "/home/me/notes" },
    { id: "p3", name: "notes", path: "/srv/notes" }, { id: "p4", name: "Old", path: "/old", hidden: true },
  ];
  assert.equal(linkedProject(projects, "p2").id, "p2");
  assert.equal(linkedProject(projects, "site").id, "p1");
  assert.equal(linkedProject(projects, "c:/work/site/").id, "p1");
  assert.equal(linkedProject(projects, "/srv/notes").id, "p3");
  assert.equal(linkedProject(projects, "/SRV/notes"), null, "letter case counts off Windows");
  assert.equal(linkedProject(projects, "Notes"), null, "two projects have the name");
  assert.equal(linkedProject(projects, "Old"), null);

  const models = [{ provider: "a", id: "m-1", name: "Model One" }, { provider: "b", id: "m-1", name: "Model One" }];
  assert.equal(linkedModel(models, "B/m-1").provider, "b");
  assert.equal(linkedModel(models, "b:m-1").provider, "b");
  assert.equal(linkedModel(models, "m-1").provider, "a");
  assert.equal(linkedModel(models, "model one").provider, "a");
  assert.equal(linkedModel(models, "m-2"), null);
});
