// A conversation in a small window that stays above other programs.
//
// It is an App window like the torn-off ones, so it keeps its tabs, its draft
// and its place across a restart (session-windows.js, closed-windows.js). Only
// its id, which starts with "window-small-", its size and its pin differ: at
// this width the page uses its one-column layout. The pin is the window's own
// (window-shell.js), so the user can switch it off and the window keeps that.
"use strict";

const crypto = require("node:crypto");

const PREFIX = "window-small-";
const SIZE = Object.freeze({ width: 420, height: 640, minWidth: 360, minHeight: 420 });
const MARGIN = 24;
const STEP = 32;

const isSmallWindow = (id) => typeof id === "string" && id.startsWith(PREFIX);
const newSmallWindowId = (token = crypto.randomBytes(16).toString("hex")) => `${PREFIX}${token}`;

/** The size of a new small window; a stored one sets its own afterwards. */
const smallWindowOptions = () => ({ ...SIZE });

/** Place a small window at the upper right of the screen `beside` is on, each further one a step away. */
function placeSmallWindow(win, { screen, beside = null, others = 0 } = {}) {
  if (!win || win.isDestroyed() || !screen) return;
  const live = beside && !beside.isDestroyed();
  const display = live ? screen.getDisplayMatching(beside.getBounds()) : screen.getPrimaryDisplay();
  const area = display.workArea;
  const width = Math.min(SIZE.width, area.width);
  const height = Math.min(SIZE.height, area.height);
  const step = (others % 6) * STEP;
  win.setBounds({
    x: Math.max(area.x, area.x + area.width - width - MARGIN - step),
    y: Math.max(area.y, Math.min(area.y + MARGIN + step, area.y + area.height - height)),
    width,
    height,
  });
}

module.exports = { isSmallWindow, newSmallWindowId, placeSmallWindow, smallWindowOptions };
