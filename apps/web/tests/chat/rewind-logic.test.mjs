// Rewind's decisions: when the dialog appears, how refills merge with a
// draft, where markers go and how each cause reads.
import assert from "node:assert/strict";
import { test } from "node:test";

const logic = await import("../../lib/chat/rewind/rewind-logic.ts");
const pointStats = await import("../../lib/chat/rewind/rewind-point-stats.ts");
const text = (en) => en;

test("a fast check with nothing to restore rewinds at once", () => {
  const plan = { status: "ready", has_changes: false, skipped: [] };
  assert.deepEqual(logic.planOutcome(plan, 100, text), { kind: "instant" });
  assert.deepEqual(logic.planOutcome(plan, 500, text), { kind: "dialog", preview: { kind: "none" } });
});

test("file changes or skipped files open the dialog", () => {
  const changes = logic.planOutcome({ status: "ready", has_changes: true, summary: { files: 2, additions: 3, deletions: 1 } }, 10, text);
  assert.equal(changes.preview.kind, "files");
  assert.equal(logic.statsLine(changes.preview, text), "2 files · +3 −1");
  const skipped = logic.planOutcome({ status: "ready", has_changes: false, skipped: [{ path: "/w/a.py", action: "skip", reason: "other_session" }] }, 10, text);
  assert.equal(skipped.kind, "dialog");
  assert.match(logic.skippedLine(skipped.preview.skipped, text), /a\.py.*another conversation/);
});

test("files changed while a command ran open the dialog and say why one cannot be selected", () => {
  const outcome = logic.planOutcome({ status: "ready", has_changes: false, observed: [{ path: "/w/a.py", action: "restore" }] }, 10, text);
  assert.equal(outcome.preview.kind, "files");
  const labels = logic.observedLabels([
    { path: "/w/a.py", action: "restore" }, { path: "/w/b.bin", action: "skip", reason: "no_backup" },
    { path: "/w/one/index.ts", action: "restore" }, { path: "/w/two/index.ts", action: "restore" },
  ], text);
  assert.deepEqual([...labels.values()], ["a.py", "b.bin: no saved copy exists", "one/index.ts", "two/index.ts"]);
  assert.equal(logic.shellGapLine([], text), "");
  assert.match(logic.shellGapLine(["scan_limit"], text), /too many files/);
  assert.match(logic.shellGapLine(["background", "scan_limit"], text), /background/);
  assert.match(logic.shellGapLine(["snapshot_failed"], text), /could not be recorded/);
});

test("what no scan looks for is said before the rewind, also with no file listed", () => {
  for (const [gap, says] of [["other_machine", /another machine/], ["third_party_agent", /third-party agent/i]]) {
    const plan = { status: "ready", has_changes: false, skipped: [], shell_gaps: [gap] };
    assert.deepEqual(logic.planOutcome(plan, 10, text), { kind: "dialog", preview: { kind: "none" } });
    assert.match(logic.shellGapLine([gap], text), says);
    assert.notEqual(logic.shellGapLine([gap], (_en, zh) => zh), "");
  }
});

test("a project without snapshots opens the dialog and says why; a choice of the user's does not", () => {
  const plan = {
    status: "ready", has_changes: false, skipped: [], no_snapshots: ["too_large"],
    snapshot_limits: { files: 50_000, bytes: 2 * 2 ** 30, scanned_bytes: 512 * 1024 },
  };
  assert.deepEqual(logic.planOutcome(plan, 10, text), { kind: "dialog", preview: { kind: "none" } });
  const zh = (_en, chinese) => chinese;
  assert.match(logic.snapshotLines(plan, text)[0], /more than 50,000 files or 2 GB.*up to 512 KB/);
  assert.match(logic.snapshotLines(plan, zh)[0], /50,000 个文件或 2 GB.*512 KB/);
  for (const reason of ["off", "home", "first_copy"]) {
    assert.deepEqual(logic.planOutcome({ ...plan, no_snapshots: [reason] }, 10, text), { kind: "instant" }, reason);
  }
  const beside = [{ session_id: "s2", title: "Tidy up" }, { session_id: null, title: null }];
  const [line] = logic.snapshotLines({ ...plan, no_snapshots: [], beside }, text);
  assert.match(line, /“Tidy up”, one that is private or deleted\. Some of these changes can be theirs/);
  assert.deepEqual(logic.snapshotLines({ status: "ready" }, text), []);
  const leftOut = { status: "ready", no_snapshots: [], snapshot_left_out: ["references", "data"] };
  assert.match(logic.snapshotLines(leftOut, text)[0], /^Changes in references, data are not listed/);
  assert.match(logic.snapshotLines(leftOut, zh)[0], /^references、data 里的改动没有列出/);
});

test("what has the place of a file is named, with what to do", () => {
  const row = (kind) => ({ path: "/w/src/a.py", action: "skip", reason: "in_the_way", blocker: "/w/src", blocker_kind: kind });
  assert.equal(logic.skippedLine([row("link")], text), "Not restored: a.py: a link is now at /w/src. Move or rename it, then rewind again");
  assert.match(logic.observedLabels([row("file")], text).get("/w/src/a.py"), /a file is now at \/w\/src/);
  // Said also beside a file that is left for another reason.
  assert.match(logic.skippedLine([{ path: "/w/b", action: "skip", reason: "no_backup" }, row("folder")], text), /b, a\.py: a folder is now at/);
});

test("a row that deletes a file says so, and names the file that comes back with it", () => {
  const observed = [
    { path: "/w/src/a.py", action: "restore" }, { path: "/w/lib/a.py", action: "delete", restores: "/w/src/a.py" },
    { path: "/w/new.py", action: "delete" }, { path: "/w/c.py", action: "skip", reason: "only_copy" },
  ];
  assert.deepEqual([...logic.observedLabels(observed, text).values()], [
    "src/a.py", "lib/a.py: selecting it deletes this file and puts back src/a.py",
    "new.py: selecting it deletes this file", "c.py: it may be the only copy of a file that can't be put back",
  ]);
  const files = [...observed, { path: "/w/copy.py", action: "delete", restores: "/w/b.py" }];
  assert.deepEqual([...logic.requiredPaths({ observed, files })], ["/w/b.py"]);
  const chained = [...observed, { path: "/w/b.py", action: "restore", restores: "/w/first.py" }];
  assert.deepEqual([...logic.requiredPaths({ observed: chained, files })], ["/w/b.py", "/w/first.py"]);
});

test("a point without saved copies offers the conversation only", () => {
  const outcome = logic.planOutcome({ status: "unavailable", code_unavailable_reason: "evicted" }, 10, text);
  assert.deepEqual(outcome, { kind: "dialog", preview: { kind: "no_code", reason: "evicted" } });
  assert.match(logic.noCodeLine("evicted", text), /cleaned up/);
});

test("a running job and a failed plan are refused in plain words", () => {
  assert.match(logic.planOutcome({ status: "blocked", error_code: "job_running" }, 10, text).message, /background job/);
  assert.deepEqual(logic.planOutcome({ status: "error", error: "node 'abc' is not on the active branch" }, 10, text), { kind: "refuse", message: "Can't rewind to this message." });
  assert.match(logic.planOutcome({ status: "blocked", error_code: "archived" }, 10, text).message, /isn't available/);
});

test("a dry run that could not run opens the dialog with nothing to show", () => {
  assert.deepEqual(logic.planOutcome({ status: "error", transient: true }, 10, text), { kind: "dialog", preview: { kind: "none" } });
});

test("only a clean refusal says nothing changed", () => {
  assert.match(logic.applyErrorText(409, "stale_head", text, "aborted"), /unchanged/);
  assert.match(logic.applyErrorText(0, undefined, text), /may not have finished/);
  assert.match(logic.applyErrorText(500, "boom", text), /may not have finished/);
  assert.match(logic.applyErrorText(409, "automatic rollback could not complete", text, "recovery_required"), /may not have finished/);
  assert.equal(logic.applyOutcomeUnknown(409, "aborted"), false);
});

test("Fork waits for the server and a finished reply", () => {
  assert.equal(logic.forkDisabledCause({ offline: true, running: false, lastPrompt: false }), "offline");
  assert.equal(logic.forkDisabledCause({ offline: false, running: true, lastPrompt: true }), "unfinished");
  assert.equal(logic.forkDisabledCause({ offline: false, running: true, lastPrompt: false }), null);
});

test("the dialog card names attachments and keeps line breaks", () => {
  assert.equal(logic.promptPreview("", ["shot.png"]), "shot.png");
  assert.equal(logic.promptPreview(" a\nb ", ["x.png", "y.pdf"]), "x.png · y.pdf · a\nb");
  assert.equal(logic.promptPreview("z".repeat(700)).length, 601);
});

test("disabled reasons follow their priority", () => {
  assert.equal(logic.disabledCause({ running: true, offline: true, uploading: true }), "responding");
  assert.equal(logic.disabledCause({ running: false, offline: true, uploading: true }), "offline");
  assert.equal(logic.disabledCause({ running: false, offline: false, uploading: true }), "uploading");
  assert.equal(logic.disabledCause({ running: false, offline: false, uploading: false }), null);
});

test("runtime prompts and unsent messages cannot rewind", () => {
  assert.equal(logic.isRewindable({ role: "user", id: "u" }), true);
  assert.equal(logic.isRewindable({ role: "user", id: "u", rowKind: "silent" }), false);
  assert.equal(logic.isRewindable({ role: "user", id: "u", status: "pending" }), false);
  assert.equal(logic.isRewindable({ role: "assistant", id: "a" }), false);
});

test("a refill goes above the draft and repeated rewinds do not stack", () => {
  assert.equal(logic.mergeRefill("old", "", ""), "old");
  assert.equal(logic.mergeRefill("old", "mine", ""), "old\n\nmine");
  assert.equal(logic.mergeRefill("older", "old\n\nmine", "old"), "older\n\nmine");
  assert.equal(logic.removeRefill("old\n\nmine", "old"), "mine");
  assert.equal(logic.removeRefill("mine", "old"), "mine");
  assert.equal(logic.removeRefill("old", "old"), "");
});

test("a refill the user went on typing after is left whole", () => {
  assert.equal(logic.removeRefill("fix the login bug", "fix"), "fix the login bug");
  assert.equal(logic.mergeRefill("new", "fix tests now", "fix"), "new\n\nfix tests now");
});

test("a picker row is one line of names and prose, cut at 80", () => {
  assert.equal(logic.pickerLabel("  a\n b ", ["x.png"]), "x.png · a b");
  assert.equal(logic.pickerLabel("y".repeat(90), []), `${"y".repeat(80)}…`);
});

test("an offscreen rewind anchor is not moved to the latest message", () => {
  const stray = [{ edge_id: "e3", variant: "forward", anchor_head_id: "gone", at: 1 }];
  assert.deepEqual(logic.placeMarks(stray, ["u1"], false).tail.map(m => m.edge_id), []);
  assert.deepEqual(logic.placeMarks([...stray, { edge_id: "p", variant: "pending" }], ["u1"], false).tail.map(m => m.edge_id), ["p"]);
  assert.deepEqual(logic.placeMarks([...stray, { edge_id: "p", variant: "pending" }], ["u1"], true).tail, []);
});

test("a pending mark is last and hidden during a run; others follow their anchor", () => {
  const marks = [
    { edge_id: "e1", variant: "pending" },
    { edge_id: "e2", variant: "back", anchor_head_id: "a1", at: 2 },
    { edge_id: "e3", variant: "forward", anchor_head_id: "gone", at: 1 },
  ];
  const placed = logic.placeMarks(marks, ["u1", "a1"], false);
  assert.deepEqual(placed.tail.map(m => m.edge_id), ["e1"]);
  assert.deepEqual(placed.after.get("a1").map(m => m.edge_id), ["e2"]);
  assert.equal(placed.after.has(null), false);
  assert.deepEqual(logic.placeMarks(marks, ["u1", "a1"], true).tail, []);
});

test("refusals read by cause and a retired mark is silent", () => {
  assert.equal(logic.refusalText("undo", "retired", text), null);
  assert.match(logic.refusalText("redo", "gone", text), /redone/);
  assert.match(logic.refusalText("undo", "unsent", text), /Send a message/);
  assert.match(logic.refusalText("redo", "unsent", text), /Send a message/);
  assert.match(logic.applyErrorText(409, "stale_plan", text), /changed since/);
  assert.match(logic.applyErrorText(409, "Files changed since you asked to rewind. Rewind again.", text), /changed since/);
});

test("Fork ends at this message's last reply, retry needs the last prompt", () => {
  const byId = { u1: { role: "user" }, a1: { role: "assistant" }, a2: { role: "assistant" }, u2: { role: "user" } };
  const order = ["u1", "a1", "a2", "u2"];
  assert.equal(logic.forkTipId(order, byId, "u1"), "a2");
  assert.equal(logic.forkTipId(order, byId, "u2"), "u2");
  assert.equal(logic.isLastPrompt(order, byId, "u1"), false);
  assert.equal(logic.isLastPrompt(order, byId, "u2"), true);
});

test('file conflicts offer explicit conversation-only rewind with a reason', () => {
  const outcome = logic.planOutcome({ status: 'blocked', error_code: 'file_conflict', code_available: false, code_unavailable_reason: 'conflict' }, 10, text);
  assert.deepEqual(outcome, { kind: 'dialog', preview: { kind: 'no_code', reason: 'conflict' } });
  assert.match(logic.noCodeLine('conflict', text), /No files will be changed/);
});

test("a rewind that restores files names the branch in its way", () => {
  assert.equal(
    logic.blockingText({ branch_name: "nightly", reason_code: "wait_open" }, text),
    "Branch “nightly” is waiting for an approval. Rewinding files now could undo its work; stop it, then rewind.",
  );
  assert.equal(
    logic.blockingText({}, text),
    "Another branch is running. Rewinding files now could undo its work; stop it, then rewind.",
  );
  assert.match(logic.blockingText({ selected: true }, text), /^A turn on this branch is paused/);
});

test("checkpoint diff stats and timestamps format cleanly for picker rows", () => {
  const now = 1_700_000_600_000;
  assert.equal(pointStats.pointFileCount({ file_count: 3, files_affected: ["a.ts"] }), 3);
  assert.equal(pointStats.pointFileCount({ files_affected: ["a.ts", "b.ts"] }), 2);
  assert.equal(pointStats.pointFileCount({}), 0);

  assert.deepEqual(
    pointStats.pointDiffStats({ file_count: 2, additions: 14, deletions: 3 }),
    { files: 2, additions: 14, deletions: 3 },
  );
  assert.equal(pointStats.pointDiffStats({ file_count: 0, additions: 0, deletions: 0 }), null);

  assert.equal(pointStats.pointFilesLabel(1, text), "1 file");
  assert.equal(pointStats.pointFilesLabel(3, text), "3 files");
  assert.equal(pointStats.pointFilesLabel(2, (_en, zh) => zh), "2 个文件");

  assert.equal(pointStats.pointTimeText({ created_at: 1_700_000_300 }, text, now), "5 min ago");
  assert.equal(pointStats.pointTimeText({ created_at: 0 }, text, now), "");
  assert.equal(pointStats.pointTimeText({}, text, now), "");
  assert.notEqual(pointStats.pointTimeText({ created_at: 1_699_000_000 }, text, now), "");
  assert.notEqual(pointStats.pointExactTimeText({ created_at: 1_700_000_300 }, text), "");
  assert.equal(pointStats.pointExactTimeText({ created_at: 0 }, text), "");
});
