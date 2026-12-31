const assert = require("node:assert/strict");
const fs = require("fs");
const os = require("os");
const path = require("path");

const { DesktopAttentionService, AWAY_SECONDS } = require("../../main/windows/attention-service");

function fakeBlocker() {
  let next = 1;
  const started = new Set();
  return {
    started,
    start(kind) {
      assert.equal(kind, "prevent-app-suspension");
      const id = next++;
      started.add(id);
      return id;
    },
    stop(id) { started.delete(id); },
    isStarted(id) { return started.has(id); },
  };
}

// Each harness gets its own directory under one scratch directory, removed on exit.
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "op-attention-"));
process.on("exit", () => fs.rmSync(scratch, { recursive: true, force: true }));

function harness(overrides = {}) {
  const dir = fs.mkdtempSync(path.join(scratch, "harness-"));
  const shown = [];
  const opened = [];
  const emitted = [];
  let focused = false;
  let idle = 0;
  const blocker = fakeBlocker();
  const service = new DesktopAttentionService({
    statePath: path.join(dir, "attention.json"),
    createNotification: (options) => {
      const handlers = {};
      const notification = {
        options,
        on(name, fn) { handlers[name] = fn; },
        show() { shown.push(notification); },
        click() { handlers.click?.(); },
      };
      return notification;
    },
    powerSaveBlocker: blocker,
    isAppFocused: () => focused,
    secondsSinceInput: () => idle,
    text: (_english, chinese) => chinese,
    openSession: (sessionId) => opened.push(sessionId),
    emit: (prefs) => emitted.push(prefs),
    ...overrides,
  });
  return {
    dir, service, shown, opened, emitted, blocker,
    setFocused(value) { focused = value; },
    setIdle(seconds) { idle = seconds; },
  };
}

const notice = (fields = {}) => ({
  id: "n1", title: { en: "Fix tests", zh: "修测试" }, body: { en: "Finished", zh: "已完成" },
  session_id: "s1", urgent: false, phones: false, ...fields,
});

function checkDefaultsAndPersistence() {
  const h = harness();
  assert.deepEqual(h.service.getPrefs(), { notifications: true, keepAwake: true, sound: "default" });
  h.service.setPrefs({ notifications: false });
  assert.deepEqual(h.emitted.at(-1), { notifications: false, keepAwake: true, sound: "default" });
  const reloaded = new DesktopAttentionService({
    statePath: path.join(h.dir, "attention.json"),
    createNotification: () => { throw new Error("unused"); },
    powerSaveBlocker: fakeBlocker(),
    isAppFocused: () => false,
    openSession: () => {},
  });
  assert.equal(reloaded.getPrefs().notifications, false, "prefs survive a restart");
  fs.writeFileSync(path.join(h.dir, "attention.json"), "{not json");
  const repaired = new DesktopAttentionService({
    statePath: path.join(h.dir, "attention.json"),
    createNotification: () => { throw new Error("unused"); },
    powerSaveBlocker: fakeBlocker(),
    isAppFocused: () => false,
    openSession: () => {},
  });
  assert.deepEqual(repaired.getPrefs(), { notifications: true, keepAwake: true, sound: "default" }, "a broken file falls back to defaults");
}

function checkWhatBecomesOfANotice() {
  const h = harness();
  assert.equal(h.service.tell(notice()), "shown");
  assert.deepEqual([h.shown[0].options.title, h.shown[0].options.body], ["修测试", "已完成"], "in the App's language");
  h.shown[0].click();
  assert.deepEqual(h.opened, ["s1"], "clicking opens the conversation");

  h.setFocused(true);
  assert.equal(h.service.tell(notice()), "shown");
  assert.equal(h.shown.length, 1, "the user already looks at the App");
  assert.equal(h.service.tell(notice({ urgent: true })), "shown");
  assert.equal(h.shown.length, 2, "a reminder the user set shows even while the App has focus");

  h.setIdle(AWAY_SECONDS);
  assert.equal(h.service.tell(notice({ phones: true })), "away", "a phone can take it while nobody is here");
  h.setFocused(false);
  assert.equal(h.service.tell(notice()), "shown", "no phone: it waits on the computer");
  assert.equal(h.shown.length, 3);

  h.service.setPrefs({ notifications: false });
  assert.equal(h.service.tell(notice({ urgent: true })), "off");
  assert.equal(harness({ notificationsSupported: () => false }).service.tell(notice()), "", "the Worker posts it itself");
}

async function checkTheWorkerIsAskedAgainAndAgain() {
  const h = harness();
  const asked = [];
  const stop = new AbortController();
  const answers = [null, { notice: null }, { notice: notice() }, { notice: { id: "broken" } }, null];
  let pauses = 0;
  await h.service.watch(async (route, body) => {
    assert.equal(route, "/api/desktop/notices/next");
    asked.push(body);
    if (asked.length === answers.length) stop.abort();
    return answers[asked.length - 1];
  }, { signal: stop.signal, pause: async () => { pauses += 1; } });
  assert.deepEqual(asked, [
    { notifications: true }, { notifications: true }, { notifications: true },
    { id: "n1", result: "shown", notifications: true },
    { id: "broken", result: "", notifications: true },
  ], "each question says what became of the notice before");
  assert.equal(pauses, 1, "only a Worker that does not answer is waited for");
  assert.equal(h.shown.length, 1);
}

function checkSounds() {
  const played = [];
  const h = harness({ listSystemSounds: () => ["Ping", "Glass", "bad/name"], playSound: (name) => played.push(name) });
  assert.deepEqual(h.service.getSounds(), ["Glass", "Ping"], "only safe names are offered");
  h.service.tell(notice());
  assert.equal(h.shown.at(-1).options.sound, undefined, "default keeps the system sound");
  h.service.setPrefs({ sound: "system:Glass" });
  h.service.tell(notice());
  assert.equal(h.shown.at(-1).options.sound, "Glass");
  h.service.setPrefs({ sound: "none" });
  h.service.tell(notice());
  assert.equal(h.shown.at(-1).options.silent, true);
  h.service.setPrefs({ sound: "system:../../etc" });
  assert.equal(h.service.getPrefs().sound, "default", "an unknown value falls back to default");
  assert.equal(h.service.previewSound("system:Ping"), true);
  assert.equal(h.service.previewSound("system:Missing"), false);
  assert.deepEqual(played, ["Ping"]);
}

function checkKeepAwake() {
  const h = harness();
  h.service.reportBusy(1, true);
  h.service.reportBusy(2, true);
  assert.equal(h.blocker.started.size, 1, "one blocker however many windows are busy");
  h.service.reportBusy(1, false);
  assert.equal(h.service.isHoldingAwake(), true, "another window is still busy");
  h.service.forgetSender(2);
  assert.equal(h.service.isHoldingAwake(), false);
  assert.equal(h.blocker.started.size, 0);
  h.service.reportBusy(3, true);
  h.service.setPrefs({ keepAwake: false });
  assert.equal(h.blocker.started.size, 0, "turning the setting off releases the hold at once");
  h.service.setPrefs({ keepAwake: true });
  assert.equal(h.blocker.started.size, 1, "turning it back on while busy holds again");
}

function checkBusyTransitions() {
  const events = [];
  const h = harness({ onBusyChange: (busy) => events.push(busy) });
  assert.equal(h.service.isBusy(), false);
  h.service.reportBusy(1, true);
  h.service.reportBusy(2, true);
  h.service.reportBusy(1, false);
  h.service.reportBusy(2, false);
  h.service.reportBusy(2, false);
  assert.deepEqual(events, [true, false], "onBusyChange fires only on aggregate false<->true transitions");
  assert.equal(h.service.isBusy(), false);
}

function checkWaitingAndAttention() {
  const counts = [];
  let flashed = 0;
  const h = harness({ onWaitingChange: (count) => counts.push(count), onAttention: () => { flashed += 1; } });
  h.service.reportWaiting(1, 2);
  h.service.reportWaiting(2, 2);
  h.service.reportWaiting(1, 0);
  h.service.reportWaiting(2, "x");
  h.service.reportWaiting(2, 1);
  h.service.forgetSender(2);
  assert.deepEqual(counts, [2, 0, 1, 0], "windows report the same chats, so they are not added up");
  h.service.tell(notice());
  assert.equal(flashed, 1);
  h.setFocused(true);
  h.service.tell(notice());
  h.setFocused(false);
  h.service.setPrefs({ notifications: false });
  h.service.tell(notice());
  assert.equal(flashed, 1, "not while the App is in front, nor with notifications off");
}

checkDefaultsAndPersistence();
checkWhatBecomesOfANotice();
checkKeepAwake();
checkBusyTransitions();
checkWaitingAndAttention();
checkSounds();
checkTheWorkerIsAskedAgainAndAgain().then(() => console.log("attention service checks passed"));
