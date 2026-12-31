// Desktop notifications and keep-awake while an agent works.
//
// The Worker decides what the user is told
// (openprogram/interfaces/server/owner_notices.py). This service asks it for
// one notice after the other, also with every window closed, shows it unless
// an OpenProgram window has focus or the user switched notifications off, and
// says what it did, so that the Worker tells the user elsewhere when nobody is
// at this computer. An urgent notice (a reminder the user set) shows even
// while the App has focus.
//
// It holds the system awake while any window reports a running session, and
// keeps how many chats wait for the user, for the taskbar
// (main/windows/taskbar.js). Electron objects are injected so
// tests/windows/check-attention-service.js can drive it in plain Node.
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

/** Without input for this long, or with a locked screen, nobody is at the computer. */
const AWAY_SECONDS = 120;
/** Before it asks again a Worker that did not answer. */
const RETRY_MS = 2000;
const MAX_TITLE = 120;
const MAX_BODY = 240;

// "default" leaves the system's notification sound, "none" mutes it, and
// "system:<name>" picks one of the sounds macOS ships (/System/Library/Sounds).
const SOUND_PATTERN = /^(default|none|system:[A-Za-z0-9 _-]{1,64})$/;

function defaultPrefs() {
  return { schema: 1, notifications: true, keepAwake: true, sound: "default" };
}

function normalizePrefs(value) {
  const defaults = defaultPrefs();
  if (!value || typeof value !== "object" || value.schema !== 1) return defaults;
  return {
    schema: 1,
    notifications: typeof value.notifications === "boolean" ? value.notifications : defaults.notifications,
    keepAwake: typeof value.keepAwake === "boolean" ? value.keepAwake : defaults.keepAwake,
    sound: typeof value.sound === "string" && SOUND_PATTERN.test(value.sound) ? value.sound : defaults.sound,
  };
}

function readPrefs(filePath) {
  try {
    return normalizePrefs(JSON.parse(fs.readFileSync(filePath, "utf8")));
  } catch (_error) {
    return defaultPrefs();
  }
}

function writePrefs(filePath, prefs) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const temporary = `${filePath}.tmp-${process.pid}-${crypto.randomBytes(4).toString("hex")}`;
  const options = { encoding: "utf8" };
  if (process.platform !== "win32") options.mode = 0o600;
  try {
    fs.writeFileSync(temporary, `${JSON.stringify(normalizePrefs(prefs), null, 2)}\n`, options);
    fs.renameSync(temporary, filePath);
  } catch (error) {
    try { fs.rmSync(temporary, { force: true }); } catch (_cleanup) { /* best effort */ }
    throw error;
  }
}

function clip(value, limit) {
  const text = typeof value === "string" ? value.replace(/\s+/g, " ").trim() : "";
  return text.length > limit ? `${text.slice(0, limit - 1)}…` : text;
}

class DesktopAttentionService {
  constructor({
    statePath,
    createNotification,
    notificationsSupported = () => true,
    powerSaveBlocker,
    listSystemSounds = () => [],
    playSound = () => {},
    isAppFocused,
    secondsSinceInput = () => 0,
    text = (english) => english,
    openSession,
    emit = () => {},
    onBusyChange = () => {},
    onWaitingChange = () => {},
    onAttention = () => {},
  }) {
    this.statePath = statePath;
    this.createNotification = createNotification;
    this.notificationsSupported = notificationsSupported;
    this.powerSaveBlocker = powerSaveBlocker;
    this.listSystemSounds = listSystemSounds;
    this.playSound = playSound;
    this.isAppFocused = isAppFocused;
    this.openSession = openSession;
    this.emit = emit;
    this.onBusyChange = typeof onBusyChange === "function" ? onBusyChange : () => {};
    this.onWaitingChange = onWaitingChange;
    this.onAttention = onAttention;
    this.secondsSinceInput = secondsSinceInput;
    this.text = text;
    this.prefs = readPrefs(statePath);
    this.busySenders = new Set();
    this.waitingBySender = new Map();
    this.blockerId = null;
    // Electron drops a Notification's click handler once the object is
    // garbage collected; hold each one until it is clicked or closed.
    this.live = new Set();
  }

  getPrefs() {
    return { notifications: this.prefs.notifications, keepAwake: this.prefs.keepAwake, sound: this.prefs.sound };
  }

  /** The sounds the picker offers besides Default and None. */
  getSounds() {
    try {
      const names = this.listSystemSounds();
      return Array.isArray(names) ? names.filter((name) => SOUND_PATTERN.test(`system:${name}`)).sort() : [];
    } catch (_error) {
      return [];
    }
  }

  /** Play a sound the user is choosing, so the picker can be heard. */
  previewSound(sound) {
    if (typeof sound !== "string" || !sound.startsWith("system:")) return false;
    const name = sound.slice("system:".length);
    if (!this.getSounds().includes(name)) return false;
    this.playSound(name);
    return true;
  }

  soundOptions() {
    if (this.prefs.sound === "none") return { silent: true };
    if (this.prefs.sound.startsWith("system:")) return { sound: this.prefs.sound.slice("system:".length) };
    return {};
  }

  setPrefs(patch) {
    const next = normalizePrefs({ ...this.prefs, ...(patch && typeof patch === "object" ? patch : {}) });
    writePrefs(this.statePath, next);
    this.prefs = next;
    this.syncPower();
    const prefs = this.getPrefs();
    this.emit(prefs);
    return prefs;
  }

  /** Ask the Worker for one notice after the other until `signal` aborts. */
  async watch(postJson, { signal, pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms)) }) {
    let did = {};
    while (!signal.aborted) {
      const answer = await Promise.resolve(postJson(
        "/api/desktop/notices/next", { ...did, notifications: this.prefs.notifications }, { signal },
      )).catch(() => null);
      did = {};
      if (signal.aborted) return;
      if (!answer) await pause(RETRY_MS);
      else if (answer.notice) {
        did = { id: answer.notice.id, result: "" };
        // Without a word on one that could not be shown, the Worker posts it itself.
        try { did.result = this.tell(answer.notice); } catch (_error) { /* the next one may show */ }
      }
    }
  }

  /** Show one notice of the Worker. What became of it: "shown" (also when an App window is in front),
   *  "away" for one a phone can take while nobody is here, "off" with notifications off, "" when it cannot be shown. */
  tell(notice) {
    if (!this.prefs.notifications) return "off";
    if (notice.phones && this.secondsSinceInput() >= AWAY_SECONDS) return "away";
    const focused = this.isAppFocused();
    if (focused && !notice.urgent) return "shown";
    if (!focused) this.onAttention();
    if (!this.notificationsSupported()) return "";
    const notification = this.createNotification({
      title: clip(this.text(notice.title.en, notice.title.zh), MAX_TITLE),
      body: clip(this.text(notice.body.en, notice.body.zh), MAX_BODY),
      ...this.soundOptions(),
    });
    const release = () => this.live.delete(notification);
    this.live.add(notification);
    notification.on("click", () => {
      release();
      this.openSession(notice.session_id);
    });
    notification.on("close", release);
    notification.show();
    return "shown";
  }

  isBusy() {
    return this.busySenders.size > 0;
  }

  reportBusy(senderId, busy) {
    const wasBusy = this.isBusy();
    if (busy) this.busySenders.add(senderId);
    else this.busySenders.delete(senderId);
    this.syncPower();
    const nowBusy = this.isBusy();
    if (nowBusy !== wasBusy) {
      try {
        this.onBusyChange(nowBusy);
      } catch (_error) { /* busy listener errors must not break power tracking */ }
    }
  }

  /** How many chats wait for the user. Every window counts the same chats, so the largest report stands. */
  waiting() {
    return Math.max(0, ...this.waitingBySender.values());
  }

  reportWaiting(senderId, count) {
    const before = this.waiting();
    const chats = Number.isInteger(count) && count > 0 ? count : 0;
    if (chats) this.waitingBySender.set(senderId, chats);
    else this.waitingBySender.delete(senderId);
    const after = this.waiting();
    if (after !== before) this.onWaitingChange(after);
  }

  forgetSender(senderId) {
    this.reportBusy(senderId, false);
    this.reportWaiting(senderId, 0);
  }

  isHoldingAwake() {
    return this.blockerId !== null;
  }

  syncPower() {
    const want = this.prefs.keepAwake && this.busySenders.size > 0;
    if (want && this.blockerId === null) {
      // Keeps the system from idle-sleeping; the display may still turn off.
      this.blockerId = this.powerSaveBlocker.start("prevent-app-suspension");
    } else if (!want && this.blockerId !== null) {
      if (this.powerSaveBlocker.isStarted(this.blockerId)) this.powerSaveBlocker.stop(this.blockerId);
      this.blockerId = null;
    }
  }
}

module.exports = {
  DesktopAttentionService,
  normalizePrefs,
  AWAY_SECONDS,
};
