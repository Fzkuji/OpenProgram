// Rewind's requests: a check that finds nothing rewinds straight away, a
// confirmed plan is applied with the chosen mode's hash, the composer is
// refilled, and Undo takes the refill back out.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";

const state = globalThis.__rewind = { toasts: [], sent: [], store: null, listeners: new Set() };
installLoader({ stubs: {
  "@/lib/i18n": STUBS.i18n,
  "@/lib/session-store": "const st=()=>globalThis.__rewind.store; export const useSessionStore=Object.assign(sel=>sel(st()),{getState:st,subscribe:l=>{globalThis.__rewind.listeners.add(l);return()=>globalThis.__rewind.listeners.delete(l);}});",
  "@/lib/format-utils/toast": "export const showToast=(m,o)=>globalThis.__rewind.toasts.push({m,o}); export const dismissToast=k=>globalThis.__rewind.dismissed.push(k);",
  "@/lib/files/files-shared": "export const absRawFileUrl=(p)=>'/raw'+p;",
  "@/lib/runtime-bridge/session/session-load": "export const sendRuntimeCommand=p=>{globalThis.__rewind.sent.push(p);return true;};",
  "@/lib/chat/copy-conversation": "export const copyConversation=async()=>null;",
  // [[name@path]] stands for an attachment marker and <rec/> for a recording.
  "@/lib/chat/transcript/message-attachments": `export const parseAttachments=(t,raw)=>{
    const attachments=[];const recordings=[];
    let text=(t||'').replace(/<rec\\/>/g,m=>{recordings.push({id:'r',...(raw?{raw:m}:{})});return '';});
    text=text.replace(/\\[\\[(.*?)@(.*?)\\]\\]/g,(m,filename,path)=>{attachments.push({filename,path,...(raw?{raw:m}:{})});return '';});
    return {attachments,text:text.trim(),recordings};};`,
} });
const actions = await import("../../lib/chat/rewind/rewind-actions.ts");
const { forgetRefill, lastRefill, refillItemIds, useRewindStore } = await import("../../lib/chat/rewind/rewind-store.ts");

let answers;
let posts;
let files;
let failing = {};
const tick = () => new Promise(r => setTimeout(r, 0));

beforeEach(() => {
  answers = {};
  posts = [];
  files = {};
  lastRefill.clear();
  Object.assign(state, { toasts: [], dismissed: [], sent: [], store: {
    conversations: {},
    runningTasks: {}, wsStatus: "open", composerDrafts: {}, messageOrder: {}, rowsByView: {},
    focusComposer() {},
    setComposerInputFor(sid, text) { state.store.composerDrafts[sid] = text; },
  } });
  useRewindStore.setState({ flow: null, picker: null, marks: {}, uploading: {}, refillFiles: {}, retractRefills: {} });
  globalThis.fetch = async (url, init) => {
    if (url.startsWith("/raw")) {
      const file = files[url];
      if (file?.wait) await file.wait;
      return file ? { ok: true, blob: async () => new Blob(["x"], { type: "image/png" }) } : { ok: false, statusText: "gone" };
    }
    if (failing[url]) throw new Error("connection lost");
    posts.push({ url, body: JSON.parse(init.body) });
    const answer = answers[url] ?? { status: 200, data: {} };
    return { ok: answer.status < 400, status: answer.status, json: async () => answer.data };
  };
});

const reply = data => ({ status: 200, data });

// Every opening of a conversation reads its marks again; the transcript is
// drawn again only when they changed.
test("a read of the marks that finds the ones held changes nothing", async () => {
  const writes = [];
  const stop = useRewindStore.subscribe((now) => writes.push(now.marks));
  answers["/api/chat/rewind_marks"] = reply({ marks: [] });
  await actions.refreshRewindMarks("S");
  assert.deepEqual(writes, [], "no marks, and none held");
  answers["/api/chat/rewind_marks"] = reply({ marks: [{ edge_id: "e", variant: "back" }] });
  await actions.refreshRewindMarks("S");
  const held = useRewindStore.getState().marks.S;
  await actions.refreshRewindMarks("S");
  assert.equal(useRewindStore.getState().marks.S, held, "the same mark read again");
  answers["/api/chat/rewind_marks"] = reply({ marks: [{ edge_id: "e", variant: "back", available: false }] });
  await actions.refreshRewindMarks("S");
  assert.equal(useRewindStore.getState().marks.S[0].available, false, "a mark that changed is written");
  answers["/api/chat/rewind_marks"] = reply({ marks: [] });
  await actions.refreshRewindMarks("S");
  assert.deepEqual(useRewindStore.getState().marks.S, [], "marks that are gone are taken away");
  assert.equal(writes.length, 3);
  stop();
});
const plan = extra => reply({ status: "ready", plan_hashes: { code_and_conversation: "cc", conversation: "c", code: "f" }, idempotency_key: "k", ...extra });

test("nothing to restore rewinds the conversation with no dialog", async () => {
  answers["/api/chat/rewind_plan"] = plan({ has_changes: false });
  answers["/api/chat/rewind"] = reply({ status: "committed", user_text: "hello", marks: [{ edge_id: "e", variant: "pending" }] });
  await actions.requestRewind("S", "u1", "hello");
  await tick();
  assert.equal(useRewindStore.getState().flow, null);
  assert.deepEqual(posts[1].body, { session_id: "S", msg_id: "u1", plan_hash: "c", idempotency_key: "k", mode: "conversation" });
  assert.equal(state.store.composerDrafts.S, "hello");
  assert.deepEqual(state.sent, [{ action: "load_session", session_id: "S" }]);
  assert.equal(useRewindStore.getState().marks.S[0].edge_id, "e");
});

test("the chosen mode's hash is applied and code only leaves the composer alone", async () => {
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true, summary: { files: 1 } });
  answers["/api/chat/rewind"] = reply({ status: "committed" });
  await actions.requestRewind("S", "u1", "hello");
  const flow = useRewindStore.getState().flow;
  assert.equal(flow.visible, true);
  assert.equal(flow.mode, "code_and_conversation");
  actions.setRewindMode("code");
  await actions.confirmRewind();
  assert.equal(posts[1].body.plan_hash, "f");
  assert.equal(state.store.composerDrafts.S, undefined);
  assert.equal(state.toasts[0].m, "Code restored");
  assert.equal(useRewindStore.getState().flow, null);
});

test("a file changed while a command ran goes back only when selected, with the plan made for it", async () => {
  const observed = [{ path: "/w/a.py", action: "restore" }];
  answers["/api/chat/rewind_plan"] = plan({ has_changes: false, observed });
  await actions.requestRewind("S", "u1", "hello");
  assert.equal(useRewindStore.getState().flow.visible, true, "the file is shown before anything is applied");
  answers["/api/chat/rewind_plan"] = plan({
    has_changes: true, observed, plan_hashes: { code_and_conversation: "cc2" }, idempotency_key: "k2",
  });
  await actions.setObservedSelected("/w/a.py", true);
  answers["/api/chat/rewind"] = reply({ status: "committed", user_text: "hello" });
  await actions.confirmRewind();
  assert.deepEqual(posts.map(post => [post.url, post.body.restore_observed, post.body.plan_hash]), [
    ["/api/chat/rewind_plan", undefined, undefined],
    ["/api/chat/rewind_plan", ["/w/a.py"], undefined],
    ["/api/chat/rewind", ["/w/a.py"], "cc2"],
  ]);
});

test("a moved file leaves its new path only together with the return to its old one", async () => {
  const rows = selected => [
    { path: "/w/src/a.py", action: "restore", ...(selected ? { selected } : {}) },
    { path: "/w/lib/a.py", action: "delete", restores: "/w/src/a.py", ...(selected ? { selected } : {}) },
  ];
  answers["/api/chat/rewind_plan"] = plan({ has_changes: false, observed: rows(false) });
  await actions.requestRewind("S", "u1", "hello");
  assert.deepEqual(useRewindStore.getState().flow.observed, []);
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true, observed: rows(true) });
  await actions.setObservedSelected("/w/lib/a.py", true);
  assert.deepEqual(useRewindStore.getState().flow.observed, ["/w/lib/a.py", "/w/src/a.py"]);
  answers["/api/chat/rewind_plan"] = plan({ has_changes: false, observed: rows(false) });
  await actions.setObservedSelected("/w/src/a.py", false);
  assert.deepEqual(useRewindStore.getState().flow.observed, []);
  actions.cancelRewind();
});

test("unselecting one of the files moved in a chain unselects those that need it", async () => {
  const rows = [
    { path: "/w/old/a.py", action: "delete", restores: "/w/lib/a.py", selected: true },
    { path: "/w/lib/a.py", action: "restore", restores: "/w/src/a.py", selected: true },
    { path: "/w/src/a.py", action: "restore", selected: true },
  ];
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true, observed: rows });
  await actions.requestRewind("S", "u1", "hello");
  answers["/api/chat/rewind_plan"] = plan({ has_changes: false, observed: rows.map(({ selected, ...row }) => row) });
  await actions.setObservedSelected("/w/src/a.py", false);
  assert.deepEqual(useRewindStore.getState().flow.observed, []);
  actions.cancelRewind();
});

test("a file the plan puts back by itself is shown as selected", async () => {
  answers["/api/chat/rewind_plan"] = plan({
    has_changes: true, observed: [{ path: "/w/a.py", action: "restore", selected: true }],
  });
  await actions.requestRewind("S", "u1", "hello");
  assert.deepEqual(useRewindStore.getState().flow.observed, ["/w/a.py"]);
  actions.cancelRewind();
});

test("a stale plan stays open, says why and refreshes the hash", async () => {
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true, summary: { files: 1 } });
  answers["/api/chat/rewind"] = { status: 409, data: { error: "Files changed since you asked to rewind. Rewind again." } };
  await actions.requestRewind("S", "u1", "hello");
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true, summary: { files: 2 }, plan_hashes: { code_and_conversation: "fresh" } });
  await actions.confirmRewind();
  await tick();
  const flow = useRewindStore.getState().flow;
  assert.match(flow.error, /changed since/);
  assert.equal(flow.phase, "ready");
  assert.equal(flow.plan.plan_hashes.code_and_conversation, "fresh");
  actions.cancelRewind();
});

async function rewindTo(msg, content) {
  answers["/api/chat/rewind_plan"] = plan({ has_changes: false });
  answers["/api/chat/rewind"] = reply({ status: "committed", user_text: content, marks: [{ edge_id: "e", variant: "pending" }] });
  await actions.requestRewind("S", msg, content);
  await tick();
}
const queued = () => useRewindStore.getState().refillFiles.S ?? [];
const undoPending = (data = {}) => {
  answers["/api/chat/rewind_undo"] = reply({ status: "committed", marks: [], ...data });
  return actions.switchRewindMark("S", { edge_id: "e", variant: "pending" });
};

test("a message's attachments go back to the composer, and one that cannot be read keeps its marker", async () => {
  files["/raw/a.png"] = {};
  await rewindTo("u1", "[[a.png@/a.png]] [[lost.pdf@/lost.pdf]]look");
  assert.deepEqual(queued()[0].files.map(f => f.name), ["a.png"]);
  assert.equal(state.store.composerDrafts.S, "[[lost.pdf@/lost.pdf]]\n\nlook");
});

test("a recording stays in the refilled text", async () => {
  await rewindTo("u1", "<rec/>watch this");
  assert.equal(state.store.composerDrafts.S, "<rec/>\n\nwatch this");
});

test("a second rewind replaces the first refill's text and attachments", async () => {
  files["/raw/a.png"] = {};
  files["/raw/b.png"] = {};
  await rewindTo("u5", "[[a.png@/a.png]]five");
  const first = queued()[0].refillId;
  useRewindStore.setState({ refillFiles: {} });
  await rewindTo("u2", "[[b.png@/b.png]]two");
  assert.equal(state.store.composerDrafts.S, "two");
  assert.deepEqual(useRewindStore.getState().retractRefills.S, [first]);
  assert.deepEqual(queued().map(g => g.files[0].name), ["b.png"]);
});

test("Undo retracts only what the refill added", async () => {
  files["/raw/a.png"] = {};
  await rewindTo("u1", "[[a.png@/a.png]]hi");
  const id = queued()[0].refillId;
  await undoPending();
  const retract = useRewindStore.getState().retractRefills.S;
  assert.deepEqual(retract, [id]);
  assert.deepEqual(queued(), []);
  const composer = [{ id: "mine", filename: "a.png" }, { id: "refilled", filename: "a.png", refillId: id }];
  assert.deepEqual(refillItemIds(composer, retract), ["refilled"]);
});

test("Undo during an attachment read cancels the refill", async () => {
  let release;
  files["/raw/a.png"] = { wait: new Promise(r => { release = r; }) };
  await rewindTo("u1", "[[a.png@/a.png]]hi");
  assert.equal(state.store.composerDrafts.S, undefined);
  await undoPending();
  release();
  await tick();
  await tick();
  assert.equal(state.store.composerDrafts.S, undefined);
  assert.deepEqual(queued(), []);
});

test("Undo after a reload removes the refill the server names", async () => {
  state.store.composerDrafts.S = "hello\n\nmine";
  await undoPending({ user_text: "hello" });
  assert.equal(state.store.composerDrafts.S, "mine");
});

test("Undo leaves a refill the user edited", async () => {
  await rewindTo("u1", "fix");
  state.store.composerDrafts.S = "fix the login bug";
  await undoPending({ user_text: "fix" });
  assert.equal(state.store.composerDrafts.S, "fix the login bug");
});

test("a sent refill is not taken for the next draft", async () => {
  await rewindTo("u1", "fix");
  forgetRefill("S");
  state.store.composerDrafts.S = "fix\n\nnotes";
  await rewindTo("u0", "other");
  assert.equal(state.store.composerDrafts.S, "other\n\nfix\n\nnotes");
});

test("a second request waits while an instant rewind applies", async () => {
  let release;
  answers["/api/chat/rewind_plan"] = plan({ has_changes: false });
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (url === "/api/chat/rewind") await new Promise(r => { release = r; });
    return realFetch(url, init);
  };
  answers["/api/chat/rewind"] = reply({ status: "committed", user_text: "a" });
  const first = actions.requestRewind("S", "u1", "a");
  await tick(); await tick();
  await actions.requestRewind("S", "u2", "b");
  assert.equal(posts.filter(p => p.url === "/api/chat/rewind_plan").length, 1);
  release();
  await first;
  await tick();
  assert.equal(useRewindStore.getState().flow, null);
  assert.deepEqual(state.dismissed, ["rewinding-S"]);
});

test("a lost reply does not claim nothing changed and reloads the conversation", async () => {
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true, summary: { files: 1 } });
  failing["/api/chat/rewind"] = true;
  await actions.requestRewind("S", "u1", "hello");
  await actions.confirmRewind();
  await tick();
  failing = {};
  const flow = useRewindStore.getState().flow;
  assert.match(flow.error, /may not have finished/);
  assert.deepEqual(state.sent, [{ action: "load_session", session_id: "S" }]);
  actions.cancelRewind();
});

test("a re-plan that loses the code option resets the mode", async () => {
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true, summary: { files: 1 } });
  answers["/api/chat/rewind"] = { status: 409, data: { error: "stale_head", status: "aborted" } };
  await actions.requestRewind("S", "u1", "hello");
  answers["/api/chat/rewind_plan"] = { status: 200, data: { status: "unavailable", code_unavailable_reason: "no_code", plan_hashes: { conversation: "c2" } } };
  await actions.confirmRewind();
  await tick();
  const flow = useRewindStore.getState().flow;
  assert.equal(flow.mode, "conversation");
  actions.cancelRewind();
});

test("a re-plan that refuses closes the dialog", async () => {
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true, summary: { files: 1 } });
  answers["/api/chat/rewind"] = { status: 409, data: { error: "stale_head", status: "aborted" } };
  await actions.requestRewind("S", "u1", "hello");
  answers["/api/chat/rewind_plan"] = { status: 200, data: { status: "error", error: "nope" } };
  await actions.confirmRewind();
  await tick();
  assert.equal(useRewindStore.getState().flow, null);
  assert.equal(state.toasts.at(-1).m, "Can't rewind to this message.");
});

test("a failed check still allows a conversation rewind", async () => {
  answers["/api/chat/rewind_plan"] = { status: 500, data: {} };
  await actions.requestRewind("S", "u1", "hello");
  const flow = useRewindStore.getState().flow;
  assert.equal(flow.preview.kind, "none");
  assert.equal(flow.mode, "conversation");
  answers["/api/chat/rewind_plan"] = plan({ has_changes: false });
  answers["/api/chat/rewind"] = reply({ status: "committed" });
  await actions.confirmRewind();
  assert.equal(posts.at(-1).body.plan_hash, "c");
});

test("an archived conversation does not rewind", async () => {
  state.store.conversations.S = { archived: true };
  await actions.requestRewind("S", "u1", "x");
  assert.equal(posts.length, 0);
  await actions.openRewindPicker("S");
  assert.match(state.toasts[0].m, /isn't available/);
  assert.equal(useRewindStore.getState().picker, null);
});

test("an error card's Rewind starts from an empty composer; the picker alone keeps the draft", async () => {
  answers["/api/chat/rewind_points"] = reply({ points: [] });
  state.store.composerDrafts.S = "draft";
  await actions.openRewindPicker("S");
  assert.equal(state.store.composerDrafts.S, "draft");
  await actions.openRewindPicker("S", { fromError: true });
  assert.equal(state.store.composerDrafts.S, "");
});

test("a running turn stops the rewind before any request", async () => {
  state.store.runningTasks.S = {};
  await actions.requestRewind("S", "u1", "x");
  assert.equal(posts.length, 0);
});

test("Undo keeps the user's draft and removes the refill", async () => {
  answers["/api/chat/rewind_plan"] = plan({ has_changes: false });
  answers["/api/chat/rewind"] = reply({ status: "committed", user_text: "hello" });
  state.store.composerDrafts.S = "mine";
  await actions.requestRewind("S", "u1", "hello");
  await tick();
  assert.equal(state.store.composerDrafts.S, "hello\n\nmine");
  answers["/api/chat/rewind_undo"] = reply({ status: "committed", marks: [] });
  await actions.switchRewindMark("S", { edge_id: "e", variant: "pending" });
  assert.deepEqual(posts.at(-1), { url: "/api/chat/rewind_undo", body: { session_id: "S", edge_id: "e" } });
  assert.equal(state.store.composerDrafts.S, "mine");
});

test("a refused Redo says why and a retired one is silent", async () => {
  answers["/api/chat/rewind_redo"] = { status: 409, data: { status: "refused", code: "gone" } };
  await actions.switchRewindMark("S", { edge_id: "e", variant: "forward" });
  assert.match(state.toasts[0].m, /redone/);
  state.toasts.length = 0;
  answers["/api/chat/rewind_redo"] = { status: 409, data: { status: "refused", code: "retired" } };
  await actions.switchRewindMark("S", { edge_id: "e", variant: "forward" });
  assert.equal(state.toasts.length, 0);
});

test("the picker lists the oldest message first", async () => {
  answers["/api/chat/rewind_points"] = reply({ points: [{ msg_id: "new" }, { msg_id: "old" }] });
  await actions.openRewindPicker("S");
  assert.deepEqual(useRewindStore.getState().picker.points.map(p => p.msg_id), ["old", "new"]);
});

test("Rewind and retry waits for an empty composer and leaves files alone", async () => {
  state.store.composerDrafts.S = "draft";
  await actions.rewindAndRetry("S", "u1", "bad");
  assert.equal(posts.length, 0);
  assert.match(state.toasts[0].m, /draft/);
  state.store.composerDrafts.S = "";
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true });
  answers["/api/chat/rewind"] = reply({ status: "committed", user_text: "bad" });
  await actions.rewindAndRetry("S", "u1", "bad");
  assert.equal(posts[1].body.mode, "conversation");
  assert.equal(state.store.composerDrafts.S, "bad");
});

test("Stop it, then rewind tries again when the run moves, not on a timer", async () => {
  answers["/api/chat/rewind_plan"] = plan({ has_changes: true, summary: { files: 1 } });
  answers["/api/chat/rewind"] = { status: 409, data: { code: "branch_running", blocking: { execution_id: "e1", status_version: 3 } } };
  await actions.requestRewind("S", "u1", "hello");
  await actions.confirmRewind();
  assert.equal(useRewindStore.getState().flow.blocking.execution_id, "e1");
  const rewinds = () => posts.filter((p) => p.url === "/api/chat/rewind").length;
  const before = rewinds();
  answers["/api/chat/rewind"] = reply({ status: "committed" });
  const done = actions.stopBlockingThenRewind();
  assert.equal(state.sent.at(-1).execution_id, "e1", "the branch in the way is stopped");
  for (let i = 0; i < 5; i++) await tick();
  assert.equal(rewinds(), before, "nothing is asked before the run moves");
  const previous = state.store;
  state.store = { ...previous, runningTasks: {} };
  for (const listener of [...state.listeners]) listener(state.store, { ...previous, runningTasks: { S: { session_id: "S", execution_id: "e1" } } });
  await done;
  assert.equal(rewinds(), before + 1);
  assert.equal(useRewindStore.getState().flow, null);
  assert.equal(state.listeners.size, 0, "nothing is left listening");
});

test("a late response never brings back an old rewind action after a return visit", async () => {
  const old = Promise.withResolvers();
  const mark = variant => Response.json({ marks: [{ edge_id: "e", variant }] });
  let calls = 0;
  globalThis.fetch = async () => ++calls === 1 ? old.promise : mark("forward");
  const first = actions.refreshRewindMarks("S");
  await actions.refreshRewindMarks("S");
  old.resolve(mark("back"));
  await first;
  assert.equal(useRewindStore.getState().marks.S[0].variant, "forward");
});

test("a committed undo retires the older mark read for its conversation only", async () => {
  const old = Promise.withResolvers();
  const signals = [];
  globalThis.fetch = async (url, init) => {
    if (url === "/api/chat/rewind_undo") return Response.json({ marks: [{ edge_id: "e", variant: "forward" }] });
    signals.push(init.signal);
    return old.promise.then(() => Response.json({ marks: [{ edge_id: "e", variant: "back" }] }));
  };
  const first = actions.refreshRewindMarks("S");
  const peer = actions.refreshRewindMarks("T");
  await actions.switchRewindMark("S", { edge_id: "e", variant: "back" });
  assert.deepEqual(signals.map(signal => signal.aborted), [true, false]);
  old.resolve();
  await Promise.all([first, peer]);
  assert.equal(useRewindStore.getState().marks.S[0].variant, "forward");
  assert.equal(useRewindStore.getState().marks.T[0].variant, "back");
});
