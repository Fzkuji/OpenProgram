"use strict";
// The App's button on the Windows taskbar: a moving progress bar while a turn
// runs, the number of chats that wait for the user, and a flash when something
// happens that a notification would tell.
//
// Every App window reports the same worker, so each window's button shows the
// same state. A window without a button (not shown yet) drops what is set on
// it, so the state is applied again each time a window is shown.

const BADGE_SIZE = 32;
const BADGE_COLOR = [0xc4, 0x2b, 0x1c]; // red, green, blue

// Five columns by seven rows, one string per row.
const GLYPHS = {
  0: ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
  1: ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
  2: ["01110", "10001", "00001", "00110", "01000", "10000", "11111"],
  3: ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
  4: ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
  5: ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
  6: ["00110", "01000", "10000", "11110", "10001", "10001", "01110"],
  7: ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
  8: ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
  9: ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
  "+": ["00000", "00100", "00100", "11111", "00100", "00100", "00000"],
};

function badgeText(count) {
  return count > 9 ? "9+" : String(count);
}

/** A round badge with the number on it, as premultiplied BGRA pixels. */
function badgeBitmap(count) {
  const pixels = Buffer.alloc(BADGE_SIZE * BADGE_SIZE * 4);
  const centre = (BADGE_SIZE - 1) / 2;
  const put = (x, y, [red, green, blue], alpha) => {
    const at = (y * BADGE_SIZE + x) * 4;
    pixels[at] = Math.round(blue * alpha);
    pixels[at + 1] = Math.round(green * alpha);
    pixels[at + 2] = Math.round(red * alpha);
    pixels[at + 3] = Math.round(255 * alpha);
  };
  for (let y = 0; y < BADGE_SIZE; y += 1) {
    for (let x = 0; x < BADGE_SIZE; x += 1) {
      const edge = BADGE_SIZE / 2 - Math.hypot(x - centre, y - centre);
      if (edge > 0) put(x, y, BADGE_COLOR, Math.min(1, edge));
    }
  }
  const text = badgeText(count);
  const scale = text.length > 1 ? 2 : 3;
  const width = (text.length * 6 - 1) * scale;
  const left = Math.round((BADGE_SIZE - width) / 2);
  const top = Math.round((BADGE_SIZE - 7 * scale) / 2);
  [...text].forEach((character, index) => {
    GLYPHS[character].forEach((row, line) => {
      [...row].forEach((dot, column) => {
        if (dot !== "1") return;
        for (let dy = 0; dy < scale; dy += 1) {
          for (let dx = 0; dx < scale; dx += 1) {
            put(left + (index * 6 + column) * scale + dx, top + line * scale + dy, [255, 255, 255], 1);
          }
        }
      });
    });
  });
  return pixels;
}

/**
 * `appWindows()` lists the App's windows; `chinese()` says whether the App is
 * in Chinese. Returns null where there is no Windows taskbar.
 */
function createTaskbar({ nativeImage, appWindows, chinese = () => false, platform = process.platform }) {
  if (platform !== "win32") return null;
  let busy = false;
  let waiting = 0;
  const badges = new Map();

  function badge(count) {
    const text = badgeText(count);
    if (!badges.has(text)) {
      badges.set(text, nativeImage.createFromBitmap(badgeBitmap(count), {
        width: BADGE_SIZE, height: BADGE_SIZE, scaleFactor: 2,
      }));
    }
    return badges.get(text);
  }

  function apply(win) {
    if (win.isDestroyed()) return;
    // A value above 1 is the bar without an amount; -1 takes the bar away.
    win.setProgressBar(busy ? 2 : -1);
    const spoken = chinese() ? `${waiting} 个对话需要处理` : `${waiting} waiting for you`;
    win.setOverlayIcon(waiting ? badge(waiting) : null, waiting ? spoken : "");
  }

  function applyAll() {
    for (const win of appWindows()) apply(win);
  }

  return {
    setBusy(next) {
      if (Boolean(next) === busy) return;
      busy = Boolean(next);
      applyAll();
    },
    setWaiting(next) {
      if (next === waiting) return;
      waiting = next;
      applyAll();
    },
    /** Follow a new window; the App's helper windows have no button. */
    adopt(win) {
      win.on("show", () => { if (appWindows().includes(win)) apply(win); });
      win.on("focus", () => { if (!win.isDestroyed()) win.flashFrame(false); });
    },
    /** Flash a window's button until the user goes to it. */
    flash(win) {
      if (win && !win.isDestroyed() && !win.isFocused()) win.flashFrame(true);
    },
  };
}

module.exports = { BADGE_SIZE, badgeBitmap, badgeText, createTaskbar };
