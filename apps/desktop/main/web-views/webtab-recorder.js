// Records a demonstration in the App's browser: what the person does on the
// web tabs they look at, for the recording that runs in the Worker
// (openprogram/programs/applications/workflow_recording). Each page reports
// its own steps (webtab-recorder-preload.js); this adds the addresses and the
// tabs, takes a picture at a click, and posts it all in order.
//
// Only a tab the person is at is recorded: one in the front window that is
// shown. What an agent does in a tab behind it is no part of a demonstration.
"use strict";

const PICTURE_WIDTH = 1280;
const PICTURE_GAP_MS = 600;
const BATCH = 50;
/** How often a batch the Worker did not take is sent again, a second apart. */
const TRIES = 5;
/** How long a page's own title is waited for, and its last steps at the end. */
const TITLE_MS = 1500;
const SETTLE_MS = 400;

function createWebTabRecorder({ views, ownerOf, postJson, setTimeout: later = setTimeout, clearTimeout: cancel = clearTimeout, now = Date.now }) {
  let live = null;       // { id, queue, pump, attached, shown, landing, pictureAt, settled }

  const contentsOf = (record) => {
    const contents = record.view?.webContents;
    return contents && !contents.isDestroyed() ? contents : null;
  };
  const watched = (record) => {
    const owner = ownerOf(record);
    return Boolean(owner && record.nativeVisible === true && !record.pipLayoutZoom && owner.win.isFocused?.() === true);
  };
  /** The person's own tab: the one they look at, or the last one, which reports as they leave it for the bar. */
  const theirs = (session, record) => watched(record) || (session.shown === record && Boolean(ownerOf(record)));
  const isWeb = (url) => /^https?:\/\//i.test(url || "");
  const place = (contents) => ({ url: contents.getURL(), title: contents.getTitle() });

  async function pump(session) {
    let tries = 0;
    while (session.queue.length) {
      // A picture belongs to the last click of its batch, so a batch ends with the first one that has a picture.
      const pictured = session.queue.findIndex((item) => item.picture);
      const batch = session.queue.slice(0, pictured < 0 ? BATCH : Math.min(BATCH, pictured + 1));
      const image = await batch[batch.length - 1].picture;
      const answer = await postJson(`/api/recordings/${session.id}/steps`, {
        events: batch.map((item) => item.event), ...(image ? { image } : {}),
      }).catch(() => null);
      if (answer) {
        session.queue.splice(0, batch.length);
        tries = 0;
      } else if (++tries >= TRIES || live !== session) {
        // The recording is over (its time limit, a Worker that restarted): nothing takes these steps.
        session.queue.length = 0;
      } else {
        await new Promise((resolve) => later(resolve, 1000));
      }
    }
    session.pump = null;
  }

  function add(session, event, picture = null) {
    session.queue.push({ event, picture });
    session.pump ??= pump(session);
  }

  /** The address a tab went to, reported once its title is known or its next step comes. */
  function settleLanding(session, record) {
    const landing = session.landing.get(record);
    if (!landing) return;
    session.landing.delete(record);
    cancel(landing.timer);
    const contents = contentsOf(record);
    if (!contents || !isWeb(contents.getURL())) return;
    const { shown } = session;
    session.shown = record;
    add(session, { type: landing.opened || !shown ? "page" : shown !== record ? "tab" : "landed", ...place(contents) });
  }

  function onLanding(record, inPage) {
    const session = live;
    if (!session || !theirs(session, record)) return;
    const before = session.landing.get(record);
    if (before) cancel(before.timer);
    // The address bar and a bookmark load through the App; a link on the page does not.
    const opened = before?.opened || (!inPage && Boolean(record.navigation) && record.navigation !== record.recordedNavigation);
    if (opened) record.recordedNavigation = record.navigation;
    session.landing.set(record, { opened, timer: later(() => settleLanding(session, record), inPage ? 300 : TITLE_MS) });
  }

  /** A JPEG of the page as base64, at most PICTURE_WIDTH wide; null when there is none. */
  async function picture(contents) {
    try {
      let image = await contents.capturePage(undefined, { stayHidden: true });
      if (!image || image.isEmpty()) return null;
      if (image.getSize().width > PICTURE_WIDTH) image = image.resize({ width: PICTURE_WIDTH });
      return image.toJPEG(70).toString("base64");
    } catch (_error) {
      return null;
    }
  }

  function onReport(record, event) {
    const session = live;
    if (!session || !event || typeof event !== "object") return;
    if (event.type === "settled") {
      session.settled.get(record)?.();
      return;
    }
    if (!theirs(session, record)) return;
    const contents = contentsOf(record);
    if (!contents) return;
    settleLanding(session, record);
    if (session.shown !== record) {
      // The first page is where a repetition begins; a dialog of the App can have covered it as the recording began.
      const type = session.shown ? "tab" : "page";
      session.shown = record;
      if (isWeb(contents.getURL())) add(session, { type, ...place(contents) });
    }
    const { hide, ...step } = event;
    let taken = null;
    if (step.type === "click" && !hide && now() - session.pictureAt >= PICTURE_GAP_MS) {
      session.pictureAt = now();
      taken = picture(contents);
    }
    add(session, step, taken);
  }

  function attach(session, record) {
    const contents = contentsOf(record);
    if (!contents || session.attached.has(record)) return;
    const tell = () => { if (!contents.isDestroyed()) contents.send("webtab:record", "on"); };
    const navigated = () => { tell(); onLanding(record, false); };
    const moved = (_event, _url, isMainFrame) => { if (isMainFrame) onLanding(record, true); };
    const titled = () => settleLanding(session, record);
    const reported = (_event, step) => onReport(record, step);
    contents.on("did-navigate", navigated);
    contents.on("did-navigate-in-page", moved);
    // A page that was not ready for the word at its first byte hears it again.
    contents.on("dom-ready", tell);
    contents.on("page-title-updated", titled);
    contents.ipc?.on("webtab:recorded", reported);
    session.attached.set(record, () => {
      const timer = session.landing.get(record)?.timer;
      if (timer) cancel(timer);
      if (contents.isDestroyed()) return;
      contents.send("webtab:record", "off");
      contents.removeListener("did-navigate", navigated);
      contents.removeListener("did-navigate-in-page", moved);
      contents.removeListener("dom-ready", tell);
      contents.removeListener("page-title-updated", titled);
      contents.ipc?.removeListener("webtab:recorded", reported);
    });
    tell();
  }

  function start(id) {
    stop();
    const session = { id, queue: [], pump: null, attached: new Map(), shown: null, landing: new Map(), pictureAt: 0, settled: new Map() };
    live = session;
    for (const record of views()) attach(session, record);
    const first = [...session.attached.keys()].find(watched);
    const contents = first && contentsOf(first);
    if (contents && isWeb(contents.getURL())) {
      session.shown = first;
      add(session, { type: "page", ...place(contents) });
    }
  }

  /** What was typed last and not reported yet, then everything posted: before the recording is stopped. */
  async function flush() {
    const session = live;
    if (!session) return;
    const record = session.shown;
    const contents = record && contentsOf(record);
    if (contents) {
      settleLanding(session, record);
      await new Promise((resolve) => {
        const timer = later(resolve, SETTLE_MS);
        session.settled.set(record, () => { cancel(timer); resolve(); });
        contents.send("webtab:record", "settle");
      });
    }
    await session.pump;
  }

  function stop() {
    const session = live;
    live = null;
    if (!session) return;
    for (const detach of session.attached.values()) detach();
    session.attached.clear();
  }

  /** A web tab that was made while a demonstration is recorded belongs to it. */
  function viewCreated(record) {
    if (live) attach(live, record);
  }

  return { start, stop, flush, viewCreated, recording: () => live?.id ?? null };
}

module.exports = { createWebTabRecorder };
