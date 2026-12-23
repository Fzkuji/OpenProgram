/**
 * Puts our frame loop for live characters (components/avatar/bot/frame-clock.ts,
 * which says why) in the place of open-bot-avatar's own. The package neither
 * exports that file nor takes another loop as an option.
 *
 * next.config.mjs applies this loader to the package's dist/dom/clock.js, so
 * every module of the package that imports it gets ours. The path is relative:
 * an absolute one would put the checkout's folder into the bundle.
 */
const { dirname, join, relative } = require("node:path");

const CLOCK = join(__dirname, "../../components/avatar/bot/frame-clock.ts");

/** The files the loader is for, as a glob. */
const PACKAGE_CLOCK = "**/open-bot-avatar/dist/dom/clock.js";

module.exports = function botFrameClock() {
  const path = relative(dirname(this.resourcePath), CLOCK).replaceAll("\\", "/");
  return `export * from ${JSON.stringify(path)};\n`;
};
module.exports.PACKAGE_CLOCK = PACKAGE_CLOCK;
